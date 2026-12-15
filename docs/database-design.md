# 新豆瓣数据库设计

对应 [建表脚本](../db/schema.sql) 与 [只读校验](../db/check.sql)。在 PostgreSQL 17.11、UTF-8 上验证。范围限定为电影，允许同名电影、多人联合执导、同片多标签。账号、目录、评分明细和社区记录都存入 PostgreSQL。

## 1　从用户操作确定记录粒度

|用户操作|一行表示什么|读写边界|
|---|---|---|
|注册、登录、查看自己|users 的一个账号|用户名规范为小写，昵称可重复。仅登录用户可读自己的标记记录|
|浏览、搜片、筛选类型|movies 的一个豆瓣条目，导演与类型各有独立明细|游客可以读，导入程序维护目录|
|标记、评分、短评|marks、ratings、reviews 各自的一对用户和电影|允许只标记、只打分或只写短评。各自可更新或删除|
|查看榜单与分布|movie_stats 每片一行，leaderboard 每部有评分的电影一行|读已提交的本站评分，按当前值排序|
|收藏和推荐|movie_lists 的一个片单，list_items 的一部入选电影|所有人可看，只有创建者可增删。空片单仍可见|
|给短评点有用|review_likes 的一条短评与一个点赞人|作者不可自赞，取消后允许重新点赞|
|关注及动态|follows 的一条有向边，activities 的一条当前发布记录|允许互关，禁止自关。我的关注与粉丝按两个方向查询|

**核心记录约定。** 每人每片保留一条可编辑短评，避免用户需要在多个版本间选取要修改的内容。若后续需支持多条短评，可给短评增设独立编号并同步调整点赞外键与编辑接口。关注动态按首次发表时间倒序展示当前仍存在的评分与短评，编辑会修改内容但不会重新顶到最前，不保留历史版本。

## 2　实体关系

连线左端为父记录，右端为零至多条子记录。两条 users → follows 分别表示主动关注者和被关注者。图中按物理外键画出 12 张基表，视图不重复画作实体。

```mermaid
erDiagram
    users ||--o{ marks : marks
    movies ||--o{ marks : marked
    users ||--o{ ratings : rates
    movies ||--o{ ratings : rated
    users ||--o{ reviews : writes
    movies ||--o{ reviews : reviewed
    reviews ||--o{ review_likes : receives
    users ||--o{ review_likes : votes
    users ||--o{ follows : follower
    users ||--o{ follows : followee
    users ||--o{ movie_lists : owns
    movie_lists ||--o{ list_items : contains
    movies ||--o{ list_items : included
    movies ||--o{ movie_directors : credits
    movies ||--o{ movie_tags : classified
    tags ||--o{ movie_tags : labels

    users {
        bigint user_id PK
        varchar username UK
        varchar nickname
        text password_hash
        boolean is_sample
        timestamptz created_at
    }
    movies {
        bigint movie_id PK
        bigint douban_id UK
        varchar title
        smallint release_year
        text synopsis
        numeric douban_score
        integer douban_votes
        timestamptz fetched_at
    }
    movie_directors {
        bigint movie_id PK,FK
        smallint position PK
        varchar name
    }
    tags {
        bigint tag_id PK
        varchar name UK
    }
    movie_tags {
        bigint movie_id PK,FK
        bigint tag_id PK,FK
    }
    marks {
        bigint user_id PK,FK
        bigint movie_id PK,FK
        varchar status
        timestamptz updated_at
    }
    ratings {
        bigint user_id PK,FK
        bigint movie_id PK,FK
        smallint stars
        timestamptz created_at
        timestamptz updated_at
    }
    reviews {
        bigint user_id PK,FK
        bigint movie_id PK,FK
        varchar body
        timestamptz created_at
        timestamptz updated_at
    }
    review_likes {
        bigint author_id PK,FK
        bigint movie_id PK,FK
        bigint voter_id PK,FK
        timestamptz created_at
    }
    follows {
        bigint follower_id PK,FK
        bigint followee_id PK,FK
        timestamptz created_at
    }
    movie_lists {
        bigint list_id PK
        bigint owner_id FK
        varchar name
        varchar description
        timestamptz created_at
    }
    list_items {
        bigint list_id PK,FK
        bigint movie_id PK,FK
        varchar note
        timestamptz added_at
    }
```

**拆表依据。** 片名可能重复，外部编号用于重复导入，内部主键保持稳定。导演名单按片中署名顺序拆行，避免字符串分割。榜单没有稳定的导演编号，仅靠姓名合并会混淆同名人物，因此这里描述署名，暂不建立人物档案。类型具有跨片筛选需求，抽取唯一标签字典与多对多关联表。片单的描述依赖片单编号，推荐语依赖片单和电影的组合，分表避免增删一部电影时重复维护描述。

**评分与短评为何分开。** 两者可以分别存在，发表时间不同，只有短评才可被点赞。分开后无需用多个可空字段表示半条记录。点赞用短评的完整复合键作为外键。假设甲只评论了 A，乙只评论了 B，分别验证用户、电影存在仍会放过“给甲在 B 下的短评点赞”。复合外键可拦截这个组合，也能在同一行检查自赞。

## 3　字段字典

除明确标注可空的 password_hash 外，**每个字段均必填且非空**。联合主键各列由 PostgreSQL 隐含设为非空。下表的“自增”为 GENERATED ALWAYS AS IDENTITY。每个时间列均为带时区时间，除 fetched_at 由采集端提供外，插入时默认 now()。更新 marks 的触发器更新 updated_at；更新 ratings、reviews 的触发器在刷新 updated_at 的同时锁定 created_at 不被篡改，并配合 `CHECK (updated_at >= created_at)` 约束保证时间单调性。

### 账号与电影

|表.字段|类型|必填|键、约束与含义|
|---|---|---|---|
|users.user_id|bigint|是|自增主键，登录身份|
|users.username|varchar(32)|是|唯一，3～32 位小写英文字母、数字或下划线，首位下划线仅供样本账号|
|users.nickname|varchar(40)|是|非空白，页面展示名|
|users.password_hash|text|否（仅演示账号为空）|注册用户必填，由应用生成带盐 scrypt 哈希，库内检查最少 60 字符|
|users.is_sample|boolean|是|默认 false，样本账号禁止登录|
|users.created_at|timestamptz|是|注册或创建时间，默认 now()|
|movies.movie_id|bigint|是|自增主键，站内引用|
|movies.douban_id|bigint|是|唯一正数，豆瓣条目编号，也是导入冲突键|
|movies.title|varchar(200)|是|非空白，中文片名|
|movies.release_year|smallint|是|1888～2100，样本发行年份|
|movies.synopsis|text|是|非空白，剧情简介|
|movies.douban_score|numeric(3,1)|是|0～10，来源页的十分制快照|
|movies.douban_votes|integer|是|非负，来源页评价人数快照|
|movies.fetched_at|timestamptz|是|该快照的采集时间|
|movie_directors.movie_id|bigint|是|联合主键 1，外键 → movies.movie_id|
|movie_directors.position|smallint|是|联合主键 2，从 1 开始的署名顺序|
|movie_directors.name|varchar(100)|是|非空白，导演署名|
|tags.tag_id|bigint|是|自增主键|
|tags.name|varchar(40)|是|唯一、非空白、无首尾普通空格，类型名称|
|movie_tags.movie_id|bigint|是|联合主键 1，外键 → movies.movie_id|
|movie_tags.tag_id|bigint|是|联合主键 2，外键 → tags.tag_id|

### 个人记录和互动

|表.字段|类型|必填|键、约束与含义|
|---|---|---|---|
|marks.user_id|bigint|是|联合主键 1，外键 → users.user_id|
|marks.movie_id|bigint|是|联合主键 2，外键 → movies.movie_id|
|marks.status|varchar(10)|是|仅 want 想看、watching 在看、watched 看过，清除时删行|
|marks.updated_at|timestamptz|是|最近标记时间，默认 now()|
|ratings.user_id|bigint|是|联合主键 1，外键 → users.user_id|
|ratings.movie_id|bigint|是|联合主键 2，外键 → movies.movie_id|
|ratings.stars|smallint|是|1～5 星。接口也检查整数，防止小数在写入前被类型转换|
|ratings.created_at|timestamptz|是|首次评分时间，UPDATE 触发器锁定不可篡改|
|ratings.updated_at|timestamptz|是|最近评分时间，受 `CHECK (updated_at >= created_at)` 约束|
|reviews.user_id|bigint|是|联合主键 1，外键 → users.user_id，短评作者|
|reviews.movie_id|bigint|是|联合主键 2，外键 → movies.movie_id|
|reviews.body|varchar(500)|是|非空白，短评正文|
|reviews.created_at|timestamptz|是|发表时间，UPDATE 触发器锁定不可篡改|
|reviews.updated_at|timestamptz|是|最近编辑时间，受 `CHECK (updated_at >= created_at)` 约束|
|review_likes.author_id|bigint|是|联合主键 1，与下一列组成指向 reviews(user_id,movie_id) 的外键|
|review_likes.movie_id|bigint|是|联合主键 2，上述外键的电影列|
|review_likes.voter_id|bigint|是|联合主键 3，外键 → users.user_id，不等于作者|
|review_likes.created_at|timestamptz|是|点赞时间，默认 now()|
|follows.follower_id|bigint|是|联合主键 1，外键 → users.user_id，发起者|
|follows.followee_id|bigint|是|联合主键 2，外键 → users.user_id，目标用户，不等于发起者|
|follows.created_at|timestamptz|是|建立关注的时间，默认 now()|

### 片单

|表.字段|类型|必填|键、约束与含义|
|---|---|---|---|
|movie_lists.list_id|bigint|是|自增主键|
|movie_lists.owner_id|bigint|是|外键 → users.user_id，创建人|
|movie_lists.name|varchar(80)|是|非空白，允许同名，按编号区分|
|movie_lists.description|varchar(500)|否（可留空）|简介，库内非空、默认空字符串|
|movie_lists.created_at|timestamptz|是|创建时间，默认 now()|
|list_items.list_id|bigint|是|联合主键 1，外键 → movie_lists.list_id|
|list_items.movie_id|bigint|是|联合主键 2，外键 → movies.movie_id，一片单内不可重复|
|list_items.note|varchar(300)|否（可留空）|推荐语，库内非空、默认空字符串|
|list_items.added_at|timestamptz|是|加入时间，片单内按此时间和电影编号排序|

**删除策略。** 被引用标签采用 RESTRICT，先解除关联再删除标签。其余外键采用 CASCADE。删除短评仅带走该条点赞，删除片单仅带走该单条目。删除用户会清理其著作、片单、点赞和双向关注，删除电影会清理对应互动与片单项。普通页面不开放删除用户或电影。外键保证子指向父，无法单独保证每片至少有一个导演或标签，这条要求由导入校验和验收查询共同检查。

## 4　评分口径与视图

|视图|用途与计算规则|
|---|---|
|movie_stats|从电影左连接评分，按 movie_id 分组。avg(stars) 保留计算精度，count(stars) 忽略空连接行，五个 FILTER 分别计数|
|movie_catalog|以电影表为主表，通过 `LEFT JOIN LATERAL` 仅对命中电影按 `ratings_by_movie` 局部聚合统计，并分别取有序导演与标签数组。避免单部或筛选查询触发全库评分扫描|
|leaderboard|只排 votes 大于 0 的作品，按未舍入的平均星级降序、票数降序、电影编号升序给出唯一名次|
|review_details|按短评键单独计赞，左连作者当前评分。删评分后短评仍可见，星级显示为空|
|activities|用 `UNION ALL` 合并两类发布记录，两支的 `body` 列严格对齐为 `varchar(500)`（避免隐式类型强转包装 `Subquery Scan` 阻断谓词下推），配合关注关系 `LATERAL LIMIT 50` 走索引取最近 50 条|

豆瓣十分制分值与人数保存为独立快照。本站均分只统计 ratings，包括两位演示用户的示例评分。三条榜单摘句没有对应投票。以《肖申克的救赎》为例，初始 4 星与 5 星各一票，均分 4.50。第三人给 3 星后变为 4.00，改给 5 星后为 14/3，页面显示 4.67，删除后回到 4.50。取消最后一票时均分为 NULL，票数及五档人数均为 0，退出榜单。

标签、点赞等多值关联在统计之外单独取数。若一部片有 2 个标签和 3 条短评，先全部连接再计票会把每票重复 6 次。视图直接读取评分明细，避免重复行与冗余计数的同步问题。可用以下 SQL 复核单片，另见 [全库分布校验](../db/check.sql)。

```sql
SELECT title, douban_score, round(avg_stars, 2), votes,
       star1, star2, star3, star4, star5
FROM movie_catalog WHERE douban_id = 1292052;
```

## 5　索引与代价

主键和唯一约束自带 B-tree，例如用户名查重、豆瓣编号定位和标签名查找。联合主键按常见访问方向排列，前导列可用于查个人记录、片单明细和一条短评的赞。额外索引补齐反向查找或时间排序。

|索引|查询与理由|
|---|---|
|movies_title_trgm|pg_trgm 的 GIN，支持 ILIKE 子串查询。参数中的 %、_ 按字面转义|
|movie_tags_by_tag|按标签反查电影，补充主键的电影优先顺序|
|ratings_by_movie|按电影、星级聚合，支持限定一部电影时定位评分|
|reviews_by_movie|按电影及 `(created_at DESC, user_id)` 有序读取详情页短评，消除额外增量排序|
|ratings_by_author、reviews_by_author|建立在 `(user_id, created_at DESC, movie_id DESC)` 上，支持动态页按关注对象的发布时间倒序索引扫描|
|follows_by_followee|按被关注者查粉丝|
|lists_by_owner|按创建者和时间查片单|
|marks_by_movie、items_by_movie、likes_by_voter|分别支持从电影或点赞人一侧定位关联行和级联清理|

小表或一两个字的关键词可能采用顺序扫描。实测本机 PostgreSQL 17 的 C 区域下，show_trgm('星际穿越') 返回空数组。改用 en_US.UTF-8 创建本地实例后返回 5 个片段。回归测试只在测试事务内关闭顺序扫描偏好，检查索引路径及返回片名，应用保留默认优化器设置。

当前榜单按需聚合，完整排序仍需要读取全部相关评分。索引有写入和空间成本，本阶段没有为每列建索引，也没有定时刷新缓存。可在导入后用下列查询检查执行计划。

```sql
EXPLAIN (ANALYZE, BUFFERS)
SELECT movie_id FROM movies WHERE title ILIKE '%星际穿%';
EXPLAIN (ANALYZE, BUFFERS)
SELECT movie_id FROM movie_tags JOIN tags USING (tag_id) WHERE name = '科幻';
```

## 6　事务、权限和并发边界

- 导入在单个事务中按豆瓣编号合并电影，重建该片署名及标签关联，仅更新三种保留账号的样例记录。相同样本重导保留主键、点赞和注册用户内容。批次任一条违反约束则回滚，标识序列允许跳号。
- 同一用户对同片首次提交评分使用插入，冲突则仅在值变化时（`IS DISTINCT FROM`）更新当前记录，避免同值重提无意义刷新 `updated_at`。两个普通 INSERT 并发时，复合主键只允许一个成功。重复点赞和关注保留冲突错误，对外返回 409。
- 一个写请求使用同一个数据库连接，正常结束提交，出错回滚。账号取自签名会话。评分、标记、短评的写入键绑定会话账号，片单操作在事务内按 `list_id` 加 `FOR UPDATE` 行锁后校验归属（不存在返回 404，非所有者返回 403）。
- 归属权限由后端执行。直接连接数据库的管理员可以修改任意记录，本地演示脚本使用独立实例，不应作为公网部署配置。PostgreSQL 默认读已提交隔离下，每条查询看到语句开始时已提交的数据。同页多个查询之间若恰有并发提交，刷新可读到新结果。
