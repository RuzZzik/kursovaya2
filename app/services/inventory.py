from datetime import date
from decimal import Decimal
from typing import Literal

from pydantic import Field
from sqlalchemy import Date, cast, func, or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.models import AssetInspection, AssetRow, AssetStatusHistory, Category, Department, Location
from app.services.common import IMPORT_LOCK, PLANNING_LOCK, audit, canonical, fail, local_date, lock, sha
from app.services.domain import Asset, AssetData, Condition, Schema
from app.services.generator import CATEGORIES, DEPARTMENTS, LOCATIONS


class Inspection(Schema):
    version_no: int = Field(ge=1)
    inspection_date: date
    condition_score: int | None = Field(default=None, ge=0, le=5)
    condition_state: Condition
    note: str = Field(default="", max_length=1000)


class AssetChange(Schema):
    version_no: int = Field(ge=1)
    changes: dict


class AssetFilters(Schema):
    q: str = Field(default="", max_length=180)
    category: str = ""
    department: str = ""
    location: str = ""
    status: str = ""
    condition: str = ""
    archived: bool = False
    mass_min: Decimal | None = Field(default=None, ge=0, allow_inf_nan=False)
    mass_max: Decimal | None = Field(default=None, ge=0, allow_inf_nan=False)
    age_min: int | None = Field(default=None, ge=0)
    age_max: int | None = Field(default=None, ge=0)
    last_used_from: date | None = None
    last_used_to: date | None = None
    ready_by: date | None = None
    min_priority: Decimal | None = Field(default=None, ge=0, le=100, allow_inf_nan=False)
    eligible: bool | None = None
    sort: Literal["inventory_number", "name", "category", "status", "mass_kg", "purchase_date", "updated_at", "priority", "age"] = "inventory_number"
    descending: bool = False
    page: int = Field(default=1, ge=1)
    page_size: int = Field(default=30, ge=1, le=100)


def seed_catalogs(db: Session):
    lock(db)
    for model, catalog in ((Department, DEPARTMENTS), (Location, LOCATIONS)):
        db.execute(insert(model).values([{"code": code, "name": label, "version_no": 1}
                                         for code, label in catalog.items()]).on_conflict_do_nothing())
    db.execute(insert(Category).values([
        {"code": code, "name": label, "normative_months": sum(life) * 6, "reference_kwh": energy,
         "reference_maintenance": maintenance, "version_no": 1}
        for code, (label, life, _, _, _, energy, maintenance) in CATEGORIES.items()
    ]).on_conflict_do_nothing())


def values(row: AssetRow) -> AssetData:
    return AssetData(**{key: getattr(row, key) for key in AssetData.model_fields})


def domain_asset(row: AssetRow) -> Asset:
    return Asset(id=row.id, version_no=row.version_no, archived=row.archived_at is not None, **values(row).model_dump())


def asset_output(row: AssetRow) -> dict:
    return domain_asset(row).model_dump(mode="json") | {
        "source_version_id": row.source_version_id, "row_fingerprint": row.row_fingerprint,
        "data_quality_status": row.data_quality_status, "created_at": row.created_at.isoformat(),
        "updated_at": row.updated_at.isoformat(), "archived_at": row.archived_at.isoformat() if row.archived_at else None,
    }


def lookup(db: Session, asset_id: int, *, for_update=False) -> AssetRow:
    query = select(AssetRow).where(AssetRow.id == asset_id)
    row = db.scalar(query.with_for_update() if for_update else query)
    if row is None:
        fail(404, "Оборудование не найдено.")
    return row


def verify_catalogs(db: Session, data: AssetData):
    for model, key, label in ((Category, data.category, "категория"), (Department, data.department, "подразделение"),
                              (Location, data.location, "площадка")):
        if not db.get(model, key):
            fail(422, f"Не найден справочник: {label} «{key}».")


def fingerprint(data: AssetData) -> str:
    fields = data.model_dump(mode="json")
    # PostgreSQL возвращает фиксированное число десятичных знаков.
    for key, value in data.model_dump().items():
        if isinstance(value, Decimal):
            fields[key] = "0" if value == 0 else format(value.normalize(), "f")
    return sha(canonical(fields))


def apply_values(row: AssetRow, data: AssetData):
    for key, value in data.model_dump().items():
        setattr(row, key, value)
    row.row_fingerprint = fingerprint(data)
    needed = (data.condition_score, data.last_operational_use_date, data.powered_hours_per_day,
              data.power_watts, data.estimated_monthly_maintenance_rub, data.inspection_date)
    row.data_quality_status = "incomplete" if any(value is None for value in needed) else "ok"


def record_version(db: Session, row: AssetRow, actor_id: int, action: str, keys: list[str]):
    db.add(AssetStatusHistory(asset_id=row.id, actor_id=actor_id, version_no=row.version_no, status=row.status,
                              snapshot=domain_asset(row).model_dump(mode="json"), source_version_id=row.source_version_id))
    audit(db, actor_id, action, "asset", row.id, changed_fields=keys, version=row.version_no)


def add_asset(db: Session, data: AssetData, actor_id: int, source_id: int | None = None, *, prevalidated=False) -> AssetRow:
    if data.status in {"handed_over", "disposed"}:
        fail(422, "Передача и завершение регистрируются в согласованном плане.")
    if not prevalidated:
        lock(db)
        lock(db, PLANNING_LOCK, shared=False)
        lock(db, IMPORT_LOCK, shared=False)
        verify_catalogs(db, data)
        if db.scalar(select(AssetRow.id).where(AssetRow.inventory_number == data.inventory_number)):
            fail(409, "Инвентарный номер уже существует.")
    row = AssetRow(version_no=1, source_version_id=source_id)
    apply_values(row, data)
    db.add(row)
    db.flush()
    record_version(db, row, actor_id, "create", list(AssetData.model_fields))
    return row


def update_asset(db: Session, asset_id: int, change: AssetChange, actor_id: int, *, inspection=False) -> AssetRow:
    lock(db)
    lock(db, PLANNING_LOCK, shared=False)
    row = lookup(db, asset_id, for_update=True)
    if row.version_no != change.version_no:
        fail(409, "Запись изменилась. Обновите карточку и повторите действие.")
    if row.archived_at or row.status in {"handed_over", "disposed"}:
        fail(409, "Запись закрыта для изменения.")
    if "inventory_number" in change.changes:
        fail(422, "Инвентарный номер неизменяем.")
    if not inspection and change.changes.keys() & {"condition_score", "condition_state", "inspection_date"}:
        fail(422, "Для изменения состояния внесите новый осмотр.")
    old = values(row).model_dump()
    data = AssetData.model_validate(old | change.changes)
    if data.status in {"handed_over", "disposed"}:
        fail(422, "Передача и завершение регистрируются в согласованном плане.")
    verify_catalogs(db, data)
    changed = [key for key, value in data.model_dump().items() if old[key] != value]
    if changed:
        row.version_no += 1
        apply_values(row, data)
        record_version(db, row, actor_id, "edit", changed)
    return row


def save_inspection(db: Session, asset_id: int, data: Inspection, actor_id: int) -> AssetRow:
    changes = data.model_dump(exclude={"version_no", "note"})
    if data.inspection_date > local_date():
        fail(422, "Осмотр нельзя датировать будущим.")
    if data.condition_state == "unrepairable":
        changes["powered_hours_per_day"] = Decimal(0)
    row = update_asset(db, asset_id, AssetChange(version_no=data.version_no, changes=changes), actor_id, inspection=True)
    db.add(AssetInspection(asset_id=asset_id, actor_id=actor_id, note=data.note,
                           **data.model_dump(exclude={"version_no", "note"})))
    audit(db, actor_id, "inspection", "asset", asset_id)
    return row


def asset_query(filters: AssetFilters, as_of: date):
    row = AssetRow
    age = func.date_part("year", func.age(cast(as_of, Date), func.coalesce(row.commissioning_date, row.purchase_date))) * 12 + func.date_part(
        "month", func.age(cast(as_of, Date), func.coalesce(row.commissioning_date, row.purchase_date)))
    query = select(row).where(row.archived_at.is_not(None) if filters.archived else row.archived_at.is_(None))
    if filters.q:
        query = query.where(or_(*(column.icontains(filters.q, autoescape=True) for column in
                                 (row.inventory_number, row.name, row.model, row.serial_number))))
    for field in ("category", "department", "location", "status"):
        if value := getattr(filters, field):
            query = query.where(getattr(row, field) == value)
    if filters.condition:
        query = query.where(row.condition_state == filters.condition)
    comparisons = (
        (row.mass_kg, filters.mass_min, filters.mass_max), (age, filters.age_min, filters.age_max),
        (row.last_operational_use_date, filters.last_used_from, filters.last_used_to),
        (row.earliest_ready_date, None, filters.ready_by),
    )
    for column, low, high in comparisons:
        if low is not None:
            query = query.where(column >= low)
        if high is not None:
            query = query.where(column <= high)
    order = age if filters.sort == "age" else row.inventory_number if filters.sort == "priority" else getattr(row, filters.sort)
    return query.order_by(order.desc() if filters.descending else order, row.id)


def list_assets(db: Session, filters: AssetFilters, as_of: date | None = None) -> tuple[list[AssetRow], int]:
    query, _ = filtered_query(db, filters, as_of)
    total = db.scalar(select(func.count()).select_from(query.order_by(None).subquery()))
    return list(db.scalars(query.offset((filters.page - 1) * filters.page_size).limit(filters.page_size))), total


def filtered_query(db: Session, filters: AssetFilters, as_of: date | None = None):
    from app.models.planning import AssessmentRun, AssetAssessment

    snapshot = db.scalar(select(AssessmentRun.id).order_by(AssessmentRun.id.desc()).limit(1))
    query = asset_query(filters, as_of or local_date())
    if filters.min_priority is not None or filters.eligible is not None or filters.sort == "priority":
        query = query.outerjoin(AssetAssessment, (AssetAssessment.assessment_id == snapshot)
                                & (AssetAssessment.asset_id == AssetRow.id) & (AssetAssessment.asset_version == AssetRow.version_no))
        if filters.min_priority is not None:
            query = query.where(AssetAssessment.priority >= filters.min_priority)
        if filters.eligible is not None:
            query = query.where(AssetAssessment.eligible.is_(filters.eligible))
        if filters.sort == "priority":
            priority = AssetAssessment.priority.desc() if filters.descending else AssetAssessment.priority.asc()
            query = query.order_by(None).order_by(priority.nulls_last(), AssetRow.inventory_number)
    return query, snapshot


def card(db: Session, asset_id: int) -> dict:
    row = lookup(db, asset_id)
    inspections = db.scalars(select(AssetInspection).where(AssetInspection.asset_id == asset_id)
                             .order_by(AssetInspection.inspection_date.desc(), AssetInspection.id.desc()))
    history = db.scalars(select(AssetStatusHistory).where(AssetStatusHistory.asset_id == asset_id)
                         .order_by(AssetStatusHistory.version_no.desc()))
    return {
        "asset": asset_output(row),
        "inspections": [{"date": entry.inspection_date.isoformat(), "state": entry.condition_state, "score": entry.condition_score,
                         "note": entry.note, "actor_id": entry.actor_id} for entry in inspections],
        "history": [{"version": entry.version_no, "date": entry.created_at.isoformat(), "actor_id": entry.actor_id,
                     "snapshot": entry.snapshot} for entry in history],
    }
