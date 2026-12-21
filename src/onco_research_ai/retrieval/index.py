"""Lee Postgres, trocea, calcula embeddings y los guarda en Qdrant. Incremental por defecto.

uv run python -m onco_research_ai.retrieval.index --model minilm           # solo lo que cambió
uv run python -m onco_research_ai.retrieval.index --model minilm --full    # recrea la colección

Incremental: por documento se calcula `doc_hash` (su content_hash de la carga + los fármacos
enlazados + la versión del troceado) y se compara con la tabla `indexed_docs`:
- nuevo o cambiado  -> se borran sus trozos viejos y se embeben los nuevos;
- ya no está        -> se borran sus trozos.
Los PDFs de congresos (source=congress) no se tocan: tienen su propio script.
Se guarda el avance por lotes: si se corta, la siguiente ejecución termina el trabajo.
"""

import argparse
import hashlib
import logging
import time
from collections import defaultdict
from collections.abc import Iterable

from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from onco_research_ai.processing.chunking import Chunk, split_text
from onco_research_ai.retrieval.embedder import MODELS, Embedder, chunk_token_counter
from onco_research_ai.storage import vectorstore
from onco_research_ai.storage.db import get_engine
from onco_research_ai.storage.models import (
    Drug,
    IndexedDoc,
    Label,
    LabelDrug,
    LabelSection,
    Publication,
    PublicationDrug,
    Trial,
    TrialDrug,
)

logger = logging.getLogger(__name__)
CHUNK_TOKENS = (
    180  # deja margen bajo el límite de 256 de MiniLM para el título que se antepone
)
# Súbela si cambia el troceado o el payload: todos los hashes cambian y se reindexa todo.
CHUNKING_VERSION = "1"
DOCS_PER_BATCH = 400  # documentos por lote (se guarda el avance tras cada uno)
SOURCES = {
    "trial",
    "publication",
    "label",
}  # lo que gestiona este script (no "congress")
POINTS_PER_UPSERT = 256  # puntos por petición a Qdrant (límite de 32 MB por petición)


def _drug_names(s: Session, link, key_col, ids=None) -> dict[str, list[str]]:
    q = select(key_col, Drug.canonical_name).join(Drug, Drug.id == link.drug_id)
    if ids is not None:
        q = q.where(key_col.in_(ids))
    out = defaultdict(list)
    for key, name in s.execute(q):
        out[key].append(name)
    return out


# ---------------------------------------------------------------- qué hay que indexar
def doc_hashes(s: Session) -> dict[str, tuple[str, str]]:
    """{doc_id: (source, doc_hash)} de todo lo que debería estar indexado."""
    rows = [
        (
            "trial",
            TrialDrug,
            TrialDrug.nct_id,
            select(Trial.nct_id, Trial.content_hash),
        ),
        (
            "publication",
            PublicationDrug,
            PublicationDrug.publication_id,
            select(Publication.id, Publication.content_hash).where(
                Publication.abstract.is_not(None)
            ),
        ),
        (
            "label",
            LabelDrug,
            LabelDrug.set_id,
            select(Label.set_id, Label.content_hash),
        ),
    ]
    out = {}
    for source, link, key_col, query in rows:
        drugs = _drug_names(s, link, key_col)
        for doc_id, chash in s.execute(query):
            key = f"{CHUNKING_VERSION}|{chash or ''}|{','.join(sorted(drugs[doc_id]))}"
            out[doc_id] = (source, hashlib.sha256(key.encode()).hexdigest())
    return out


def plan_sync(
    current: dict[str, tuple[str, str]], indexed: dict[str, str]
) -> tuple[list[str], list[str]]:
    """(documentos a (re)indexar, documentos a borrar del índice)."""
    to_index = sorted(d for d, (_, h) in current.items() if indexed.get(d) != h)
    to_delete = sorted(d for d in indexed if d not in current)
    return to_index, to_delete


# ---------------------------------------------------------------- troceado
def build_chunks(s: Session, count, ids: Iterable[str] | None = None) -> list[Chunk]:
    """Trozos de los documentos `ids` (todos si es None)."""
    ids = None if ids is None else list(ids)
    chunks: list[Chunk] = []
    trial_drugs = _drug_names(s, TrialDrug, TrialDrug.nct_id, ids)
    pub_drugs = _drug_names(s, PublicationDrug, PublicationDrug.publication_id, ids)
    label_drugs = _drug_names(s, LabelDrug, LabelDrug.set_id, ids)

    def only(query, col):
        return query if ids is None else query.where(col.in_(ids))

    # 1) Ensayos: título + resumen (casi siempre cabe en un solo trozo)
    for t in s.scalars(only(select(Trial), Trial.nct_id)):
        body = f"{t.brief_title}. {t.brief_summary or ''}".strip()
        for i, text in enumerate(split_text(body, count, CHUNK_TOKENS)):
            chunks.append(
                Chunk(
                    t.nct_id,
                    i,
                    text,
                    {
                        "source": "trial",
                        "doc_id": t.nct_id,
                        "title": t.brief_title,
                        "text": text,
                        "drugs": trial_drugs.get(t.nct_id, []),
                        "phases": t.phases,
                        "sponsor_class": t.sponsor_class,
                        "status": t.overall_status,
                        "year": t.start_date.year if t.start_date else None,
                        "url": f"https://clinicaltrials.gov/study/{t.nct_id}",
                    },
                )
            )

    # 2) Artículos: el título se antepone a CADA trozo para que no pierda contexto
    pubs = select(Publication).where(Publication.abstract.is_not(None))
    for p in s.scalars(only(pubs, Publication.id)):
        for i, body in enumerate(split_text(p.abstract, count, CHUNK_TOKENS)):
            text = f"{p.title} {body}"
            chunks.append(
                Chunk(
                    p.id,
                    i,
                    text,
                    {
                        "source": "publication",
                        "doc_id": p.id,
                        "title": p.title,
                        "text": text,
                        "drugs": pub_drugs.get(p.id, []),
                        "year": p.pub_year,
                        "journal": p.journal,
                        "url": f"https://europepmc.org/article/{p.source}/{p.id.split(':')[1]}",
                    },
                )
            )

    # 3) Fichas FDA: una sección puede tener 59 000 tokens, de ahí el troceado
    rows = select(LabelSection, Label).join(Label, Label.set_id == LabelSection.set_id)
    for sec, lab in s.execute(only(rows, Label.set_id)):
        name = lab.brand_name or lab.generic_name or "FDA label"
        for i, body in enumerate(split_text(sec.text, count, CHUNK_TOKENS)):
            text = f"{name} — {sec.name}: {body}"
            chunks.append(
                Chunk(
                    f"{lab.set_id}/{sec.name}",
                    i,
                    text,
                    {
                        "source": "label",
                        "doc_id": lab.set_id,
                        "title": name,
                        "text": text,
                        "section": sec.name,
                        "drugs": label_drugs.get(lab.set_id, []),
                        "year": lab.effective_date.year if lab.effective_date else None,
                        "url": f"https://dailymed.nlm.nih.gov/dailymed/lookup.cfm?setid={lab.set_id}",
                    },
                )
            )
    return chunks


# ---------------------------------------------------------------- sincronización
def sync(
    model_key: str = "minilm",
    full: bool = False,
    embedder: Embedder | None = None,
    client=None,
    engine=None,
    collection: str | None = None,
    encode_batch: int = 32,
) -> dict:
    """Deja la colección al día con Postgres y devuelve un resumen."""
    client = client or vectorstore.get_client()
    name = collection or vectorstore.collection_name(model_key)
    t0 = time.time()
    with Session(engine or get_engine()) as s:
        current = doc_hashes(s)
        if full or not client.collection_exists(name):
            embedder = embedder or Embedder(model_key)
            vectorstore.recreate_collection(client, name, embedder.dim)
            s.execute(delete(IndexedDoc).where(IndexedDoc.collection == name))
            s.commit()
        vectorstore.ensure_indexes(client, name)
        indexed = dict(
            s.execute(
                select(IndexedDoc.doc_id, IndexedDoc.doc_hash).where(
                    IndexedDoc.collection == name
                )
            ).all()
        )
        to_index, to_delete = plan_sync(current, indexed)
        # Barrido de huérfanos: trozos de documentos que ya no existen y que `indexed_docs` no
        # conoce (p. ej. indexados antes de existir la tabla). Leer los doc_id cuesta ~1 s.
        in_qdrant = {
            p["doc_id"]
            for p in vectorstore.scroll_payloads(client, name, ["doc_id", "source"])
            if p.get("source") in SOURCES
        }
        to_delete = sorted(set(to_delete) | (in_qdrant - current.keys()))
        summary = {"collection": name, "indexed": 0, "chunks": 0, "deleted": 0}
        if to_delete:
            vectorstore.delete_docs(client, name, to_delete)
            s.execute(
                delete(IndexedDoc).where(
                    IndexedDoc.collection == name, IndexedDoc.doc_id.in_(to_delete)
                )
            )
            s.commit()
            summary["deleted"] = len(to_delete)
        if to_index:
            embedder = embedder or Embedder(model_key)
            count = chunk_token_counter()
            logger.info("%s: %d documentos por indexar", name, len(to_index))
            for start in range(0, len(to_index), DOCS_PER_BATCH):
                ids = to_index[start : start + DOCS_PER_BATCH]
                chunks = build_chunks(s, count, ids)
                vectorstore.delete_docs(
                    client, name, ids
                )  # trozos de la versión anterior
                # en tandas: una ficha FDA da cientos de trozos y Qdrant limita cada petición
                for i in range(0, len(chunks), POINTS_PER_UPSERT):
                    part = chunks[i : i + POINTS_PER_UPSERT]
                    vectors = embedder.encode(
                        [c.text for c in part], batch_size=encode_batch
                    )
                    vectorstore.upsert(
                        client,
                        name,
                        [c.point_id for c in part],
                        vectors,
                        [c.payload for c in part],
                    )
                n_chunks = defaultdict(int)
                for c in chunks:
                    n_chunks[c.payload["doc_id"]] += 1
                stmt = insert(IndexedDoc).values(
                    [
                        {
                            "collection": name,
                            "doc_id": d,
                            "source": current[d][0],
                            "doc_hash": current[d][1],
                            "n_chunks": n_chunks[d],
                        }
                        for d in ids
                    ]
                )
                s.execute(
                    stmt.on_conflict_do_update(
                        index_elements=["collection", "doc_id"],
                        set_={
                            "doc_hash": stmt.excluded.doc_hash,
                            "n_chunks": stmt.excluded.n_chunks,
                            "indexed_at": stmt.excluded.indexed_at,
                        },
                    )
                )
                s.commit()  # avance guardado: si se corta, se sigue desde aquí
                summary["indexed"] += len(ids)
                summary["chunks"] += len(chunks)
                logger.info(
                    "%s: %d/%d documentos (%.0f s)",
                    name,
                    min(start + DOCS_PER_BATCH, len(to_index)),
                    len(to_index),
                    time.time() - t0,
                )
    summary["points"] = client.count(name).count
    summary["secs"] = round(time.time() - t0, 1)
    logger.info("Indexado: %s", summary)
    return summary


if __name__ == "__main__":
    from onco_research_ai.logging_config import setup_logging

    ap = argparse.ArgumentParser()
    ap.add_argument("--model", default="minilm", choices=list(MODELS))
    ap.add_argument("--full", action="store_true", help="recrea la colección entera")
    args = ap.parse_args()
    setup_logging()
    sync(args.model, full=args.full)
