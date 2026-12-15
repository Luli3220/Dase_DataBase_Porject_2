"""一次事务导入。只更新预留的演示账号，不覆盖注册用户的任何记录。"""

import argparse
import json
import os
from pathlib import Path

import psycopg

DATA = Path(__file__).resolve().parents[1] / "data" / "movies.json"
NAMES = {"_river": "河岸", "_reed": "芦苇", "_quote": "豆瓣榜单摘句"}


def load(conn, movies):
    with conn.transaction(), conn.cursor() as cur:
        actors = {}
        for key, nick in NAMES.items():
            cur.execute(
                """INSERT INTO users(username,nickname,is_sample) VALUES (%s,%s,true)
                        ON CONFLICT(username) DO UPDATE SET nickname=excluded.nickname
                        RETURNING user_id""",
                (key, nick),
            )
            actors[key] = cur.fetchone()[0]

        seen = set()
        for movie in movies:
            sid = movie["douban_id"]
            if sid in seen or not all(movie[k] for k in ("directors", "tags", "samples")):
                raise ValueError(f"{sid} 重复或缺少导演、标签、示例互动")
            seen.add(sid)
            cur.execute(
                """
                INSERT INTO movies(douban_id,title,release_year,synopsis,douban_score,douban_votes,fetched_at)
                VALUES (%(douban_id)s,%(title)s,%(release_year)s,%(synopsis)s,
                        %(douban_score)s,%(douban_votes)s,%(fetched_at)s)
                ON CONFLICT(douban_id) DO UPDATE SET
                    title=excluded.title, release_year=excluded.release_year, synopsis=excluded.synopsis,
                    douban_score=excluded.douban_score, douban_votes=excluded.douban_votes,
                    fetched_at=excluded.fetched_at RETURNING movie_id""",
                movie,
            )
            mid = cur.fetchone()[0]
            cur.execute("DELETE FROM movie_directors WHERE movie_id=%s", (mid,))
            cur.executemany(
                "INSERT INTO movie_directors VALUES (%s,%s,%s)",
                [(mid, i, n) for i, n in enumerate(movie["directors"], 1)],
            )
            cur.execute("DELETE FROM movie_tags WHERE movie_id=%s", (mid,))
            for tag in movie["tags"]:
                cur.execute("INSERT INTO tags(name) VALUES (%s) ON CONFLICT DO NOTHING", (tag,))
                cur.execute(
                    "INSERT INTO movie_tags SELECT %s,tag_id FROM tags WHERE name=%s", (mid, tag)
                )

            if movie.get("chart_quote"):
                cur.execute(
                    """INSERT INTO reviews(user_id,movie_id,body) VALUES (%s,%s,%s)
                            ON CONFLICT(user_id,movie_id) DO UPDATE SET body=excluded.body
                            WHERE reviews.body IS DISTINCT FROM excluded.body""",
                    (actors["_quote"], mid, movie["chart_quote"]),
                )
            for sample in movie["samples"]:
                if (
                    sample["username"] not in ("_river", "_reed")
                    or type(sample["stars"]) is not int
                ):
                    raise ValueError(f"{sid} 需使用演示用户和整数星级")
                uid = actors[sample["username"]]
                cur.execute(
                    """INSERT INTO ratings(user_id,movie_id,stars) VALUES (%s,%s,%s)
                            ON CONFLICT(user_id,movie_id) DO UPDATE SET stars=excluded.stars
                            WHERE ratings.stars IS DISTINCT FROM excluded.stars""",
                    (uid, mid, sample["stars"]),
                )
                cur.execute(
                    """INSERT INTO reviews(user_id,movie_id,body) VALUES (%s,%s,%s)
                            ON CONFLICT(user_id,movie_id) DO UPDATE SET body=excluded.body
                            WHERE reviews.body IS DISTINCT FROM excluded.body""",
                    (uid, mid, sample["body"]),
                )


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("path", nargs="?", default=DATA, type=Path)
    movies = json.loads(parser.parse_args().path.read_text(encoding="utf-8"))["movies"]
    with psycopg.connect(os.getenv("DATABASE_URL", "")) as conn:
        load(conn, movies)
    print(f"已提交 {len(movies)} 部电影及关联数据")


if __name__ == "__main__":
    main()
