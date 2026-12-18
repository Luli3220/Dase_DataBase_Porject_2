# 新豆瓣 · 电影评分与兴趣社区

基于 PostgreSQL 17 的电影评分与兴趣社区系统。所有业务数据存储在 PostgreSQL 中，Python 3.11、Flask 与 psycopg 负责网页与 JSON 双模式接口；初始化时导入仓库内清洗好的电影样本，日常运行不依赖外部豆瓣网站。

## 快速导航

|核查内容|入口|
|---|---|
|数据库设计文档（需求、ER 图、字段字典、视图、索引与事务边界）|[docs/database-design.md](docs/database-design.md)|
|PostgreSQL 建表、约束、视图、触发器与校验脚本|[db/schema.sql](db/schema.sql) · [db/check.sql](db/check.sql)|
|初始样本采集、清洗与单事务入库|[scripts/crawl.py](scripts/crawl.py) · [scripts/seed.py](scripts/seed.py) · [data/movies.json](data/movies.json) · [data/notes.json](data/notes.json)|
|后端路由与极简网页模板|[app/\_\_init\_\_.py](app/__init__.py) · [app/templates/](app/templates/)|
|自动化测试与性能基准|[tests/](tests/) · [docs/tests.md](docs/tests.md) · [docs/test-output.txt](docs/test-output.txt) · [scripts/measure.py](scripts/measure.py) · [docs/benchmark-results.json](docs/benchmark-results.json)|
|AI 使用日志|[docs/ai-log.md](docs/ai-log.md)|

## 项目结构

```text
├── app/
│   ├── __init__.py                 # Flask 双模式后端（HTML 表单与 JSON 接口共用逻辑）
│   ├── static/main.css             # 极简样式表
│   └── templates/                  # 10 个极简网页模板
├── data/
│   ├── movies.json                 # 清洗后的初始电影样本与示例互动数据
│   └── notes.json                  # 补充简介与演示评分短评材料
├── db/
│   ├── schema.sql                  # 12 张基表、16 外键、5 视图、3 触发器、11 二级索引
│   └── check.sql                   # 数据完整性与评分分布只读核对 SQL
├── docs/
│   ├── database-design.md          # 数据库设计文档
│   ├── tests.md                    # 测试用例说明与结果汇总
│   ├── test-output.txt             # 40 项自动化测试原始输出
│   ├── benchmark-results.json      # 合成数据查询优化与规模实验原始快照
│   └── ai-log.md                   # OpenAI Codex 六阶段协作日志与复核记录
├── scripts/
│   ├── crawl.py                    # 豆瓣 Top 250 首页离线解析脚本（冷启动准备）
│   ├── seed.py                     # 单事务样本导入脚本（支持安全重复导入）
│   ├── measure.py                  # 合成数据性能基准脚本（EXPLAIN ANALYZE）
│   └── local.ps1                   # Windows 一键初始化、校验、测试与启动脚本
├── tests/
│   ├── conftest.py                 # 独立临时测试库夹具
│   ├── test_database.py            # 数据库约束、触发器、索引、统计与并发测试
│   ├── test_concurrency.py         # 改分冲突、片单行锁及详情页快照测试
│   └── test_app.py                 # 网页与接口流程、片单权限及校验测试
├── .gitignore
├── README.md
└── requirements.txt
```

## 快速启动

两种启动方式均需 PostgreSQL 17（含 `pg_trgm`）和 Python 3.11+。先在项目根目录执行以下命令安装依赖。

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

### 方式一：Windows 一键脚本（推荐）

将 `-PgBin` 改为本机 PostgreSQL 的 `bin` 目录。以下命令依次核对数据、运行测试和启动服务。

```powershell
.\scripts\local.ps1 check -PgBin 'F:\PostgreSQL\bin'
.\scripts\local.ps1 test  -PgBin 'F:\PostgreSQL\bin'
.\scripts\local.ps1 run   -PgBin 'F:\PostgreSQL\bin'
```

打开 [http://127.0.0.1:5050/](http://127.0.0.1:5050/) 即可访问，按 `Ctrl+C` 停止。首次启动会自动在 `.local/pg` 初始化独立实例（`UTF-8` / `en_US.UTF-8`）、创建 `newdouban` 库、执行 `db/schema.sql` 并导入样本；后续启动复用已有数据，不重复清表。各子命令均支持 `-PgBin`、`-Port`（默认 55432）和 `-WebPort`（默认 5050）。

### 方式二：连接已有 PostgreSQL 实例

以下命令从空库开始。请按本机设置调整连接参数，确保当前用户可建库、建表并启用 `pg_trgm`。应用和 Python 脚本优先使用 `DATABASE_URL`。若使用下列 `PG*` 变量，请让 `DATABASE_URL` 保持未设置，并配置好本机 PostgreSQL 的登录凭据。

```powershell
$env:PGCLIENTENCODING = 'UTF8'
$env:PGUSER = 'postgres'
$env:PGHOST = '127.0.0.1'
$env:PGPORT = '5432'
$env:PGDATABASE = 'newdouban'

createdb -T template0 -E UTF8 --locale=en_US.UTF-8 newdouban
psql -X -v ON_ERROR_STOP=1 -f db/schema.sql
.\.venv\Scripts\python.exe -m scripts.seed
psql -X -v ON_ERROR_STOP=1 -f db/check.sql
.\.venv\Scripts\python.exe -m pytest -v
.\.venv\Scripts\python.exe -m flask --app app run --host=127.0.0.1 --port=5050
```

建表脚本只需执行一次；重复导入只需运行 `.\.venv\Scripts\python.exe -m scripts.seed`。复现合成数据实验时，请连接只导入过随附样本的独立实验库，执行 `.\.venv\Scripts\python.exe scripts/measure.py`。结果写入 `.local/repeat.json`。实验行会回滚，自增序列仍会前进。仅复现评分规模实验时可加 `--stats-only`，只使用临时表，结果写入 `.local/stats-scale.json`。

## 初始样本说明

片库取自 2026-12-12 的[豆瓣电影 Top 250 首页](https://movie.douban.com/top250)快照。13 部电影中，《疯狂动物城》《无间道》《寻梦环游记》保留了联合执导的署名顺序。全库共 16 条导演署名、15 种类型标签。

两名示例用户各为每部电影打分并写短评，另一个账号保存 3 条榜单摘句，共 26 票、29 条短评。示例账号不开放登录。本站均分采用五星制，豆瓣十分制参考分单独展示。简介和示例互动的准备过程见 [AI 使用日志](docs/ai-log.md)。

```powershell
# 可选：自行保存榜单首页至 .local/top250.html 后，可离线重跑清洗
.\.venv\Scripts\python.exe -m scripts.crawl --html .local/top250.html --out .local/refresh.json
# 重新安全导入仓库样本（不产生重复记录，不覆盖注册用户数据）
.\scripts\local.ps1 seed
```

## 核心接口速查

浏览器与 JSON 客户端共用业务逻辑。使用 JSON 时，先发送 `GET /account` 并附带 `Accept: application/json`，保存响应中的会话 Cookie 和 `csrf` 字段。后续 POST 请求携带同一会话的 Cookie，并将令牌放在 `X-CSRF-Token` 请求头或表单的 `csrf` 字段中。注册、登录或退出后，使用响应返回的新令牌。

常见错误码为 `400` 参数非法、`401` 未登录、`403` 越权或令牌失效、`404` 资源不存在、`409` 唯一约束冲突。

|接口路径|方法|功能与数据库操作|
|---|---|---|
|`/?q=...&tag=...`|GET|片库浏览与片名/类型筛选，查询 `movie_catalog` 并局部聚合评分|
|`/?sort=top`|GET|全站高分榜及榜内筛选，基于 `movie_stats` 计算全站名次后筛选|
|`/movies/<id>`|GET|影片详情、星级分布、全部短评及个人记录|
|`/account`|GET|取得登录页或当前会话的 JSON 信息与 CSRF 令牌|
|`/account/<action>`|POST|注册、登录与退出（`register` / `login` / `logout`）|
|`/movies/<id>/<kind>`|POST|标记、评分、短评（`mark` / `rating` / `review`）。提交新值可新增或更新，传 `action=delete` 撤回|
|`/movies/<id>/likes/<author>`|POST|短评点赞或取消点赞（`action=delete`）|
|`/people`|GET|查看影友、关注与粉丝关系|
|`/people/<uid>/follow`|POST|关注或取关（`action=delete`）|
|`/feed`、`/me`|GET|关注动态（最新 50 条）与个人记录、自建片单|
|`/lists`|GET/POST|浏览公开片单或创建新片单|
|`/lists/<id>`|GET|查看片单详情及收录影片|
|`/lists/<id>/<action>`|POST|片单加片、移片与删单（`add` / `remove` / `delete`，事务行锁 + 归属校验）|
