from secrets import token_urlsafe
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from app.config import settings
from app.db import engine_for
from app.main import app
from app.services.auth import Registration, create_user
from app.services.inventory import seed_catalogs


@pytest.fixture
def database(monkeypatch, tmp_path):
    cfg = settings()
    test_dsn = cfg.test_database_url
    if not test_dsn:
        pytest.skip("Не задан TEST_DATABASE_URL для отдельной PostgreSQL БД")
    test_url = make_url(test_dsn)
    if not test_url.database or any(
        test_url.database == make_url(url).database for url in (cfg.database_url, cfg.restore_database_url) if url
    ):
        pytest.fail("Для проверок требуется отдельная тестовая БД.")
    engine = engine_for(test_dsn)
    schema = f"test_{uuid4().hex}"
    try:
        with engine.begin() as connection:
            connection.execute(text(f'CREATE SCHEMA "{schema}"'))
    except OperationalError:
        pytest.skip("Тестовая PostgreSQL недоступна")
    url = test_url.update_query_dict({"options": f"-csearch_path={schema}"}).render_as_string(hide_password=False)
    monkeypatch.setattr(cfg, "database_url", url)
    monkeypatch.setattr(cfg, "app_data_dir", tmp_path)
    monkeypatch.setattr(cfg, "file_encryption_key", token_urlsafe(32))
    monkeypatch.setattr(cfg, "backup_encryption_key", token_urlsafe(32))
    isolated = engine_for(url)
    try:
        command.upgrade(Config("alembic.ini"), "head")
        with Session(isolated) as db:
            seed_catalogs(db)
            db.commit()
        yield isolated
    finally:
        isolated.dispose()
        with engine.begin() as connection:
            connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))


@pytest.fixture
def account(database):
    def make(role, username=None):
        username = username or role
        with Session(database) as db:
            user = create_user(db, Registration(username=username, email=f"{username}@test.invalid",
                                                password="test-password-123"), role)
            db.flush()
            key = user.id
            db.commit()
            return key
    return make


@pytest.fixture
def client_for(account):
    def sign_in(role, *, username=None):
        username = username or role
        account(role, username)
        client = TestClient(app)
        csrf = client.get("/auth/session").json()["csrf"]
        reply = client.post("/auth/login", json={"username": username, "password": "test-password-123"},
                            headers={"x-csrf-token": csrf})
        assert reply.status_code == 200, reply.text
        client.headers.update({"x-csrf-token": reply.json()["csrf"]})
        return client
    return sign_in
