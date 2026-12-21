"""Uso:  uv run python -m onco_research_ai.ingestion <fuente|all> [--mode auto|delta|full]

`all` son las fuentes de la actualización diaria (ClinicalTrials.gov, Europe PMC, openFDA).
ChEMBL queda fuera: su servidor es inestable y sus datos aún no se cargan (los sinónimos vienen de
processing/drugs_seed.py); se descarga a mano con `... ingestion chembl`.

--mode auto (por defecto): incremental desde la última descarga, y completa si no hay ninguna o
si la última completa tiene 7 días o más (ver raw_store.choose_mode).
"""

import argparse
import logging
from pathlib import Path

from onco_research_ai.ingestion import chembl, clinicaltrials, europepmc, openfda
from onco_research_ai.ingestion.http import make_client
from onco_research_ai.ingestion.raw_store import (
    choose_mode,
    prune_runs,
    read_manifest,
    save_run,
)
from onco_research_ai.logging_config import setup_logging

logger = logging.getLogger(__name__)

CONNECTORS = {
    "ctgov": clinicaltrials,
    "epmc": europepmc,
    "openfda": openfda,
    "chembl": chembl,
}
DAILY = ["ctgov", "epmc", "openfda"]


def _source_meta(connector, client) -> dict:
    """Metadatos de la fuente (fecha de sus datos). Si fallan, la descarga sigue igual."""
    fn = getattr(connector, "source_meta", None)
    if fn is None:
        return {}
    try:
        return fn(client)
    except Exception as exc:  # noqa: BLE001
        logger.warning("%s: sin metadatos de la fuente: %s", connector.SOURCE, exc)
        return {}


def applied_runs(source: str) -> list[tuple[str, str]]:
    """(carpeta, modo) de las descargas ya cargadas en Postgres. Sin base, lista vacía: entonces
    solo cuenta lo que haya en disco."""
    try:
        from sqlalchemy import select
        from sqlalchemy.orm import Session

        from onco_research_ai.storage.db import get_engine
        from onco_research_ai.storage.models import AppliedRun

        with Session(get_engine()) as s:
            rows = s.execute(
                select(AppliedRun.run_name, AppliedRun.mode).where(
                    AppliedRun.source == source
                )
            )
            return [tuple(r) for r in rows]
    except Exception as exc:  # noqa: BLE001
        logger.warning("%s: no se pudo leer applied_runs (%s)", source, exc)
        return []


def run_source(
    client, name: str, mode: str, root: Path, max_pages: int | None = None
) -> Path:
    """Descarga una fuente y devuelve la carpeta de la descarga."""
    connector = CONNECTORS[name]
    supports_delta = getattr(connector, "SUPPORTS_DELTA", False)
    mode, since = choose_mode(
        connector.SOURCE,
        mode,
        supports_delta,
        root=root,
        applied=applied_runs(connector.SOURCE) if supports_delta else (),
    )
    logger.info(
        "Iniciando descarga %s de %s%s",
        mode,
        connector.SOURCE,
        f" (cambios desde {since})" if since else "",
    )
    return save_run(
        source=connector.SOURCE,
        query=connector.query_info(since),
        pages=connector.iter_pages(client, max_pages=max_pages, since=since),
        count_records=connector.count_records,
        is_error=getattr(connector, "is_error", lambda page: False),
        root=root,
        mode=mode,
        since=since,
        source_meta=_source_meta(connector, client),
    )


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        description="Descarga datos crudos de las fuentes."
    )
    parser.add_argument("source", choices=[*CONNECTORS, "all"])
    parser.add_argument("--mode", choices=["auto", "delta", "full"], default="auto")
    parser.add_argument(
        "--max-pages", type=int, default=None, help="límite (para pruebas)"
    )
    parser.add_argument("--out", type=Path, default=Path("data/raw"))
    parser.add_argument(
        "--prune", action="store_true", help="borra después las descargas antiguas"
    )
    args = parser.parse_args(argv)

    setup_logging()
    names = DAILY if args.source == "all" else [args.source]
    partial: list[str] = []
    with make_client() as client:
        for name in names:
            run_dir = run_source(client, name, args.mode, args.out, args.max_pages)
            if read_manifest(run_dir)["status"] != "complete":
                partial.append(CONNECTORS[name].SOURCE)
    if args.prune:
        for name in names:
            prune_runs(CONNECTORS[name].SOURCE, root=args.out)

    if partial:
        # código de salida != 0: un script o CI sabrá que algo no salió bien
        raise SystemExit(f"Descargas parciales: {', '.join(partial)}")


if __name__ == "__main__":
    main()
