from secrets import token_urlsafe
from uuid import uuid4

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.sessions import SessionMiddleware

from app.api.errors import add_handlers
from app.api.administration import router as administration_router
from app.api.exports import router as export_router
from app.api.inventory import router as inventory_router
from app.api.planning import router as planning_router
from app.config import settings
from app.services.auth import SESSION_HOURS, router as auth_router
from app.services.imports import FILE_MAX
from app.web.presentation import ROOT, templates
from app.web.routes import router as web_router
from app.web.administration import router as web_administration_router

app = FastAPI(title="Планирование утилизации оборудования")
config = settings()
if config.app_env != "local" and len(config.secret_key) < 32:
    raise RuntimeError("Укажите отдельный SECRET_KEY длиной не менее 32 символов.")
app.add_middleware(SessionMiddleware, secret_key=config.secret_key or token_urlsafe(32),
                   same_site="lax", https_only=config.app_env != "local", max_age=SESSION_HOURS * 3600,
                   session_cookie="disposal_session")
add_handlers(app, templates)
app.include_router(auth_router)
app.include_router(inventory_router)
app.include_router(planning_router)
app.include_router(export_router)
app.include_router(administration_router)
app.mount("/static", StaticFiles(directory=ROOT / "static"), name="static")
app.include_router(web_router)
app.include_router(web_administration_router)


@app.middleware("http")
async def safety_headers(request: Request, call_next):
    request.state.request_id = uuid4().hex
    length = request.headers.get("content-length")
    if request.method in {"POST", "PUT", "PATCH"} and (
        (length is not None and (not length.isascii() or not length.isdecimal() or len(length) > 10 or int(length) > FILE_MAX + 65536))
        or request.headers.get("transfer-encoding")
    ):
        return JSONResponse({"detail": "Передайте запрос с известным размером не более 8 МиБ."}, status_code=413)
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "same-origin"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["X-Request-ID"] = request.state.request_id
    if request.url.path != "/health":
        response.headers["Cache-Control"] = "no-store"
    return response


@app.get("/health")
def health():
    return {"status": "ok"}


