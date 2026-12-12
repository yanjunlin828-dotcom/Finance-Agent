"""Public acquisition status from two saved NAURA receipts; no planner or transport."""
import json
from datetime import date
from pathlib import Path
from shutil import copyfile
from types import SimpleNamespace

import pytest

from finresearch.contracts.context_requirements import FrozenExecutionPlan, RunRequirementFreeze
from finresearch.storage.local_paths import io_path
from finresearch.storage.research_store_v2 import ResearchStoreV2
from finresearch.workflow.orchestration.public_filings import (
    DISCOVERY, PublicFilingPolicy, PublicFilingPreparation, reviewed_entry,
)
from finresearch.workflow.orchestration.unified_inputs import REGISTRY

ROOT = io_path(Path(__file__).resolve().parents[2])
ARCHIVES = ROOT / "storage/test_workspaces"
DOC = "cninfo-002371-2024-ar-1223309278"


def read(path):
    return json.loads(path.read_bytes())


@pytest.mark.parametrize("with_search", [True, False], ids=["cninfo-discovery", "reviewed-direct-link"])
def test_filing_status_preserves_channel_publication_dates(tmp_path, with_search):
    if with_search:
        evidence = read(ARCHIVES / "lf_dec_01_d/real_filing_discovery.json")
        runs = ARCHIVES / "lf_dec_01_d/storage/pipeline_runs"
        archived = evidence["receipt"]
    else:
        evidence = read(ARCHIVES / "lf_cninfo_final_1425/public_filing_live.json")
        runs = ARCHIVES / "lf_cninfo_final_1425/live/storage/pipeline_runs"
        archived = evidence["public_filing"]
    run = runs / Path(evidence["run_directory"]).name
    research = run / "research"
    requirements = research / "context_requirements"
    execution = FrozenExecutionPlan.model_validate(read(requirements / "002371.SZ.json")["execution"])
    snapshot = SimpleNamespace(run=RunRequirementFreeze.model_validate(read(requirements / "run.json")),
                               companies=[SimpleNamespace(execution=execution)])
    entry = next(d for d in read(ROOT / REGISTRY)["documents"] if d["manifest"]["document_id"] == DOC)
    policy = PublicFilingPolicy.model_validate(read(run / "pipeline.json")["public_filing_policy"])
    store = ResearchStoreV2(copyfile(research / "session.sqlite", tmp_path / "session.sqlite"))
    spec = store.codec.spec.model_validate(store.task()["manifest"]["spec"])
    sources = SimpleNamespace(
        inputs=SimpleNamespace(public_filing_policy=policy, public_filing_entries={DOC: entry},
                               local_filing_ids=set(policy.local_document_ids)),
        corpus=SimpleNamespace(documents={DOC: entry}),
        validate_stored_session=lambda session: spec,
    )
    preparation = PublicFilingPreparation(SimpleNamespace(store=store), sources)
    row, = preparation.status(snapshot)
    assert row["receipt"] == archived["receipt"]
    assert row["uses"] == archived["uses"] and row["attempts"] == archived["attempts"] == 1
    assert row["source_confirmed"] and row["state"] == "DONE"
    registered = row["reviewed_publication"]
    assert registered["published_on"] == "2025-04-25"
    assert registered["date_evidence_ref"] == entry["manifest"]["date_evidence_ref"]
    assert registered["date_evidence_ref"].startswith("https://disc.static.szse.cn/")

    if not with_search:
        assert "discovery" not in row
        return

    discovery = row["discovery"]
    assert row["total_requests"] == archived["total_requests"] == 2
    assert discovery["response_sha256"] == archived["discovery"]["response_sha256"]
    selection = discovery["selection"]
    assert selection["status"] == "FOUND" and selection["announcement_id"] == "1223309278"
    assert selection["published_on"] == "2025-04-26"
    assert selection["source_url"] == row["receipt"]["source_url"]

    # Re-evaluate the same raw search bytes on both sides of the date boundary,
    # without changing the old task's cutoff or advancing the saved run.
    saved = store.completed_result(DISCOVERY, preparation._arguments(snapshot, DOC, row["uses"]))
    record = reviewed_entry(entry)
    early = preparation._selection(saved, record, date(2025, 4, 25))
    assert early["status"] == "NO_MATCH" and early["announcement_id"] is None
    assert "published_on" not in early and "source_url" not in early
    assert preparation._selection(saved, record, date(2025, 4, 26)) == selection
