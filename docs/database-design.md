# 新豆瓣数据库设计

对应 [建表脚本](../db/schema.sql) 与 [只读校验](../db/check.sql)。在 PostgreSQL 17.11、UTF-8 上验证。范围限定为电影，允许同名电影、多人联合执导、同片多标签。账号、目录、评分明细和社区记录都存入 PostgreSQL。

## 1　从用户操作确定记录粒度

|用户操作|一行表示什么|读写边界|
|---|---|---|
|注册、登录、查看自己|users 的一个账号|用户名规范为小写，昵称可重复。仅登录用户可读自己的标记记录|
|浏览、搜片、筛选类型|movies 的一个豆瓣条目，导演与类型各有独立明细|游客可以读，导入程序维护目录|
|标记、评分、短评|marks、ratings、reviews 各自的一对用户和电影|允许只标记、只打分或只写短评。各自可更新或删除|
|查看榜单与分布|movie_stats 每片一行，leaderboard 每部有评分的电影一行|按本次只读请求的快照汇总本站评分并排序|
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

**评分与短评为何分开。** 两者可以分别存在，发表时间不同，只有短评才可被点赞。分开后无需用多个可空字段表示半条记录。点赞用短评的完整复合键作为外键。假设甲只评论了 A，乙只评论了 B，分别验证用户、电影存在仍会放过“给甲在 B 下的短评点赞”。复合外键保证目标短评存在，另由 `CHECK (voter_id <> author_id)` 禁止自赞。

**键与函数依赖。** 下表列出几组直接影响拆表的函数依赖。箭头左侧的字段一旦确定，右侧的值也随之确定。

|关系|主要函数依赖|设计依据|
|---|---|---|
|movies|`movie_id → douban_id, title, release_year, …`|站内编号和豆瓣编号都是候选键，片名允许重复|
|movie_directors|`(movie_id, position) → name`|一部电影可以有多位导演，署名序号仅在片内有意义|
|ratings|`(user_id, movie_id) → stars, created_at, updated_at`|每人每片保留一条当前评分|
|movie_lists|`list_id → owner_id, name, description, created_at`|片单可以重名，创建者和简介由片单编号确定|
|list_items|`(list_id, movie_id) → note, added_at`|同一电影在不同片单中可以有不同的推荐语和加入时间|

若将片单简介存入条目表，`list_id` 就能单独决定简介，修改时需同步更新多行。拆表后，简介只在片单表保存一次。按本项目的业务依赖，用户、电影、标签和片单由各自编号标识，用户名、豆瓣编号和标签名也是相应表的候选键。其余八张表采用联合主键，非键属性依赖完整的键。各表中非平凡函数依赖的决定因素都是超键，满足 BCNF。

## 3　字段字典

表中“必填”指业务上必须有值。只有示例账号的 `password_hash` 为 SQL `NULL`。片单简介和推荐语可省略，数据库以空字符串保存。联合主键的各列隐含非空，“自增”表示 `GENERATED ALWAYS AS IDENTITY`。所有时间列均带时区，除采集端提供的 `fetched_at` 外，插入时默认取事务开始时间 `now()`。

更新标记时，触发器把 `updated_at` 设为语句开始时间。更新评分和短评时，触发器保留原 `created_at`，取语句开始时间与原发表时间中的较晚者作为 `updated_at`。检查约束保证修改时间不早于发表时间，不能据此推断并发事务的提交顺序。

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
|movie_directors.position|smallint|是|联合主键 2，数据库要求正数，导入时从 1 连续编号|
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

**删除策略。** 被引用标签采用 RESTRICT，先解除关联再删除标签。其余外键采用 CASCADE。删除短评时级联删除该短评的全部点赞。删除片单只删除该单的收录记录，保留电影。删除用户会清理其标记、评分、短评、点赞、双向关注、自建片单及条目。删除电影会清理对应的署名、标签关联、互动与片单项。普通页面不开放删除用户或电影。外键保证子指向父，无法单独保证每片至少有一个导演或标签，这条要求由导入校验和验收查询共同检查。

## 4　评分口径与视图

**样本覆盖。** 13 部电影中有 3 部由两位导演联合执导，可核对署名顺序。每片有 2～4 个类型标签，多部影片共用同一标签，可验证多对多关系。每片各有 2 票和 2～3 条短评，全库的 3 条榜单摘句只有文字，可验证用户未打分时短评仍能独立展示。

|视图|用途与计算规则|
|---|---|
|movie_stats|从电影左连接评分，按 movie_id 分组。avg(stars) 保留计算精度，count(stars) 忽略空连接行，五个 FILTER 分别计数|
|movie_catalog|以电影表为主表，通过 `LEFT JOIN LATERAL` 按电影汇总评分，并分别取有序导演与标签数组。查单片时可用 `ratings_by_movie` 定位评分|
|leaderboard|只排 votes 大于 0 的作品，按未舍入的平均星级降序、票数降序、电影编号升序给出唯一名次|
|review_details|按短评键单独计赞，左连作者当前评分。删评分后短评仍可见，星级显示为空|
|activities|用 `UNION ALL` 合并评分和短评，正文列统一为 `varchar(500)`，便于按作者使用索引。动态接口先取每位关注对象最近 50 条，再合并取前 50 条|

豆瓣十分制分值与人数保存为独立快照。本站均分只统计 ratings，包括两位演示用户的示例评分。以《肖申克的救赎》为例，初始 4 星与 5 星各一票，均分 4.50。第三人给 3 星后变为 4.00，改给 5 星后为 14/3，页面显示 4.67，删除后回到 4.50。取消最后一票时均分为 NULL，票数及五档人数均为 0，退出榜单。

标签、点赞等多值关联在统计之外单独取数。《肖申克的救赎》有 2 个标签和 3 条短评，按电影编号直接连接三张明细表，2 票就会变成 12 行。全库同样的连接会把 26 票展开为 172 行。视图直接读取评分明细，避免重复行与冗余计数的同步问题。可用以下 SQL 复核单片，另见 [全库分布校验](../db/check.sql)。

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
|reviews_by_movie|按电影及 `(created_at DESC, user_id)` 有序读取详情页短评，可减少排序开销|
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

**事务边界。** [后端](../app/__init__.py) 在首次访问数据库时建立连接，在同一请求内复用。响应状态码小于 400 时提交（包括表单成功后的 303 跳转），错误响应回滚，请求结束关闭连接。身份来自签名会话，标记、评分、短评的写入键都包含会话用户编号。片单归属由后端校验，直接连接数据库的管理员不受这层限制。

**同一页看到哪次评分？** 详情页分多条 SQL 读取统计、短评和个人记录。在读已提交下，每条普通查询各取一次快照。如果两票分别为 5 星和 4 星，读完均分后有人把 5 星改成 1 星，就可能同时显示旧均分 4.50 和新星级 1。现在 GET、HEAD 在第一次查询前设为只读可重复读（`REPEATABLE READ READ ONLY`）。同一请求共用快照，因此本次仍显示 4.50 和 5 星，下次请求才显示 2.50 和 1 星。只读核验脚本也使用同一快照。

**两个写请求相遇时。** POST 使用读已提交（`READ COMMITTED`）。下面假设 A 已写入但尚未提交，B 此时操作同一个键。不同用户同时评价同一部电影时，各自写入独立的评分记录，无需争用同一行汇总记录。

|操作|A 提交后，B 如何处理|可核对的结果|
|---|---|---|
|此前未评分的同一账号对同片先打 3 星，再打 5 星|B 的 `ON CONFLICT DO UPDATE` 等待 A，随后把 3 改为 5。相同值由 `IS DISTINCT FROM` 跳过|两个请求都成功，新增 1 票。原有 4、5 星时，最终均分为 14/3|
|重复点赞、重复关注|两次均为普通 `INSERT`，B 违反联合主键，事务回滚|唯一冲突 `23505` 映射为 409，只保留一行|
|先删单，再加片|B 在 `SELECT ... FOR UPDATE` 等待，等待结束后查不到片单|加片返回 404，无孤立条目|
|先加片，再删单|B 取得片单锁后检查创建者，删除片单并级联删除条目|两次均成功，电影仍在片库|

若首次插入评分的 A 回滚，B 可以直接插入。若该账号原本已有评分，两次改分都不增加人数。标记、评分与短评只保存当前值，最终以数据库实际执行的最后一次有效写入为准。两个窗口修改同一短评时，后写的内容可能覆盖先前编辑，系统不保留历史版本，也不检测过期表单。

片单的加片、移片、删单都先锁同一父行，直到提交或回滚。这样同一片单内对不同电影的操作也要排队，换来简单明确的执行顺序。锁只协调并发，判断是否有权修改仍要比较创建者与会话用户，归属不符返回 403。

**批量导入。** [导入脚本](../scripts/seed.py) 按豆瓣编号合并电影，重建署名与标签关联，只写保留账号的示例互动。相同样本重导保留电影主键、已有点赞和注册用户内容。若先改首部片名、再给末部填 6 星，检查约束会使整批回滚，首部片名也恢复原值。自增序列允许跳号。

[并发用例](../tests/test_concurrency.py) 通过 `pg_blocking_pids` 确认后一个请求确实在等待前一个事务，再放行提交。[测试记录](tests.md) 列出具体输入和结果。
