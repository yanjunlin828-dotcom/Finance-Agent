"""B7 replays a frozen mixed-company demand with recorded source bytes."""
import json
import sqlite3
from pathlib import Path
from uuid import uuid4

import pytest

from finresearch.interface import ResearchPipeline
from finresearch.interface.http import run_path
from finresearch.storage.local_paths import io_path
from finresearch.workflow.orchestration import public_filings

ROOT = io_path(Path(__file__).resolve().parents[2])
WORK = ROOT / "storage/test_workspaces"
MIX = WORK / "lf_dec_01_final/storage/pipeline_runs/test-local-filing-bc596ab66159"


def read(path):
    return json.loads(path.read_bytes())


@pytest.mark.parametrize("budget", [3, 4], ids=["original-limit", "authorized-fallback"])
def test_same_evidence_revenue_fallback(budget, monkeypatch):
    config = read(MIX / "pipeline.json")
    companies = config["request"]["explicit_scope"]["companies"]
    archives = {code: read(MIX / "research/context_requirements" / (code + ".json")) for code in companies}
    target = archives["002371.SZ"]["execution"]["tree_review"]["source_constraints"]["D02"]["metric"]
    policy = {**config["public_filing_policy"], "maximum_requests": budget,
              "annual_revenue_fallbacks": {"D02": target["locator_id"]}}
    reply = read(MIX / "responses/6e4af636568855fadea1ee8d81c23f3bd7176404e739349168d56d70f1e69a25.json")
    proposal = json.loads(reply["raw_text"])
    need = next(n for n in proposal["evidence_needs"] if n["id"] == "D02")
    need["source_target"] = {"mode": "ANNUAL_METRIC", "version": "AS_OF"}
    # D01 stays API-only; both peer inputs still explicitly require their local PDF.
    pipe = ResearchPipeline.create(ROOT, run_path(ROOT, "test-b7-" + uuid4().hex[:12]),
        config["request"], config["envelope"], context_profile=config["workflow"],
        planning_ingress=config["planning_ingress"], public_filing_policy=policy)
    request = pipe.advance()["pending"]
    pipe.submit(request["request_id"], json.dumps(proposal, ensure_ascii=False))
    waiting = pipe.advance()
    profiles = [{**profile, "spec_sha256": waiting["candidate_spec_sha256"]}
                for archive in archives.values() for profile in archive["parent_profiles"]]
    pipe.review_templates(profiles, expected_state_sha256=waiting["expected_state_sha256"])
    assert pipe.advance()["status"] == "EVIDENCE_REQUIREMENTS_REQUIRED"
    for code, archive in archives.items():
        pipe.register_requirements(code, archive["reference_artifact"]["declarations"])
    frozen = {cid: read(pipe.session.directory / "context_requirements" / (cid + ".json"))
              ["execution"]["tree_review"]["source_constraints"] for cid in companies}
    assert frozen["002371.SZ"]["D02"]["fallback_metric"] == target
    assert "fallback_metric" not in frozen["002371.SZ"]["D01"]
    assert all("fallback_metric" not in c for c in frozen["688082.SH"].values())

    # The project's archive uses immutable SQLite files; read only its original response bytes.
    uri = Path(str(MIX / "research/session.sqlite").removeprefix("\\\\?\\")).as_uri()
    with sqlite3.connect(uri + "?mode=ro&immutable=1", uri=True) as conn:
        def response(name):
            payload, = conn.execute("SELECT payload FROM action WHERE name=? AND status='DONE'", (name,)).fetchone()
            return json.loads(payload)["response"].encode("utf-8")
        prior = response(public_filings.STATEMENT)
        discovery = response(public_filings.DISCOVERY)
    late = (WORK / "source_probe_20261201_103116_192692/income_002371.json").read_bytes()
    filing = MIX / "research/public_filings" / target["document_id"] / "source.pdf"
    calls = []

    def statement(params):
        assert params["code"] == "SZ002371"
        calls.append(params["dates"])
        return {"2023-12-31": prior, "2024-12-31": late}[params["dates"]]

    def search(query):
        assert query["stock"] == "002371,9900006137"
        calls.append("query")
        return discovery

    def download(url, size, *, timeout):
        assert url.endswith("/1223309278.PDF") and filing.stat().st_size == size
        calls.append("pdf")
        return filing.read_bytes()

    monkeypatch.setattr(public_filings.eastmoney_statements, "fetch_statement", statement)
    monkeypatch.setattr(public_filings.cninfo_filings, "fetch_search", search)
    monkeypatch.setattr(public_filings, "fetch_public_pdf", download)
    state = pipe.advance()
    view = state["planning_tree"]
    assert sorted(calls[:2]) == ["2023-12-31", "2024-12-31"]
    assert calls[2:] == (["query", "pdf"] if budget == 4 else ["query"])
    attempts = view["public_filing_retrieval"]
    by_id = {r["trace"]["evidence_id"]: r for r in view["reviewed_execution"] if r["trace"]["evidence_id"]}
    rejected, = [a for a in attempts if a.get("source") == "STRUCTURED_API" and a["field"]["fiscal_year"] == 2024]
    assert rejected["verification"] == "REJECTED" and rejected["uses"][0]["evidence_id"] == "D02"
    assert rejected["response_sha256"] and not rejected["source_confirmed"]
    assert by_id["D01"]["selected_material"]["source"] == "STRUCTURED_API"
    assert by_id["peer-D02"]["selected_material"]["source"] == by_id["peer-D01"]["selected_material"]["source"] == "LOCAL"
    if budget == 3:
        assert state["status"] == "REQUIRED_PUBLIC_FILING_UNAVAILABLE" and "D02" in state["need_ids"]
        assert not by_id["D02"].get("selected_material") and not by_id["C01"].get("selected_material")
        return
    assert state["pending"]["identity"]["role"] == "ANALYSIS"
    adopted = by_id["D02"]["selected_material"]
    assert adopted["source"] == "PUBLIC_FILING" and len(adopted["refs"]) == 1
    actual, = by_id["D02"]["actual_reads"]
    proof = actual["source_verification"]
    assert (proof["value"], proof["location"]["pdf_page"], proof["row"]["line_start"]) == ("29838069162.26", 95, 33)
    calc_ref, = by_id["C01"]["selected_material"]["refs"]
    calc = pipe.session.store.current(calc_ref["record_id"]).payload
    assert str(calc.calculation.value) == "0.3513949951774923232017305002"
    assert [ref.record_id for ref in calc.dependencies] == [
        adopted["refs"][0]["record_id"], by_id["D01"]["selected_material"]["refs"][0]["record_id"]]
    restored = ResearchPipeline.open(pipe.directory).status()["planning_tree"]
    assert restored["public_filing_retrieval"] == attempts and len(calls) == 4
