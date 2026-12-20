import hashlib
import json
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.models import Audit
from app.config import settings

MAINTENANCE_LOCK = 839190210377
PLANNING_LOCK = 839190210378
ADMIN_LOCK = 839190210379
IMPORT_LOCK = 839190210380


def now() -> datetime:
    return datetime.now(timezone.utc)


def local_date():
    return now().astimezone(ZoneInfo(settings().default_timezone)).date()


def fail(status: int, message: str):
    raise HTTPException(status, message)


def lock(db: Session, key: int = MAINTENANCE_LOCK, shared: bool = True):
    sql = "SELECT pg_advisory_xact_lock_shared(:key)" if shared else "SELECT pg_advisory_xact_lock(:key)"
    db.execute(text(sql), {"key": key})


def canonical(value) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def audit(db: Session, actor_id: int | None, action: str, kind: str, entity, *, result="ok", **details):
    db.add(Audit(actor_id=actor_id, action=action, entity_type=kind, entity_id=str(entity),
                 details=details, result=result, request_id=db.info.get("request_id")))
