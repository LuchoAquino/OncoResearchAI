# ADR 0002 — Incremental ingestion and change detection

- **Status:** accepted
- **Date:** 2026-12-21
- **Plan phases:** 1 and 2 of [the daily updates plan](../plans/2026-12-daily-updates-and-deploy.md)

## Context

The data has to refresh itself once a day so the app can be deployed as a living prototype.
Before this change, `make ingest` downloaded everything and `make load` emptied 11 tables and
reloaded them. That has two problems:

1. **Nothing knows what changed.** A user cannot see "3 new trials since yesterday", and the
   indexer has to re-embed all 25,000 chunks because it cannot tell which ones changed.
2. **Every refresh is all-or-nothing on the whole corpus.**

Downloading everything is actually cheap: about 80 seconds for the three daily sources. The
expensive parts are reloading and re-indexing. So the main value of "incremental" lies in the
load and indexing steps. Download watermarks are still used because they are cheap to add and
make the daily run lighter on the public APIs.

## Decision

### Download: watermark plus a weekly full snapshot

| Source | Daily download | Verified on 2026-12-21 |
|---|---|---|
| ClinicalTrials.gov | `filter.advanced=AREA[LastUpdatePostDate]RANGE[<since>,MAX]` | 32 of 3,798 trials changed in 7 days |
| Europe PMC | `AND UPDATE_DATE:[<since> TO *]` | 41 of 3,936 papers new or revised in 7 days. `FIRST_IDATE` only gives new ones (6); `INDEX_DATE` is ignored and returns everything. |
| openFDA labels | always full | 48 labels in one request: a date filter would save nothing |
| ChEMBL | not in the daily run | Unstable server, and its data is not loaded yet |

- The watermark is the start date of the last complete download minus **2 days of overlap**.
  The overlap absorbs the sources' publication lag (ClinicalTrials.gov does not publish at
  weekends). Downloading something twice is harmless because the load is an upsert.
- `--mode auto` makes a **full** download when the last full one is 7 or more days old.
  Otherwise it makes a **delta**. The full download is the safety net. It catches documents that
  stop matching the query, which a date filter can never return, and anything the
  `UPDATE_DATE` field might miss. `UPDATE_DATE` is recommended by the Europe PMC team on their
  developer forum but is not on the official help page.
- Manifests record `mode`, `since` and the source's own data date: ClinicalTrials.gov
  `dataTimestamp` and openFDA `last_updated`. The UI uses these to show how fresh the data is.
- An empty delta counts as a complete download ("nothing changed"). An empty full download does
  not, because the source cannot really have zero melanoma trials.
- Retention: raw downloads older than 30 days are deleted, except the last 2 full ones and
  anything after the newest full one.

### Load: upsert with a content hash, in one transaction

- Each record gets a `content_hash`, which is a SHA-256 of the validated record. If the hash
  has not changed, the row is not touched.
- The load applies, per source, the newest unapplied full download and then the deltas after
  it, in order. A new `applied_runs` table records what has been loaded.
- Meaningful changes are written to a new `changes` table, which feeds the "What's new" tab:

  | Change | Trigger |
  |---|---|
  | `new` | A trial, paper or label appears. |
  | `status_change` | A trial's status changes, e.g. RECRUITING → ACTIVE_NOT_RECRUITING. |
  | `phase_change` | A trial's phase changes. |
  | `results_posted` | A trial gets results. |
  | `preprint_published` | The published version arrives for a preprint we already had. It replaces the preprint. |
  | `label_updated` | An FDA label gets a new version. |
  | `removed` | A document disappears from a full snapshot. |

  A citation count going up is a real update to the row, but it is not a "change" worth
  showing.
- The first load into an empty database records no changes, because everything would be "new".
- **Safeguard:** a full snapshot with less than 90% of the current documents aborts the load. It
  almost certainly means the API failed, not that the documents vanished.
- **Quality gate:** the "error" checks from `quality/checks.py` (duplicates, impossible dates...)
  run inside the same transaction. If any count gets worse, everything rolls back and the load
  fails. The daily worker will alert on that.

## Deviations from the approved plan

1. **Hard delete instead of an `is_active` flag.** The `changes` table already keeps the history
   (`removed`, with the title). A flag would have to be added as a filter to every query, to the
   SQL agent's prompt and to the indexer, and forgetting it anywhere would show withdrawn
   documents.
2. **Link tables are rebuilt in full on every load, not partially.** The link tables are
   `trial_drugs`, `publication_drugs`, `label_drugs` and `trial_publications`. They are derived
   data and rebuilding them takes about 8 seconds. Partial updates would have to handle links in
   both directions; for example, a new paper can be cited by an old trial. That is exactly where
   subtle bugs hide. To support this, trials now store their `reference_pmids`.

## Results (2026-12-21, real data)

The first incremental load took the November database to today's data in **26 seconds**. The
quality gate passed. It found:

- **Trials:** 16 new, 54 status changes, 6 with results posted, 1 phase change.
- **Papers:** 56 new and 3 removed. Europe PMC re-indexed the 3 removed papers, and they no
  longer match the query; one of them is about lung cancer.
- **Labels:** 3 with a new version.

**Equivalence check:** loading the same raw data into an empty database gives exactly the same
content in all 8 tables (trials, papers, labels, interventions and the 4 link tables) as the
incremental history. `tests/test_load.py` repeats this check on synthetic data, together with
the safeguard, the quality gate and the preprint replacement.

## Consequences

- Schema changes now go through Alembic migrations (`0002`). `init_db()` applies them before
  loading.
- `make load` is incremental. `load --rebuild` empties and reloads everything; it is for
  development only.
- The `changes` table makes the "What's new" tab and the daily alert summary possible.
- Still to do: indexing is not incremental yet (phase 3).
