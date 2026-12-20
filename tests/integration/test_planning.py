import os
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from time import sleep
from uuid import uuid4

import pytest
from redis.exceptions import RedisError
from rq import SimpleWorker
from rq.serializers import JSONSerializer
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import settings
from app.models.planning import ActiveReservation, PlanRun
from app.services.contractors import seed_demo_contractors
from app.services.common import now
from app.services.generator import generate
from app.services.imports import COLUMNS
from app.tasks.queue import PlanningJob, calculate, queue

AS_OF = "2026-01-01"
D = "/api"


@pytest.fixture
def real_queue(database, monkeypatch):
    cfg = settings()
    test_url = cfg.test_redis_url
    if not test_url:
        pytest.skip("Не задан TEST_REDIS_URL для отдельной Redis DB.")
    if test_url == cfg.redis_url:
        pytest.fail("Для проверок требуется отдельная Redis DB.")
    monkeypatch.setattr(cfg, "redis_url", test_url)
    monkeypatch.setattr(cfg, "queue_name", f"disposal-test-{uuid4().hex}")
    instance = queue()
    try:
        instance.connection.ping()
    except RedisError:
        pytest.skip("Тестовая Redis недоступна.")
    yield instance
    instance.delete(delete_jobs=True)


def drain(instance):
    worker_type = SimpleWorker
    if os.name == "nt":
        from app.tasks.windows_worker import WindowsWorker

        worker_type = WindowsWorker
    worker = worker_type([instance], connection=instance.connection, serializer=JSONSerializer, job_class=PlanningJob)
    worker.work(burst=True, logging_level="ERROR")


def demo_asset(number, *, bearing=False):
    data = generate(count=1)[0].model_dump(mode="json", include=set(COLUMNS))
    return data | {
        "inventory_number": number, "category": "pc", "location": "central", "department": "it", "status": "idle",
        "purchase_date": "2015-01-01", "commissioning_date": "2015-01-02", "normative_life_months": 60,
        "condition_state": "repairable", "condition_score": 1, "last_operational_use_date": "2025-01-01",
        "inspection_date": AS_OF, "power_watts": "100", "powered_hours_per_day": "12", "mass_kg": "5",
        "estimated_monthly_maintenance_rub": "600", "estimated_prep_cost_rub": "100", "logistics_rub": "20",
        "data_bearing": bearing, "sanitization_status": "pending" if bearing else "not_required",
        "retirement_authorized": True, "earliest_ready_date": AS_OF, "hold_reason": "", "reuse_assessment": "not_feasible",
        "reuse_assessment_reason": "Учебное подтверждение", "critical_service": False, "replacement_required": False,
    }


def setup_catalog(database, account):
    admin = account("admin")
    with Session(database) as db:
        seed_demo_contractors(db, admin)
        db.commit()


def new_assessment(planner):
    reply = planner.post(D + "/assessments", json={"as_of": AS_OF})
    assert reply.status_code == 201, reply.text
    return reply.json()["id"]


def new_scenario(planner, assessment, *, title="Сценарий", **constraints):
    response = planner.post(D + "/scenarios", json={"title": title, "assessment_id": assessment,
        "constraints": {"as_of": AS_OF, "start_month": AS_OF, "horizon": 1, "total_budget_rub": 1500,
                        "seconds": 2, "secondary_seconds": 2} | constraints})
    assert response.status_code == 201, response.text
    return response.json()["id"]


def start(planner, scenario, algorithms=None, retry=False):
    response = planner.post(f"{D}/scenarios/{scenario}/runs", json={"algorithms": algorithms or ["greedy", "milp"], "retry": retry})
    assert response.status_code == 202, response.text
    return [run["id"] for run in response.json()]


def event(client, item, action, day="2026-01-31", **fields):
    return client.post(f"{D}/plan-items/{item}/{action}", json={"event_date": day} | fields)


def test_real_redis_full_workflow_and_immutable_result(database, client_for, account, real_queue):
    setup_catalog(database, account)
    planner = client_for("planner")
    approver = client_for("approver")
    row = planner.post(D + "/assets", json=demo_asset("ONE", bearing=True)).json()
    assessment = new_assessment(planner)
    scenario = new_scenario(planner, assessment)
    greedy_id, run = start(planner, scenario)
    assert start(planner, scenario) == [greedy_id, run]
    drain(real_queue)
    detail = planner.get(f"{D}/runs/{run}").json()
    assert detail["job_state"] == "finished" and detail["solver_status"] == "optimal", detail
    assert detail["progress"] == 100
    with Session(database) as db:
        token = db.get(PlanRun, run).job_token
    calculate(run, token)
    items = planner.get(f"{D}/runs/{run}/items").json()
    assert len(items) == 1
    item = items[0]["id"]
    compare = planner.get(f"{D}/comparisons", params={"left": greedy_id, "right": run}).json()
    assert compare["compatible"] and compare["both_feasible"]
    assert planner.post(f"{D}/runs/{run}/submit", json={}).json()["status"] == "submitted"
    assert planner.post(f"{D}/runs/{run}/approve", json={}).status_code == 403
    approved = approver.post(f"{D}/runs/{run}/approve", json={})
    assert approved.status_code == 200 and approved.json()["status"] == "approved", approved.text
    assert event(planner, item, "handover", evidence_ref="Акт").status_code == 409
    assert event(planner, item, "prepare", evidence_ref="Списание", writeoff_confirmed=True).status_code == 422
    prepared = event(planner, item, "prepare", evidence_ref="Списание", writeoff_confirmed=True, sanitization_ref="Проверка специалиста")
    assert prepared.status_code == 200, prepared.text
    assert event(planner, item, "handover", day="2026-01-30", evidence_ref="Акт").status_code == 422
    handed = event(planner, item, "handover", evidence_ref="Акт")
    assert handed.status_code == 200, handed.text
    before = planner.get(f"{D}/runs/{run}/fact").json()
    assert before["handed"] == 1 and before["actual_known_rub"] is None
    assert event(planner, item, "completion-request", evidence_ref="Подтверждение", actual_cost="210.25").status_code == 200
    assert event(planner, item, "confirm-completion").status_code == 403
    assert event(approver, item, "confirm-completion").status_code == 200
    after = planner.get(f"{D}/runs/{run}/fact").json()
    assert after["handed"] == after["completed"] == 1 and after["actual_known_rub"] == "210.25"
    assert planner.get(f"{D}/runs/{run}").json()["status"] == "completed"
    assert planner.get(f"{D}/assets/{row['id']}").json()["asset"]["status"] == "disposed"
    assert planner.get(f"{D}/runs/{run}/metrics").json() == detail["metrics"]


def test_concurrent_approval_rechecks_other_plans(database, client_for, account, real_queue):
    setup_catalog(database, account)
    planner = client_for("planner")
    approver = client_for("approver")
    assert planner.post(D + "/assets", json=demo_asset("SAME")).status_code == 201
    assessment = new_assessment(planner)
    first, second = [start(planner, new_scenario(planner, assessment, title=label), ["greedy"])[0] for label in ("Первый", "Второй")]
    drain(real_queue)
    for run in (first, second):
        assert planner.post(f"{D}/runs/{run}/submit", json={}).status_code == 200

    def approve(key):
        return approver.post(f"{D}/runs/{key}/approve", json={}).status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(approve, (first, second))) == [200, 409]
    with Session(database) as db:
        assert len(list(db.scalars(select(ActiveReservation)))) == 1


def test_stale_snapshot_return_revision_and_budget_conflict(database, client_for, account, real_queue):
    setup_catalog(database, account)
    planner = client_for("planner")
    approver = client_for("approver")
    first = planner.post(D + "/assets", json=demo_asset("BEFORE")).json()
    assessment = new_assessment(planner)
    run = start(planner, new_scenario(planner, assessment), ["milp"])[0]
    drain(real_queue)
    assert planner.post(f"{D}/runs/{run}/submit", json={}).status_code == 200
    assert planner.patch(f"{D}/assets/{first['id']}", json={"version_no": 1, "changes": {"name": "Обновление"}}).status_code == 200
    assert approver.post(f"{D}/runs/{run}/approve", json={}).status_code == 409
    assert approver.post(f"{D}/runs/{run}/return", json={}).status_code == 422
    assert approver.post(f"{D}/runs/{run}/return", json={"comment": "Обновить исходные сведения"}).status_code == 200
    revision = planner.post(f"{D}/runs/{run}/revise", json={"title": "Уточнение"})
    assert revision.status_code == 201 and revision.json()["version"] == 2, revision.text
    new_run = start(planner, revision.json()["id"], ["milp"])[0]
    drain(real_queue)
    assert planner.post(f"{D}/runs/{new_run}/submit", json={}).status_code == 200
    assert approver.post(f"{D}/runs/{new_run}/approve", json={}).status_code == 200
    assert not planner.get(f"{D}/comparisons", params={"left": run, "right": new_run}).json()["compatible"]
    cancelled = planner.post(f"{D}/runs/{new_run}/cancel", json={"comment": "Пересмотр потребности"})
    assert cancelled.status_code == 200 and cancelled.json()["status"] == "cancelled", cancelled.text


def test_queue_unavailable_attempt_can_be_retried(database, client_for, account, real_queue, monkeypatch):
    setup_catalog(database, account)
    planner = client_for("planner")
    assert planner.post(D + "/assets", json=demo_asset("RETRY")).status_code == 201
    key = new_scenario(planner, new_assessment(planner))
    with monkeypatch.context() as broken:
        broken.setattr(settings(), "redis_url", "redis://127.0.0.1:1/5")
        assert planner.post(f"{D}/scenarios/{key}/runs", json={"algorithms": ["milp"]}).status_code == 503
    with Session(database) as db:
        previous = db.scalar(select(PlanRun))
        assert previous.job_state == "failed"
    run = start(planner, key, ["milp"], retry=True)[0]
    drain(real_queue)
    state = planner.get(f"{D}/runs/{run}").json()
    assert state["attempt"] == 2 and state["job_state"] == "finished"


def test_common_month_limit_conflict_between_different_assets(database, client_for, account, real_queue):
    setup_catalog(database, account)
    planner = client_for("planner")
    approver = client_for("approver")
    assets = [planner.post(D + "/assets", json=demo_asset(number) | {
        "mandatory_retirement_reason": "Учебное решение о включении в план"
    }).json()["id"] for number in ("ALPHA", "BETA")]
    assessment = new_assessment(planner)
    runs = [
        start(planner, new_scenario(planner, assessment, mandatory={str(key): None}, monthly={AS_OF: {"units": 1}}), ["milp"])[0]
        for key in assets
    ]
    drain(real_queue)
    for run in runs:
        response = planner.post(f"{D}/runs/{run}/submit", json={})
        assert response.status_code == 200, response.text
    assert approver.post(f"{D}/runs/{runs[0]}/approve", json={}).status_code == 200
    rejected = approver.post(f"{D}/runs/{runs[1]}/approve", json={})
    assert rejected.status_code == 409 and "лимит" in rejected.json()["detail"], rejected.text


def test_lost_redis_job_reconciles_then_restarts(database, client_for, account, real_queue):
    setup_catalog(database, account)
    planner = client_for("planner")
    assert planner.post(D + "/assets", json=demo_asset("LOST")).status_code == 201
    scenario = new_scenario(planner, new_assessment(planner))
    run = start(planner, scenario, ["greedy"])[0]
    with Session(database) as db:
        row = db.get(PlanRun, run)
        job = real_queue.fetch_job("disposal-" + row.job_token)
        job.delete()
        row.created_at = now() - timedelta(minutes=2)
        db.commit()
    state = planner.get(f"{D}/runs/{run}").json()
    assert state["job_state"] == "failed"
    retry = start(planner, scenario, ["greedy"], retry=True)[0]
    drain(real_queue)
    assert planner.get(f"{D}/runs/{retry}").json()["job_state"] == "finished"


def test_rq_timeout_keeps_no_partial_result(database, client_for, account, real_queue, monkeypatch):
    from app.tasks import queue as task_module

    setup_catalog(database, account)
    planner = client_for("planner")
    assert planner.post(D + "/assets", json=demo_asset("TIMEOUT")).status_code == 201
    key = new_scenario(planner, new_assessment(planner))
    run = start(planner, key, ["milp"])[0]
    with Session(database) as db:
        token = db.get(PlanRun, run).job_token
    job = real_queue.fetch_job("disposal-" + token)
    job.timeout = 1
    job.save()
    with monkeypatch.context() as slowed:
        if os.name == "nt":
            from app.tasks import windows_worker

            popen = windows_worker.subprocess.Popen

            def blocked_child(command, **kwargs):
                return popen([sys.executable, "-c", "import sys, time; sys.stdin.buffer.read(1); time.sleep(20)"], **kwargs)

            slowed.setattr(windows_worker.subprocess, "Popen", blocked_child)
        else:
            slowed.setattr(task_module, "solve", lambda problem: sleep(3))
        drain(real_queue)
    state = planner.get(f"{D}/runs/{run}").json()
    assert state["job_state"] == "failed"
    assert not state["metrics"]
    assert planner.get(f"{D}/runs/{run}/items").json() == []
    retry = start(planner, key, ["milp"], retry=True)[0]
    drain(real_queue)
    assert planner.get(f"{D}/runs/{retry}").json()["solver_status"] == "optimal"


@pytest.mark.skipif(os.name != "nt", reason="Проверка восстановления после исчезновения Windows worker.")
def test_native_worker_without_lease_is_reconciled(database, client_for, account, real_queue):
    setup_catalog(database, account)
    planner = client_for("planner")
    assert planner.post(D + "/assets", json=demo_asset("WINDOWS-STOP")).status_code == 201
    run = start(planner, new_scenario(planner, new_assessment(planner)), ["greedy"])[0]
    with Session(database) as db:
        row = db.get(PlanRun, run)
        job = real_queue.fetch_job("disposal-" + row.job_token)
        job.meta["windows_supervised"] = True
        job.save_meta()
        job.set_status("started")
        row.job_state = "running"
        row.started_at = now() - timedelta(seconds=30)
        db.commit()
    report = planner.get(f"{D}/runs/{run}").json()
    assert report["job_state"] == "failed"
    assert report["metrics"] == {}
