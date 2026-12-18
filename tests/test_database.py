from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import psycopg
import pytest

from scripts.seed import load
from scripts.crawl import parse


def test_offline_parser():
    html = """<ol class="grid_view"><li><div class="hd"><a href="https://movie.douban.com/subject/123/">
    <span class="title"> 片名 </span></a></div><div class="bd"><p>导演: 甲 A / Chris Columbus 主演: 丙<br>
    2000 / 地区 / 剧情 动画 剧情</p><div><span class="rating_num">9.1</span> <span>103人评价</span>
    </div></div></li></ol>"""
    result = parse(html, {"123": ["简介", 3, "短评甲", 5, "短评乙"]}, "2026-12-12T00:00:00Z")[0]
    assert result["title"] == "片名" and result["directors"] == ["甲", "Chris Columbus"]
    assert result["tags"] == ["剧情", "动画"] and result["douban_votes"] == 103
    with pytest.raises(ValueError):
        parse("<html></html>", {"123": []}, "2026-12-12T00:00:00Z")


def test_sample_coverage(db, movies):
    """逐片核对样本，避免总量正确却有影片缺少互动，或把榜单摘句当作一票。"""
    films = db.execute(
        """SELECT douban_id, directors, tags, votes, avg_stars,
                  (SELECT count(*) FROM reviews r WHERE r.movie_id=c.movie_id)
           FROM movie_catalog c ORDER BY movie_id"""
    ).fetchall()
    assert len(films) == len(movies) == 13
    for (sid, directors, tags, votes, mean, reviews), source in zip(films, movies):
        assert sid == source["douban_id"] and directors == source["directors"]
        assert set(tags) == set(source["tags"]) and 2 <= len(tags) <= 4
        assert votes == 2 and mean * votes == sum(s["stars"] for s in source["samples"])
        assert reviews == votes + bool(source["chart_quote"])
    assert db.execute("SELECT count(*) FROM tags").fetchone() == (15,)
    assert db.execute(
        "SELECT count(*) FROM ratings JOIN movie_tags USING(movie_id) JOIN reviews USING(movie_id)"
    ).fetchone() == (172,)


def test_import_repeat_and_rollback(db, movies):
    db.execute("INSERT INTO review_likes VALUES(1,1,2)")
    before = db.execute("SELECT * FROM ratings ORDER BY user_id,movie_id").fetchall()
    load(db, movies)
    assert db.execute("SELECT * FROM ratings ORDER BY user_id,movie_id").fetchall() == before
    assert db.execute("SELECT count(*),sum(votes) FROM movie_stats").fetchone() == (13, 26)
    assert db.execute("SELECT count(*),sum(likes) FROM review_details").fetchone() == (29, 1)
    assert db.execute(
        "SELECT count(*) FROM movie_directors WHERE position > 1"
    ).fetchone() == (3,)
    assert db.execute(
        "SELECT directors FROM movie_catalog WHERE douban_id=25662329"
    ).fetchone() == (["拜伦·霍华德", "瑞奇·摩尔"],)
    assert db.execute(
        "SELECT count(*) FROM movie_catalog WHERE cardinality(tags)=0 OR cardinality(directors)=0"
    ).fetchone() == (0,)
    movies[0]["title"] = "必须回滚"
    movies[-1]["samples"][1]["stars"] = 6
    with pytest.raises(psycopg.errors.CheckViolation):
        load(db, movies)
    assert db.execute("SELECT title FROM movies WHERE movie_id=1").fetchone()[0] == "肖申克的救赎"


@pytest.mark.parametrize(
    "statement,state",
    [
        ("INSERT INTO ratings VALUES (1,1,5)", "23505"),
        ("UPDATE ratings SET stars=0 WHERE movie_id=1", "23514"),
        ("UPDATE ratings SET stars=6 WHERE movie_id=1", "23514"),
        ("UPDATE ratings SET stars=NULL WHERE movie_id=1", "23502"),
        ("INSERT INTO follows VALUES(1,1)", "23514"),
        ("INSERT INTO follows VALUES(2,1),(2,1)", "23505"),
        ("INSERT INTO follows VALUES(1,999)", "23503"),
        ("INSERT INTO review_likes VALUES(1,1,1)", "23514"),
        ("INSERT INTO review_likes VALUES(1,1,2),(1,1,2)", "23505"),
        ("INSERT INTO review_likes VALUES(1,999,2)", "23503"),
        ("INSERT INTO marks VALUES(1,1,'bad')", "23514"),
        ("UPDATE reviews SET body='　 '", "23514"),
        ("INSERT INTO movie_tags VALUES(1,1)", "23505"),
        ("INSERT INTO users(username,nickname,is_sample) VALUES('_river','重名',true)", "23505"),
        ("INSERT INTO users(username,nickname) VALUES('no_pass','无密码')", "23514"),
        ("DELETE FROM tags WHERE name='剧情'", "23503"),
        (
            "INSERT INTO ratings(user_id,movie_id,stars,created_at,updated_at) "
            "VALUES(3,1,5,now(),now()-interval '1 second')",
            "23514",
        ),
        (
            "INSERT INTO reviews(user_id,movie_id,body,created_at,updated_at) "
            "VALUES(3,4,'逆序时间',now(),now()-interval '1 second')",
            "23514",
        ),
        ("INSERT INTO movie_directors VALUES(1,0,'零序导演')", "23514"),
        (
            "INSERT INTO movies(douban_id,title,release_year,synopsis,douban_score,douban_votes,fetched_at) "
            "VALUES(99,'过早电影',1800,'简介',8.0,1,now())",
            "23514",
        ),
    ],
)
def test_database_rejects(db, statement, state):
    with pytest.raises(psycopg.IntegrityError) as err:
        db.execute(statement)
    assert err.value.sqlstate == state


def test_stats_and_last_removal(db):
    def stats():
        return db.execute(
            "SELECT avg_stars,votes,star1,star2,star3,star4,star5 FROM movie_stats WHERE movie_id=1"
        ).fetchone()

    db.execute("DELETE FROM ratings WHERE movie_id=1")
    assert stats() == (None, 0, 0, 0, 0, 0, 0)
    assert not db.execute("SELECT 1 FROM leaderboard WHERE movie_id=1").fetchone()
    db.execute("INSERT INTO ratings VALUES(1,1,1),(2,1,5)")
    assert stats() == (3, 2, 1, 0, 0, 0, 1)
    db.execute("UPDATE ratings SET stars=2 WHERE movie_id=1 AND user_id=1")
    assert stats() == (3.5, 2, 0, 1, 0, 0, 1)
    db.execute("DELETE FROM ratings WHERE movie_id=1 AND user_id=1")
    assert stats() == (5, 1, 0, 0, 0, 0, 1)
    assert db.execute("SELECT place FROM leaderboard WHERE movie_id=1").fetchone() == (3,)


def test_chinese_title_index(db):
    # 小表正常可能顺序扫描。仅在本事务中检查规划器是否存在可用索引路径。
    with db.transaction():
        assert db.execute("SELECT cardinality(show_trgm('星际穿越'))").fetchone()[0] > 0
        db.execute("SET LOCAL enable_seqscan = off")
        query = "SELECT title FROM movies WHERE title ILIKE '%星际穿%' ESCAPE '!'"
        plan = db.execute("EXPLAIN " + query).fetchall()
        assert any("movies_title_trgm" in line for (line,) in plan)
        assert db.execute(query).fetchall() == [("星际穿越",)]


def test_core_index_plans(db):
    """回归校验：防止视图类型强转或驱动方向错误导致核心索引被优化器绕过。"""
    with db.transaction():
        db.execute("SET LOCAL enable_seqscan = off")
        feed_plan = "\n".join(
            line
            for (line,) in db.execute(
                """EXPLAIN
                SELECT a.*,u.nickname,m.title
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
                WHERE f.follower_id=1
                ORDER BY a.created_at DESC,a.movie_id DESC,a.user_id,a.kind LIMIT 50"""
            ).fetchall()
        )
        assert "ratings_by_author" in feed_plan
        assert "reviews_by_author" in feed_plan
        assert "Seq Scan" not in feed_plan

        tag_plan = "\n".join(
            line
            for (line,) in db.execute(
                "EXPLAIN SELECT movie_id FROM movie_tags JOIN tags USING(tag_id) WHERE name='科幻'"
            ).fetchall()
        )
        assert "movie_tags_by_tag" in tag_plan

        detail_plan = "\n".join(
            line
            for (line,) in db.execute(
                "EXPLAIN SELECT * FROM movie_catalog WHERE movie_id=1"
            ).fetchall()
        )
        assert "ratings_by_movie" in detail_plan

        comments_plan = "\n".join(
            line
            for (line,) in db.execute(
                "EXPLAIN SELECT * FROM review_details WHERE movie_id=1 ORDER BY created_at DESC, user_id"
            ).fetchall()
        )
        assert "reviews_by_movie" in comments_plan
        assert "review_likes_pkey" in comments_plan

        fans_plan = "\n".join(
            line
            for (line,) in db.execute(
                "EXPLAIN SELECT follower_id FROM follows WHERE followee_id=1"
            ).fetchall()
        )
        assert "follows_by_followee" in fans_plan


def test_triggers_and_user_cascade(db):
    created_before, updated_before = db.execute(
        "SELECT created_at, updated_at FROM ratings WHERE user_id=1 AND movie_id=1"
    ).fetchone()
    db.execute(
        "UPDATE ratings SET stars=3, created_at=created_at - interval '1 day' "
        "WHERE user_id=1 AND movie_id=1"
    )
    created_after, updated_after = db.execute(
        "SELECT created_at, updated_at FROM ratings WHERE user_id=1 AND movie_id=1"
    ).fetchone()
    assert created_after == created_before
    assert updated_after >= updated_before

    # 保留一组与待删用户无关的记录，覆盖七张关联表，并共用同一部电影。
    db.execute("INSERT INTO marks VALUES(1,1,'want')")
    db.execute("INSERT INTO review_likes VALUES(1,1,2)")
    db.execute("INSERT INTO follows VALUES(1,2)")
    kept = db.execute(
        "INSERT INTO movie_lists(owner_id,name) VALUES(1,'保留片单') RETURNING list_id"
    ).fetchone()[0]
    db.execute("INSERT INTO list_items(list_id,movie_id) VALUES(%s,1)", (kept,))

    def snapshot():
        return {
            table: db.execute(f"SELECT * FROM {table} ORDER BY 1,2,3").fetchall()
            for table in ("users", "marks", "ratings", "reviews", "review_likes",
                          "follows", "movie_lists", "list_items")
        }

    before = snapshot()

    # 创建临时注册用户并写入全套社区记录，验证删用户级联清理无残留
    uid = db.execute(
        "INSERT INTO users(username,nickname,password_hash) VALUES('temp_u','临时',repeat('x',64)) RETURNING user_id"
    ).fetchone()[0]
    db.execute("INSERT INTO marks(user_id,movie_id,status) VALUES(%s,1,'watched')", (uid,))
    db.execute("INSERT INTO ratings(user_id,movie_id,stars) VALUES(%s,1,4)", (uid,))
    db.execute("INSERT INTO reviews(user_id,movie_id,body) VALUES(%s,1,'短评')", (uid,))
    db.execute("INSERT INTO review_likes(author_id,movie_id,voter_id) VALUES(%s,1,2)", (uid,))
    db.execute("INSERT INTO review_likes(author_id,movie_id,voter_id) VALUES(1,1,%s)", (uid,))
    db.execute("INSERT INTO follows(follower_id,followee_id) VALUES(%s,1),(2,%s)", (uid, uid))
    lid = db.execute(
        "INSERT INTO movie_lists(owner_id,name) VALUES(%s,'个人单') RETURNING list_id", (uid,)
    ).fetchone()[0]
    db.execute("INSERT INTO list_items(list_id,movie_id,note) VALUES(%s,1,'推荐')", (lid,))

    db.execute("DELETE FROM users WHERE user_id=%s", (uid,))
    for sql in (
        "SELECT count(*) FROM marks WHERE user_id=%s",
        "SELECT count(*) FROM ratings WHERE user_id=%s",
        "SELECT count(*) FROM reviews WHERE user_id=%s",
        "SELECT count(*) FROM review_likes WHERE author_id=%s OR voter_id=%s",
        "SELECT count(*) FROM follows WHERE follower_id=%s OR followee_id=%s",
        "SELECT count(*) FROM movie_lists WHERE owner_id=%s",
    ):
        params = (uid, uid) if sql.count("%s") == 2 else (uid,)
        assert db.execute(sql, params).fetchone() == (0,)
    assert db.execute("SELECT count(*) FROM list_items WHERE list_id=%s", (lid,)).fetchone() == (0,)
    assert snapshot() == before


def test_concurrent_rating(db, dsn):
    db.execute("DELETE FROM ratings WHERE movie_id=1")
    ready = Barrier(2, timeout=10)

    def vote(score):
        with psycopg.connect(dsn, autocommit=True) as conn:
            ready.wait()
            try:
                conn.execute("INSERT INTO ratings VALUES(1,1,%s)", (score,))
                return "inserted"
            except psycopg.errors.UniqueViolation:
                return "duplicate"

    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(vote, [3, 4])) == ["duplicate", "inserted"]
    assert db.execute("SELECT votes FROM movie_stats WHERE movie_id=1").fetchone() == (1,)


def test_concurrent_like_and_follow(db, dsn):
    for table, sql in (
        ("review_likes", "INSERT INTO review_likes(author_id,movie_id,voter_id) VALUES(1,1,2)"),
        ("follows", "INSERT INTO follows(follower_id,followee_id) VALUES(2,1)"),
    ):
        ready = Barrier(2, timeout=10)

        def act(_):
            with psycopg.connect(dsn, autocommit=True) as conn:
                ready.wait()
                try:
                    conn.execute(sql)
                    return "inserted"
                except psycopg.errors.UniqueViolation:
                    return "duplicate"

        with ThreadPoolExecutor(2) as pool:
            assert sorted(pool.map(act, [0, 1])) == ["duplicate", "inserted"]
        assert db.execute(f"SELECT count(*) FROM {table}").fetchone() == (1,)
