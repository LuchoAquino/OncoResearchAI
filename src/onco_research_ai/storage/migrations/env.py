"""Entorno de Alembic: la URL sale de la configuración del proyecto (.env), no de alembic.ini.

Crear una migración tras cambiar models.py:
    uv run alembic revision --autogenerate -m "qué cambia"
Aplicarlas (también lo hace `storage.db.init_db()` al cargar datos):
    uv run alembic upgrade head
"""

from logging.config import fileConfig

from alembic import context
from sqlalchemy import create_engine

from onco_research_ai.config import settings
from onco_research_ai.storage.models import Base

config = context.config
if config.config_file_name is not None and config.attributes.get(
    "configure_logging", True
):
    fileConfig(config.config_file_name)

target_metadata = Base.metadata


def run_migrations_offline() -> None:
    """Genera el SQL sin conectarse (`alembic upgrade head --sql`)."""
    context.configure(
        url=settings.postgres_url.render_as_string(hide_password=False),
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    connection = config.attributes.get("connection")
    if connection is not None:  # init_db() pasa su propia conexión
        _run(connection)
        return
    with create_engine(settings.postgres_url).connect() as connection:
        _run(connection)


def _run(connection) -> None:
    context.configure(
        connection=connection, target_metadata=target_metadata, compare_type=True
    )
    with context.begin_transaction():
        context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
