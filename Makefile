# Atajos para todo el flujo. `make help` lista los comandos.
.PHONY: telegram-chat-id cloud-seed cloud-check requirements help up install migrate snapshot restore ingest load quality index index-medcpt pdfs extract eval-retrieval eval-generation api mcp ui test lint pipeline

help:  ## Lista los comandos
	@grep -E "^[a-z-]+:.*##" $(MAKEFILE_LIST) | awk -F ":.*## " '{printf "  make %-16s %s\n", $$1, $$2}'

up:  ## Arranca Postgres y Qdrant (Docker)
	docker compose up -d
install:  ## Instala las dependencias
	uv sync
ingest:  ## Descarga a data/raw/ (incremental; completa cada 7 días). MODE=full para forzarla
	uv run python -m onco_research_ai.ingestion all --mode $(or $(MODE),auto) --prune
migrate:  ## Aplica las migraciones pendientes del esquema (Alembic)
	uv run alembic upgrade head
snapshot:  ## Instantánea de Postgres + Qdrant: make snapshot NAME=2026-12-baseline
	scripts/snapshot.sh create data/snapshots/$(NAME)
restore:  ## Restaura una instantánea: make restore NAME=2026-12-baseline
	scripts/snapshot.sh restore data/snapshots/$(NAME)
load:  ## Aplica en Postgres las descargas pendientes (upsert + tabla de cambios)
	uv run python -m onco_research_ai.storage.load
quality:  ## Informe de calidad de datos (eval/reports/)
	uv run python -m onco_research_ai.quality.checks
index:  ## Indexa en Qdrant solo lo que cambió (vectores MiniLM + BM25). FULL=1 lo rehace todo (~6 min en GPU)
	uv run python -m onco_research_ai.retrieval.index --model minilm $(if $(FULL),--full)
index-medcpt:  ## Indexa también con MedCPT (~35 min en GPU; solo para comparar)
	uv run python -m onco_research_ai.retrieval.index --model medcpt $(if $(FULL),--full)
pdfs:  ## Indexa los PDFs de congresos de data/manual_pdfs/
	uv run python -m onco_research_ai.ingestion.manual_pdfs
extract:  ## Extractor LLM sobre 20 artículos más (usa cuota de Groq)
	uv run python -m onco_research_ai.processing.extractor --limit 20
eval-retrieval:  ## Compara configuraciones de búsqueda (necesita index-medcpt)
	uv run python -m onco_research_ai.evaluation.retrieval_eval
eval-generation:  ## Evalúa las respuestas del agente (~12 min por la cuota de Groq)
	uv run python -m onco_research_ai.evaluation.generation_eval
api:  ## API REST en http://localhost:8000/docs
	uv run uvicorn onco_research_ai.api.main:app --port 8000
mcp:  ## Servidor MCP por stdio (para Claude Desktop / Claude Code)
	uv run python -m onco_research_ai.mcp_server.server
ui:  ## Interfaz Streamlit en http://localhost:8501 (sin API; API_URL=http://localhost:8000 para usarla)
	uv run streamlit run app/streamlit_app.py
cloud-seed:  ## Sube Postgres y chunks_minilm a Neon y Qdrant Cloud (lee .env.cloud; ver docs/deploy.md)
	uv run python scripts/cloud_seed.py $(if $(FORCE),--force)
cloud-check:  ## Comprueba Neon, Qdrant Cloud y los avisos con .env.cloud (ALERTS=1 manda una prueba)
	uv run python scripts/cloud_check.py $(if $(ALERTS),--alerts)
telegram-chat-id:  ## Muestra tu TELEGRAM_CHAT_ID (pon antes TELEGRAM_BOT_TOKEN en .env.cloud y escribe al bot)
	set -a && . ./.env.cloud && set +a && uv run python -m onco_research_ai.alerts chat-id
requirements:  ## Regenera app/requirements.txt (Streamlit Cloud) desde uv.lock
	uv run python scripts/streamlit_requirements.py
test:  ## Tests
	uv run pytest -q
lint:  ## Estilo y errores comunes
	uv run ruff check . && uv run ruff format --check .
pipeline:  ## Actualización diaria completa: descarga, carga, indexado y avisos (lo que corre en GitHub Actions)
	uv run python -m onco_research_ai.pipeline --mode $(or $(MODE),auto)
