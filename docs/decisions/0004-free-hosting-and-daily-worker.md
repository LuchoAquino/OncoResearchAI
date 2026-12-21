# ADR 0004 — Free hosting and a daily worker on GitHub Actions

- **Status:** accepted (deployment itself still pending: plan phase 7)
- **Date:** 2026-12-21
- **Plan phases:** 4, and the revision in section 4 of [the plan](../plans/2026-12-daily-updates-and-deploy.md)

## Context

The original plan put everything on one paid VPS (Hetzner CX33, about €8/month, plus a domain).
The owner then asked for a deployment that costs **nothing**. Two things decide what fits:

- **Data size:** 42 MB in Postgres and about 125 MB in Qdrant (MiniLM collection, 25,297 points).
  Any free database tier holds it.
- **Search process size:** the retriever loads torch, MiniLM and the MedCPT cross-encoder.
  Measured on CPU with the CPU-only torch build: 583 MB with the models loaded, **1.08 GB** while searching (3.8 s per hybrid search with the reranker). The CUDA build from PyPI needs 1.45 GB for the same work. This rules out any host with 512 MB–1 GB of RAM.

The free tiers were checked in December 2026. Several changed during 2026, which is a risk in
itself:

| Option | December 2026 status | Verdict |
|---|---|---|
| Hugging Face Spaces (CPU basic, 16 GB) | Docker and Gradio Spaces on cpu-basic now need PRO for new accounts (community reports from about July 2026; the docs still list it as free) | Rejected: not reliably free |
| Oracle Cloud Always Free (Ampere) | Cut to about 2 OCPU / 12 GB in 2026; reclaims VMs idle for 7 days (p95 CPU < 20 %); card required | Rejected: a quiet demo is exactly the "idle" it reclaims |
| Render, Koyeb, Fly, GCP e2-micro | 0.25–1 GB of RAM | Rejected: torch and the models do not fit |
| **Streamlit Community Cloud** | About 1 GB guaranteed, up to roughly 2.7–3 GB; sleeps after 12 h without visits | **UI and agent** |
| **Neon Free** | 1 GB storage, 100 CU-hours/month, scales to zero after 5 min | **Postgres** |
| **Qdrant Cloud Free** | 1 GB RAM, 4 GB disk; suspended after a week with no use | **Vectors and BM25** (the daily writes keep it active) |
| **GitHub Actions** | Free on public repositories; scheduled workflows stop after 60 days with no repository activity | **Daily worker** |
| healthchecks.io + Telegram bot | Free | **Alerts** |

None of the chosen services needs a credit card.

## Decision

### Daily worker: one command, run by GitHub Actions

`python -m onco_research_ai.pipeline` (`make pipeline`) runs four steps:

1. Download from the three daily sources.
2. Load (one transaction, with the quality gate).
3. Index (incremental).
4. Report.

[`.github/workflows/daily-update.yml`](../../.github/workflows/daily-update.yml) runs it at
05:23 UTC. It can also be started by hand, with a mode choice.

- **No persistent disk.** A runner starts empty every day, so the raw downloads are throwaway.
  The download history still has to be known: the watermark needs the last run, and the weekly
  full needs the last full. It now combines the runs on disk with the `applied_runs` table in
  Postgres (`raw_store.run_history`). On a laptop the disk still counts, because it can hold
  downloads not yet loaded.

  This also makes the worker heal itself. If a load fails, its download is lost, but the next
  watermark goes back to the last run that *was* loaded, so nothing is skipped.
- **Every run is recorded** in `pipeline_runs`, with status, current step, summary and error.
  Status is `ok`, `warning` (a source failed or was partial, and the others still loaded) or
  `failed` (exit code 1, so the run shows red in GitHub). The UI will take "data updated on…"
  from the latest `ok` or `warning` run.
- **No two runs at once.** A Postgres advisory lock guards this, on top of the workflow's
  `concurrency` group. A session lock does not survive a transaction pooler, so Neon must be
  reached through its *direct* connection string.
- **A failure never leaves half-loaded data.** The load is one transaction, and the index step
  does not run after a failed load. The app keeps serving the previous data.
- **Alerts** ([`alerts.py`](../../src/onco_research_ai/alerts.py)) are optional and never break
  the run:
  - healthchecks.io gets `/start`, then success or `/fail`. If no ping arrives at all (the
    schedule was disabled, or the runner never started), healthchecks.io raises the alarm
    itself. That covers GitHub's 60-day rule.
  - Telegram gets a short summary: downloads, changes by type, and indexing.
  - Secrets travel in URLs, so errors are logged without them.

### torch on CPU without losing the local GPU

`pyproject.toml` declares two extras that cannot be used together:

- **`cpu`**: torch `2.15.*+cpu` from the PyTorch CPU index. Used by servers and GitHub Actions
  (`uv sync --extra cpu`, then `uv run --no-sync`).
- **`gpu`**: torch from PyPI (CUDA).

With no extra, local development keeps the CUDA build from PyPI. Both pin the same torch version,
so the vectors indexed with the GPU and the CPU queries come from the same build line.

- CPU environment: 2.0 GB on disk, installed in 25 s. The CUDA environment is 6.5 GB.

### Configuration

- `DATABASE_URL`, `QDRANT_URL` and `QDRANT_API_KEY` override the local `POSTGRES_*` and
  `QDRANT_*` settings.
- Locally nothing changes.
- In GitHub they are Actions secrets; on Streamlit Cloud they will be app secrets.

## Results

A real run on 2026-12-21 against the live APIs and the local database, on CPU only:

- **Downloads:** ClinicalTrials.gov delta with 0 changes since 19 December; Europe PMC delta
  with 16 records; openFDA full with 48.
- **Load:** no meaningful change.
- **Index:** 0.6 s.

The whole run took **16 s**. The Telegram text it produced:

```
✅ OncoResearchAI · actualización 21/12/2026: OK (16 s)
Descargas: clinicaltrials delta 0 · europepmc delta 16 · openfda full 48
Cambios: ninguno
Indexado: 0 documentos (0 trozos), 0 borrados, 25297 en total
```

## Consequences

- **Cost:** €0, and a public `*.streamlit.app` URL with HTTPS.
- **Trade-offs we accept:**
  - The app sleeps after 12 h without visits, and the first visitor waits about a minute.
  - Neon wakes from zero in a second or two.
  - Every service runs on terms that may change. Hugging Face and Oracle both did in 2026.
- **Portability:** the same code still runs on a laptop with `docker compose`, or on any VPS. If
  a free tier disappears, moving costs a restore (`pg_dump` and a Qdrant snapshot), not a
  rewrite.
- **The worker must keep fitting a free runner.** It does today: a normal day is seconds, and a
  weekly full download is about 2–3 minutes.
- **The REST API and the MCP server are not deployed in v1.** Streamlit Cloud runs one process,
  so the UI will call the agent in-process (phase 6). Both stay in the repository for local use.
