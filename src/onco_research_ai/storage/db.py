from alembic import command
from alembic.config import Config
from sqlalchemy import Engine, create_engine, inspect

from onco_research_ai.config import settings

# Revisión que corresponde al esquema creado antes de usar Alembic (con create_all).
BASELINE_REVISION = "0001"


def get_engine() -> Engine:
    return create_engine(settings.postgres_url)


def alembic_config() -> Config:
    cfg = Config()
    cfg.set_main_option("script_location", "onco_research_ai.storage:migrations")
    cfg.attributes["configure_logging"] = False  # que no pise el logging del proyecto
    return cfg


def init_db(engine: Engine | None = None) -> None:
    """Deja la base en la última versión del esquema aplicando las migraciones pendientes.

    Una base creada antes de Alembic (tablas sin `alembic_version`) se marca primero como
    versión inicial, ya que su esquema coincide con ella; así no se intenta crearla dos veces.
    """
    cfg = alembic_config()
    with (engine or get_engine()).begin() as conn:
        cfg.attributes["connection"] = conn
        tables = inspect(conn)
        if tables.has_table("trials") and not tables.has_table("alembic_version"):
            command.stamp(cfg, BASELINE_REVISION)
        command.upgrade(cfg, "head")
