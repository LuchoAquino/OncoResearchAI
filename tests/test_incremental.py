"""Ingesta incremental: filtros por fecha, marca de agua, elección de modo y retención."""

import json
from datetime import UTC, date, datetime
from pathlib import Path

import httpx

from onco_research_ai.ingestion import __main__ as cli
from onco_research_ai.ingestion import clinicaltrials, europepmc, openfda
from onco_research_ai.ingestion.http import make_client
from onco_research_ai.ingestion.raw_store import (
    choose_mode,
    latest_complete_run,
    prune_runs,
    read_manifest,
    save_run,
    watermark,
)


def client_for(handler) -> httpx.Client:
    return make_client(transport=httpx.MockTransport(handler))


def fake_run(root: Path, name: str, mode: str = "full", status: str = "complete"):
    """Una carpeta de descarga con su manifiesto; `name` = fecha-hora (20261201T060000Z)."""
    d = root / "demo" / name
    d.mkdir(parents=True)
    started = datetime.strptime(name, "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC)
    (d / "manifest.json").write_text(
        json.dumps({"mode": mode, "status": status, "started_at": started.isoformat()})
    )
    return d


# ---------- filtros por fecha en los conectores ----------


def test_clinicaltrials_delta_filters_by_last_update_post_date():
    seen = []

    def handler(request):
        seen.append(dict(request.url.params))
        return httpx.Response(200, json={"studies": []})

    with client_for(handler) as client:
        list(clinicaltrials.iter_pages(client, since=date(2026, 12, 14)))
        list(clinicaltrials.iter_pages(client))
    assert seen[0]["filter.advanced"] == "AREA[LastUpdatePostDate]RANGE[2026-12-14,MAX]"
    assert "filter.advanced" not in seen[1]  # sin `since`: descarga completa


def test_europepmc_delta_adds_update_date_and_keeps_empty_first_page():
    seen = []

    def handler(request):
        seen.append(request.url.params["query"])
        return httpx.Response(200, json={"resultList": {"result": []}})

    with client_for(handler) as client:
        pages = list(europepmc.iter_pages(client, since=date(2026, 12, 14)))
    assert seen[0].endswith("AND UPDATE_DATE:[2026-12-14 TO *]")
    assert "PUB_YEAR" in seen[0]  # el alcance de siempre se mantiene
    assert len(pages) == 1  # "nada nuevo" queda guardado como una página vacía


def test_empty_delta_is_complete_but_empty_full_is_not(tmp_path):
    empty = [{"resultList": {"result": []}}]
    count = europepmc.count_records
    delta = save_run("epmc", {}, empty, count, root=tmp_path, mode="delta")
    full = save_run("epmc2", {}, empty, count, root=tmp_path, mode="full")
    assert read_manifest(delta)["status"] == "complete"
    assert read_manifest(full)["status"] == "partial"


def test_manifest_records_mode_since_and_source_meta(tmp_path):
    run = save_run(
        "demo",
        {},
        [{"studies": [1]}],
        lambda p: 1,
        root=tmp_path,
        mode="delta",
        since=date(2026, 12, 19),
        source_meta={"dataTimestamp": "2026-12-18T10:00:05"},
    )
    m = read_manifest(run)
    assert (m["mode"], m["since"]) == ("delta", "2026-12-19")
    assert m["source_meta"] == {"dataTimestamp": "2026-12-18T10:00:05"}


# ---------- marca de agua y elección de modo ----------


def test_watermark_is_last_complete_run_minus_overlap(tmp_path):
    assert watermark("demo", root=tmp_path) is None
    fake_run(tmp_path, "20261210T060000Z")
    fake_run(tmp_path, "20261220T060000Z", mode="delta")
    fake_run(tmp_path, "20261221T060000Z", mode="delta", status="partial")  # no cuenta
    assert watermark("demo", root=tmp_path) == date(2026, 12, 18)


def test_old_manifests_without_mode_count_as_full(tmp_path):
    d = tmp_path / "demo" / "20261112T144035Z"
    d.mkdir(parents=True)
    (d / "manifest.json").write_text(
        '{"status": "complete", "started_at": "2026-11-12T14:40:35+00:00"}'
    )
    assert latest_complete_run("demo", root=tmp_path, mode="full") == d


def test_choose_mode(tmp_path):
    today = date(2026, 12, 21)
    # sin nada previo: completa, aunque se pida delta
    assert choose_mode("demo", "delta", True, tmp_path, today) == ("full", None)
    fake_run(tmp_path, "20261216T060000Z")  # completa de hace 5 días
    fake_run(tmp_path, "20261220T060000Z", mode="delta")
    assert choose_mode("demo", "auto", True, tmp_path, today) == (
        "delta",
        date(2026, 12, 18),
    )
    # la completa cumple 7 días: toca otra completa
    assert choose_mode("demo", "auto", True, tmp_path, date(2026, 12, 23))[0] == "full"
    # pedir delta lo fuerza aunque la completa sea vieja; full o sin soporte, completa
    assert (
        choose_mode("demo", "delta", True, tmp_path, date(2026, 12, 23))[0] == "delta"
    )
    assert choose_mode("demo", "full", True, tmp_path, today) == ("full", None)
    assert choose_mode("demo", "auto", False, tmp_path, today) == ("full", None)


def test_history_from_postgres_when_disk_is_empty(tmp_path):
    """Worker en GitHub Actions: el disco empieza vacío y la historia viene de applied_runs."""
    today = date(2026, 12, 21)
    applied = [("20261216T060000Z", "full"), ("20261220T060000Z", "delta")]
    assert watermark("demo", tmp_path, applied) == date(2026, 12, 18)
    assert choose_mode("demo", "auto", True, tmp_path, today, applied) == (
        "delta",
        date(2026, 12, 18),
    )
    assert (
        choose_mode("demo", "auto", True, tmp_path, date(2026, 12, 23), applied)[0]
        == "full"
    )
    # lo que hay en disco y aún no se cargó también cuenta
    fake_run(tmp_path, "20261221T060000Z", mode="delta")
    assert watermark("demo", tmp_path, applied) == date(2026, 12, 19)


# ---------- retención ----------


def test_prune_keeps_recent_full_runs_and_their_deltas(tmp_path):
    old_full = fake_run(tmp_path, "20260901T060000Z")
    old_delta = fake_run(tmp_path, "20260902T060000Z", mode="delta")
    full_2 = fake_run(tmp_path, "20261001T060000Z")
    delta_2 = fake_run(tmp_path, "20261002T060000Z", mode="delta")
    full_3 = fake_run(tmp_path, "20261101T060000Z")
    after_last_full = fake_run(tmp_path, "20261102T060000Z", mode="delta")
    cut = tmp_path / "demo" / "20260903T060000Z"  # cortada: sin manifiesto
    cut.mkdir()

    removed = prune_runs("demo", root=tmp_path, now=datetime(2026, 12, 21, tzinfo=UTC))
    assert set(removed) == {old_full, old_delta, delta_2, cut}
    for kept in (full_2, full_3, after_last_full):  # 2 últimas completas + su delta
        assert kept.exists()


# ---------- línea de comandos ----------


def test_all_means_daily_sources_without_chembl(tmp_path, monkeypatch):
    called = []

    def fake_run_source(client, name, mode, root, max_pages=None):
        called.append((name, mode))
        return fake_run(tmp_path, f"2026122{len(called)}T060000Z")

    monkeypatch.setattr(cli, "run_source", fake_run_source)
    cli.main(["all", "--mode", "delta", "--out", str(tmp_path)])
    assert called == [("ctgov", "delta"), ("epmc", "delta"), ("openfda", "delta")]


def test_openfda_is_always_full():
    assert openfda.SUPPORTS_DELTA is False
    assert clinicaltrials.SUPPORTS_DELTA and europepmc.SUPPORTS_DELTA
