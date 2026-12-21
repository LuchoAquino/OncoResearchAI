"""Carga incremental contra un Postgres de verdad (base temporal; se salta sin Postgres).

Las descargas crudas son sintéticas pero con la forma real de cada API.
"""

import json
from pathlib import Path

import pytest
from conftest import postgres_up
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from onco_research_ai.storage.load import LoadError, load_all
from onco_research_ai.storage.models import AppliedRun, Change, Trial

pytestmark = pytest.mark.skipif(not postgres_up(), reason="Postgres no disponible")


# ---------------------------------------------------------------- datos sintéticos
def study(
    nct,
    title="A trial",
    status="RECRUITING",
    phases=("PHASE3",),
    drug="Pembrolizumab",
    refs=(),
    results=False,
    start="2024-01",
    end="2027-01",
    updated="2026-12-01",
):
    return {
        "protocolSection": {
            "identificationModule": {"nctId": nct, "briefTitle": title},
            "statusModule": {
                "overallStatus": status,
                "startDateStruct": {"date": start},
                "completionDateStruct": {"date": end},
                "lastUpdatePostDateStruct": {"date": updated},
            },
            "designModule": {"studyType": "INTERVENTIONAL", "phases": list(phases)},
            "descriptionModule": {"briefSummary": f"Summary of {title}."},
            "conditionsModule": {"conditions": ["Melanoma"]},
            "sponsorCollaboratorsModule": {
                "leadSponsor": {"name": "Acme", "class": "INDUSTRY"}
            },
            "armsInterventionsModule": {
                "interventions": [{"name": drug, "type": "DRUG"}]
            },
            "referencesModule": {"references": [{"pmid": p} for p in refs]},
        },
        "hasResults": results,
    }


def pub(
    id_,
    title,
    source="MED",
    abstract="Nivolumab in melanoma.",
    doi=None,
    pmid=None,
    year=2025,
):
    return {
        "id": id_,
        "source": source,
        "pmid": pmid,
        "doi": doi,
        "title": title,
        "abstractText": abstract,
        "pubYear": str(year),
        "firstIndexDate": "2026-12-01",
    }


def label(set_id, version=1, brand="Opdivo"):
    return {
        "set_id": set_id,
        "version": str(version),
        "effective_time": "20261201",
        "openfda": {"brand_name": [brand], "generic_name": ["nivolumab"]},
        "indications_and_usage": ["Melanoma."],
    }


PAGE_KEY = {
    "clinicaltrials": lambda recs: {"studies": recs},
    "europepmc": lambda recs: {"resultList": {"result": recs}},
    "openfda": lambda recs: {"results": recs},
}


def make_run(root: Path, source: str, name: str, records: list, mode="full") -> Path:
    d = root / source / name
    d.mkdir(parents=True)
    (d / "page_0001.json").write_text(json.dumps(PAGE_KEY[source](records)))
    (d / "manifest.json").write_text(
        json.dumps(
            {
                "mode": mode,
                "status": "complete",
                "n_records": len(records),
                "started_at": "2026-12-01T00:00:00+00:00",
                "source_meta": {},
            }
        )
    )
    return d


def base(root: Path, n_trials=10):
    """Foto completa de partida: n ensayos, 2 artículos (uno es un preprint), 1 ficha."""
    trials = [study(f"NCT{i:08d}", f"Trial {i}") for i in range(1, n_trials + 1)]
    trials[0] = study("NCT00000001", "Trial 1", refs=["111"])
    make_run(root, "clinicaltrials", "20261201T000000Z", trials)
    make_run(
        root,
        "europepmc",
        "20261201T000000Z",
        [
            pub("111", "Result paper", pmid="111"),
            pub(
                "PPR9",
                "Preprint on relatlimab",
                source="PPR",
                abstract="Relatlimab in NCT00000002.",
            ),
        ],
    )
    make_run(root, "openfda", "20261201T000000Z", [label("L1")])
    return trials


def changes(engine) -> set[tuple]:
    with Session(engine) as s:
        return {
            (c.entity_id, c.change_type, c.old_value, c.new_value)
            for c in s.scalars(select(Change))
        }


def dump(engine) -> dict:
    """Contenido comparable de la base (sin marcas de tiempo, ids internos ni procedencia)."""
    q = {
        "trials": "select nct_id, overall_status, phases, has_results, reference_pmids from trials",
        "pubs": "select id, title, doi from publications",
        "labels": "select set_id, version from labels",
        "trial_drugs": "select nct_id, d.canonical_name from trial_drugs join drugs d on d.id = drug_id",
        "pub_drugs": "select publication_id, d.canonical_name, in_title from publication_drugs join drugs d on d.id = drug_id",
        "label_drugs": "select set_id, d.canonical_name from label_drugs join drugs d on d.id = drug_id",
        "trial_pubs": "select nct_id, publication_id, link_type from trial_publications",
        "interventions": "select nct_id, name from trial_interventions",
    }
    with engine.connect() as c:
        return {k: sorted(map(tuple, c.execute(text(v)).all())) for k, v in q.items()}


# ---------------------------------------------------------------- tests
def test_first_load_fills_tables_and_links_without_logging_changes(empty_db, tmp_path):
    base(tmp_path)
    summary = load_all(root=tmp_path, engine=empty_db)
    d = dump(empty_db)
    assert len(d["trials"]) == 10 and len(d["pubs"]) == 2
    assert ("NCT00000001", "pembrolizumab") in d["trial_drugs"]
    assert ("NCT00000001", "MED:111", "trial_reference") in d["trial_pubs"]
    assert ("NCT00000002", "PPR:PPR9", "abstract_mention") in d["trial_pubs"]
    assert ("L1", "nivolumab") in d["label_drugs"]
    assert changes(empty_db) == set()  # base vacía: todo sería "nuevo"; no se anota
    assert summary["clinicaltrials"]["new"] == 10


def test_nothing_pending_and_identical_full_change_nothing(empty_db, tmp_path):
    trials = base(tmp_path)
    load_all(root=tmp_path, engine=empty_db)
    assert load_all(root=tmp_path, engine=empty_db) == {}  # nada pendiente
    make_run(tmp_path, "clinicaltrials", "20261208T000000Z", trials)
    summary = load_all(root=tmp_path, engine=empty_db)
    assert summary["clinicaltrials"].get("updated", 0) == 0
    assert changes(empty_db) == set()


def test_delta_detects_meaningful_changes(empty_db, tmp_path):
    base(tmp_path)
    load_all(root=tmp_path, engine=empty_db)
    make_run(
        tmp_path,
        "clinicaltrials",
        "20261202T000000Z",
        [
            study("NCT00000003", "Trial 3", status="ACTIVE_NOT_RECRUITING"),
            study("NCT00000004", "Trial 4", phases=("PHASE2", "PHASE3"), results=True),
            study("NCT00000099", "Brand new trial", drug="Relatlimab"),
        ],
        mode="delta",
    )
    make_run(tmp_path, "openfda", "20261202T000000Z", [label("L1", version=2)])
    load_all(root=tmp_path, engine=empty_db)
    assert changes(empty_db) == {
        ("NCT00000003", "status_change", "RECRUITING", "ACTIVE_NOT_RECRUITING"),
        ("NCT00000004", "phase_change", "PHASE3", "PHASE2, PHASE3"),
        ("NCT00000004", "results_posted", None, None),
        ("NCT00000099", "new", None, None),
        ("L1", "label_updated", "1", "2"),
    }
    assert ("NCT00000099", "relatlimab") in dump(empty_db)["trial_drugs"]


def test_published_version_replaces_preprint(empty_db, tmp_path):
    base(tmp_path)
    load_all(root=tmp_path, engine=empty_db)
    make_run(
        tmp_path,
        "europepmc",
        "20261202T000000Z",
        [
            pub(
                "222",
                "Preprint on Relatlimab!",
                pmid="222",
                abstract="Relatlimab in NCT00000002.",
            ),
        ],
        mode="delta",
    )
    load_all(root=tmp_path, engine=empty_db)
    d = dump(empty_db)
    assert [p[0] for p in d["pubs"]] == ["MED:111", "MED:222"]
    assert ("NCT00000002", "MED:222", "abstract_mention") in d["trial_pubs"]
    assert changes(empty_db) == {
        ("MED:222", "preprint_published", "PPR:PPR9", "MED:222")
    }
    # y un preprint que llega DESPUÉS de su versión publicada no la desplaza
    make_run(
        tmp_path,
        "europepmc",
        "20261203T000000Z",
        [
            pub("PPR10", "Result paper", source="PPR"),
        ],
        mode="delta",
    )
    load_all(root=tmp_path, engine=empty_db)
    assert [p[0] for p in dump(empty_db)["pubs"]] == ["MED:111", "MED:222"]


def test_full_run_removes_missing_documents(empty_db, tmp_path):
    trials = base(tmp_path)
    load_all(root=tmp_path, engine=empty_db)
    make_run(
        tmp_path, "clinicaltrials", "20261208T000000Z", trials[:-1]
    )  # falta 1 de 10
    load_all(root=tmp_path, engine=empty_db)
    assert len(dump(empty_db)["trials"]) == 9
    assert ("NCT00000010", "removed", None, None) in changes(empty_db)


def test_suspiciously_small_full_run_is_rejected_and_nothing_is_saved(
    empty_db, tmp_path
):
    trials = base(tmp_path)
    load_all(root=tmp_path, engine=empty_db)
    make_run(tmp_path, "clinicaltrials", "20261208T000000Z", trials[:5])
    with pytest.raises(LoadError, match="solo contiene 5 de los 10"):
        load_all(root=tmp_path, engine=empty_db)
    with Session(empty_db) as s:  # rollback: ni ensayos borrados ni descarga marcada
        assert s.query(Trial).count() == 10
        assert "20261208T000000Z" not in set(s.scalars(select(AppliedRun.run_name)))


def test_quality_gate_rolls_back_a_load_that_adds_impossible_rows(empty_db, tmp_path):
    base(tmp_path)
    load_all(root=tmp_path, engine=empty_db)
    make_run(
        tmp_path,
        "clinicaltrials",
        "20261202T000000Z",
        [
            study(
                "NCT00000050", "Ends before it starts", start="2025-01", end="2024-01"
            ),
        ],
        mode="delta",
    )
    with pytest.raises(LoadError, match="Puerta de calidad"):
        load_all(root=tmp_path, engine=empty_db)
    assert "NCT00000050" not in {t[0] for t in dump(empty_db)["trials"]}


def test_incremental_history_ends_in_the_same_state_as_a_fresh_load(empty_db, tmp_path):
    """Riesgo #3 del plan: base + deltas debe dejar la base igual que cargar el estado final."""
    trials = base(tmp_path)
    load_all(root=tmp_path, engine=empty_db)
    delta_trials = [
        study("NCT00000001", "Trial 1", status="COMPLETED", refs=["111", "333"]),
        study("NCT00000099", "New trial", drug="Dabrafenib"),
    ]
    delta_pubs = [
        pub("333", "Third paper on trametinib", pmid="333", doi="10.1/x"),
        pub(
            "222",
            "Preprint on Relatlimab!",
            pmid="222",
            abstract="Relatlimab in NCT00000002.",
        ),
    ]
    make_run(tmp_path, "clinicaltrials", "20261202T000000Z", delta_trials, mode="delta")
    make_run(tmp_path, "europepmc", "20261202T000000Z", delta_pubs, mode="delta")
    load_all(root=tmp_path, engine=empty_db)
    incremental = dump(empty_db)

    # El mismo estado final, como una única foto completa, en una carpeta nueva.
    fresh_root = tmp_path / "fresh"
    final_trials = [delta_trials[0], *trials[1:], delta_trials[1]]
    final_pubs = [pub("111", "Result paper", pmid="111"), *delta_pubs]
    make_run(fresh_root, "clinicaltrials", "20261202T000000Z", final_trials)
    make_run(fresh_root, "europepmc", "20261202T000000Z", final_pubs)
    make_run(fresh_root, "openfda", "20261202T000000Z", [label("L1")])
    load_all(root=fresh_root, engine=empty_db, rebuild=True)
    assert dump(empty_db) == incremental


def test_updates_queries_filter_by_drug_and_link_sources(
    empty_db, tmp_path, monkeypatch
):
    """Lo que muestran la pestaña "What's new", GET /updates y la herramienta MCP."""
    from onco_research_ai.storage import queries

    base(tmp_path)
    load_all(root=tmp_path, engine=empty_db)
    make_run(
        tmp_path,
        "clinicaltrials",
        "20261202T000000Z",
        [
            study("NCT00000003", "Trial 3", status="COMPLETED"),  # pembrolizumab
            study("NCT00000099", "Brand new trial", drug="Relatlimab"),
        ],
        mode="delta",
    )
    make_run(tmp_path, "openfda", "20261202T000000Z", [label("L1", version=2)])
    load_all(root=tmp_path, engine=empty_db)
    monkeypatch.setattr(queries, "get_engine", lambda: empty_db)

    every = queries.recent_changes(days=7)
    assert {(c["entity_id"], c["change_type"]) for c in every} == {
        ("NCT00000003", "status_change"),
        ("NCT00000099", "new"),
        ("L1", "label_updated"),
    }
    by_id = {c["entity_id"]: c for c in every}
    assert by_id["NCT00000099"]["url"] == "https://clinicaltrials.gov/study/NCT00000099"
    assert by_id["NCT00000099"]["drugs"] == ["relatlimab"]
    assert "dailymed" in by_id["L1"]["url"]

    # marca o código del fármaco; el filtro mira los vínculos actuales del documento
    keytruda = queries.recent_changes(days=7, drug="Keytruda")
    assert [(c["entity_id"], c["old_value"], c["new_value"]) for c in keytruda] == [
        ("NCT00000003", "RECRUITING", "COMPLETED")
    ]
    assert queries.recent_changes(days=7, entity="label")[0]["entity_id"] == "L1"
    summary = {
        (r["entity"], r["change_type"]): r["n"] for r in queries.changes_summary(7)
    }
    assert summary == {
        ("trial", "status_change"): 1,
        ("trial", "new"): 1,
        ("label", "label_updated"): 1,
    }

    # sin ejecuciones del worker, la fecha de actualización sale de la última carga
    status = queries.data_status()
    assert status["last_run"] is None and status["last_update"]
    assert {s["name"] for s in status["sources"]} == {
        "ClinicalTrials.gov",
        "Europe PMC",
        "openFDA",
    }
