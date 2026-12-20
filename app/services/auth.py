from datetime import timedelta
from secrets import compare_digest, token_urlsafe
from typing import Annotated

from argon2 import PasswordHasher
from argon2.exceptions import VerificationError
from fastapi import APIRouter, Depends, Request
from pydantic import Field
from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.db import session
from app.models import LoginThrottle, User, WebSession
from app.services.common import ADMIN_LOCK, audit, fail, lock, now, sha
from app.services.domain import Schema

router = APIRouter(prefix="/auth", tags=["Доступ"])
Db = Annotated[Session, Depends(session)]
hasher = PasswordHasher()
missing_hash = hasher.hash(token_urlsafe())
SESSION_HOURS = 12


class Login(Schema):
    username: str = Field(min_length=1, max_length=50)
    password: str = Field(min_length=1, max_length=256)


class Registration(Login):
    username: str = Field(min_length=3, max_length=50, pattern=r"^[a-zA-Z0-9_.-]+$")
    password: str = Field(min_length=10, max_length=256)
    email: str = Field(max_length=254, pattern=r"^[^\s@]+@[^\s@]+\.[^\s@]+$")


def csrf_token(request: Request) -> str:
    if "csrf" not in request.session:
        request.session["csrf"] = token_urlsafe(32)
    return request.session["csrf"]


async def require_csrf(request: Request):
    given = request.headers.get("x-csrf-token", "")
    if not given and request.headers.get("content-type", "").startswith(("application/x-www-form-urlencoded", "multipart/form-data")):
        given = str((await request.form()).get("csrf", ""))
    expected = request.session.get("csrf")
    if not expected or not given.isascii() or not compare_digest(expected, given):
        fail(403, "Токен защиты формы отсутствует или устарел. Обновите страницу.")


def current_user(request: Request, db: Db) -> User:
    token = request.session.get("sid")
    if not token:
        fail(401, "Войдите в систему.")
    user = db.scalar(select(User).join(WebSession).where(
        WebSession.token_hash == sha(token.encode()), WebSession.expires_at > now(), User.is_active.is_(True)
    ))
    if not user:
        request.session.clear()
        fail(401, "Сеанс завершён. Войдите снова.")
    return user


LoggedIn = Annotated[User, Depends(current_user)]


def allow(*roles: str):
    def authorized(user: LoggedIn):
        if user.role not in roles:
            fail(403, "У вашей роли нет прав на это действие.")
        return user
    return authorized


Planner = Annotated[User, Depends(allow("planner"))]
Approver = Annotated[User, Depends(allow("approver"))]
Admin = Annotated[User, Depends(allow("admin"))]


def public_user(user: User) -> dict:
    return {"id": user.id, "username": user.username, "role": user.role, "is_active": user.is_active}


def create_user(db: Session, data: Registration, role: str = "planner") -> User:
    lock(db)
    lock(db, ADMIN_LOCK, shared=False)
    username, email = data.username.lower(), data.email.lower()
    if db.scalar(select(User.id).where((User.username == username) | (User.email == email))):
        fail(409, "Имя пользователя или почта уже заняты.")
    user = User(username=username, email=email, password_hash=hasher.hash(data.password), role=role, is_active=True)
    db.add(user)
    db.flush()
    return user


def authenticate(request: Request, db: Session, data: Login) -> User:
    lock(db)
    username = data.username.lower()
    client = request.client.host if request.client else "local"
    expires_at = now() + timedelta(minutes=10)
    db.execute(delete(LoginThrottle).where(LoginThrottle.expires_at < now()))
    keys = sorted((sha(f"user:{username}".encode()), sha(f"client:{client}".encode())))
    for key in keys:
        db.execute(insert(LoginThrottle).values(key=key, attempts=0, expires_at=expires_at).on_conflict_do_nothing())
    counters = list(db.scalars(select(LoginThrottle).where(LoginThrottle.key.in_(keys)).order_by(LoginThrottle.key).with_for_update()))
    if any(row.attempts >= (30 if row.key == sha(f"client:{client}".encode()) else 8) for row in counters):
        db.rollback()
        fail(429, "Слишком много попыток. Повторите вход через несколько минут.")
    user = db.scalar(select(User).where(User.username == username))
    try:
        valid = hasher.verify(user.password_hash if user else missing_hash, data.password)
    except VerificationError:
        valid = False
    if not user or not user.is_active or not valid:
        for row in counters:
            row.attempts += 1
        audit(db, None, "login", "user", "", result="denied")
        db.commit()
        fail(401, "Неверные данные для входа или аккаунт заблокирован.")
    for row in counters:
        if row.key == sha(f"user:{username}".encode()):
            db.delete(row)
    db.execute(delete(WebSession).where(WebSession.expires_at < now()))
    if old_token := request.session.get("sid"):
        db.execute(delete(WebSession).where(WebSession.token_hash == sha(old_token.encode())))
    token = token_urlsafe(32)
    db.add(WebSession(token_hash=sha(token.encode()), user_id=user.id, expires_at=now() + timedelta(hours=SESSION_HOURS)))
    request.session.clear()
    request.session.update(sid=token, csrf=token_urlsafe(32))
    audit(db, user.id, "login", "user", user.id)
    db.commit()
    return user


def end_session(request: Request, db: Session):
    lock(db)
    if token := request.session.get("sid"):
        db.execute(delete(WebSession).where(WebSession.token_hash == sha(token.encode())))
    db.commit()
    request.session.clear()


@router.get("/session")
def session_state(request: Request):
    return {"csrf": csrf_token(request)}


@router.post("/register", status_code=201, dependencies=[Depends(require_csrf)])
def register(data: Registration, db: Db):
    user = create_user(db, data)
    audit(db, user.id, "register", "user", user.id, role=user.role)
    db.commit()
    return public_user(user)


@router.post("/login", dependencies=[Depends(require_csrf)])
def login(data: Login, request: Request, db: Db):
    return {**public_user(authenticate(request, db, data)), "csrf": csrf_token(request)}


@router.post("/logout", dependencies=[Depends(require_csrf)])
def logout(request: Request, db: Db):
    end_session(request, db)
    return {"status": "ok"}
