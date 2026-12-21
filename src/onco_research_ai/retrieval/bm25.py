"""Búsqueda por palabras exactas (BM25) dentro de Qdrant, sobre los MISMOS trozos que los vectores.

BM25 puntúa un trozo según cuántas veces aparecen en él las palabras de la pregunta, dando más
peso a las palabras raras ("mk-3475", "relatlimab") que a las comunes ("melanoma"). Es lo que
falla en la búsqueda por significado: nombres propios, códigos y siglas.

Antes era un índice aparte (rank_bm25) guardado en un pickle, que había que reconstruir entero
tras cada carga y que la API tenía en memoria. Ahora es un índice de texto completo de Qdrant
con puntuación BM25 (v1.20) sobre el payload "text" (ver storage/vectorstore.TEXT_INDEX):
Qdrant lo actualiza solo al insertar o borrar trozos. La comparación está en el ADR 0003.
"""

import logging
import re

from qdrant_client import QdrantClient
from qdrant_client.models import Bm25Params, Bm25Scoring, TextQuery, TextQueryInput

from onco_research_ai.storage import vectorstore

logger = logging.getLogger(__name__)
COLLECTION = "chunks_minilm"  # el texto es el mismo en todas las colecciones
# Parámetros de BM25 (los de rank_bm25, con los que se evaluó): k1 satura la frecuencia de una
# palabra en el trozo; b penaliza los trozos largos.
K1, B = 1.5, 0.75


class BM25Search:
    def __init__(
        self, client: QdrantClient | None = None, collection: str = COLLECTION
    ):
        self.client = client or vectorstore.get_client()
        self.collection = collection

    def search(
        self, query: str, k: int = 50, **filters
    ) -> list[tuple[str, float, dict]]:
        """[(id del punto, puntuación, payload)], de mayor a menor puntuación."""
        if not re.search(r"\w", query):
            return []
        points = self.client.query_points(
            self.collection,
            query=TextQuery(
                text=TextQueryInput(
                    query=query, scoring=Bm25Scoring(bm25=Bm25Params(k=K1, b=B))
                )
            ),
            using="text",
            query_filter=vectorstore.payload_filter(filters),
            limit=k,
            with_payload=True,
        ).points
        return [(str(p.id), p.score, p.payload) for p in points]
