"""Europe PMC REST. Paginación por cursor (`cursorMark` / `nextCursorMark`).

Incremental: `UPDATE_DATE:[<desde> TO *]` trae los artículos nuevos Y los revisados (preprint que
se publica, abstract corregido). Comprobado: 41 de 3 936 en una semana. Alternativas descartadas:
`FIRST_IDATE` solo trae los nuevos (6 en esa semana) e `INDEX_DATE` se ignora (devuelve todo).
`UPDATE_DATE` no figura en la ayuda oficial; lo recomienda el equipo de Europe PMC en su foro.
Por eso la descarga completa semanal hace de red de seguridad.
"""

import logging
from collections.abc import Iterator
from datetime import date

import httpx

from onco_research_ai.ingestion.http import get_json
from onco_research_ai.ingestion.landscape import CONDITION, DRUGS, FIRST_YEAR, last_year

logger = logging.getLogger(__name__)

SOURCE = "europepmc"
URL = "https://www.ebi.ac.uk/europepmc/webservices/rest/search"
PAGE_SIZE = 500
SUPPORTS_DELTA = True


def build_query(since: date | None = None) -> str:
    """melanoma y algún fármaco en TÍTULO o ABSTRACT (no en cualquier parte del texto).

    Con búsqueda en texto completo la consulta devolvía ~70 000 artículos, casi todo ruido.
    """
    drugs = " OR ".join(DRUGS)
    query = (
        f"TITLE_ABS:{CONDITION} AND TITLE_ABS:({drugs}) AND HAS_ABSTRACT:y "
        f"AND PUB_YEAR:[{FIRST_YEAR} TO {last_year()}]"
    )
    if since:
        query += f" AND UPDATE_DATE:[{since.isoformat()} TO *]"
    return query


def query_info(since: date | None = None) -> dict:
    return {
        "url": URL,
        "query": build_query(since),
        "resultType": "core",
        "pageSize": PAGE_SIZE,
    }


def count_records(page: dict) -> int:
    return len(page["resultList"]["result"])


def iter_pages(
    client: httpx.Client, max_pages: int | None = None, since: date | None = None
) -> Iterator[dict]:
    params = {
        "query": build_query(since),
        "format": "json",
        "resultType": "core",  # "lite" no incluye el abstract
        "pageSize": PAGE_SIZE,
    }
    cursor = "*"  # "*" = empezar desde el principio
    n = 0
    while True:
        page = get_json(client, URL, {**params, "cursorMark": cursor})
        # La primera página se guarda aunque venga vacía: en un delta, "nada nuevo" es una
        # respuesta válida y la descarga debe quedar como completa.
        if not page["resultList"]["result"] and n > 0:
            break
        yield page
        if not page["resultList"]["result"]:
            break
        n += 1
        next_cursor = page.get("nextCursorMark")
        # en la última página la API devuelve el mismo cursor que le enviamos
        if not next_cursor or next_cursor == cursor or (max_pages and n >= max_pages):
            break
        cursor = next_cursor
