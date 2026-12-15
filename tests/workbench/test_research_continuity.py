"""Research entry, no archived runs, account, network or local reports required."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest

from finresearch.contracts.planning_tree import QUESTION_TREE_V1
from finresearch.interface.pipeline import ResearchPipeline
from finresearch.workflow.orchestration.context_profiles import CANDIDATE_TREE_ANALYSIS, REVIEWED_CONTEXT_PROFILE
from workbench.research_review import advance_review

ROOT = Path(__file__).resolve().parents[2]
COMPANY = "688082.SH"
SCOPE = dict(companies=[COMPANY], fiscal_years=[2023, 2024], as_of="2025-04-30")
QUESTION = "盛美上海的主营业务和2024年合并营业收入、经营现金流如何？"


def example_plan():
    parts = ["盛美上海的主营业务", "和2024年合并营业收入、经营现金流如何？"]
    needs = [
        dict(id="intro", kind="TEXT_EVIDENCE", source_target=dict(mode="SEARCH", kind="FILING_SECTION",
             reporting_year=2024, query="年度报告公司主要业务")),
        dict(id="cash", kind="METRIC", metric_id="operating_cash_flow_net", fiscal_year=2024,
             statement_scope="CONSOLIDATED", unit="CNY_YUAN", source_target=dict(mode="SEARCH",
             kind="FILING_TABLE", reporting_year=2024, query="合并现金流量表 经营活动产生的现金流量净额")),
        dict(id="income", kind="METRIC", metric_id="revenue", fiscal_year=2024,
             statement_scope="CONSOLIDATED", unit="CNY_YUAN", source_target=dict(mode="ANNUAL_METRIC", version="AS_OF"))]
    items, requirements = [], []
    for index, (part, kind) in enumerate(zip(parts, ["DISCLOSURE_CONTEXT", "REVENUE_CHANGE"])):
        parent, item = f"req-{index}", f"item-{index}"
        requirements.append(dict(requirement_id=parent, description=part, kind=kind, mandatory=True))
        start = QUESTION.index(part)
        items.append(dict(item_id=item, parent_requirement_id=parent, question=part,
            question_spans=[dict(start=start, end=start+len(part), text=part)], company_ids=[COMPANY],
            origin="EXPLICIT_USER_REQUEST", answer_mode="ANALYSIS", mandatory=True, answer_expectations=["核对原始资料及出处"]))
    leaves = []
    for need in needs:
        topic = need["id"]
        need.update(company_id=COMPANY, mandatory=True, purpose="核对公司相应年度的披露")
        leaves.append(dict(id="leaf-"+topic, kind="LEAF", question=topic+"如何？", reason="核查原文即可",
                           check="核验公司、口径和报告年度", evidence_ids=[topic]))
    split = dict(id="financial", kind="SPLIT", question=parts[1], reason="两项金额需要单独查证",
                 child_ids=["leaf-cash", "leaf-income"], combine=dict(check="分别汇总核验结果",
                 when_incomplete="说明未能核实的项目，只使用有证据的结论"))
    return dict(schema_version=QUESTION_TREE_V1, contract_revision="unified_quality_1", input_goal_version=1,
                protocol_id="revenue_quality_v2", scope=SCOPE, goal=QUESTION, answer_requirements=requirements,
                answer_items=items, clarification_questions=[], evidence_needs=needs, question_trees=[
                    dict(answer_item_id="item-0", root_id="leaf-intro", nodes=leaves[:1]),
                    dict(answer_item_id="item-1", root_id="financial", nodes=[split, *leaves[1:]])])


def statement(params):
    year = int(params["dates"][:4])
    return json.dumps(dict(data=[dict(SECUCODE=COMPANY, SECURITY_CODE=COMPANY[:6], ORG_TYPE="通用",
        REPORT_TYPE="年报", REPORT_DATE_NAME=f"{year}年报", CURRENCY="CNY", REPORT_DATE=params["dates"],
        NOTICE_DATE=f"{year+1}-03-01", UPDATE_DATE=f"{year+1}-03-01", OPERATE_INCOME=100)])).encode()


def advance_plan(plan, monkeypatch, *, fetch=statement, check=None, companies=(COMPANY,)):
    monkeypatch.setattr("finresearch.finance.eastmoney_statements.fetch_statement", fetch)
    runs = ROOT / "storage/pipeline_runs"
    runs.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=runs) as tmp:
        pipe = ResearchPipeline.create(ROOT, Path(tmp)/"task",
            dict(question=plan["goal"], request_id="limited-research", explicit_scope=plan["scope"]),
            json.loads((ROOT / "examples/context_pipeline/offline_envelope.json").read_bytes()),
            context_profile=REVIEWED_CONTEXT_PROFILE, planning_ingress=QUESTION_TREE_V1,
            analysis_ingress=CANDIDATE_TREE_ANALYSIS, public_filing_policy=dict(
                document_ids=[], local_document_ids=[], statement_companies=list(companies), maximum_requests=2))
        pipe.submit(pipe.advance()["pending"]["request_id"], json.dumps(plan, ensure_ascii=False))
        state = pipe.advance()
        assert state["status"] == "PARENT_TEMPLATE_REVIEW_REQUIRED", state.get("planning")
        advance_review(pipe)
        if check:
            return check(pipe, pipe.status())
        return pipe.status()


def test_unmapped_sibling_and_empty_disclosure_do_not_require_empty_model_replies(monkeypatch):
    state = advance_plan(example_plan(), monkeypatch)
    assert state["status"] == "AWAITING_RESPONSE"
    assert state["pending"]["identity"]["role"] == "ANALYSIS"
    from workbench.research import unpack_user
    data = unpack_user(json.loads(state["pending"]["messages"][1]["content"]))
    assert data["projection"]["node"]["node_id"] == "leaf-income"


def one_question(question, companies, needs):
    plan = example_plan()
    parent = plan["answer_requirements"][-1]
    parent["description"] = question
    item = plan["answer_items"][-1]
    item.update(question=question, company_ids=companies,
                question_spans=[dict(start=0, end=len(question), text=question)])
    node = dict(id="check", kind="LEAF", question=question, reason="原表可核对",
                check="核实报表年份和口径", evidence_ids=[n["id"] for n in needs])
    return dict(plan, scope=dict(SCOPE, companies=companies), goal=question, answer_requirements=[parent],
                answer_items=[item], evidence_needs=needs, question_trees=[
                    dict(answer_item_id=item["item_id"], root_id=node["id"], nodes=[node])])


def test_no_analyser_call_for_an_empty_company_in_a_shared_leaf(monkeypatch):
    other = "002371.SZ"
    need = example_plan()["evidence_needs"][-1]
    plan = one_question("北方华创和盛美上海2024年的合并营业收入分别是多少？", [other, COMPANY],
                        [dict(need, company_id=other, id="missing"), need])
    state = advance_plan(plan, monkeypatch)
    assert state["pending"]["identity"]["company_id"] == COMPANY
    assert state["pending"]["identity"]["role"] == "ANALYSIS"
    # No comparison period or ratio for either company when one annual field is requested.
    assert [(r["need"]["kind"], r["need"]["local_id"])
            for r in state["planning_tree"]["reviewed_execution"]] == [("METRIC", "income")]
    from workbench.limited_report import limited_report
    report = limited_report("partial", dict(state, status="RESOURCE_STOPPED", pending=None))
    assert "100.00" in report["markdown"] and len(report["citations"]) == 1
    assert any(other in limit["title"] for limit in report["limitations"])


def test_amount_only_question_with_no_annual_report_closes_without_a_model_call(monkeypatch):
    need = dict(company_id=COMPANY, fiscal_year=2024, id="profit", kind="REPORTED_AMOUNT", mandatory=True,
                purpose="核查2024年度合并净利润", statement_scope="CONSOLIDATED", unit="CNY_YUAN",
                table_target=dict(statement="INCOME_STATEMENT", row_label="净利润"),
                source_target=dict(kind="FILING_TABLE", mode="SEARCH", reporting_year=2024,
                                   query="盛美上海2024年年度报告合并利润表 净利润 本期"))
    plan = one_question("盛美上海2024年合并利润表中的净利润是多少？", [COMPANY], [need])
    state = advance_plan(plan, monkeypatch)
    assert state["status"] in {"CONTEXT_INSUFFICIENT", "REQUIRED_PUBLIC_FILING_UNAVAILABLE"}
    assert not state.get("pending")
    assert state["planning_tree"]["evidence_status"][0]["evidence_id"] == "profit"


def test_local_table_and_annual_requests_use_only_a_unique_matching_cell():
    from finresearch.workflow.orchestration.planning_tree import compile_tree_materials

    def cell(ref, metric, year=2024):
        return dict(locator_id=ref, company_id=COMPANY, document_id="annual", fiscal_year=2024,
                    reporting_year=year, metric_id=metric, statement_scope="CONSOLIDATED", unit="CNY_YUAN",
                    table="合并报表", pdf_page=2, header_page=1, header_excerpts=["单位元"],
                    row_prefix="项目", row_line_count=1, column_index=0)

    def bind(rows):
        catalog = dict(scope=SCOPE, corpus_snapshot_id="unit", registry_sha256="1"*64, mapping_sha256="2"*64,
                       protocol_sha256="3"*64, documents=[], metric_locations=rows,
                       calculation_slots={}, capabilities=[])
        return {b.evidence_id: b for b in compile_tree_materials(example_plan(), catalog).bindings}

    cash = cell("cash-local", "operating_cash_flow_net")
    revenue = cell("rev-local", "revenue")
    found = bind([cash, revenue])
    assert found["cash"].status == found["income"].status == "READY"
    assert found["cash"].metric_location.locator_id == "cash-local"
    for wrong in [dict(cash, company_id="002371.SZ"), dict(cash, reporting_year=2023)]:
        assert bind([wrong])["cash"].status == "UNMAPPED"
    assert bind([cash, dict(cash, locator_id="cash-copy")])["cash"].status == "UNMAPPED"


def test_income_table_keeps_parent_profit_separate_from_total_and_rejects_bad_headers():
    from types import SimpleNamespace as Box
    from workbench.research_review import bind_protocol_ranges
    from finresearch.workflow.evidence.context_derived_amounts import parse_reviewed_cell
    from finresearch.contracts.derived_amounts import ReviewedAmountRule
    from finresearch.contracts.context_quality_v2 import SourceRange

    def bind(label, heading="合并利润表", year=2023):
        pages = {("annual", 1): Box(normalized_text=heading+"\n单位:元 币种:人民币\n项目 附注 2024年度 2023年度"),
                 ("annual", 2): Box(normalized_text='五、净利润(净亏损以“-”号填\n20.00 15.00\n列)\n1.归属于母公司股东的净利润 19.00 12.00')}
        doc = Box(ts_code=COMPANY, reporting_period="2024", published_on="2025-03-01", document_type="ANNUAL_REPORT_FULL")
        sources = Box(by_page=pages, corpus=Box(documents={"annual":doc}))
        need = dict(id="profit", kind="REPORTED_AMOUNT", company_id=COMPANY, fiscal_year=year, unit="CNY_YUAN",
                    statement_scope="CONSOLIDATED", table_target=dict(statement="INCOME_STATEMENT", row_label=label),
                    source_target=dict(kind="FILING_TABLE", reporting_year=2024), purpose="核对利润")
        tree = dict(proposal=dict(scope=SCOPE, answer_items=[{"item_id":"i"}], evidence_needs=[need]),
                    evidence_status=[dict(evidence_id="profit", company_id=COMPANY, mandatory=True,
                        need={"kind":"TEXT_EVIDENCE"}, uses=[{"answer_item_id":"i"}])])
        row = dict(item_id="i", facets=[])
        bind_protocol_ranges(sources, tree, {COMPANY:[row]})
        if not row["facets"]:
            return None
        facet, = row["facets"]
        rule, = facet["amount_rules"]
        assert facet["planning_bindings"][0]["amount_rule_id"] == rule["rule_id"]
        regions = []
        for w in facet["alternatives"][0]:
            n = w["pdf_page"]
            text = "\n".join(pages["annual", n].normalized_text.splitlines()[w["line_start"]-1:w["line_end"]])
            origin = SourceRange.model_construct(document_id="annual", document_sha256="1"*64, snapshot_id="s",
                                                 pdf_page=n, start=0, end=len(text))
            regions.append(Box(company_id=COMPANY, fiscal_year=2024, text=text, origin=origin, issuer="issuer",
                               line_start=w["line_start"]))
        cell = parse_reviewed_cell(regions, ReviewedAmountRule.model_validate(rule))
        assert regions[-1].text[cell.source_range.start:cell.source_range.end] == cell.raw_literal
        return cell.raw_literal

    assert bind("净利润") == "15.00"
    assert bind("归属于母公司股东的净利润", year=2024) == "19.00"
    assert bind("归属于母公司所有者的净利润", year=2024) == "19.00"
    assert bind("净利润", heading="母公司利润表") is None
    assert bind("营业利润") is None


def test_profit_table_context_reuses_only_the_same_leafs_verified_header_and_rows():
    from types import SimpleNamespace as Box
    from workbench.research_review import bind_protocol_ranges

    doc = Box(ts_code=COMPANY, reporting_period="2024", published_on="2025-03-01", document_type="ANNUAL_REPORT_FULL")
    pages = {("annual", 1): Box(normalized_text="合并利润表\n单位:元 币种:人民币\n项目 附注 2024年度 2023年度"),
             ("annual", 2): Box(normalized_text="五、净利润(净亏损以“-”号填列) 20.00 15.00"),
             ("annual", 3): Box(normalized_text="综合收益总额 21.00 16.00")}
    sources = Box(by_page=pages, corpus=Box(documents={"annual":doc}),
                  inputs=Box(snapshot_id="sample", configs={"ranking":{"top_k":1}}),
                  retriever=Box(retrieve=lambda *_: Box(hits=[])))
    target = dict(kind="FILING_TABLE", reporting_year=2024)
    context = dict(id="context", kind="TEXT_EVIDENCE", company_id=COMPANY, fiscal_year=2024,
                   source_target=target, purpose="核对表头", query="合并利润表 单位 2024年度 2023年度 净利润")
    amount = dict(id="profit", kind="REPORTED_AMOUNT", company_id=COMPANY, fiscal_year=2024, unit="CNY_YUAN",
                  statement_scope="CONSOLIDATED", table_target=dict(statement="INCOME_STATEMENT", row_label="净利润"),
                  source_target=target, purpose="核对利润")
    sibling = dict(context, id="other")
    needs = [context, sibling, amount, dict(amount, id="previous", fiscal_year=2023)]
    tree = dict(proposal=dict(scope=SCOPE, answer_items=[dict(item_id="i")], evidence_needs=needs),
                evidence_status=[dict(evidence_id=e["id"], company_id=COMPANY, mandatory=True,
                    need=e if e["kind"] == "TEXT_EVIDENCE" else {"kind":"TEXT_EVIDENCE"},
                    uses=[dict(answer_item_id="i", leaf_id="b" if e is sibling else "a")]) for e in needs])
    row = dict(item_id="i", facets=[])
    bind_protocol_ranges(sources, tree, {COMPANY:[row]})
    fact, = [f for f in row["facets"] if f["scope_kind"] == "FACT"]
    assert [r["pdf_page"] for r in fact["alternatives"][0]] == [1, 2]
    assert [b["evidence_id"] for b in fact["planning_bindings"]] == ["context"]
    assert not fact.get("amount_rules")


def test_split_product_revenue_table_is_an_excerpt_not_a_guessed_amount():
    from types import SimpleNamespace as Box
    from workbench.research_review import bind_protocol_ranges
    doc = Box(ts_code=COMPANY, reporting_period="2024", published_on="2025-03-01", document_type="ANNUAL_REPORT_FULL")
    pages = {("annual", 1): Box(normalized_text="单位:元 币种:人民币\n主营业务分产品情况\n分产品 营业收入 营业成本\n设备甲 20.00 10.00"),
             ("annual", 2): Box(normalized_text="设备乙 30.00 20.00\n主营业务分地区情况\n境内 50.00 30.00")}
    sources = Box(by_page=pages, corpus=Box(documents={"annual":doc}),
                  inputs=Box(snapshot_id="sample", configs={"ranking":{"top_k":1}}),
                  retriever=Box(retrieve=lambda *_: Box(hits=[])))
    row = dict(item_id="i", facets=[])
    need = dict(id="products", kind="TEXT_EVIDENCE", company_id=COMPANY, fiscal_year=2024, query="营业收入构成 分产品",
                source_target=dict(kind="FILING_TABLE", reporting_year=2024), purpose="核实产品收入")
    bind_protocol_ranges(sources, dict(proposal=dict(scope=SCOPE, answer_items=[row], evidence_needs=[need]),
        evidence_status=[dict(evidence_id="products", company_id=COMPANY, mandatory=True,
                              need=need, uses=[{"answer_item_id":"i"}])]), {COMPANY:[row]})
    facet, = row["facets"]
    assert "amount_rules" not in facet
    assert [(w["pdf_page"], w["line_end"]) for w in facet["alternatives"][0]] == [(1,4),(2,1)]


def test_accounting_dates_amounts_and_cutoff_are_distinct():
    from types import SimpleNamespace as Box
    from finresearch.contracts.research_v2 import PlanningRequest
    from finresearch.workflow.orchestration.research_planner import precheck

    inputs = Box(registered_companies=[COMPANY], configs={"ranking":{"aliases":{COMPANY:["盛美上海"]}}}, protocol=SCOPE)
    def result(question):
        return precheck(PlanningRequest(question=question, request_id="date-check", explicit_scope=SCOPE), inputs)[0]
    assert result("盛美上海2024年营收有2000亿元吗？") == "READY"
    assert result("截至2024年12月31日，盛美上海应收账款余额是多少？以2025年4月30日前披露的年报为准。") == "READY"
    assert result("只使用截至2024年12月31日已公开的信息研究盛美上海。") == "REJECTED"
    assert result("盛美上海以2024年6月30日前披露的信息为准。") == "REJECTED"
    assert result("盛美上海2021年营业收入？") == "REJECTED"


def test_prose_accepts_period_lists_but_requires_support_for_multiples():
    from finresearch.workflow.analysis.analysis_validation import is_qualitative_judgment
    for text in ["2023、2024年合并口径一致", "2023 — 2024年营业收入增长", "2023年和2024年收入"]:
        assert is_qualitative_judgment(text, COMPANY, SCOPE["fiscal_years"])
    for text in ["同比增长两成", "增长三倍", "同比下降一成半", "2022、2024年", "较上期增长20%"]:
        assert not is_qualitative_judgment(text, COMPANY, SCOPE["fiscal_years"])


def test_no_new_followup_result_keeps_prior_evidence_and_outcome():
    from types import SimpleNamespace as Box
    from finresearch.contracts.metrics import stable_sha256
    from finresearch.workflow.orchestration.planning_tree import bind_node_read

    need = {"kind":"TEXT_EVIDENCE", "company_id":COMPANY}
    owner = dict(need=need, company_id=COMPANY, node_id="n", proof="adopted", planning_sha256="plan")
    workset = dict(planning_sha256="plan", leaf_evidence={"n":[{"refs":["prior"]}]})
    packet = Box(company_id=COMPANY, model_dump=lambda **_: {"planning_leaf_workset":dict(workset)},
                 model_copy=lambda update: Box(**update))
    actual = dict(need, local_id="need-"+stable_sha256(need)[:28])
    for outcome in ("NO_HIT", "UNAVAILABLE", "AMBIGUOUS", "TRANSIENT_FAILURE"):
        result = Box(actual_need=Box(model_dump=lambda **_: actual), status=outcome, action_id="read")
        new = bind_node_read(packet, Box(results=[result]), None, owner).planning_leaf_workset
        assert new["node_read"]["no_new_evidence"] and new["node_read"]["outcome"] == outcome
        assert new["leaf_evidence"] == workset["leaf_evidence"]


def test_terminal_report_is_based_only_on_receipted_evidence():
    from finresearch.contracts.metrics import stable_sha256
    from workbench.limited_report import limited_report
    plan = example_plan()
    cell = dict(company_id=COMPANY, fiscal_year=2024, document_id="annual", metric_id="revenue",
                statement_scope="CONSOLIDATED", unit="CNY_YUAN", pdf_page=8)
    constraint = {"metric":cell, "excerpt":None}
    proof = dict(kind="MAPPED_METRIC", observation_id="obs", source_sha256=stable_sha256(constraint),
                 location=cell, value="100.00", unit="CNY_YUAN", row=dict(document_id="annual", document_sha256="1"*64,
                 pdf_page=8, line_start=2, line_end=2, text="营业收入 100.00"))
    row = dict(need=dict(company_id=COMPANY, fiscal_year=2024, metric_id="revenue"), expected_source=constraint,
               trace={"evidence_id":"income", "answer_item_ids":["item-1"]},
               actual_reads=[dict(status="FOUND", refs=[dict(record_id="obs", kind="OBSERVATION", version=1)],
                                  source_verification=proof)])
    state = dict(status="MODEL_OUTPUT_INVALID", validation={"raw_text":"虚构营收5000亿元"},
                 planning_tree=dict(proposal=plan, reviewed_execution=[row]))
    report = limited_report("fresh", state)
    assert report["status"] == "资料整理" and "100.00" in report["markdown"]
    assert report["resultKind"] == "SOURCES_ONLY" and report["sourceOnly"]
    assert "资料整理" in report["markdown"] and "未形成正式文章" in report["markdown"]
    assert "5000" not in report["markdown"] and "现金流" in report["markdown"]
    assert report["citations"][0]["regions"][0]["page"] == 8
    for status in ("AUTHOR_HANDOFF_INCOMPLETE", "RESEARCH_PENDING"):
        stopped = dict(state, status=status, research={"writer_blockers": ["UNUSABLE_AMOUNT"]})
        assert limited_report("fresh", stopped)["citations"] == report["citations"]
    for hard_stop in ("CANCELLED","AWAITING_RESPONSE","WAITING_INPUT","REQUIRES_NEW_SNAPSHOT","UNKNOWN","RESEARCH_PENDING"):
        assert limited_report("fresh", dict(state, status=hard_stop)) is None
    proof["observation_id"] = "other"
    assert limited_report("fresh", state) is None


def test_readiness_reuses_only_identical_inputs_within_one_action(monkeypatch):
    from types import SimpleNamespace
    from finresearch.workflow.analysis.context_readiness import assess_readiness
    from finresearch.workflow.orchestration.input_check_scope import static_input_scope, release_static_inputs
    from finresearch.workflow.writing import context_author
    import os
    calls = []
    def build(*args):
        calls.append(args[-2]["research_revision"])
        raise ValueError("missing material")
    monkeypatch.setattr(context_author, "build_handoff", build)
    spec = SimpleNamespace(digest="a"*64, protocol_sha256="b"*64)
    def assess(revision):
        return assess_readiness(spec, [], [], {}, {}, {}, "", {"research_revision": revision}, "c"*64)
    with static_input_scope():
        a = assess(1)
        a.report.preflight["errors"].clear()
        assert assess(1).report.preflight["errors"]
        assert assess(2).report.input_revision == 2
        release_static_inputs()
        assess(2)
    assert calls == ([1, 2, 2] if os.name == "nt" else [1, 1, 2, 2])


def test_limited_report_preserves_only_growth_backed_by_both_originals_and_calculation():
    from finresearch.contracts.metrics import stable_sha256
    from workbench.limited_report import limited_report
    plan, rows = example_plan(), []
    for year, key, value in ((2023, "base", "100"), (2024, "income", "110")):
        if year == 2023:
            plan["evidence_needs"].append(dict(plan["evidence_needs"][-1], id=key, fiscal_year=year))
        facts = dict(company_id=COMPANY, fiscal_year=year, metric_id="revenue")
        constraint = dict(statement=facts)
        proof = dict(facts, kind="STATEMENT_FIELD", provider="EASTMONEY", statement_scope="CONSOLIDATED",
                     unit="CNY_YUAN", value=value, source_sha256=stable_sha256(constraint))
        rows.append(dict(need=facts, expected_source=constraint, trace=dict(evidence_id=key),
                         actual_reads=[dict(status="FOUND", source_verification=proof,
                            refs=[dict(kind="OBSERVATION", record_id=key)])]))
    plan["evidence_needs"].append(dict(id="growth", kind="CALCULATION", company_id=COMPANY, mandatory=True,
        formula_id="period_growth_v1", input_ids=["income", "base"], purpose="核对营收增速"))
    result = dict(status="FOUND", refs=[dict(kind="CALCULATION", record_id="calc")],
                  calculated_values=[dict(unit="RATIO", value="0.1")])
    rows.append(dict(need=dict(company_id=COMPANY), trace=dict(evidence_id="growth"), actual_reads=[result]))
    state = dict(status="MODEL_OUTPUT_INVALID", planning_tree=dict(proposal=plan, reviewed_execution=rows))
    article = limited_report("offline", state)
    assert "10.00%" in article["markdown"] and "核对营收增速" not in article["markdown"]
    assert article["blocks"][1]["spans"][0]["citation_numbers"] == [1, 2]
    result["calculated_values"][0]["value"] = "0.2"
    assert "%" not in limited_report("offline", state)["markdown"]


def test_one_slow_lookup_or_missing_page_does_not_lose_parallel_disclosures():
    import pytest
    from types import SimpleNamespace as Box
    from finresearch.storage.session_store import UnsafeResume
    from workbench.research_review import bind_protocol_ranges
    ids = ["slow", "normal"]
    needs = [dict(id=k, company_id=COMPANY, kind="TEXT_EVIDENCE", fiscal_year=2024, query=q,
                  purpose=q, source_target=dict(kind="FILING_SECTION"))
             for k, q in zip(ids, ["公司经营风险", "本期净额变动原因说明"])]
    tree = dict(evidence_status=[dict(need=n, company_id=COMPANY, mandatory=True, evidence_id=n["id"],
                                      uses=[dict(answer_item_id=n["id"])]) for n in needs],
                proposal=dict(scope=SCOPE, answer_items=[{}, {}], evidence_needs=needs))
    failure = TimeoutError
    def search(query, method):
        if query.question != needs[1]["query"]:
            raise failure("source")
        return Box(hits=[Box(chunk=Box(document_id="ar", pdf_page=page, line_start=1, line_end=3))
                         for page in (10, 11)])
    sources = Box(retriever=Box(retrieve=search), by_page={("ar", 11):Box(
                  normalized_text="年报\n本期净额变动原因说明：客户结算\n进度加快。")},
                  inputs=Box(snapshot_id="snapshot", configs={"ranking":{"top_k":2}}))
    rows = [dict(item_id=k, facets=[]) for k in ids]
    bind_protocol_ranges(sources, tree, {COMPANY:rows})
    assert not rows[0]["facets"]
    assert rows[1]["facets"][0]["alternatives"][0][0]["pdf_page"] == 11
    failure = UnsafeResume
    with pytest.raises(UnsafeResume):
        bind_protocol_ranges(sources, tree, {COMPANY:rows})


def test_amount_header_can_be_delivered_by_its_original_page_only():
    """The income header may be shared with a separate revenue observation."""
    from types import SimpleNamespace as Box
    from finresearch.contracts.planning_tree import ReviewedNeedTrace
    from finresearch.contracts.research_v2 import VersionRef
    from finresearch.workflow.orchestration.planning_tree import planning_leaf_workset, project_planning_leaves

    def ref(name):
        return dict(record_id=name, kind="EVIDENCE", version=1)
    def location(page, line, text):
        return dict(document_id="annual", document_sha256="1"*64, snapshot_id="index", pdf_page=page,
                    line_start=line, line_end=line, text=text, document_published_on="2025-03-01")
    header = location(4, 22, "项目 2024年度 2023年度")
    amount = location(5, 40, "净利润 20.00 10.00")
    def record(name, loc):
        return dict(ref=ref(name), lifecycle="CURRENT", payload=dict(kind="EVIDENCE", company_id=COMPANY,
                    fiscal_year=2024, locators=[loc]))
    target = Box(id="net", kind="REPORTED_AMOUNT")
    link = Box(evidence_id="net", company_id=COMPANY, mandatory=True, status="AWAITING_C2",
               uses=[Box(answer_item_id="item", leaf_id="net")])
    tree = Box(catalog=Box(digest="c"), digest="tree", unavailable_inputs=set(), allow_local_item_limits=True,
        compilation=Box(planning_sha256="p", bindings=[link], _bypassed_leaves=set),
        proposal=Box(answer_items=[Box(item_id="item", company_ids=[COMPANY])], evidence_needs=[target], question_trees=[]))
    needs, traces, records, reads = [], [], [], []
    for name, loc in [("header", header), ("amount", amount)]:
        need = dict(local_id=name)
        needs.append(Box(local_id=name, model_dump=lambda mode,n=need:n))
        traces.append(ReviewedNeedTrace(need_id=name, evidence_id="net", amount_rule_id="rule",
                                       origin='C2_REVIEW', reason='核对净利润', answer_item_ids=['item']))
        records.append(Box(ref=VersionRef(**ref(name)), lifecycle="CURRENT",
                           payload=Box(kind="EVIDENCE", locators=[Box(**loc)])))
        reads.append(dict(company_id=COMPANY, bindings=[dict(need=need)], result=dict(status="FOUND",refs=[ref(name)])))
    review = Box(planning_sha256="p", catalog_sha256="c", needs=traces, source_constraints={})
    work = planning_leaf_workset(tree, Box(tree_review=review, company_id=COMPANY, base_needs=needs, planned_needs=[]),
                                 reads, records)
    def delivered(heading):
        cards = [record("page", heading), record("amount", amount)]
        packet = dict(records=cards, spec=dict(scope=SCOPE))
        manifest = dict(quote_source_ranges={}, record_delivery=[
            dict(ref=c["ref"], lifecycle="CURRENT", text_delivery=["SELECTED_RANGES_ONLY"]) for c in cards],
            source_slice_ranges={k:dict(source_ref=ref(k), start=0, end=len(loc["text"]), locator_index=0,
                **{f:loc[f] for f in ("document_id","document_sha256","snapshot_id","pdf_page")})
                for k,loc in [("page", heading), ("amount",amount)]})
        return project_planning_leaves(work, manifest, packet)["leaf_evidence"]["net"][0]
    assert delivered(header)["refs"] == [ref("amount"), ref("page")]
    assert delivered(dict(header, document_sha256="2"*64))["state"] == "NOT_DELIVERED"
    assert delivered(dict(header, line_start=1, line_end=1))["state"] == "NOT_DELIVERED"


def test_unavailable_ratio_needs_the_exact_item_receipt_and_never_becomes_a_value():
    from types import SimpleNamespace as Box
    from finresearch.contracts.metrics import stable_sha256
    from finresearch.workflow.analysis.context_fulfillment import noncomparable_reads
    unit = Box(status="LIMITED", company_id=COMPANY, item_id="cash")
    calc = dict(status="NEGATIVE_BASE", company_id=COMPANY, value=None)
    payload = dict(kind="CALCULATION", slot="operating_cash_flow_net_growth", calculation=calc)
    record = dict(ref=dict(record_id="calc"), lifecycle="CURRENT", validation="SOURCE_CHECKED", payload=payload)
    need = dict(kind="CALCULATION", company_id=COMPANY, calculation_slot=payload["slot"], answer_item_ids=["cash"])
    receipt = dict(actual_need=need, status="UNAVAILABLE", failure_type="NEGATIVE_BASE",
                   content_sha256=stable_sha256([dict(record_id="calc", payload=payload)]))
    context = dict(canonical_packet=dict(material_results=[receipt]))
    def verified():
        return noncomparable_reads(unit, {"calc":record}, context)
    assert verified() == {"calc":record}
    unit.item_id = "different"
    assert not verified()
    unit.item_id = "cash"
    receipt["content_sha256"] = "0"*64
    assert not verified()


def test_unavailable_comparison_keeps_delivered_inputs_without_an_extra_call():
    from finresearch.workflow.orchestration.node_analysis import material_limit
    ref = dict(record_id="cash24", version=1, kind="OBSERVATION")
    rows = [dict(company_id=COMPANY, evidence_id="cash", kind="METRIC", state="DELIVERED", refs=[ref]),
            dict(company_id=COMPANY, evidence_id="growth", kind="CALCULATION", state="NOT_COMPARABLE",
                 refs=[], mandatory=True, calculation_limits=["NEGATIVE_BASE"])]
    workset = dict(company_id=COMPANY, planning_sha256="1"*64, leaf_evidence={"comparison": rows},
                   trees=[dict(answer_item_id="item", root_id="parent")])
    summary, stamp = material_limit(workset, "item", "comparison")
    assert summary["evidence_refs"] == [ref] and summary["status"] == "LIMITED"
    assert "上期为负" in summary["conclusion"]
    rows[0]["state"] = "AVAILABLE"
    assert material_limit(workset, "item", "comparison") == (summary, stamp)
    rows[0]["kind"] = "TEXT_EVIDENCE"
    assert material_limit(workset, "item", "comparison") is None
    rows[0]["kind"] = "METRIC"
    workset["trees"][0]["root_id"] = "comparison"
    assert material_limit(workset, "item", "comparison") is None


def test_writer_accepts_a_group_of_registered_limits_but_not_a_partly_foreign_group():
    from finresearch.workflow.writing.context_writer import _known_reference
    known = dict(boundary={"b0001", "b0002"}, claim={"c0001", "c0002"}, number={"number-ratio"})
    assert _known_reference(known, "boundary", "b0001,b0002")
    assert not _known_reference(known, "boundary", "b0001,b0999")
    assert not _known_reference(known, "claim", "c0001,c0002")
    assert _known_reference(known, "number", "number-ratio:2")


def single_leaf_review(pipe, state, *, missing_base=False):
    from workbench.research import unpack_user

    pending = state["pending"]
    assert pending["identity"]["role"] == "ANALYSIS"
    data = unpack_user(json.loads(pending["messages"][1]["content"]))["projection"]
    rows = data["planning_leaf_workset"]["leaf_evidence"]["check"]
    refs = [ref for row in rows for ref in row["refs"]]
    limit = ("缺少上期营业收入，无法核实同比增速。" if missing_base else "仅核对本公司当期合并营业收入。")
    fact = "已核对指定年度合并利润表中的营业收入。"
    leaf = dict(leaf_id="check", status="LIMITED" if missing_base else "ANSWERED", conclusion=fact,
                evidence_ids=["income"] if missing_base else [row["evidence_id"] for row in rows if row["refs"]],
                limitation="上年合并收入未取得，不能计算增速。" if missing_base else limit)
    item = dict(company_id=data["company_id"], item_id="item-1", status="LIMITED", evaluation_source="MODEL_SELF",
                finding_refs=[], finding_reviews=[], gap_refs=[], explanation=fact, leaf_answers=[leaf],
                limitation_requirements=[dict(reason_code="SOURCE_BOUNDARY", detail=limit, refs=refs)])
    reply = dict(wire_contract="CONTEXT_ANALYSIS_SELECTION_2", contract_revision="unified_quality_1",
                 proposal=dict(reviewed_refs=refs, mutations=[], relations=[], needs=[]),
                 answer_item_evaluations=[item], need_evaluations=[], evidence_uses=[], finding_boundaries=[])
    pipe.submit(pending["request_id"], json.dumps(reply, ensure_ascii=False))
    return pipe.advance()


def growth_plan():
    current = example_plan()["evidence_needs"][-1]
    previous = dict(current, id="previous", fiscal_year=2023)
    growth = dict(id="growth", company_id=COMPANY, mandatory=True, purpose="核对合并营收增速",
                  kind="CALCULATION", calculation_slot="revenue_growth", formula_id="period_growth_v1",
                  output_unit="RATIO", input_ids=["income", "previous"])
    return one_question("盛美上海2024年度合并营业收入金额和同比增速是多少？",
                        [COMPANY], [current, previous, growth])


def test_existing_growth_cannot_be_waived_by_claiming_the_base_is_missing(monkeypatch):
    def check(pipe, state):
        result = single_leaf_review(pipe, state, missing_base=True)
        assert "pending" not in result
        assert any("REQUIRED_NUMBER_NOT_ADOPTED" in msg for msg in result["research"]["writer_blockers"])
    advance_plan(growth_plan(), monkeypatch, check=check)


def test_missing_registered_growth_input_keeps_only_the_verified_annual_amount(monkeypatch):
    def missing(params):
        return b'{"data":[]}' if params["dates"].startswith("2023") else statement(params)
    def check(pipe, state):
        result = single_leaf_review(pipe, state, missing_base=True)
        assert result.get("pending", {}).get("identity", {}).get("role") == "WRITER", (
            result["status"], result.get("research", {}).get("writer_blockers"))
        from workbench.research import unpack_user
        data = unpack_user(json.loads(result["pending"]["messages"][1]["content"]))
        checks = data["final_author_checklist"]
        assert checks["must_display_calculations"] == []
        assert {o["item_id"] for o in checks["unavailable_calculations"]} == {None, "item-1"}
        assert all(not o["number_slot_ids"] and o["calculation_slot"] == "revenue_growth"
                   for o in checks["unavailable_calculations"])
        assert any(q["requirement"]["detail"] == "上年合并收入未取得，不能计算增速。"
                   for q in data["projection"]["writer_catalog"]["qualifiers"].values())
        submit_amount_article(pipe, result, "缺少上年金额，无法核实同比增速。")
    advance_plan(growth_plan(), monkeypatch, fetch=missing, check=check)


def submit_amount_article(pipe, state, gap, *, try_ranking=False):
    from workbench.research import unpack_user

    pending = state["pending"]
    data = unpack_user(json.loads(pending["messages"][1]["content"]))
    catalog = data["projection"]["writer_catalog"]
    amount, = catalog["required_number_slot_ids"]
    handle, = catalog["statements"]
    assert catalog["statements"][handle]["company_id"] == COMPANY
    boundaries = catalog["boundaries"]
    local = ",".join(b for b in boundaries if not boundaries[b]["allow_document_scope"])
    global_ids = ",".join(b for b in boundaries if boundaries[b]["allow_document_scope"])
    fact = "盛美上海的合并营业收入为{{number:" + amount + ":2}}。{{claim:" + handle + "}}"
    reply = dict(wire_contract="QUALITY_WRITER_SELECTION_3", **data["binding"], paragraphs=[
        dict(paragraph_id="value", text=fact + gap + "{{boundary:" + local + "}}"),
        dict(paragraph_id="scope", boundary_scope="DOCUMENT",
             text="仅使用截至资料截止日的已核数据，分析未经独立复核。{{boundary:" + global_ids + "}}")])
    if try_ranking:
        reply["paragraphs"][0]["optional_heading"] = "未经核实的行业第一"
        reply["paragraphs"][-1]["optional_heading"] = "研究范围"
        reply["paragraphs"].insert(1, dict(paragraph_id="rank",
                                          text="盛美上海的营收跑赢北方华创。{{claim:" + handle + "}}"))
    pipe.submit(pending["request_id"], json.dumps(reply, ensure_ascii=False))
    result = pipe.advance()
    assert result["status"] == "PUBLISHED", result.get("validation", {}).get("errors")
    assert result["validation"]["accepted"]
    article = ResearchPipeline.open(pipe.directory).status()["publication"]["outputs"]
    assert article["article.json"]["authoring_mode"] == "AI_PARAGRAPHS"
    assert gap in article["report.md"] and "100.00元" in article["report.md"].replace("\\", "")
    assert "/data/0/OPERATE_INCOME" in json.dumps(article["citation_map.json"])
    return article


@pytest.mark.parametrize('reverse', [False, True])
def test_independent_company_amount_reaches_writer_with_the_other_company_gap(monkeypatch, reverse):
    other = "002371.SZ"
    need = example_plan()["evidence_needs"][-1]
    plan = one_question("北方华创和盛美上海2024年的合并营业收入分别是多少？", [COMPANY, other] if reverse else [other, COMPANY],
                        [dict(need, company_id=other, id="missing"), need])
    def check(pipe, state):
        result = single_leaf_review(pipe, state)
        assert result.get("pending", {}).get("identity", {}).get("role") == "WRITER", result["status"]
        from workbench.research import unpack_user
        payload = unpack_user(json.loads(result["pending"]["messages"][1]["content"]))["projection"]
        assert [r["company_id"] for r in payload["stop_detail"]["unavailable_items"]] == [other]
        assert any(other in q["requirement"]["detail"] for q in payload["writer_catalog"]["qualifiers"].values())
        article = submit_amount_article(pipe, result, "北方华创的营收缺少可核对资料，暂时无法比较。", try_ranking=True)
        assert "未经核实的行业第一" not in article["report.md"] and "## 研究范围" in article["report.md"]
        removed, = [event for event in article["context.json"]["writer_projection"]
                    if event["kind"] == "WRITER_HEADING_OMITTED"]
        assert removed["paragraph_id"] == "value"
        assert "跑赢" not in article["report.md"]
        assert "有可用证据的公司为 1 / 2 家" in article["report.md"]
        assert article['final_state.json']['overall_status'] == 'PARTIAL'
        assert payload['stop_detail']['sample_coverage'][0]['without_evidence'] == [other]
        assert len(list((pipe.directory / 'requests').glob('*.json'))) == 3
    advance_plan(plan, monkeypatch, check=check)


def test_no_verified_company_records_return_only_the_failed_read_receipts(monkeypatch):
    other = "002371.SZ"
    need = example_plan()["evidence_needs"][-1]
    plan = one_question("两家公司的合并营业收入分别是多少？", [other, COMPANY],
                        [dict(need, company_id=other, id="missing"), need])
    def check(pipe, state):
        assert state["status"] == "REQUIRED_PUBLIC_FILING_UNAVAILABLE" and "pending" not in state
        receipts = state["planning_tree"]["public_filing_retrieval"]
        assert {r["field"]["company_id"] for r in receipts} == {COMPANY, other}
        assert all(r["failure_type"] and not r["source_confirmed"] for r in receipts)
        from workbench.limited_report import limited_report
        notice = limited_report("empty", state)
        assert notice["resultKind"] == "NO_MATERIAL" and not notice["citations"]
        assert all(code in notice["markdown"] for code in [COMPANY, other])
        assert "未取得可用资料" in notice["markdown"] and "发布" not in notice["status"]
        assert [json.loads(p.read_bytes())["identity"]["role"]
                for p in (pipe.directory / "requests").glob("*.json")] == ["PLANNER"]
    advance_plan(plan, monkeypatch, fetch=lambda params: b'{"data":[]}', check=check, companies=[COMPANY, other])


def test_mixed_parent_uses_the_original_growth_request_once(monkeypatch):
    plan = growth_plan()
    intro = example_plan()
    question = plan["goal"] + "公司主营业务是什么？"
    disclosure = dict(intro["answer_items"][0], parent_requirement_id="req-1",
                      question=question[len(plan["goal"]):], question_spans=[
                          dict(start=len(plan["goal"]), end=len(question), text=question[len(plan["goal"]):])])
    plan["goal"] = question
    plan["answer_items"].append(disclosure)
    plan["question_trees"].append(intro["question_trees"][0])
    plan["evidence_needs"].append(intro["evidence_needs"][0])
    state = advance_plan(plan, monkeypatch)
    numbers = [r["need"] for r in state["planning_tree"]["reviewed_execution"]
               if r["need"]["kind"] in {"CALCULATION", "METRIC"}]
    assert all(n["answer_item_ids"] == ["item-1"] for n in numbers)
    assert sorted(n["local_id"] for n in numbers) == ["growth", "income", "previous"]


def test_both_annual_statements_keep_distinct_owners_without_inventing_growth(monkeypatch):
    from workbench.research import unpack_user

    other = "002371.SZ"
    need = example_plan()["evidence_needs"][-1]
    plan = one_question("盛美上海和北方华创当期合并营收分别是多少？", [COMPANY, other],
                        [need, dict(need, company_id=other, id="second")])
    def fetch(params):
        payload = json.loads(statement(params))
        if params["code"] == "SZ002371":
            payload["data"][0].update(SECUCODE=other, SECURITY_CODE=other[:6], OPERATE_INCOME=120)
        return json.dumps(payload).encode()
    def check(pipe, state):
        for company in [COMPANY, other]:
            assert state["pending"]["identity"]["company_id"] == company
            state = single_leaf_review(pipe, state)
        assert state["pending"]["identity"]["role"] == "WRITER"
        data = unpack_user(json.loads(state["pending"]["messages"][1]["content"]))
        catalog = data["projection"]["writer_catalog"]
        assert not data["projection"]["stop_detail"].get("unavailable_items")
        coverage, = data["projection"]["stop_detail"]["sample_coverage"]
        assert sorted(coverage["with_evidence"]) == sorted([COMPANY, other])
        assert not coverage["without_evidence"]
        assert not data["final_author_checklist"]["must_display_calculations"]
        assert len(catalog["required_number_slot_ids"]) == 2
        assert {c["company_id"] for c in catalog["statements"].values()} == {COMPANY, other}
        for claim in catalog["statements"].values():
            number, = claim["number_slots"]
            assert number["company_id"] == claim["company_id"]
    advance_plan(plan, monkeypatch, fetch=fetch, check=check, companies=[COMPANY, other])


def test_statement_results_distinguish_unavailable_and_wrong_issuer_with_a_working_sibling(monkeypatch):
    other = '002371.SZ'
    need = example_plan()['evidence_needs'][-1]
    plan = one_question('两家公司的合并营业收入分别是多少？', [other, COMPANY],
                        [dict(need, company_id=other, id='other'), need])
    for failure in ('TEMPORARY', 'IDENTITY_CONFLICT', 'INCOMPARABLE'):
        calls = []
        def fetch(params):
            calls.append(params)
            if failure == 'TEMPORARY' and '002371' in str(params):
                raise TimeoutError('offline timeout')
            if failure == 'INCOMPARABLE' and '002371' in str(params):
                raw = json.loads(statement(params))
                raw['data'][0].update(SECUCODE=other, SECURITY_CODE=other[:6], CURRENCY='USD')
                return json.dumps(raw).encode()
            return statement(params)  # The second issuer is deliberately wrong.
        state = advance_plan(plan, monkeypatch, fetch=fetch, companies=[COMPANY, other])
        assert len(calls) == 2 and state['pending']['identity']['company_id'] == COMPANY
        rows = {r['need']['company_id']:r for r in state['planning_tree']['reviewed_execution']}
        assert rows[other]['outcome']['issue'] == failure
        assert not rows[other].get('selected_material') and not rows[other]['outcome'].get('value')
        result = rows[COMPANY]['outcome']
        assert (result['company_id'], result['fiscal_year'], result['unit'], result['value']) == (COMPANY, 2024, 'CNY_YUAN', '100')
        assert result['version'] and result['location']['json_pointer'] == '/data/0/OPERATE_INCOME'


def test_statement_fallback_keeps_the_original_pdf_identity_and_only_the_registered_row():
    from finresearch.contracts.metrics import stable_sha256
    from finresearch.workflow.orchestration.material_outcomes import describe_materials
    from workbench.limited_report import limited_report
    location = dict(company_id=COMPANY, fiscal_year=2024, document_id='ar', metric_id='revenue',
                    statement_scope='CONSOLIDATED', unit='CNY_YUAN', pdf_page=17)
    source = dict(statement=dict(company_id=COMPANY, fiscal_year=2024), metric=None,
                  fallback_metric=location, excerpt=None)
    proof = dict(kind='MAPPED_METRIC', observation_id='obs', source_sha256=stable_sha256(source),
                 selected_source_sha256=stable_sha256(dict(metric=location, excerpt=None)),
                 location=location, value='321.00', unit='CNY_YUAN', row=dict(document_id='ar',
                 document_sha256='1'*64, pdf_page=17, line_start=4, line_end=4, text='营业收入 321.00'))
    row = dict(need=dict(kind='METRIC', company_id=COMPANY, fiscal_year=2024, metric_id='revenue'),
               expected_source=source, trace=dict(evidence_id='income'), actual_reads=[dict(status='FOUND',
               action_id='a', refs=[dict(record_id='obs', kind='OBSERVATION', version=1)], source_verification=proof)],
               public_filing_retrieval=dict(source='STRUCTURED_API', failure_type='TimeoutError'))
    tree = dict(proposal=example_plan(), reviewed_execution=[row])
    state = dict(status='RESOURCE_STOPPED', planning_tree=tree)
    describe_materials(tree)
    assert row['outcome']['channel'] == 'LOCAL' and row['outcome']['location']['pdf_page'] == 17
    assert '321.00' in limited_report('fallback', state)['markdown']
    proof['selected_source_sha256'] = '0'*64
    assert limited_report('fallback', state) is None


def test_published_article_keeps_local_limits_and_isolated_paragraphs_visible():
    from workbench.limited_report import article_result

    def label(**fields):
        return article_result({'final_state.json': fields})

    assert label(overall_status='COMPLETED') == ('PUBLISHED', '完整文章')
    for fields in [dict(overall_status='PARTIAL'), dict(limited_item_roots=[dict(item_id='sales')]),
                   dict(isolated_writer_paragraphs=['unverified-comparison'])]:
        assert label(**fields) == ('PARTIAL_PUBLISHED', '有限文章')


@pytest.mark.parametrize("reverse", [False, True])
def test_fact_collection_parent_reuses_only_adopted_children_without_model(monkeypatch, reverse):
    import sqlite3
    from workbench.research import unpack_user
    # A connection context commits or rolls back but does not close SQLite.
    # Keep the real read handles alive so GC cannot mask a Windows file lock.
    readers = []
    connect = sqlite3.connect
    def observe(database, *args, **kwargs):
        conn = connect(database, *args, **kwargs)
        if kwargs.get('uri') and 'mode=ro' in str(database):
            readers.append(conn)
        return conn

    monkeypatch.setattr(sqlite3, 'connect', observe)
    def check(pipe, state):
        reply = dict(leaf_id='leaf-income', status='ANSWERED', conclusion='已核对当期合并营业收入。',
                     evidence_ids=['income'], limitation='仅限合并口径。')
        pending = state['pending']
        assert pending['identity']['role'] == 'ANALYSIS'
        payload = unpack_user(json.loads(pending['messages'][1]['content']))['projection']
        assert payload['node']['node_id'] == 'leaf-income' and 'other_item_roots' not in payload
        pipe.submit(pending['request_id'], json.dumps(reply, ensure_ascii=False))
        result = pipe.advance()
        assert result.get('pending', {}).get('identity', {}).get('role') == 'WRITER', (
            result['status'], result.get('research', {}).get('writer_blockers'), result.get('validation'))
        data = unpack_user(json.loads(result['pending']['messages'][1]['content']))['projection']
        assert len(data['writer_catalog']['required_number_slot_ids']) == 1
        assert len(list((pipe.directory/'requests').glob('*.json'))) == 3
        submit_amount_article(pipe, result, '经营现金流和主营业务资料不足，暂时无法核实。')
        article = pipe.status()['publication']['outputs']
        assert article['final_state.json']['overall_status'] == 'PARTIAL'
        try:
            for conn in readers:
                with pytest.raises(sqlite3.ProgrammingError, match='closed'):
                    conn.execute('SELECT 1')
        finally:
            for conn in readers:
                conn.close()
    plan = example_plan()
    if reverse:
        plan['question_trees'][1]['nodes'][0]['child_ids'].reverse()
        plan['question_trees'].reverse()
    advance_plan(plan, monkeypatch, check=check)


def test_writer_rechecks_changed_handoff_and_keeps_generated_messages_isolated(monkeypatch):
    from finresearch.storage.session_store import UnsafeResume
    from finresearch.workflow.orchestration.input_check_scope import static_input_scope, release_static_inputs
    from finresearch.workflow.writing.context_writer import execution_messages

    def check(pipe, state):
        pipe.submit(state['pending']['request_id'], json.dumps(dict(leaf_id='leaf-income',
            status='ANSWERED', conclusion='已核对当期合并营业收入。', evidence_ids=['income'], limitation='仅限合并口径。')))
        pending = pipe.advance()['pending']
        assert pending['identity']['role'] == 'WRITER'
        with static_input_scope():
            prepared = pipe.author.load()
            artifact, packet = prepared.context_artifact, prepared.packet
            stage = packet.context_policy['stage_id']
            messages, _, _ = execution_messages(artifact, packet, stage)
            messages[1]['content'] = 'changed'
            assert execution_messages(artifact, packet, stage)[0] == pending['messages']
            assert execution_messages(artifact, packet, 'other')[0] != pending['messages']
            artifact['projection']['messages'][1]['content'] = 'changed'
            with pytest.raises(UnsafeResume):
                execution_messages(artifact, packet, stage)
            release_static_inputs()
            assert pipe.author.load().messages == pending['messages']

    advance_plan(example_plan(), monkeypatch, check=check)


def test_comparison_waits_for_two_children_and_does_not_see_sibling_materials(monkeypatch):
    from workbench.research import unpack_user

    def check(pipe, state):
        def pending_node():
            pending = state['pending']
            return unpack_user(json.loads(pending['messages'][1]['content']))['projection']
        def submit(reply):
            pipe.submit(state['pending']['request_id'], json.dumps(reply, ensure_ascii=False))
            return pipe.advance()
        for leaf, evidence in [('previous', 'previous'), ('income', 'income')]:
            message = pending_node()
            assert 'other_item_roots' not in message and message['node']['node_id'] == leaf
            state = submit(dict(leaf_id=leaf, status='LIMITED' if leaf == 'previous' else 'ANSWERED',
                conclusion='已核对合并营业收入。', evidence_ids=[evidence],
                limitation='只核实报表值，未核实分类是否有调整。' if leaf == 'previous' else ''))
        message = pending_node()
        assert set(message) == {'node','company_id'} and 'evidence' not in message['node']
        children = message['node']['children']
        assert [c['observations'][0]['year'] for c in children] == [2023, 2024]
        assert [c['status'] for c in children] == ['LIMITED', 'ANSWERED']
        state = submit(dict(node_id='compare', status='ANSWERED', conclusion='可以确认收入全面超过上年。',
            evidence_refs=[r for c in children for r in c['evidence_refs']], limitation=''))
        assert state.get('pending', {}).get('identity', {}).get('role') == 'WRITER', (
            state['status'], state.get('research', {}).get('writer_blockers'), state.get('author_preflight', {}).get('errors'))
        data = pending_node()
        assert '全面超过上年' not in str(data) and '分类是否有调整' in str(data)
        assert len(data['writer_catalog']['required_number_slot_ids']) == 2

    advance_plan(comparison_plan(), monkeypatch, check=check)


def comparison_plan():
    need = example_plan()['evidence_needs'][-1]
    plan = one_question('两年的合并营业收入是否可比？', [COMPANY], [dict(need, id='previous', fiscal_year=2023), need])
    root = dict(kind='SPLIT', id='compare', question=plan['goal'], reason='分别核对两期金额',
                child_ids=['previous','income'], combine=dict(check='判断两年是否可比', when_incomplete='说明比较限制'))
    leaves = [dict(kind='LEAF', id=n, question=n+'年度金额是多少？', reason='核对报表',
                   check='确认金额', evidence_ids=[n]) for n in root['child_ids']]
    plan['question_trees'][0].update(root_id='compare', nodes=[root, *leaves])
    return plan


def test_direction_shortcut_does_not_remove_another_companys_growth(monkeypatch):
    other = '002371.SZ'
    first = '盛美上海两年营业收入只需判断方向。'
    second = '北方华创2024年的营业收入同比增速是多少？'
    pair = growth_plan()['evidence_needs'][:2]
    plan = one_question(first, [COMPANY], pair)
    plan['goal'] += second
    plan['scope']['companies'] = [COMPANY, other]
    plan['answer_requirements'].append(dict(plan['answer_requirements'][0], requirement_id='rate', description=second))
    plan['answer_items'].append(dict(plan['answer_items'][0], item_id='growth', parent_requirement_id='rate',
        company_ids=[other], question=second,
        question_spans=[dict(start=len(first), end=len(first + second), text=second)]))
    extra = [dict(n, company_id=other, id='other-' + n['id']) for n in pair]
    plan['evidence_needs'].extend(extra)
    leaf = dict(plan['question_trees'][0]['nodes'][0], id='rate-leaf', question=second,
                evidence_ids=[n['id'] for n in extra])
    plan['question_trees'].append(dict(answer_item_id='growth', root_id=leaf['id'], nodes=[leaf]))
    state = advance_plan(plan, monkeypatch, companies=[COMPANY, other])
    calculations = [r['need'] for r in state['planning_tree']['reviewed_execution']
                    if r['need']['kind'] == 'CALCULATION']
    assert [(n['company_id'], n['calculation_slot']) for n in calculations] == [(other, 'revenue_growth')]


def test_independent_single_annual_item_does_not_inherit_another_firms_growth(monkeypatch):
    other = '002371.SZ'
    plan = growth_plan()
    clause = '另列北方华创2024年合并营业收入。'
    start = len(plan['goal'])
    plan['goal'] += clause
    plan['scope']['companies'] = [COMPANY, other]
    plan['answer_requirements'].append(dict(plan['answer_requirements'][0], requirement_id='only', description=clause))
    plan['answer_items'].append(dict(plan['answer_items'][0], item_id='amount', parent_requirement_id='only',
        company_ids=[other], question=clause, question_spans=[dict(start=start, end=start+len(clause), text=clause)]))
    plan['evidence_needs'].append(dict(plan['evidence_needs'][0], company_id=other, id='other'))
    leaf = dict(plan['question_trees'][0]['nodes'][0], id='other-leaf', question=clause, evidence_ids=['other'])
    plan['question_trees'].append(dict(answer_item_id='amount', root_id=leaf['id'], nodes=[leaf]))
    state = advance_plan(plan, monkeypatch, companies=[COMPANY, other])
    rows = [r['need'] for r in state['planning_tree']['reviewed_execution']]
    assert [(r['kind'], r['fiscal_year']) for r in rows if r['company_id'] == other] == [('METRIC', 2024)]
    assert any(r.get('calculation_slot') == 'revenue_growth' and r['company_id'] == COMPANY for r in rows)


def test_resuming_after_another_company_read_requires_the_original_owner_commit_and_material(monkeypatch):
    from types import SimpleNamespace
    from finresearch.storage.session_store import UnsafeResume
    from finresearch.workflow.orchestration import unified_research as research

    commit = dict(company_id=COMPANY, result=dict(operation_id='saved'), evaluated_material_sha256='original')
    store = SimpleNamespace(latest_quality_commit=lambda _: commit)
    engine = SimpleNamespace(session=SimpleNamespace(store=store))
    resume = research.UnifiedResearch._resume_company
    row = dict(company_id=COMPANY, status='ACCEPTED', accepted_commit_id='saved')
    monkeypatch.setattr(research, 'company_fingerprint', lambda store, company: 'original')
    resume(engine, row)
    for change in (dict(company_id='002371.SZ'), dict(accepted_commit_id='replacement'), dict(status='ANALYSIS_PENDING')):
        with pytest.raises(UnsafeResume):
            resume(engine, dict(row, **change))
    monkeypatch.setattr(research, 'company_fingerprint', lambda store, company: 'changed')
    with pytest.raises(UnsafeResume):
        resume(engine, row)


def test_incomplete_sample_limits_peer_rankings_but_allows_scope_and_time_comparisons():
    from finresearch.workflow.writing.context_writer import _unsupported_comparison
    coverage = [dict(item_id='income', with_evidence=[COMPANY], without_evidence=['002371.SZ'])]
    choices = dict(statements={'first': {'item_id': 'income'}, 'second': {'item_id': 'different'}})
    def rejected(text, claim='first'):
        return _unsupported_comparison(text, [('claim', claim)], choices, coverage)
    assert rejected('盛美上海2024年营收高于北方华创。')
    assert rejected('甲的收入跑赢乙。')
    assert not rejected('只核实了一家公司，不能判断甲是否跑赢乙。')
    assert not rejected('甲的收入高于2023年。')
    assert not rejected('甲的收入超过一亿元。')
    assert not rejected('另一组样本中甲的收入高于乙。', 'second')
