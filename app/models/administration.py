from datetime import datetime
from decimal import Decimal

from sqlalchemy import BigInteger, CheckConstraint, ForeignKey, Numeric, String
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base
from app.models.inventory import TZ, Record, Timestamp


class GlobalMethod(Base):
    __tablename__ = "global_method"
    __table_args__ = (CheckConstraint("id = 1", name="global_method_singleton"),)
    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=False)
    methodology_id: Mapped[int] = mapped_column(ForeignKey("methodology_versions.id"))


class RetentionRule(Base):
    __tablename__ = "retention_rules"
    __table_args__ = (
        CheckConstraint("archive_days >= 1 AND delete_days >= archive_days", name="retention_range"),
        CheckConstraint("category IN ('asset','csv','xlsx')", name="retention_category"),
    )
    category: Mapped[str] = mapped_column(String(12), primary_key=True)
    enabled: Mapped[bool]
    archive_days: Mapped[int]
    delete_days: Mapped[int]
    actor_id: Mapped[int] = mapped_column(ForeignKey("users.id"))


class LifecycleRequest(Record, Timestamp, Base):
    __tablename__ = "lifecycle_requests"
    __table_args__ = (
        CheckConstraint("kind IN ('asset','source') AND action IN ('archive','delete')", name="lifecycle_kind"),
        CheckConstraint("status IN ('pending','applied','rejected')", name="lifecycle_status"),
    )
    kind: Mapped[str] = mapped_column(String(12), index=True)
    object_id: Mapped[int] = mapped_column(index=True)
    actor_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"))
    action: Mapped[str] = mapped_column(String(12))
    reason: Mapped[str] = mapped_column(String(1000))
    status: Mapped[str] = mapped_column(String(12), default="pending", index=True)
    decided_by: Mapped[int | None] = mapped_column(ForeignKey("users.id"))
    decided_at: Mapped[datetime | None] = mapped_column(TZ)
    comment: Mapped[str] = mapped_column(String(1000), default="")


class StorageSetting(Record, Timestamp, Base):
    __tablename__ = "storage_settings"
    __table_args__ = (CheckConstraint("cost_per_gb_month >= 0 AND kwh_per_gb_month >= 0", name="storage_coefficients"),)
    cost_per_gb_month: Mapped[Decimal] = mapped_column(Numeric(18, 8))
    kwh_per_gb_month: Mapped[Decimal] = mapped_column(Numeric(18, 8))
    source: Mapped[str] = mapped_column(String(250))
    actor_id: Mapped[int] = mapped_column(ForeignKey("users.id"))


class StorageSnapshot(Record, Timestamp, Base):
    __tablename__ = "storage_snapshots"
    setting_id: Mapped[int | None] = mapped_column(ForeignKey("storage_settings.id"))
    files_bytes: Mapped[int] = mapped_column(BigInteger)
    backups_bytes: Mapped[int] = mapped_column(BigInteger)
    postgres_bytes: Mapped[int | None] = mapped_column(BigInteger)
    details: Mapped[dict] = mapped_column(JSONB)


class BackupRecord(Record, Timestamp, Base):
    __tablename__ = "backup_records"
    __table_args__ = (CheckConstraint("kind IN ('full','incremental')", name="backup_kind"),)
    backup_key: Mapped[str] = mapped_column(String(32), unique=True)
    kind: Mapped[str] = mapped_column(String(15))
    parent_id: Mapped[int | None] = mapped_column(ForeignKey("backup_records.id"))
    file_ref: Mapped[str] = mapped_column(String(80), unique=True)
    sha256: Mapped[str] = mapped_column(String(64))
    schema_version: Mapped[str] = mapped_column(String(100))
    size_bytes: Mapped[int] = mapped_column(BigInteger)
    status: Mapped[str] = mapped_column(String(16), default="ok")
    verified_at: Mapped[datetime | None] = mapped_column(TZ)
    restore_result: Mapped[dict | None] = mapped_column(JSONB)
    summary: Mapped[dict] = mapped_column(JSONB)
    actor_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
