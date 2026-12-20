from fastapi import APIRouter, Depends

from app.services.auth import Db, LoggedIn, require_csrf
from app.services.exports import Export, export

router = APIRouter(prefix="/api", tags=["Выгрузки"], dependencies=[Depends(require_csrf)])


@router.post("/assets/export")
def registry(body: Export, db: Db, user: LoggedIn):
    return export(db, user.id, "registry", body.format, filters=body.filters)


@router.post("/assessments/{key}/export")
def rating(key: int, body: Export, db: Db, user: LoggedIn):
    return export(db, user.id, "rating", body.format, key=key)


@router.post("/runs/{key}/export")
def calendar(key: int, body: Export, db: Db, user: LoggedIn):
    return export(db, user.id, "plan", body.format, key=key)


@router.post("/runs/{key}/fact/export")
def fact(key: int, body: Export, db: Db, user: LoggedIn):
    return export(db, user.id, "fact", body.format, key=key)


@router.post("/comparisons/export")
def comparisons(left: int, right: int, body: Export, db: Db, user: LoggedIn):
    return export(db, user.id, "comparison", body.format, left=left, right=right)
