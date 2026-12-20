from alembic import context
from sqlalchemy.engine import make_url

from app.config import settings
from app.db import Base, engine_for
import app.models
import app.models.planning
import app.models.administration


config = settings()
target = context.get_x_argument(as_dictionary=True).get("target", "app")
if target not in {"app", "restore"}:
    raise RuntimeError("Укажите app или restore в параметре target.")
dsn = config.database_url
if target == "restore":
    dsn = config.restore_database_url
    if (not dsn or not make_url(dsn).database
            or (config.database_url and make_url(dsn).database == make_url(config.database_url).database)):
        raise RuntimeError("Укажите отдельную БД восстановления в RESTORE_DATABASE_URL.")

if context.is_offline_mode():
    context.configure(url=dsn, target_metadata=Base.metadata, literal_binds=True)
    with context.begin_transaction():
        context.run_migrations()
else:
    with engine_for(dsn).connect() as connection:
        context.configure(connection=connection, target_metadata=Base.metadata)
        with context.begin_transaction():
            context.run_migrations()
