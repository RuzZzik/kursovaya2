from collections import Counter
from decimal import Decimal

from app.services.domain import Method
from app.services.optimizer import Problem, Result, cumulative_load, objective


def fleet_metrics(problem: Problem, method: Method) -> dict:
    active = [asset for asset in problem.assets.values() if not asset.archived and asset.status not in {"handed_over", "disposed"}]
    ok = [asset for asset in active if problem.assessments[asset.id].eligible]
    scores = [problem.assessments[asset.id].score for asset in active]
    energy = sum((score.energy_kwh for score in scores if score.energy_kwh is not None), Decimal(0))
    n = len(active)

    def share(number):
        return Decimal(number) / n if n else None

    return {
        "n0": n, "eligible": len(ok), "blocked": n - len(ok), "mass_kg": sum(asset.mass_kg for asset in active),
        "eligible_mass_kg": sum(asset.mass_kg for asset in ok),
        "eligible_share": share(len(ok)), "idle_share": share(sum(asset.status == "idle" for asset in active)),
        "failed_share": share(sum(asset.condition_state == "unrepairable" for asset in active)),
        "unknown_share": share(sum(asset.condition_state == "unknown" for asset in active)),
        "overdue_share": share(sum(bool(score.overdue_months) for score in scores)),
        "priority_coverage": share(sum(score.priority is not None for score in scores)),
        "energy_coverage": share(sum(score.energy_kwh is not None for score in scores)),
        "b0": sum((problem.assessments[asset.id].score.priority for asset in ok), Decimal(0)) / n if n else None,
        "b_complete": all(score.priority is not None for score in scores),
        "energy_kwh": energy,
        "electricity_rub": energy * method.tariff,
        "maintenance_rub": sum(asset.estimated_monthly_maintenance_rub or 0 for asset in active),
        "idle_candidate_energy_share": sum(
            (problem.assessments[asset.id].score.energy_kwh or 0 for asset in ok if asset.status == "idle"), Decimal(0)
        ) / energy if energy else None,
        "data_bearing": sum(asset.data_bearing for asset in active),
        "by_category": dict(Counter(asset.category for asset in active)),
        "by_condition": dict(Counter(asset.condition_state for asset in active)),
        "by_status": dict(Counter(asset.status for asset in active)),
        "by_department": dict(Counter(asset.department for asset in active)),
        "blocking_reasons": dict(Counter(reason for asset in active for reason in problem.assessments[asset.id].reasons)),
    }


def plan_metrics(problem: Problem, result: Result, method: Method) -> dict:
    fleet = fleet_metrics(problem, method)
    if not result.feasible:
        return {"fleet": fleet, "status": result.status}
    initial = sum((entry.score.priority for entry in problem.assessments.values() if entry.eligible), Decimal(0))
    remaining = initial
    rolling_kwh = rolling_maintenance = saved_kwh = saved_maintenance = Decimal(0)
    months = []
    used = cumulative_load(result.items, problem.scenario.months)
    booked = cumulative_load(problem.reserved, problem.scenario.months)
    for month in problem.scenario.months:
        group = [item for item in result.items if item.month == month]
        saved_kwh += rolling_kwh
        saved_maintenance += rolling_maintenance
        for item in group:
            asset = problem.assets[item.asset_id]
            remaining -= item.priority
            rolling_kwh += problem.assessments[item.asset_id].score.energy_kwh or 0
            if asset.status not in {"stored", "retired"}:
                rolling_maintenance += asset.estimated_monthly_maintenance_rub or 0
        months.append({
            "month": month, "count": len(group), "mass_kg": Decimal(sum(item.mass_grams for item in group)) / 1000,
            "cost_rub": Decimal(sum(item.cost_cents for item in group)) / 100,
            "b": remaining / fleet["n0"] if fleet["n0"] else None,
            "gross_run_rate_kwh": rolling_kwh, "cumulative_kwh_saved": saved_kwh,
            "limits": [
                {"resource": key[0], "scope": key[2] if len(key) > 2 else None,
                 "limit": limit, "used": used.get(key, 0), "reserved": booked.get(key, 0),
                 "unit": "коп." if key[0] == "budget" else "г" if "mass" in key[0] else "шт."}
                for key, limit in problem.limits.items() if len(key) > 1 and key[1] == month
            ],
        })
    count = len(result.items)
    cost = Decimal(sum(item.cost_cents for item in result.items)) / 100
    priority_sum = sum((item.priority for item in result.items), Decimal(0))
    gross = saved_kwh * method.tariff + saved_maintenance
    budget = problem.scenario.total_budget_rub
    reserved_rub = Decimal(booked.get(("total_budget",), 0)) / 100
    chosen = {item.asset_id for item in result.items}
    return {
        "fleet": fleet, "status": result.status, "z": Decimal(objective(problem, result.items)) / 100,
        "count": count, "mass_kg": Decimal(sum(item.mass_grams for item in result.items)) / 1000, "cost_rub": cost,
        "priority_sum": priority_sum, "mean_priority": priority_sum / count if count else None,
        "budget_rub": budget, "reserved_budget_rub": reserved_rub,
        "budget_used_pct": cost / budget * 100 if budget else None,
        "budget_remaining_rub": budget - cost - reserved_rub if budget is not None else None,
        "energy_saved_kwh": saved_kwh, "electricity_saved_rub": saved_kwh * method.tariff,
        "maintenance_saved_rub": saved_maintenance, "gross_rub": gross, "net_rub": gross - cost,
        "co2e_kg": saved_kwh * method.carbon_factor if method.carbon_factor is not None else None,
        "months": months,
        "not_selected": [
            {"asset_id": key, "reason": "Нет допустимого назначения" if not problem.options.get(key) else "Позиция не выбрана при заданных ресурсах"}
            for key, entry in problem.assessments.items() if entry.eligible and key not in chosen
        ],
    }


def compare(left: dict, right: dict, same_basis: bool) -> dict:
    metrics = ("z", "count", "mass_kg", "cost_rub", "budget_remaining_rub", "energy_saved_kwh", "gross_rub", "net_rub")
    both_feasible = "z" in left and "z" in right
    return {
        "compatible": same_basis, "both_feasible": both_feasible,
        "rows": [
            {"key": key, "left": left.get(key), "right": right.get(key),
             "difference": Decimal(str(right[key])) - Decimal(str(left[key]))
             if both_feasible and same_basis and left.get(key) is not None and right.get(key) is not None else None}
            for key in metrics
        ],
    }
