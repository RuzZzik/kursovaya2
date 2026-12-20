from datetime import date
from decimal import Decimal
from typing import Literal

from pydantic import Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import AssetRow, User
from app.models.planning import ActiveReservation, Approval, AssessmentRun, AssetAssessment, ExecutionEvent, Methodology, PlanItem, PlanRun, PlanScenario, ScenarioLimit
from app.services.common import PLANNING_LOCK, audit, fail, local_date, lock
from app.services.contractors import from_catalogue
from app.services.domain import Method, Money, Reservation, Schema, scaled
from app.services.inventory import AssetFilters, apply_values, asset_query, domain_asset, lookup, record_version, values
from app.services.optimizer import Assignment, cumulative_load, validate
from app.services.planning import (
    FEASIBLE, AssessmentInput, ScenarioInput, Scope, assessment_rows, create_assessment, create_scenario,
    get_row, load_problem, plan_items, reservations,
)
from app.services.priority import assess

OPEN_ITEMS = {"planned", "prepared"}
TRANSFERRED = {"handed_over", "completion_pending", "completed"}
TERMINAL_ITEMS = {"completed", "deferred", "cancelled"}


class Decision(Schema):
    comment: str = Field(default="", max_length=1000)


class Event(Schema):
    event_date: date
    evidence_ref: str = Field(default="", max_length=250)
    comment: str = Field(default="", max_length=1000)
    actual_cost: Money | None = None
    writeoff_confirmed: bool = False
    sanitization_ref: str = Field(default="", max_length=250)


class Revision(Schema):
    title: str = Field(min_length=1, max_length=160)
    assessment: AssessmentInput | None = None
    configuration: ScenarioInput | None = None


def in_transaction(db: Session):
    lock(db)
    lock(db, PLANNING_LOCK, shared=False)


def owned(run: PlanRun, user: User):
    if user.role != "planner" or run.actor_id != user.id:
        fail(403, "Действие доступно планировщику — автору расчёта.")


def written_decision(db: Session, run: PlanRun, user: User, decision: str, comment: str):
    db.add(Approval(run_id=run.id, actor_id=user.id, decision=decision, comment=comment))
    audit(db, user.id, decision, "run", run.id, workflow_status=run.status)


def submit(db: Session, run_id: int, user: User, comment: str) -> PlanRun:
    in_transaction(db)
    run = get_row(db, PlanRun, run_id, "Расчёт", locked=True)
    owned(run, user)
    if run.status != "calculated" or run.solver_status not in FEASIBLE:
        fail(409, "На согласование можно передать только допустимый расчёт.")
    if not db.scalar(select(PlanItem.id).where(PlanItem.run_id == run.id).limit(1)):
        fail(409, "Согласование пустого плана не требуется.")
    run.submitted_by = user.id
    run.status = "submitted"
    written_decision(db, run, user, "submit", comment)
    return run


def organization_capacity(db: Session, items: list[Reservation], scenario: PlanScenario, *, exclude_runs=()):
    live_ids = list(db.scalars(select(ActiveReservation.run_id).distinct()))
    involved = set(db.scalars(select(PlanRun.scenario_id).where(PlanRun.id.in_(set(live_ids) - set(exclude_runs))))) | {scenario.id}
    scenarios = {item.id: item for item in db.scalars(select(PlanScenario).where(PlanScenario.id.in_(involved)))}
    limits = list(db.scalars(select(ScenarioLimit).where(ScenarioLimit.scenario_id.in_(involved))))
    from app.services.domain import Scenario
    totals = {key: cumulative_load(items, Scenario.model_validate(value.config).months) for key, value in scenarios.items()}
    for rule in limits:
        key = (rule.resource,)
        if rule.month:
            key += (rule.month,)
        if rule.scope:
            key += (int(rule.scope) if rule.resource.startswith("contractor_") else rule.scope,)
        if totals[rule.scenario_id].get(key, 0) > rule.amount:
            fail(409, f"Действующие планы исчерпывают общий ресурс «{rule.resource}». Нужен пересчёт.")


def approval(db: Session, run_id: int, user: User, decision: Literal["approve", "return"], comment: str) -> PlanRun:
    in_transaction(db)
    run = get_row(db, PlanRun, run_id, "Расчёт", locked=True)
    if user.role != "approver" or user.id in {run.actor_id, run.submitted_by}:
        fail(403, "Решение принимает руководитель, не являющийся автором запроса.")
    if run.status != "submitted":
        fail(409, "Версия плана не ожидает решения.")
    if decision == "return":
        if not comment:
            fail(422, "Укажите причину возврата.")
        run.status = "returned"
        written_decision(db, run, user, "return", comment)
        return run
    scenario = db.get(PlanScenario, run.scenario_id)
    assessment = db.get(AssessmentRun, scenario.assessment_id)
    source_rows = assessment_rows(db, assessment.id)
    previous_versions = {row.asset_id: row.asset_version for row in source_rows}
    live = list(db.scalars(asset_query(AssetFilters(**assessment.filters), assessment.as_of)))
    if previous_versions != {row.id: row.version_no for row in live}:
        fail(409, "Исходный реестр изменился. Обновите оценку и создайте ревизию.")
    parent = db.get(PlanRun, scenario.parent_run_id) if scenario.parent_run_id else None
    replaces = (parent.id,) if parent and parent.status in {"approved", "in_execution"} else ()
    stored = list(db.scalars(select(PlanItem).where(PlanItem.run_id == run.id).with_for_update()))
    current = from_catalogue(db)
    snapshot = {entry["id"]: entry["version_no"] for entry in scenario.snapshots["contractors"]}
    used_contractors = {item.contractor_id for item in stored}
    if not used_contractors <= {item.id for item in current if item.version_no == snapshot.get(item.id)}:
        fail(409, "Условия исполнителя изменились. Создайте ревизию.")
    booked = reservations(db, exclude_runs=replaces)
    problem, _ = load_problem(db, scenario, reserved=booked, contractors=[item for item in current if item.id in snapshot])
    choices = [
        Assignment(asset_id=item.asset_id, contractor_id=item.contractor_id, month=item.month, planned_date=item.planned_date,
                   period=problem.scenario.months.index(item.month) + 1, cost_cents=scaled(item.cost_rub, 100),
                   priority=problem.assessments[item.asset_id].score.priority, mass_grams=scaled(item.mass_kg, 1000),
                   department=problem.assets[item.asset_id].department) for item in stored
    ]
    errors = validate(problem, choices)
    if errors:
        fail(409, "Утверждение заблокировано. " + " / ".join(errors[:3]))
    organization_capacity(db, [*booked, *choices], scenario, exclude_runs=replaces)
    if replaces:
        for item in db.scalars(select(PlanItem).where(PlanItem.run_id == parent.id, PlanItem.status.in_(OPEN_ITEMS)).with_for_update()):
            release(db, item)
            item.status = "cancelled"
            db.add(ExecutionEvent(plan_item_id=item.id, actor_id=user.id, transition="cancelled", event_date=local_date(),
                                  comment="Заменено утверждённой ревизией."))
        parent.status = "cancelled"
        parent.superseded_by = run.id
        written_decision(db, parent, user, "superseded", f"Утверждена версия {run.id}.")
        db.flush()
    item_ids = {item.asset_id: item.id for item in stored}
    for item in choices:
        db.add(ActiveReservation(run_id=run.id, plan_item_id=item_ids[item.asset_id], **item.model_dump(
            exclude={"period", "planned_date", "priority"})))
    run.status = "approved"
    written_decision(db, run, user, "approve", comment)
    return run


def release(db: Session, item: PlanItem):
    reservation = db.get(ActiveReservation, item.asset_id)
    if reservation and reservation.plan_item_id == item.id:
        db.delete(reservation)


def create_revision(db: Session, run_id: int, user: User, data: Revision) -> PlanScenario:
    in_transaction(db)
    run = get_row(db, PlanRun, run_id, "Расчёт", locked=True)
    owned(run, user)
    if run.status not in {"calculated", "returned", "approved", "in_execution", "cancelled"}:
        fail(409, "Для этой версии нельзя создать ревизию.")
    original = db.get(PlanScenario, run.scenario_id)
    previous = db.get(AssessmentRun, original.assessment_id)
    new = create_assessment(db, user.id, data.assessment or AssessmentInput(
        as_of=previous.as_of, scope=Scope(**previous.filters),
        method=Method.model_validate(db.get(Methodology, previous.methodology_id).config)))
    if data.configuration:
        body = data.configuration.model_copy(update={"assessment_id": new.id, "title": data.title})
    else:
        config = dict(original.config)
        config["as_of"] = new.as_of.isoformat()
        body = ScenarioInput(title=data.title, assessment_id=new.id, constraints=config,
                             contractor_ids=[row["id"] for row in original.snapshots["contractors"]])
    return create_scenario(db, user.id, body, parent=run)


def cancel(db: Session, run_id: int, user: User, comment: str) -> PlanRun:
    in_transaction(db)
    run = get_row(db, PlanRun, run_id, "Расчёт", locked=True)
    owned(run, user)
    if not comment:
        fail(422, "Укажите причину отмены.")
    if run.status == "draft" and run.job_state in {"queued", "running"}:
        run.job_state = run.solver_status = "cancelled"
    elif run.status in {"approved", "in_execution"}:
        for item in db.scalars(select(PlanItem).where(PlanItem.run_id == run.id, PlanItem.status.in_(OPEN_ITEMS)).with_for_update()):
            release(db, item)
            item.status = "cancelled"
            db.add(ExecutionEvent(plan_item_id=item.id, actor_id=user.id, transition="cancelled",
                                  event_date=local_date(), comment=comment))
    else:
        fail(409, "Этот план нельзя отменить в текущем статусе.")
    run.status = "cancelled"
    written_decision(db, run, user, "cancel", comment)
    return run


def finish_if_closed(db: Session, run: PlanRun):
    db.flush()
    if run.status != "cancelled" and not db.scalar(select(PlanItem.id)
          .where(PlanItem.run_id == run.id, PlanItem.status.not_in(TERMINAL_ITEMS)).limit(1)):
        run.status = "completed"


def record_asset_status(db: Session, asset: AssetRow, status: str, actor_id: int):
    next_value = values(asset).model_copy(update={"status": status, "powered_hours_per_day": Decimal(0)})
    asset.version_no += 1
    apply_values(asset, next_value)
    record_version(db, asset, actor_id, "status", ["status", "powered_hours_per_day"])


def transition(db: Session, item_id: int, user: User, action: str, data: Event) -> PlanItem:
    in_transaction(db)
    item = get_row(db, PlanItem, item_id, "Строка плана", locked=True)
    run = get_row(db, PlanRun, item.run_id, "Расчёт", locked=True)
    approvals = action in {"confirm-completion", "reject-completion"}
    if user.role != ("approver" if approvals else "planner") or approvals and user.id == run.actor_id:
        fail(403, "Роль не допускает это действие.")
    if run.status not in {"approved", "in_execution", "cancelled"}:
        fail(409, "Для исполнения нужен утверждённый план.")
    if run.status == "cancelled" and item.status not in TRANSFERRED:
        fail(409, "У отменённого плана можно закрыть только переданные позиции.")
    if data.event_date > local_date():
        fail(422, "Фактическая дата не может лежать в будущем.")
    previous = list(db.scalars(select(ExecutionEvent).where(ExecutionEvent.plan_item_id == item_id).order_by(ExecutionEvent.id)))
    if previous and data.event_date < previous[-1].event_date:
        fail(422, "Дата не может предшествовать предыдущему событию.")
    asset = lookup(db, item.asset_id, for_update=True)
    scenario = db.get(PlanScenario, run.scenario_id)
    method = Method.model_validate(scenario.snapshots["method"])
    live_contractors = from_catalogue(db)
    provider = next((entry for entry in live_contractors if entry.id == item.contractor_id), None)
    if action == "prepare" and item.status == "planned":
        if not data.evidence_ref or not data.writeoff_confirmed:
            fail(422, "Подтвердите списание и укажите основание подготовки.")
        if asset.data_bearing and not data.sanitization_ref:
            fail(422, "Укажите подтверждение специалиста по подготовке носителя.")
        if asset.data_bearing:
            if asset.sanitization_status == "blocked" or asset.hold_reason:
                fail(409, "Сначала снимите специализированную блокировку в карточке.")
            asset.sanitization_status = "confirmed"
            asset.version_no += 1
            apply_values(asset, values(asset))
            record_version(db, asset, user.id, "record_sanitization", ["sanitization_status"])
        item.status = "prepared"
    elif action == "handover" and item.status == "prepared":
        approved_asset = db.get(AssetAssessment, item.snapshot_id).snapshot
        if any(approved_asset[key] != getattr(asset, key) for key in ("department", "location", "category")) or asset.mass_kg != item.mass_kg:
            fail(409, "Изменились площадка, категория, подразделение или масса. Пересогласуйте позицию.")
        readiness = assess(domain_asset(asset), data.event_date, method, [provider] if provider else [])
        # Порог определяется утверждённым снимком. При передаче повторно проверяются операционные условия.
        blockers = [reason for reason in readiness.reasons if reason != "Приоритет ниже порога"]
        prepared = next((row for row in reversed(previous) if row.transition == "prepared"), None)
        if (blockers or not provider or not provider.accepts(domain_asset(asset), data.event_date)
                or data.event_date < asset.earliest_ready_date or not prepared or not prepared.details.get("writeoff")
                or asset.data_bearing and (asset.sanitization_status != "confirmed" or not prepared.details.get("sanitization_ref"))):
            fail(409, "Передача заблокирована. " + " / ".join(blockers or ["Проверьте готовность, исполнителя и носитель."]))
        if not data.evidence_ref:
            fail(422, "Укажите подтверждение передачи.")
        reservation = db.get(ActiveReservation, item.asset_id)
        if not reservation or reservation.plan_item_id != item.id:
            fail(409, "Действующее резервирование отсутствует.")
        month = data.event_date.replace(day=1)
        candidates = [entry for entry in reservations(db) if entry.asset_id != item.asset_id]
        revised = Reservation.model_validate(reservation, from_attributes=True).model_copy(update={"month": month})
        capacity = provider.capacities.get(month, provider.default_capacity)
        participants = [entry for entry in [*candidates, revised] if entry.month == month and entry.contractor_id == provider.id]
        if ((capacity.units is not None and len(participants) > capacity.units) or
            (capacity.mass_kg is not None and sum(entry.mass_grams for entry in participants) > scaled(capacity.mass_kg, 1000))):
            fail(409, "На фактический месяц не хватает ёмкости исполнителя.")
        if month != reservation.month:
            from app.services.domain import Scenario
            if month not in Scenario.model_validate(scenario.config).months:
                fail(409, "Фактический месяц за пределами горизонта. Требуется новая ревизия.")
            organization_capacity(db, [*candidates, revised], scenario)
            reservation.month = month
        item.status = "handed_over"
        record_asset_status(db, asset, "handed_over", user.id)
    elif action == "completion-request" and item.status == "handed_over":
        if data.actual_cost is None or not data.evidence_ref:
            fail(422, "Укажите фактические расходы и подтверждающий документ.")
        item.status = "completion_pending"
    elif action == "confirm-completion" and item.status == "completion_pending":
        item.status = "completed"
        record_asset_status(db, asset, "disposed", user.id)
    elif action == "reject-completion" and item.status == "completion_pending":
        if not data.comment:
            fail(422, "Укажите причину отказа в завершении.")
        item.status = "handed_over"
    elif action in {"defer", "cancel-item"} and item.status in OPEN_ITEMS:
        if not data.comment:
            fail(422, "Укажите причину переноса или отмены.")
        item.status = "deferred" if action == "defer" else "cancelled"
        release(db, item)
    else:
        fail(409, "Переход не разрешён из текущего состояния позиции.")
    db.add(ExecutionEvent(plan_item_id=item.id, actor_id=user.id, transition=item.status, event_date=data.event_date,
                          actual_cost=data.actual_cost if action == "completion-request" else None,
                          evidence_ref=data.evidence_ref, comment=data.comment,
                          details={"writeoff": data.writeoff_confirmed, "sanitization_ref": data.sanitization_ref} if action == "prepare" else {}))
    if run.status == "approved":
        run.status = "in_execution"
    audit(db, user.id, action, "plan_item", item.id, status=item.status)
    finish_if_closed(db, run)
    return item


def plan_fact(db: Session, run_id: int, as_of: date | None = None) -> dict:
    as_of = as_of or local_date()
    run = db.get(PlanRun, run_id)
    tracking = run.status in {"approved", "in_execution", "completed", "cancelled"}
    rows = []
    for item in plan_items(db, run_id):
        handover = next((event for event in item["events"] if event["transition"] == "handed_over" and event["evidence"]), None)
        completion = next((event for event in reversed(item["events"]) if event["transition"] == "completion_pending"), None)
        actual = Decimal(completion["actual_cost"]) if completion and item["status"] in {"completion_pending", "completed"} else None
        handed_at = date.fromisoformat(handover["date"]) if handover else None
        planned = date.fromisoformat(item["planned_date"])
        relevant_open = tracking and item["status"] not in {"cancelled", "deferred"}
        rows.append(item | {"handed_at": handed_at.isoformat() if handed_at else None,
                            "actual_cost": str(actual) if actual is not None else None,
                            "difference": str(actual - Decimal(item["cost_rub"])) if actual is not None else None,
                            "late_days": max(0, ((handed_at or as_of) - planned).days) if relevant_open else None})
    known = [row for row in rows if row["actual_cost"] is not None]
    transferred = [row for row in rows if row["handed_at"]]
    return {"items": rows, "handed": len(transferred), "completed": sum(row["status"] == "completed" for row in rows),
            "mass_handed_kg": str(sum((Decimal(row["mass_kg"]) for row in transferred), Decimal(0))),
            "actual_known_rub": str(sum(Decimal(row["actual_cost"]) for row in known)) if known else None,
            "known_count": len(known), "late_count": sum(bool(row["late_days"]) for row in rows),
            "actual_partial": len(known) < len(transferred)}
