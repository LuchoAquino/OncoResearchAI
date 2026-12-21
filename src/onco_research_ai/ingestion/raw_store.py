"""Guardado de datos crudos: una carpeta por descarga, inmutable, con manifiesto.

Dos tipos de descarga (campo `mode` del manifiesto):
- "full":  todo lo que cumple la consulta. Es una foto completa de la fuente.
- "delta": solo lo creado o modificado desde `since` (la "marca de agua"). Es un parche que
           se aplica encima de la última foto completa.
Los manifiestos anteriores a este cambio no tienen `mode`: eran descargas completas.
"""

import json
import logging
import shutil
from collections.abc import Callable, Iterable
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

logger = logging.getLogger(__name__)

# Días que se repiten en cada descarga incremental: cubren el retraso con que las fuentes
# publican sus cambios (ClinicalTrials.gov no actualiza en fin de semana). Bajar algo dos veces
# no duplica nada: la carga hace upsert.
OVERLAP_DAYS = 2
# Cada cuántos días la descarga automática vuelve a ser completa (red de seguridad: detecta lo
# que deja de cumplir la consulta y corrige cualquier cambio que el filtro por fecha no vea).
FULL_EVERY_DAYS = 7


def save_run(
    source: str,
    query: dict,
    pages: Iterable[dict],
    count_records: Callable[[dict], int],
    is_error: Callable[[dict], bool] = lambda page: False,
    root: Path = Path("data/raw"),
    mode: str = "full",
    since: date | None = None,
    source_meta: dict | None = None,
) -> Path:
    """Guarda cada página tal cual la devolvió la API y, al final, un manifest.json.

    data/raw/<fuente>/<fecha-hora>/page_0001.json ... manifest.json

    Dos niveles de "no usable":
    - SIN manifest.json: la descarga se cortó a medias (el proceso murió).
    - CON manifest.json pero status="partial": terminó, pero hubo páginas con error.
    Solo status="complete" es una descarga fiable (ver `latest_complete_run`).
    """
    started = datetime.now(UTC)
    run_dir = root / source / started.strftime(RUN_NAME_FMT)
    run_dir.mkdir(
        parents=True, exist_ok=False
    )  # nunca sobrescribir una descarga previa

    n_pages = 0
    n_records = 0
    n_errors = 0
    for n_pages, page in enumerate(pages, start=1):
        (run_dir / f"page_{n_pages:04d}.json").write_text(
            json.dumps(page, ensure_ascii=False), encoding="utf-8"
        )
        n_records += count_records(page)
        n_errors += is_error(page)
        logger.info(
            "%s: página %d guardada (%d registros acumulados)",
            source,
            n_pages,
            n_records,
        )

    manifest = {
        "source": source,
        "mode": mode,
        "since": since.isoformat() if since else None,
        # lo que la fuente dice de sus propios datos (p. ej. fecha de su última actualización)
        "source_meta": source_meta or {},
        "query": query,
        "started_at": started.isoformat(),
        "finished_at": datetime.now(UTC).isoformat(),
        "n_pages": n_pages,
        "n_records": n_records,
        "n_errors": n_errors,
        "status": "complete"
        if _is_complete(mode, n_pages, n_records, n_errors)
        else "partial",
    }
    (run_dir / "manifest.json").write_text(
        json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    if manifest["status"] == "complete":
        logger.info("%s: descarga completa -> %s", source, run_dir)
    else:
        logger.error(
            "%s: descarga PARCIAL (%d páginas con error de %d) -> %s",
            source,
            n_errors,
            n_pages,
            run_dir,
        )
    return run_dir


def _is_complete(mode: str, n_pages: int, n_records: int, n_errors: int) -> bool:
    """Sin errores y con al menos una página. Una descarga COMPLETA vacía tampoco es fiable
    (la fuente no tiene 0 ensayos de melanoma: algo falló); un delta vacío sí lo es: "nada
    cambió desde ayer" (los conectores devuelven siempre una página, aunque venga vacía)."""
    if n_errors or n_pages == 0:
        return False
    return n_records > 0 or mode == "delta"


def read_manifest(run_dir: Path) -> dict:
    return json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))


def run_mode(run_dir: Path) -> str:
    return read_manifest(run_dir).get("mode", "full")


def run_started(run_dir: Path) -> datetime:
    return datetime.fromisoformat(read_manifest(run_dir)["started_at"])


def complete_runs(source: str, root: Path = Path("data/raw")) -> list[Path]:
    """Descargas fiables, de la más antigua a la más reciente.

    Ignora carpetas sin manifest.json (cortadas) y las de status="partial".
    Los nombres de carpeta son fechas ISO, así que el orden alfabético es cronológico.
    """
    return [
        d
        for d in sorted((root / source).glob("*"))
        if (d / "manifest.json").exists() and read_manifest(d)["status"] == "complete"
    ]


def latest_complete_run(
    source: str, root: Path = Path("data/raw"), mode: str | None = None
) -> Path | None:
    """La descarga fiable más reciente (opcionalmente, de un modo concreto); None si no hay."""
    runs = [d for d in complete_runs(source, root) if mode in (None, run_mode(d))]
    return runs[-1] if runs else None


RUN_NAME_FMT = "%Y%m%dT%H%M%SZ"  # nombre de carpeta = hora de inicio de la descarga


def run_history(
    source: str, root: Path = Path("data/raw"), applied: Iterable[tuple[str, str]] = ()
) -> list[tuple[datetime, str]]:
    """(inicio, modo) de las descargas fiables conocidas, de la más antigua a la más reciente.

    Junta las del disco con las ya cargadas en Postgres (`applied`: pares (carpeta, modo) de la
    tabla applied_runs). En el worker de GitHub Actions el disco empieza vacío cada día, así que
    la historia sale de la base; en local, del disco (que puede tener descargas aún sin cargar).
    """
    known = {d.name: run_mode(d) for d in complete_runs(source, root)}
    known.update({name: mode for name, mode in applied if name not in known})
    return sorted(
        (datetime.strptime(name[:16], RUN_NAME_FMT).replace(tzinfo=UTC), mode)
        for name, mode in known.items()
    )


def watermark(
    source: str, root: Path = Path("data/raw"), applied: Iterable[tuple[str, str]] = ()
) -> date | None:
    """Desde qué fecha pedir cambios: inicio de la última descarga fiable menos el solape."""
    history = run_history(source, root, applied)
    if not history:
        return None
    return history[-1][0].date() - timedelta(days=OVERLAP_DAYS)


def choose_mode(
    source: str,
    requested: str,
    supports_delta: bool,
    root: Path = Path("data/raw"),
    today: date | None = None,
    applied: Iterable[tuple[str, str]] = (),
) -> tuple[str, date | None]:
    """Decide (modo, since) para una fuente. requested: "auto" | "delta" | "full".

    auto = completa si no hay ninguna completa fiable o si la última tiene FULL_EVERY_DAYS días o
    más; si no, incremental. Si una completa falla, al día siguiente se vuelve a intentar sola.
    """
    if requested == "full" or not supports_delta:
        return "full", None
    history = run_history(source, root, list(applied))
    fulls = [started for started, mode in history if mode == "full"]
    if not fulls:
        if requested == "delta":
            logger.warning(
                "%s: no hay descarga completa previa; se hace completa", source
            )
        return "full", None
    since = history[-1][0].date() - timedelta(days=OVERLAP_DAYS)
    if requested == "auto":
        age = (today or datetime.now(UTC).date()) - fulls[-1].date()
        if age.days >= FULL_EVERY_DAYS:
            return "full", None
    return "delta", since


def prune_runs(
    source: str,
    root: Path = Path("data/raw"),
    keep_days: int = 30,
    keep_full: int = 2,
    now: datetime | None = None,
) -> list[Path]:
    """Borra descargas viejas y devuelve las borradas.

    Nunca borra: las `keep_full` últimas completas, nada posterior a la última completa (son
    los deltas que se le aplican encima) ni nada de menos de `keep_days` días.
    """
    now = now or datetime.now(UTC)
    fulls = [d for d in complete_runs(source, root) if run_mode(d) == "full"]
    keep = set(fulls[-keep_full:])
    newest_full = fulls[-1].name if fulls else ""
    removed = []
    for d in sorted((root / source).glob("*")):
        if d in keep or d.name >= newest_full:
            continue
        try:
            started = datetime.strptime(d.name[:16], RUN_NAME_FMT).replace(tzinfo=UTC)
        except ValueError:
            continue  # no es una carpeta de descarga: no se toca
        if (now - started).days >= keep_days:
            shutil.rmtree(d)
            removed.append(d)
    if removed:
        logger.info("%s: %d descargas antiguas borradas", source, len(removed))
    return removed
