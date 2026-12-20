from functools import lru_cache
from os import getenv, name
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    database_url: str = ""
    test_database_url: str = ""
    restore_database_url: str = ""
    redis_url: str = "redis://127.0.0.1:6379/4"
    test_redis_url: str = ""
    queue_name: str = "disposal-plan"
    secret_key: str = ""
    file_encryption_key: str = ""
    backup_encryption_key: str = ""
    app_env: str = "local"
    app_data_dir: Path = Path("var")
    default_timezone: str = "Europe/Moscow"
    author_name: str = ""
    author_group: str = ""
    author_university: str = ""
    author_contact: str = ""
    author_experience: str = ""
    author_dates: str = ""


@lru_cache
def settings() -> Settings:
    profile = getenv("DISPOSAL_ENV_FILE")
    if not profile:
        profile = ".env.windows" if name == "nt" and Path(".env.windows").is_file() else ".env"
    return Settings(_env_file=profile)
