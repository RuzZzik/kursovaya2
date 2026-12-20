from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import BigInteger, CheckConstraint, ForeignKey, Numeric, String, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base
from app.models.inventory import KG, RUB, TZ, Record, Timestamp


class ContractorRow(Record, Timestamp, Base):
    __tablename__ = "contractors"
    code: Mapped[str] = mapped_column(String(80), unique=True)
    name: Mapped[str] = mapped_column(String(150))
    description: Mapped[str] = mapped_column(String(500), default="")
    active: Mapped[bool] = mapped_column(default=True)
    admitted_until: Mapped[date]
    verified_until: Mapped[date]
    version_no: Mapped[int] = mapped_column(default=1)


class ContractorCategory(Base):
    __tablename__ = "contractor_categories"
    contractor_id: Mapped[int] = mapped_column(ForeignKey("contractors.id"), primary_key=True)
    category: Mapped[str] = mapped_column(ForeignKey("equipment_categories.code"), primary_key=True)
    version_no: Mapped[int] = mapped_column(primary_key=True)


class ContractorLocation(Base):
    __tablename__ = "contractor_locations"
    contractor_id: Mapped[int] = mapped_column(ForeignKey("contractors.id"), primary_key=True)
    location: Mapped[str] = mapped_column(ForeignKey("locations.code"), primary_key=True)
    version_no: Mapped[int] = mapped_column(primary_key=True)


class ContractorRate(Base):
    __tablename__ = "contractor_rates"
    __table_args__ = (CheckConstraint("per_unit >= 0 AND per_kg >= 0", name="contractor_rate_positive"),)
    contractor_id: Mapped[int] = mapped_column(ForeignKey("contractors.id"), primary_key=True)
    category: Mapped[str] = mapped_column(ForeignKey("equipment_categories.code"), primary_key=True)
    version_no: Mapped[int] = mapped_column(primary_key=True)
    per_unit: Mapped[Decimal] = mapped_column(RUB)
    per_kg: Mapped[Decimal] = mapped_column(RUB)


class ContractorCapacity(Record, Base):
    __tablename__ = "contractor_capacities"
    __table_args__ = (
        UniqueConstraint("contractor_id", "version_no", "month", postgresql_nulls_not_distinct=True),
        CheckConstraint("units >= 0 AND mass_kg >= 0", name="contractor_capacity_positive"),
    )
    contractor_id: Mapped[int] = mapped_column(ForeignKey("contractors.id"), index=True)
    version_no: Mapped[int]
    month: Mapped[date | None]
    units: Mapped[int | None]
    mass_kg: Mapped[Decimal | None] = mapped_column(KG)
    available: Mapped[bool] = mapped_column(default=True)


class Methodology(Record, Timestamp, Base):
    __tablename__ = "methodology_versions"
    actor_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    fingerprint: Mapped[str] = mapped_column(String(64), unique=True)
    config: Mapped[dict] = mapped_column(JSONB)
    source: Mapped[str] = mapped_column(String(160), default="Учебное моделирование")


class AssessmentRun(Record, Timestamp, Base):
    __tablename__ = "assessment_runs"
    actor_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    methodology_id: Mapped[int] = mapped_column(ForeignKey("methodology_versions.id"))
    as_of: Mapped[date] = mapped_column(index=True)
    filters: Mapped[dict] = mapped_column(JSONB)
    basis_hash: Mapped[str] = mapped_column(String(64))
    reference_data: Mapped[dict] = mapped_column(JSONB)
    metrics: Mapped[dict] = mapped_column(JSONB)


class AssetAssessment(Record, Base):
    __tablename__ = "asset_assessments"
    __table_args__ = (
        UniqueConstraint("assessment_id", "asset_id"),
        CheckConstraint("priority >= 0 AND priority <= 100", name="assessment_priority_range"),
    )
    assessment_id: Mapped[int] = mapped_column(ForeignKey("assessment_runs.id"), index=True)
    asset_id: Mapped[int] = mapped_column(ForeignKey("assets.id"), index=True)
    source_version_id: Mapped[int | None] = mapped_column(ForeignKey("source_versions.id"), index=True)
    asset_version: Mapped[int]
    priority: Mapped[Decimal | None] = mapped_column(Numeric(33, 27), index=True)
    eligible: Mapped[bool] = mapped_column(index=True)
    snapshot: Mapped[dict] = mapped_column(JSONB)
    result: Mapped[dict] = mapped_column(JSONB)


class Recommendation(Record, Base):
    __tablename__ = "recommendations"
    assessment_id: Mapped[int] = mapped_column(ForeignKey("assessment_runs.id"), index=True)
    asset_id: Mapped[int | None] = mapped_column(ForeignKey("assets.id"), index=True)
    rule: Mapped[str] = mapped_column(String(80))
    priority: Mapped[str] = mapped_column(String(15))
    description: Mapped[str] = mapped_column(String(500))
    evidence: Mapped[dict] = mapped_column(JSONB)


class PlanScenario(Record, Timestamp, Base):
    __tablename__ = "plan_scenarios"
    __table_args__ = (CheckConstraint("horizon BETWEEN 1 AND 12", name="scenario_horizon"),)
    title: Mapped[str] = mapped_column(String(160))
    actor_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    assessment_id: Mapped[int] = mapped_column(ForeignKey("assessment_runs.id"), index=True)
    parent_run_id: Mapped[int | None] = mapped_column(ForeignKey("plan_runs.id", use_alter=True, name="fk_scenario_parent_run"))
    version_no: Mapped[int] = mapped_column(default=1)
    start_month: Mapped[date]
    horizon: Mapped[int]
    scope: Mapped[str] = mapped_column(String(30), default="organization")
    config: Mapped[dict] = mapped_column(JSONB)
    input_fingerprint: Mapped[str] = mapped_column(String(64))
    snapshots: Mapped[dict] = mapped_column(JSONB)


class ScenarioLimit(Record, Base):
    __tablename__ = "scenario_limits"
    __table_args__ = (
        UniqueConstraint("scenario_id", "resource", "month", "scope", postgresql_nulls_not_distinct=True),
        CheckConstraint("amount >= 0", name="scenario_limit_amount"),
    )
    scenario_id: Mapped[int] = mapped_column(ForeignKey("plan_scenarios.id"), index=True)
    resource: Mapped[str] = mapped_column(String(35))
    month: Mapped[date | None]
    scope: Mapped[str] = mapped_column(String(80), default="")
    amount: Mapped[int] = mapped_column(BigInteger)


class PlanRun(Record, Timestamp, Base):
    __tablename__ = "plan_runs"
    __table_args__ = (
        UniqueConstraint("scenario_id", "algorithm", "version_no"),
        CheckConstraint("algorithm IN ('greedy','milp')", name="plan_algorithm"),
        CheckConstraint("job_state IN ('queued','running','finished','failed','cancelled')", name="plan_job_state"),
        CheckConstraint("status IN ('draft','calculated','submitted','approved','returned','in_execution','completed','cancelled')", name="plan_workflow"),
    )
    scenario_id: Mapped[int] = mapped_column(ForeignKey("plan_scenarios.id"), index=True)
    actor_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    algorithm: Mapped[str] = mapped_column(String(10))
    version_no: Mapped[int]
    status: Mapped[str] = mapped_column(String(20), default="draft", index=True)
    job_state: Mapped[str] = mapped_column(String(12), index=True)
    job_token: Mapped[str] = mapped_column(String(40))
    solver_status: Mapped[str | None] = mapped_column(String(32))
    objective: Mapped[Decimal | None] = mapped_column(Numeric(16, 2))
    runtime_seconds: Mapped[float | None]
    error: Mapped[list] = mapped_column(JSONB, default=list)
    started_at: Mapped[datetime | None] = mapped_column(TZ)
    finished_at: Mapped[datetime | None] = mapped_column(TZ)
    submitted_by: Mapped[int | None] = mapped_column(ForeignKey("users.id"))
    superseded_by: Mapped[int | None] = mapped_column(ForeignKey("plan_runs.id"))


class PlanItem(Record, Base):
    __tablename__ = "plan_items"
    __table_args__ = (
        UniqueConstraint("run_id", "asset_id"),
        CheckConstraint("cost_rub >= 0 AND mass_kg > 0 AND priority BETWEEN 0 AND 100", name="plan_item_amounts"),
        CheckConstraint("status IN ('planned','prepared','handed_over','completion_pending','completed','deferred','cancelled')",
                        name="plan_item_workflow"),
    )
    run_id: Mapped[int] = mapped_column(ForeignKey("plan_runs.id"), index=True)
    snapshot_id: Mapped[int] = mapped_column(ForeignKey("asset_assessments.id"))
    asset_id: Mapped[int] = mapped_column(ForeignKey("assets.id"), index=True)
    contractor_id: Mapped[int] = mapped_column(ForeignKey("contractors.id"), index=True)
    month: Mapped[date] = mapped_column(index=True)
    planned_date: Mapped[date]
    cost_rub: Mapped[Decimal] = mapped_column(RUB)
    mass_kg: Mapped[Decimal] = mapped_column(KG)
    priority: Mapped[Decimal] = mapped_column(Numeric(33, 27))
    energy_kwh: Mapped[Decimal] = mapped_column(Numeric(28, 16))
    status: Mapped[str] = mapped_column(String(22), default="planned", index=True)


class PlanMetric(Base):
    __tablename__ = "plan_metrics"
    run_id: Mapped[int] = mapped_column(ForeignKey("plan_runs.id"), primary_key=True)
    metric_key: Mapped[str] = mapped_column(String(60), primary_key=True)
    value: Mapped[Decimal | None] = mapped_column(Numeric(36, 20))
    unit: Mapped[str] = mapped_column(String(22))
    status: Mapped[str] = mapped_column(String(30))
    details: Mapped[dict] = mapped_column(JSONB)


class Approval(Record, Timestamp, Base):
    __tablename__ = "approvals"
    run_id: Mapped[int] = mapped_column(ForeignKey("plan_runs.id"), index=True)
    actor_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    decision: Mapped[str] = mapped_column(String(20))
    comment: Mapped[str] = mapped_column(String(1000))


class ActiveReservation(Base):
    __tablename__ = "active_reservations"
    __table_args__ = (CheckConstraint("cost_cents >= 0 AND mass_grams > 0", name="reservation_amounts"),)
    asset_id: Mapped[int] = mapped_column(ForeignKey("assets.id"), primary_key=True)
    plan_item_id: Mapped[int] = mapped_column(ForeignKey("plan_items.id"), unique=True)
    run_id: Mapped[int] = mapped_column(ForeignKey("plan_runs.id"), index=True)
    month: Mapped[date] = mapped_column(index=True)
    contractor_id: Mapped[int] = mapped_column(ForeignKey("contractors.id"), index=True)
    department: Mapped[str] = mapped_column(ForeignKey("departments.code"))
    cost_cents: Mapped[int] = mapped_column(BigInteger)
    mass_grams: Mapped[int] = mapped_column(BigInteger)


class ExecutionEvent(Record, Timestamp, Base):
    __tablename__ = "execution_events"
    __table_args__ = (CheckConstraint("actual_cost >= 0", name="execution_cost"),)
    plan_item_id: Mapped[int] = mapped_column(ForeignKey("plan_items.id"), index=True)
    actor_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    transition: Mapped[str] = mapped_column(String(24))
    event_date: Mapped[date]
    actual_cost: Mapped[Decimal | None] = mapped_column(RUB)
    evidence_ref: Mapped[str] = mapped_column(String(250), default="")
    comment: Mapped[str] = mapped_column(String(1000), default="")
    details: Mapped[dict] = mapped_column(JSONB, default=dict)
