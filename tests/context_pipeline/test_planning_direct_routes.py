"""Frozen H03 replay. FINRESEARCH_A_H03_RUN can point to the same archived run elsewhere."""
from copy import deepcopy
from hashlib import sha256
import json
import os
from pathlib import Path
from uuid import uuid4

import pytest

from finresearch.contracts.metrics import stable_sha256
from finresearch.contracts.planning_tree import PlanningCatalog, PlanningTreeProposal
from finresearch.interface import ResearchPipeline
from finresearch.workflow.orchestration.material_executor import MaterialExecutor
from finresearch.workflow.orchestration.planning_tree import compile_tree_materials
from finresearch.workflow.orchestration.quality_preparation import PreparationQueue


ROOT = Path(__file__).resolve().parents[2]
ARCHIVE = Path(os.environ.get("FINRESEARCH_A_H03_RUN",
    ROOT.parent / "A2/storage/pipeline_runs/a2-h03-planning-20261201"))
COMPANY = "688082.SH"
DOCUMENT = "cninfo-688082-2024-ar-1222651596"
ROUTES = {"DIRECT_DAYS": "q1.direct.days", "DIRECT_DUE": "q1.direct.due"}


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def frozen():
    receipt = read(ARCHIVE / "responses/5b0a2455e681d6091dabbbd25d6a0b27bb9f2863dd5ef6dedadb3cfd47b7b8c0.json")
    raw = receipt["raw_text"]
    assert sha256(raw.encode()).hexdigest() == "0c7ef2dce595b088c8855ef4691f780cbdb43fb4483571640dc0ebd25f3dcd2a"
    view = read(ARCHIVE / "states/c6882835282a6011e739460a9152863fd6c0330409bd7e6f9515472588dccdbf.json")["planning_tree"]
    return json.loads(raw), PlanningCatalog.model_validate(view["source_catalog"]), read(ARCHIVE / "pipeline.json")


def by_id(values):
    return {row["id"]: row for row in values}


def proposal(frozen, missing=(), marked=True):
    raw = deepcopy(frozen[0])
    nodes = by_id(raw["question_trees"][0]["nodes"])
    if marked:
        nodes["q1.direct"]["combine"]["direct_route_mode"] = "ANY_COMPLETE_CHILD"
    needs = by_id(raw["evidence_needs"])
    for ref in missing:
        needs[ref]["source_target"] = {"mode": "EXACT", "locator_id": "a3.unregistered." + ref}
    return raw


def submit(frozen, raw, *, prepare=False):
    config = frozen[2]
    directory = ROOT / "storage/pipeline_runs" / ("test-a5-" + uuid4().hex[:12])
    # PreparationQueue reserves one future analysis and one writer in addition
    # to the replayed planner. Reuse the A2 envelope with only this offline cap
    # raised from two to three, and stop immediately after acquisition.
    envelope = deepcopy(config["envelope"])
    assert envelope["limits"]["maximum_total_model_calls"] == 2
    if prepare:
        envelope["limits"]["maximum_total_model_calls"] = 3
    pipeline = ResearchPipeline.create(ROOT, directory, config["request"], envelope,
        context_profile="CONTEXT_PIPELINE_OFFLINE_2", planning_ingress="QUESTION_TREE_V1")
    pending = pipeline.advance()["pending"]
    assert pending["identity"]["role"] == "PLANNER"
    pipeline.submit(pending["request_id"], json.dumps(raw, ensure_ascii=False))
    return pipeline, pipeline.advance()


def declarations():
    # The two reviewed windows establish only receivable balance and aging.
    # Neither is registered as a direct collection observation.
    facets = [("collection", 126, 3, 16, "合并资产负债表、单位、年度列与应收账款行"),
              ("workpaper", 170, 7, 19, "应收账款账龄附注，仅为间接线索")]
    return [{"company_id": COMPANY, "item_id": item, "requirement_id": "review-" + item,
             "confirmed": True, "authority": "DEVELOPMENT_REVIEW", "required_calculation_slots": [],
             "assertion_ceiling": "仅在原文和已登记数字范围内记录，实际到账需另有直接证据",
             "facets": [{"facet_id": item + "-table", "scope_kind": "TABLE_CONTEXT",
                         "description": description, "mandatory": True, "activation_condition": None,
                         "boundary_authority": "DEVELOPMENT_REVIEW", "alternatives": [[
                             {"document_id": DOCUMENT, "pdf_page": page, "line_start": start, "line_end": end}]]}]}
            for item, page, start, end, description in facets]


@pytest.mark.parametrize("missing", [("DIRECT_DAYS",), ("DIRECT_DUE",), ()], ids=["days-missing", "due-missing", "both-mapped"])
def test_complete_routes_reach_real_local_acquisition(frozen, missing):
    pipe, waiting = submit(frozen, proposal(frozen, missing), prepare=True)
    assert waiting["status"] == "PARENT_TEMPLATE_REVIEW_REQUIRED"
    view = waiting["planning_tree"]
    assert view["source_catalog_sha256"] == frozen[1].digest
    assert set(view["direct_route_missing_ids"]["q1.direct"]) == set(ROUTES.values())
    evidence = {row["evidence_id"]: row for row in view["evidence_status"]}
    for ref, leaf in ROUTES.items():
        assert set(view["direct_route_missing_ids"]["q1.direct"][leaf]) == ({ref} if ref in missing else set())
        assert evidence[ref]["status"] == ("UNMAPPED" if ref in missing else "PENDING_SEARCH")
        assert evidence[ref]["reason"]

    profiles = []
    for ref, template in [("collection_check", "RECEIVABLE_RELATION"), ("workpaper_boundary", "DISCLOSURE_CONTEXT")]:
        base = {"company_id": COMPANY, "requirement_id": ref, "template": template, "authority": "DEVELOPMENT_REVIEW"}
        profiles.append({**base, "confirmed": True, "spec_sha256": waiting["candidate_spec_sha256"],
                         "review_basis_sha256": stable_sha256(base), "explanation": "核对已开封问项和模板"})
    pipe.review_templates(profiles, expected_state_sha256=waiting["expected_state_sha256"])
    assert pipe.advance()["status"] == "EVIDENCE_REQUIREMENTS_REQUIRED"
    if missing:
        wrong = declarations()
        wrong[0]["facets"][0]["planning_bindings"] = [{"evidence_id": missing[0], "alternative_index": 0}]
        with pytest.raises(ValueError, match="does not match the original question"):
            pipe.register_requirements(COMPANY, wrong)
        assert not pipe.requirements.load(require_complete=False).companies
    pipe.register_requirements(COMPANY, declarations())
    bundle = PreparationQueue(MaterialExecutor(pipe.session, pipe.sources)).run(pipe.session.store.planning().accepted)
    actions = {ref: (action, result) for action, result in zip(bundle.actions, bundle.results, strict=True)
               for ref in action.need_ids}
    reopened = ResearchPipeline.open(pipe.directory).status()["planning_tree"]
    rows = {r["trace"]["evidence_id"]: r["actual_reads"] for r in reopened["reviewed_execution"]}
    assert reopened["planning_sha256"] == view["planning_sha256"]
    assert reopened["direct_route_missing_ids"] == view["direct_route_missing_ids"]
    assert set(ROUTES).intersection(actions) == set(ROUTES) - set(missing)
    assert set(ROUTES).intersection(rows) == set(ROUTES) - set(missing)
    # Require a durable local read attempt for every surviving search. A hit is
    # still just a search result; matching accounting periods requires later review.
    for ref in (set(ROUTES) - set(missing)) | {"AGING", "FINANCE_STATEMENT"}:
        action, result = actions[ref]
        assert action.need.company_id == COMPANY and action.tool == "CORPUS_SEARCH"
        assert result.status in {"FOUND", "NO_HIT"}
        assert any(r["action_id"] == action.action_id and r["status"] == result.status for r in rows[ref])
    for ref in ("AR23", "REV23", "AR24", "REV24"):
        assert actions[ref][1].status == "FOUND"


@pytest.mark.parametrize(("missing", "marked", "expected"), [
    (("DIRECT_DAYS", "DIRECT_DUE"), True, {"DIRECT_DAYS", "DIRECT_DUE"}),
    (("DIRECT_DAYS",), False, {"DIRECT_DAYS"}),
    (("AR24",), True, {"AR24", "RATIO24"}),
    (("REV24",), True, {"REV24", "RATIO24"}),
], ids=["both-unmapped", "unmarked", "missing-numerator", "missing-denominator"])
def test_hard_dependencies_still_stop_before_c2(frozen, missing, marked, expected):
    pipe, waiting = submit(frozen, proposal(frozen, missing, marked))
    assert waiting["status"] == "PLANNING_MATERIAL_MAPPING_REQUIRED"
    view = waiting["planning_tree"]
    assert set(view["source_mapping"]["blocked_evidence_ids"]) == expected
    assert not pipe.session.store.material_acquisitions()
    if not marked:
        assert "direct_route_missing_ids" not in view
        assert "direct_route_mode" not in by_id(view["proposal"]["question_trees"][0]["nodes"])["q1.direct"]["combine"]


def test_all_required_members_of_each_route_and_external_uses(frozen):
    raw = proposal(frozen)
    days = by_id(raw["evidence_needs"])["DIRECT_DAYS"]
    extra = deepcopy(days)
    extra.update(id="SECOND_DIRECT", source_target={"mode": "EXACT", "locator_id": "a3.unregistered.SECOND_DIRECT"})
    raw["evidence_needs"].append(extra)
    nodes = by_id(raw["question_trees"][0]["nodes"])
    nodes["q1.direct.days"]["evidence_ids"].append(extra["id"])
    tree = PlanningTreeProposal.model_validate(raw)
    compiled = compile_tree_materials(tree, frozen[1])
    assert not compiled.blocking
    assert compiled.route_gaps()["q1.direct"]["q1.direct.days"] == ["SECOND_DIRECT"]
    executable = {n.local_id for n in compiled.legacy_proposal(tree).needs}
    assert {"SECOND_DIRECT", "DIRECT_DAYS"}.isdisjoint(executable) and "DIRECT_DUE" in executable
    nodes["q1.ratio"]["evidence_ids"].append(extra["id"])
    shared = compile_tree_materials(PlanningTreeProposal.model_validate(raw), frozen[1])
    assert {b.evidence_id for b in shared.blocking} == {"SECOND_DIRECT"}


@pytest.mark.parametrize("role", ["INDIRECT_INDICATOR", "COMPANY_STATEMENT", None])
def test_only_explicit_direct_evidence_qualifies(frozen, role):
    raw = proposal(frozen)
    by_id(raw["evidence_needs"])["DIRECT_DAYS"]["evidence_role"] = role
    with pytest.raises(ValueError, match="必需直接观测"):
        PlanningTreeProposal.model_validate(raw)


def test_source_mismatch_stays_blocking_even_with_a_spare_route(frozen):
    raw = proposal(frozen)
    needs = by_id(raw["evidence_needs"])
    needs["DIRECT_DAYS"]["source_target"] = deepcopy(needs["AR24"]["source_target"])
    compiled = compile_tree_materials(PlanningTreeProposal.model_validate(raw), frozen[1])
    assert [(b.evidence_id, b.status) for b in compiled.blocking] == [("DIRECT_DAYS", "SOURCE_MISMATCH")]


@pytest.mark.parametrize(("missing", "historical_digest"), [
    ((), "751375b59c43a558564615485ef511e5486635231f1d26107579beefd0a4abcc"),
    (("DIRECT_DAYS",), "ed6f9cf8bb7a783996a7075a16cf0f9b7773e0318f69deb14285c8adc1823e04"),
    (("DIRECT_DUE",), "0c8d728ae9acd365424a5537d281c998ef47ecba89041ccc55b75fc2812de2e7"),
    (("DIRECT_DAYS", "DIRECT_DUE"), "4dc3994f07d0bf2fc4b6fad64fdc352e6544704ec6624e356f0e3e798888055f"),
])
def test_unmarked_compilation_keeps_archived_a2_a3_identity(frozen, missing, historical_digest):
    raw = proposal(frozen, missing, marked=False)
    compiled = compile_tree_materials(raw, frozen[1])
    # Immutable planning_tree_result.compilation in each prior offline database.
    assert compiled.digest == historical_digest
    assert {binding.evidence_id for binding in compiled.blocking} == set(missing)


@pytest.mark.parametrize("missing", ["FEE_PAID", "FEE_DUE"])
def test_same_fee_cohort_requires_both_amounts(frozen, missing):
    # The protocol has no service-fee ratio slot. Only verify its two required
    # source requests here; the registered RATIO24 cases exercise real formula propagation.
    raw = proposal(frozen, marked=False)
    question = "盛美上海2024年同一批到期服务费，在90天内实收金额占这批到期应收金额多少？"
    fields = {"FEE_PAID": "同批到期服务费在到期后90天内实收的金额", "FEE_DUE": "这批服务费到期时的应收总金额"}
    raw["goal"] = question
    raw["answer_requirements"] = [dict(raw["answer_requirements"][0], description=question)]
    raw["answer_items"] = [dict(raw["answer_items"][0], question=question, answer_expectations=[
        "核对同一批次、期间、币种，分母有有效非零取值时才能计算。"],
        question_spans=[{"start": 0, "end": len(question), "text": question}])]
    raw["question_trees"] = [{"answer_item_id": "collection", "root_id": "fee", "nodes": [
        {"id": "fee", "kind": "LEAF", "question": question, "reason": "一个比率需要两个同口径原数",
         "check": "核实同一批次的实收与应收，缺一项就无法求比率", "evidence_ids": list(fields)}]}]
    raw["evidence_needs"] = [{"id": ref, "kind": "TEXT_EVIDENCE", "company_id": COMPANY,
        "mandatory": True, "purpose": label, "evidence_role": "DIRECT_OBSERVATION",
        "source_target": {"mode": "SEARCH", "kind": "FILING_TABLE", "reporting_year": 2024, "query": label}}
        for ref, label in fields.items()]
    assert not compile_tree_materials(raw, frozen[1]).blocking
    by_id(raw["evidence_needs"])[missing]["source_target"] = {"mode": "EXACT", "locator_id": "missing." + missing}
    compiled = compile_tree_materials(raw, frozen[1])
    assert not compiled.direct_routes
    assert {binding.evidence_id for binding in compiled.blocking} == {missing}
