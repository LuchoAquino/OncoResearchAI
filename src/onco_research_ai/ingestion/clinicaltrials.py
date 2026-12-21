"""ClinicalTrials.gov API v2. Paginación por token opaco (`nextPageToken`).

Incremental: `filter.advanced=AREA[LastUpdatePostDate]RANGE[<desde>,MAX]` devuelve solo los
ensayos cuya ficha se actualizó desde esa fecha (comprobado: 32 de 3 798 en una semana).
"""

import logging
from collections.abc import Iterator
from datetime import date

import httpx

from onco_research_ai.ingestion.http import get_json
from onco_research_ai.ingestion.landscape import CONDITION

logger = logging.getLogger(__name__)

SOURCE = "clinicaltrials"
URL = "https://clinicaltrials.gov/api/v2/studies"
VERSION_URL = "https://clinicaltrials.gov/api/v2/version"
PAGE_SIZE = 200  # el máximo permitido es 1000; 200 mantiene cada respuesta manejable
SUPPORTS_DELTA = True


def params(since: date | None = None) -> dict:
    out = {"query.cond": CONDITION, "countTotal": "true", "pageSize": PAGE_SIZE}
    if since:
        out["filter.advanced"] = (
            f"AREA[LastUpdatePostDate]RANGE[{since.isoformat()},MAX]"
        )
    return out


def query_info(since: date | None = None) -> dict:
    return {"url": URL, **params(since)}


def source_meta(client: httpx.Client) -> dict:
    """`dataTimestamp`: cuándo publicó ClinicalTrials.gov por última vez sus datos."""
    return {"dataTimestamp": get_json(client, VERSION_URL).get("dataTimestamp")}


def count_records(page: dict) -> int:
    return len(page["studies"])


def iter_pages(
    client: httpx.Client, max_pages: int | None = None, since: date | None = None
) -> Iterator[dict]:
    base = params(since)
    token: str | None = None
    n = 0
    while True:
        page = get_json(
            client, URL, {**base, **({"pageToken": token} if token else {})}
        )
        yield page
        n += 1
        token = page.get("nextPageToken")
        if not token or (max_pages and n >= max_pages):
            break
