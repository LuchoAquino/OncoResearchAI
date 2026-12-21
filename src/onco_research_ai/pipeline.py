"""Actualización diaria: descarga -> carga (con puerta de calidad) -> indexado -> aviso.

Uso:  uv run python -m onco_research_ai.pipeline [--mode auto|delta|full] [--trigger schedule]

- Cada ejecución queda en la tabla `pipeline_runs` (estado, paso, resumen, error).
- Un candado de Postgres (advisory lock) impide dos ejecuciones a la vez: la segunda sale sin
  hacer nada. Con Neon hay que usar la conexión DIRECTA, no la del pooler (host "-pooler"): el
  pooler reparte las consultas entre conexiones y el candado de sesión no se sostiene.
- Si una fuente falla, las demás siguen y el estado queda en "warning". Si falla la carga, nada
  se guarda (es una transacción) y la app sigue sirviendo los datos de ayer.
- Avisos: ping a healthchecks.io al empezar y al terminar, y un resumen por Telegram (alerts.py).
- Código de salida 1 si falla: GitHub Actions marca la ejecución en rojo.
"""

import argparse
import logging
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import Engine, func, select, text, update
from sqlalchemy.orm import Session

from onco_research_ai import alerts
from onco_research_ai.ingestion.__main__ import CONNECTORS, DAILY, run_source
from onco_research_ai.ingestion.http import make_client
from onco_research_ai.ingestion.raw_store import prune_runs, read_manifest
from onco_research_ai.storage.db import get_engine, init_db
from onco_research_ai.storage.load import RAW_ROOT, load_all
from onco_research_ai.storage.models import Change, PipelineRun

logger = logging.getLogger(__name__)
LOCK_KEY = 20261221  # cualquier entero fijo: identifica "la actualización diaria"

CHANGE_LABELS = {
    ("trial", "new"): "ensayos nuevos",
    ("publication", "new"): "artículos nuevos",
    ("label", "new"): "fichas FDA nuevas",
    "status_change": "cambios de estado",
    "phase_change": "cambios de fase",
    "results_posted": "resultados publicados",
    "preprint_published": "preprints publicados en revista",
    "replaced": "versiones sustituidas",
    "label_updated": "fichas FDA actualizadas",
    "removed": "documentos retirados",
}


# ---------------------------------------------------------------- pasos
def step_ingest(mode: str = "auto", root: Path = RAW_ROOT) -> dict:
    """Descarga las fuentes diarias. Una que falle no detiene a las demás."""
    downloads, partial = {}, []
    with make_client() as client:
        for name in DAILY:
            source = CONNECTORS[name].SOURCE
            try:
                m = read_manifest(run_source(client, name, mode, root))
                downloads[source] = f"{m['mode']} {m['n_records']}"
                if m["status"] != "complete":
                    partial.append(source)
            except Exception as exc:
                logger.exception("%s: la descarga falló", source)
                downloads[source] = f"error ({type(exc).__name__})"
                partial.append(source)
    for name in DAILY:
        prune_runs(CONNECTORS[name].SOURCE, root=root)
    return {"downloads": downloads, "partial": partial}


def default_steps(
    mode: str, root: Path, engine: Engine
) -> dict[str, Callable[[], dict]]:
    from onco_research_ai.retrieval.index import (
        sync,
    )  # importa torch: solo si hace falta

    return {
        "ingest": lambda: step_ingest(mode, root),
        "load": lambda: load_all(root=root, engine=engine),
        "index": lambda: sync("minilm", engine=engine),
    }


# ---------------------------------------------------------------- registro y resumen
def _set(engine: Engine, run_id: int, **values) -> None:
    with Session(engine) as s, s.begin():
        s.execute(update(PipelineRun).where(PipelineRun.id == run_id).values(**values))


def changes_since(engine: Engine, since: datetime) -> dict[str, int]:
    """Cambios anotados por la carga desde `since`, con nombre legible."""
    with Session(engine) as s:
        rows = s.execute(
            select(Change.entity, Change.change_type, func.count())
            .where(Change.detected_at >= since)
            .group_by(Change.entity, Change.change_type)
        ).all()
    out: dict[str, int] = {}
    for entity, kind, n in rows:
        label = CHANGE_LABELS.get((entity, kind)) or CHANGE_LABELS.get(kind) or kind
        out[label] = out.get(label, 0) + n
    return out


def report(status: str, summary: dict, step: str | None, error: str | None) -> str:
    icon = {"ok": "✅", "warning": "⚠️", "failed": "❌"}[status]
    total = summary.get("secs", {}).get("total", 0)
    when = f"{datetime.now(UTC):%d/%m/%Y}"
    lines = [
        f"{icon} OncoResearchAI · actualización {when}: {status.upper()} ({total:.0f} s)"
    ]
    ingest = summary.get("ingest") or {}
    if ingest.get("downloads"):
        lines.append(
            "Descargas: "
            + " · ".join(f"{k} {v}" for k, v in ingest["downloads"].items())
        )
    if ingest.get("partial"):
        lines.append("Descargas incompletas: " + ", ".join(ingest["partial"]))
    if "changes" in summary:
        changes = summary["changes"]
        lines.append(
            "Cambios: "
            + (", ".join(f"{n} {k}" for k, n in changes.items()) or "ninguno")
        )
    if idx := summary.get("index"):
        lines.append(
            f"Indexado: {idx.get('indexed', 0)} documentos ({idx.get('chunks', 0)} trozos), "
            f"{idx.get('deleted', 0)} borrados, {idx.get('points', '?')} en total"
        )
    if status == "failed":
        lines.append(f"Falló en el paso «{step}»: {error}")
        lines.append("La app sigue sirviendo los últimos datos cargados bien.")
    return "\n".join(lines)


# ---------------------------------------------------------------- punto de entrada
def run(
    mode: str = "auto",
    root: Path = RAW_ROOT,
    trigger: str = "manual",
    engine: Engine | None = None,
    steps: dict[str, Callable[[], dict]] | None = None,
) -> str | None:
    """Ejecuta la actualización. Devuelve el estado final, o None si ya había otra en marcha."""
    engine = engine or get_engine()
    init_db(engine)
    with engine.connect() as lock:
        if not lock.scalar(text("select pg_try_advisory_lock(:k)"), {"k": LOCK_KEY}):
            logger.warning("Ya hay una actualización en marcha: esta no hace nada")
            return None
        try:
            return _run_locked(engine, mode, root, trigger, steps)
        finally:
            lock.execute(text("select pg_advisory_unlock(:k)"), {"k": LOCK_KEY})


def _run_locked(engine, mode, root, trigger, steps) -> str:
    with Session(engine) as s, s.begin():
        row = PipelineRun(trigger=trigger, status="running", summary={})
        s.add(row)
        s.flush()
        run_id, started = row.id, s.scalar(select(func.now()))
    alerts.ping("start")
    steps = steps or default_steps(mode, root, engine)
    summary: dict = {"secs": {}}
    status, step, error = "ok", None, None
    t0 = time.time()
    try:
        for step, fn in steps.items():
            _set(engine, run_id, step=step)
            t = time.time()
            summary[step] = fn()
            summary["secs"][step] = round(time.time() - t, 1)
            if step == "load":
                summary["changes"] = changes_since(engine, started)
        if (summary.get("ingest") or {}).get("partial"):
            status = "warning"
    except Exception as exc:
        logger.exception("La actualización falló en el paso %s", step)
        status, error = "failed", f"{type(exc).__name__}: {exc}"[:2000]
    summary["secs"]["total"] = round(time.time() - t0, 1)
    _set(
        engine,
        run_id,
        status=status,
        finished_at=datetime.now(UTC),
        summary=summary,
        error=error,
    )
    text_report = report(status, summary, step, error)
    logger.info("Resumen:\n%s", text_report)
    alerts.telegram(text_report)
    alerts.ping("fail" if status == "failed" else "", text_report)
    return status


if __name__ == "__main__":
    from onco_research_ai.logging_config import setup_logging

    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--mode", choices=["auto", "delta", "full"], default="auto")
    ap.add_argument("--trigger", choices=["manual", "schedule"], default="manual")
    ap.add_argument("--out", type=Path, default=RAW_ROOT)
    args = ap.parse_args()
    setup_logging()
    if run(args.mode, args.out, args.trigger) == "failed":
        raise SystemExit(1)
