import base64
import os
import re
from pathlib import Path
from uuid import uuid4

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from app.config import settings

NAME = re.compile(r"[a-f0-9]{32}\.enc\Z")


def managed_path(directory: Path, ref: str) -> Path:
    if not NAME.fullmatch(ref):
        raise ValueError("Недопустимое имя управляемого файла.")
    root = directory.resolve()
    target = directory / ref
    if target.is_symlink() or target.resolve().parent != root:
        raise ValueError("Недопустимый путь к управляемому файлу.")
    return target


def source_dir() -> Path:
    return settings().app_data_dir / "sources"


def encrypt(key: str, value: bytes, aad: bytes) -> bytes:
    nonce = os.urandom(12)
    return nonce + AESGCM(decode_key(key)).encrypt(nonce, value, aad)


def decrypt(key: str, value: bytes, aad: bytes) -> bytes:
    return AESGCM(decode_key(key)).decrypt(value[:12], value[12:], aad)


def decode_key(key: str) -> bytes:
    try:
        decoded = base64.b64decode(key + "=" * (-len(key) % 4), altchars=b"-_", validate=True)
    except ValueError as exc:
        raise ValueError("Ключ шифрования должен быть задан в URL-safe Base64.") from exc
    if len(decoded) != 32:
        raise ValueError("Укажите сгенерированный ключ шифрования на 32 байта.")
    return decoded


def write_file(directory: Path, data: bytes) -> str:
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    ref = uuid4().hex + ".enc"
    target = managed_path(directory, ref)
    temporary = target.with_suffix(".tmp")
    try:
        with temporary.open("xb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(target)
    finally:
        temporary.unlink(missing_ok=True)
    return ref
