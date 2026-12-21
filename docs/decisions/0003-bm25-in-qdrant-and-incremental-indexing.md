# ADR 0003 — BM25 inside Qdrant and incremental indexing

- **Status:** accepted
- **Date:** 2026-12-21
- **Plan phase:** 3 of [the daily updates plan](../plans/2026-12-daily-updates-and-deploy.md)

## Context

With daily data updates, two parts of the search index stopped fitting:

1. **Dense vectors.** `retrieval.index` recreated the whole Qdrant collection and re-embedded all
   25,076 chunks. That takes about 6 minutes on the local GPU and much longer on a CPU server.
   Only a few hundred chunks change per day.
2. **BM25** was a separate index (`rank_bm25`) built from a scroll of the Qdrant chunks and saved
   as a pickle. It had to be rebuilt in full after every load. The API also kept all 25,000
   payloads in memory, so it kept serving stale data until it restarted.

## Decision

### BM25: Qdrant's full-text index with BM25 scoring (option A)

Three options were compared on the **frozen snapshot** of 2026-12-21
(`data/snapshots/2026-12-baseline`, restored as a separate collection). Every option searched
the same 25,076 chunks with the same 102 golden-set questions:

- **Pickle.** The current `rank_bm25` index.
- **A. Full-text index in Qdrant.** A `text` payload index with `scoring: true` (BM25,
  Qdrant ≥ 1.20), using the `word` tokenizer, lowercasing and our stopword list.
- **B. Sparse vectors in Qdrant.** Vectors with `modifier: idf`. The client computes the BM25
  term frequency with the old tokenizer, which keeps codes like "mk-3475" both whole and split
  into parts.
- **C. Postgres full-text search.** Discarded without measuring: `ts_rank` is not BM25, and the
  payload filters would have to be duplicated outside Qdrant.

| Configuration | R@1 | R@5 | R@10 | MRR@10 | code names R@5 | Spanish R@5 | s/question |
|---|---|---|---|---|---|---|---|
| Pickle · BM25 alone | 0.54 | 0.72 | 0.79 | 0.63 | 0.67 | 0.48 | 0.15 |
| **A** · BM25 alone | 0.62 | **0.80** | 0.85 | 0.71 | **0.83** | 0.62 | 0.01 |
| B · BM25 alone | 0.54 | 0.73 | 0.80 | 0.63 | 0.72 | 0.48 | 0.01 |
| Pickle · hybrid + reranker (production) | 0.75 | 0.87 | 0.88 | 0.81 | 0.94 | 0.74 | 2.16 |
| **A** · hybrid + reranker (production) | 0.75 | **0.88** | 0.89 | 0.81 | 0.94 | **0.76** | 2.75* |
| B · hybrid + reranker | 0.75 | 0.87 | 0.88 | 0.80 | 0.94 | 0.74 | 3.17* |

The raw numbers per question type are in `eval/reports/bm25_options_2026-12-21.json`.

\* These times include the GPU being shared with an indexing job during the measurement. BM25 by
itself went from 0.15 s to 0.01 s per query.

**Decision rule** (set in the plan before measuring): pick the simplest option whose overall
R@5 drops by no more than 0.02 and whose code-name R@5 drops by no more than 0.05. Option A
improves both, and it is also the simplest:

- Qdrant maintains the index itself as chunks are inserted or deleted. No code builds it.
- The average chunk length is computed by Qdrant.
- Payload filters are exactly the same as for dense search.
- Nothing is held in API memory, and the API always sees the current data.

Its `word` tokenizer splits "MK-3475" into "mk" and "3475" and loses the whole code. Even so, it
does better on code-name questions than the old tokenizer, which kept the code and its parts.
The pickle, `rank-bm25` and the `make bm25` target are removed.

### Indexing: per-document reconciliation

- **The new `indexed_docs` table** (migration 0003) stores one `doc_hash` per document and
  collection. The hash covers the document's `content_hash` from the load, the drugs linked to
  it and a `CHUNKING_VERSION`. Together these cover everything that goes into the chunk text or
  its payload.
- **`index.sync()`** compares those hashes with Postgres:
  - New or changed documents: their old chunks are deleted (the new `doc_id` payload index
    makes this cheap) and only their new chunks are embedded.
  - Documents that are gone: their chunks are deleted.
- **Congress PDF chunks** (`source=congress`) are never touched: they are not in
  `indexed_docs`.
- **Progress is committed every 400 documents.** An interrupted run is completed by the next
  one. The first real run proved this: an oversized upsert failed, and nothing was marked as
  indexed. Upserts now go in batches of 256 points, below Qdrant's 32 MB request limit.
- `--full` still recreates the collection. Use it when `CHUNKING_VERSION` or the embedding
  model changes. Congress PDFs then have to be re-indexed with `make pdfs`.

## Results

These runs used the real data of 2026-12-21:

| Run | Documents | Chunks | Time |
|---|---|---|---|
| First sync of the existing collection (`indexed_docs` was empty, so everything was re-embedded; GPU shared with the evaluation) | 7,737 | 25,297 | 8.8 min |
| Orphan sweep: the 3 papers removed in the load (ADR 0002) were still indexed | 3 deleted | — | 2.2 s |
| A day without changes | 0 | 0 | 2.2 s |
| Simulated busy day on **CPU only** (`CUDA_VISIBLE_DEVICES=""`, 12 cores) | 300 | 702 | 28 s |

**After the switch, on the live and updated collection** (today's data, option A, hybrid +
reranker), the scores are R@1 0.76, R@5 **0.88**, R@10 0.89 and MRR 0.82. That is 0.94 on code
names and 0.76 in Spanish, at 2.06 s per question. Quality holds with the new data.

A real day brings roughly 5–40 changed trials and papers (ADR 0002), so the daily indexing
should take well under the simulated 300-document case, even on a 4-vCPU server.

The orphan sweep came from that first real run. Chunks of documents that `indexed_docs` never
knew about, such as the removed papers, have to be found too. On every sync, the indexer reads
the `doc_id` of all points (about 1 s) and deletes trial, publication and label chunks whose
document is no longer in Postgres. Congress chunks are left alone.

## Consequences

- The daily worker runs `index` (incremental) after `load`. The API sees the result
  immediately, for both dense and BM25 search.
- Indexing on the CPU server becomes viable: the daily change is a few hundred chunks.
- The MedCPT collection (comparison only) is not kept up to date daily. `make index-medcpt`
  syncs it on demand.
- `golden_set.py` now reads chunks from Qdrant instead of the pickle.
