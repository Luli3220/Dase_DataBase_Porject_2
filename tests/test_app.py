import pytest
from bs4 import BeautifulSoup
from scripts.seed import load


def test_guest_search_rank(client):
    assert [m["title"] for m in client.get("/?q=星&tag=科幻")["films"]] == ["星际穿越"]
    assert len(client.get("/?tag=科幻")["films"]) == 3
    for q in ("_", "%25", "%27%20OR%201=1--"):
        assert not client.get("/?q=" + q)["films"]
    top = client.get("/?sort=top")["films"]
    assert [m["place"] for m in top] == list(range(1, 14))
    assert [float(m["avg_stars"]) for m in top] == sorted(
        [float(m["avg_stars"]) for m in top], reverse=True
    )
    # 榜单加类型筛选应保留全站名次，而非重新编号 1..N
    sci_top = client.get("/?sort=top&tag=科幻")["films"]
    assert len(sci_top) == 3 and sci_top[0]["place"] > 1
    zootopia = next(m for m in client.get("/?q=疯狂动物城")["films"])
    assert zootopia["directors"] == ["拜伦·霍华德", "瑞奇·摩尔"]
    detail = client.get("/movies/1")
    assert len(detail["comments"]) == 3 and len(detail["film"]["tags"]) == 2
    assert next(r for r in detail["comments"] if r["nickname"] == "豆瓣榜单摘句")["stars"] is None
    client.get("/movies/999", 404)
    client.get("/me", 401)
    client.post("/movies/1/rating", 401, stars=5)


def test_account(client, db):
    uid = client.register("Test_01")
    me_data = client.get("/me")
    assert me_data["viewer"]["username"] == "test_01"
    assert me_data["viewer"]["created_at"]
    assert "test_01" in client.http.get("/me").text
    hashed = db.execute("SELECT password_hash FROM users WHERE user_id=%s", (uid,)).fetchone()[0]
    assert hashed.startswith("scrypt:") and "测试密码" not in hashed
    client.post("/account/logout")
    client.get("/me", 401)
    client.post("/account/register", 409, username="test_01", nickname="重复", password="password")
    client.post("/account/login", 401, username="test_01", password="wrong")
    client.post("/account/login", 401, username="_river", password="anything")
    assert (
        client.post("/account/login", username="TEST_01", password="测试密码_1234")["user_id"]
        == uid
    )
    assert client.http.post("/account/logout", json={}).status_code == 403


def test_rating_review_mark_independent(pair, db, movies):
    a, b = pair
    root = "/movies/1"
    for invalid in [0, 6, 2.5, True, None, ""]:
        a.post(root + "/rating", 400, stars=invalid)
    a.post(root + "/mark", status="want")
    for n in [1, 3, 5]:
        a.post(root + "/rating", stars=n)
        film = a.get(root)["film"]
        assert film["votes"] == 3 and float(film["avg_stars"]) == pytest.approx((9 + n) / 3)
    a.post(root + "/review", body="第一版")
    a.post(root + "/review", body="修改版")
    ts_before = db.execute(
        "SELECT updated_at FROM reviews WHERE user_id=%s AND movie_id=1", (a.uid,)
    ).fetchone()[0]
    # 同值重复提交不应触发无意义更新时间写入
    a.post(root + "/review", body="修改版")
    ts_after = db.execute(
        "SELECT updated_at FROM reviews WHERE user_id=%s AND movie_id=1", (a.uid,)
    ).fetchone()[0]
    assert ts_after == ts_before
    a.post(root + "/review", 400, body="   ")
    b.post(root + "/review", action="delete", user_id=a.uid)
    b.post(root + "/rating", action="delete", user_id=a.uid)
    load(db, movies)
    assert a.get(root)["mine"] == dict(body="修改版", stars=5, status="want")
    assert len(a.get("/me")["records"]) == 1
    a.post(root + "/rating", action="delete")
    assert a.get(root)["film"]["votes"] == 2
    assert a.get(root)["mine"]["body"] == "修改版"
    a.post(root + "/review", action="delete")
    assert a.get("/me")["records"][0]["status"] == "want"
    a.post(root + "/mark", action="delete")
    assert not a.get("/me")["records"]


def test_likes_and_cascade(pair, db):
    a, b = pair
    a.post("/movies/1/review", body="有用吗")
    route = f"/movies/1/likes/{a.uid}"
    a.post(route, 400)
    b.post(route)
    b.post(route, 409)

    def likes():
        return next(c["likes"] for c in b.get("/movies/1")["comments"] if c["user_id"] == a.uid)

    assert likes() == 1
    b.post(route, action="delete")
    assert likes() == 0
    b.post(route)
    a.post("/movies/1/review", body="改写")
    assert likes() == 1
    a.post("/movies/1/review", action="delete")
    assert db.execute("SELECT count(*) FROM review_likes").fetchone() == (0,)
    b.post(route, 404)


def test_follows_and_feed(pair):
    a, b = pair
    a.post(f"/people/{a.uid}/follow", 400)
    route = f"/people/{b.uid}/follow"
    a.post(route)
    a.post(route, 409)
    assert [p["user_id"] for p in b.get("/people")["people"] if p["fan"]] == [a.uid]
    assert [p["user_id"] for p in a.get("/people")["people"] if p["following"]] == [b.uid]
    b.post("/movies/1/rating", stars=1)
    b.post("/movies/2/review", body="收到")
    b.post("/movies/1/rating", stars=4)
    events = a.get("/feed")["events"]
    assert len(events) == 2 and events[0]["body"] == "收到" and events[1]["stars"] == 4
    b.post("/movies/1/rating", action="delete")
    assert len(a.get("/feed")["events"]) == 1
    a.post(route, action="delete")
    assert not a.get("/feed")["events"]


def test_list_permissions_and_cascade(pair, db):
    a, b = pair
    lid = a.post("/lists", name="周末", description="一起看")["list_id"]
    url = f"/lists/{lid}"
    for mid in [1, 2]:
        a.post(url + "/add", movie_id=mid, note="推荐")
    a.post(url + "/add", 409, movie_id=1)
    for action in ("add", "remove", "delete"):
        b.post(url + "/" + action, 403, movie_id=3)
    a.post(url + "/unknown", 404)
    a.post("/lists/99999/delete", 404)
    assert b.get(url)["entries"][1]["note"] == "推荐"
    assert len(a.get("/me")["lists"]) == 1
    assert a.http.get(url).status_code == 200
    a.post(url + "/remove", movie_id=2)
    assert b.get("/lists")["lists"][0]["n"] == 1
    a.post(url + "/delete")
    b.get(url, 404)
    assert db.execute("SELECT count(*) FROM list_items").fetchone() == (0,)
    assert db.execute("SELECT count(*) FROM movies").fetchone() == (13,)


def test_html_flow_and_escaping(app):
    http = app.test_client()

    def submit(path, action, **payload):
        soup = BeautifulSoup(http.get(path).data, "html.parser", from_encoding="utf-8")
        csrf = soup.find("form", action=action).find("input", {"name": "csrf"})["value"]
        return http.post(action, data=dict(csrf=csrf, **payload), follow_redirects=True)

    assert (
        submit(
            "/account", "/account/register", username="reader", nickname="观众", password="password"
        ).status_code
        == 200
    )
    r = submit("/movies/1", "/movies/1/review", body="<script>1</script>")
    assert "&lt;script&gt;1&lt;/script&gt;" in r.text and "<script>" not in r.text
    for path in ["/", "/?sort=top", "/lists", "/people", "/feed", "/me", "/movies/1"]:
        assert http.get(path).status_code == 200
    assert http.get("/movies/404").status_code == 404
