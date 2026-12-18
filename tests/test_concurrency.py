"""用独立连接控制提交顺序，观察实际的请求、锁等待和页面快照。"""

from concurrent.futures import ThreadPoolExecutor
from threading import Event
from time import monotonic, sleep

import pytest

import app as web


@pytest.fixture
def sessions(pair):
    first, second = pair
    login = second.post("/account/login", username="alice", password="测试密码_1234")
    assert login["user_id"] == first.uid
    return first, second


def overlap(db, monkeypatch, first, second, expected_sql):
    """在第一个请求写入后、提交前暂停，确认第二个请求确实在等它。"""
    written, release = Event(), Event()
    done = web.done
    holder = None

    def pause_before_commit(*args, **kwargs):
        nonlocal holder
        if not written.is_set():
            holder = web.db().info.backend_pid
            written.set()
            assert release.wait(15)
        return done(*args, **kwargs)

    monkeypatch.setattr(web, "done", pause_before_commit)
    with ThreadPoolExecutor(2) as pool:
        a = pool.submit(first)
        try:
            assert written.wait(5)
            b = pool.submit(second)
            deadline = monotonic() + 5
            while monotonic() < deadline:
                waiting = db.execute(
                    """SELECT query FROM pg_stat_activity
                       WHERE datname=current_database() AND %s=ANY(pg_blocking_pids(pid))""",
                    (holder,),
                ).fetchone()
                if waiting:
                    assert expected_sql in waiting[0]
                    break
                if b.done():
                    pytest.fail(f"第二个请求没有等待就完成了：{b.result()}")
                sleep(0.01)
            else:
                pytest.fail("未观察到预期的锁等待")
        finally:
            release.set()
        a.result(timeout=5)
        b.result(timeout=5)


def test_rating_upsert_waits(sessions, db, monkeypatch):
    a, b = sessions
    url = "/movies/1/rating"
    overlap(
        db, monkeypatch, lambda: a.post(url, stars=3), lambda: b.post(url, stars=5), "ON CONFLICT"
    )
    page = b.get("/movies/1")
    assert page["mine"]["stars"] == 5
    film = page["film"]
    assert (film["votes"], film["star3"], film["star4"], film["star5"]) == (3, 0, 1, 2)
    assert float(film["avg_stars"]) == pytest.approx(14 / 3)


@pytest.mark.parametrize("delete_first", [True, False], ids=["delete-first", "add-first"])
def test_list_delete_and_add(sessions, db, monkeypatch, delete_first):
    a, b = sessions
    lid = a.post("/lists", name="周末")["list_id"]
    url = f"/lists/{lid}"

    def delete():
        return a.post(url + "/delete")

    def add():
        return b.post(url + "/add", 404 if delete_first else 200, movie_id=1)

    first, second = (delete, add) if delete_first else (add, delete)
    overlap(db, monkeypatch, first, second, "FOR UPDATE")
    a.get(url, 404)
    assert not db.execute("SELECT 1 FROM list_items WHERE list_id=%s", (lid,)).fetchone()
    assert db.execute("SELECT 1 FROM movies WHERE movie_id=1").fetchone()


def test_detail_uses_one_snapshot(client, db, monkeypatch):
    # 在读完电影统计、尚未读取短评时，用另一个连接把河岸的五星改为一星。
    original = web.one

    def read_then_edit(sql, *args):
        row = original(sql, *args)
        if "FROM movie_catalog" in sql:
            assert db.execute(
                "UPDATE ratings SET stars=1 WHERE movie_id=1 AND user_id=1 AND stars=5"
            ).rowcount == 1
        return row

    def detail():
        page = client.get("/movies/1")
        author = next(r for r in page["comments"] if r["user_id"] == 1)
        return float(page["film"]["avg_stars"]), author["stars"]

    with monkeypatch.context() as patch:
        patch.setattr(web, "one", read_then_edit)
        assert detail() == (4.5, 5)
    assert detail() == (2.5, 1)
