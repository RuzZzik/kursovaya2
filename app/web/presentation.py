from decimal import Decimal
from pathlib import Path

from fastapi import Request
from fastapi.templating import Jinja2Templates

from app.services.auth import csrf_token
from app.services.common import local_date

ROOT = Path(__file__).resolve().parents[1]
templates = Jinja2Templates(directory=ROOT / "templates")
LABELS = {
    "planner": "Планировщик", "approver": "Руководитель", "admin": "Администратор",
    "milp": "Оптимизация", "greedy": "Жадный метод", "optimal": "Оптимум", "feasible_not_proven": "Допустимый план",
    "infeasible": "Невыполнимо", "no_solution": "Решение не найдено", "failed": "Ошибка", "queued": "В очереди",
    "running": "Вычисляется", "finished": "Завершён", "draft": "Черновик", "calculated": "Рассчитан",
    "submitted": "На согласовании", "approved": "Утверждён", "returned": "Возвращён", "in_execution": "Исполняется",
    "completed": "Завершён", "cancelled": "Отменён", "planned": "Запланировано", "prepared": "Подготовлено",
    "handed_over": "Передано", "completion_pending": "Ожидает подтверждения", "deferred": "Отложено",
    "in_service": "В эксплуатации", "idle": "Простаивает", "stored": "На хранении", "retired": "Выведено",
    "disposed": "Утилизация подтверждена", "working": "Исправно", "repairable": "Ремонтопригодно",
    "unrepairable": "Неработоспособно", "unknown": "Не указано", "pending": "Ожидает подготовки",
    "confirmed": "Подтверждён", "blocked": "Заблокирован", "not_required": "Без носителя", "active": "Действует",
    "archived": "В архиве", "deleted": "Удалено", "preview": "Готов к подтверждению", "rejected": "Отклонён",
    "duplicate": "Повтор", "age": "Возраст", "condition": "Состояние", "energy": "Энергия", "maintenance": "Обслуживание",
    "approve": "Утверждение", "return": "Возврат", "submit": "Подача", "cancel": "Отмена", "superseded": "Замена версией",
    "total_budget": "Общий бюджет", "budget": "Бюджет месяца", "units": "Месячный объём",
    "mass": "Месячная масса", "department": "Подразделение", "contractor_units": "Ёмкость исполнителя",
    "contractor_mass": "Масса исполнителя", "full": "Полная", "incremental": "Инкрементальная",
    "ok": "Выполнено", "restore": "Восстановление", "verify": "Проверка", "archive": "Архивирование", "delete": "Удаление",
    "applied": "Применено", "asset": "Оборудование", "source": "Источник",
}


def number(value, digits=1):
    if value is None:
        return "—"
    display = f"{Decimal(str(value)):,.{digits}f}".replace(",", " ").replace(".", ",")
    return display


def label(value):
    return LABELS.get(value, value) if value is not None else "Не указано"


def tone(value):
    if value in {"approved", "completed", "confirmed", "optimal", "working", "ok", "applied"}:
        return "good"
    if value in {"failed", "infeasible", "blocked", "cancelled", "rejected", "unrepairable"}:
        return "bad"
    if value in {"submitted", "pending", "completion_pending", "preview", "returned", "deferred", "repairable"}:
        return "warn"
    return "blue"


templates.env.filters.update(num=number, label=label, tone=tone)
templates.env.globals.update(today=lambda: local_date().isoformat())


def page(request: Request, name: str, user=None, **context):
    return templates.TemplateResponse(request, name, {"user": user, "csrf": csrf_token(request), **context})
