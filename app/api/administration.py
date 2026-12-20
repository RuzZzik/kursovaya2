from typing import Literal

from fastapi import APIRouter, Depends, Query
from pydantic import Field
from sqlalchemy import delete, func, select

from app.models import Category, Department, Location, SourceVersion, User, WebSession
from app.models.administration import BackupRecord, GlobalMethod, LifecycleRequest, RetentionRule
from app.models.planning import ContractorRow
from app.services.auth import Admin, Db, LoggedIn, Registration, create_user, public_user, require_csrf
from app.services.backup import create_backup, output, verify_backup
from app.services.common import ADMIN_LOCK, PLANNING_LOCK, audit, fail, lock, now
from app.services.contractors import from_catalogue, write_terms
from app.services.domain import Contractor, Method, Money, Positive, Schema
from app.services.imports import raw_source
from app.services.lifecycle import (
    LifecycleDecision, LifecycleInput, RetentionInput, StorageInput, decide_action, put_rule, quality,
    request_action, retention, set_storage, storage_snapshot,
)
from app.services.planning import current_method, get_row, json_data, save_method
from app.services.exports import file_response

router = APIRouter(prefix="/api", tags=["Хранение и администрирование"])
csrf = [Depends(require_csrf)]
ROLES = Literal["planner", "approver", "admin"]
CATALOGS = {"categories": Category, "departments": Department, "locations": Location}


class RoleUpdate(Schema):
    role: ROLES
    is_active: bool


class NewAccount(Registration):
    role: ROLES = "planner"


class CatalogUpsert(Schema):
    code: str = Field(pattern=r"^[a-z0-9_-]+$", min_length=1, max_length=80)
    name: str = Field(min_length=1, max_length=150)
    version_no: int | None = Field(default=None, ge=1)
    normative_months: int | None = Field(default=None, gt=0, le=360)
    reference_kwh: Positive | None = None
    reference_maintenance: Money | None = None


class ContractorInput(Schema):
    code: str = Field(pattern=r"^[a-z0-9_-]+$", min_length=1, max_length=80)
    description: str = Field(default="", max_length=500)
    verified_until: str
    terms: Contractor


class BackupInput(Schema):
    kind: Literal["full", "incremental"]


def lifecycle_output(row: LifecycleRequest):
    return {"id": row.id, "kind": row.kind, "object_id": row.object_id, "action": row.action, "status": row.status,
            "reason": row.reason, "actor_id": row.actor_id, "date": row.created_at.isoformat(),
            "decided_by": row.decided_by, "comment": row.comment}


@router.get("/admin/users")
def users(db: Db, user: Admin):
    return [public_user(row) | {"email": row.email} for row in db.scalars(select(User).order_by(User.username))]


@router.post("/admin/users", status_code=201, dependencies=csrf)
def add_user(body: NewAccount, db: Db, user: Admin):
    row = create_user(db, body, body.role)
    audit(db, user.id, "create_user", "user", row.id, role=row.role)
    db.commit()
    return public_user(row)


@router.patch("/admin/users/{key}", dependencies=csrf)
def roles(key: int, body: RoleUpdate, db: Db, user: Admin):
    lock(db)
    lock(db, ADMIN_LOCK, shared=False)
    row = get_row(db, User, key, "Пользователь", locked=True)
    if row.is_active and row.role == "admin" and (body.role != "admin" or not body.is_active):
        active = db.scalar(select(func.count(User.id)).where(User.is_active.is_(True), User.role == "admin"))
        if active <= 1:
            fail(409, "Нельзя заблокировать или понизить последнего активного администратора.")
    old = row.role
    row.role, row.is_active = body.role, body.is_active
    if not row.is_active or old != row.role:
        db.execute(delete(WebSession).where(WebSession.user_id == row.id))
    audit(db, user.id, "change_role", "user", row.id, from_role=old, role=row.role, is_active=row.is_active)
    db.commit()
    return public_user(row)


@router.put("/admin/catalogs/{name}", dependencies=csrf)
def upsert_catalog(name: Literal["categories", "locations", "departments"], body: CatalogUpsert, db: Db, user: Admin):
    lock(db)
    lock(db, PLANNING_LOCK, shared=False)
    table = CATALOGS[name]
    row = db.get(table, body.code)
    if row and row.version_no != body.version_no:
        fail(409, "Укажите текущую версию справочника.")
    if not row and body.version_no is not None:
        fail(404, "Запись справочника не найдена.")
    if not row:
        row = table(code=body.code, version_no=0)
        db.add(row)
    row.name = body.name
    row.version_no += 1
    if table is Category:
        if not body.normative_months or not body.reference_kwh or not body.reference_maintenance:
            fail(422, "Для категории укажите срок и положительные нормы энергии и обслуживания.")
        row.normative_months = body.normative_months
        row.reference_kwh = body.reference_kwh
        row.reference_maintenance = body.reference_maintenance
    audit(db, user.id, "update_catalog", name, body.code, version=row.version_no)
    db.commit()
    return {"code": row.code, "name": row.name, "version_no": row.version_no}


@router.get("/admin/contractors")
def contractors(db: Db, user: Admin):
    return [item.model_dump(mode="json") for item in from_catalogue(db)]


@router.put("/admin/contractors", dependencies=csrf)
def contractor_write(body: ContractorInput, db: Db, user: Admin):
    from datetime import date

    try:
        until = date.fromisoformat(body.verified_until)
    except ValueError:
        fail(422, "Укажите дату подтверждения допуска в формате ГГГГ-ММ-ДД.")
    lock(db)
    lock(db, PLANNING_LOCK, shared=False)
    terms = body.terms
    if not set(terms.rates) <= set(db.scalars(select(Category.code))) or not terms.locations <= set(db.scalars(select(Location.code))):
        fail(422, "Проверьте коды категорий и площадок исполнителя.")
    row = db.scalar(select(ContractorRow).where(ContractorRow.code == body.code).with_for_update())
    if row and (row.id != terms.id or row.version_no != terms.version_no):
        fail(409, "Версия исполнителя изменилась.")
    if row is None:
        if terms.id != 0:
            fail(422, "При создании исполнителя укажите id 0.")
        row = ContractorRow(code=body.code, version_no=0)
        db.add(row)
    row.name, row.active, row.description = terms.name, terms.active, body.description
    row.admitted_until, row.verified_until = terms.admitted_until, until
    row.version_no += 1
    db.flush()
    write_terms(db, row, terms)
    audit(db, user.id, "update_contractor", "contractor", row.id, version=row.version_no)
    db.commit()
    return {"id": row.id, "version_no": row.version_no}


@router.get("/admin/method")
def method_get(db: Db, user: Admin):
    return current_method(db).model_dump(mode="json")


@router.put("/admin/method", dependencies=csrf)
def method_put(data: Method, db: Db, user: Admin):
    lock(db)
    lock(db, PLANNING_LOCK, shared=False)
    version = save_method(db, user.id, data)
    active = db.get(GlobalMethod, 1)
    if active:
        active.methodology_id = version.id
    else:
        db.add(GlobalMethod(id=1, methodology_id=version.id))
    audit(db, user.id, "update_methodology", "methodology", version.id)
    db.commit()
    return {"id": version.id}


@router.get("/quality")
def quality_get(db: Db, user: LoggedIn, age_days: int = Query(180, ge=1, le=36500)):
    return json_data(quality(db, age_days))


@router.post("/admin/storage", dependencies=csrf)
def storage_set(body: StorageInput, db: Db, user: Admin):
    set_storage(db, user, body)
    return {"status": "ok"}


@router.post("/admin/storage/snapshot", dependencies=csrf)
def storage_measure(db: Db, user: Admin):
    return storage_snapshot(db, user.id)


@router.get("/lifecycle")
def lifecycle_list(db: Db, user: LoggedIn):
    query = select(LifecycleRequest).order_by(LifecycleRequest.id.desc()).limit(100)
    if user.role == "planner":
        query = query.where(LifecycleRequest.actor_id == user.id)
    return [lifecycle_output(row) for row in db.scalars(query)]


@router.post("/lifecycle", status_code=201, dependencies=csrf)
def lifecycle_create(body: LifecycleInput, db: Db, user: LoggedIn):
    if user.role not in {"planner", "admin"}:
        fail(403, "Запрос создаёт планировщик или администратор.")
    row = request_action(db, user, body)
    db.commit()
    return lifecycle_output(row)


@router.post("/assets/{key}/archive-request", status_code=201, dependencies=csrf)
def archive_request(key: int, body: LifecycleInput, db: Db, user: LoggedIn):
    if body.kind != "asset" or body.object_id != key or body.action != "archive":
        fail(422, "Укажите запрос на архивирование выбранной единицы.")
    return lifecycle_create(body, db, user)


@router.post("/admin/lifecycle/{key}/decision", dependencies=csrf)
def lifecycle_decide(key: int, data: LifecycleDecision, db: Db, user: Admin):
    return lifecycle_output(decide_action(db, key, user, data))


@router.get("/admin/retention")
def retention_rules(db: Db, user: Admin):
    return [{"category": row.category, "enabled": row.enabled, "archive_days": row.archive_days, "delete_days": row.delete_days}
            for row in db.scalars(select(RetentionRule).order_by(RetentionRule.category))]


@router.put("/admin/retention", dependencies=csrf)
def retention_put(data: RetentionInput, db: Db, user: Admin):
    put_rule(db, user, data)
    return {"status": "ok"}


@router.post("/admin/retention/run", dependencies=csrf)
def retention_run(db: Db, user: Admin):
    return retention(db, now(), user.id)


@router.post("/sources/{key}/download", dependencies=csrf)
def source_download(key: int, db: Db, user: LoggedIn):
    lock(db)
    row = get_row(db, SourceVersion, key, "Источник", locked=True)
    if user.role == "planner" and row.owner_id != user.id:
        fail(403, "Скачать исходный файл может его владелец, руководитель или администратор.")
    content = raw_source(row)
    row.last_accessed_at = now()
    audit(db, user.id, "export_source", "source", row.id)
    db.commit()
    return file_response(f"source-{key}.{row.file_type}", content, "application/octet-stream")


@router.get("/admin/backups")
def backups(db: Db, user: Admin):
    return [output(row) for row in db.scalars(select(BackupRecord).order_by(BackupRecord.id.desc()))]


@router.post("/admin/backups", status_code=201, dependencies=csrf)
def backup_create(body: BackupInput, db: Db, user: Admin):
    from cryptography.exceptions import InvalidTag
    from app.services.backup import zlib

    actor = user.id
    db.rollback()
    try:
        return create_backup(actor, body.kind)
    except (ValueError, KeyError, TypeError, OSError, InvalidTag, zlib.error):
        lock(db)
        audit(db, actor, "backup", "backup", "", result="failed", backup_kind=body.kind)
        db.commit()
        fail(409, "Не удалось создать копию. Проверьте ключ, предыдущие копии и каталог.")


@router.post("/admin/backups/{key}/verify", dependencies=csrf)
def backup_verify(key: int, db: Db, user: Admin):
    return verify_backup(db, key, user.id)


@router.post("/admin/backups/{key}/restore", dependencies=csrf)
def backup_restore(key: int, db: Db, user: Admin):
    return verify_backup(db, key, user.id, restore=True)
