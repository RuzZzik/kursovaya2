from datetime import date
from decimal import Decimal

from app.services.domain import Asset, Contractor, Method, Schema

COMPONENTS = ("age", "condition", "idle", "energy", "maintenance")
LEVELS = ("Низкий", "Умеренный", "Повышенный", "Высокий", "Очень высокий")


class Score(Schema):
    asset_id: int
    as_of: date
    methodology: str
    age_months: int | None
    age_from_purchase: bool
    overdue_months: int | None
    energy_kwh: Decimal | None
    components: dict[str, Decimal | None]
    weights: dict[str, Decimal]
    contributions: dict[str, Decimal | None]
    priority: Decimal | None
    level: str


class Assessment(Schema):
    score: Score
    eligible: bool
    reasons: list[str]
    recommendation: str
    compatible_contractors: list[int]
    costs_rub: dict[int, Decimal]
    ready_date: date | None


def full_months(start: date, end: date) -> int:
    return (end.year - start.year) * 12 + end.month - start.month - (end.day < start.day)


def ratio(value, reference) -> Decimal:
    return min(Decimal(1), max(Decimal(0), Decimal(value) / reference))


def score(asset: Asset, as_of: date, method: Method) -> Score:
    start = asset.commissioning_date or asset.purchase_date
    age = full_months(start, as_of) if start <= as_of else None
    used = asset.last_operational_use_date
    refs = method.references.get(asset.category)
    energy = None
    if asset.powered_hours_per_day == 0:
        energy = Decimal(0)
    elif asset.power_watts is not None and asset.powered_hours_per_day is not None:
        energy = asset.power_watts / 1000 * asset.powered_hours_per_day * 365 / 12
    values = (
        ratio(age, asset.normative_life_months) if age is not None else None,
        Decimal(5 - asset.condition_score) / 5 if asset.condition_score is not None else None,
        ratio((as_of - used).days, method.inactivity_days) if used and used <= as_of else None,
        ratio(energy, refs.monthly_kwh) if energy is not None and refs else None,
        ratio(asset.estimated_monthly_maintenance_rub, refs.monthly_maintenance_rub)
        if asset.estimated_monthly_maintenance_rub is not None and refs else None,
    )
    contributions = tuple(100 * weight * value if value is not None else None
                          for weight, value in zip(method.weights, values))
    priority = None if None in contributions else sum(contributions)
    return Score(
        asset_id=asset.id, as_of=as_of, methodology=method.version, age_months=age, age_from_purchase=asset.commissioning_date is None,
        overdue_months=max(0, age - asset.normative_life_months) if age is not None else None,
        energy_kwh=energy, components=dict(zip(COMPONENTS, values)), weights=dict(zip(COMPONENTS, method.weights)),
        contributions=dict(zip(COMPONENTS, contributions)), priority=priority,
        level="Недостаточно данных" if priority is None else LEVELS[sum(priority >= n for n in method.bands)],
    )


def recommendation(asset: Asset, result: Score, method: Method) -> str:
    if asset.hold_reason or asset.sanitization_status == "blocked":
        return "Запросить специализированную оценку и снять блокировку после подтверждения."
    if result.priority is None:
        return "Провести осмотр и дополнить сведения."
    if asset.condition_state == "working" and asset.status == "in_service" and asset.reuse_assessment != "not_feasible":
        return "Продолжить эксплуатацию."
    if asset.condition_state == "working" and asset.reuse_assessment != "not_feasible":
        return "Проверить перераспределение или повторное использование."
    if asset.condition_state == "repairable":
        if asset.estimated_repair_rub is None or not asset.replacement_estimated_cost_rub:
            return "Провести ручную оценку ремонта и стоимости аналогичной замены."
        if asset.estimated_repair_rub <= method.repair_share * asset.replacement_estimated_cost_rub:
            return "Рассмотреть ремонт по учебному порогу затрат."
    if asset.data_bearing and asset.sanitization_status != "confirmed":
        return "Запланировать подтверждение безопасной подготовки носителя."
    return "Рассмотреть вывод из эксплуатации и передачу."


def assess(asset: Asset, as_of: date, method: Method, contractors: list[Contractor],
           *, reserved: bool = False, mandatory: bool = False) -> Assessment:
    result = score(asset, as_of, method)
    ready = max(asset.earliest_ready_date, as_of) if asset.earliest_ready_date else None
    compatible = [item for item in contractors if ready and item.accepts(asset, ready)]
    costs = {item.id: Decimal(item.cost(asset)) / 100 for item in compatible if asset.estimated_prep_cost_rub is not None}
    checks = [
        (asset.archived or asset.status in {"handed_over", "disposed"}, "Архивирована или уже передана"),
        (reserved, "Есть резервирование в другом плане"),
        (result.priority is None, "Недостаточно данных для индекса"),
        (result.priority is not None and result.priority < method.threshold
         and not (mandatory and asset.mandatory_retirement_reason), "Приоритет ниже порога"),
        (not asset.retirement_authorized, "Вывод не подтверждён"),
        (asset.reuse_assessment != "not_feasible" or not asset.reuse_assessment_reason, "Не подтверждено отсутствие альтернативы"),
        ((asset.critical_service or asset.replacement_required)
         and not (asset.replacement_ready and asset.function_confirmed), "Требуемая функция не обеспечена заменой"),
        (ready is None, "Не указана дата готовности"),
        (bool(asset.hold_reason), "Блокировка: " + asset.hold_reason),
        (not asset.inspection_date or not 0 <= (as_of - asset.inspection_date).days <= method.inspection_days, "Нет актуального осмотра"),
        (asset.estimated_prep_cost_rub is None, "Не оценены затраты на подготовку"),
        (asset.data_bearing and asset.sanitization_status == "blocked", "Требуется специализированная обработка носителя"),
        (not any(item.active and ready and item.admitted_until >= ready and asset.category in item.rates
                 and asset.location in item.locations for item in contractors), "Нет совместимого исполнителя"),
    ]
    reasons = [reason for blocked, reason in checks if blocked]
    return Assessment(score=result, eligible=not reasons, reasons=reasons, recommendation=recommendation(asset, result, method),
                      compatible_contractors=[item.id for item in compatible], costs_rub=costs, ready_date=asset.earliest_ready_date)
