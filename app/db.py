from functools import lru_cache

from sqlalchemy import create_engine
from sqlalchemy.engine import make_url
from sqlalchemy.orm import DeclarativeBase, Session

from app.config import settings


class Base(DeclarativeBase):
    pass


@lru_cache
def engine_for(dsn: str):
    if not dsn or make_url(dsn).drivername != "postgresql+psycopg":
        raise RuntimeError("Укажите строку подключения PostgreSQL с драйвером psycopg.")
    return create_engine(dsn, pool_pre_ping=True, hide_parameters=True, connect_args={"connect_timeout": 4})


def session():
    with Session(engine_for(settings().database_url)) as db:
        yield db
