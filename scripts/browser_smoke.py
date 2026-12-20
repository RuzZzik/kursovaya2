"""Браузерная проверка в свежих схемах отдельных тестовых баз."""

import os
import re
import socket
import subprocess
import sys
import time
from contextlib import ExitStack, contextmanager
from pathlib import Path
from secrets import token_urlsafe
from tempfile import TemporaryDirectory
from urllib.parse import urljoin
from uuid import uuid4

import httpx
from playwright.sync_api import expect, sync_playwright
from redis import Redis
from sqlalchemy import text
from sqlalchemy.engine import make_url

from app.config import settings
from app.db import engine_for
from app.services.generator import generate
from app.services.imports import COLUMNS, csv_bytes


@contextmanager
def temporary_schema(dsn, kind):
    engine = engine_for(dsn)
    schema = f"{kind}_{uuid4().hex}"
    with engine.begin() as conn:
        conn.execute(text(f'CREATE SCHEMA "{schema}"'))
    try:
        yield make_url(dsn).update_query_dict({"options": f"-csearch_path={schema}"}).render_as_string(hide_password=False)
    finally:
        with engine.begin() as conn:
            conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))


def run_cli(env, *args, input_text=None):
    command = [sys.executable, "-m", "app.cli", *args]
    return subprocess.run(command, env=env, input=input_text, text=True, capture_output=True, check=True, timeout=90,
                          start_new_session=os.name != "nt").stdout


def login(browser, base_url, name, password):
    page = browser.new_page(viewport={"width": 1440, "height": 900}, accept_downloads=True)
    page.set_default_timeout(12000)
    page.goto(base_url + "/login")
    page.get_by_label("Имя пользователя").fill(name)
    page.get_by_label("Пароль").fill(password)
    page.get_by_role("button", name="Войти", exact=True).click()
    expect(page.get_by_role("heading", name="Обзор парка")).to_be_visible(timeout=15000)
    return page


def sample():
    values = generate(count=1)[0].model_dump(mode="json", include=set(COLUMNS))
    values.update(inventory_number="SMOKE-PC-001", name="Учебный ПК для браузерной проверки", category="pc",
                  department="it", location="central", status="idle", purchase_date="2015-01-01",
                  commissioning_date="2015-02-01", normative_life_months=60, condition_state="repairable",
                  condition_score=1, inspection_date="2026-01-01", last_operational_use_date="2025-01-01",
                  power_watts="100", powered_hours_per_day="12", mass_kg="5", estimated_monthly_maintenance_rub="600",
                  estimated_prep_cost_rub="100", logistics_rub="25", data_bearing=True, sanitization_status="pending",
                  retirement_authorized=True, critical_service=False, replacement_required=False, hold_reason="",
                  earliest_ready_date="2026-01-01", reuse_assessment="not_feasible", reuse_assessment_reason="Учебный осмотр",
                  mandatory_retirement_reason="Утверждённое основание в учебном примере")
    return csv_bytes([values])


def wait_for_http(server, url):
    for _ in range(80):
        if server.poll() is not None:
            raise RuntimeError("Uvicorn завершился при запуске. Проверьте var/browser-smoke/web.log.")
        try:
            if httpx.get(url + "/health", timeout=1).json() == {"status": "ok"}:
                return
        except (httpx.HTTPError, ValueError):
            pass
        time.sleep(0.25)
    raise RuntimeError("Сервер не ответил на /health.")


def start(stack, env, logs, title, *args):
    output = stack.enter_context((logs / (title + ".log")).open("w", encoding="utf-8"))
    process = subprocess.Popen([sys.executable, *args], env=env, stdout=output, stderr=subprocess.STDOUT)

    def shutdown():
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)

    stack.callback(shutdown)
    return process


def read_json(page, path):
    response = page.request.get(urljoin(page.url, path))
    assert response.ok, f"{path}: HTTP {response.status}"
    return response.json()


def item_action(page, locator, title, date, fields=None):
    form = locator.locator("details").filter(has=page.get_by_role("button", name=title, exact=True, include_hidden=True))
    form.locator("summary").click()
    form.get_by_label("Фактическая дата").fill(date)
    for label, value in (fields or {}).items():
        element = form.get_by_label(label, exact=True)
        if isinstance(value, bool):
            element.set_checked(value)
        else:
            element.fill(value)
    with page.expect_navigation():
        form.get_by_role("button", name=title, exact=True).click()


def exercise(browser, url, credentials, artifacts):
    planner = login(browser, url, "demo_planner", credentials["demo_planner"])
    planner.goto(url + "/sources")
    planner.get_by_label("Ключ логического источника").fill("browser-smoke")
    planner.get_by_label("Файл", exact=True).set_input_files({
        "name": "browser-smoke.csv", "mimeType": "text/csv", "buffer": sample(),
    })
    planner.get_by_role("button", name="Проверить файл").click()
    expect(planner.get_by_role("heading", name="Предпросмотр импорта")).to_be_visible()
    with planner.expect_navigation():
        planner.get_by_role("button", name="Подтвердить импорт").click()
    expect(planner.get_by_text("Подтверждён", exact=True)).to_be_visible()
    print("Браузер: импорт CSV и атомарное подтверждение.", flush=True)

    planner.goto(url + "/analysis")
    planner.get_by_label("Дата оценки").fill("2026-01-01")
    planner.get_by_role("button", name="Рассчитать и сохранить").click()
    expect(planner.get_by_role("heading", name="Рейтинг оборудования")).to_be_visible()
    planner.wait_for_url(re.compile(r"/analysis\?selected=\d+$"))
    assessment_id = int(planner.url.split("=")[-1])
    rating = read_json(planner, f"/api/assessments/{assessment_id}/results")
    target = next(row["asset"] for row in rating["items"] if row["asset"]["inventory_number"] == "SMOKE-PC-001")
    planner.goto(url + "/")
    expect(planner.locator(".plot .plotly").first).to_be_visible()
    planner.screenshot(path=str(artifacts / "overview.png"), full_page=True)
    planner.goto(url + f"/scenarios?assessment={assessment_id}")
    planner.get_by_label("Название", exact=True).fill("Браузерная проверка")
    planner.get_by_label("Общий бюджет, ₽").fill("22000")
    planner.get_by_text("Обязательные позиции и сроки", exact=True).click()
    planner.get_by_role("button", name="Добавить обязательную позицию").click()
    planner.locator("[data-mandatory] select").select_option(str(target["id"]))
    planner.get_by_role("button", name="Сохранить сценарий").click()
    expect(planner.get_by_role("heading", name="Запустить расчёт")).to_be_visible()
    planner.get_by_role("button", name="Рассчитать оба варианта").click()
    planner.wait_for_url(re.compile(r"/plans/\d+$"))
    scenario_path = planner.get_by_role("link", name=re.compile("Сценарий №")).get_attribute("href")
    scenario_id = int(scenario_path.rsplit("/", 1)[-1])
    end = time.monotonic() + 40
    selected = []
    while time.monotonic() < end:
        selected = [row for row in read_json(planner, "/api/runs") if row["scenario_id"] == scenario_id]
        if len(selected) == 2 and all(row["job_state"] not in {"queued", "running"} for row in selected):
            break
        time.sleep(0.35)
    assert len(selected) == 2 and all(row["job_state"] == "finished" for row in selected), [
        (row["algorithm"], row["job_state"], row["messages"]) for row in selected
    ]
    first = next(row for row in selected if row["algorithm"] == "greedy")
    optimum = next(row for row in selected if row["algorithm"] == "milp")
    first_id, run_id = first["id"], optimum["id"]
    compare_url = f"/compare?left={first_id}&right={run_id}"
    planner.goto(url + compare_url)
    expect(planner.get_by_role("heading", name="Показатели двух планов")).to_be_visible()
    with planner.expect_download() as downloaded:
        planner.get_by_role("button", name="Выгрузить", exact=True).click()
    assert downloaded.value.suggested_filename.endswith(".xlsx")
    planner.goto(url + f"/plans/{run_id}")
    expect(planner.get_by_role("heading", name="Помесячный календарь")).to_be_visible()
    planner.screenshot(path=str(artifacts / "calendar.png"), full_page=True)
    with planner.expect_navigation():
        planner.get_by_role("button", name="Подать на согласование").click()
    print(f"Браузер и Redis worker: оценка №{assessment_id}, сценарий №{scenario_id}, два расчёта, XLSX и подача.", flush=True)

    manager = login(browser, url, "demo_approver", credentials["demo_approver"])
    manager.goto(url + "/plans?queue_only=true")
    manager.get_by_role("link", name="Браузерная проверка", exact=True).click()
    with manager.expect_navigation():
        manager.get_by_role("button", name="Утвердить план").click()
    expect(manager.get_by_text("Утверждён", exact=True)).to_be_visible()
    planner.reload()
    items = read_json(planner, f"/api/runs/{run_id}/items")
    row = next(item for item in items if item["asset_id"] == target["id"])
    calendar_row = lambda page: page.get_by_role("row").filter(has=page.get_by_role("link", name="SMOKE-PC-001", exact=True))
    day = row["planned_date"]
    item_action(planner, calendar_row(planner), "Записать подготовку", day, {
        "Номер документа / ссылка": "Учебное списание", "Списание подтверждено": True,
        "Подтверждение подготовки носителя": "Отметка специалиста",
    })
    item_action(planner, calendar_row(planner), "Зафиксировать передачу", day, {
        "Номер документа / ссылка": "Учебная передача",
    })
    item_action(planner, calendar_row(planner), "Передать подтверждение", day, {
        "Номер документа / ссылка": "Учебное подтверждение", "Фактические расходы, ₽": "250.50",
    })
    manager.reload()
    item_action(manager, calendar_row(manager), "Подтвердить завершение", day)
    fact = read_json(manager, f"/api/runs/{run_id}/fact")
    assert fact["completed"] == 1 and fact["actual_known_rub"] == "250.50"
    print("Браузер: утверждение, подготовка носителя, передача, завершение и план-факт 250,50 ₽.", flush=True)

    admin = login(browser, url, "demo_admin", credentials["demo_admin"])
    admin.goto(url + "/admin?tab=backups")
    with admin.expect_navigation(timeout=30000):
        admin.get_by_role("button", name="Создать архив").click()
    admin.locator('select[name="kind"]').select_option("incremental")
    with admin.expect_navigation(timeout=30000):
        admin.get_by_role("button", name="Создать архив").click()
    with admin.expect_navigation(timeout=30000):
        admin.get_by_role("button", name="Проверить", exact=True).first.click()
    with admin.expect_navigation(timeout=30000):
        admin.get_by_role("button", name="Восстановить в тестовую БД").first.click()
    backup = read_json(admin, "/api/admin/backups")[0]
    assert backup["kind"] == "incremental" and backup["restore_result"]["status"] == "ok", backup
    proof = backup["restore_result"]
    print(f"Браузер: full/incremental, проверка и restore. Таблиц {proof['verified_tables']}, файлов {proof['verified_files']}.", flush=True)


def main():
    config = settings()
    names = [make_url(dsn).database if dsn else None for dsn in
             (config.database_url, config.test_database_url, config.restore_database_url)]
    if not all(names) or len(set(names)) != 3 or not config.test_redis_url or config.redis_url == config.test_redis_url:
        raise SystemExit("Задайте три разные БД PostgreSQL и отдельную Redis DB для проверок.")
    artifacts = Path("var/windows/browser-smoke" if os.name == "nt" else "var/browser-smoke").resolve()
    artifacts.mkdir(parents=True, exist_ok=True)
    with ExitStack() as stack:
        source = stack.enter_context(temporary_schema(config.test_database_url, "browser"))
        target = stack.enter_context(temporary_schema(config.restore_database_url, "browser_restore"))
        env = os.environ | {
            "DATABASE_URL": source, "RESTORE_DATABASE_URL": target, "REDIS_URL": config.test_redis_url,
            "QUEUE_NAME": "disposal-browser-" + uuid4().hex,
            "SECRET_KEY": token_urlsafe(32), "FILE_ENCRYPTION_KEY": token_urlsafe(32), "BACKUP_ENCRYPTION_KEY": token_urlsafe(32),
            "APP_DATA_DIR": stack.enter_context(TemporaryDirectory(prefix="data-", dir=artifacts)), "APP_ENV": "local",
            "PYTHONUTF8": "1",
        }
        Redis.from_url(env["REDIS_URL"]).ping()
        for dsn in (source, target):
            subprocess.run([sys.executable, "-m", "alembic", "upgrade", "head"],
                           env=env | {"DATABASE_URL": dsn}, check=True, timeout=60)
        if os.name != "nt":
            password = token_urlsafe(16)
            out = run_cli(env, "create-admin", input_text=f"smoke_admin\nsmoke-admin@demo.invalid\n{password}\n{password}\n")
            assert "Создан администратор smoke_admin." in out
        out = run_cli(env, "seed-demo", "--seed", "42", "--count", "30")
        credentials = dict(re.findall(r"^(demo_\w+): (\S+)$", out, flags=re.MULTILINE))
        assert set(credentials) == {"demo_planner", "demo_approver", "demo_admin"}
        assert "duplicate" in run_cli(env, "seed-demo", "--seed", "42", "--count", "30")
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        url = f"http://127.0.0.1:{port}"
        server = start(stack, env, artifacts, "web", "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(port))
        wait_for_http(server, url)
        start(stack, env, artifacts, "worker", "-m", "app.cli", "worker")
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(executable_path=os.getenv("DISPOSAL_CHROMIUM_EXECUTABLE") or None)
            exercise(browser, url, credentials, artifacts)
            browser.close()
    print("Браузерная проверка завершена. Рабочая БД не использовалась для записи.")


if __name__ == "__main__":
    main()
