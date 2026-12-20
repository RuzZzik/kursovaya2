from io import BytesIO

from fastapi.testclient import TestClient
from openpyxl import Workbook
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.main import app
from app.models import AssetStatusHistory, Audit, SourceVersion, User
from app.services.generator import generate
from app.services.imports import COLUMNS, csv_bytes, parse
from app.services.files import managed_path, source_dir


def example():
    return generate(count=1)[0].model_dump(mode="json", include=set(COLUMNS))


def test_roles_sessions_and_csrf(database, client_for):
    guest = TestClient(app)
    assert guest.get("/api/assets").status_code == 401
    data = {"username": "student", "password": "long-password-123", "email": "student@test.invalid"}
    assert guest.post("/auth/register", json=data).status_code == 403
    guest.headers.update({"x-csrf-token": guest.get("/auth/session").json()["csrf"]})
    assert guest.post("/auth/register", json=data | {"role": "admin"}).status_code == 422
    assert guest.post("/auth/register", json=data).json()["role"] == "planner"
    assert guest.post("/auth/login", json={"username": "student", "password": "wrong"}).status_code == 401
    approver = client_for("approver")
    admin = client_for("admin")
    assert approver.post("/api/assets", json=example()).status_code == 403
    assert admin.post("/api/assets", json=example()).status_code == 403
    with Session(database) as db:
        user = db.scalar(select(User).where(User.username == "approver"))
        user.is_active = False
        db.commit()
    assert approver.get("/api/assets").status_code == 401
    assert admin.post("/auth/logout").status_code == 200
    assert admin.get("/api/assets").status_code == 401


def test_repeated_login_attempts_are_limited(database):
    client = TestClient(app)
    client.headers.update({"x-csrf-token": client.get("/auth/session").json()["csrf"]})
    for _ in range(8):
        assert client.post("/auth/login", json={"username": "unknown", "password": "wrong"}).status_code == 401
    assert client.post("/auth/login", json={"username": "unknown", "password": "wrong"}).status_code == 429


def test_asset_crud_history_filters_and_inspection(database, client_for):
    planner = client_for("planner")
    data = example()
    created = planner.post("/api/assets", json=data)
    assert created.status_code == 201, created.text
    key = created.json()["id"]
    assert planner.post("/api/assets", json=data).status_code == 409
    updated = planner.patch(f"/api/assets/{key}", json={"version_no": 1, "changes": {"name": "Проверка-1"}})
    assert updated.status_code == 200, updated.text
    assert updated.json()["version_no"] == 2
    assert planner.patch(f"/api/assets/{key}", json={"version_no": 1, "changes": {"name": "Устаревшая"}}).status_code == 409
    inspection = planner.post(f"/api/assets/{key}/inspections", json={
        "version_no": 2, "inspection_date": "2026-01-02", "condition_state": "working", "condition_score": 4,
        "note": "Состояние подтверждено повторным осмотром",
    })
    assert inspection.status_code == 200, inspection.text
    filtered = planner.get("/api/assets", params={"q": "Проверка", "category": data["category"], "page_size": 1, "sort": "name"})
    assert filtered.status_code == 200, filtered.text
    assert filtered.json()["total"] == 1
    assert planner.get("/api/assets", params={"sort": "password_hash"}).status_code == 422
    assert planner.get(f"/api/assets/{key}").json()["inspections"][0]["score"] == 4
    with Session(database) as db:
        revisions = list(db.scalars(select(AssetStatusHistory).order_by(AssetStatusHistory.version_no)))
        assert [row.version_no for row in revisions] == [1, 2, 3]
        assert revisions[0].snapshot["name"] == data["name"]
        assert {entry.action for entry in db.scalars(select(Audit))} >= {"create", "edit", "inspection"}


def test_import_conflicts_versions_and_idor(database, client_for):
    planner = client_for("planner")
    other = client_for("planner", username="other")
    data = example()
    blob = csv_bytes([data])

    def upload(content, name="equipment.csv"):
        response = planner.post("/api/imports", data={"logical_key": "equipment"}, files={"file": (name, content)})
        assert response.status_code == 201, response.text
        return response.json()

    first = upload(blob)
    assert first["status"] == "preview"
    key = first["id"]
    assert other.get(f"/api/imports/{key}").status_code == 404
    assert other.post(f"/api/imports/{key}/confirm").status_code == 404
    assert planner.post(f"/api/imports/{key}/confirm").json()["status"] == "confirmed"
    assert planner.post(f"/api/imports/{key}/confirm").json()["status"] == "confirmed"
    assert upload(blob)["status"] == "duplicate"
    conflict = upload(csv_bytes([data | {"name": "Конфликт"}]))
    assert conflict["source"]["version"] == 2 and conflict["status"] == "rejected"
    assert "name" in conflict["errors"][0]["message"]
    bad = upload(csv_bytes([data | {"mass_kg": "-1", "purchase_date": "wrong"}]))
    assert bad["status"] == "rejected" and bad["errors"][0]["row"] == 2
    assert planner.post("/api/imports", data={"logical_key": "equipment"},
                        files={"file": ("../equipment.csv", blob)}).status_code == 422
    with Session(database) as db:
        source = db.get(SourceVersion, first["source"]["id"])
        ciphertext = managed_path(source_dir(), source.encrypted_ref).read_bytes()
        assert ciphertext != blob and len(ciphertext) == len(blob) + 28
        assert source.sha256 != source.encrypted_sha256
        assert source.last_accessed_at is not None


def test_xlsx_and_wrong_columns(database, client_for):
    planner = client_for("planner")
    book = Workbook()
    sheet = book.active
    sheet.append(list(COLUMNS))
    data = example()
    sheet.append([data[key] for key in COLUMNS])
    output = BytesIO()
    book.save(output)
    uploaded = planner.post("/api/imports", data={"logical_key": "book"}, files={"file": ("input.xlsx", output.getvalue())})
    assert uploaded.status_code == 201 and uploaded.json()["status"] == "preview", uploaded.text
    sheet.cell(2, 3, "=1+2")
    output = BytesIO()
    book.save(output)
    _, errors = parse(output.getvalue(), ".xlsx")
    assert "Формулы" in errors[0][1]
    _, errors = parse(b"foo,bar\n1,2", ".csv")
    assert errors[0][0] == 1
