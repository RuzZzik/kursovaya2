import csv
import json
import platform
from datetime import date, datetime, timezone
from decimal import Decimal
from importlib.metadata import version as package_version
from pathlib import Path

import pulp

from app.services.domain import MonthLimit, Scenario
from app.services.generator import DEFAULT_DATE, GENERATOR_VERSION, dataset_hash, default_method, demo_contractors, generate
from app.services.metrics import plan_metrics
from app.services.optimizer import build_problem, greedy, solve


def run_experiments(output: Path, seed: int = 42, as_of: date = DEFAULT_DATE, count: int = 500) -> dict:
    assets = generate(seed, as_of, count)
    method = default_method()
    contractors = demo_contractors(as_of)
    scenario = Scenario(as_of=as_of, start_month=as_of.replace(day=1), horizon=6, total_budget_rub=22000,
                        seconds=20, secondary_seconds=10)
    scenario.monthly = {month: MonthLimit(units=12, mass_kg=230) for month in scenario.months}
    equal = method.model_copy(update={"weights": (Decimal(".2"),) * 5})
    reduced = contractors[0].default_capacity.model_copy(update={
        "units": contractors[0].default_capacity.units // 2, "mass_kg": contractors[0].default_capacity.mass_kg / 2})
    scenarios = [
        ("base", assets, method, contractors, scenario),
        ("budget_minus_30", assets, method, contractors, scenario.model_copy(update={"total_budget_rub": Decimal(15400)})),
        ("budget_plus_30", assets, method, contractors, scenario.model_copy(update={"total_budget_rub": Decimal(28600)})),
        ("capacity_minus_50", assets, method, [contractors[0].model_copy(update={"default_capacity": reduced}), *contractors[1:]], scenario),
        ("equal_weights", assets, equal, contractors, scenario),
        ("zero_budget", assets, method, contractors, scenario.model_copy(update={"total_budget_rub": Decimal(0)})),
        ("no_eligible", assets, method, [], scenario),
        ("mandatory_infeasible", assets, method, contractors, scenario.model_copy(update={"mandatory": {-1: None}})),
    ]
    baseline_problem = build_problem(assets, method, contractors, scenario)
    rows = []
    configurations = {}
    for name, inventory, version, providers, config in scenarios:
        problem = build_problem(inventory, version, providers, config)
        configurations[name] = {
            "configuration": config.model_dump(mode="json"), "method": version.model_dump(mode="json"),
            "contractors": [provider.model_dump(mode="json") for provider in providers],
            "ranking": sorted(
                ((key, str(assessment.score.priority)) for key, assessment in problem.assessments.items()
                 if assessment.score.priority is not None),
                key=lambda row: (-Decimal(row[1]), row[0]),
            ),
        }
        for algorithm in (greedy, solve):
            result = algorithm(problem)
            metrics = plan_metrics(problem, result, version)
            rows.append({
                "scenario": name, "algorithm": result.algorithm, "status": result.status,
                "cost_minimized": result.cost_minimized, "runtime_seconds": round(result.runtime_seconds, 6),
                "eligible": metrics["fleet"]["eligible"], "b0": metrics["fleet"]["b0"],
                "z": metrics.get("z"), "count": metrics.get("count"), "mass_kg": metrics.get("mass_kg"),
                "cost_rub": metrics.get("cost_rub"), "budget_remaining_rub": metrics.get("budget_remaining_rub"),
                "energy_saved_kwh": metrics.get("energy_saved_kwh"), "gross_rub": metrics.get("gross_rub"),
                "net_rub": metrics.get("net_rub"), "b_last": metrics["months"][-1]["b"] if result.feasible else None,
                "z_fixed_base_weights": sum(
                    (baseline_problem.assessments[item.asset_id].score.priority * (config.horizon - item.period + 1)
                     for item in result.items), Decimal(0)
                ) if result.feasible else None,
                "selected_ids": [item.asset_id for item in result.items],
            })
    report = {
        "measured_at": datetime.now(timezone.utc).isoformat(), "platform": platform.platform(),
        "processor": platform.processor(), "python": platform.python_version(), "pulp": package_version("PuLP"),
        "pulp_module_version": pulp.__version__,
        "seed": seed, "as_of": as_of.isoformat(), "count": count,
        "generator_version": GENERATOR_VERSION, "dataset_sha256": dataset_hash(assets),
        "configurations": configurations, "rows": rows,
    }
    output.mkdir(parents=True, exist_ok=True)
    (output / "results.json").write_text(json.dumps(report, ensure_ascii=False, default=str, indent=2), encoding="utf-8")
    fields = [key for key in rows[0] if key != "selected_ids"]
    with (output / "results.csv").open("w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)
    return report
