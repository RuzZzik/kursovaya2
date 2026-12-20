from collections import defaultdict
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from os import name as os_name
from time import perf_counter

import pulp

from app.services.domain import Asset, Contractor, Method, Reservation, Scenario, Schema, month_end, scaled
from app.services.priority import Assessment, assess

Resource = tuple


class Assignment(Reservation):
    period: int
    planned_date: date
    priority: Decimal


class Result(Schema):
    algorithm: str
    status: str
    items: list[Assignment]
    runtime_seconds: float
    reasons: list[str] = []
    cost_minimized: bool = False

    @property
    def feasible(self) -> bool:
        return self.status in {"optimal", "feasible_not_proven", "greedy"}


@dataclass
class Problem:
    scenario: Scenario
    assets: dict[int, Asset]
    assessments: dict[int, Assessment]
    contractors: dict[int, Contractor]
    options: dict[int, list[Assignment]]
    limits: dict[Resource, int]
    reserved: list[Reservation]


def resources(item: Reservation) -> dict[Resource, int]:
    return {
        ("total_budget",): item.cost_cents,
        ("budget", item.month): item.cost_cents,
        ("units", item.month): 1,
        ("mass", item.month): item.mass_grams,
        ("department", item.month, item.department): 1,
        ("contractor_units", item.month, item.contractor_id): 1,
        ("contractor_mass", item.month, item.contractor_id): item.mass_grams,
    }


def build_problem(assets: list[Asset], method: Method, contractors: list[Contractor], scenario: Scenario,
                  reserved: list[Reservation] | None = None) -> Problem:
    reserved = reserved or []
    reserved_ids = {item.asset_id for item in reserved}
    contractors = sorted(contractors, key=lambda contractor: contractor.id)
    assets = sorted(assets, key=lambda asset: asset.inventory_number)
    assessments = {
        asset.id: assess(asset, scenario.as_of, method, contractors, reserved=asset.id in reserved_ids,
                         mandatory=asset.id in scenario.mandatory) for asset in assets
    }
    eligible = [asset for asset in assets if assessments[asset.id].eligible]
    if len(eligible) > scenario.candidate_limit:
        raise ValueError(f"Допущено {len(eligible)} объектов. Сузьте выборку или явно увеличьте предел кандидатов.")
    limits = {}
    if scenario.total_budget_rub is not None:
        limits["total_budget",] = scaled(scenario.total_budget_rub, 100)
    for month in scenario.months:
        limit = scenario.monthly.get(month)
        if limit:
            for label, value, multiplier in (
                ("budget", limit.budget_rub, 100), ("units", limit.units, 1), ("mass", limit.mass_kg, 1000)
            ):
                if value is not None:
                    limits[label, month] = scaled(Decimal(value), multiplier)
            for department, count in limit.departments.items():
                limits["department", month, department] = count
        for contractor in contractors:
            capacity = contractor.capacities.get(month, contractor.default_capacity)
            override = limit.contractors.get(contractor.id) if limit else None
            for label, field, multiplier in (("contractor_units", "units", 1), ("contractor_mass", "mass_kg", 1000)):
                values = [getattr(cap, field) for cap in (capacity, override) if cap and getattr(cap, field) is not None]
                if values:
                    limits[label, month, contractor.id] = scaled(Decimal(min(values)), multiplier)
    options = {}
    for asset in eligible:
        if asset.id in scenario.mandatory and not asset.mandatory_retirement_reason:
            continue
        options[asset.id] = []
        deadline = scenario.mandatory.get(asset.id)
        for period, month in enumerate(scenario.months, 1):
            day = month_end(month)
            if day < max(asset.earliest_ready_date, scenario.as_of) or (deadline and day > deadline):
                continue
            for contractor in contractors:
                if contractor.accepts(asset, day):
                    options[asset.id].append(Assignment(
                        asset_id=asset.id, month=month, period=period, planned_date=day, contractor_id=contractor.id,
                        department=asset.department, cost_cents=contractor.cost(asset),
                        mass_grams=scaled(asset.mass_kg, 1000), priority=assessments[asset.id].score.priority,
                    ))
    return Problem(scenario, {asset.id: asset for asset in assets}, assessments,
                   {item.id: item for item in contractors}, options, limits, reserved)


def cumulative_load(items: list[Reservation], months: tuple[date, ...]) -> dict[Resource, int]:
    load: dict[Resource, int] = defaultdict(int)
    for item in items:
        if item.month in months:
            for key, value in resources(item).items():
                load[key] += value
    return load


def validate(problem: Problem, items: list[Assignment]) -> list[str]:
    errors = []
    ids = set()
    for item in items:
        if item.asset_id in ids:
            errors.append(f"Повтор позиции {item.asset_id}")
        ids.add(item.asset_id)
        asset = problem.assets.get(item.asset_id)
        contractor = problem.contractors.get(item.contractor_id)
        assessment = problem.assessments.get(item.asset_id)
        if not asset or not contractor or not assessment or not assessment.eligible or item.month not in problem.scenario.months:
            errors.append(f"Недопустимая позиция {item.asset_id}")
            continue
        deadline = problem.scenario.mandatory.get(item.asset_id)
        day = month_end(item.month)
        invalid = (
            item.period != problem.scenario.months.index(item.month) + 1 or item.planned_date != day
            or day < max(asset.earliest_ready_date, problem.scenario.as_of) or (deadline and day > deadline)
            or not contractor.accepts(asset, day) or item.department != asset.department
            or item.cost_cents != contractor.cost(asset) or item.mass_grams != scaled(asset.mass_kg, 1000)
            or item.priority != assessment.score.priority
            or (item.asset_id in problem.scenario.mandatory and not asset.mandatory_retirement_reason)
        )
        if invalid:
            errors.append(f"Назначение позиции {item.asset_id} не соответствует входным данным")
    for asset_id in problem.scenario.mandatory.keys() - ids:
        errors.append(f"Не назначена обязательная позиция {asset_id}")
    reserved = cumulative_load(problem.reserved, problem.scenario.months)
    used = cumulative_load(items, problem.scenario.months)
    for key, limit in problem.limits.items():
        if used.get(key, 0) > max(0, limit - reserved.get(key, 0)):
            errors.append(f"Превышен лимит {key[0]} ({', '.join(map(str, key[1:]))})")
    return errors


def objective(problem: Problem, items: list[Assignment]) -> int:
    return sum(scaled(item.priority, 100) * (problem.scenario.horizon - item.period + 1) for item in items)


def missing_mandatory(problem: Problem) -> list[str]:
    reasons = []
    for asset_id in problem.scenario.mandatory:
        if not problem.options.get(asset_id):
            assessment = problem.assessments.get(asset_id)
            asset = problem.assets.get(asset_id)
            cause = ("запись отсутствует в снимке" if not asset else
                     "не указано основание обязательного вывода" if not asset.mandatory_retirement_reason else
                     "; ".join(assessment.reasons) or "нет допустимого назначения до крайней даты")
            reasons.append(f"Обязательная позиция {asset_id}: {cause}")
    return reasons


def greedy(problem: Problem) -> Result:
    started = perf_counter()
    missing = missing_mandatory(problem)
    if missing:
        return Result(algorithm="greedy", status="infeasible", items=[], runtime_seconds=perf_counter() - started, reasons=missing)
    used = cumulative_load(problem.reserved, problem.scenario.months)
    items = []
    mandatory = problem.scenario.mandatory
    order = sorted(problem.options, key=lambda key: (
        key not in mandatory, mandatory.get(key) or date.max,
        -problem.assessments[key].score.priority, problem.assets[key].inventory_number,
    ))
    for asset_id in order:
        for option in sorted(problem.options[asset_id], key=lambda item: (item.period, item.cost_cents, item.contractor_id)):
            demand = resources(option)
            if any(value > max(0, problem.limits[key] - used[key]) for key, value in demand.items() if key in problem.limits):
                continue
            items.append(option)
            for key, value in demand.items():
                used[key] += value
            break
    errors = validate(problem, items)
    return Result(algorithm="greedy", status="no_solution" if errors else "greedy", items=[] if errors else items,
                  runtime_seconds=perf_counter() - started, reasons=errors)


def solve(problem: Problem) -> Result:
    started = perf_counter()

    def result(status, items=None, reasons=None, cost_minimized=False):
        return Result(algorithm="milp", status=status, items=items or [], reasons=reasons or [],
                      runtime_seconds=perf_counter() - started, cost_minimized=cost_minimized)

    missing = missing_mandatory(problem)
    if missing:
        return result("infeasible", reasons=missing)
    options = [option for group in problem.options.values() for option in group]
    if not options:
        return result("optimal", reasons=["Нет допустимых назначений."], cost_minimized=True)
    model = pulp.LpProblem("disposal", pulp.LpMaximize)
    variables = [pulp.LpVariable(f"x_{index:06}", cat=pulp.LpBinary) for index in range(len(options))]
    by_asset = defaultdict(list)
    by_resource = defaultdict(list)
    reserved = cumulative_load(problem.reserved, problem.scenario.months)
    for item, var in zip(options, variables):
        by_asset[item.asset_id].append(var)
        for key, value in resources(item).items():
            if key in problem.limits and value:
                by_resource[key].append(value * var)
    for asset_id, terms in by_asset.items():
        total = pulp.lpSum(terms)
        model += total == 1 if asset_id in problem.scenario.mandatory else total <= 1
    for key, terms in by_resource.items():
        model += pulp.lpSum(terms) <= max(0, problem.limits[key] - reserved[key])
    benefit = pulp.lpSum(scaled(item.priority, 100) * (problem.scenario.horizon - item.period + 1) * var
                         for item, var in zip(options, variables))
    cost = pulp.lpSum(item.cost_cents * var for item, var in zip(options, variables))
    model.setObjective(benefit)

    def invoke(seconds):
        # Windows CBC работает последовательно при threads=0. При threads=1
        # он создаёт вспомогательный поток, который может зависнуть при ветвлении.
        model.solve(pulp.PULP_CBC_CMD(msg=False, timeLimit=seconds, threads=0 if os_name == "nt" else 1))

    def incumbent():
        if model.sol_status not in {pulp.LpSolutionOptimal, pulp.LpSolutionIntegerFeasible}:
            return None
        values = [var.value() for var in variables]
        if any(value is None or min(abs(value), abs(value - 1)) > 1e-6 for value in values):
            return None
        chosen = [item for item, value in zip(options, values) if value > .5]
        return chosen if not validate(problem, chosen) else None

    try:
        invoke(problem.scenario.seconds)
    except pulp.PulpSolverError:
        return result("failed", reasons=["Решатель CBC недоступен или завершился с ошибкой."])
    if model.status == pulp.LpStatusInfeasible:
        return result("infeasible", reasons=["Ограничения обязательных позиций конфликтуют. Точная комбинация не установлена."])
    first = incumbent()
    if first is None:
        return result("no_solution", reasons=["CBC не вернул независимо проверенное допустимое назначение."])
    if model.sol_status != pulp.LpSolutionOptimal or model.status != pulp.LpStatusOptimal:
        return result("feasible_not_proven", first, ["Оптимальность не доказана."])
    optimum = objective(problem, first)
    model += benefit == optimum
    model.sense = pulp.LpMinimize
    model.setObjective(cost)
    try:
        invoke(problem.scenario.secondary_seconds)
    except pulp.PulpSolverError:
        return result("optimal", first, ["Не удалось запустить минимизацию стоимости."])
    second = incumbent()
    if second is not None and objective(problem, second) == optimum:
        least_cost = model.status == pulp.LpStatusOptimal and model.sol_status == pulp.LpSolutionOptimal
        if sum(item.cost_cents for item in second) <= sum(item.cost_cents for item in first):
            return result("optimal", second, [] if least_cost else ["Минимальная стоимость не доказана."], least_cost)
    return result("optimal", first, ["Минимальная стоимость не доказана."])
