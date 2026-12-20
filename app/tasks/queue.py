import os
from datetime import timedelta
from uuid import uuid4

from redis import Redis
from redis.exceptions import RedisError
from rq import Queue, Worker, get_current_job
from rq.job import Job
from rq.serializers import JSONSerializer
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import settings
from app.db import engine_for
from app.models.planning import PlanRun, PlanScenario
from app.services.common import PLANNING_LOCK, audit, fail, lock, now
from app.services.optimizer import greedy, solve
from app.services.planning import RunInput, get_row, load_problem, persist_result, run_output

JOB_TIMEOUT = 480
FUNCTION = "app.tasks.queue.calculate"
LEASE_TTL = 20


def job_lease(job_id: str) -> str:
    return f"disposal:worker-lease:{job_id}"


class PlanningJob(Job):
    def calculation_args(self) -> tuple[int, str]:
        if (self.func_name != FUNCTION or self.kwargs or len(self.args) != 2 or not isinstance(self.args[0], int)
                or not isinstance(self.args[1], str)):
            raise ValueError("Разрешены только внутренние задания расчёта.")
        return self.args

    def perform(self):
        run_id, token = self.calculation_args()
        if os.name == "nt":
            from app.tasks.windows_worker import run_supervised

            return run_supervised(self, run_id, token)
        return super().perform()


def queue(*, blocking=False) -> Queue:
    client = Redis.from_url(settings().redis_url, socket_connect_timeout=2, socket_timeout=None if blocking else 4)
    return Queue(settings().queue_name, connection=client, serializer=JSONSerializer, job_class=PlanningJob, default_timeout=JOB_TIMEOUT)


def enqueue(db: Session, scenario_id: int, actor_id: int, data: RunInput) -> list[dict]:
    lock(db)
    lock(db, PLANNING_LOCK, shared=False)
    scenario = get_row(db, PlanScenario, scenario_id, "Сценарий", locked=True)
    if scenario.actor_id != actor_id:
        fail(403, "Задания может запустить автор сценария.")
    runs, pending = [], []
    for algorithm in dict.fromkeys(data.algorithms):
        latest = db.scalar(select(PlanRun).where(PlanRun.scenario_id == scenario_id, PlanRun.algorithm == algorithm)
                           .order_by(PlanRun.version_no.desc()).limit(1))
        if latest:
            reconcile(db, latest)
        if latest and (latest.job_state in {"queued", "running", "finished"} or not data.retry):
            runs.append(latest)
            continue
        run = PlanRun(scenario_id=scenario_id, actor_id=actor_id, algorithm=algorithm, job_state="queued",
                      version_no=latest.version_no + 1 if latest else 1, job_token=uuid4().hex)
        db.add(run)
        db.flush()
        audit(db, actor_id, "queue_calculation", "run", run.id, algorithm=algorithm)
        pending.append((run.id, run.job_token))
        runs.append(run)
    db.commit()
    unavailable = False
    for run_id, token in pending:
        try:
            queue().enqueue(FUNCTION, run_id, token, job_id=f"disposal-{token}", job_timeout=JOB_TIMEOUT,
                            result_ttl=3600, failure_ttl=86400)
        except (RedisError, OSError):
            mark_failed(run_id, token, "Redis недоступен. Проверьте очередь и запустите повтор.", only_queued=True)
            unavailable = True
    if unavailable:
        fail(503, "Redis недоступен. Задание записано как неудачное. Можно повторить запуск.")
    db.expire_all()
    return [run_output(db, item) for item in runs]


def mark_failed(run_id, token, reason, *, only_queued=False):
    with Session(engine_for(settings().database_url)) as db:
        lock(db)
        run = db.scalar(select(PlanRun).where(PlanRun.id == run_id, PlanRun.job_token == token).with_for_update())
        states = {"queued"} if only_queued else {"queued", "running"}
        if run and run.job_state in states:
            run.job_state = run.solver_status = "failed"
            run.error = [reason]
            run.finished_at = now()
            audit(db, run.actor_id, "calculation_failure", "run", run.id, result="failed")
            db.commit()


def reconcile(db: Session, run: PlanRun):
    if run.job_state not in {"queued", "running"}:
        return
    elapsed = now() - (run.started_at or run.created_at)
    if elapsed < timedelta(seconds=20):
        return
    try:
        q = queue()
        job = q.fetch_job(f"disposal-{run.job_token}")
        state = job.get_status(refresh=True) if job else None
        lost_worker = bool(job and state == "started" and job.meta.get("windows_supervised")
                           and not q.connection.exists(job_lease(job.id)))
    except (RedisError, OSError):
        return
    if (lost_worker or state in {None, "failed", "stopped", "canceled", "finished"} or
        run.job_state == "running" and elapsed > timedelta(seconds=JOB_TIMEOUT + 60)):
        lock(db)
        db.refresh(run, with_for_update=True)
        if run.job_state in {"queued", "running"}:
            run.job_state = run.solver_status = "failed"
            run.finished_at = now()
            run.error = ["Задание прервано или превышен лимит времени. Запустите расчёт повторно."]
            audit(db, run.actor_id, "calculation_interrupted", "run", run.id, result="failed")


def progress(run: PlanRun) -> int | None:
    if run.job_state not in {"queued", "running"}:
        return 100 if run.job_state == "finished" else None
    try:
        job = queue().fetch_job(f"disposal-{run.job_token}")
        return job.meta.get("progress", 0) if job else 0
    except RedisError:
        return None


def calculate(run_id: int, token: str, *, job: PlanningJob | None = None):
    engine = engine_for(settings().database_url)
    if os.name != "nt":
        # RQ запущен через fork: сокеты пула родителя не принадлежат дочернему процессу.
        engine.dispose(close=False)
    try:
        with Session(engine) as db:
            lock(db)
            run = db.scalar(select(PlanRun).where(PlanRun.id == run_id, PlanRun.job_token == token).with_for_update())
            if not run or run.job_state != "queued":
                return
            run.job_state = "running"
            run.started_at = now()
            scenario_id, algorithm = run.scenario_id, run.algorithm
            db.commit()
        job = job or get_current_job()
        if job:
            job.meta["progress"] = 20
            job.save_meta()
        with Session(engine) as db:
            scenario = db.get(PlanScenario, scenario_id)
            problem, method = load_problem(db, scenario)
        result = (solve if algorithm == "milp" else greedy)(problem)
        if job:
            job.meta["progress"] = 80
            job.save_meta()
        with Session(engine) as db:
            lock(db)
            run = db.scalar(select(PlanRun).where(PlanRun.id == run_id, PlanRun.job_token == token).with_for_update())
            if run and run.job_state == "running":
                persist_result(db, run, db.get(PlanScenario, scenario_id), problem, method, result)
                db.commit()
        if job:
            job.meta["progress"] = 100
            job.save_meta()
    except Exception:
        mark_failed(run_id, token, "Не удалось выполнить расчёт. Проверьте параметры, решатель и подключение к службам.")
        raise


def work():
    queue().connection.ping()
    q = queue(blocking=True)
    with Session(engine_for(settings().database_url)) as db:
        for run in db.scalars(select(PlanRun).where(PlanRun.job_state.in_(("queued", "running")))):
            reconcile(db, run)
        db.commit()
    worker = Worker
    if os.name == "nt":
        from app.tasks.windows_worker import WindowsWorker

        worker = WindowsWorker
    worker([q], connection=q.connection, serializer=JSONSerializer, job_class=PlanningJob).work()
