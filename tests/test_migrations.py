"""Las migraciones crean desde cero exactamente el esquema de models.py (se salta sin Postgres)."""

import pytest
from conftest import postgres_up
from sqlalchemy import inspect

from onco_research_ai.storage.db import init_db
from onco_research_ai.storage.models import Base

pytestmark = pytest.mark.skipif(not postgres_up(), reason="Postgres no disponible")


def test_migrations_build_the_model_schema_from_scratch(empty_db):
    init_db(empty_db)
    tables = set(inspect(empty_db).get_table_names())
    assert set(Base.metadata.tables) <= tables
    assert "alembic_version" in tables


def test_init_db_is_idempotent(empty_db):
    init_db(empty_db)
    init_db(empty_db)  # la segunda vez no hay nada pendiente y no falla
