"""Las migraciones crean desde cero exactamente el esquema de models.py (se salta sin Postgres)."""

import uuid

import pytest
from sqlalchemy import create_engine, inspect, text

from onco_research_ai.config import settings
from onco_research_ai.storage.db import init_db
from onco_research_ai.storage.models import Base

try:
    create_engine(settings.postgres_url).connect().close()
    DB_UP = True
except Exception:  # noqa: BLE001
    DB_UP = False

pytestmark = pytest.mark.skipif(not DB_UP, reason="Postgres no disponible")


@pytest.fixture
def empty_db():
    """Una base vacía y desechable en el mismo servidor."""
    name = f"onco_test_{uuid.uuid4().hex[:8]}"
    admin = create_engine(
        settings.postgres_url.set(database="postgres"), isolation_level="AUTOCOMMIT"
    )
    with admin.connect() as c:
        c.execute(text(f'create database "{name}"'))
    engine = create_engine(settings.postgres_url.set(database=name))
    try:
        yield engine
    finally:
        engine.dispose()
        with admin.connect() as c:
            c.execute(text(f'drop database "{name}" with (force)'))
        admin.dispose()


def test_migrations_build_the_model_schema_from_scratch(empty_db):
    init_db(empty_db)
    tables = set(inspect(empty_db).get_table_names())
    assert set(Base.metadata.tables) <= tables
    assert "alembic_version" in tables


def test_init_db_is_idempotent(empty_db):
    init_db(empty_db)
    init_db(empty_db)  # la segunda vez no hay nada pendiente y no falla
