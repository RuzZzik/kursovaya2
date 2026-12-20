import hashlib
import json
from datetime import date, timedelta
from decimal import Decimal
from random import Random

from app.services.domain import Asset, Capacity, Contractor, Method, Rate, Reference

GENERATOR_VERSION = "1.0"
DEFAULT_DATE = date(2026, 1, 1)
CATEGORIES = {
    "pc": ("ПК", (4, 6), (45, 180), (5, 15), (35000, 120000), 80, 650),
    "laptop": ("Ноутбуки", (4, 6), (15, 70), (1, 3), (40000, 150000), 30, 550),
    "server": ("Серверы", (5, 8), (150, 650), (12, 45), (150000, 1000000), 400, 4500),
    "storage": ("СХД", (5, 8), (100, 500), (10, 60), (120000, 900000), 320, 4000),
    "network": ("Сетевое оборудование", (5, 8), (10, 120), (1, 12), (8000, 200000), 80, 900),
    "monitor": ("Мониторы", (5, 8), (15, 65), (2, 9), (10000, 70000), 30, 500),
    "ups": ("ИБП", (4, 7), (5, 60), (4, 40), (15000, 200000), 35, 1000),
}
DEPARTMENTS = {"it": "ИТ", "finance": "Финансы", "operations": "Эксплуатация", "office": "Администрация", "lab": "Лаборатория"}
LOCATIONS = {"north": "Северная", "central": "Центральная", "east": "Восточная"}


def default_method() -> Method:
    return Method(references={key: Reference(monthly_kwh=row[5], monthly_maintenance_rub=row[6]) for key, row in CATEGORIES.items()})


def demo_contractors(as_of: date) -> list[Contractor]:
    profiles = [
        ("Ресурс-А", ("pc", "laptop", "monitor", "network"), ("north", "central"), 32, 180, 90, 12),
        ("Ресурс-Б", ("server", "storage", "ups", "network"), tuple(LOCATIONS), 19, 320, 170, 19),
        ("Ресурс-В", tuple(CATEGORIES), ("central", "east"), 21, 220, 135, 17),
    ]
    return [
        Contractor(id=index, name=name + " · учебный", admitted_until=as_of + timedelta(days=400),
                   locations=set(locations), rates={category: Rate(per_unit=unit, per_kg=mass) for category in categories},
                   default_capacity=Capacity(units=units, mass_kg=kg))
        for index, (name, categories, locations, units, kg, unit, mass) in enumerate(profiles, 1)
    ]


def generate(seed: int = 42, as_of: date = DEFAULT_DATE, count: int = 500) -> list[Asset]:
    if not 0 <= count <= 5000:
        raise ValueError("Размер набора должен быть от 0 до 5000.")
    rng = Random(seed)
    assets = []
    for index in range(1, count + 1):
        category = rng.choice(tuple(CATEGORIES))
        title, life, power, mass, price, _, maintenance = CATEGORIES[category]
        age_days = rng.randrange(120, 12 * 365 + 1)
        purchase = as_of - timedelta(days=age_days)
        commissioning = purchase + timedelta(days=rng.randint(0, 60))
        condition = min(5, max(0, round(5 - age_days / 950 + rng.gauss(0, 1.15))))
        state = "unrepairable" if condition == 0 else "repairable" if condition <= 2 else "working"
        inactive = condition < 2 or rng.random() < 0.24
        status = rng.choice(("idle", "stored", "retired")) if inactive else "in_service"
        usage_gap = rng.randint(55, 390) if inactive else rng.randint(0, 24)
        last_use = max(commissioning, as_of - timedelta(days=usage_gap))
        hours = 0 if status in {"stored", "retired"} or condition == 0 else rng.randint(6, 24)
        data = category in {"pc", "laptop", "server", "storage"} or category == "network" and rng.random() < 0.2
        critical = status == "in_service" and rng.random() < 0.22
        required = critical or status == "in_service" and rng.random() < 0.22
        replacement = required and rng.random() < 0.65
        reusable = condition >= 4 or condition == 3 and rng.random() < 0.50
        authorized = not reusable and rng.random() < 0.88
        cost = rng.randint(*price)
        blocked = category == "ups" and condition <= 1 and rng.random() < 0.12
        assets.append(Asset(
            id=index, inventory_number=f"DEMO-{seed}-{index:05}", serial_number=f"U-{seed}-{index:05}",
            name=f"{title} · учебная единица {index:03}", category=category, manufacturer="Учебный парк",
            model=f"{category.upper()}-{rng.randint(1, 20):02}", department=rng.choice(tuple(DEPARTMENTS)),
            location=rng.choice(tuple(LOCATIONS)), responsible_person="Сотрудник подразделения", status=status,
            purchase_date=purchase, commissioning_date=commissioning, normative_life_months=rng.randint(*life) * 12,
            acquisition_cost_rub=cost, residual_value_rub=round(cost * max(0, 1 - age_days / 3650)),
            condition_score=condition, condition_state=state,
            inspection_date=max(purchase, as_of - timedelta(days=rng.randint(1, 440) if rng.random() < .08 else rng.randint(0, 180))),
            last_operational_use_date=last_use, critical_service=critical, replacement_required=required,
            replacement_ready=replacement, function_confirmed=replacement, power_watts=rng.randint(*power),
            powered_hours_per_day=hours, mass_kg=Decimal(str(round(rng.uniform(*mass), 3))),
            estimated_monthly_maintenance_rub=0 if status in {"stored", "retired"} else rng.randint(0, maintenance + condition * 30),
            estimated_repair_rub=rng.randint(cost // 10, cost * 2 // 3) if state == "repairable" else None,
            estimated_prep_cost_rub=rng.randint(180, 730) if data else rng.randint(45, 380),
            logistics_rub=rng.randint(30, 150), data_bearing=data,
            sanitization_status=rng.choice(("pending", "pending", "confirmed")) if data else "not_required",
            retirement_authorized=authorized, earliest_ready_date=as_of + timedelta(days=rng.randint(0, 220)) if authorized else None,
            hold_reason="Требуется специализированная оценка состояния ИБП" if blocked else "",
            reuse_assessment="reuse_possible" if reusable else "not_feasible",
            reuse_assessment_reason="Учебная модель осмотра и оценки альтернатив",
            replacement_estimated_cost_rub=rng.randint(*price) if required else None,
        ))
    return assets


def dataset_hash(assets: list[Asset]) -> str:
    canonical = json.dumps([a.model_dump(mode="json") for a in assets], ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()
