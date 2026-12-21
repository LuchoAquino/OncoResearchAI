"""Acceso a Qdrant: crear colecciones, insertar y borrar puntos y buscar con filtros."""

from collections.abc import Iterator

from qdrant_client import QdrantClient
from qdrant_client.models import (
    Distance,
    FieldCondition,
    Filter,
    FilterSelector,
    MatchAny,
    MatchValue,
    PayloadSchemaType,
    PointStruct,
    StopwordsSet,
    TextIndexParams,
    TextIndexType,
    TokenizerType,
    VectorParams,
)

from onco_research_ai.config import settings

# Campos del payload por los que se podrá filtrar (cada uno recibe un índice).
# doc_id: para borrar todos los trozos de un documento cuando cambia (indexado incremental).
KEYWORD_FIELDS = ["source", "drugs", "phases", "sponsor_class", "section", "doc_id"]
INTEGER_FIELDS = ["year"]

# Palabras que no ayudan a encontrar nada (además de las del inglés corriente, las omnipresentes
# en este corpus: "patients", "study"...).
STOPWORDS = sorted(
    {
        *[
            "a",
            "an",
            "and",
            "are",
            "as",
            "at",
            "be",
            "by",
            "for",
            "from",
            "has",
            "have",
            "in",
            "is",
            "it",
            "its",
            "of",
            "on",
            "or",
            "that",
            "the",
            "this",
            "to",
            "was",
            "were",
            "with",
            "which",
            "what",
            "who",
            "how",
            "do",
            "does",
            "did",
            "than",
            "then",
            "there",
            "these",
            "those",
            "into",
            "after",
            "before",
            "between",
            "during",
            "patients",
            "patient",
            "study",
            "studies",
        ]
    }
)
# Índice de texto completo con puntuación BM25 sobre el MISMO texto que se convierte en vector:
# Qdrant lo mantiene solo al insertar o borrar puntos (ver retrieval/bm25.py y ADR 0003).
TEXT_INDEX = TextIndexParams(
    type=TextIndexType.TEXT,
    tokenizer=TokenizerType.WORD,
    lowercase=True,
    stopwords=StopwordsSet(custom=STOPWORDS),
    scoring=True,
)


def get_client() -> QdrantClient:
    return QdrantClient(
        url=settings.qdrant_url, api_key=settings.qdrant_api_key or None, timeout=60
    )


def collection_name(model_key: str) -> str:
    return f"chunks_{model_key.replace('-', '_')}"


def ensure_indexes(client: QdrantClient, name: str) -> None:
    """Crea los índices del payload que falten (idempotente; sirve para colecciones antiguas)."""
    have = client.get_collection(name).payload_schema
    for f in KEYWORD_FIELDS:
        if f not in have:
            client.create_payload_index(name, f, PayloadSchemaType.KEYWORD, wait=True)
    for f in INTEGER_FIELDS:
        if f not in have:
            client.create_payload_index(name, f, PayloadSchemaType.INTEGER, wait=True)
    if "text" not in have:
        client.create_payload_index(name, "text", TEXT_INDEX, wait=True)


def recreate_collection(client: QdrantClient, name: str, dim: int) -> None:
    if client.collection_exists(name):
        client.delete_collection(name)
    # Cosine: la distancia que corresponde a vectores normalizados.
    client.create_collection(
        name, vectors_config=VectorParams(size=dim, distance=Distance.COSINE)
    )
    ensure_indexes(client, name)


def upsert(client: QdrantClient, name: str, ids, vectors, payloads) -> None:
    client.upsert(
        name,
        points=[
            PointStruct(id=i, vector=v.tolist(), payload=p)
            for i, v, p in zip(ids, vectors, payloads, strict=True)
        ],
        wait=True,
    )


def delete_docs(client: QdrantClient, name: str, doc_ids: list[str]) -> None:
    """Borra todos los trozos de estos documentos (por el campo doc_id del payload)."""
    for i in range(0, len(doc_ids), 500):
        part = doc_ids[i : i + 500]
        client.delete(
            name,
            points_selector=FilterSelector(
                filter=Filter(
                    must=[FieldCondition(key="doc_id", match=MatchAny(any=part))]
                )
            ),
            wait=True,
        )


def scroll_payloads(
    client: QdrantClient, name: str, fields: list[str] | None = None
) -> Iterator[dict]:
    """Todos los payloads de una colección (sin vectores); `fields` limita los campos."""
    offset = None
    while True:
        points, offset = client.scroll(
            name,
            limit=2000,
            offset=offset,
            with_payload=fields or True,
            with_vectors=False,
        )
        for p in points:
            yield p.payload
        if offset is None:
            break


def payload_filter(filters: dict) -> Filter | None:
    """Igualdad por campo; si el campo es una lista (drugs, phases), "contiene"."""
    conditions = [
        FieldCondition(key=key, match=MatchValue(value=v))
        for key, v in filters.items()
        if v
    ]
    return Filter(must=conditions) if conditions else None


def search(client: QdrantClient, name: str, vector, k: int = 5, **filters):
    """Los k puntos más cercanos al vector, opcionalmente restringidos por campos del payload."""
    return client.query_points(
        name,
        query=vector.tolist(),
        limit=k,
        query_filter=payload_filter(filters),
        with_payload=True,
    ).points
