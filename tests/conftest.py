"""仅在随机创建的测试库中清表，绝不对配置指向的原库执行清表。"""

import json
import os
import uuid
from pathlib import Path

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import make_conninfo

from app import create_app
from scripts.seed import load, DATA


@pytest.fixture(scope="session")
def dsn():
    base = os.environ.get("DATABASE_URL", "")
    name = "nd_test_" + uuid.uuid4().hex
    target = make_conninfo(base, dbname=name)
    with psycopg.connect(base, autocommit=True) as admin:
        # template0 可能采用与演示库不同的 LC_CTYPE，影响中文三元组。
        collate, ctype = admin.execute(
            "SELECT datcollate,datctype FROM pg_database WHERE datname=current_database()"
        ).fetchone()
        admin.execute(
            sql.SQL(
                "CREATE DATABASE {} TEMPLATE template0 ENCODING 'UTF8' LC_COLLATE {} LC_CTYPE {}"
            ).format(sql.Identifier(name), sql.Literal(collate), sql.Literal(ctype))
        )
        try:
            with psycopg.connect(target, autocommit=True) as conn:
                conn.execute(
                    (Path(__file__).parents[1] / "db/schema.sql").read_text(encoding="utf-8")
                )
            yield target
        finally:
            admin.execute(sql.SQL("DROP DATABASE {}").format(sql.Identifier(name)))


@pytest.fixture
def movies():
    return json.loads(DATA.read_text(encoding="utf-8"))["movies"]


@pytest.fixture
def db(dsn, movies):
    with psycopg.connect(dsn, autocommit=True) as conn:
        assert conn.info.dbname.startswith("nd_test_")
        conn.execute("TRUNCATE movies, users, tags RESTART IDENTITY CASCADE")
        load(conn, movies)
        yield conn


@pytest.fixture
def app(dsn, db):
    return create_app({"TESTING": True, "DATABASE_URL": dsn})


class Client:
    def __init__(self, app):
        self.http = app.test_client()
        self.token = self.get("/account")["csrf"]

    def get(self, path, status=200):
        response = self.http.get(path, headers={"Accept": "application/json"})
        assert response.status_code == status, response.text
        return response.json

    def post(self, path, expected=200, **payload):
        response = self.http.post(path, json=payload, headers={"X-CSRF-Token": self.token})
        assert response.status_code == expected, response.text
        if expected == 200:
            self.token = response.json["csrf"]
        return response.json

    def register(self, username):
        return self.post(
            "/account/register", username=username, nickname=username, password="测试密码_1234"
        )["user_id"]


@pytest.fixture
def client(app):
    return Client(app)


@pytest.fixture
def pair(app):
    a, b = Client(app), Client(app)
    a.uid, b.uid = a.register("Alice"), b.register("Bob")
    return a, b
