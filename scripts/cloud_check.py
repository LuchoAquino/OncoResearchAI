"""Comprueba que la nube está lista y coherente: Neon, Qdrant Cloud y, si se pide, los avisos.

    uv run python scripts/cloud_check.py             (make cloud-check)
    uv run python scripts/cloud_check.py --alerts    (además, manda un aviso de prueba)
    uv run python scripts/cloud_check.py --chat-id   (make telegram-chat-id)

Usa las credenciales de `.env.cloud` en vez de las locales: comprueba exactamente lo que verán
el worker de GitHub Actions y la app de Streamlit Cloud. No escribe nada (salvo --alerts).
"""

import argparse
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "src"))
from cloud_seed import COLLECTION, read_env

OK, BAD = "✓", "✗"


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--alerts", action="store_true", help="manda un aviso de prueba")
    ap.add_argument(
        "--chat-id", action="store_true", help="muestra tu TELEGRAM_CHAT_ID"
    )
    args = ap.parse_args()
    # Antes de importar el proyecto: así sus settings apuntan a la nube.
    os.environ.update(read_env(ROOT / ".env.cloud"))
    if args.chat_id:
        from onco_research_ai.alerts import chat_ids

        if not os.environ.get("TELEGRAM_BOT_TOKEN"):
            sys.exit("Falta TELEGRAM_BOT_TOKEN en .env.cloud")
        ids = chat_ids()
        if not ids:
            sys.exit(
                "Ningún chat todavía: abre tu bot en Telegram, pulsa Start y repite."
            )
        for chat_id, name in ids:
            print(f"TELEGRAM_CHAT_ID={chat_id}   ({name})")
        return

    from alembic.script import ScriptDirectory
    from sqlalchemy import text

    from onco_research_ai import alerts
    from onco_research_ai.config import settings
    from onco_research_ai.retrieval.bm25 import BM25Search
    from onco_research_ai.storage import queries, vectorstore
    from onco_research_ai.storage.db import alembic_config, get_engine

    failures = 0

    def check(label: str, ok: bool, detail: str = "", optional=False) -> None:
        nonlocal failures
        failures += not ok and not optional
        mark = OK if ok else ("–" if optional else BAD)
        print(f" {mark} {label}{f': {detail}' if detail else ''}")

    host = settings.postgres_url.host or ""
    print(f"Neon ({host})")
    check("conexión directa (sin -pooler)", "-pooler" not in host, host)
    with get_engine().connect() as c:
        version = c.execute(text("select version_num from alembic_version")).scalar()
    head = ScriptDirectory.from_config(alembic_config()).get_current_head()
    check("esquema al día", version == head, f"{version} (última: {head})")
    counts = queries.health()
    check("datos cargados", counts["trials"] > 0, str(counts))
    check("fecha de actualización", bool(queries.last_update()), queries.last_update())

    print(f"Qdrant Cloud ({settings.qdrant_url})")
    client = vectorstore.get_client()
    exists = client.collection_exists(COLLECTION)
    check(f"colección {COLLECTION}", exists)
    if exists:
        info = client.get_collection(COLLECTION)
        check("puntos", (info.points_count or 0) > 0, str(info.points_count))
        check("índice BM25 (texto)", "text" in (info.payload_schema or {}))
        hits = BM25Search(client).search("encorafenib binimetinib BRAF", k=3)
        check(
            "búsqueda BM25",
            bool(hits),
            hits[0][2].get("title", "")[:60] if hits else "",
        )

    print("LLM (sus claves van en los Secrets de Streamlit; aquí son opcionales)")
    check("GROQ_API_KEY", bool(settings.groq_api_key), optional=True)
    check("GEMINI_API_KEY (respaldo)", bool(settings.gemini_api_key), optional=True)

    print("Avisos")
    check("HC_PING_URL", bool(settings.hc_ping_url), optional=not args.alerts)
    check(
        "TELEGRAM_BOT_TOKEN y TELEGRAM_CHAT_ID",
        bool(settings.telegram_bot_token and settings.telegram_chat_id),
        optional=not args.alerts,
    )
    if args.alerts:
        alerts.telegram("🧪 OncoResearchAI: prueba de avisos desde cloud_check.")
        alerts.ping("", "prueba manual desde cloud_check")
        print(" → aviso de prueba enviado: mira Telegram y healthchecks.io")

    print("Todo listo." if not failures else f"{failures} comprobaciones fallidas.")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
