from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import Boolean, CheckConstraint, DateTime, ForeignKey, Index, Numeric, String, UniqueConstraint, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base

TZ = DateTime(timezone=True)
RUB = Numeric(14, 2)
KG = Numeric(12, 3)


class Record:
    id: Mapped[int] = mapped_column(primary_key=True)


class Timestamp:
    created_at: Mapped[datetime] = mapped_column(TZ, server_default=func.now())


class User(Record, Timestamp, Base):
    __tablename__ = "users"
    __table_args__ = (CheckConstraint("role IN ('planner','approver','admin')", name="user_role"),)
    username: Mapped[str] = mapped_column(String(50), unique=True)
    email: Mapped[str] = mapped_column(String(254), unique=True)
    password_hash: Mapped[str] = mapped_column(String(255))
    role: Mapped[str] = mapped_column(String(10), default="planner")
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)


class WebSession(Timestamp, Base):
    __tablename__ = "web_sessions"
    token_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    expires_at: Mapped[datetime] = mapped_column(TZ, index=True)


class LoginThrottle(Base):
    __tablename__ = "login_throttle"
    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    attempts: Mapped[int]
    expires_at: Mapped[datetime] = mapped_column(TZ, index=True)


class Catalog:
    code: Mapped[str] = mapped_column(String(80), primary_key=True)
    name: Mapped[str] = mapped_column(String(150))
    version_no: Mapped[int] = mapped_column(default=1)


class Category(Catalog, Base):
    __tablename__ = "equipment_categories"
    __table_args__ = (CheckConstraint("normative_months > 0 AND reference_kwh > 0 AND reference_maintenance > 0", name="category_norms"),)
    normative_months: Mapped[int]
    reference_kwh: Mapped[Decimal] = mapped_column(Numeric(12, 3))
    reference_maintenance: Mapped[Decimal] = mapped_column(RUB)


class Department(Catalog, Base):
    __tablename__ = "departments"


class Location(Catalog, Base):
    __tablename__ = "locations"


class SourceDataset(Record, Timestamp, Base):
    __tablename__ = "source_datasets"
    logical_key: Mapped[str] = mapped_column(String(120), unique=True)
    owner_id: Mapped[int] = mapped_column(ForeignKey("users.id"))


class SourceVersion(Record, Base):
    __tablename__ = "source_versions"
    __table_args__ = (
        UniqueConstraint("dataset_id", "version_no"),
        CheckConstraint("size_bytes >= 0", name="source_size"),
        CheckConstraint("lifecycle_status IN ('active','archived','deleted')", name="source_lifecycle"),
    )
    dataset_id: Mapped[int] = mapped_column(ForeignKey("source_datasets.id"), index=True)
    version_no: Mapped[int]
    owner_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    original_name: Mapped[str] = mapped_column(String(200))
    file_type: Mapped[str] = mapped_column(String(10))
    size_bytes: Mapped[int]
    sha256: Mapped[str] = mapped_column(String(64), unique=True)
    encrypted_sha256: Mapped[str | None] = mapped_column(String(64))
    encrypted_ref: Mapped[str | None] = mapped_column(String(80), unique=True)
    original_created_at: Mapped[datetime | None] = mapped_column(TZ)
    original_modified_at: Mapped[datetime | None] = mapped_column(TZ)
    original_accessed_at: Mapped[datetime | None] = mapped_column(TZ)
    imported_at: Mapped[datetime] = mapped_column(TZ, server_default=func.now())
    last_accessed_at: Mapped[datetime | None] = mapped_column(TZ)
    archived_at: Mapped[datetime | None] = mapped_column(TZ)
    lifecycle_status: Mapped[str] = mapped_column(String(12), default="active")
    details: Mapped[dict] = mapped_column(JSONB, default=dict)


class ImportRun(Record, Timestamp, Base):
    __tablename__ = "import_runs"
    __table_args__ = (CheckConstraint("status IN ('preview','rejected','duplicate','confirmed')", name="import_state"),)
    source_version_id: Mapped[int] = mapped_column(ForeignKey("source_versions.id"), index=True)
    actor_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    status: Mapped[str] = mapped_column(String(12))
    count: Mapped[int]
    confirmed_at: Mapped[datetime | None] = mapped_column(TZ)


class ImportErrorRow(Record, Base):
    __tablename__ = "import_errors"
    run_id: Mapped[int] = mapped_column(ForeignKey("import_runs.id"), index=True)
    row_number: Mapped[int]
    message: Mapped[str] = mapped_column(String(1500))


class AssetRow(Record, Timestamp, Base):
    __tablename__ = "assets"
    __table_args__ = (
        CheckConstraint("status IN ('in_service','idle','stored','retired','handed_over','disposed')", name="asset_status"),
        CheckConstraint("""(condition_state = 'working' AND condition_score IS NOT NULL AND condition_score BETWEEN 3 AND 5)
          OR (condition_state = 'repairable' AND condition_score IS NOT NULL AND condition_score BETWEEN 1 AND 2)
          OR (condition_state = 'unrepairable' AND condition_score IS NOT NULL AND condition_score = 0)
          OR (condition_state = 'unknown' AND condition_score IS NULL)""", name="asset_condition"),
        CheckConstraint("mass_kg > 0 AND normative_life_months > 0 AND version_no > 0 AND power_watts >= 0 "
                        "AND powered_hours_per_day BETWEEN 0 AND 24", name="asset_physical"),
        CheckConstraint("acquisition_cost_rub >= 0 AND residual_value_rub >= 0 AND estimated_monthly_maintenance_rub >= 0 "
                        "AND estimated_repair_rub >= 0 AND estimated_prep_cost_rub >= 0 AND logistics_rub >= 0",
                        name="asset_money"),
        CheckConstraint("commissioning_date >= purchase_date AND inspection_date >= purchase_date "
                        "AND last_operational_use_date >= purchase_date", name="asset_dates"),
        CheckConstraint("(status NOT IN ('stored','retired','handed_over','disposed') AND condition_state <> 'unrepairable') "
                        "OR powered_hours_per_day = 0", name="asset_powered"),
        CheckConstraint("reuse_assessment IN ('pending','reuse_possible','not_feasible') AND "
                        "((data_bearing AND sanitization_status IN ('pending','confirmed','blocked')) OR "
                        "(NOT data_bearing AND sanitization_status = 'not_required'))", name="asset_readiness"),
        Index("ix_assets_status_condition", "status", "condition_state"),
    )
    inventory_number: Mapped[str] = mapped_column(String(80), unique=True)
    serial_number: Mapped[str | None] = mapped_column(String(100), index=True)
    name: Mapped[str] = mapped_column(String(200), index=True)
    category: Mapped[str] = mapped_column(ForeignKey("equipment_categories.code"), index=True)
    department: Mapped[str] = mapped_column(ForeignKey("departments.code"), index=True)
    location: Mapped[str] = mapped_column(ForeignKey("locations.code"), index=True)
    manufacturer: Mapped[str] = mapped_column(String(120))
    model: Mapped[str] = mapped_column(String(120), index=True)
    responsible_person: Mapped[str] = mapped_column(String(120))
    status: Mapped[str] = mapped_column(String(16))
    purchase_date: Mapped[date]
    commissioning_date: Mapped[date | None]
    normative_life_months: Mapped[int]
    acquisition_cost_rub: Mapped[Decimal] = mapped_column(RUB)
    residual_value_rub: Mapped[Decimal] = mapped_column(RUB)
    condition_score: Mapped[int | None]
    condition_state: Mapped[str] = mapped_column(String(12))
    inspection_date: Mapped[date | None]
    last_operational_use_date: Mapped[date | None]
    critical_service: Mapped[bool]
    replacement_required: Mapped[bool]
    replacement_ready: Mapped[bool]
    function_confirmed: Mapped[bool]
    power_watts: Mapped[Decimal | None] = mapped_column(Numeric(10, 3))
    powered_hours_per_day: Mapped[Decimal | None] = mapped_column(Numeric(6, 3))
    mass_kg: Mapped[Decimal] = mapped_column(KG)
    estimated_monthly_maintenance_rub: Mapped[Decimal | None] = mapped_column(RUB)
    estimated_repair_rub: Mapped[Decimal | None] = mapped_column(RUB)
    estimated_prep_cost_rub: Mapped[Decimal | None] = mapped_column(RUB)
    logistics_rub: Mapped[Decimal] = mapped_column(RUB)
    data_bearing: Mapped[bool]
    sanitization_status: Mapped[str] = mapped_column(String(12))
    retirement_authorized: Mapped[bool]
    earliest_ready_date: Mapped[date | None]
    hold_reason: Mapped[str] = mapped_column(String(500))
    reuse_assessment: Mapped[str] = mapped_column(String(16))
    reuse_assessment_reason: Mapped[str] = mapped_column(String(500))
    replacement_estimated_cost_rub: Mapped[Decimal | None] = mapped_column(RUB)
    mandatory_retirement_reason: Mapped[str] = mapped_column(String(500))
    updated_at: Mapped[datetime] = mapped_column(TZ, server_default=func.now(), onupdate=func.now())
    version_no: Mapped[int] = mapped_column(default=1)
    archived_at: Mapped[datetime | None] = mapped_column(TZ, index=True)
    source_version_id: Mapped[int | None] = mapped_column(ForeignKey("source_versions.id"), index=True)
    row_fingerprint: Mapped[str] = mapped_column(String(64), index=True)
    data_quality_status: Mapped[str] = mapped_column(String(16))


class AssetInspection(Record, Timestamp, Base):
    __tablename__ = "asset_inspections"
    asset_id: Mapped[int] = mapped_column(ForeignKey("assets.id", ondelete="CASCADE"), index=True)
    actor_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    inspection_date: Mapped[date]
    condition_score: Mapped[int | None]
    condition_state: Mapped[str] = mapped_column(String(12))
    note: Mapped[str] = mapped_column(String(1000))


class AssetStatusHistory(Record, Timestamp, Base):
    __tablename__ = "asset_status_history"
    __table_args__ = (UniqueConstraint("asset_id", "version_no"),)
    asset_id: Mapped[int] = mapped_column(ForeignKey("assets.id", ondelete="CASCADE"), index=True)
    actor_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    version_no: Mapped[int]
    status: Mapped[str] = mapped_column(String(16))
    snapshot: Mapped[dict] = mapped_column(JSONB)
    source_version_id: Mapped[int | None] = mapped_column(ForeignKey("source_versions.id"), index=True)


class Audit(Record, Timestamp, Base):
    __tablename__ = "audit_log"
    actor_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), index=True)
    action: Mapped[str] = mapped_column(String(60), index=True)
    entity_type: Mapped[str] = mapped_column(String(35), index=True)
    entity_id: Mapped[str] = mapped_column(String(120), index=True)
    details: Mapped[dict] = mapped_column(JSONB, default=dict)
    result: Mapped[str] = mapped_column(String(18), default="ok")
    request_id: Mapped[str | None] = mapped_column(String(64))
