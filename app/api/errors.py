from fastapi import Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import ValidationError
from sqlalchemy.exc import DBAPIError, IntegrityError
from starlette.exceptions import HTTPException

from app.services.imports import short_validation

STATUS_LABELS = {
    400: "Некорректный запрос", 401: "Требуется вход", 403: "Доступ ограничен",
    404: "Страница не найдена", 409: "Конфликт данных", 413: "Файл слишком большой",
    422: "Проверьте введённые данные", 429: "Слишком много попыток", 500: "Ошибка приложения",
    503: "Служба недоступна",
}


def add_handlers(app, templates):
    def respond(request, code, message):
        if request.url.path.startswith(("/api/", "/auth/")) or "application/json" in request.headers.get("accept", ""):
            return JSONResponse({"detail": message}, status_code=code)
        return templates.TemplateResponse(request, "error.html", {"code": code, "title": STATUS_LABELS.get(code, "Ошибка"),
                                                                   "message": message}, status_code=code)

    @app.exception_handler(HTTPException)
    async def http_error(request: Request, exc: HTTPException):
        message = exc.detail if isinstance(exc.detail, str) and exc.detail not in {"Not Found", "Method Not Allowed"} else (
            "Ресурс не найден." if exc.status_code == 404 else "Проверьте способ обращения к ресурсу.")
        return respond(request, exc.status_code, message)

    @app.exception_handler(RequestValidationError)
    @app.exception_handler(ValidationError)
    async def validation(request: Request, exc):
        if isinstance(exc, RequestValidationError):
            fields = ", ".join(".".join(map(str, item["loc"][1:])) or "запрос" for item in exc.errors())
            message = f"Проверьте обязательные поля и формат значений: {fields}."
        else:
            message = short_validation(exc)
        return respond(request, 422, message)

    @app.exception_handler(DBAPIError)
    async def database(request: Request, exc):
        if isinstance(exc, IntegrityError):
            return respond(request, 409, "Изменение нарушает целостность данных. Проверьте существующие записи и связи.")
        return respond(request, 503, "Не удалось выполнить операцию PostgreSQL. Проверьте подключение и актуальность миграций.")

    @app.exception_handler(Exception)
    async def internal(request: Request, exc):
        return respond(request, 500, "Операция завершилась ошибкой. Повторите запрос или обратитесь к администратору.")
