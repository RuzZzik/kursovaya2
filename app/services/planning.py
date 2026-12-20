import json
from datetime import date
from decimal import Decimal
from typing import Literal

from pydantic import Field
from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.models import AssetRow, Category, SourceVersion
from app.models.planning import (
    ActiveReservation, Approval, AssessmentRun, AssetAssessment, ExecutionEvent, Methodology,
    PlanItem, PlanMetric, PlanRun, PlanScenario, Recommendation, ScenarioLimit,
)
from app.services.common import PLANNING_LOCK, audit, canonical, fail, lock, now, sha
from app.services.contractors import from_catalogue
from app.services.domain import Asset, Contractor, Method, Reference, Reservation, Scenario, Schema
from app.services.inventory import AssetFilters, asset_query, domain_asset
from app.services.metrics import compare, fleet_metrics, plan_metrics
from app.services.optimizer import Problem, Result, build_problem

Algorithm = Literal["greedy", "milp"]
FEASIBLE = {"greedy", "optimal", "feasible_not_proven"}
METRIC_UNITS = {
    "z": "балл-мес.", "count": "шт.", "mass_kg": "кг", "cost_rub": "руб.",
    "priority_sum": "балл", "mean_priority": "балл", "budget_rub": "руб.", "reserved_budget_rub": "руб.",
    "budget_used_pct": "%", "budget_remaining_rub": "руб.", "energy_saved_kwh": "кВт·ч",
    "electricity_saved_rub": "руб.", "maintenance_saved_rub": "руб.", "gross_rub": "руб.", "net_rub": "руб.", "co2e_kg": "кг CO₂e",
}


class Scope(Schema):
    category: str = Field(default="", max_length=80)
    department: str = Field(default="", max_length=80)
    location: str = Field(default="", max_length=80)


class AssessmentInput(Schema):
    as_of: date
    scope: Scope = Field(default_factory=Scope)
    method: Method | None = None


class ScenarioInput(Schema):
    title: str = Field(min_length=1, max_length=160)
    assessment_id: int = Field(ge=1)
    constraints: Scenario
    contractor_ids: list[int] | None = None


class RunInput(Schema):
    algorithms: list[Algorithm] = Field(default_factory=lambda: ["greedy", "milp"], min_length=1, max_length=2)
    retry: bool = False


def json_data(data):
    return json.loads(json.dumps(data, ensure_ascii=False, default=str, allow_nan=False))


def current_method(db: Session) -> Method:
    from app.models.administration import GlobalMethod

    active = db.get(GlobalMethod, 1)
    if active:
        return Method.model_validate(db.get(Methodology, active.methodology_id).config)
    rows = db.scalars(select(Category).order_by(Category.code))
    return Method(references={row.code: Reference(monthly_kwh=row.reference_kwh, monthly_maintenance_rub=row.reference_maintenance)
                              for row in rows})


def save_method(db: Session, actor_id: int, method: Method) -> Methodology:
    config = method.model_dump(mode="json")
    fingerprint = sha(canonical(config))
    db.execute(insert(Methodology).values(actor_id=actor_id, fingerprint=fingerprint,
                                           config=config).on_conflict_do_nothing(index_elements=["fingerprint"]))
    return db.scalar(select(Methodology).where(Methodology.fingerprint == fingerprint))


def consistent_contractors(contractors: list[Contractor]) -> list[dict]:
    return [entry.model_dump(mode="json") | {"locations": sorted(entry.locations),
                                           "unavailable_months": sorted(day.isoformat() for day in entry.unavailable_months)}
            for entry in contractors]


def reservations(db: Session, *, exclude_runs=()) -> list[Reservation]:
    query = select(ActiveReservation).order_by(ActiveReservation.asset_id)
    if exclude_runs:
        query = query.join(PlanItem, PlanItem.id == ActiveReservation.plan_item_id).where(
            ActiveReservation.run_id.not_in(exclude_runs) | PlanItem.status.not_in(("planned", "prepared")))
    return [Reservation.model_validate(row, from_attributes=True) for row in db.scalars(query)]


def get_row(db: Session, model, key: int, label: str, *, locked=False):
    query = select(model).where(model.id == key)
    value = db.scalar(query.with_for_update() if locked else query)
    if value is None:
        fail(404, label + " не найден.")
    return value


def create_assessment(db: Session, actor_id: int, data: AssessmentInput) -> AssessmentRun:
    lock(db)
    lock(db, PLANNING_LOCK, shared=False)
    method = data.method or current_method(db)
    version = save_method(db, actor_id, method)
    rows = list(db.scalars(asset_query(AssetFilters(**data.scope.model_dump()), data.as_of)))
    assets = [domain_asset(row) for row in rows]
    contractors = from_catalogue(db)
    reserved = reservations(db)
    context = Scenario(as_of=data.as_of, start_month=data.as_of.replace(day=1), candidate_limit=5000)
    problem = build_problem(assets, method, contractors, context, reserved)
    basis = {
        "assets": [asset.model_dump(mode="json") for asset in assets],
        "method": version.config, "as_of": data.as_of.isoformat(), "scope": data.scope.model_dump(),
    }
    snapshot = AssessmentRun(
        actor_id=actor_id, methodology_id=version.id, as_of=data.as_of, filters=data.scope.model_dump(),
        basis_hash=sha(canonical(basis)),
        reference_data={"contractors": consistent_contractors(contractors),
                        "reservations": [item.model_dump(mode="json") for item in reserved]},
        metrics=json_data(fleet_metrics(problem, method)),
    )
    db.add(snapshot)
    db.flush()
    source_ids = set()
    for row in rows:
        result = problem.assessments[row.id]
        db.add(AssetAssessment(
            assessment_id=snapshot.id, asset_id=row.id, asset_version=row.version_no, source_version_id=row.source_version_id,
            snapshot=problem.assets[row.id].model_dump(mode="json"), priority=result.score.priority, eligible=result.eligible,
            result=result.model_dump(mode="json"),
        ))
        db.add(Recommendation(assessment_id=snapshot.id, asset_id=row.id, rule="lifecycle", priority="attention" if result.reasons else "normal",
                              description=result.recommendation, evidence={"reasons": result.reasons}))
        if row.source_version_id:
            source_ids.add(row.source_version_id)
    if source_ids:
        db.execute(update(SourceVersion).where(SourceVersion.id.in_(source_ids)).values(last_accessed_at=now()))
    audit(db, actor_id, "assess", "assessment", snapshot.id, asset_count=len(assets), methodology_id=version.id)
    return snapshot


def assessment_rows(db: Session, assessment_id: int) -> list[AssetAssessment]:
    return list(db.scalars(select(AssetAssessment).where(AssetAssessment.assessment_id == assessment_id).order_by(AssetAssessment.asset_id)))


def assessment_output(row: AssessmentRun, db: Session) -> dict:
    return {"id": row.id, "actor_id": row.actor_id, "as_of": row.as_of.isoformat(), "filters": row.filters,
            "basis_hash": row.basis_hash, "method": db.get(Methodology, row.methodology_id).config,
            "metrics": row.metrics, "created_at": row.created_at.isoformat()}


def load_problem(db: Session, scenario: PlanScenario, *, reserved=None, contractors=None,
                 subset: list[Asset] | None = None) -> tuple[Problem, Method]:
    method = Method.model_validate(scenario.snapshots["method"])
    config = Scenario.model_validate(scenario.config)
    records = assessment_rows(db, scenario.assessment_id) if subset is None else []
    assets = [Asset.model_validate(row.snapshot) for row in records] if subset is None else subset
    providers = [Contractor.model_validate(row) for row in scenario.snapshots["contractors"]] if contractors is None else contractors
    booked = [Reservation.model_validate(row) for row in scenario.snapshots["reservations"]] if reserved is None else reserved
    return build_problem(assets, method, providers, config, booked), method


def create_scenario(db: Session, actor_id: int, data: ScenarioInput, parent: PlanRun | None = None) -> PlanScenario:
    lock(db)
    lock(db, PLANNING_LOCK, shared=False)
    origin = get_row(db, AssessmentRun, data.assessment_id, "Снимок оценки")
    if data.constraints.as_of != origin.as_of:
        fail(422, "Дата параметров должна совпадать с датой оценки.")
    live_contractors = from_catalogue(db)
    chosen = set(data.contractor_ids) if data.contractor_ids is not None else {item.id for item in live_contractors}
    if not chosen <= {item.id for item in live_contractors}:
        fail(422, "В списке исполнителей есть неизвестные идентификаторы.")
    providers = consistent_contractors([item for item in live_contractors if item.id in chosen])
    excluded_runs = (parent.id,) if parent and parent.status in {"approved", "in_execution"} else ()
    booked = [item.model_dump(mode="json") for item in reservations(db, exclude_runs=excluded_runs) if item.month in data.constraints.months]
    config = data.constraints.model_dump(mode="json")
    method = db.get(Methodology, origin.methodology_id).config
    unique_basis = {
        "assessment": origin.basis_hash, "contractors": providers, "reservations": booked,
        "as_of": config["as_of"], "start_month": config["start_month"], "horizon": config["horizon"], "formula": "milp-1",
    }
    scenario = PlanScenario(
        title=data.title, actor_id=actor_id, assessment_id=origin.id, parent_run_id=parent.id if parent else None,
        version_no=db.get(PlanScenario, parent.scenario_id).version_no + 1 if parent else 1,
        start_month=data.constraints.start_month, horizon=data.constraints.horizon, config=config,
        input_fingerprint=sha(canonical(unique_basis)), snapshots={"method": method, "contractors": providers, "reservations": booked,
                                                                    "assessment_basis": origin.basis_hash, "algorithm_version": "1.0"},
    )
    try:
        problem, _ = load_problem(db, scenario)
    except ValueError as exc:
        fail(422, str(exc))
    db.add(scenario)
    db.flush()
    for key, amount in problem.limits.items():
        db.add(ScenarioLimit(scenario_id=scenario.id, resource=key[0], month=key[1] if len(key) > 1 else None,
                             scope=str(key[2]) if len(key) > 2 else "", amount=amount))
    audit(db, actor_id, "create_scenario", "scenario", scenario.id, assessment_id=origin.id)
    return scenario


def scenario_output(db: Session, row: PlanScenario, *, preview=False) -> dict:
    report = {"id": row.id, "title": row.title, "assessment_id": row.assessment_id, "actor_id": row.actor_id,
              "version": row.version_no, "parent_run_id": row.parent_run_id, "config": row.config, "scope": row.scope,
              "input_fingerprint": row.input_fingerprint, "snapshots": row.snapshots}
    if preview:
        problem, method = load_problem(db, row)
        report["preview"] = json_data(fleet_metrics(problem, method))
        report["preview"]["assignable"] = sum(bool(group) for group in problem.options.values())
    return report


def persist_result(db: Session, run: PlanRun, scenario: PlanScenario, problem: Problem, method: Method, result: Result):
    metrics = plan_metrics(problem, result, method)
    snapshots = {row.asset_id: row.id for row in assessment_rows(db, scenario.assessment_id)}
    for item in result.items:
        db.add(PlanItem(run_id=run.id, snapshot_id=snapshots[item.asset_id], asset_id=item.asset_id,
                        contractor_id=item.contractor_id, month=item.month, planned_date=item.planned_date,
                        cost_rub=Decimal(item.cost_cents) / 100, mass_kg=Decimal(item.mass_grams) / 1000, priority=item.priority,
                        energy_kwh=problem.assessments[item.asset_id].score.energy_kwh or Decimal(0)))
    for key, value in metrics.items():
        numeric = isinstance(value, (int, float, Decimal)) and not isinstance(value, bool)
        db.add(PlanMetric(run_id=run.id, metric_key=key, value=value if numeric else None,
                          unit=METRIC_UNITS.get(key, ""), status=result.status, details={"data": json_data(value)}))
    run.solver_status = result.status
    run.status = "calculated" if result.feasible else "draft"
    run.job_state = "finished" if result.status != "failed" else "failed"
    run.runtime_seconds = result.runtime_seconds
    run.objective = metrics.get("z")
    run.error = result.reasons
    run.finished_at = now()
    db.add(PlanMetric(run_id=run.id, metric_key="cost_minimized", unit="", status=result.status,
                      details={"data": result.cost_minimized}))
    audit(db, run.actor_id, "calculation_result", "run", run.id, result=result.status, algorithm=run.algorithm)


def read_metrics(db: Session, run_id: int) -> dict:
    return {entry.metric_key: entry.details["data"] for entry in db.scalars(select(PlanMetric).where(PlanMetric.run_id == run_id))}


def run_output(db: Session, run: PlanRun) -> dict:
    scenario = db.get(PlanScenario, run.scenario_id)
    return {
        "id": run.id, "title": scenario.title, "scenario_id": run.scenario_id, "actor_id": run.actor_id,
        "algorithm": run.algorithm, "attempt": run.version_no, "status": run.status, "job_state": run.job_state,
        "solver_status": run.solver_status, "objective": str(run.objective) if run.objective is not None else None,
        "runtime_seconds": run.runtime_seconds, "messages": run.error, "created_at": run.created_at.isoformat(),
        "submitted_by": run.submitted_by, "superseded_by": run.superseded_by,
        "metrics": read_metrics(db, run.id),
    }


def plan_items(db: Session, run_id: int) -> list[dict]:
    events = {}
    for entry in db.scalars(select(ExecutionEvent).join(PlanItem).where(PlanItem.run_id == run_id)
                            .order_by(ExecutionEvent.id)):
        events.setdefault(entry.plan_item_id, []).append({
            "transition": entry.transition, "date": entry.event_date.isoformat(), "actor_id": entry.actor_id,
            "actual_cost": str(entry.actual_cost) if entry.actual_cost is not None else None, "evidence": entry.evidence_ref,
            "comment": entry.comment, "details": entry.details,
        })
    rows = db.execute(select(PlanItem, AssetAssessment.snapshot).join(AssetAssessment, PlanItem.snapshot_id == AssetAssessment.id)
                      .where(PlanItem.run_id == run_id).order_by(PlanItem.month, PlanItem.contractor_id, PlanItem.id))
    return [{"id": item.id, "asset_id": item.asset_id, "inventory_number": snapshot["inventory_number"], "name": snapshot["name"],
             "department": snapshot["department"], "category": snapshot["category"], "location": snapshot["location"],
             "ready_date": snapshot["earliest_ready_date"], "contractor_id": item.contractor_id, "status": item.status,
             "month": item.month.isoformat(), "planned_date": item.planned_date.isoformat(), "cost_rub": str(item.cost_rub),
             "mass_kg": str(item.mass_kg), "priority": str(item.priority), "energy_kwh": str(item.energy_kwh),
             "events": events.get(item.id, [])} for item, snapshot in rows]


def approval_history(db: Session, run_id: int) -> list[dict]:
    return [{"actor_id": entry.actor_id, "decision": entry.decision, "comment": entry.comment, "date": entry.created_at.isoformat()}
            for entry in db.scalars(select(Approval).where(Approval.run_id == run_id).order_by(Approval.id))]


def comparison(db: Session, left_id: int, right_id: int) -> dict:
    left, right = [get_row(db, PlanRun, key, "Расчёт") for key in (left_id, right_id)]
    first, second = [db.get(PlanScenario, entry.scenario_id) for entry in (left, right)]
    output = compare(read_metrics(db, left.id), read_metrics(db, right.id), first.input_fingerprint == second.input_fingerprint)
    return json_data(output) | {"left": run_output(db, left), "right": run_output(db, right),
                               "left_scenario": scenario_output(db, first), "right_scenario": scenario_output(db, second)}
