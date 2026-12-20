"""Исполнение задания RQ в отдельном управляемом процессе Windows."""

import os
import subprocess
import sys
from contextlib import contextmanager, suppress
from time import monotonic
from uuid import uuid4

import pywintypes
import win32api
import win32con
import win32job
from redis.exceptions import RedisError
from rq import SimpleWorker
from rq.timeouts import JobTimeoutException, TimerDeathPenalty

from app.config import settings
from app.tasks.queue import JOB_TIMEOUT, LEASE_TTL, calculate, job_lease, mark_failed, queue

PULSE_SECONDS = 5


class WindowsDeathPenalty(TimerDeathPenalty):
    def __init__(self, timeout, exception=JobTimeoutException, **kwargs):
        # Дочерний процесс останавливается по основному сроку. RQ даёт родителю время записать состояние.
        if kwargs.get("job_id") and timeout > 0:
            timeout += 10
        super().__init__(timeout, exception, **kwargs)


class WindowsWorker(SimpleWorker):
    death_penalty_class = WindowsDeathPenalty

    def request_force_stop(self, signum, frame):
        # Второй Ctrl+C вызывает очистку контекста и завершает всю группу процессов.
        raise SystemExit(130)


@contextmanager
def process_tree(command: list[str], env: dict[str, str]):
    group = win32job.CreateJobObject(None, f"Local\\Disposal-{uuid4().hex}")
    process = None
    try:
        limits = win32job.QueryInformationJobObject(group, win32job.JobObjectExtendedLimitInformation)
        limits["BasicLimitInformation"]["LimitFlags"] |= win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        win32job.SetInformationJobObject(group, win32job.JobObjectExtendedLimitInformation, limits)
        process = subprocess.Popen(command, env=env, stdin=subprocess.PIPE, creationflags=subprocess.CREATE_NO_WINDOW)
        access = win32con.PROCESS_SET_QUOTA | win32con.PROCESS_TERMINATE
        handle = win32api.OpenProcess(access, False, process.pid)
        try:
            win32job.AssignProcessToJobObject(group, handle)
        finally:
            handle.Close()
        # До получения сигнала процесс не может запустить решатель или взять блокировку БД.
        with process.stdin as gate:
            gate.write(b"1")
        yield process
    finally:
        group.Close()
        if process is not None:
            if process.stdin and not process.stdin.closed:
                process.stdin.close()
            if process.poll() is None:
                process.kill()
            process.wait(timeout=10)


def run_supervised(job, run_id: int, token: str):
    lease = job_lease(job.id)
    timeout = min(JOB_TIMEOUT, job.timeout) if job.timeout and job.timeout > 0 else JOB_TIMEOUT
    reason = "Дочерний процесс расчёта Windows завершился с ошибкой."
    client = queue().connection
    try:
        client.set(lease, "running", ex=LEASE_TTL)
        supervisor_job = type(job).fetch(job.id, connection=client, serializer=job.serializer)
        supervisor_job.meta["windows_supervised"] = True
        supervisor_job.save_meta()
        deadline = monotonic() + timeout
        command = [sys.executable, "-m", "app.tasks.windows_worker", job.id]
        config = settings()
        env = os.environ | {"DATABASE_URL": config.database_url, "REDIS_URL": config.redis_url, "QUEUE_NAME": config.queue_name}
        with process_tree(command, env) as process:
            while True:
                left = deadline - monotonic()
                if left <= 0:
                    reason = "Расчёт превысил лимит времени. Запустите расчёт повторно."
                    raise TimeoutError(reason)
                try:
                    code = process.wait(timeout=min(left, PULSE_SECONDS))
                except subprocess.TimeoutExpired:
                    client.set(lease, "running", ex=LEASE_TTL)
                    continue
                if code:
                    raise RuntimeError(reason)
                return
    except (OSError, RuntimeError, JobTimeoutException, RedisError, pywintypes.error):
        mark_failed(run_id, token, reason)
        raise
    except (KeyboardInterrupt, SystemExit):
        mark_failed(run_id, token, "Работа фонового обработчика остановлена. Запустите расчёт повторно.")
        raise
    finally:
        with suppress(RedisError):
            client.delete(lease)


def main():
    if len(sys.argv) != 2 or sys.stdin.buffer.read(1) != b"1":
        raise SystemExit(2)
    job = queue().fetch_job(sys.argv[1])
    if job is None or job.get_status(refresh=True) != "started":
        raise SystemExit(2)
    run_id, token = job.calculation_args()
    calculate(run_id, token, job=job)


if __name__ == "__main__":
    main()
