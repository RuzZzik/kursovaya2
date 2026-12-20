from datetime import date, timedelta
from decimal import Decimal
from itertools import product

import pytest
from pydantic import ValidationError

from app.services.domain import Asset, Capacity, Contractor, Method, MonthLimit, Rate, Reference, Reservation, Scenario
from app.services.generator import dataset_hash, generate
from app.services.metrics import compare, fleet_metrics, plan_metrics
from app.services.optimizer import build_problem, greedy, objective, solve, validate
from app.services.priority import assess, full_months, score

AS_OF = date(2026, 1, 1)


def asset(key=1, **updates):
    values = dict(id=key, inventory_number=str(key), name="ПК", category="pc", department="it", location="hq",
                  purchase_date=date(2017, 1, 1), normative_life_months=60, status="idle",
                  condition_score=1, condition_state="repairable", inspection_date=AS_OF,
                  last_operational_use_date=AS_OF - timedelta(days=90), power_watts=100, powered_hours_per_day=12,
                  mass_kg=10, estimated_monthly_maintenance_rub=40, estimated_prep_cost_rub=100,
                  earliest_ready_date=AS_OF, retirement_authorized=True, reuse_assessment="not_feasible",
                  reuse_assessment_reason="Учебный пример", mandatory_retirement_reason="Решение сотрудника")
    return Asset(**(values | updates))


def method(**updates):
    return Method(**({"references": {"pc": Reference(monthly_kwh=Decimal(365) / 6, monthly_maintenance_rub=100)}} | updates))


def contractor(key=1, **updates):
    return Contractor(**(dict(id=key, name=f"Исполнитель {key}", admitted_until=date(2027, 1, 1),
                              locations={"hq"}, rates={"pc": Rate()}) | updates))


def scenario(**updates):
    return Scenario(**(dict(as_of=AS_OF, start_month=AS_OF, horizon=1, seconds=3, secondary_seconds=3) | updates))


def test_manual_priority_and_energy():
    value = score(asset(), AS_OF, method())
    assert value.priority == Decimal(72)
    assert list(value.contributions.values()) == [25, 24, 10, 9, 4]
    assert value.energy_kwh == Decimal("36.5")
    assert value.energy_kwh * method().tariff == 219
    assert value.age_from_purchase
    assert full_months(date(2025, 1, 31), date(2025, 2, 28)) == 0
    assert full_months(date(2025, 1, 31), date(2025, 3, 31)) == 2


def test_null_nan_weights_and_threshold():
    assert score(asset(last_operational_use_date=None), AS_OF, method()).priority is None
    with pytest.raises(ValidationError):
        asset(power_watts=Decimal("NaN"))
    with pytest.raises(ValidationError):
        method(weights=(Decimal(".1"),) * 5)
    assert assess(asset(), AS_OF, method(threshold=72), [contractor()]).eligible
    assert not assess(asset(), AS_OF, method(threshold=Decimal("72.001")), [contractor()]).eligible


@pytest.mark.parametrize("changes", [
    {"inspection_date": AS_OF - timedelta(days=366)}, {"reuse_assessment": "reuse_possible"},
    {"replacement_required": True, "replacement_ready": True}, {"retirement_authorized": False},
    {"data_bearing": True, "sanitization_status": "blocked"}, {"earliest_ready_date": None}, {"archived": True},
])
def test_eligibility_blocks_even_above_threshold(changes):
    result = assess(asset(**changes), AS_OF, method(), [contractor()])
    assert result.score.priority == 72
    assert not result.eligible and result.reasons


def test_candidate_with_preparation_and_contractor_checks():
    device = asset(data_bearing=True, sanitization_status="pending")
    assert assess(device, AS_OF, method(), [contractor()]).eligible
    assert not assess(device, AS_OF, method(), [contractor(active=False)]).eligible
    assert not assess(device, AS_OF, method(), [contractor(locations={"elsewhere"})]).eligible
    assert not assess(device, AS_OF, method(), [contractor()], reserved=True).eligible
    assert assess(device, AS_OF, method(threshold=90), [contractor()], mandatory=True).eligible


def test_generator():
    assets = generate(42)
    assert len({device.inventory_number for device in assets}) == len(assets) == 500
    assert dataset_hash(assets) == dataset_hash(generate(42))
    assert dataset_hash(assets) != dataset_hash(generate(43))
    assert all(device.powered_hours_per_day == 0 for device in assets if device.status in {"stored", "retired"}
               or device.condition_state == "unrepairable")
    assert all(device.last_operational_use_date <= AS_OF for device in assets)


def test_manual_milp_beats_greedy_and_brute_force():
    assets = [asset(1, last_operational_use_date=AS_OF - timedelta(days=180), estimated_monthly_maintenance_rub=100,
                    condition_score=0, condition_state="unrepairable", powered_hours_per_day=0),
              asset(2, estimated_prep_cost_rub=50), asset(3, estimated_prep_cost_rub=50)]
    weights = (Decimal(".30"), Decimal(".30"), Decimal(".20"), Decimal(0), Decimal(".20"))
    # Ровно 90 и 60 баллов при условном примере с фиксированными компонентами.
    config = method(weights=weights, threshold=0)
    problem = build_problem(assets, config, [contractor()], scenario(total_budget_rub=100, monthly={AS_OF: MonthLimit(units=2)}))
    for key, priority in enumerate((90, 60, 60), 1):
        problem.assessments[key].score.priority = Decimal(priority)
        problem.options[key][0].priority = Decimal(priority)
    baseline, optimum = greedy(problem), solve(problem)
    assert plan_metrics(problem, baseline, config)["z"] == 90
    assert plan_metrics(problem, optimum, config)["z"] == 120
    assert [item.asset_id for item in optimum.items] == [2, 3]
    assert optimum.cost_minimized
    possible = (list(filter(None, selection)) for selection in product(*[[None, *options] for options in problem.options.values()]))
    assert objective(problem, optimum.items) == max(objective(problem, items) for items in possible if not validate(problem, items))
    assert validate(problem, [optimum.items[0].model_copy(update={"cost_cents": 1})])


def test_early_deadline_and_cost_tiebreak():
    may = date(2026, 2, 1)
    problem = build_problem([asset()], method(), [contractor(1, rates={"pc": Rate(per_unit=30)}), contractor(2)],
                            scenario(horizon=2, mandatory={1: date(2026, 1, 31)}))
    chosen = solve(problem)
    assert chosen.status == "optimal"
    assert chosen.items[0].contractor_id == 2
    assert chosen.items[0].period == 1 and chosen.items[0].month != may
    assert objective(problem, chosen.items) == 14400
    metrics = plan_metrics(problem, chosen, method())
    assert metrics["energy_saved_kwh"] == Decimal("36.5")
    assert metrics["net_rub"] == metrics["gross_rub"] - 100
    assert metrics["months"][0]["b"] == 0 and metrics["fleet"]["b0"] == 72


@pytest.mark.parametrize("updates", [
    {"total_budget_rub": 0}, {"monthly": {AS_OF: MonthLimit(budget_rub=0)}},
    {"monthly": {AS_OF: MonthLimit(units=0)}}, {"monthly": {AS_OF: MonthLimit(mass_kg=0)}},
    {"monthly": {AS_OF: MonthLimit(departments={"it": 0})}},
    {"monthly": {AS_OF: MonthLimit(contractors={1: Capacity(units=0)})}},
    {"monthly": {AS_OF: MonthLimit(contractors={1: Capacity(mass_kg=0)})}},
])
def test_zero_limits(updates):
    problem = build_problem([asset()], method(), [contractor()], scenario(**updates))
    assert solve(problem).items == greedy(problem).items == []
    mandatory = build_problem([asset()], method(), [contractor()], scenario(mandatory={1: None}, **updates))
    assert solve(mandatory).status == "infeasible"
    assert not greedy(mandatory).feasible


def test_reserved_and_mandatory_collision_and_empty():
    reservations = [Reservation(asset_id=99, month=AS_OF, contractor_id=1, department="it", cost_cents=5000, mass_grams=1000)]
    problem = build_problem([asset(1), asset(2)], method(), [contractor()], scenario(total_budget_rub=220, mandatory={1: None, 2: None}), reservations)
    assert solve(problem).status == "infeasible"
    missing = build_problem([asset(retirement_authorized=False)], method(), [contractor()], scenario(mandatory={1: None}))
    assert "Вывод не подтверждён" in solve(missing).reasons[0]
    empty = build_problem([], method(), [], scenario())
    assert solve(empty).status == "optimal"
    assert fleet_metrics(empty, method())["b0"] is None


def test_last_month_and_powered_off_and_comparison():
    problem = build_problem([asset(status="retired", powered_hours_per_day=0)], method(threshold=0), [contractor()], scenario(horizon=2))
    answer = solve(problem)
    metrics = plan_metrics(problem, answer, method(threshold=0))
    assert metrics["gross_rub"] == 0 and metrics["net_rub"] == -100
    assert compare(metrics, metrics, False)["rows"][0]["difference"] is None
    assert compare(metrics, metrics, True)["rows"][0]["difference"] == 0
    one = build_problem([asset()], method(), [contractor()], scenario())
    assert plan_metrics(one, solve(one), method())["energy_saved_kwh"] == 0


def test_timeout_does_not_claim_optimality_or_minimize(monkeypatch):
    import pulp

    original = pulp.LpProblem.solve
    calls = []

    def interrupted(model, *args, **kwargs):
        calls.append(model.name)
        original(model, *args, **kwargs)
        model.sol_status = pulp.LpSolutionIntegerFeasible

    monkeypatch.setattr(pulp.LpProblem, "solve", interrupted)
    problem = build_problem([asset()], method(), [contractor()], scenario())
    result = solve(problem)
    assert result.status == "feasible_not_proven"
    assert len(result.items) == 1 and len(calls) == 1
    assert not result.cost_minimized
