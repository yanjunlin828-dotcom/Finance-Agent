"""Public review and task boundaries. All study inputs are fixed, no subscription."""
from workbench.research_review import protocol_review


def review_group(company, items, kind="REVENUE_CHANGE"):
    needs, bindings, questions = [], [], []
    for key, question, evidence in items:
        questions.append(dict(item_id=key, question=question, parent_requirement_id="results",
                              company_ids=[company], answer_mode="ANALYSIS"))
        for name, payload in evidence.items():
            need = dict(id=name, mandatory=True, company_id=company, **payload)
            needs.append(need)
            bindings.append(dict(company_id=company, evidence_id=name, mandatory=True,
                status="PENDING_SEARCH" if need["kind"] == "TEXT_EVIDENCE" else "READY",
                need=need, uses=[dict(answer_item_id=key, parent_requirement_id="results")]))
    proposal = dict(answer_items=questions, evidence_needs=needs,
                    answer_requirements=[dict(requirement_id="results", kind=kind)])
    state = dict(status="PARENT_TEMPLATE_REVIEW_REQUIRED", candidate_spec_sha256="a" * 64,
                 expected_state_sha256="b" * 64, planning_tree=dict(proposal=proposal, evidence_status=bindings))
    profiles, claims = protocol_review(state, question="；".join(i[1] for i in items))
    return profiles[0]["template"], {r["item_id"]: r["required_calculation_slots"] for r in claims[company]}


def test_disclosed_breakdown_never_requires_company_wide_growth():
    table = dict(kind="TEXT_EVIDENCE", source_target=dict(mode="SEARCH", kind="FILING_TABLE",
                 reporting_year=2024, query="主营业务按地区 营业收入及同比"))
    group = [("segment", "2023—2024年各地区的营收表现如何？", {"table": table})]
    assert review_group("688072.SH", group) == ("DISCLOSURE_CONTEXT", {"segment": []})


def test_shared_parent_keeps_the_request_for_total_growth_only_on_its_own_item():
    segment = ("products", "分产品营业收入同比如何？", {
        "sales": dict(kind="TEXT_EVIDENCE", source_target=dict(kind="FILING_TABLE", query="营业收入构成"))})
    total = ("total", "全公司合并营业收入的同比增速是多少？", {
        "current": dict(kind="METRIC", metric_id="revenue", fiscal_year=2024),
        "previous": dict(kind="METRIC", metric_id="revenue", fiscal_year=2023),
        "growth": dict(kind="CALCULATION", calculation_slot="revenue_growth",
                       input_ids=["current", "previous"])})
    for order in ([total, segment], [segment, total]):
        template, slots = review_group("688082.SH", order, kind="FULL_COMPARISON")
        assert (template, slots) == ("DISCLOSURE_CONTEXT", {"total": ["revenue_growth"], "products": []})
    # A company-wide change with metric inputs can still use the registered formula.
    metrics = {k: v for k, v in total[2].items() if k != "growth"}
    assert review_group("688082.SH", [(*total[:2], metrics)])[0] == "REVENUE_CHANGE"


def test_calculation_and_its_missing_inputs_do_not_leak_to_a_disclosure_sibling():
    import json
    from pathlib import Path
    from types import SimpleNamespace as Box
    from finresearch.workflow.orchestration.quality_planning import expand_quality_needs

    company = "688082.SH"
    spec = Box(answer_items=[Box(item_id=i, company_ids=[company], parent_requirement_id="results")
                             for i in ("products", "total")],
               answer_requirements=[Box(requirement_id="results", description="经营数据", mandatory=True)],
               scope=Box(companies=[company], as_of="2025-04-30"))
    protocol = json.loads((Path(__file__).resolve().parents[2] / "protocols/revenue_quality_context_v2_1.json").read_bytes())
    def need(item, kind, **data):
        return dict(company_id=company, local_id=item, kind=kind, mandatory=True, answer_requirement_ids=["results"],
                    answer_item_ids=[item], origin="BASE_PREPARATION", purpose="核查原始记录",
                    completion_condition="取得登记数据", priority_reason="来自用户要求", **data)
    rows = [need("products", "TEXT_EVIDENCE", query="产品构成", fiscal_year=2024),
            need("total", "CALCULATION", calculation_slot="revenue_growth", formula_id="period_growth_v1")]
    base, queued = expand_quality_needs(spec, rows, protocol,
                                       parent_templates={(company, "results"): "DISCLOSURE_CONTEXT"})
    numbers = [n for n in (*base, *queued) if n.kind in {"CALCULATION", "METRIC"}]
    assert len(numbers) == 3 and all(n.answer_item_ids == ("total",) for n in numbers)
    assert next(n for n in base if n.local_id == "products").answer_item_ids == ("products",)
