from calendar import monthrange
from datetime import date
from decimal import Decimal, ROUND_HALF_UP
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

Money = Annotated[Decimal, Field(ge=0, max_digits=14, decimal_places=2, allow_inf_nan=False)]
Mass = Annotated[Decimal, Field(gt=0, max_digits=12, decimal_places=3, allow_inf_nan=False)]
Positive = Annotated[Decimal, Field(gt=0, allow_inf_nan=False)]
Unit = Annotated[Decimal, Field(ge=0, le=1, allow_inf_nan=False)]
Code = Annotated[str, Field(min_length=1, max_length=80)]
AssetStatus = Literal["in_service", "idle", "stored", "retired", "handed_over", "disposed"]
Condition = Literal["working", "repairable", "unrepairable", "unknown"]
Sanitization = Literal["not_required", "pending", "confirmed", "blocked"]


class Schema(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class AssetData(Schema):
    inventory_number: Code
    serial_number: str | None = Field(default=None, max_length=100)
    name: str = Field(min_length=1, max_length=200)
    category: Code
    department: Code
    location: Code
    manufacturer: str = Field(default="", max_length=120)
    model: str = Field(default="", max_length=120)
    responsible_person: str = Field(default="", max_length=120)
    status: AssetStatus = "in_service"
    purchase_date: date
    commissioning_date: date | None = None
    normative_life_months: int = Field(gt=0, le=360)
    acquisition_cost_rub: Money = Decimal(0)
    residual_value_rub: Money = Decimal(0)
    condition_score: int | None = Field(default=None, ge=0, le=5)
    condition_state: Condition = "unknown"
    inspection_date: date | None = None
    last_operational_use_date: date | None = None
    critical_service: bool = False
    replacement_required: bool = False
    replacement_ready: bool = False
    function_confirmed: bool = False
    power_watts: Decimal | None = Field(default=None, ge=0, max_digits=10, decimal_places=3, allow_inf_nan=False)
    powered_hours_per_day: Decimal | None = Field(default=None, ge=0, le=24, decimal_places=3, allow_inf_nan=False)
    mass_kg: Mass
    estimated_monthly_maintenance_rub: Money | None = None
    estimated_repair_rub: Money | None = None
    estimated_prep_cost_rub: Money | None = None
    logistics_rub: Money = Decimal(0)
    data_bearing: bool = False
    sanitization_status: Sanitization = "not_required"
    retirement_authorized: bool = False
    earliest_ready_date: date | None = None
    hold_reason: str = Field(default="", max_length=500)
    reuse_assessment: Literal["pending", "reuse_possible", "not_feasible"] = "pending"
    reuse_assessment_reason: str = Field(default="", max_length=500)
    replacement_estimated_cost_rub: Money | None = None
    mandatory_retirement_reason: str = Field(default="", max_length=500)

    @model_validator(mode="after")
    def consistent_asset(self):
        scores = {"working": (3, 4, 5), "repairable": (1, 2), "unrepairable": (0,), "unknown": (None,)}
        if self.condition_score not in scores[self.condition_state]:
            raise ValueError("Баллы не соответствуют состоянию оборудования.")
        dates = (self.commissioning_date, self.inspection_date, self.last_operational_use_date)
        if any(value and value < self.purchase_date for value in dates):
            raise ValueError("Учётные даты не могут предшествовать дате покупки.")
        if self.commissioning_date and self.last_operational_use_date and self.last_operational_use_date < self.commissioning_date:
            raise ValueError("Эксплуатация не может предшествовать вводу.")
        if (self.status in {"stored", "retired", "handed_over", "disposed"} or self.condition_state == "unrepairable") and self.powered_hours_per_day:
            raise ValueError("Для выключенной техники укажите 0 часов питания.")
        if self.data_bearing == (self.sanitization_status == "not_required"):
            raise ValueError("Проверьте наличие носителя и статус подготовки.")
        return self


class Asset(AssetData):
    id: int
    version_no: int = 1
    archived: bool = False


class Reference(Schema):
    monthly_kwh: Positive
    monthly_maintenance_rub: Positive


class Method(Schema):
    weights: tuple[Unit, Unit, Unit, Unit, Unit] = tuple(map(Decimal, ("0.25", "0.30", "0.20", "0.15", "0.10")))
    references: dict[str, Reference]
    threshold: Decimal = Field(default=Decimal(60), ge=0, le=100, allow_inf_nan=False)
    bands: tuple[int, int, int, int] = (20, 40, 60, 80)
    inactivity_days: int = Field(default=180, gt=0)
    inspection_days: int = Field(default=365, gt=0)
    repair_share: Unit = Decimal("0.4")
    tariff: Money = Decimal(6)
    carbon_factor: Positive | None = None
    carbon_source: str = ""
    version: str = "1.0"

    @model_validator(mode="after")
    def validate_method(self):
        if sum(self.weights) != 1:
            raise ValueError("Сумма весов должна быть равна 1.")
        if tuple(sorted(set(self.bands))) != self.bands or not all(0 < value < 100 for value in self.bands):
            raise ValueError("Пороги уровней должны возрастать и лежать между 0 и 100.")
        if self.carbon_factor is not None and not self.carbon_source:
            raise ValueError("Укажите источник коэффициента CO₂e.")
        return self


class Rate(Schema):
    per_unit: Money = Decimal(0)
    per_kg: Money = Decimal(0)


class Capacity(Schema):
    units: int | None = Field(default=None, ge=0)
    mass_kg: Decimal | None = Field(default=None, ge=0, decimal_places=3, allow_inf_nan=False)


class Contractor(Schema):
    id: int
    name: str
    active: bool = True
    admitted_until: date
    locations: set[str]
    rates: dict[str, Rate]
    default_capacity: Capacity = Field(default_factory=Capacity)
    capacities: dict[date, Capacity] = Field(default_factory=dict)
    unavailable_months: set[date] = Field(default_factory=set)
    version_no: int = 1

    def accepts(self, asset: Asset, day: date) -> bool:
        return bool(self.active and day <= self.admitted_until and asset.category in self.rates
                    and asset.location in self.locations and day.replace(day=1) not in self.unavailable_months)

    def cost(self, asset: Asset) -> int:
        rate = self.rates[asset.category]
        return scaled(asset.estimated_prep_cost_rub + asset.logistics_rub + rate.per_unit + rate.per_kg * asset.mass_kg, 100)


class MonthLimit(Capacity):
    budget_rub: Money | None = None
    departments: dict[str, Annotated[int, Field(ge=0)]] = Field(default_factory=dict)
    contractors: dict[int, Capacity] = Field(default_factory=dict)


class Scenario(Schema):
    as_of: date
    start_month: date
    horizon: int = Field(default=12, ge=1, le=12)
    total_budget_rub: Money | None = None
    monthly: dict[date, MonthLimit] = Field(default_factory=dict)
    mandatory: dict[int, date | None] = Field(default_factory=dict)
    candidate_limit: int = Field(default=500, ge=1, le=5000)
    seconds: float = Field(default=60, gt=0, le=300, allow_inf_nan=False)
    secondary_seconds: float = Field(default=30, gt=0, le=120, allow_inf_nan=False)

    @model_validator(mode="after")
    def validate_months(self):
        if self.start_month.day != 1 or self.start_month < self.as_of.replace(day=1):
            raise ValueError("Начало должно совпадать с первым днём месяца оценки или более позднего месяца.")
        if any(key not in self.months for key in self.monthly):
            raise ValueError("Лимиты можно задавать только для месяцев горизонта.")
        return self

    @property
    def months(self) -> tuple[date, ...]:
        start = self.start_month.year * 12 + self.start_month.month - 1
        return tuple(date((start + n) // 12, (start + n) % 12 + 1, 1) for n in range(self.horizon))


class Reservation(Schema):
    asset_id: int
    month: date
    contractor_id: int
    department: str
    cost_cents: int = Field(ge=0)
    mass_grams: int = Field(ge=0)


def month_end(month: date) -> date:
    return month.replace(day=monthrange(month.year, month.month)[1])


def scaled(value: Decimal, multiplier: int) -> int:
    return int((value * multiplier).to_integral_value(rounding=ROUND_HALF_UP))
