"""API REST (FastAPI). Documentación interactiva en http://localhost:8000/docs

uv run uvicorn onco_research_ai.api.main:app --port 8000
"""

import logging
from typing import Literal

from fastapi import FastAPI, HTTPException, Query, Request
from pydantic import BaseModel, Field

from onco_research_ai import service
from onco_research_ai.logging_config import setup_logging
from onco_research_ai.storage import queries

setup_logging()
logger = logging.getLogger(__name__)

app = FastAPI(
    title="OncoResearchAI",
    description="Veille concurrentielle en melanoma: ensayos, artículos y fichas FDA con búsqueda "
    "híbrida y un agente que responde citando sus fuentes.",
    version="1.0.0",
)

Source = Literal["trial", "publication", "label", "congress"]
Phase = Literal["EARLY_PHASE1", "PHASE1", "PHASE2", "PHASE3", "PHASE4", "NA"]


class SearchRequest(BaseModel):
    query: str = Field(
        ..., min_length=2, examples=["resistance mechanisms to BRAF inhibitors"]
    )
    k: int = Field(8, ge=1, le=30)
    source: Source | None = None
    drug: str | None = Field(None, examples=["encorafenib"])
    phase: Phase | None = None


class AskRequest(BaseModel):
    question: str = Field(
        ..., min_length=3, examples=["¿Qué ensayos de fase 3 hay con encorafenib?"]
    )
    model: Literal["groq", "gemini", "local"] | None = Field(
        None, description="LLM to use. Default: groq. See GET /models."
    )


@app.get("/health")
def health() -> dict:
    """Comprueba Postgres y Qdrant."""
    return service.health()


@app.post("/search")
def search(req: SearchRequest) -> list[dict]:
    """Búsqueda híbrida (BM25 + vectores + reranker). Devuelve un trozo por documento."""
    try:
        return service.search(req.query, req.k, req.source, req.drug, req.phase)
    except service.UnknownDrug:
        raise HTTPException(404, f"Unknown drug: {req.drug}") from None


@app.get("/models")
def models() -> list[dict]:
    """The selectable LLMs, whether each is available now, and how much each has been used."""
    return service.models()


def _client(request: Request) -> str:
    """Quién pregunta: la IP (detrás de un proxy, la primera de X-Forwarded-For)."""
    forwarded = request.headers.get("x-forwarded-for", "").split(",")[0].strip()
    return forwarded or (request.client.host if request.client else "unknown")


@app.post("/ask")
def ask(req: AskRequest, request: Request) -> dict:
    """Agente: decide entre SQL y búsqueda, responde citando y verifica sus citas.
    Respuestas en caché; en modo público, límite de preguntas por persona y día (429)."""
    try:
        return service.ask(req.question, req.model, _client(request))
    except service.LimitReached as exc:
        raise HTTPException(429, str(exc)) from None


@app.get("/quota")
def quota(request: Request) -> dict:
    """Preguntas que te quedan hoy (null si la app no tiene límites)."""
    return {"quota": service.quota(_client(request))}


@app.get("/drugs")
def drugs() -> list[dict]:
    return queries.list_drugs()


@app.get("/drugs/{name}")
def drug(name: str) -> dict:
    """Perfil de un fármaco. Acepta nombre genérico, marca o código (Keytruda, MK-3475...)."""
    profile = queries.drug_profile(name)
    if profile is None:
        raise HTTPException(404, f"Unknown drug: {name}")
    return profile


@app.get("/trials")
def trials(
    drug: str | None = None,
    mechanism: Literal[
        "BRAF inhibitor", "MEK inhibitor", "anti-PD-1", "anti-CTLA-4", "anti-LAG-3"
    ]
    | None = None,
    phase: Phase | None = None,
    status: str | None = None,
    sponsor_class: str | None = None,
    active_only: bool = False,
    limit: int = Query(50, ge=1, le=500),
) -> list[dict]:
    return queries.list_trials(
        drug, mechanism, phase, status, sponsor_class, active_only, limit
    )


@app.get("/landscape")
def landscape() -> dict:
    """Panorama competitivo: ensayos por fármaco y fase, activos, por año y patrocinadores."""
    return queries.landscape()


@app.get("/status")
def status() -> dict:
    """Cuándo se actualizaron los datos, cómo fue la última actualización y qué hay cargado."""
    return queries.data_status()


Entity = Literal["trial", "publication", "label"]
ChangeType = Literal[
    "new",
    "status_change",
    "phase_change",
    "results_posted",
    "preprint_published",
    "replaced",
    "label_updated",
    "removed",
]


@app.get("/updates")
def updates(
    days: int = Query(7, ge=1, le=365),
    drug: str | None = None,
    entity: Entity | None = None,
    change_type: ChangeType | None = None,
    limit: int = Query(200, ge=1, le=1000),
) -> dict:
    """Novedades detectadas por la actualización diaria: ensayos nuevos, cambios de estado o de
    fase, resultados publicados, artículos nuevos, fichas FDA actualizadas..."""
    try:
        return service.updates(days, drug, entity, change_type, limit)
    except service.UnknownDrug:
        raise HTTPException(404, f"Unknown drug: {drug}") from None
