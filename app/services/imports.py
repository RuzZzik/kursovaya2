import csv
import io
import re
from datetime import date, datetime
from pathlib import Path
from zipfile import BadZipFile, ZipFile

from cryptography.exceptions import InvalidTag
from openpyxl import Workbook, load_workbook
from openpyxl.utils.exceptions import InvalidFileException
from pydantic import ValidationError
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.config import settings
from app.models import AssetRow, Category, Department, ImportErrorRow, ImportRun, Location, SourceDataset, SourceVersion, User
from app.services.common import IMPORT_LOCK, PLANNING_LOCK, audit, fail, lock, now, sha
from app.services.domain import AssetData
from app.services.files import decrypt, encrypt, managed_path, source_dir, write_file
from app.services.generator import DEFAULT_DATE, GENERATOR_VERSION, dataset_hash, generate
from app.services.inventory import add_asset, fingerprint, seed_catalogs, values

FILE_MAX = 8 * 1024 * 1024
ROW_MAX = 5000
COLUMNS = tuple(AssetData.model_fields)
REQUIRED = {key for key, field in AssetData.model_fields.items() if field.is_required()}
KEY = re.compile(r"[\w.-]{1,120}\Z")
FILE_TYPES = {".csv", ".xlsx"}
DATE_COLUMNS = {key for key in COLUMNS if key.endswith("_date")}
ISO_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}\Z")


def safe_name(name: str) -> str:
    if name in {"", ".", ".."} or any(char in name for char in "/\\:") or any(ord(char) < 32 for char in name):
        fail(422, "Укажите имя файла без пути.")
    if len(name) > 200 or Path(name).suffix.lower() not in FILE_TYPES:
        fail(422, "Поддерживаются только файлы CSV и XLSX.")
    return name


def short_validation(exc: ValidationError) -> str:
    messages = []
    for entry in exc.errors(include_url=False, include_input=False):
        loc = ".".join(map(str, entry["loc"])) or "запись"
        message = entry["msg"].removeprefix("Value error, ") if entry["type"] == "value_error" else "проверьте значение и формат"
        messages.append(f"{loc}: {message}")
    return "; ".join(messages)[:1500]


def rows_from_bytes(content: bytes, suffix: str):
    if suffix == ".csv":
        yield from ((row, False) for row in csv.reader(io.StringIO(content.decode("utf-8-sig"), newline=""), strict=True))
        return
    with ZipFile(io.BytesIO(content)) as archive:
        members = archive.infolist()
        if len(members) > 1000 or sum(member.file_size for member in members) > 64 * 1024 * 1024:
            raise ValueError("Развёрнутый XLSX превышает допустимый размер.")
        if any("vbaProject" in member.filename or member.filename.startswith("xl/externalLinks/") for member in members):
            raise ValueError("Запрещены макросы и внешние ссылки.")
    workbook = load_workbook(io.BytesIO(content), read_only=True, data_only=False, keep_links=False)
    try:
        if len(workbook.worksheets) != 1:
            raise ValueError("В шаблоне должен быть ровно один лист.")
        sheet = workbook.active
        if sheet.max_column and sheet.max_column > len(COLUMNS) or sheet.max_row and sheet.max_row > ROW_MAX + 1:
            raise ValueError("В XLSX превышен лимит строк или столбцов.")
        # Неправильно объявленный диапазон не должен скрывать данные.
        sheet.reset_dimensions()
        for row in sheet.iter_rows():
            yield [cell.value.date() if isinstance(cell.value, datetime) else cell.value for cell in row], any(cell.data_type == "f" for cell in row)
    finally:
        workbook.close()


def parse(content: bytes, suffix: str) -> tuple[list[tuple[int, AssetData]], list[tuple[int, str]]]:
    parsed, errors = [], []
    iterator = rows_from_bytes(content, suffix)
    try:
        header, formula = next(iterator, ([], False))
        columns = [str(field).strip() for field in header]
        if formula or len(columns) != len(set(columns)) or set(columns) - set(COLUMNS) or REQUIRED - set(columns):
            return [], [(1, "Некорректные колонки. Скачайте шаблон и проверьте обязательные заголовки.")]
        for index, (raw, formula) in enumerate(iterator, 2):
            if index > ROW_MAX + 1:
                return [], [(index, "Допускается не более 5000 строк.")]
            if not any(value is not None and value != "" for value in raw):
                continue
            if formula or any(isinstance(value, str) and value.lstrip().startswith("=") for value in raw):
                errors.append((index, "Формулы в исходнике запрещены."))
                continue
            if suffix == ".xlsx" and len(raw) < len(columns):
                raw += [None] * (len(columns) - len(raw))
            if len(raw) != len(columns):
                errors.append((index, "Число значений не совпадает с заголовком."))
                continue
            try:
                fields = {key: value for key, value in zip(columns, raw) if value is not None and value != ""}
                wrong = [key for key in DATE_COLUMNS & fields.keys() if not isinstance(fields[key], date)
                         and not ISO_DATE.fullmatch(str(fields[key]))]
                if wrong:
                    errors.append((index, "Требуется дата ГГГГ-ММ-ДД: " + ", ".join(sorted(wrong))))
                    continue
                parsed.append((index, AssetData.model_validate(fields)))
            except ValidationError as exc:
                errors.append((index, short_validation(exc)))
    except (UnicodeError, ValueError, csv.Error, BadZipFile, InvalidFileException, OSError, KeyError, SyntaxError):
        return [], [(1, "Файл не читается. Проверьте кодировку UTF-8, формат XLSX и ограничения размера.")]
    finally:
        iterator.close()
    if not parsed and not errors:
        errors.append((2, "Отсутствуют строки оборудования."))
    return parsed, errors


def database_errors(db: Session, rows: list[tuple[int, AssetData]]) -> list[tuple[int, str]]:
    errors = []
    seen = set()
    dictionaries = [set(db.scalars(select(model.code))) for model in (Category, Department, Location)]
    old_rows = {row.inventory_number: row for row in db.scalars(
        select(AssetRow).where(AssetRow.inventory_number.in_([data.inventory_number for _, data in rows]))
    )}
    for index, data in rows:
        number = data.inventory_number
        if number in seen:
            errors.append((index, "Повтор инвентарного номера внутри файла."))
        seen.add(number)
        if old := old_rows.get(number):
            if old.row_fingerprint == fingerprint(data):
                errors.append((index, "Совпадает с существующей строкой по SHA-256."))
            else:
                previous = values(old).model_dump()
                changed = [key for key, value in data.model_dump().items() if previous[key] != value]
                errors.append((index, f"Номер уже существует. Различия: {', '.join(changed)}. Для изменения откройте карточку."))
        for key, dictionary in zip(("category", "department", "location"), dictionaries):
            if getattr(data, key) not in dictionary:
                errors.append((index, f"Не найдено значение справочника «{key}»."))
        if data.status in {"handed_over", "disposed"}:
            errors.append((index, "Передача и завершение регистрируются в согласованном плане."))
    return errors


def source_output(source: SourceVersion) -> dict:
    return {"id": source.id, "dataset_id": source.dataset_id, "version": source.version_no, "owner_id": source.owner_id,
            "name": source.original_name, "type": source.file_type, "bytes": source.size_bytes, "sha256": source.sha256,
            "cipher_sha256": source.encrypted_sha256, "status": source.lifecycle_status, "details": source.details,
            **{name: value.isoformat() if (value := getattr(source, name)) else None for name in
               ("original_created_at", "original_modified_at", "original_accessed_at", "imported_at", "last_accessed_at", "archived_at")}}


def get_import(db: Session, actor_id: int, role: str, import_id: int, for_update=False) -> ImportRun:
    query = select(ImportRun).where(ImportRun.id == import_id)
    row = db.scalar(query.with_for_update() if for_update else query)
    if not row or (role == "planner" and row.actor_id != actor_id):
        fail(404, "Импорт не найден.")
    return row


def detail(db: Session, row: ImportRun) -> dict:
    source = db.get(SourceVersion, row.source_version_id)
    return {
        "id": row.id, "source": source_output(source), "status": row.status, "count": row.count,
        "errors": [{"row": item.row_number, "message": item.message} for item in db.scalars(
            select(ImportErrorRow).where(ImportErrorRow.run_id == row.id).order_by(ImportErrorRow.row_number, ImportErrorRow.id)
        )],
    }


def import_detail(db: Session, user: User, import_id: int) -> dict:
    return detail(db, get_import(db, user.id, user.role, import_id))


def make_preview(db: Session, actor_id: int, logical_key: str, filename: str, content: bytes,
                 metadata: dict | None = None, original_dates: dict | None = None) -> dict:
    filename = safe_name(filename)
    if not KEY.fullmatch(logical_key) or logical_key in {".", ".."}:
        fail(422, "Ключ набора должен содержать только буквы, цифры и знаки . _ -.")
    if not content or len(content) > FILE_MAX:
        fail(413, "Загрузите непустой файл размером до 8 МиБ.")
    lock(db)
    lock(db, IMPORT_LOCK, shared=False)
    digest = sha(content)
    source = db.scalar(select(SourceVersion).where(SourceVersion.sha256 == digest))
    ref = None
    if source:
        run = ImportRun(actor_id=actor_id, source_version_id=source.id, status="duplicate", count=0)
        errors = [(1, "Такой файл уже зарегистрирован по SHA-256.")]
    else:
        suffix = Path(filename).suffix.lower()
        parsed, errors = parse(content, suffix)
        errors.extend(database_errors(db, parsed))
        dataset = db.scalar(select(SourceDataset).where(SourceDataset.logical_key == logical_key))
        if dataset and dataset.owner_id != actor_id:
            fail(403, "Этот логический источник принадлежит другому пользователю.")
        if dataset is None:
            dataset = SourceDataset(logical_key=logical_key, owner_id=actor_id)
            db.add(dataset)
            db.flush()
        version = db.scalar(select(func.max(SourceVersion.version_no)).where(SourceVersion.dataset_id == dataset.id)) or 0
        try:
            ciphertext = encrypt(settings().file_encryption_key, content, digest.encode())
            ref = write_file(source_dir(), ciphertext)
        except (ValueError, OSError):
            fail(503, "Хранилище исходников недоступно. Проверьте ключ и каталог.")
        source = SourceVersion(
            dataset_id=dataset.id, version_no=version + 1, owner_id=actor_id, original_name=filename, file_type=suffix[1:],
            sha256=digest, encrypted_sha256=sha(ciphertext), encrypted_ref=ref, size_bytes=len(content),
            details=(metadata or {}) | {"rows_validated": len(parsed), "error_count": len(errors),
                         "timestamps": "Даты ОС недоступны для загрузок из браузера и генерации." if not original_dates else "Получены из управляемого каталога."},
            **(original_dates or {}),
        )
        db.add(source)
        try:
            db.flush()
        except Exception:
            managed_path(source_dir(), ref).unlink(missing_ok=True)
            raise
        run = ImportRun(actor_id=actor_id, source_version_id=source.id, status="rejected" if errors else "preview", count=len(parsed))
    try:
        db.add(run)
        db.flush()
        db.add_all(ImportErrorRow(run_id=run.id, row_number=row, message=message) for row, message in errors)
        audit(db, actor_id, "import_preview", "import", run.id, status=run.status, error_count=len(errors))
        db.commit()
    except Exception:
        if ref:
            managed_path(source_dir(), ref).unlink(missing_ok=True)
        raise
    return detail(db, run)


def raw_source(source: SourceVersion) -> bytes:
    if not source.encrypted_ref or source.lifecycle_status == "deleted":
        fail(404, "Управляемый файл отсутствует.")
    try:
        path = managed_path(source_dir(), source.encrypted_ref)
        if path.stat().st_size > FILE_MAX + 28:
            raise ValueError("Файл слишком большой.")
        ciphertext = path.read_bytes()
        if sha(ciphertext) != source.encrypted_sha256:
            raise ValueError("Ошибка SHA-256.")
        data = decrypt(settings().file_encryption_key, ciphertext, source.sha256.encode())
        if len(data) != source.size_bytes or sha(data) != source.sha256:
            raise ValueError("Не совпадает контрольная сумма исходника.")
        return data
    except (ValueError, OSError, InvalidTag):
        fail(409, "Не удалось проверить целостность исходного файла.")


def confirm_import(db: Session, user: User, import_id: int) -> dict:
    lock(db)
    lock(db, PLANNING_LOCK, shared=False)
    lock(db, IMPORT_LOCK, shared=False)
    run = get_import(db, user.id, user.role, import_id, for_update=True)
    if run.status == "confirmed":
        return detail(db, run)
    if run.status != "preview":
        fail(409, "Импорт содержит ошибки или повторяет существующий файл.")
    source = db.get(SourceVersion, run.source_version_id)
    if source.lifecycle_status != "active":
        fail(409, "Для подтверждения нужен действующий исходник.")
    rows, errors = parse(raw_source(source), "." + source.file_type)
    errors.extend(database_errors(db, rows))
    if errors:
        run.status = "rejected"
        db.add_all(ImportErrorRow(run_id=run.id, row_number=row, message=message) for row, message in errors)
        audit(db, user.id, "import_confirm", "import", run.id, result="conflict", error_count=len(errors))
        db.commit()
        return detail(db, run)
    for _, data in rows:
        add_asset(db, data, user.id, source.id, prevalidated=True)
    run.status = "confirmed"
    run.confirmed_at = source.last_accessed_at = now()
    audit(db, user.id, "import_confirm", "import", run.id, count=len(rows))
    db.commit()
    return detail(db, run)


def csv_bytes(items: list[dict], columns: tuple[str, ...] = COLUMNS) -> bytes:
    stream = io.StringIO(newline="")
    writer = csv.DictWriter(stream, fieldnames=columns, extrasaction="ignore")
    writer.writeheader()
    writer.writerows(items)
    return stream.getvalue().encode("utf-8-sig")


def template_csv() -> bytes:
    example = generate(count=1)[0].model_dump(mode="json", include=set(COLUMNS))
    return csv_bytes([example])


def template_xlsx() -> bytes:
    sheet_book = Workbook()
    sheet = sheet_book.active
    sheet.title = "Оборудование"
    example = generate(count=1)[0].model_dump(mode="json", include=set(COLUMNS))
    sheet.append(list(COLUMNS))
    sheet.append([example[key] for key in COLUMNS])
    sheet.freeze_panes = "A2"
    stream = io.BytesIO()
    sheet_book.save(stream)
    return stream.getvalue()


def seed_inventory(db: Session, actor_id: int, seed: int, count: int) -> dict:
    seed_catalogs(db)
    assets = generate(seed, DEFAULT_DATE, count)
    content = csv_bytes([asset.model_dump(mode="json", include=set(COLUMNS)) for asset in assets])
    preview = make_preview(db, actor_id, f"demo-{seed}", f"demo-{seed}.csv", content, {
        "source": "учебное моделирование", "seed": seed, "as_of": DEFAULT_DATE.isoformat(),
        "generator_version": GENERATOR_VERSION, "dataset_sha256": dataset_hash(assets),
    })
    if preview["status"] == "preview":
        return confirm_import(db, db.get(User, actor_id), preview["id"])
    return preview
