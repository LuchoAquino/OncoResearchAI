"""Utilidades comunes de los tests."""

import uuid

import pytest
from sqlalchemy import create_engine, text

from onco_research_ai.config import settings


def postgres_up() -> bool:
    try:
        create_engine(settings.postgres_url).connect().close()
        return True
    except Exception:  # noqa: BLE001
        return False


@pytest.fixture
def empty_db():
    """Una base vacía y desechable en el mismo servidor (se borra al terminar)."""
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
