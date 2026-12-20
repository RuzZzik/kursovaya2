import base64
import binascii
import json
import zlib
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

from cryptography.exceptions import InvalidTag
from sqlalchemy import select, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.config import settings
from app.db import Base, engine_for
from app.models import SourceVersion
from app.models.administration import BackupRecord
from app.models.planning import PlanRun
from app.services.common import MAINTENANCE_LOCK, audit, canonical, fail, lock, now, sha
from app.services.files import decrypt, encrypt, managed_path, source_dir, write_file
from app.services.imports import FILE_MAX
from app.services.planning import get_row

FORMAT = 1
MAX_BYTES = 128 * 1024 * 1024
EXCLUDED = {"backup_records", "web_sessions", "login_throttle"}
LATE_FOREIGN_KEYS = {"plan_scenarios": "parent_run_id", "plan_runs": "superseded_by"}


def backup_dir() -> Path:
    return settings().app_data_dir / "backups"


def table_order():
    return [table for table in Base.metadata.sorted_tables if table.name not in EXCLUDED]


@contextmanager
def maintenance():
    engine = engine_for(settings().database_url)
    with engine.connect() as connection:
        connection.execute(text("SET lock_timeout = '10s'"))
        connection.execute(text("SELECT pg_advisory_lock(:key)"), {"key": MAINTENANCE_LOCK})
        connection.commit()
        try:
            with Session(bind=connection) as db:
                db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ"))
                db.execute(text("SET LOCAL TIME ZONE 'UTC'"))
                yield db
        finally:
            connection.rollback()
            connection.execute(text("SELECT pg_advisory_unlock(:key)"), {"key": MAINTENANCE_LOCK})
            connection.execute(text("RESET lock_timeout"))
            connection.commit()


def schema_version(db: Session) -> str:
    return ",".join(db.scalars(text("SELECT version_num FROM alembic_version ORDER BY version_num")))


def quoted(db: Session, value: str) -> str:
    return db.bind.dialect.identifier_preparer.quote_identifier(value)


def snapshot_table(db: Session, table, remaining: int) -> tuple[list[str], int]:
    name = quoted(db, table.name)
    keys = ", ".join(quoted(db, column.name) for column in table.primary_key.columns)
    sql = text(f"SELECT to_jsonb(t)::text FROM {name} AS t ORDER BY {keys}")
    data = []
    with db.connection().execute(sql, execution_options={"stream_results": True}) as result:
        for value in result.scalars():
            remaining -= len(value.encode("utf-8")) + 8
            if remaining < 0:
                raise ValueError("Размер логического снимка превышает лимит.")
            data.append(value)
    return data, remaining


def sequence_names(db: Session, tables):
    sequences = {}
    for table in tables:
        for key in table.primary_key.columns:
            if key.autoincrement is False:
                continue
            sequence = db.scalar(text("SELECT pg_get_serial_sequence(:table, :column)"), {"table": table.name, "column": key.name})
            if sequence:
                sequences[f"{table.name}.{key.name}"] = sequence
    return sequences


def capture(db: Session) -> tuple[dict, dict, dict]:
    manifest = {"schema": schema_version(db), "tables": {}, "files": {}, "sequences": {}}
    if not manifest["schema"]:
        raise ValueError("В рабочей базе отсутствует версия миграций.")
    remaining = MAX_BYTES
    tables = table_order()
    row_data, file_data = {}, {}
    for table in tables:
        rows, remaining = snapshot_table(db, table, remaining)
        row_data[table.name] = rows
        manifest["tables"][table.name] = {"sha256": sha(canonical(rows)), "rows": len(rows),
                                         "depends_on": sorted({fk.column.table.name for fk in table.foreign_keys})}
    for key, name in sequence_names(db, tables).items():
        # Имя возвращено самим PostgreSQL как однозначный квалифицированный идентификатор.
        value, called = db.execute(text(f"SELECT last_value, is_called FROM {name}")).one()
        manifest["sequences"][key] = [value, called]
    for row in db.scalars(select(SourceVersion).where(SourceVersion.lifecycle_status != "deleted")):
        if not row.encrypted_ref:
            raise ValueError("У существующего источника нет файла.")
        path = managed_path(source_dir(), row.encrypted_ref)
        size = path.stat().st_size
        remaining -= (size * 4 + 2) // 3
        if size > FILE_MAX + 28 or remaining < 0:
            raise ValueError("Объём файлов превышает лимит логического снимка.")
        raw = path.read_bytes()
        digest = sha(raw)
        if digest != row.encrypted_sha256:
            raise ValueError("Исходный управляемый файл повреждён.")
        manifest["files"][row.encrypted_ref] = {"sha256": digest, "size": size}
        file_data[row.encrypted_ref] = base64.b64encode(raw).decode("ascii")
    return manifest, row_data, file_data


def decode_backup(row: BackupRecord) -> dict:
    file = managed_path(backup_dir(), row.file_ref)
    if file.stat().st_size > MAX_BYTES + 1024:
        raise ValueError("Размер архива превышает предел.")
    content = file.read_bytes()
    if sha(content) != row.sha256:
        raise ValueError("Не совпадает SHA-256 копии.")
    compressed = decrypt(settings().backup_encryption_key, content, f"disposal-backup-v1:{row.backup_key}".encode())
    inflater = zlib.decompressobj()
    raw = inflater.decompress(compressed, MAX_BYTES + 1)
    if len(raw) > MAX_BYTES or not inflater.eof or inflater.unused_data:
        raise ValueError("Нарушена структура сжатого архива.")
    document = json.loads(raw)
    if (document["format"] != FORMAT or document["id"] != row.backup_key or document["kind"] != row.kind
            or document["manifest"]["schema"] != row.schema_version):
        raise ValueError("Нарушена идентификация или версия архива.")
    return document


def effective(db: Session, leaf: BackupRecord) -> tuple[dict, dict, dict]:
    chain = []
    seen = set()
    row = leaf
    while row:
        if row.id in seen or len(chain) >= 100:
            raise ValueError("Некорректная или слишком длинная цепочка копий.")
        seen.add(row.id)
        document = decode_backup(row)
        parent = db.get(BackupRecord, row.parent_id) if row.parent_id else None
        if row.kind == "full":
            if parent or document["parent"] is not None:
                raise ValueError("У полной копии не должно быть родителя.")
        elif not parent or parent.id >= row.id or document["parent"] != parent.backup_key or parent.schema_version != row.schema_version:
            raise ValueError("Родитель инкрементальной копии отсутствует или несовместим.")
        chain.append(document)
        row = parent
    tables, files = {}, {}
    allowed_tables = {table.name for table in table_order()}
    for entry in reversed(chain):
        manifest = entry["manifest"]
        if set(manifest["tables"]) != allowed_tables:
            raise ValueError("Состав таблиц копии отличается от текущей схемы.")
        for name in set(entry["files"]) | set(entry["tombstones"]) | set(manifest["files"]):
            managed_path(source_dir(), name)
        for ref in entry["tombstones"]:
            if ref not in files:
                raise ValueError("Запись об удалении ссылается на отсутствующий файл.")
            del files[ref]
        tables.update(entry["tables"])
        files.update(entry["files"])
        if set(tables) != set(manifest["tables"]) or set(files) != set(manifest["files"]):
            raise ValueError("Эффективный состав цепочки не совпадает с манифестом.")
        for name, rows in tables.items():
            expected = manifest["tables"][name]
            if len(rows) != expected["rows"] or sha(canonical(rows)) != expected["sha256"]:
                raise ValueError(f"Контрольная сумма таблицы {name} не совпадает.")
        for ref, encoded in files.items():
            raw = base64.b64decode(encoded, validate=True)
            expected = manifest["files"][ref]
            if len(raw) != expected["size"] or len(raw) > FILE_MAX + 28 or sha(raw) != expected["sha256"]:
                raise ValueError("Контрольная сумма управляемого файла не совпадает.")
    return manifest, tables, files


def output(row: BackupRecord) -> dict:
    return {"id": row.id, "kind": row.kind, "parent_id": row.parent_id, "sha256": row.sha256,
            "schema": row.schema_version, "size_bytes": row.size_bytes, "status": row.status,
            "created_at": row.created_at.isoformat(), "verified": row.verified_at.isoformat() if row.verified_at else None,
            "restore_result": row.restore_result, "summary": row.summary}


def create_backup(actor_id: int, kind: str) -> dict:
    with maintenance() as db:
        parent = db.scalar(select(BackupRecord).order_by(BackupRecord.id.desc()).limit(1)) if kind == "incremental" else None
        if kind == "incremental" and not parent:
            fail(409, "Создайте первую полную копию.")
        previous = effective(db, parent)[0] if parent else {"tables": {}, "files": {}}
        manifest, tables, files = capture(db)
        if parent and manifest["schema"] != parent.schema_version:
            fail(409, "Миграции изменились. Требуется новая полная копия.")
        tables = {name: rows for name, rows in tables.items()
                  if manifest["tables"][name] != previous["tables"].get(name)}
        files = {name: raw for name, raw in files.items()
                 if manifest["files"][name] != previous["files"].get(name)}
        tombstones = sorted(previous["files"].keys() - manifest["files"].keys())
        key = uuid4().hex
        document = {"format": FORMAT, "id": key, "kind": kind, "parent": parent.backup_key if parent else None,
                    "manifest": manifest, "tables": tables, "files": files, "tombstones": tombstones}
        raw = canonical(document)
        if len(raw) > MAX_BYTES:
            fail(409, "Архив превышает лимит логического резервирования.")
        content = encrypt(settings().backup_encryption_key, zlib.compress(raw), f"disposal-backup-v1:{key}".encode())
        ref = write_file(backup_dir(), content)
        try:
            row = BackupRecord(backup_key=key, kind=kind, parent_id=parent.id if parent else None, file_ref=ref,
                               sha256=sha(content), size_bytes=len(content), schema_version=manifest["schema"], actor_id=actor_id,
                               summary={"tables": sorted(tables), "files": len(files), "deleted_files": len(tombstones)})
            db.add(row)
            db.flush()
            audit(db, actor_id, "backup", "backup", row.id, backup_kind=kind, updated_tables=len(tables))
            db.commit()
        except Exception:
            managed_path(backup_dir(), ref).unlink(missing_ok=True)
            raise
        return output(row)


def validate_business(db: Session):
    checks = [
        "SELECT count(*) FROM active_reservations r JOIN plan_items i ON i.id = r.plan_item_id "
        "WHERE i.asset_id <> r.asset_id OR i.run_id <> r.run_id OR i.contractor_id <> r.contractor_id "
        "OR i.status IN ('cancelled','deferred')",
        "SELECT count(*) FROM plan_items i JOIN asset_assessments a ON a.id = i.snapshot_id WHERE a.asset_id <> i.asset_id",
        "SELECT count(*) FROM plan_items i WHERE i.status = 'completed' AND NOT EXISTS "
        "(SELECT 1 FROM execution_events e WHERE e.plan_item_id = i.id AND e.transition = 'completed')",
    ]
    if any(db.scalar(text(check)) for check in checks):
        raise ValueError("Нарушены бизнес-связи восстановленных данных.")


def target_restore(dsn: str, directory: Path, manifest: dict, tables: dict, files: dict) -> dict:
    engine = engine_for(dsn)
    created = []
    with Session(engine) as db:
        lock(db, shared=False)
        db.execute(text("SET LOCAL TIME ZONE 'UTC'"))
        if schema_version(db) != manifest["schema"]:
            raise ValueError("Миграции целевой базы несовместимы с копией.")
        for table in Base.metadata.sorted_tables:
            if db.scalar(text(f"SELECT EXISTS (SELECT 1 FROM {quoted(db, table.name)})")):
                raise ValueError("Целевая база должна быть пустой после миграций.")
        if directory.exists():
            raise ValueError("Целевой каталог уже существует.")
        try:
            for table in table_order():
                name = quoted(db, table.name)
                rows = tables[table.name]
                if not rows:
                    continue
                delayed = LATE_FOREIGN_KEYS.get(table.name)
                argument = "CAST(:data AS jsonb)"
                if delayed:
                    argument += " - CAST(:delay AS text)"
                db.execute(text(f"INSERT INTO {name} SELECT * FROM jsonb_populate_record(NULL::{name}, {argument})"),
                           [{"data": value, "delay": delayed} if delayed else {"data": value} for value in rows])
            for table, field in LATE_FOREIGN_KEYS.items():
                updates = [{"value": row[field], "id": row["id"]} for row in map(json.loads, tables[table]) if row[field] is not None]
                if updates:
                    db.execute(text(f"UPDATE {quoted(db, table)} SET {quoted(db, field)} = :value WHERE id = :id"), updates)
            for table in table_order():
                rows, _ = snapshot_table(db, table, MAX_BYTES)
                expected = manifest["tables"][table.name]
                if len(rows) != expected["rows"] or sha(canonical(rows)) != expected["sha256"]:
                    raise ValueError(f"Содержимое восстановленной таблицы {table.name} не совпадает.")
            validate_business(db)
            db.execute(text("UPDATE plan_runs SET job_state = 'failed', solver_status = 'failed', finished_at = now(), "
                            "error = '[\"Задание прервано восстановлением. Запустите расчёт повторно.\"]'::jsonb "
                            "WHERE job_state IN ('queued','running')"))
            sequences = sequence_names(db, table_order())
            if set(sequences) != set(manifest["sequences"]):
                raise ValueError("Набор последовательностей целевой базы отличается от копии.")
            directory.mkdir(mode=0o700, parents=True, exist_ok=False)
            for ref, encoded in files.items():
                file = managed_path(directory, ref)
                with file.open("xb") as stream:
                    created.append(file)
                    stream.write(base64.b64decode(encoded, validate=True))
                if sha(file.read_bytes()) != manifest["files"][ref]["sha256"]:
                    raise ValueError("Контрольная сумма восстановленного файла не совпадает.")
            for key, (value, called) in manifest["sequences"].items():
                db.execute(text("SELECT setval(CAST(:name AS regclass), :value, :called)"),
                           {"name": sequences[key], "value": value, "called": called})
            db.commit()
        except Exception:
            for file in created:
                file.unlink(missing_ok=True)
            if directory.is_dir():
                directory.rmdir()
            raise
    return {"status": "ok", "verified_tables": len(tables), "verified_files": len(files),
            "rows": sum(row["rows"] for row in manifest["tables"].values()), "restored_at": now().isoformat(),
            "artifact_directory": directory.parent.name + "/" + directory.name}


def verify_backup(db: Session, key: int, actor_id: int, restore: bool = False) -> dict:
    lock(db)
    row = get_row(db, BackupRecord, key, "Архив", locked=True)
    try:
        if schema_version(db) != row.schema_version:
            raise ValueError("Копия создана для несовместимой версии миграции.")
        manifest, tables, files = effective(db, row)
        row.verified_at = now()
        row.status = "ok"
        if restore:
            config = settings()
            target = config.restore_database_url
            source = make_url(config.database_url)
            if not target or not make_url(target).database or make_url(target).database == source.database:
                raise ValueError("Укажите отдельную пустую RESTORE_DATABASE_URL.")
            directory = config.app_data_dir / "restores" / (row.backup_key + "-" + uuid4().hex[:8]) / "sources"
            row.restore_result = target_restore(target, directory, manifest, tables, files)
    except (ValueError, KeyError, TypeError, OSError, InvalidTag, zlib.error, binascii.Error, SQLAlchemyError) as error:
        detail = str(error) if isinstance(error, ValueError) and not isinstance(error, (json.JSONDecodeError, UnicodeError)) else (
            "Проверьте ключ, целостность архива, схему и доступность целевой базы.")
        if restore:
            row.restore_result = {"status": "failed", "error": detail}
        else:
            row.status = "failed"
            row.verified_at = None
        audit(db, actor_id, "restore" if restore else "verify", "backup", row.id, result="failed")
        db.commit()
        fail(409, detail)
    audit(db, actor_id, "restore" if restore else "verify", "backup", row.id)
    db.commit()
    return output(row)
