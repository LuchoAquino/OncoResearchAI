"""Worker diario: registro en pipeline_runs, fallos, candado y avisos (pasos falsos)."""

import pytest
from conftest import postgres_up
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from onco_research_ai import alerts, pipeline
from onco_research_ai.storage.load import LoadError
from onco_research_ai.storage.models import PipelineRun

pytestmark = pytest.mark.skipif(not postgres_up(), reason="Postgres no disponible")


@pytest.fixture
def sent(monkeypatch):
    """Captura los avisos en vez de enviarlos."""
    out = {"telegram": [], "ping": []}
    monkeypatch.setattr(alerts, "telegram", lambda t: out["telegram"].append(t))
    monkeypatch.setattr(alerts, "ping", lambda k="", b="": out["ping"].append(k))
    return out


def steps(calls, partial=(), fail_at=None):
    def make(name, result):
        def fn():
            calls.append(name)
            if name == fail_at:
                raise LoadError("Puerta de calidad: empeoran duplicates: 0 -> 3")
            return result

        return fn

    return {
        "ingest": make(
            "ingest",
            {"downloads": {"clinicaltrials": "delta 12"}, "partial": list(partial)},
        ),
        "load": make("load", {}),
        "index": make(
            "index", {"indexed": 4, "chunks": 9, "deleted": 0, "points": 100}
        ),
    }


def last_run(engine) -> PipelineRun:
    with Session(engine) as s:
        return s.scalars(select(PipelineRun).order_by(PipelineRun.id.desc())).first()


def test_ok_run_is_recorded_and_reported(empty_db, sent):
    calls = []
    assert pipeline.run(engine=empty_db, steps=steps(calls), trigger="schedule") == "ok"
    assert calls == ["ingest", "load", "index"]
    row = last_run(empty_db)
    assert (row.status, row.trigger, row.step) == ("ok", "schedule", "index")
    assert row.finished_at and row.error is None
    assert row.summary["index"]["indexed"] == 4 and "total" in row.summary["secs"]
    assert sent["ping"] == ["start", ""]
    assert (
        "OK" in sent["telegram"][0] and "Indexado: 4 documentos" in sent["telegram"][0]
    )


def test_partial_download_is_a_warning(empty_db, sent):
    status = pipeline.run(engine=empty_db, steps=steps([], partial=["europepmc"]))
    assert status == "warning"
    assert "Descargas incompletas: europepmc" in sent["telegram"][0]
    assert sent["ping"][-1] == ""  # terminó: healthchecks.io no debe dar la alarma


def test_failure_stops_the_run_and_alerts(empty_db, sent):
    calls = []
    assert pipeline.run(engine=empty_db, steps=steps(calls, fail_at="load")) == "failed"
    assert calls == ["ingest", "load"]  # no se indexa sobre una carga fallida
    row = last_run(empty_db)
    assert row.status == "failed" and row.step == "load"
    assert row.error.startswith("LoadError: Puerta de calidad")
    assert sent["ping"] == ["start", "fail"]
    assert "Falló en el paso «load»" in sent["telegram"][0]


def test_second_concurrent_run_does_nothing(empty_db, sent):
    calls = []
    with empty_db.connect() as other:
        other.execute(text("select pg_advisory_lock(:k)"), {"k": pipeline.LOCK_KEY})
        assert pipeline.run(engine=empty_db, steps=steps(calls)) is None
        other.execute(text("select pg_advisory_unlock(:k)"), {"k": pipeline.LOCK_KEY})
    assert calls == [] and sent["telegram"] == []
    assert (
        pipeline.run(engine=empty_db, steps=steps(calls)) == "ok"
    )  # el candado se soltó


def test_report_names_changes():
    text_ = pipeline.report(
        "ok",
        {
            "secs": {"total": 75},
            "changes": {"ensayos nuevos": 3, "cambios de estado": 2},
        },
        "index",
        None,
    )
    assert "Cambios: 3 ensayos nuevos, 2 cambios de estado" in text_
