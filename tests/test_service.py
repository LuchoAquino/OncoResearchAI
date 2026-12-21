"""Protecciones de la cuota del LLM en el despliegue público: límites y caché (agente falso)."""

import pytest
from conftest import postgres_up
from sqlalchemy import select
from sqlalchemy.orm import Session

from onco_research_ai import service
from onco_research_ai.agent import graph
from onco_research_ai.config import settings
from onco_research_ai.storage import queries
from onco_research_ai.storage.db import init_db
from onco_research_ai.storage.models import AskUsage

pytestmark = pytest.mark.skipif(not postgres_up(), reason="Postgres no disponible")


@pytest.fixture
def app(empty_db, monkeypatch):
    """Base vacía, modo público con límites pequeños y un agente que cuenta sus llamadas."""
    init_db(empty_db)
    monkeypatch.setattr(service, "get_engine", lambda: empty_db)
    monkeypatch.setattr(queries, "get_engine", lambda: empty_db)
    monkeypatch.setattr(settings, "public_mode", True)
    monkeypatch.setattr(settings, "ask_limit_per_user", 2)
    monkeypatch.setattr(settings, "ask_limit_global", 3)
    calls = []

    def fake_ask(question, model=None):
        calls.append(question)
        if "boom" in question:
            raise RuntimeError("LLM down")
        return {
            "question": question,
            "answer": f"answer to {question}",
            "llm": {
                "selected": model,
                "answered_by": [model],
                "fell_back": "weak" in question,
            },
        }

    monkeypatch.setattr(graph, "ask", fake_ask)
    return calls


def test_same_question_is_answered_from_cache_without_spending_quota(app):
    first = service.ask("Phase 3 trials of encorafenib?", "groq", "1.1.1.1")
    again = service.ask("  phase 3 TRIALS of encorafenib ", "groq", "1.1.1.1")
    assert app == ["Phase 3 trials of encorafenib?"]  # el agente solo se llamó una vez
    assert (first["cached"], again["cached"]) == (False, True)
    assert again["answer"] == first["answer"] and again["quota"]["used"] == 1
    service.ask("Phase 3 trials of encorafenib?", "gemini", "1.1.1.1")  # otro modelo
    assert len(app) == 2


def test_limits_per_person_and_for_the_whole_app(app):
    service.ask("q1", "groq", "1.1.1.1")
    out = service.ask("q2", "groq", "1.1.1.1")
    assert out["quota"] == {"limit": 2, "used": 2, "left": 0, "global_exhausted": False}
    with pytest.raises(service.LimitReached, match="your 2 questions"):
        service.ask("q3", "groq", "1.1.1.1")
    assert service.ask("q1", "groq", "1.1.1.1")["cached"]  # la caché sigue respondiendo
    service.ask("q4", "groq", "2.2.2.2")  # otra persona: tercera pregunta de la app
    with pytest.raises(service.LimitReached, match="all its free questions"):
        service.ask("q5", "groq", "3.3.3.3")
    assert service.quota("3.3.3.3")["global_exhausted"]


def test_failed_answer_does_not_spend_the_limit(app):
    with pytest.raises(RuntimeError):
        service.ask("boom", "groq", "1.1.1.1")
    assert service.quota("1.1.1.1")["used"] == 0


def test_fallback_answers_are_not_cached(app):
    service.ask("weak model answered", "groq", "1.1.1.1")
    service.ask("weak model answered", "groq", "1.1.1.1")
    assert len(app) == 2


def test_ip_is_never_stored(app, empty_db):
    service.ask("q1", "groq", "203.0.113.7")
    with Session(empty_db) as s:
        clients = s.scalars(select(AskUsage.client)).all()
    assert clients and all("203.0.113" not in c for c in clients)


def test_local_mode_has_no_limits(app, monkeypatch):
    monkeypatch.setattr(settings, "public_mode", False)
    for i in range(5):
        assert service.ask(f"q{i}", "groq", "1.1.1.1")["quota"] is None


def test_public_mode_hides_the_local_model(monkeypatch):
    from onco_research_ai.llm.client import enabled_models

    assert "local" in enabled_models()
    monkeypatch.setattr(settings, "public_mode", True)
    assert enabled_models() == ["groq", "gemini"]
