from typing import Annotated

from fastapi import APIRouter, Depends, File, Form, Query, UploadFile

from app.models import Category, Department, Location
from app.services.auth import Db, LoggedIn, Planner, require_csrf
from app.services.domain import AssetData
from app.services.imports import FILE_MAX, confirm_import, import_detail, make_preview, seed_inventory, template_csv, template_xlsx
from app.services.inventory import AssetChange, AssetFilters, Inspection, add_asset, asset_output, card, list_assets, save_inspection, update_asset
from fastapi.responses import Response
from sqlalchemy import select

router = APIRouter(prefix="/api", tags=["Инвентаризация"])
csrf = [Depends(require_csrf)]


@router.get("/catalogs")
def catalogs(db: Db, user: LoggedIn):
    return {table.__tablename__: [
        {"code": item.code, "name": item.name, "version_no": item.version_no} for item in db.scalars(select(table).order_by(table.code))
    ] for table in (Category, Department, Location)}


@router.get("/assets")
def registry(db: Db, user: LoggedIn, filters: Annotated[AssetFilters, Query()]):
    rows, total = list_assets(db, filters)
    return {"items": [asset_output(row) for row in rows], "total": total, "page": filters.page, "page_size": filters.page_size}


@router.post("/assets", status_code=201, dependencies=csrf)
def create(data: AssetData, db: Db, user: Planner):
    row = add_asset(db, data, user.id)
    db.commit()
    return asset_output(row)


@router.get("/assets/{asset_id}")
def detail(asset_id: int, db: Db, user: LoggedIn):
    return card(db, asset_id)


@router.patch("/assets/{asset_id}", dependencies=csrf)
def edit(asset_id: int, data: AssetChange, db: Db, user: Planner):
    row = update_asset(db, asset_id, data, user.id)
    db.commit()
    return asset_output(row)


@router.post("/assets/{asset_id}/inspections", dependencies=csrf)
def inspect(asset_id: int, data: Inspection, db: Db, user: Planner):
    row = save_inspection(db, asset_id, data, user.id)
    db.commit()
    return asset_output(row)


@router.get("/imports/template.csv")
def csv_template(user: LoggedIn):
    return Response(template_csv(), media_type="text/csv", headers={"Content-Disposition": 'attachment; filename="inventory-template.csv"'})


@router.get("/imports/template.xlsx")
def xlsx_template(user: LoggedIn):
    return Response(template_xlsx(), media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": 'attachment; filename="inventory-template.xlsx"'})


@router.post("/imports", status_code=201, dependencies=csrf)
def preview(db: Db, user: Planner, file: Annotated[UploadFile, File()], logical_key: Annotated[str, Form(max_length=120)]):
    return make_preview(db, user.id, logical_key, file.filename or "", file.file.read(FILE_MAX + 1))


@router.get("/imports/{import_id}")
def show_import(import_id: int, db: Db, user: LoggedIn):
    return import_detail(db, user, import_id)


@router.post("/imports/{import_id}/confirm", dependencies=csrf)
def confirm(import_id: int, db: Db, user: Planner):
    return confirm_import(db, user, import_id)


@router.post("/demo/generate", status_code=201, dependencies=csrf)
def demo(db: Db, user: Planner, seed: int = 42, count: int = Query(500, ge=1, le=5000)):
    return seed_inventory(db, user.id, seed, count)
