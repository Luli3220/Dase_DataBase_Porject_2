"""新豆瓣。HTML 与 JSON 共用查询和写入逻辑。"""

import os
import re
import secrets
from functools import wraps

import psycopg
from flask import Flask, abort, g, jsonify, redirect, render_template, request, session
from psycopg.rows import dict_row
from werkzeug.exceptions import HTTPException, Conflict, NotFound, BadRequest
from werkzeug.security import check_password_hash, generate_password_hash

STATUS = {"want": "想看", "watching": "在看", "watched": "看过"}


def db():
    if "db" not in g:
        g.db = psycopg.connect(g.dsn, row_factory=dict_row)
        # 在第一次查询（含会话校验）之前设置。详情页的统计和短评共用一个快照。
        if request.method in {"GET", "HEAD"}:
            g.db.isolation_level = psycopg.IsolationLevel.REPEATABLE_READ
            g.db.read_only = True
        else:
            g.db.isolation_level = psycopg.IsolationLevel.READ_COMMITTED
    return g.db


def one(sql, *args):
    return db().execute(sql, args).fetchone()


def rows(sql, *args):
    return db().execute(sql, args).fetchall()


def field(key, limit, *, optional=False):
    value = g.data.get(key, "")
    if not isinstance(value, str) or "\x00" in value:
        abort(400, f"{key} 格式错误")
    if key != "password":
        value = value.strip()
    if (not optional and not value) or len(value) > limit:
        abort(400, f"{key} 不能为空或超过 {limit} 字符")
    return value


def positive(value):
    if not re.fullmatch(r"[1-9][0-9]{0,18}", str(value)) or int(value) >= 2**63:
        abort(400, "编号无效")
    return int(value)


def page(template, **data):
    if g.json:
        return jsonify(**data, viewer=g.user, csrf=g.csrf)
    return render_template(template + ".html", **data, states=STATUS)


def done(location, **data):
    if g.json:
        return jsonify(ok=True, csrf=session["csrf"], **data)
    return redirect(location, code=303)


def login_required(fn):
    @wraps(fn)
    def guarded(*args, **kwargs):
        if not g.user:
            abort(401, "请先登录")
        return fn(*args, **kwargs)

    return guarded


def create_app(config=None):
    app = Flask(__name__)
    app.config.update(
        SECRET_KEY=os.getenv("SECRET_KEY") or secrets.token_hex(32),
        DATABASE_URL=os.getenv("DATABASE_URL", ""),
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_HTTPONLY=True,
        MAX_CONTENT_LENGTH=32768,
    )
    app.config.update(config or {})
    app.json.ensure_ascii = False

    @app.before_request
    def prepare():
        g.dsn = app.config["DATABASE_URL"]
        g.json = request.is_json or request.accept_mimetypes.best == "application/json"
        g.csrf = session.setdefault("csrf", secrets.token_hex(24))
        g.uid = session.get("uid")
        g.user = (
            one(
                "SELECT user_id,username,nickname,created_at FROM users WHERE user_id=%s AND NOT is_sample",
                g.uid,
            )
            if g.uid
            else None
        )
        if not g.user:
            g.uid = None
            session.pop("uid", None)
        if request.method == "POST":
            g.data = request.get_json() if request.is_json else request.form
            if not isinstance(g.data, dict):
                abort(400, "请求必须是对象")
            token = request.headers.get("X-CSRF-Token") or g.data.get("csrf")
            if not isinstance(token, str) or not secrets.compare_digest(
                token.encode(), g.csrf.encode()
            ):
                abort(403, "表单已过期，请刷新后重试")

    @app.after_request
    def finish(response):
        if "db" in g:
            if response.status_code < 400:
                g.db.commit()
            else:
                g.db.rollback()
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    @app.teardown_request
    def close(_error):
        if "db" in g:
            g.db.close()

    @app.errorhandler(HTTPException)
    def error(exc):
        if g.get("json"):
            return jsonify(error=exc.description), exc.code
        return render_template("error.html", message=exc.description), exc.code

    @app.errorhandler(psycopg.IntegrityError)
    def constraint(exc):
        if isinstance(exc, psycopg.errors.UniqueViolation):
            return error(Conflict("记录已存在，请勿重复提交"))
        if isinstance(exc, psycopg.errors.ForeignKeyViolation):
            return error(NotFound("关联记录不存在"))
        return error(BadRequest("输入不符合数据库约束"))

    @app.get("/")
    def home():
        q = request.args.get("q", "").strip()
        tag = request.args.get("tag", "").strip()
        ranked = request.args.get("sort") == "top"
        if len(q) > 200 or len(tag) > 40 or "\x00" in q + tag:
            abort(400, "检索条件无效")
        alias = "m" if ranked else "c"
        clauses, params = [], []
        if q:
            pattern = "%" + q.replace("!", "!!").replace("%", "!%").replace("_", "!_") + "%"
            clauses.append(f"{alias}.title ILIKE %s ESCAPE '!'")
            params.append(pattern)
        if tag:
            clauses.append(
                f"EXISTS (SELECT 1 FROM movie_tags mt JOIN tags t USING(tag_id)"
                f" WHERE mt.movie_id={alias}.movie_id AND t.name=%s)"
            )
            params.append(tag)
        where_sql = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        if ranked:
            # 榜单模式只对 ratings 聚合一次，先算全站名次，再应用片名或类型筛选。
            sql = f"""
                WITH ranked AS (
                    SELECT ms.*,
                           row_number() OVER (ORDER BY ms.avg_stars DESC, ms.votes DESC, ms.movie_id) AS place
                    FROM movie_stats ms
                    WHERE ms.votes > 0
                )
                SELECT m.*, r.avg_stars, r.votes, r.star1, r.star2, r.star3, r.star4, r.star5,
                       ARRAY(SELECT d.name FROM movie_directors d
                             WHERE d.movie_id=m.movie_id ORDER BY d.position) AS directors,
                       ARRAY(SELECT t.name FROM movie_tags mt JOIN tags t USING(tag_id)
                             WHERE mt.movie_id=m.movie_id ORDER BY t.name) AS tags,
                       r.place
                FROM ranked r
                JOIN movies m USING (movie_id){where_sql}
                ORDER BY r.place"""
        else:
            sql = f"""
                SELECT c.*, NULL::bigint AS place
                FROM movie_catalog c{where_sql}
                ORDER BY c.movie_id"""
        films = rows(sql, *params)
        tags = rows(
            """SELECT t.name,count(*) AS n FROM tags t JOIN movie_tags USING(tag_id)
                       GROUP BY t.tag_id ORDER BY n DESC,t.name"""
        )
        return page("home", films=films, tags=tags, q=q, tag=tag, ranked=ranked)

    @app.get("/account")
    def account():
        return page("account")

    @app.post("/account/<action>")
    def authenticate(action):
        if action == "logout":
            session.clear()
            session["csrf"] = secrets.token_hex(24)
            return done("/")
        username, password = field("username", 32).lower(), field("password", 128)
        if action == "register":
            if not re.fullmatch("[a-z0-9][a-z0-9_]{2,31}", username) or len(password.strip()) < 8:
                abort(400, "用户名需为 3 至 32 位英文或数字，可含非首位下划线。密码至少 8 位")
            user = one(
                """INSERT INTO users(username,nickname,password_hash)
                          VALUES (%s,%s,%s) RETURNING user_id""",
                username,
                field("nickname", 40),
                generate_password_hash(password),
            )
        elif action == "login":
            user = one(
                "SELECT user_id,password_hash FROM users WHERE username=%s AND NOT is_sample",
                username,
            )
            if not user or not check_password_hash(user["password_hash"], password):
                abort(401, "用户名或密码错误")
        else:
            abort(404)
        session.clear()
        session.update(uid=user["user_id"], csrf=secrets.token_hex(24))
        return done("/", user_id=user["user_id"])

    @app.get("/movies/<int:mid>")
    def movie(mid):
        film = one("SELECT * FROM movie_catalog WHERE movie_id=%s", positive(mid))
        if not film:
            abort(404)
        comments = rows(
            """SELECT r.*, EXISTS (SELECT 1 FROM review_likes l
                         WHERE l.author_id=r.user_id AND l.movie_id=r.movie_id AND l.voter_id=%s) AS liked
                         FROM review_details r WHERE r.movie_id=%s ORDER BY created_at DESC,user_id""",
            g.uid,
            mid,
        )
        mine = one(
            """SELECT (SELECT status FROM marks WHERE user_id=%s AND movie_id=%s) AS status,
                      (SELECT stars FROM ratings WHERE user_id=%s AND movie_id=%s) AS stars,
                      (SELECT body FROM reviews WHERE user_id=%s AND movie_id=%s) AS body""",
            g.uid,
            mid,
            g.uid,
            mid,
            g.uid,
            mid,
        )
        lists = rows(
            """SELECT list_id,name FROM movie_lists l WHERE owner_id=%s AND NOT EXISTS
                     (SELECT 1 FROM list_items i WHERE i.list_id=l.list_id AND i.movie_id=%s)
                     ORDER BY list_id""",
            g.uid,
            mid,
        )
        return page("movie", film=film, comments=comments, mine=mine, lists=lists)

    @app.post("/movies/<int:mid>/<kind>")
    @login_required
    def record(mid, kind):
        positive(mid)
        tables = {
            "mark": ("marks", "status"),
            "rating": ("ratings", "stars"),
            "review": ("reviews", "body"),
        }
        if kind not in tables:
            abort(404)
        # 表名、列名仅来自上面的固定映射，用户数据一律绑定参数。
        table, column = tables[kind]
        if g.data.get("action") == "delete":
            db().execute(f"DELETE FROM {table} WHERE user_id=%s AND movie_id=%s", (g.uid, mid))
        else:
            if kind == "rating":
                raw = str(g.data.get("stars"))
                if raw not in ("1", "2", "3", "4", "5"):
                    abort(400, "评分须为 1 到 5 的整数")
                value = int(raw)
            elif kind == "mark":
                value = field("status", 10)
                if value not in STATUS:
                    abort(400, "观影状态无效")
            else:
                value = field("body", 500)
            db().execute(
                f"""INSERT INTO {table}(user_id,movie_id,{column}) VALUES (%s,%s,%s)
                          ON CONFLICT(user_id,movie_id) DO UPDATE SET {column}=excluded.{column}
                          WHERE {table}.{column} IS DISTINCT FROM excluded.{column}""",
                (g.uid, mid, value),
            )
        return done(f"/movies/{mid}")

    @app.post("/movies/<int:mid>/likes/<int:author>")
    @login_required
    def like(mid, author):
        args = (positive(author), positive(mid), g.uid)
        if g.data.get("action") == "delete":
            db().execute(
                "DELETE FROM review_likes WHERE author_id=%s AND movie_id=%s AND voter_id=%s", args
            )
        else:
            db().execute(
                "INSERT INTO review_likes(author_id,movie_id,voter_id) VALUES (%s,%s,%s)", args
            )
        return done(f"/movies/{mid}#comments")

    @app.get("/people")
    def people():
        return page(
            "people",
            people=rows(
                """SELECT user_id,nickname,is_sample,
                    EXISTS (SELECT 1 FROM follows WHERE follower_id=%s AND followee_id=user_id) AS following,
                    EXISTS (SELECT 1 FROM follows WHERE follower_id=user_id AND followee_id=%s) AS fan
                    FROM users ORDER BY user_id""",
                g.uid,
                g.uid,
            ),
        )

    @app.post("/people/<int:uid>/follow")
    @login_required
    def follow(uid):
        if g.data.get("action") == "delete":
            db().execute(
                "DELETE FROM follows WHERE follower_id=%s AND followee_id=%s",
                (g.uid, positive(uid)),
            )
        else:
            db().execute(
                "INSERT INTO follows(follower_id,followee_id) VALUES (%s,%s)",
                (g.uid, positive(uid)),
            )
        return done("/people")

    @app.get("/feed")
    @login_required
    def feed():
        return page(
            "feed",
            events=rows(
                """SELECT a.*,u.nickname,m.title
                    FROM follows f
                    JOIN users u ON u.user_id=f.followee_id
                    JOIN LATERAL (
                        SELECT act.user_id,act.movie_id,act.created_at,act.kind,act.stars,act.body
                        FROM activities act
                        WHERE act.user_id=f.followee_id
                        ORDER BY act.created_at DESC,act.movie_id DESC,act.kind
                        LIMIT 50
                    ) a ON true
                    JOIN movies m ON m.movie_id=a.movie_id
                    WHERE f.follower_id=%s
                    ORDER BY a.created_at DESC,a.movie_id DESC,a.user_id,a.kind LIMIT 50""",
                g.uid,
            ),
        )

    @app.get("/me")
    @login_required
    def me():
        records = rows(
            """WITH touched AS (
                    SELECT movie_id FROM marks WHERE user_id=%s
                    UNION
                    SELECT movie_id FROM ratings WHERE user_id=%s
                    UNION
                    SELECT movie_id FROM reviews WHERE user_id=%s
                )
                SELECT m.movie_id,m.title,k.status,r.stars,v.body
                FROM touched t
                JOIN movies m USING (movie_id)
                LEFT JOIN marks k ON k.movie_id=m.movie_id AND k.user_id=%s
                LEFT JOIN ratings r ON r.movie_id=m.movie_id AND r.user_id=%s
                LEFT JOIN reviews v ON v.movie_id=m.movie_id AND v.user_id=%s
                ORDER BY greatest(k.updated_at,r.updated_at,v.updated_at) DESC,m.movie_id""",
            g.uid,
            g.uid,
            g.uid,
            g.uid,
            g.uid,
            g.uid,
        )
        lists = rows("SELECT * FROM movie_lists WHERE owner_id=%s ORDER BY created_at DESC", g.uid)
        return page("me", records=records, lists=lists)

    @app.get("/lists")
    def lists():
        return page(
            "lists",
            lists=rows(
                """SELECT l.*,u.nickname,count(i.movie_id) AS n FROM movie_lists l
                    JOIN users u ON u.user_id=l.owner_id LEFT JOIN list_items i USING(list_id)
                    GROUP BY l.list_id,u.nickname ORDER BY l.created_at DESC,l.list_id"""
            ),
        )

    @app.post("/lists")
    @login_required
    def new_list():
        item = one(
            """INSERT INTO movie_lists(owner_id,name,description) VALUES (%s,%s,%s) RETURNING list_id""",
            g.uid,
            field("name", 80),
            field("description", 500, optional=True),
        )
        return done(f"/lists/{item['list_id']}", **item)

    @app.get("/lists/<int:lid>")
    def view_list(lid):
        info = one(
            """SELECT l.*,u.nickname FROM movie_lists l JOIN users u ON l.owner_id=u.user_id
                    WHERE list_id=%s""",
            positive(lid),
        )
        if not info:
            abort(404)
        items = rows(
            """SELECT i.*,m.title FROM list_items i JOIN movies m USING(movie_id)
                        WHERE list_id=%s ORDER BY added_at,movie_id""",
            lid,
        )
        options = (
            rows(
                """SELECT movie_id,title FROM movies m WHERE NOT EXISTS
                          (SELECT 1 FROM list_items WHERE list_id=%s AND movie_id=m.movie_id)
                          ORDER BY movie_id""",
                lid,
            )
            if info["owner_id"] == g.uid
            else []
        )
        return page("list", info=info, entries=items, options=options)

    @app.post("/lists/<int:lid>/<action>")
    @login_required
    def manage(lid, action):
        if action not in ("add", "remove", "delete"):
            abort(404)
        owner = one(
            "SELECT owner_id FROM movie_lists WHERE list_id=%s FOR UPDATE",
            positive(lid),
        )
        if not owner:
            abort(404, "片单不存在")
        if owner["owner_id"] != g.uid:
            abort(403, "只能管理自己的片单")
        if action == "delete":
            db().execute("DELETE FROM movie_lists WHERE list_id=%s", (lid,))
            return done("/lists")
        mid = positive(g.data.get("movie_id"))
        if action == "add":
            db().execute(
                "INSERT INTO list_items(list_id,movie_id,note) VALUES (%s,%s,%s)",
                (lid, mid, field("note", 300, optional=True)),
            )
        else:
            db().execute("DELETE FROM list_items WHERE list_id=%s AND movie_id=%s", (lid, mid))
        return done(f"/lists/{lid}")

    return app
