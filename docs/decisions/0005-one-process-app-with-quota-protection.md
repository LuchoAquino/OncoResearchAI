# ADR 0005 — One-process app on Streamlit Cloud, with quota protection

- **Status:** accepted (deployment pending: plan phase 7)
- **Date:** 2026-12-21
- **Plan phase:** 6 (revised by section 4 of [the plan](../plans/2026-12-daily-updates-and-deploy.md))

## Context

[ADR 0004](0004-free-hosting-and-daily-worker.md) moved the deployment to free tiers:

- the interface goes on Streamlit Community Cloud;
- the data goes on Neon and Qdrant Cloud.

Three things had to change for that.

1. **One process.** Until now the interface only talked to the REST API, which ran as a second
   process. Streamlit Cloud runs a single process.
2. **The LLM quota is shared with everyone.** A public link can spend the free Groq quota in
   minutes. That would also cut off the owner's own use.

   The Groq response headers show what the free tier really gives `gpt-oss-120b`: **100
   requests a day**, not the 1,000 that the old note in the model card said. A question takes
   about 3 LLM calls (plan, answer, sometimes a rewrite). So Groq alone covers about 33
   questions a day, and after that the agent falls back to Gemini.
3. **Installation.** Streamlit Cloud does not take the `cpu` extra from `uv.lock`, so it would
   install the CUDA build of torch, about 3 GB more.

## Decision

### The interface works with or without the API

[`service.py`](../../src/onco_research_ai/service.py) holds what the app offers, with no HTTP
in it: queries, search, models, and the agent with its protections.

- **REST API:** now a thin layer over the service.
- **Interface:** chooses its path with `API_URL`.
  - **Empty** (the default, and on Streamlit Cloud): it calls the service in the same process.
    Results go through a JSON round trip, so both paths return identical data.
  - **Set:** it goes through HTTP and forwards the visitor's IP, as before.

On Streamlit Cloud the package is not installed, so the interface adds `src/` to the import
path. The API and the MCP server are not deployed, but they still work locally.

### Protections in public mode (`PUBLIC_MODE=true`)

- **Questions per person per day** (`ASK_LIMIT_PER_USER`, default 10), plus a **daily cap for
  the whole app** (`ASK_LIMIT_GLOBAL`, default **60**). 60 leaves room for Groq's ~33 questions
  and for Gemini as the fallback. The plan assumed about 150, based on the wrong Groq figure.
  - Counted in Postgres (`ask_usage`, migration 0005).
  - A transaction advisory lock serialises the check and the increment, so the global cap
    cannot be overshot. It also works through a transaction pooler.
  - A failed answer gives the question back.
  - The day is UTC.
- **The person is a hash** of their IP with a secret (`RATE_LIMIT_SALT`). The IP is never stored.
  - With no secret set, a random one is made per process, so the per-person counts reset when
    the app restarts. The global cap still holds.
  - When no IP is known (localhost), everyone shares one bucket. A random id per session would
    let anyone reset their limit by reloading the page. Testing showed this bug before the fix.
- **Answer cache** (`answer_cache`):
  - **Key:** the normalised question (case, spaces and trailing punctuation), the model, and the
    data version (the end of the last successful daily update). Each update therefore retires
    the old answers.
  - **Cost:** a cached answer is free. It spends no LLM call and no question from the limit,
    so the examples keep working when the limit is reached.
  - **Not cached:** answers from a fallback model, so a weaker answer does not stick.
- **No Ollama.** The local model is neither shown nor tried. There is no GPU or Ollama server
  in the cloud.
- **The agent's SQL** already ran in a read-only transaction with a 5 s timeout and a validated
  `SELECT` (sqlglot). A read-only database role would add little, and the app needs to write its
  two tables anyway.

### Installation

`scripts/streamlit_requirements.py` (`make requirements`) writes `app/requirements.txt` from
`uv.lock`:

- with the `cpu` extra;
- with torch pinned to the exact URL of its CPU wheel for Linux x86-64 and Python 3.12. That
  avoids depending on how Streamlit treats extra indexes.

Streamlit Cloud prefers a dependency file next to the entry point over the root `uv.lock`. CI
fails if the file falls out of sync with the lock.

### Secrets

On Streamlit Cloud, `st.secrets` is read at start-up. Its top-level keys become settings, and
environment variables take precedence. The keys are listed in
[`.streamlit/secrets.toml.example`](../../.streamlit/secrets.toml.example).

## Verification (2026-12-21)

The app ran as Streamlit Cloud would run it:

- a clean Python 3.12 environment, installed only from `app/requirements.txt` (25 s, 2.0 GB,
  torch `2.15.0+cpu`), with the package not installed;
- `PUBLIC_MODE=true` and a limit of 2;
- the local database.

| Check | Result |
|---|---|
| Model list | Groq and Gemini only |
| Counter | "2 of 2 questions left today" |
| A real question (SQL route) | Answered, citations verified, counter at 1 |
| The same question rephrased (case, spacing) | Answered from the cache at once; no Groq call (its counter did not move); counter still 1 |
| A new question with the limit used up | Refused before any LLM call |
| The question box when the limit is used up | Disabled, with the reason |
| Cached examples after the limit | Still answered |
| Memory with the models loaded | 1.32 GB RSS: above the ~1 GB Streamlit guarantees, under its ~2.7 GB ceiling. To watch in phase 7; plan B is ONNX. |

Tests in `tests/test_service.py` use a fake agent and a throwaway database. They cover:

- the cache;
- both limits;
- the refund after a failure;
- no caching of fallback answers;
- the IP never being stored;
- no limits in local mode;
- hiding the local model.

## Consequences

- **Each visitor gets 10 questions a day** in public mode, and the app gets 60. Most demo
  traffic repeats the examples, which the cache serves for free.
- **Limits are per IP.** An office behind one IP shares one budget. Someone who changes IP can
  get more questions, but the global cap still protects the quota.
- **The LLM usage counters** in the sidebar (`data/llm_usage.json`) live on the container's
  disk, so they reset when Streamlit Cloud restarts the app. The quotas reported by Groq come
  from its headers and stay accurate.
- **Startup:** the first visit after the app sleeps waits for imports and model loading, about
  20–30 s more than locally.
