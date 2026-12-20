from collections import Counter
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Literal

from pydantic import Field
from sqlalchemy import delete, func, select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.models import AssetInspection, AssetRow, AssetStatusHistory, ImportRun, SourceDataset, SourceVersion, User
from app.models.administration import BackupRecord, LifecycleRequest, RetentionRule, StorageSetting, StorageSnapshot
from app.models.planning import ActiveReservation, AssetAssessment, PlanItem
from app.services.common import IMPORT_LOCK, PLANNING_LOCK, audit, fail, lock, now
from app.services.domain import Schema
from app.services.files import managed_path, source_dir
from app.services.imports import source_output
from app.services.inventory import record_version
from app.services.planning import get_row, json_data


class LifecycleInput(Schema):
    kind: Literal["asset", "source"]
    object_id: int = Field(ge=1)
    action: Literal["archive", "delete"]
    reason: str = Field(min_length=3, max_length=1000)


class LifecycleDecision(Schema):
    approved: bool
    comment: str = Field(default="", max_length=1000)


class RetentionInput(Schema):
    category: Literal["asset", "csv", "xlsx"]
    enabled: bool = True
    archive_days: int = Field(ge=1, le=36500)
    delete_days: int = Field(ge=1, le=36500)


class StorageInput(Schema):
    cost_per_gb_month: Decimal = Field(ge=0, decimal_places=8, max_digits=18, allow_inf_nan=False)
    kwh_per_gb_month: Decimal = Field(ge=0, decimal_places=8, max_digits=18, allow_inf_nan=False)
    source: str = Field(min_length=3, max_length=250)


def lifecycle_locks(db: Session):
    lock(db)
    lock(db, PLANNING_LOCK, shared=False)
    lock(db, IMPORT_LOCK, shared=False)


def dependent(db: Session, kind: str, key: int) -> bool:
    if kind == "asset":
        return any(db.scalar(select(table.asset_id).where(table.asset_id == key).limit(1)) is not None
                   for table in (AssetAssessment, PlanItem, ActiveReservation, AssetInspection))
    return any(db.scalar(select(table.source_version_id).where(table.source_version_id == key).limit(1)) is not None
               for table in (AssetRow, AssetAssessment, AssetStatusHistory))


def get_object(db: Session, kind: str, key: int):
    return get_row(db, AssetRow if kind == "asset" else SourceVersion, key, "Объект данных", locked=True)


def request_action(db: Session, user: User, body: LifecycleInput):
    lifecycle_locks(db)
    row = get_object(db, body.kind, body.object_id)
    if body.kind == "source" and row.lifecycle_status == "deleted":
        fail(409, "Файл уже удалён.")
    existing = db.scalar(select(LifecycleRequest).where(
        LifecycleRequest.kind == body.kind, LifecycleRequest.object_id == body.object_id,
        LifecycleRequest.action == body.action, LifecycleRequest.status == "pending"))
    if existing:
        fail(409, "На рассмотрении уже есть такой запрос.")
    request = LifecycleRequest(actor_id=user.id, status="pending", **body.model_dump())
    db.add(request)
    db.flush()
    audit(db, user.id, "lifecycle_request", body.kind, body.object_id, operation=body.action, request=request.id)
    return request


def archive(db: Session, row, kind: str, actor_id: int | None, at: datetime):
    if kind == "asset":
        if db.get(ActiveReservation, row.id) and row.status not in {"handed_over", "disposed"}:
            fail(409, "Архивирование блокирует действующее резервирование.")
        if row.archived_at is None:
            row.archived_at = at
            row.version_no += 1
            if actor_id is not None:
                record_version(db, row, actor_id, "archive", ["archived_at"])
    else:
        if row.lifecycle_status == "deleted":
            fail(409, "Файл уже удалён.")
        row.archived_at = at
        row.lifecycle_status = "archived"
    audit(db, actor_id, "archive", kind, row.id)


def decide_action(db: Session, request_id: int, user: User, body: LifecycleDecision):
    lifecycle_locks(db)
    request = get_row(db, LifecycleRequest, request_id, "Запрос", locked=True)
    if request.status != "pending":
        fail(409, "Решение по запросу уже применено.")
    if not body.approved and not body.comment:
        fail(422, "Для отказа укажите причину.")
    row = get_object(db, request.kind, request.object_id)
    if body.approved:
        if request.action == "archive":
            archive(db, row, request.kind, user.id, now())
        else:
            if row.archived_at is None:
                fail(409, "Перед удалением сначала архивируйте запись.")
            if dependent(db, request.kind, row.id):
                fail(409, "Удаление заблокировано зависимыми данными и историей.")
            category = "asset" if request.kind == "asset" else row.file_type
            rule = db.get(RetentionRule, category)
            age_start = row.updated_at if request.kind == "asset" else row.last_accessed_at or row.imported_at
            if rule and rule.enabled and now() - age_start < timedelta(days=rule.delete_days):
                fail(409, "Не истёк установленный срок хранения.")
            if request.kind == "asset":
                db.delete(row)
            else:
                row.lifecycle_status = "deleted"
                # Ссылка остаётся до удаления файла. Команда retention повторит неудачную очистку.
            audit(db, user.id, "delete", request.kind, request.object_id, request=request.id)
    request.status = "applied" if body.approved else "rejected"
    request.decided_at, request.decided_by, request.comment = now(), user.id, body.comment
    audit(db, user.id, "lifecycle_decision", request.kind, request.object_id, decision=request.status, request=request.id)
    db.commit()
    if body.approved and request.action == "delete" and request.kind == "source":
        cleanup_files(db)
        db.commit()
    return request


def cleanup_files(db: Session):
    lifecycle_locks(db)
    query = select(SourceVersion).where(SourceVersion.lifecycle_status == "deleted", SourceVersion.encrypted_ref.is_not(None)).with_for_update()
    for row in db.scalars(query):
        try:
            managed_path(source_dir(), row.encrypted_ref).unlink(missing_ok=True)
        except (OSError, ValueError):
            audit(db, None, "managed_file_cleanup", "source", row.id, result="failed")
            continue
        row.encrypted_ref = None
        audit(db, None, "managed_file_cleanup", "source", row.id)


def retention(db: Session, at: datetime, actor_id: int | None = None) -> dict:
    lifecycle_locks(db)
    archived = 0
    for rule in db.scalars(select(RetentionRule).where(RetentionRule.enabled.is_(True))):
        before = at - timedelta(days=rule.archive_days)
        if rule.category == "asset":
            candidates = db.scalars(select(AssetRow).where(AssetRow.archived_at.is_(None), AssetRow.updated_at <= before,
                (~select(ActiveReservation.asset_id).where(ActiveReservation.asset_id == AssetRow.id).exists())).with_for_update())
            kind = "asset"
        else:
            candidates = db.scalars(select(SourceVersion).where(SourceVersion.lifecycle_status == "active",
                SourceVersion.file_type == rule.category,
                func.coalesce(SourceVersion.last_accessed_at, SourceVersion.imported_at) <= before).with_for_update())
            kind = "source"
        for row in candidates:
            archive(db, row, kind, actor_id or rule.actor_id, at)
            archived += 1
    cleanup_files(db)
    audit(db, actor_id, "retention", "lifecycle", "", archived=archived, at=at.isoformat())
    db.commit()
    return {"archived": archived}


def put_rule(db: Session, user: User, data: RetentionInput):
    if data.delete_days < data.archive_days:
        fail(422, "Срок удаления не может быть меньше срока архивирования.")
    lock(db)
    record = insert(RetentionRule).values(actor_id=user.id, **data.model_dump())
    db.execute(record.on_conflict_do_update(index_elements=["category"], set_={
        key: getattr(record.excluded, key) for key in ("actor_id", "enabled", "archive_days", "delete_days")
    }))
    audit(db, user.id, "update_retention", "retention", data.category)
    db.commit()


def set_storage(db: Session, user: User, data: StorageInput):
    lock(db)
    row = StorageSetting(actor_id=user.id, **data.model_dump())
    db.add(row)
    db.flush()
    audit(db, user.id, "update_storage", "storage", row.id)
    db.commit()


def measure_size(directory, refs):
    size = 0
    for ref in set(refs):
        try:
            path = managed_path(directory, ref)
            if path.is_file():
                size += path.stat().st_size
        except (OSError, ValueError):
            continue
    return size


def quality(db: Session, age_days: int = 180, as_of: datetime | None = None) -> dict:
    from app.services.backup import backup_dir
    stale = (as_of or now()) - timedelta(days=age_days)
    sources = list(db.scalars(select(SourceVersion).order_by(SourceVersion.dataset_id, SourceVersion.version_no.desc())))
    latest = {}
    files = []
    total_dark = reclaim = 0
    referenced = set()
    for model in (AssetRow, AssetAssessment, AssetStatusHistory):
        referenced.update(db.scalars(select(model.source_version_id).where(model.source_version_id.is_not(None)).distinct()))
    for row in sources:
        dark = (row.last_accessed_at or row.imported_at) < stale
        older = row.dataset_id in latest
        latest.setdefault(row.dataset_id, row.version_no)
        actual = measure_size(source_dir(), [row.encrypted_ref]) if row.encrypted_ref else 0
        if dark:
            total_dark += actual
        releasable = actual if (dark or older or row.lifecycle_status == "archived") and row.id not in referenced else 0
        reclaim += releasable
        files.append(source_output(row) | {"dark": dark, "older": older, "referenced": row.id in referenced,
                                         "actual_bytes": actual, "releasable": releasable})
    by_file = Counter()
    for row in files:
        by_file[row["type"]] += row["actual_bytes"]
    total_files = sum(by_file.values())
    backups = measure_size(backup_dir(), db.scalars(select(BackupRecord.file_ref)))
    can_measure = db.scalar(text("SELECT has_database_privilege(current_database(), 'CONNECT')"))
    postgres = db.scalar(text("SELECT pg_database_size(current_database())")) if can_measure else None
    setting = db.scalar(select(StorageSetting).order_by(StorageSetting.id.desc()).limit(1))
    settings = None if setting is None else {
        "id": setting.id, "cost_per_gb_month": setting.cost_per_gb_month, "kwh_per_gb_month": setting.kwh_per_gb_month,
        "source": setting.source,
    }
    sizes = {"files_bytes": total_files, "backups_bytes": backups, "postgres_bytes": postgres}
    estimates = {
        key: {"gb": Decimal(value) / 10**9, "cost": Decimal(value) * setting.cost_per_gb_month / 10**9 if setting else None,
              "energy": Decimal(value) * setting.kwh_per_gb_month / 10**9 if setting else None}
        for key, value in (sizes | {"releasable": reclaim}).items() if value is not None
    }
    return {
        "age_days": age_days, "files": files, "files_by_type": dict(by_file), "sizes": sizes, "estimates": estimates,
        "setting": settings, "dark_bytes": total_dark, "releasable_bytes": reclaim,
        "dark_pct": Decimal(total_dark) / total_files * 100 if total_files else None,
        "releasable_pct": Decimal(reclaim) / total_files * 100 if total_files else None,
        "source_count": db.scalar(select(func.count()).select_from(SourceDataset)), "versions": len(sources),
        "users": db.scalar(select(func.count()).select_from(User)),
        "assets": db.scalar(select(func.count()).select_from(AssetRow)),
        "incomplete": db.scalar(select(func.count()).select_from(AssetRow).where(AssetRow.data_quality_status != "ok")),
        "duplicate_imports": db.scalar(select(func.count()).select_from(ImportRun).where(ImportRun.status == "duplicate")),
        "rejected_imports": db.scalar(select(func.count()).select_from(ImportRun).where(ImportRun.status == "rejected")),
    }


def storage_snapshot(db: Session, actor_id: int) -> dict:
    lock(db)
    result = quality(db)
    snapshot = StorageSnapshot(**result["sizes"], setting_id=result["setting"]["id"] if result["setting"] else None,
                               details=json_data({"dark_bytes": result["dark_bytes"], "releasable_bytes": result["releasable_bytes"]}))
    db.add(snapshot)
    db.flush()
    audit(db, actor_id, "measure_storage", "storage", snapshot.id)
    db.commit()
    return {"id": snapshot.id, **result["sizes"]}
