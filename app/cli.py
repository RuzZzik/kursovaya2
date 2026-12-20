import argparse
from datetime import date, datetime, timezone
from getpass import getpass
from pathlib import Path
from secrets import token_urlsafe

from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import settings
from app.db import engine_for
from app.models import User
from app.services.auth import Registration, create_user
from app.services.common import audit
from app.services.contractors import seed_demo_contractors
from app.services.experiments import run_experiments
from app.services.imports import FILE_MAX, confirm_import, make_preview, safe_name, seed_inventory, short_validation
from app.services.inventory import seed_catalogs


def create_admin():
    username = input("Имя администратора: ").strip()
    email = input("Учебный адрес электронной почты: ").strip()
    password = getpass("Пароль (не менее 10 символов): ")
    if not password or password != getpass("Повторите пароль: "):
        raise ValueError("Пароли не совпадают.")
    data = Registration(username=username, email=email, password=password)
    with Session(engine_for(settings().database_url)) as db:
        user = create_user(db, data, "admin")
        seed_catalogs(db)
        audit(db, user.id, "create_admin", "user", user.id)
        db.commit()
        print(f"Создан администратор {user.username}.")


def seed_demo(seed: int, count: int):
    with Session(engine_for(settings().database_url)) as db:
        created = []
        accounts = {}
        for role in ("planner", "approver", "admin"):
            username = f"demo_{role}"
            user = db.scalar(select(User).where(User.username == username))
            if not user:
                password = token_urlsafe(18)
                user = create_user(db, Registration(username=username, email=f"{username}@demo.invalid", password=password), role)
                audit(db, user.id, "seed_account", "user", user.id, role=role)
                created.append((username, password))
            if user.role != role or not user.is_active:
                raise ValueError(f"Имя {username} занято неподходящим аккаунтом.")
            accounts[role] = user
        db.commit()
        for username, password in created:
            print(f"{username}: {password}")
        report = seed_inventory(db, accounts["planner"].id, seed, count)
        seed_demo_contractors(db, accounts["admin"].id)
        db.commit()
        print(f"Импорт {report['id']}: {report['status']}, записей {report['count']}.")
        if report["status"] == "rejected":
            raise ValueError("Данные не изменены. Проверьте конфликты в отчёте импорта.")


def import_local(filename, logical_key, username, confirmed):
    filename = safe_name(filename)
    directory = (settings().app_data_dir / "incoming").resolve()
    file = directory / filename
    if not file.is_file() or file.is_symlink() or file.resolve().parent != directory:
        raise ValueError("Файл должен находиться в управляемом каталоге incoming.")
    stat = file.stat()
    stamp = lambda value: datetime.fromtimestamp(value, tz=timezone.utc)
    dates = {"original_created_at": stamp(stat.st_birthtime) if hasattr(stat, "st_birthtime") else None,
             "original_modified_at": stamp(stat.st_mtime), "original_accessed_at": stamp(stat.st_atime)}
    with file.open("rb") as stream:
        content = stream.read(FILE_MAX + 1)
    with Session(engine_for(settings().database_url)) as db:
        user = db.scalar(select(User).where(User.username == username.lower(), User.role == "planner", User.is_active.is_(True)))
        if not user:
            raise ValueError("Требуется активный аккаунт планировщика.")
        result = make_preview(db, user.id, logical_key, filename, content, original_dates=dates)
        if confirmed and result["status"] == "preview":
            result = confirm_import(db, user, result["id"])
        print(f"Импорт {result['id']}: {result['status']}, записей {result['count']}.")
        for error in result["errors"][:20]:
            print(f"Строка {error['row']}: {error['message']}")


def main():
    parser = argparse.ArgumentParser(description="Система планирования утилизации")
    commands = parser.add_subparsers(dest="command", required=True)
    experiment = commands.add_parser("experiment", help="Запустить воспроизводимый учебный эксперимент")
    experiment.add_argument("--seed", type=int, default=42)
    experiment.add_argument("--as-of", type=date.fromisoformat, default=date(2026, 1, 1))
    experiment.add_argument("--count", type=int, default=500)
    experiment.add_argument("--output", type=Path, default=Path("var/experiment"))
    commands.add_parser("create-admin", help="Интерактивно создать администратора")
    commands.add_parser("worker", help="Запустить отдельный обработчик очереди Redis")
    commands.add_parser("retention", help="Архивировать данные по правилам хранения")
    demo = commands.add_parser("seed-demo", help="Создать учебные записи и аккаунты")
    demo.add_argument("--seed", type=int, default=42)
    demo.add_argument("--count", type=int, default=500)
    incoming = commands.add_parser("import-local", help="Проверить файл из управляемого каталога incoming")
    incoming.add_argument("filename")
    incoming.add_argument("--key", required=True)
    incoming.add_argument("--planner", required=True)
    incoming.add_argument("--confirm", action="store_true")
    args = parser.parse_args()
    try:
        if args.command == "experiment":
            report = run_experiments(args.output, args.seed, args.as_of, args.count)
            print(f"Расчёт завершён. SHA-256 набора: {report['dataset_sha256']}. Файлы: {args.output}")
        elif args.command == "create-admin":
            create_admin()
        elif args.command == "worker":
            from app.tasks.queue import work
            work()
        elif args.command == "retention":
            from app.services.common import now
            from app.services.lifecycle import retention
            with Session(engine_for(settings().database_url)) as db:
                report = retention(db, now())
            print(f"Архивировано записей: {report['archived']}.")
        elif args.command == "seed-demo":
            seed_demo(args.seed, args.count)
        elif args.command == "import-local":
            import_local(args.filename, args.key, args.planner, args.confirm)
    except ValidationError as exc:
        parser.exit(2, short_validation(exc) + "\n")
    except HTTPException as exc:
        parser.exit(2, str(exc.detail) + "\n")
    except ValueError as exc:
        parser.exit(2, str(exc) + "\n")


if __name__ == "__main__":
    main()
