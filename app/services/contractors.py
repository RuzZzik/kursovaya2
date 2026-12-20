from datetime import date

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.planning import ContractorCapacity, ContractorCategory, ContractorLocation, ContractorRate, ContractorRow
from app.services.common import PLANNING_LOCK, audit, fail, lock
from app.services.domain import Capacity, Contractor, Rate
from app.services.generator import DEFAULT_DATE, demo_contractors


def from_catalogue(db: Session) -> list[Contractor]:
    rows = list(db.scalars(select(ContractorRow).order_by(ContractorRow.id)))
    records = {}
    for model in (ContractorCategory, ContractorLocation, ContractorRate, ContractorCapacity):
        records[model] = {}
        for entry in db.scalars(select(model).join(ContractorRow, (ContractorRow.id == model.contractor_id)
                                                  & (ContractorRow.version_no == model.version_no))):
            records[model].setdefault(entry.contractor_id, []).append(entry)
    result = []
    for row in rows:
        sources = {e.category for e in records[ContractorCategory].get(row.id, [])}
        capacities = records[ContractorCapacity].get(row.id, [])
        default = next((Capacity(units=item.units, mass_kg=item.mass_kg) for item in capacities if item.month is None), Capacity())
        result.append(Contractor(id=row.id, name=row.name, active=row.active, admitted_until=min(row.admitted_until, row.verified_until),
                                 locations={e.location for e in records[ContractorLocation].get(row.id, [])},
                                 rates={r.category: Rate(per_unit=r.per_unit, per_kg=r.per_kg) for r in records[ContractorRate].get(row.id, [])
                                        if r.category in sources}, default_capacity=default,
                                 capacities={e.month: Capacity(units=e.units, mass_kg=e.mass_kg) for e in capacities if e.month},
                                 unavailable_months={e.month for e in capacities if e.month and not e.available}, version_no=row.version_no))
    return result


def write_terms(db: Session, row: ContractorRow, terms: Contractor):
    db.add_all(ContractorLocation(contractor_id=row.id, version_no=row.version_no, location=key) for key in terms.locations)
    for category, rate in terms.rates.items():
        db.add(ContractorCategory(contractor_id=row.id, version_no=row.version_no, category=category))
        db.add(ContractorRate(contractor_id=row.id, version_no=row.version_no, category=category, **rate.model_dump()))
    db.add(ContractorCapacity(contractor_id=row.id, version_no=row.version_no, month=None, **terms.default_capacity.model_dump()))
    for month in set(terms.capacities) | terms.unavailable_months:
        if month.day != 1:
            fail(422, "Для лимита исполнителя укажите первый день месяца.")
        db.add(ContractorCapacity(contractor_id=row.id, version_no=row.version_no, month=month,
                                  available=month not in terms.unavailable_months,
                                  **terms.capacities.get(month, terms.default_capacity).model_dump()))


def seed_demo_contractors(db: Session, actor_id: int):
    lock(db)
    lock(db, PLANNING_LOCK, shared=False)
    for terms in demo_contractors(DEFAULT_DATE):
        code = f"demo-{terms.id}"
        if db.scalar(select(ContractorRow.id).where(ContractorRow.code == code)):
            continue
        row = ContractorRow(code=code, name=terms.name, admitted_until=terms.admitted_until, verified_until=terms.admitted_until,
                            description="Условный исполнитель. Источник: учебное моделирование.")
        db.add(row)
        db.flush()
        write_terms(db, row, terms)
        audit(db, actor_id, "seed_contractor", "contractor", row.id)
