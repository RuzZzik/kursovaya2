from datetime import timedelta
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import select, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from app.config import settings
from app.db import engine_for
from app.models import AssetRow, SourceVersion
from app.models.administration import BackupRecord
from app.services.backup import backup_dir
from app.services.common import now
from app.services.files import managed_path
from app.services.imports import csv_bytes
from app.services.lifecycle import retention
from test_planning import D, demo_asset


@pytest.fixture
def isolated_restore(database, monkeypatch):
    cfg = settings()
    base_url = cfg.restore_database_url
    if not base_url:
        pytest.skip("Не задана изолированная БД восстановления.")
    if make_url(base_url).database in {make_url(cfg.database_url).database, make_url(cfg.test_database_url).database}:
        pytest.fail("База восстановления должна быть отдельной.")
    root = engine_for(base_url)
    schema = f"restore_{uuid4().hex}"
    try:
        with root.begin() as conn:
            conn.execute(text(f'CREATE SCHEMA "{schema}"'))
    except OperationalError:
        pytest.skip("База восстановления недоступна.")
    url = make_url(base_url).update_query_dict({"options": f"-csearch_path={schema}"}).render_as_string(hide_password=False)
    monkeypatch.setattr(cfg, "database_url", url)
    command.upgrade(Config("alembic.ini"), "head")
    monkeypatch.setattr(cfg, "database_url", database.url.render_as_string(hide_password=False))
    monkeypatch.setattr(cfg, "restore_database_url", url)
    target = engine_for(url)
    try:
        yield target
    finally:
        target.dispose()
        with root.begin() as conn:
            conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))


def post_preview(planner, name):
    response = planner.post(D + "/imports", data={"logical_key": name}, files={"file": (f"{name}.csv", csv_bytes([demo_asset(name)]))})
    assert response.status_code == 201 and response.json()["status"] == "preview", response.text
    return response.json()


def action(planner, admin, kind, key, requested):
    response = planner.post(D + "/lifecycle", json={"kind": kind, "object_id": key, "action": requested, "reason": "Учебная проверка"})
    assert response.status_code == 201, response.text
    return admin.post(f"{D}/admin/lifecycle/{response.json()['id']}/decision", json={"approved": True})


def test_retention_approved_delete_settings_roles_and_source_access(database, client_for):
    admin = client_for("admin")
    planner = client_for("planner")
    for route in ("/data-quality", "/lifecycle", "/admin", "/admin?tab=backups", "/admin?tab=settings", "/admin?tab=catalogs"):
        response = admin.get(route)
        assert response.status_code == 200, (route, response.text)
    admin_record = admin.get(D + "/admin/users").json()[0]
    assert admin.patch(f"{D}/admin/users/{admin_record['id']}", json={"role": "planner", "is_active": True}).status_code == 409
    assert planner.get(D + "/admin/backups").status_code == 403
    assert planner.get("/admin").status_code == 403
    one = post_preview(planner, "source-one")["source"]["id"]
    linked = post_preview(planner, "linked")
    assert planner.post(f"{D}/imports/{linked['id']}/confirm").status_code == 200
    before = planner.get(D + "/quality").json()
    assert before["versions"] == 2 and before["sizes"]["files_bytes"] > 0
    assert planner.post(f"{D}/sources/{one}/download", json={}).status_code == 200
    after = planner.get(D + "/quality").json()
    assert any(item["last_accessed_at"] for item in after["files"] if item["id"] == one)
    assert action(planner, admin, "source", one, "delete").status_code == 409
    assert action(planner, admin, "source", linked["source"]["id"], "archive").status_code == 200
    assert action(planner, admin, "source", linked["source"]["id"], "delete").status_code == 409
    assert admin.put(D + "/admin/retention", json={"category": "csv", "archive_days": 4, "delete_days": 5}).status_code == 200
    with Session(database) as db:
        future = now() + timedelta(days=6)
        assert retention(db, future)["archived"] == 1
        assert db.get(SourceVersion, one).archived_at is not None
        db.get(SourceVersion, one).last_accessed_at = now() - timedelta(days=8)
        db.commit()
    assert admin.put(D + "/admin/retention", json={"category": "csv", "archive_days": 4, "delete_days": 5, "enabled": False}).status_code == 200
    requests = admin.get(D + "/lifecycle").json()
    pending = next(item for item in requests if item["object_id"] == one and item["status"] == "pending")
    deletion = admin.post(f"{D}/admin/lifecycle/{pending['id']}/decision", json={"approved": True})
    assert deletion.status_code == 200, deletion.text
    assert admin.post(D + "/admin/storage", json={"cost_per_gb_month": 3, "kwh_per_gb_month": ".1", "source": "Учебное моделирование"}).status_code == 200
    measured = admin.post(D + "/admin/storage/snapshot", json={})
    assert measured.status_code == 200 and measured.json()["postgres_bytes"] > 0, measured.text
    updated = admin.get(D + "/quality").json()
    assert updated["sizes"]["files_bytes"] < before["sizes"]["files_bytes"]
    assert updated["estimates"]["files_bytes"]["cost"] is not None
    assert admin.get("/data-quality").status_code == 200


def test_full_incremental_restore_and_integrity(database, isolated_restore, client_for, monkeypatch):
    admin = client_for("admin")
    planner = client_for("planner")
    kept = post_preview(planner, "kept")["source"]["id"]
    removed = post_preview(planner, "removed")["source"]["id"]
    mutable = planner.post(D + "/assets", json=demo_asset("CHANGE")).json()
    delete_me = planner.post(D + "/assets", json=demo_asset("DELETE")).json()
    full = admin.post(D + "/admin/backups", json={"kind": "full"})
    assert full.status_code == 201, full.text
    full_data = full.json()
    assert "assets" in full_data["summary"]["tables"] and full_data["summary"]["files"] == 2
    assert planner.patch(f"{D}/assets/{mutable['id']}", json={"version_no": 1, "changes": {"name": "Проверка изменения"}}).status_code == 200
    assert action(planner, admin, "asset", delete_me["id"], "archive").status_code == 200
    assert action(planner, admin, "asset", delete_me["id"], "delete").status_code == 200
    assert action(planner, admin, "source", removed, "archive").status_code == 200
    assert action(planner, admin, "source", removed, "delete").status_code == 200
    added = post_preview(planner, "added")["source"]["id"]
    incremental = admin.post(D + "/admin/backups", json={"kind": "incremental"})
    assert incremental.status_code == 201, incremental.text
    record = incremental.json()
    assert record["parent_id"] == full_data["id"]
    assert record["summary"]["files"] == record["summary"]["deleted_files"] == 1
    assert "assets" in record["summary"]["tables"] and "users" not in record["summary"]["tables"]
    key = record["id"]
    assert admin.post(f"{D}/admin/backups/{key}/verify", json={}).status_code == 200
    restored = admin.post(f"{D}/admin/backups/{key}/restore", json={})
    assert restored.status_code == 200, restored.text
    proof = restored.json()["restore_result"]
    assert proof["verified_files"] == 2 and proof["verified_tables"] > 20
    with Session(isolated_restore) as db:
        assert db.get(AssetRow, mutable["id"]).name == "Проверка изменения"
        assert db.get(AssetRow, delete_me["id"]) is None
        assert db.get(SourceVersion, removed).lifecycle_status == "deleted"
        refs = {db.get(SourceVersion, item).encrypted_ref for item in (kept, added)}
        directory = settings().app_data_dir / "restores" / proof["artifact_directory"]
        assert {file.name for file in directory.iterdir()} == refs
    assert admin.post(f"{D}/admin/backups/{key}/restore", json={}).status_code == 409
    with monkeypatch.context() as override:
        override.setattr(settings(), "backup_encryption_key", "D" * 43)
        assert admin.post(f"{D}/admin/backups/{key}/verify", json={}).status_code == 409
    with Session(database) as db:
        row = db.get(BackupRecord, key)
        artifact = managed_path(backup_dir(), row.file_ref)
        content = artifact.read_bytes()
        artifact.write_bytes(content[:-1] + bytes([content[-1] ^ 1]))
    assert admin.post(f"{D}/admin/backups/{key}/verify", json={}).status_code == 409
    artifact.write_bytes(content)
    assert admin.post(f"{D}/admin/backups/{key}/verify", json={}).status_code == 200
    with Session(database) as db:
        leaf = db.get(BackupRecord, key)
        leaf.parent_id = None
        db.commit()
    assert admin.post(f"{D}/admin/backups/{key}/verify", json={}).status_code == 409
    with Session(database) as db:
        leaf = db.get(BackupRecord, key)
        leaf.parent_id = full_data["id"]
        leaf.schema_version = "incompatible"
        db.commit()
    assert admin.post(f"{D}/admin/backups/{key}/verify", json={}).status_code == 409
