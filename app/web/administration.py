from fastapi import APIRouter, Request
from sqlalchemy import select

from app.models import Category, Department, Location, User
from app.models.administration import BackupRecord, LifecycleRequest, RetentionRule, StorageSnapshot
from app.models.planning import ContractorRow
from app.api.administration import lifecycle_output
from app.services.auth import Admin, Db, LoggedIn
from app.services.backup import output
from app.services.contractors import from_catalogue
from app.services.lifecycle import quality
from app.services.planning import consistent_contractors, current_method
from app.web.presentation import page
from app.web.routes import chart

router = APIRouter(include_in_schema=False)


@router.get("/data-quality")
def quality_page(request: Request, db: Db, user: LoggedIn, age_days: int = 180, page_no: int = 1):
    age_days = max(1, min(age_days, 36500))
    page_no = max(1, page_no)
    data = quality(db, age_days)
    history = list(reversed(list(db.scalars(select(StorageSnapshot).order_by(StorageSnapshot.id.desc()).limit(50)))))
    graphs = [chart("line", "Объём управляемых файлов", [row.created_at.isoformat(timespec="minutes") for row in history],
                    [row.files_bytes / 10**9 for row in history], unit="ГБ")] if history else []
    return page(request, "quality.html", user, data=data, history=history, charts=graphs, page_no=page_no,
                files=data["files"][(page_no-1)*25:page_no*25], more=len(data["files"]) > page_no*25)


@router.get("/lifecycle")
def lifecycle_page(request: Request, db: Db, user: LoggedIn, asset: int | None = None, source: int | None = None, page_no: int = 1):
    query = select(LifecycleRequest).order_by(LifecycleRequest.id.desc())
    if user.role == "planner":
        query = query.where(LifecycleRequest.actor_id == user.id)
    page_no = max(1, page_no)
    rows = list(db.scalars(query.offset((page_no-1)*25).limit(26)))
    return page(request, "lifecycle.html", user, rows=[lifecycle_output(row) for row in rows[:25]],
                rules=list(db.scalars(select(RetentionRule).order_by(RetentionRule.category))),
                asset=asset, source=source, page_no=page_no, more=len(rows)>25)


@router.get("/admin")
def admin_page(request: Request, db: Db, user: Admin, tab: str = "accounts"):
    users = list(db.scalars(select(User).order_by(User.username)))
    records = [output(row) for row in db.scalars(select(BackupRecord).order_by(BackupRecord.id.desc()).limit(100))]
    catalogs = {}
    for key, model in (("categories",Category), ("departments",Department), ("locations",Location)):
        entries = list(db.scalars(select(model).order_by(model.code)))
        catalogs[key] = [
            {"code": row.code, "name": row.name, "version_no": row.version_no}
            | ({"normative_months": row.normative_months, "reference_kwh": str(row.reference_kwh),
                "reference_maintenance": str(row.reference_maintenance)} if model is Category else {}) for row in entries
        ]
    providers = {row.id: row for row in db.scalars(select(ContractorRow))}
    contracts = []
    for terms in consistent_contractors(from_catalogue(db)):
        current = providers[terms["id"]]
        terms["admitted_until"] = current.admitted_until.isoformat()
        contracts.append({"code": current.code, "description": current.description,
                          "verified_until": current.verified_until.isoformat(), "terms": terms})
    return page(request, "admin.html", user, users=users, backups=records, catalogs=catalogs, contractors=contracts,
                method=current_method(db).model_dump(mode="json"), tab=tab)
