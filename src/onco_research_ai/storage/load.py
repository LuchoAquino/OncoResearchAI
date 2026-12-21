"""Carga los datos crudos validados en Postgres, de forma INCREMENTAL.

    uv run python -m onco_research_ai.storage.load             # aplica lo pendiente
    uv run python -m onco_research_ai.storage.load --rebuild   # vacía y recarga (desarrollo)

Flujo (todo en UNA transacción: o se aplica entero o no se aplica nada):
1. Por fuente, las descargas fiables aún no aplicadas (`pending_runs`): la última foto completa
   pendiente y los deltas posteriores, en orden.
2. Upsert por registro. `content_hash` resume el registro: si no cambió, no se toca. Los cambios
   con significado (ensayo nuevo, cambio de estado...) se anotan en la tabla `changes`.
3. Una foto completa borra lo que ya no aparece. Salvaguarda: si trae menos del 90 % de lo que
   hay, se aborta (casi seguro que la API falló, no que desaparecieran los documentos).
4. Las tablas de vínculos (fármacos, ensayo-artículo) se recalculan enteras: son datos derivados,
   tardan segundos y así nunca quedan desalineadas.
5. Puerta de calidad: si algún control de tipo "error" empeora, rollback.
"""

import argparse
import hashlib
import json
import logging
import re
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from pydantic import BaseModel
from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session, selectinload

from onco_research_ai.ingestion.raw_store import complete_runs, read_manifest, run_mode
from onco_research_ai.processing.drugs_seed import MECHANISM, SEED
from onco_research_ai.processing.schemas import LabelIn, PublicationIn, TrialIn
from onco_research_ai.quality.checks import error_counts
from onco_research_ai.storage.db import get_engine, init_db
from onco_research_ai.storage.models import (
    AppliedRun,
    Change,
    Drug,
    DrugSynonym,
    Label,
    LabelDrug,
    LabelSection,
    Publication,
    PublicationDrug,
    Trial,
    TrialDrug,
    TrialIntervention,
    TrialPublication,
)

logger = logging.getLogger(__name__)
NCT_RE = re.compile(r"NCT\d{8}")
RAW_ROOT = Path("data/raw")
MIN_FULL_RATIO = 0.9
# Fuente cruda -> (ruta a la lista de registros en cada página, esquema, entidad)
SOURCES = {
    "clinicaltrials": (("studies",), TrialIn, "trial"),
    "europepmc": (("resultList", "result"), PublicationIn, "publication"),
    "openfda": (("results",), LabelIn, "label"),
}
PRIORITY = {"MED": 0, "PPR": 2}  # PubMed primero, preprints al final, el resto en medio


class LoadError(RuntimeError):
    """La carga no se puede aplicar (sin datos base, salvaguarda, calidad): nada se guarda."""


# ---------------------------------------------------------------- lectura de lo crudo
def _records(run_dir: Path, path: tuple[str, ...]) -> Iterator[dict]:
    for page_file in sorted(run_dir.glob("page_*.json")):
        page = json.loads(page_file.read_text(encoding="utf-8"))
        for key in path:
            page = page[key]
        yield from page


def _validated(items: Iterator[dict], model, name: str) -> list:
    """Valida cada registro; los inválidos se cuentan y se omiten (no tumban la carga)."""
    ok, bad = [], 0
    for raw in items:
        try:
            ok.append(model.from_raw(raw))
        except Exception as exc:  # noqa: BLE001
            bad += 1
            logger.warning(
                "%s inválido (%s): %r", name, exc.__class__.__name__, str(exc)[:120]
            )
    logger.info("%s: %d válidos, %d inválidos", name, len(ok), bad)
    return ok


def content_hash(record: BaseModel) -> str:
    return hashlib.sha256(record.model_dump_json().encode()).hexdigest()


def pending_runs(s: Session, source: str, root: Path = RAW_ROOT) -> list[Path]:
    """Descargas por aplicar, en orden: la última completa pendiente (si la hay) y los deltas
    posteriores. Una completa nueva hace innecesario todo lo anterior a ella."""
    applied = set(
        s.scalars(select(AppliedRun.run_name).where(AppliedRun.source == source))
    )
    newest = max(applied, default="")
    runs = [
        d
        for d in complete_runs(source, root)
        if d.name not in applied and d.name > newest
    ]
    fulls = [d for d in runs if run_mode(d) == "full"]
    if fulls:
        runs = [d for d in runs if d.name >= fulls[-1].name]
    elif not applied and runs:
        raise LoadError(f"{source}: hay deltas pero ninguna descarga completa de base")
    return runs


# ---------------------------------------------------------------- registro de cambios
@dataclass
class ChangeLog:
    """Acumula los cambios con significado; `enabled=False` en la primera carga (todo sería
    "nuevo") y al reconstruir."""

    session: Session
    run: str
    enabled: bool = True
    counts: Counter = field(default_factory=Counter)

    def add(self, entity, entity_id, change_type, title, old=None, new=None, when=None):
        self.counts[change_type] += 1
        if self.enabled:
            self.session.add(
                Change(
                    source_run=self.run,
                    entity=entity,
                    entity_id=entity_id,
                    change_type=change_type,
                    title=title,
                    old_value=old,
                    new_value=new,
                    source_date=when,
                )
            )


def _fmt(value) -> str | None:
    if isinstance(value, list):
        return ", ".join(value) or None
    return None if value is None else str(value)


# ---------------------------------------------------------------- upsert por entidad
def upsert_trials(s: Session, trials: list[TrialIn], log: ChangeLog, now) -> set[str]:
    ids = [t.nct_id for t in trials]
    existing = {
        t.nct_id: t
        for t in s.scalars(
            select(Trial)
            .where(Trial.nct_id.in_(ids))
            .options(selectinload(Trial.interventions))
        )
    }
    for t in trials:
        h, row = content_hash(t), existing.get(t.nct_id)
        data = t.model_dump(exclude={"interventions"})
        children = [TrialIntervention(**i.model_dump()) for i in t.interventions]
        if row is None:
            row = Trial(**data, source_run=log.run, content_hash=h)
            row.first_seen_at = row.updated_at = now
            row.interventions = children
            s.add(row)
            existing[t.nct_id] = row
            log.add("trial", t.nct_id, "new", t.brief_title, when=t.last_update_posted)
            continue
        if row.content_hash == h:
            continue
        for kind, attr in (
            ("status_change", "overall_status"),
            ("phase_change", "phases"),
        ):
            old, new = getattr(row, attr), getattr(t, attr)
            if (old or None) != (new or None):
                log.add(
                    "trial",
                    t.nct_id,
                    kind,
                    t.brief_title,
                    _fmt(old),
                    _fmt(new),
                    t.last_update_posted,
                )
        if t.has_results and not row.has_results:
            log.add(
                "trial",
                t.nct_id,
                "results_posted",
                t.brief_title,
                when=t.last_update_posted,
            )
        for k, v in data.items():
            setattr(row, k, v)
        row.interventions = children
        row.source_run, row.content_hash, row.updated_at = log.run, h, now
        log.counts["updated"] += 1
    return set(ids)


def dedupe_publications(pubs: list[PublicationIn]) -> list[PublicationIn]:
    """Un mismo artículo puede venir como preprint (PPR) y como versión publicada (MED).

    Se detecta por DOI o por título+año normalizados; se conserva la versión de PubMed.
    """
    kept: dict[str, PublicationIn] = {}
    for p in sorted(pubs, key=lambda p: PRIORITY.get(p.source, 1)):
        keys = [f"title:{p.title_key}"] + ([f"doi:{p.doi}"] if p.doi else [])
        if not any(k in kept for k in keys):
            for k in keys:
                kept[k] = p
    unique = list({p.id: p for p in kept.values()}.values())
    logger.info(
        "pubs: %d tras quitar %d duplicados", len(unique), len(pubs) - len(unique)
    )
    return unique


def upsert_publications(
    s: Session, pubs: list[PublicationIn], log: ChangeLog, now
) -> set[str]:
    """Upsert con deduplicación CONTRA LA BASE: si llega la versión publicada de un preprint
    que ya teníamos, la sustituye (y se anota). Devuelve los ids que representan a lo recibido."""
    pubs = dedupe_publications(list({p.id: p for p in pubs}.values()))
    rows = s.scalars(
        select(Publication).where(
            Publication.id.in_([p.id for p in pubs])
            | Publication.doi.in_([p.doi for p in pubs if p.doi])
            | Publication.title_key.in_([p.title_key for p in pubs])
        )
    ).all()
    by_id = {r.id: r for r in rows}
    by_key = {}
    for r in rows:
        for k in (f"title:{r.title_key}", f"doi:{r.doi}" if r.doi else None):
            if k:
                by_key[k] = r
    present: set[str] = set()
    for p in pubs:
        h, row = content_hash(p), by_id.get(p.id)
        data = {**p.model_dump(), "title_key": p.title_key}
        if row is None:
            keys = [f"title:{p.title_key}"] + ([f"doi:{p.doi}"] if p.doi else [])
            twin = next((by_key[k] for k in keys if k in by_key), None)
            if twin is not None and PRIORITY.get(twin.source, 1) <= PRIORITY.get(
                p.source, 1
            ):
                present.add(twin.id)  # ya tenemos una versión igual o mejor
                continue
            first_seen = now
            if twin is not None:  # la versión nueva es mejor: sustituye a la vieja
                kind = "preprint_published" if twin.source == "PPR" else "replaced"
                log.add(
                    "publication",
                    p.id,
                    kind,
                    p.title,
                    twin.id,
                    p.id,
                    p.first_index_date,
                )
                first_seen = twin.first_seen_at or now
                by_id.pop(twin.id, None)
                s.delete(twin)
                s.flush()
            else:
                log.add("publication", p.id, "new", p.title, when=p.first_index_date)
            row = Publication(**data, source_run=log.run, content_hash=h)
            row.first_seen_at, row.updated_at = first_seen, now
            s.add(row)
            for k in [f"title:{p.title_key}"] + ([f"doi:{p.doi}"] if p.doi else []):
                by_key[k] = row
        elif row.content_hash != h:
            for k, v in data.items():
                setattr(row, k, v)
            row.source_run, row.content_hash, row.updated_at = log.run, h, now
            log.counts["updated"] += 1
        present.add(p.id)
    return present


def upsert_labels(s: Session, labels: list[LabelIn], log: ChangeLog, now) -> set[str]:
    ids = [lab.set_id for lab in labels]
    existing = {
        r.set_id: r
        for r in s.scalars(
            select(Label)
            .where(Label.set_id.in_(ids))
            .options(selectinload(Label.sections))
        )
    }
    for lab in labels:
        h, row = content_hash(lab), existing.get(lab.set_id)
        data = lab.model_dump(exclude={"sections"})
        children = [LabelSection(name=k, text=v) for k, v in lab.sections.items()]
        title = lab.brand_name or lab.generic_name or "FDA label"
        if row is None:
            row = Label(**data, source_run=log.run, content_hash=h)
            row.first_seen_at = row.updated_at = now
            row.sections = children
            s.add(row)
            existing[lab.set_id] = row
            log.add("label", lab.set_id, "new", title, when=lab.effective_date)
            continue
        if row.content_hash == h:
            continue
        if lab.version != row.version:
            log.add(
                "label",
                lab.set_id,
                "label_updated",
                title,
                _fmt(row.version),
                _fmt(lab.version),
                lab.effective_date,
            )
        for k, v in data.items():
            setattr(row, k, v)
        row.sections = children
        row.source_run, row.content_hash, row.updated_at = log.run, h, now
        log.counts["updated"] += 1
    return set(ids)


ENTITIES = {
    "trial": (Trial, Trial.nct_id, Trial.brief_title, upsert_trials),
    "publication": (
        Publication,
        Publication.id,
        Publication.title,
        upsert_publications,
    ),
    "label": (Label, Label.set_id, Label.brand_name, upsert_labels),
}


def remove_missing(s: Session, entity: str, present: set[str], log: ChangeLog) -> None:
    """Tras una foto completa: lo que ya no está se borra (el historial queda en `changes`)."""
    model, pk, title_col, _ = ENTITIES[entity]
    current = dict(s.execute(select(pk, title_col)).all())
    if not current:
        return
    kept = len(present & current.keys())
    if kept < MIN_FULL_RATIO * len(current):
        raise LoadError(
            f"{entity}: la descarga completa solo contiene {kept} de los {len(current)} "
            "documentos actuales; se aborta por si la API falló"
        )
    missing = sorted(current.keys() - present)
    for doc_id in missing:
        log.add(entity, doc_id, "removed", current[doc_id])
    if missing:
        s.execute(delete(model).where(pk.in_(missing)))
        logger.info(
            "%s: %d documentos ya no aparecen en la fuente", entity, len(missing)
        )


def apply_run(
    s: Session, source: str, run_dir: Path, log_changes: bool, now
) -> Counter:
    path, schema, entity = SOURCES[source]
    manifest = read_manifest(run_dir)
    records = _validated(_records(run_dir, path), schema, entity)
    log = ChangeLog(s, run_dir.name, enabled=log_changes)
    present = ENTITIES[entity][3](s, records, log, now)
    s.flush()
    if manifest.get("mode", "full") == "full":
        remove_missing(s, entity, present, log)
    s.add(
        AppliedRun(
            source=source,
            run_name=run_dir.name,
            mode=manifest.get("mode", "full"),
            n_records=len(records),
            source_meta=manifest.get("source_meta", {}),
        )
    )
    s.flush()
    logger.info(
        "%s %s (%s): %s",
        source,
        run_dir.name,
        manifest.get("mode", "full"),
        dict(log.counts) or "sin cambios",
    )
    return log.counts


# ---------------------------------------------------------------- fármacos y vínculos
def sync_drugs(s: Session) -> None:
    """Asegura el diccionario manual (drugs_seed.py) sin cambiar los ids de los fármacos."""
    existing = {
        d.canonical_name: d
        for d in s.scalars(select(Drug).options(selectinload(Drug.synonyms)))
    }
    for name, syns in SEED.items():
        drug = existing.get(name)
        if drug is None:
            drug = Drug(canonical_name=name)
            s.add(drug)
        drug.mechanism = MECHANISM.get(name)
        wanted = [(name, "inn")] + [
            (v.lower(), kind) for kind, values in syns.items() for v in values
        ]
        manual = [sy for sy in drug.synonyms if sy.source == "manual"]
        if sorted((sy.synonym, sy.kind) for sy in manual) != sorted(wanted):
            drug.synonyms = [sy for sy in drug.synonyms if sy.source != "manual"] + [
                DrugSynonym(synonym=v, kind=k, source="manual") for v, k in wanted
            ]
    s.flush()


def _drug_patterns(s: Session) -> list[tuple[re.Pattern, str, int]]:
    """Un patrón por sinónimo: coincide solo con la palabra completa (sin importar mayúsculas)."""
    syns = s.execute(select(DrugSynonym.synonym, DrugSynonym.drug_id)).all()
    return [
        (re.compile(rf"(?<!\w){re.escape(sy)}(?!\w)", re.IGNORECASE), sy, d)
        for sy, d in syns
    ]


def relink_all(s: Session) -> None:
    """Recalcula TODAS las tablas de vínculos (derivadas): unos segundos, siempre coherentes."""
    for table in (TrialDrug, PublicationDrug, LabelDrug, TrialPublication):
        s.execute(delete(table))
    patterns = _drug_patterns(s)
    link_trials_drugs(s, patterns)
    link_publications_drugs(s, patterns)
    link_labels_drugs(s, patterns)
    link_trials_publications(s)
    s.flush()


def link_trials_drugs(s: Session, patterns) -> None:
    """Un ensayo prueba un fármaco si algún sinónimo aparece como palabra en sus intervenciones."""
    rows: dict[tuple[str, int], str] = {}
    for nct, name, others in s.execute(
        select(
            TrialIntervention.nct_id,
            TrialIntervention.name,
            TrialIntervention.other_names,
        ).order_by(TrialIntervention.id)
    ):
        text = " | ".join([name, *others])
        for pat, sy, drug_id in patterns:
            if (nct, drug_id) not in rows and pat.search(text):
                rows[(nct, drug_id)] = sy
    s.add_all(
        TrialDrug(nct_id=n, drug_id=d, matched_text=sy) for (n, d), sy in rows.items()
    )
    logger.info("trial_drugs: %d vínculos", len(rows))


def link_trials_publications(s: Session) -> None:
    """Dos rutas: el ensayo lista el artículo en sus referencias, o el artículo cita el NCT."""
    pubs = s.execute(
        select(
            Publication.id, Publication.pmid, Publication.title, Publication.abstract
        )
    ).all()
    trials = dict(s.execute(select(Trial.nct_id, Trial.reference_pmids)).all())
    by_pmid = {pmid: pid for pid, pmid, *_ in pubs if pmid}
    links: set[tuple[str, str, str]] = set()
    for nct, pmids in trials.items():  # ruta 1: el ensayo lista el artículo
        for pmid in pmids or []:
            if pmid in by_pmid:
                links.add((nct, by_pmid[pmid], "trial_reference"))
    for pid, _, title, abstract in pubs:  # ruta 2: el artículo cita el NCT
        for nct in set(NCT_RE.findall(f"{title} {abstract or ''}")) & trials.keys():
            links.add((nct, pid, "abstract_mention"))
    s.add_all(
        TrialPublication(nct_id=a, publication_id=b, link_type=c) for a, b, c in links
    )
    logger.info("trial_publications: %d vínculos", len(links))


def link_publications_drugs(s: Session, patterns) -> None:
    """Un artículo se enlaza a un fármaco si algún sinónimo aparece en su título o abstract."""
    rows = {}
    for pid, title, abstract in s.execute(
        select(Publication.id, Publication.title, Publication.abstract)
    ):
        for pat, sy, drug_id in patterns:
            if (key := (pid, drug_id)) not in rows:
                in_title = bool(pat.search(title))
                if in_title or (abstract and pat.search(abstract)):
                    rows[key] = PublicationDrug(
                        publication_id=pid,
                        drug_id=drug_id,
                        matched_text=sy,
                        in_title=in_title,
                    )
    s.add_all(rows.values())
    logger.info("publication_drugs: %d vínculos", len(rows))


def link_labels_drugs(s: Session, patterns) -> None:
    """Ficha -> fármaco por el nombre del bloque openfda; si falta, por el texto de la ficha."""
    indications = dict(
        s.execute(
            select(LabelSection.set_id, LabelSection.text).where(
                LabelSection.name == "indications_and_usage"
            )
        ).all()
    )
    n = 0
    for set_id, generic, brand in s.execute(
        select(Label.set_id, Label.generic_name, Label.brand_name)
    ):
        names = " | ".join(x for x in (generic, brand) if x)
        source, text = (
            ("openfda_name", names)
            if names
            else ("text", indications.get(set_id, "")[:300])
        )
        seen = set()
        for pat, sy, drug_id in patterns:
            if drug_id not in seen and pat.search(text):
                seen.add(drug_id)
                s.add(
                    LabelDrug(
                        set_id=set_id,
                        drug_id=drug_id,
                        matched_text=sy,
                        match_source=source,
                    )
                )
                n += 1
    logger.info("label_drugs: %d vínculos", n)


# ---------------------------------------------------------------- punto de entrada
def quality_gate(s: Session, before: dict[str, int]) -> None:
    """Falla si algún control de tipo "error" (duplicados, fechas imposibles...) empeora."""
    after = error_counts(s.connection())
    worse = {k: (before.get(k, 0), v) for k, v in after.items() if v > before.get(k, 0)}
    if worse:
        detail = "; ".join(f"{k}: {a} -> {b}" for k, (a, b) in worse.items())
        raise LoadError(f"Puerta de calidad: empeoran {detail}")


def load_all(rebuild: bool = False, root: Path = RAW_ROOT, engine=None) -> dict:
    """Aplica todas las descargas pendientes. Devuelve un resumen por fuente."""
    engine = engine or get_engine()
    init_db(engine)
    now = datetime.now(UTC)
    summary: dict = {}
    with Session(engine) as s, s.begin():
        if rebuild:
            for table in (Trial, Publication, Label, AppliedRun):
                s.execute(delete(table))  # vínculos e hijos caen en cascada
        before = error_counts(s.connection())
        sync_drugs(s)
        any_applied = False
        for source, (_, _, entity) in SOURCES.items():
            runs = pending_runs(s, source, root)
            model = ENTITIES[entity][0]
            if not runs:
                if not s.scalar(select(func.count()).select_from(model)):
                    raise LoadError(f"Sin descarga completa de {source}")
                continue
            # base vacía (primera carga o reconstrucción): todo sería "nuevo"; no se anota
            log_changes = bool(s.scalar(select(func.count()).select_from(model)))
            counts: Counter = Counter()
            for run_dir in runs:
                counts += apply_run(s, source, run_dir, log_changes, now)
            summary[source] = {"runs": [r.name for r in runs], **counts}
            any_applied = True
        if any_applied or rebuild:
            relink_all(s)
            quality_gate(s, before)
    logger.info("Carga terminada: %s", summary or "nada pendiente")
    return summary


if __name__ == "__main__":
    from onco_research_ai.logging_config import setup_logging

    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--rebuild", action="store_true", help="vacía y recarga todo")
    args = ap.parse_args()
    setup_logging()
    load_all(rebuild=args.rebuild)
