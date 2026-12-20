from collections import Counter
from datetime import date
from decimal import Decimal
from html import escape
from importlib.resources import files
from math import ceil

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse, RedirectResponse
from sqlalchemy import func, select

from app.config import settings
from app.models import AssetRow, Audit, Category, Department, ImportRun, Location, SourceDataset, SourceVersion
from app.models.planning import ActiveReservation, AssessmentRun, AssetAssessment, PlanRun, PlanScenario
from app.services.auth import Db, LoggedIn, current_user
from app.services.common import fail
from app.services.contractors import from_catalogue
from app.services.domain import AssetData
from app.services.execution import plan_fact
from app.services.imports import import_detail, source_output
from app.services.inventory import AssetFilters, asset_output, card, list_assets
from app.services.planning import (
    METRIC_UNITS, approval_history, assessment_output, assessment_rows, comparison, current_method, get_row,
    plan_items, run_output, scenario_output,
)
from app.tasks.queue import progress, reconcile
from app.web.presentation import label, page

router = APIRouter(include_in_schema=False)
FIELD_LABELS = {
    "inventory_number": "Инвентарный номер", "serial_number": "Серийный номер", "name": "Наименование",
    "category": "Категория", "department": "Подразделение", "location": "Площадка", "manufacturer": "Производитель",
    "model": "Модель", "responsible_person": "Ответственный сотрудник", "status": "Статус",
    "purchase_date": "Дата покупки", "commissioning_date": "Ввод в эксплуатацию", "normative_life_months": "Нормативный срок, мес.",
    "acquisition_cost_rub": "Цена приобретения, ₽", "residual_value_rub": "Остаточная оценка, ₽",
    "condition_score": "Оценка состояния, 0–5", "condition_state": "Состояние", "inspection_date": "Дата осмотра",
    "last_operational_use_date": "Последнее использование", "critical_service": "Критическая функция",
    "replacement_required": "Требуется замена", "replacement_ready": "Замена готова", "function_confirmed": "Функция сохранена",
    "power_watts": "Средняя мощность, Вт", "powered_hours_per_day": "Питание, ч/сут", "mass_kg": "Масса, кг",
    "estimated_monthly_maintenance_rub": "Обслуживание, ₽/мес", "estimated_repair_rub": "Ремонт, ₽",
    "estimated_prep_cost_rub": "Подготовка, ₽", "logistics_rub": "Логистика, ₽", "data_bearing": "Есть носитель данных",
    "sanitization_status": "Подготовка носителя", "retirement_authorized": "Вывод подтверждён",
    "earliest_ready_date": "Самая ранняя дата готовности", "hold_reason": "Причина блокировки",
    "reuse_assessment": "Повторное использование", "reuse_assessment_reason": "Основание оценки альтернатив",
    "replacement_estimated_cost_rub": "Оценка замены, ₽", "mandatory_retirement_reason": "Основание обязательного вывода",
}
FIELDS = tuple(AssetData.model_fields)
BOOL_FIELDS = {key for key, field in AssetData.model_fields.items() if field.annotation == bool}
CONDITIONS = ["working", "repairable", "unrepairable", "unknown"]
STATUSES = ["in_service", "idle", "stored", "retired"]
METRIC_LABELS = {"z": "Целевая функция Z", "count": "Позиций", "mass_kg": "Масса к передаче", "cost_rub": "Затраты",
                 "budget_remaining_rub": "Остаток бюджета", "energy_saved_kwh": "Экономия электроэнергии",
                 "gross_rub": "Валовая экономия", "net_rub": "Прямой эффект без учёта замены"}


def catalog_map(db):
    return {key: {row.code: row.name for row in db.scalars(select(table).order_by(table.name))}
            for key, table in (("category", Category), ("department", Department), ("location", Location))}


def chart(kind, title, labels, values, *, unit="", second=None):
    data = {"kind": kind, "title": title, "x": [value if isinstance(value, (int, float)) else escape(str(value)) for value in labels],
            "y": [float(value) if value is not None else None for value in values], "unit": unit}
    if second:
        data["second"] = {"name": second[0], "values": [float(value) if value is not None else None for value in second[1]]}
    return data


def chart_mapping(name, items, names=None, unit="шт."):
    names = names or {}
    return chart("bar", name, [names.get(key, label(key)) for key in items], list(items.values()), unit=unit)


def fleet_charts(fleet, records, catalogs):
    return [
        chart_mapping("Категории оборудования", fleet["by_category"], catalogs["category"]),
        chart_mapping("Техническое состояние", fleet["by_condition"]),
        chart_mapping("Нагрузка подразделений", fleet["by_department"], catalogs["department"]),
        chart_mapping("Причины блокировок · один объект может учитываться несколько раз", fleet["blocking_reasons"]),
        chart("histogram", "Распределение индекса P", [], [record.priority for record in records if record.priority is not None], unit="баллы"),
        chart("scatter", "Фактический возраст и срок эксплуатации", [record.snapshot["normative_life_months"] for record in records
                                                                    if record.result["score"]["age_months"] is not None],
              [record.result["score"]["age_months"] for record in records if record.result["score"]["age_months"] is not None], unit="мес."),
    ]


def plan_charts(metrics):
    months = metrics.get("months", [])
    if not months:
        return []
    x = [row["month"][:7] for row in months]
    return [
        chart("bar", "Передачи по месяцам", x, [row["count"] for row in months], unit="шт.",
              second=("Лимит", [next((item["limit"] for item in row["limits"] if item["resource"] == "units"), None) for row in months])),
        chart("bar", "Расходы по месяцам", x, [row["cost_rub"] for row in months], unit="₽",
              second=("Лимит", [next((item["limit"] / 100 for item in row["limits"] if item["resource"] == "budget"), None) for row in months])),
        chart("line", "Остаточная потребность Bₜ", x, [row["b"] for row in months], unit="баллы"),
        chart("line", "Нарастающая экономия электроэнергии", x, [row["cumulative_kwh_saved"] for row in months], unit="кВт·ч"),
    ]


def fact_chart(items):
    counts, actuals = Counter(), Counter()
    for item in items:
        counts[item["month"][:7]] += 1
        if item["handed_at"]:
            actuals[item["handed_at"][:7]] += 1
    months = sorted(set(counts) | set(actuals))
    return chart("bar", "Количество передач · план и факт", months, [counts[key] for key in months],
                 unit="шт.", second=("Факт", [actuals[key] for key in months]))


@router.get("/assets-local/plotly.js")
def plotly_js():
    return FileResponse(files("plotly").joinpath("package_data/plotly.min.js"), media_type="application/javascript")


@router.get("/login")
def login_page(request: Request):
    return page(request, "auth.html", register=False)


@router.get("/register")
def register_page(request: Request):
    return page(request, "auth.html", register=True)


@router.get("/")
def dashboard(request: Request, db: Db, assessment: int | None = None, selected: int | None = None,
              category: str = "", department: str = "", location: str = ""):
    try:
        user = current_user(request, db)
    except HTTPException as error:
        if error.status_code != 401:
            raise
        return page(request, "auth.html", register=False)
    all_assessments = list(db.scalars(select(AssessmentRun).order_by(AssessmentRun.id.desc()).limit(100)))
    scope = {key: value for key, value in (("category", category), ("department", department), ("location", location)) if value}
    assessment_row = db.get(AssessmentRun, assessment) if assessment else (all_assessments[0] if all_assessments else None)
    if assessment and not assessment_row:
        fail(404, "Снимок оценки не найден.")
    catalogs = catalog_map(db)
    runs = list(db.scalars(select(PlanRun).where(PlanRun.job_state == "finished").order_by(PlanRun.id.desc()).limit(100)))
    run = run_output(db, get_row(db, PlanRun, selected, "Расчёт")) if selected else None
    if not assessment and run:
        scenario = db.get(PlanScenario, run["scenario_id"])
        assessment_row = db.get(AssessmentRun, scenario.assessment_id)
    metrics = assessment_row.metrics if assessment_row else {}
    records = assessment_rows(db, assessment_row.id) if assessment_row else []
    visible = [row for row in records if all(row.snapshot[key] == value for key, value in scope.items())]
    diagrams = []
    if assessment_row:
        diagrams = fleet_charts(metrics, records, catalogs) if not scope else [
            chart_mapping("Категории оборудования · выборка", Counter(row.snapshot["category"] for row in visible), catalogs["category"]),
            chart_mapping("Техническое состояние · выборка", Counter(row.snapshot["condition_state"] for row in visible)),
            chart_mapping("Причины блокировок · пересечения возможны", Counter(reason for row in visible for reason in row.result["reasons"])),
        ]
    fact = plan_fact(db, run["id"]) if run and run["status"] in {"approved", "in_execution", "completed", "cancelled"} else None
    if run:
        diagrams.extend(plan_charts(run["metrics"]))
    if fact:
        diagrams.append(fact_chart(fact["items"]))
    active_count = db.scalar(select(func.count()).select_from(AssetRow).where(AssetRow.archived_at.is_(None),
                            AssetRow.status.not_in(("handed_over", "disposed"))))
    return page(request, "dashboard.html", user, assessment=assessment_row, assessments=all_assessments, metrics=metrics,
                runs=runs, run=run, charts=diagrams, active_count=active_count, scope=scope, catalogs=catalogs,
                visible=len(visible), fact=fact)


@router.get("/registry")
def registry(request: Request, db: Db, user: LoggedIn):
    params = {key: value for key, value in request.query_params.items() if key in AssetFilters.model_fields and value != ""}
    filters = AssetFilters.model_validate(params)
    rows, total = list_assets(db, filters)
    latest = db.scalar(select(AssessmentRun.id).order_by(AssessmentRun.id.desc()).limit(1))
    records = db.scalars(select(AssetAssessment).where(AssetAssessment.assessment_id == latest,
                                                      AssetAssessment.asset_id.in_([row.id for row in rows])))
    rating = {record.asset_id: record for record in records}
    items = [{"asset": asset_output(row), "rating": rating[row.id].result if row.id in rating and
              rating[row.id].asset_version == row.version_no else None} for row in rows]
    other = {key: value for key, value in params.items() if key != "page"}
    pages = max(1, ceil(total / filters.page_size))
    return page(request, "registry.html", user, items=items, total=total, filters=filters, pages=pages,
                previous=str(request.url.include_query_params(**other, page=max(1, filters.page - 1))),
                next=str(request.url.include_query_params(**other, page=min(pages, filters.page + 1))),
                catalogs=catalog_map(db), latest=latest, conditions=CONDITIONS, statuses=STATUSES,
                filters_export=filters.model_dump(mode="json"))


def form_fields(db, asset=None):
    asset = asset or {}
    catalogs = catalog_map(db)
    options = catalogs | {"status": {entry: label(entry) for entry in STATUSES},
                          "condition_state": {entry: label(entry) for entry in CONDITIONS},
                          "sanitization_status": {entry: label(entry) for entry in ("not_required", "pending", "confirmed", "blocked")},
                          "reuse_assessment": {"pending": "Требуется оценка", "reuse_possible": "Возможно", "not_feasible": "Нецелесообразно"}}
    fields = []
    for key in FIELDS:
        field = AssetData.model_fields[key]
        required = field.is_required()
        fallback = None if required else field.default
        form_type = "bool" if key in BOOL_FIELDS else "select" if key in options else "date" if key.endswith("_date") else (
            "number" if key.endswith(("_rub", "_kg", "_per_day", "_watts", "_months", "_score")) else "text")
        if asset and key in {"inventory_number", "inspection_date", "condition_state", "condition_score"}:
            form_type = "readonly"
        fields.append({"key": key, "title": FIELD_LABELS[key], "value": asset.get(key, fallback), "type": form_type,
                       "required": required, "options": options.get(key, {}), "step": "1" if key in {"normative_life_months", "condition_score"} else "any"})
    return fields


@router.get("/registry/new")
def new_asset(request: Request, db: Db, user: LoggedIn):
    if user.role != "planner":
        fail(403, "Только планировщик ведёт реестр.")
    return page(request, "asset.html", user, data=None, fields=form_fields(db), charts=[])


@router.get("/registry/{key}")
def asset_card(key: int, request: Request, db: Db, user: LoggedIn):
    content = card(db, key)
    latest = db.scalar(select(AssetAssessment).where(AssetAssessment.asset_id == key).order_by(AssetAssessment.id.desc()).limit(1))
    live = db.get(ActiveReservation, key)
    diagrams = [chart_mapping("Вклад компонентов в P", latest.result["score"]["contributions"], unit="баллы")] if latest and (
        any(value is not None for value in latest.result["score"]["contributions"].values())) else []
    return page(request, "asset.html", user, data=content, fields=form_fields(db, content["asset"]),
                rating=latest, charts=diagrams, reservation=live)


@router.get("/sources")
def sources(request: Request, db: Db, user: LoggedIn, page_no: int = 1):
    page_no = max(1, page_no)
    query = select(ImportRun).order_by(ImportRun.id.desc())
    if user.role == "planner":
        query = query.where(ImportRun.actor_id == user.id)
    imports = list(db.scalars(query.offset((page_no - 1) * 25).limit(26)))
    refs = db.execute(select(SourceVersion, SourceDataset.logical_key).join(SourceDataset)
                      .order_by(SourceVersion.id.desc()).offset((page_no - 1) * 25).limit(26))
    versions = [source_output(row) | {"logical_key": key} for row, key in refs]
    return page(request, "sources.html", user, imports=imports[:25], versions=versions[:25], page_no=page_no,
                more=len(imports) > 25 or len(versions) > 25)


@router.get("/sources/imports/{key}")
def import_preview(key: int, request: Request, db: Db, user: LoggedIn):
    return page(request, "sources.html", user, preview=import_detail(db, user, key))


@router.get("/analysis")
def analysis(request: Request, db: Db, user: LoggedIn, selected: int | None = None, page_no: int = 1):
    assessments = list(db.scalars(select(AssessmentRun).order_by(AssessmentRun.id.desc()).limit(100)))
    source = get_row(db, AssessmentRun, selected, "Снимок оценки") if selected else (assessments[0] if assessments else None)
    source_data = assessment_output(source, db) if source else None
    entries = sorted(assessment_rows(db, source.id), key=lambda row: (row.priority is None, -(row.priority or 0), row.asset_id)) if source else []
    page_no = max(page_no, 1)
    return page(request, "analysis.html", user, entries=entries[(page_no - 1) * 25:page_no * 25], assessments=assessments,
                assessment=source_data, catalogs=catalog_map(db), method=current_method(db).model_dump(mode="json"),
                page_no=page_no, more=len(entries) > page_no * 25, entry_count=len(entries))


@router.get("/scenarios")
def scenarios_page(request: Request, db: Db, user: LoggedIn, assessment: int | None = None, revise: int | None = None):
    sources = list(db.scalars(select(AssessmentRun).order_by(AssessmentRun.id.desc()).limit(100)))
    source = get_row(db, AssessmentRun, assessment, "Снимок оценки") if assessment else (sources[0] if sources else None)
    rows = list(db.scalars(select(PlanScenario).order_by(PlanScenario.id.desc()).limit(50)))
    contractors = from_catalogue(db)
    original = None
    if revise:
        run = get_row(db, PlanRun, revise, "Расчёт")
        if user.role != "planner" or run.actor_id != user.id:
            fail(403, "Только автор плана может открыть форму ревизии.")
        original = scenario_output(db, db.get(PlanScenario, run.scenario_id))
        source = db.get(AssessmentRun, original["assessment_id"])
    return page(request, "scenarios.html", user, assessments=sources, selected=source, scenarios=rows, contractors=contractors,
                catalogs=catalog_map(db), eligible=[row.snapshot for row in assessment_rows(db, source.id)] if source else [],
                revise=revise, original=original)


@router.get("/scenarios/{key}")
def scenario_page(key: int, request: Request, db: Db, user: LoggedIn):
    scenario = get_row(db, PlanScenario, key, "Сценарий")
    runs = [run_output(db, run) for run in db.scalars(select(PlanRun).where(PlanRun.scenario_id == key).order_by(PlanRun.id.desc()))]
    return page(request, "scenarios.html", user, scenario=scenario_output(db, scenario, preview=True), runs=runs, catalogs=catalog_map(db))


@router.get("/plans")
def calendar_index(request: Request, db: Db, user: LoggedIn, queue_only: bool = False):
    query = select(PlanRun).order_by(PlanRun.id.desc()).limit(100)
    if queue_only:
        query = query.where(PlanRun.status == "submitted")
    return page(request, "plans.html", user, runs=[run_output(db, row) for row in db.scalars(query)], queue_only=queue_only)


@router.get("/plans/{key}")
def calendar(key: int, request: Request, db: Db, user: LoggedIn, print_view=False, group="month", page_no: int = 1):
    run = get_row(db, PlanRun, key, "Расчёт")
    reconcile(db, run)
    db.commit()
    data = run_output(db, run)
    scenario = db.get(PlanScenario, run.scenario_id)
    items = plan_items(db, key)
    fact = plan_fact(db, key)
    sort_key = {"month": "month", "department": "department", "contractor": "contractor_id"}.get(group, "month")
    items.sort(key=lambda item: (item[sort_key], item["month"], item["inventory_number"]))
    page_no = max(1, page_no)
    chunks = items if print_view else items[(page_no - 1) * 30:page_no * 30]
    providers = {row["id"]: row["name"] for row in scenario.snapshots["contractors"]}
    return page(request, "plan.html", user, run=data, scenario=scenario_output(db, scenario), items=chunks, group=group,
                page_no=page_no, more=len(items) > page_no * 30, fact=fact, charts=plan_charts(data["metrics"]) + (
                    [fact_chart(fact["items"])] if fact["handed"] or run.status in {"approved", "in_execution", "completed"} else []),
                print_view=print_view, decisions=approval_history(db, key), job_progress=progress(run),
                metric_labels=METRIC_LABELS, units=METRIC_UNITS, providers=providers, catalogs=catalog_map(db))


@router.get("/compare")
def compare_page(request: Request, db: Db, user: LoggedIn, left: int | None = None, right: int | None = None):
    rows = list(db.execute(select(PlanRun, PlanScenario.title).join(PlanScenario, PlanScenario.id == PlanRun.scenario_id)
                           .where(PlanRun.job_state == "finished").order_by(PlanRun.id.desc()).limit(100)))
    report = comparison(db, left, right) if left and right else None
    return page(request, "compare.html", user, runs=rows, selected_left=left, selected_right=right, report=report,
                metric_labels=METRIC_LABELS, units=METRIC_UNITS)


@router.get("/about")
def about(request: Request, db: Db, user: LoggedIn):
    return page(request, "about.html", user, author=settings())


@router.get("/method")
def method_page(request: Request, db: Db, user: LoggedIn):
    return page(request, "method.html", user, method=current_method(db).model_dump(mode="json"))


@router.get("/audit")
def audit_page(request: Request, db: Db, user: LoggedIn, page_no: int = 1):
    if user.role == "planner":
        fail(403, "Журнал организации доступен руководителю и администратору.")
    page_no = max(1, page_no)
    rows = list(db.scalars(select(Audit).order_by(Audit.id.desc()).offset((page_no - 1) * 35).limit(36)))
    return page(request, "audit.html", user, rows=rows[:35], more=len(rows) > 35, page_no=page_no)
