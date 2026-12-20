from fastapi import APIRouter, Depends, Query
from sqlalchemy import select

from app.models.planning import AssessmentRun, PlanRun, PlanScenario
from app.services.auth import Approver, Db, LoggedIn, Planner, require_csrf
from app.services.execution import Decision, Event, Revision, approval, cancel, create_revision, plan_fact, submit, transition
from app.services.planning import (
    AssessmentInput, RunInput, ScenarioInput, approval_history, assessment_output, assessment_rows, comparison,
    create_assessment, create_scenario, get_row, plan_items, read_metrics, run_output, scenario_output,
)
from app.tasks.queue import enqueue, progress, reconcile

router = APIRouter(prefix="/api", tags=["Оценка и планирование"])
csrf = [Depends(require_csrf)]


@router.get("/assessments")
def assessments(db: Db, user: LoggedIn):
    return [assessment_output(row, db) for row in db.scalars(select(AssessmentRun).order_by(AssessmentRun.id.desc()).limit(100))]


@router.post("/assessments", status_code=201, dependencies=csrf)
def assessment_create(data: AssessmentInput, db: Db, user: Planner):
    row = create_assessment(db, user.id, data)
    db.commit()
    return assessment_output(row, db)


@router.get("/assessments/{key}/results")
def rating(key: int, db: Db, user: LoggedIn, page: int = Query(1, ge=1), page_size: int = Query(50, ge=1, le=100)):
    source = get_row(db, AssessmentRun, key, "Снимок оценки")
    rows = sorted(assessment_rows(db, key), key=lambda row: (row.priority is None, -(row.priority or 0), row.asset_id))
    return {"assessment": assessment_output(source, db), "total": len(rows),
            "items": [{"asset": item.snapshot, "result": item.result} for item in rows[(page - 1) * page_size:page * page_size]]}


@router.get("/scenarios")
def scenarios(db: Db, user: LoggedIn):
    return [scenario_output(db, row) for row in db.scalars(select(PlanScenario).order_by(PlanScenario.id.desc()).limit(100))]


@router.get("/scenarios/{key}")
def scenario(key: int, db: Db, user: LoggedIn):
    return scenario_output(db, get_row(db, PlanScenario, key, "Сценарий"), preview=True)


@router.post("/scenarios", status_code=201, dependencies=csrf)
def scenario_create(data: ScenarioInput, db: Db, user: Planner):
    row = create_scenario(db, user.id, data)
    db.commit()
    return scenario_output(db, row, preview=True)


@router.post("/scenarios/{key}/runs", status_code=202, dependencies=csrf)
def run_create(key: int, data: RunInput, db: Db, user: Planner):
    return enqueue(db, key, user.id, data)


@router.get("/runs")
def runs(db: Db, user: LoggedIn):
    return [run_output(db, row) for row in db.scalars(select(PlanRun).order_by(PlanRun.id.desc()).limit(100))]


@router.get("/runs/{key}")
def run_detail(key: int, db: Db, user: LoggedIn):
    row = get_row(db, PlanRun, key, "Расчёт")
    reconcile(db, row)
    db.commit()
    return run_output(db, row) | {"progress": progress(row), "decisions": approval_history(db, key)}


@router.get("/runs/{key}/items")
def run_items(key: int, db: Db, user: LoggedIn):
    get_row(db, PlanRun, key, "Расчёт")
    return plan_items(db, key)


@router.get("/runs/{key}/metrics")
def metrics(key: int, db: Db, user: LoggedIn):
    get_row(db, PlanRun, key, "Расчёт")
    return read_metrics(db, key)


@router.get("/runs/{key}/fact")
def fact(key: int, db: Db, user: LoggedIn):
    get_row(db, PlanRun, key, "Расчёт")
    return plan_fact(db, key)


@router.get("/comparisons")
def compare_runs(left: int, right: int, db: Db, user: LoggedIn):
    return comparison(db, left, right)


@router.post("/runs/{key}/submit", dependencies=csrf)
def run_submit(key: int, data: Decision, db: Db, user: Planner):
    row = submit(db, key, user, data.comment)
    db.commit()
    return run_output(db, row)


@router.post("/runs/{key}/approve", dependencies=csrf)
def run_approve(key: int, data: Decision, db: Db, user: Approver):
    row = approval(db, key, user, "approve", data.comment)
    db.commit()
    return run_output(db, row)


@router.post("/runs/{key}/return", dependencies=csrf)
def run_return(key: int, data: Decision, db: Db, user: Approver):
    row = approval(db, key, user, "return", data.comment)
    db.commit()
    return run_output(db, row)


@router.post("/runs/{key}/cancel", dependencies=csrf)
def run_cancel(key: int, data: Decision, db: Db, user: Planner):
    row = cancel(db, key, user, data.comment)
    db.commit()
    return run_output(db, row)


@router.post("/runs/{key}/revise", status_code=201, dependencies=csrf)
def run_revision(key: int, data: Revision, db: Db, user: Planner):
    row = create_revision(db, key, user, data)
    db.commit()
    return scenario_output(db, row)


@router.post("/plan-items/{key}/{action}", dependencies=csrf)
def execution(key: int, action: str, data: Event, db: Db, user: LoggedIn):
    row = transition(db, key, user, action, data)
    db.commit()
    return {"id": row.id, "status": row.status}
