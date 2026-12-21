"""Indexado incremental contra Postgres y Qdrant de verdad (temporales; se salta si faltan).

Usa un "embebedor" falso (vectores deterministas) para no cargar modelos.
"""

import hashlib
import uuid

import numpy as np
import pytest
from conftest import postgres_up
from sqlalchemy import select
from sqlalchemy.orm import Session
from test_load import base, make_run, study

from onco_research_ai.retrieval.bm25 import BM25Search
from onco_research_ai.retrieval.index import plan_sync, sync
from onco_research_ai.storage import vectorstore
from onco_research_ai.storage.load import load_all
from onco_research_ai.storage.models import IndexedDoc


def qdrant_up() -> bool:
    try:
        vectorstore.get_client().get_collections()
        return True
    except Exception:  # noqa: BLE001
        return False


pytestmark = pytest.mark.skipif(
    not (postgres_up() and qdrant_up()), reason="Postgres o Qdrant no disponibles"
)


class FakeEmbedder:
    dim = 8

    def __init__(self):
        self.encoded: list[str] = []

    def encode(self, texts, batch_size=32):
        self.encoded += texts
        out = []
        for t in texts:
            h = hashlib.sha256(t.encode()).digest()
            v = np.frombuffer(h[: self.dim * 4], dtype=np.uint32).astype(np.float32)
            out.append(v / np.linalg.norm(v))
        return np.array(out)


@pytest.fixture
def collection():
    client = vectorstore.get_client()
    name = f"test_chunks_{uuid.uuid4().hex[:8]}"
    yield client, name
    if client.collection_exists(name):
        client.delete_collection(name)


def doc_ids(client, name) -> set[str]:
    return {p["doc_id"] for p in vectorstore.scroll_payloads(client, name)}


def test_plan_sync():
    current = {"a": ("trial", "h1"), "b": ("trial", "h2"), "c": ("trial", "h3")}
    indexed = {"a": "h1", "b": "old", "z": "h9"}
    assert plan_sync(current, indexed) == (["b", "c"], ["z"])


def test_incremental_index_only_touches_what_changed(empty_db, tmp_path, collection):
    client, name = collection
    base(tmp_path)
    load_all(root=tmp_path, engine=empty_db)

    emb = FakeEmbedder()
    first = sync(embedder=emb, client=client, engine=empty_db, collection=name)
    assert first["indexed"] == 13  # 10 ensayos + 2 artículos + 1 ficha
    assert doc_ids(client, name) >= {"NCT00000001", "MED:111", "L1"}

    # sin cambios en Postgres: nada que hacer
    emb2 = FakeEmbedder()
    again = sync(embedder=emb2, client=client, engine=empty_db, collection=name)
    assert (again["indexed"], again["deleted"], emb2.encoded) == (0, 0, [])

    # un ensayo cambia su texto, otro desaparece (foto completa) y llega uno nuevo
    trials = [study(f"NCT{i:08d}", f"Trial {i}") for i in range(1, 10)]
    trials[0] = study("NCT00000001", "Trial 1 renamed", refs=["111"])
    trials.append(study("NCT00000011", "Relatlimab MK-3475 combo", drug="Relatlimab"))
    make_run(tmp_path, "clinicaltrials", "20261208T000000Z", trials)
    load_all(root=tmp_path, engine=empty_db)

    emb3 = FakeEmbedder()
    upd = sync(embedder=emb3, client=client, engine=empty_db, collection=name)
    assert (upd["indexed"], upd["deleted"]) == (2, 1)
    assert all("Trial 1 renamed" in t or "Relatlimab" in t for t in emb3.encoded)
    ids = doc_ids(client, name)
    assert "NCT00000010" not in ids and "NCT00000011" in ids
    with Session(empty_db) as s:
        assert set(s.scalars(select(IndexedDoc.doc_id))) == ids

    # el texto del trozo viejo ya no está: un solo trozo por documento de ensayo
    titles = [p["title"] for p in vectorstore.scroll_payloads(client, name)]
    assert "Trial 1" not in titles and "Trial 1 renamed" in titles

    # BM25 de Qdrant ve los cambios al momento, códigos incluidos, y respeta filtros
    hits = BM25Search(client, name).search("MK-3475", k=5)
    assert hits and hits[0][2]["doc_id"] == "NCT00000011"
    assert BM25Search(client, name).search("MK-3475", k=5, source="label") == []
    assert BM25Search(client, name).search("??", k=5) == []


def test_congress_chunks_survive_and_orphans_are_swept(empty_db, tmp_path, collection):
    client, name = collection
    base(tmp_path)
    load_all(root=tmp_path, engine=empty_db)
    emb = FakeEmbedder()
    sync(embedder=emb, client=client, engine=empty_db, collection=name)
    vectorstore.upsert(
        client,
        name,
        [str(uuid.uuid4())],
        emb.encode(["ESMO abstract"]),
        [{"source": "congress", "doc_id": "congress:esmo", "text": "ESMO abstract"}],
    )
    # un trozo de un ensayo que ya no existe y que indexed_docs no conoce (huérfano)
    vectorstore.upsert(
        client,
        name,
        [str(uuid.uuid4())],
        emb.encode(["ghost"]),
        [{"source": "trial", "doc_id": "NCT99999999", "text": "ghost"}],
    )
    make_run(
        tmp_path,
        "clinicaltrials",
        "20261208T000000Z",
        [study(f"NCT{i:08d}", f"Trial {i}") for i in range(1, 10)],
    )
    load_all(root=tmp_path, engine=empty_db)
    sync(embedder=emb, client=client, engine=empty_db, collection=name)
    ids = doc_ids(client, name)
    assert "congress:esmo" in ids and "NCT99999999" not in ids
