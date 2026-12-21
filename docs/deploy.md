# Deployment and operations

How the free public version runs, how to deploy your own copy, and how to check it is healthy.
Live app: <https://oncoresearchai.streamlit.app>. Why these services:
[ADR 0004](decisions/0004-free-hosting-and-daily-worker.md) and
[ADR 0005](decisions/0005-one-process-app-with-quota-protection.md).

| Piece | Service (free tier) | Role |
|---|---|---|
| Database | [Neon](https://neon.com) | Trials, articles, FDA labels, changes, run log, question limits, answer cache |
| Search index | [Qdrant Cloud](https://cloud.qdrant.io) | `chunks_minilm`: vectors and the BM25 text index |
| Daily update | GitHub Actions | [`daily-update.yml`](../.github/workflows/daily-update.yml), 05:23 UTC |
| App | [Streamlit Community Cloud](https://share.streamlit.io) | Interface and agent in one process |
| Alerts | [healthchecks.io](https://healthchecks.io) and a Telegram bot | Failed or missing runs, daily summary |

Secrets never go into git. They live in `.env.cloud` on your machine (ignored by git), in
GitHub *Secrets* and in Streamlit *Secrets*.

## Deploy your own copy

About 45 minutes. No service asks for a card.

1. **Local data.** Follow "How to run it" in the [README](../README.md) so your machine has the
   data and the indexes. Then run `cp .env.cloud.example .env.cloud`; you fill it in as you go.
2. **GitHub.** The repository must be **public**, because Actions minutes are unlimited only for
   public repos. Scheduled jobs run only on the default branch (`main`).
3. **Neon.**
   - Create a project in an EU region with Postgres 16 or newer.
   - In *Connect*, turn **Connection pooling off**: the host must not contain `-pooler`, because
     the worker's lock needs a direct connection.
   - Put the connection string in `DATABASE_URL`. Keep it as Neon gives it, including
     `&channel_binding=require`.
   - Do not `source` `.env.cloud` from a shell: the `&` breaks the line. The `make cloud-*`
     commands read the file safely.
4. **Qdrant Cloud.**
   - Create a free cluster, version 1.20 or newer (needed for BM25).
   - Copy the endpoint (ending in `:6333`) into `QDRANT_URL`.
   - Create an API key and put it in `QDRANT_API_KEY`.
5. **Copy the data**, once:
   - `make cloud-seed` copies Postgres and the 25k search points. It leaves any part that already
     has data untouched; `FORCE=1` replaces it.
   - `make cloud-check` verifies everything.
6. **Telegram.**
   - Create a bot with @BotFather and put its token in `TELEGRAM_BOT_TOKEN`.
   - Open the bot in Telegram and press *Start*.
   - Run `make telegram-chat-id` and put the result in `TELEGRAM_CHAT_ID`.
7. **healthchecks.io.**
   - Create a check with schedule *Cron* `23 5 * * *`, time zone UTC and a 3-hour grace time.
   - Put its ping URL in `HC_PING_URL`.
   - Add a Telegram or email integration so a run that never starts still reaches you.
   - Test the alerts with `make cloud-check ALERTS=1`.
8. **GitHub Secrets** (*Settings → Secrets and variables → Actions*):
   - add `DATABASE_URL`, `QDRANT_URL`, `QDRANT_API_KEY`, `HC_PING_URL`, `TELEGRAM_BOT_TOKEN` and
     `TELEGRAM_CHAT_ID`;
   - start a first run by hand: *Actions → Actualización diaria → Run workflow*.
9. **Streamlit Community Cloud.**
   - Create an app from the repo with branch `main` and main file `app/streamlit_app.py`.
   - In *Advanced settings*, choose **Python 3.12**.
   - Fill the secrets from [`.streamlit/secrets.toml.example`](../.streamlit/secrets.toml.example):
     Neon and Qdrant values, Groq and Gemini keys, and a random `RATE_LIMIT_SALT`
     (`python3 -c "import secrets; print(secrets.token_hex(32))"`).
   - The app installs from `app/requirements.txt`. Run `make requirements` after changing
     dependencies; CI fails if you forget.

## Check that everything works

**Once, after deploying**

- [ ] `make cloud-check` ends with "Todo listo" (all checks passed).
- [ ] The manual run of *Actualización diaria* is green, and a summary arrived on Telegram.
- [ ] The app shows "Data updated" with today's date and offers only Groq and Gemini.
- [ ] The app shows "10 of 10 questions left today".
- [ ] An example question is answered with citations. Asking it again shows "answered before"
      and does not use up a question.
- [ ] The *What's new* tab lists changes.

**Every day, automatically.** The deployment is done when the following has held for three days
in a row:

- [ ] the scheduled run in *Actions* is green;
- [ ] its summary arrived on Telegram;
- [ ] the healthchecks.io check is green;
- [ ] the "Data updated" date in the app moves forward.

On a normal day, nothing needs doing. Silence from Telegram plus a red check on healthchecks.io
means something is wrong: see the table below.

## Troubleshooting

| Symptom | Likely cause | What to do |
|---|---|---|
| The app takes about a minute to open | It slept after 12 hours without visits | Normal on the free tier |
| The app restarts or says "over its resource limits" | Memory: about 1.3 GB with the models loaded | Reboot it from *Manage app*; if it repeats, move the models to ONNX |
| A run fails with `LoadError` (quality gate) | The download looked worse than the data already loaded | Nothing was saved and the app keeps yesterday's data. Read the run log; the next run usually recovers |
| No summary and the check is red, but no failed run | GitHub disabled the schedule after 60 days without commits | *Actions → Actualización diaria → Enable workflow* |
| "No questions left today" for everyone | The app-wide daily limit (60) was reached | It resets at 00:00 UTC; raise `ASK_LIMIT_GLOBAL` in the secrets |
| `make cloud-check` fails on "direct connection" | The connection string has `-pooler` | Copy it again from Neon with pooling off |
| Qdrant Cloud cluster suspended | A week without use | Should not happen while the daily job runs; resume it from the console |
