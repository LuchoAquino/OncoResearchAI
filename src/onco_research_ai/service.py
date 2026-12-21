"""Lo que ofrece la app, sin HTTP: lo usan la API REST y, cuando no hay API (Streamlit Community
Cloud ejecuta un solo proceso), la interfaz directamente.

Además de delegar en storage.queries y en el agente, aquí viven las dos protecciones de la
cuota gratuita del LLM en el despliegue público (settings.public_mode):
- Límite por persona y día (ask_limit_per_user) y tope global diario (ask_limit_global). La
  persona se identifica por un hash de su IP con un secreto; la IP no se guarda.
- Caché de respuestas: la misma pregunta con el mismo modelo y los mismos datos no vuelve a
  llamar al LLM ni gasta el límite. Cada actualización diaria cambia la versión de los datos y,
  con ella, invalida las respuestas viejas.
"""

import hashlib
import json
import logging
import re
import secrets

from sqlalchemy import delete, func, select, text, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from onco_research_ai.config import settings
from onco_research_ai.storage import queries, vectorstore
from onco_research_ai.storage.db import get_engine
from onco_research_ai.storage.models import AnswerCache, AskUsage

logger = logging.getLogger(__name__)
_SALT = settings.rate_limit_salt or secrets.token_hex(16)
TODAY_UTC = text("(now() at time zone 'utc')::date")


class LimitReached(RuntimeError):
    """No quedan preguntas hoy (para esta persona o para toda la app)."""


class UnknownDrug(ValueError):
    pass


# ---------------------------------------------------------------- consultas directas
def health() -> dict:
    out = {"postgres": queries.health()}
    client = vectorstore.get_client()
    out["qdrant"] = {
        c.name: client.count(c.name).count for c in client.get_collections().collections
    }
    return out


def search(
    query: str,
    k: int = 8,
    source: str | None = None,
    drug: str | None = None,
    phase: str | None = None,
) -> list[dict]:
    # import aquí: carga los modelos solo al usarse
    from onco_research_ai.agent.graph import get_retriever

    canonical = queries.resolve_drug(drug) if drug else None
    if drug and not canonical:
        raise UnknownDrug(drug)
    hits = get_retriever().search(
        query, k=k, source=source, drugs=canonical, phases=phase
    )
    return [{"score": round(h.score, 3), **h.payload} for h in hits]


def models() -> list[dict]:
    from onco_research_ai.llm.client import models_status

    return models_status()


def updates(
    days: int = 7,
    drug: str | None = None,
    entity: str | None = None,
    change_type: str | None = None,
    limit: int = 200,
) -> dict:
    if drug and not queries.resolve_drug(drug):
        raise UnknownDrug(drug)
    return {
        "days": days,
        "summary": queries.changes_summary(days, drug),
        "changes": queries.recent_changes(days, drug, entity, change_type, limit),
    }


# ---------------------------------------------------------------- límites
def client_key(raw: str | None) -> str:
    """Identificador anónimo y estable de quien pregunta (hash de su IP con un secreto)."""
    return hashlib.sha256(f"{_SALT}|{raw or 'unknown'}".encode()).hexdigest()[:32]


def quota(client: str) -> dict | None:
    """Preguntas que le quedan hoy a esta persona (None si no hay límites: uso local)."""
    if not settings.public_mode:
        return None
    with Session(get_engine()) as s:
        used = s.scalar(
            select(AskUsage.n).where(
                AskUsage.day == TODAY_UTC, AskUsage.client == client_key(client)
            )
        )
        total = s.scalar(
            select(func.coalesce(func.sum(AskUsage.n), 0)).where(
                AskUsage.day == TODAY_UTC
            )
        )
    left = max(0, settings.ask_limit_per_user - (used or 0))
    global_left = max(0, settings.ask_limit_global - total)
    return {
        "limit": settings.ask_limit_per_user,
        "used": used or 0,
        "left": min(left, global_left),
        "global_exhausted": global_left == 0,
    }


def _reserve(client: str) -> None:
    """Cuenta una pregunta, o lanza LimitReached si ya no quedan."""
    key = client_key(client)
    with Session(get_engine()) as s, s.begin():
        # un candado serializa las reservas: el tope global no se puede sobrepasar
        s.execute(text("select pg_advisory_xact_lock(hashtext('ask_usage'))"))
        total = s.scalar(
            select(func.coalesce(func.sum(AskUsage.n), 0)).where(
                AskUsage.day == TODAY_UTC
            )
        )
        if total >= settings.ask_limit_global:
            raise LimitReached(
                "The app has used all its free questions for today. "
                "Please come back tomorrow (the limit resets at 00:00 UTC)."
            )
        used = s.scalar(
            select(AskUsage.n).where(AskUsage.day == TODAY_UTC, AskUsage.client == key)
        )
        if (used or 0) >= settings.ask_limit_per_user:
            raise LimitReached(
                f"You have used your {settings.ask_limit_per_user} questions for today. "
                "Please come back tomorrow (the limit resets at 00:00 UTC). Previous "
                "questions are still answered from the cache."
            )
        stmt = insert(AskUsage).values(day=TODAY_UTC, client=key, n=1)
        s.execute(
            stmt.on_conflict_do_update(
                index_elements=["day", "client"], set_={"n": AskUsage.n + 1}
            )
        )
        s.execute(delete(AskUsage).where(AskUsage.day < text("current_date - 30")))


def _release(client: str) -> None:
    """Devuelve la pregunta si el agente falló: un error no debe gastar el límite."""
    with Session(get_engine()) as s, s.begin():
        s.execute(
            update(AskUsage)
            .where(AskUsage.day == TODAY_UTC, AskUsage.client == client_key(client))
            .values(n=func.greatest(AskUsage.n - 1, 0))
        )


# ---------------------------------------------------------------- caché
def normalize(question: str) -> str:
    return re.sub(r"\s+", " ", question.strip().lower()).rstrip(" ?¿!.")


def cache_key(question: str, model: str, data_version: str | None) -> str:
    raw = f"{normalize(question)}|{model}|{data_version or ''}"
    return hashlib.sha256(raw.encode()).hexdigest()


def _cache_get(key: str) -> dict | None:
    with Session(get_engine()) as s, s.begin():
        row = s.get(AnswerCache, key)
        if row is None:
            return None
        row.hits += 1
        return dict(row.result)


def _cache_put(key: str, question: str, model: str, version: str, result: dict):
    with Session(get_engine()) as s, s.begin():
        stmt = insert(AnswerCache).values(
            key=key,
            question=question,
            model=model,
            data_version=version or "",
            result=result,
            hits=0,
        )
        s.execute(stmt.on_conflict_do_nothing(index_elements=["key"]))
        s.execute(
            delete(AnswerCache).where(
                AnswerCache.created_at < text("now() - interval '30 days'")
            )
        )


# ---------------------------------------------------------------- agente
def ask(question: str, model: str | None = None, client: str | None = None) -> dict:
    """Pregunta al agente con caché y, en modo público, con límites. Añade al resultado
    `cached` (si vino de la caché) y `quota` (lo que le queda a esta persona)."""
    from onco_research_ai.agent.graph import ask as agent_ask
    from onco_research_ai.llm.client import DEFAULT_MODEL, enabled_models

    model = model if model in enabled_models() else DEFAULT_MODEL
    version = queries.last_update()
    key = cache_key(question, model, version)
    if (hit := _cache_get(key)) is not None:
        return {**hit, "question": question, "cached": True, "quota": quota(client)}
    if settings.public_mode:
        _reserve(client)
    try:
        out = agent_ask(question, model)
    except Exception:
        if settings.public_mode:
            _release(client)
        raise
    out = json.loads(json.dumps(out, default=str))  # lo que se guarda y lo que viaja
    # solo respuestas del modelo pedido: una de respaldo (peor) no debe quedarse fija
    if out.get("answer") and not out["llm"]["fell_back"]:
        _cache_put(key, question, model, version, out)
    return {**out, "cached": False, "quota": quota(client)}
