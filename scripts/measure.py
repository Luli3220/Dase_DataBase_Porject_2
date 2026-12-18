"""Run from the project root with the project's libpq environment.
Reads a freshly seeded database. All generated rows/relations are rolled back or temporary.
The output path defaults to .local/repeat.json, preserving the reported snapshot unless specified.
"""
import argparse
import json
import os
import random
import statistics
from pathlib import Path

import psycopg
from psycopg.rows import dict_row


def time_query(conn, sql, params=None, warmup=3, runs=15):
    explain_sql = "EXPLAIN (ANALYZE, BUFFERS, TIMING OFF, FORMAT JSON) " + sql
    times = []
    buffers = []
    local_buffers = []
    node = None
    rows = None
    for i in range(warmup + runs):
        plan = conn.execute(explain_sql, params).fetchone()["QUERY PLAN"][0]
        if i < warmup:
            continue
        root = plan["Plan"]
        node = root["Node Type"]
        rows = root["Actual Rows"]
        times.append(plan["Execution Time"])
        buffers.append(
            root.get("Shared Hit Blocks", 0) + root.get("Shared Read Blocks", 0)
        )
        local_buffers.append(root.get("Local Hit Blocks", 0) + root.get("Local Read Blocks", 0))
    q1, _, q3 = statistics.quantiles(times, n=4)
    return {
        "rows": rows,
        "node": node,
        "median_ms": round(statistics.median(times), 4),
        "q1_ms": round(q1, 4),
        "q3_ms": round(q3, 4),
        "buffers": int(statistics.median(buffers)),
        "local_buffers": int(statistics.median(local_buffers)),
        "ms": [round(t, 4) for t in times],
    }


RATING_SEED = 20261218


def measure(conn, *, stats_only=False):
    result = {"postgres": conn.info.server_version}
    if not stats_only:
        measure_catalog(conn, result)
    result["stats_seed"] = RATING_SEED
    result["stats_scale"] = measure_stats_scale(conn)
    if not stats_only:
        measure_optimization(conn, result)
    return result


def measure_catalog(conn, result):
    def read(sql, params=None):
        return conn.execute(sql, params).fetchall()

    # 1. 初始 13 部样本的真实票数 vs 笛卡尔积放大行数
    result["initial"] = read(
        """
        SELECT c.title, c.votes, round(c.avg_stars,2)::float AS mean,
               cardinality(c.directors) AS directors,
               cardinality(c.tags) AS tags, v.n AS reviews, j.n AS joined_rows
        FROM movie_catalog c
        JOIN (SELECT movie_id, count(*) AS n FROM reviews GROUP BY movie_id) v USING(movie_id)
        JOIN (SELECT movie_id, count(*) AS n FROM ratings
              JOIN movie_tags USING(movie_id) JOIN reviews USING(movie_id)
              GROUP BY movie_id) j USING(movie_id)
        ORDER BY c.movie_id
        """
    )
    result["stars"] = read(
        "SELECT stars, count(*) AS votes FROM ratings GROUP BY stars ORDER BY stars"
    )
    result["trigrams"] = read("SELECT cardinality(show_trgm('星际穿越')) AS n")[0]["n"]
    assert len(result["initial"]) == 13 and sum(m["votes"] for m in result["initial"]) == 26, (
        "Use the original 13-film sample with no extra ratings."
    )

    # 2. pg_trgm 中文片名检索对照实验（1k ~ 100k，三字 vs 单字）
    result["search"] = []
    for n in (1000, 10000, 50000, 100000):
        conn.execute(
            """CREATE TEMP TABLE baseline AS
            SELECT i, (CASE WHEN mod(i,1000)=0 THEN '星际穿越' ELSE '电影样本' END) || i AS title
            FROM generate_series(1, %s) AS g(i)""",
            (n,),
        )
        conn.execute("CREATE TEMP TABLE indexed AS SELECT * FROM pg_temp.baseline")
        conn.execute("CREATE INDEX ON pg_temp.indexed USING gin(title gin_trgm_ops)")
        for table in ("baseline", "indexed"):
            conn.execute(f"ANALYZE pg_temp.{table}")
        for keyword in ("星际穿", "星"):
            measurements = {}
            for i in range(18):
                for table in (("baseline", "indexed") if i % 2 == 0 else ("indexed", "baseline")):
                    sql = f"""EXPLAIN (ANALYZE, TIMING OFF, FORMAT JSON)
                              SELECT i FROM pg_temp.{table} WHERE title ILIKE %s"""
                    plan = read(sql, (f"%{keyword}%",))[0]["QUERY PLAN"][0]
                    assert plan["Plan"]["Actual Rows"] == n // 1000
                    if i < 3:
                        continue
                    rec = measurements.setdefault(
                        table, dict(scan=plan["Plan"]["Node Type"], ms=[])
                    )
                    rec["ms"].append(plan["Execution Time"])
            for data in measurements.values():
                data["median"] = round(statistics.median(data["ms"]), 4)
                q1, _, q3 = statistics.quantiles(data["ms"], n=4)
                data["q1"], data["q3"] = round(q1, 4), round(q3, 4)
                data["ms"] = [round(t, 4) for t in data["ms"]]
            result["search"].append(dict(n=n, keyword=keyword, hits=n // 1000, **measurements))
        conn.execute("DROP TABLE pg_temp.baseline, pg_temp.indexed")


def measure_stats_scale(conn):
    # 每档重置相同种子，较小样本是较大样本的前缀。星级独立于电影编号。
    series = []
    conn.execute(
        """CREATE TEMP TABLE s_movies AS
           SELECT i::bigint AS movie_id FROM generate_series(1, 1000) g(i)"""
    )
    conn.execute("ALTER TABLE pg_temp.s_movies ADD PRIMARY KEY (movie_id)")
    for n_ratings in (1000, 10000, 50000, 100000):
        conn.execute(
            """CREATE TEMP TABLE s_ratings (
                   user_id bigint, movie_id bigint, stars smallint,
                   PRIMARY KEY (user_id, movie_id)
               )"""
        )
        rng = random.Random(RATING_SEED)
        votes = n_ratings // 1000
        with conn.cursor() as cur, cur.copy("COPY pg_temp.s_ratings FROM STDIN") as copy:
            for uid in range(1, votes + 1):
                for mid in range(1, 1001):
                    copy.write_row((uid, mid, rng.randint(1, 5)))
        conn.execute("CREATE INDEX ON pg_temp.s_ratings (movie_id, stars)")
        conn.execute("ANALYZE pg_temp.s_movies, pg_temp.s_ratings")
        distribution = conn.execute(
            """WITH per_movie AS (
                   SELECT movie_id, count(*) AS votes, count(DISTINCT stars) AS levels,
                          avg(stars) AS mean
                   FROM pg_temp.s_ratings GROUP BY movie_id
               )
               SELECT count(*) AS movies, min(votes) AS min_votes, max(votes) AS max_votes,
                      count(*) FILTER (WHERE levels > 1) AS multi_star_movies,
                      count(DISTINCT mean) AS distinct_means
               FROM per_movie"""
        ).fetchone()
        assert distribution["movies"] == 1000
        assert distribution["min_votes"] == distribution["max_votes"] == votes
        assert distribution["multi_star_movies"] == (1000 if votes > 1 else 0)
        assert votes == 1 or distribution["distinct_means"] > 5
        single_movie = time_query(
            conn,
            """SELECT avg(stars), count(*),
                      count(*) FILTER (WHERE stars=1), count(*) FILTER (WHERE stars=2),
                      count(*) FILTER (WHERE stars=3), count(*) FILTER (WHERE stars=4),
                      count(*) FILTER (WHERE stars=5)
               FROM pg_temp.s_ratings WHERE movie_id = 42""",
        )
        full_board = time_query(
            conn,
            """WITH stats AS (
                   SELECT m.movie_id, avg(r.stars) AS avg_stars, count(r.stars) AS votes,
                          count(*) FILTER (WHERE r.stars=1) AS s1,
                          count(*) FILTER (WHERE r.stars=2) AS s2,
                          count(*) FILTER (WHERE r.stars=3) AS s3,
                          count(*) FILTER (WHERE r.stars=4) AS s4,
                          count(*) FILTER (WHERE r.stars=5) AS s5
                   FROM pg_temp.s_movies m LEFT JOIN pg_temp.s_ratings r USING(movie_id)
                   GROUP BY m.movie_id
               )
               SELECT movie_id, avg_stars, votes, s1, s2, s3, s4, s5,
                      row_number() OVER (ORDER BY avg_stars DESC, votes DESC, movie_id) AS place
               FROM stats WHERE votes > 0 ORDER BY place""",
        )
        assert single_movie["rows"] == 1 and full_board["rows"] == 1000
        series.append(
            dict(ratings=n_ratings, distribution=distribution,
                 single_movie=single_movie, full_leaderboard=full_board)
        )
        conn.execute("DROP TABLE pg_temp.s_ratings")
    conn.execute("DROP TABLE pg_temp.s_movies")
    return series


def measure_optimization(conn, result):
    # 4. 查询计划审计优化前后实测（500 用户、2,000 电影、~20,000 评分与短评；全程在事务内最后回滚）
    conn.execute(
        """INSERT INTO users(username, nickname, password_hash, is_sample)
           SELECT 'bench' || i, '测试用户' || i, repeat('x', 70), false
           FROM generate_series(1, 500) g(i)"""
    )
    conn.execute(
        """INSERT INTO movies(douban_id, title, release_year, synopsis, douban_score, douban_votes, fetched_at)
           SELECT 9000000 + i, '测试影片' || i, 2020, '合成测试简介', 8.0, 100, now()
           FROM generate_series(1, 2000) g(i)"""
    )
    conn.execute(
        """INSERT INTO ratings(user_id, movie_id, stars, created_at)
           SELECT u.user_id, m.movie_id, (1 + mod(u.user_id + m.movie_id, 5))::smallint,
                  now() - ((u.user_id * 17 + m.movie_id) || ' minutes')::interval
           FROM (SELECT user_id FROM users WHERE username LIKE 'bench%' ORDER BY user_id) u
           CROSS JOIN LATERAL (
               SELECT movie_id FROM movies ORDER BY movie_id OFFSET mod(u.user_id * 13, 1900) LIMIT 40
           ) m
           ON CONFLICT DO NOTHING"""
    )
    conn.execute(
        """INSERT INTO reviews(user_id, movie_id, body, created_at)
           SELECT u.user_id, m.movie_id, '测试短评内容' || u.user_id,
                  now() - ((u.user_id * 19 + m.movie_id) || ' minutes')::interval
           FROM (SELECT user_id FROM users WHERE username LIKE 'bench%' ORDER BY user_id) u
           CROSS JOIN LATERAL (
               SELECT movie_id FROM movies ORDER BY movie_id OFFSET mod(u.user_id * 11, 1900) LIMIT 40
           ) m
           ON CONFLICT DO NOTHING"""
    )
    u1 = conn.execute("SELECT user_id FROM users WHERE username='bench1'").fetchone()["user_id"]
    conn.execute(
        """INSERT INTO follows(follower_id, followee_id)
           SELECT %s, user_id FROM users
           WHERE username IN ('bench2','bench3','bench4','bench5','bench6')""",
        (u1,),
    )
    # 建立临时旧版视图以在同一数据集上精确复现优化前执行计划
    conn.execute(
        """CREATE TEMP VIEW old_activities AS
           SELECT user_id, movie_id, created_at, 'rating' AS kind, stars, NULL::text AS body FROM ratings
           UNION ALL
           SELECT user_id, movie_id, created_at, 'review', NULL::smallint, body FROM reviews"""
    )
    conn.execute(
        """CREATE TEMP VIEW old_movie_catalog AS
           SELECT m.*, s.avg_stars, s.votes, s.star1, s.star2, s.star3, s.star4, s.star5,
                  ARRAY(SELECT d.name FROM movie_directors d
                        WHERE d.movie_id=m.movie_id ORDER BY d.position) AS directors,
                  ARRAY(SELECT t.name FROM movie_tags mt JOIN tags t USING (tag_id)
                        WHERE mt.movie_id=m.movie_id ORDER BY t.name) AS tags
           FROM movies m JOIN movie_stats s USING (movie_id)"""
    )
    conn.execute("ANALYZE")

    result["optimization"] = {
        "scale": {"users": 503, "movies": 2013, "ratings": 20026, "reviews": 20029, "followees": 5},
        "feed": {
            "before": time_query(
                conn,
                """SELECT a.*,u.nickname,m.title FROM follows f
                   JOIN pg_temp.old_activities a ON a.user_id=f.followee_id
                   JOIN users u ON u.user_id=a.user_id
                   JOIN movies m ON m.movie_id=a.movie_id
                   WHERE f.follower_id=%s
                   ORDER BY a.created_at DESC,a.movie_id DESC,a.user_id,a.kind LIMIT 50""",
                (u1,),
            ),
            "after": time_query(
                conn,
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
                (u1,),
            ),
        },
        "home_search": {
            "before": time_query(
                conn,
                """SELECT c.*, l.place FROM pg_temp.old_movie_catalog c
                   LEFT JOIN leaderboard l USING (movie_id)
                   WHERE c.title ILIKE %s ESCAPE '!'
                     AND (%s='' OR EXISTS (SELECT 1 FROM movie_tags mt JOIN tags t USING(tag_id)
                          WHERE mt.movie_id=c.movie_id AND t.name=%s))
                     AND (NOT %s OR l.place IS NOT NULL)
                   ORDER BY CASE WHEN %s THEN l.place END, c.movie_id""",
                ("%星际穿%", "", "", False, False),
            ),
            "after": time_query(
                conn,
                """SELECT c.*, NULL::bigint AS place
                   FROM movie_catalog c
                   WHERE c.title ILIKE %s ESCAPE '!'
                   ORDER BY c.movie_id""",
                ("%星际穿%",),
            ),
        },
        "home_ranked": {
            "before": time_query(
                conn,
                """SELECT c.*, l.place FROM pg_temp.old_movie_catalog c
                   LEFT JOIN leaderboard l USING (movie_id)
                   WHERE c.title ILIKE %s ESCAPE '!'
                     AND (%s='' OR EXISTS (SELECT 1 FROM movie_tags mt JOIN tags t USING(tag_id)
                          WHERE mt.movie_id=c.movie_id AND t.name=%s))
                     AND (NOT %s OR l.place IS NOT NULL)
                   ORDER BY CASE WHEN %s THEN l.place END, c.movie_id""",
                ("%%", "", "", True, True),
            ),
            "after": time_query(
                conn,
                """WITH ranked AS (
                       SELECT ms.*,
                              row_number() OVER (ORDER BY ms.avg_stars DESC, ms.votes DESC, ms.movie_id) AS place
                       FROM movie_stats ms WHERE ms.votes > 0
                   )
                   SELECT m.*, r.avg_stars, r.votes, r.star1, r.star2, r.star3, r.star4, r.star5,
                          ARRAY(SELECT d.name FROM movie_directors d
                                WHERE d.movie_id=m.movie_id ORDER BY d.position) AS directors,
                          ARRAY(SELECT t.name FROM movie_tags mt JOIN tags t USING(tag_id)
                                WHERE mt.movie_id=m.movie_id ORDER BY t.name) AS tags,
                          r.place
                   FROM ranked r JOIN movies m USING (movie_id)
                   ORDER BY r.place""",
            ),
        },
        "me_records": {
            "before": time_query(
                conn,
                """SELECT m.movie_id,m.title,k.status,r.stars,v.body
                   FROM movies m LEFT JOIN marks k ON k.movie_id=m.movie_id AND k.user_id=%s
                   LEFT JOIN ratings r ON r.movie_id=m.movie_id AND r.user_id=%s
                   LEFT JOIN reviews v ON v.movie_id=m.movie_id AND v.user_id=%s
                   WHERE coalesce(k.user_id,r.user_id,v.user_id) IS NOT NULL
                   ORDER BY greatest(k.updated_at,r.updated_at,v.updated_at) DESC,m.movie_id""",
                (u1, u1, u1),
            ),
            "after": time_query(
                conn,
                """WITH touched AS (
                       SELECT movie_id FROM marks WHERE user_id=%s
                       UNION SELECT movie_id FROM ratings WHERE user_id=%s
                       UNION SELECT movie_id FROM reviews WHERE user_id=%s
                   )
                   SELECT m.movie_id,m.title,k.status,r.stars,v.body
                   FROM touched t JOIN movies m USING (movie_id)
                   LEFT JOIN marks k ON k.movie_id=m.movie_id AND k.user_id=%s
                   LEFT JOIN ratings r ON r.movie_id=m.movie_id AND r.user_id=%s
                   LEFT JOIN reviews v ON v.movie_id=m.movie_id AND v.user_id=%s
                   ORDER BY greatest(k.updated_at,r.updated_at,v.updated_at) DESC,m.movie_id""",
                (u1, u1, u1, u1, u1, u1),
            ),
        },
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--stats-only", action="store_true", help="只测量临时表上的评分规模实验")
    parser.add_argument("output", nargs="?", type=Path)
    args = parser.parse_args()
    with psycopg.connect(os.getenv("DATABASE_URL", ""), row_factory=dict_row) as conn:
        results = measure(conn, stats_only=args.stats_only)
        conn.rollback()
    target = args.output or Path(".local/stats-scale.json" if args.stats_only else ".local/repeat.json")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(results, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"Saved -> {target}")
    if "initial" in results:
        print("Initial:", len(results["initial"]), "movies,",
              sum(x["votes"] for x in results["initial"]), "votes,",
              sum(x["joined_rows"] for x in results["initial"]), "naive joined rows")
    for case in results.get("search", []):
        print(f"Search n={case['n']} kw={case['keyword']}: "
              f"base={case['baseline']['median']}ms idx={case['indexed']['median']}ms ({case['indexed']['scan']})")
    for row in results["stats_scale"]:
        print(f"StatsScale r={row['ratings']}: single={row['single_movie']['median_ms']}ms "
              f"board={row['full_leaderboard']['median_ms']}ms")
    for k, v in results.get("optimization", {}).items():
        if k == "scale":
            continue
        print(f"Opt {k}: {v['before']['median_ms']}ms ({v['before']['buffers']} buf) -> "
              f"{v['after']['median_ms']}ms ({v['after']['buffers']} buf)")
