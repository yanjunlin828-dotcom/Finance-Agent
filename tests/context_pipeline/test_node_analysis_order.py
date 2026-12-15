"""Node scheduling and company handoff on the four-leaf C3 example."""
import json
from copy import deepcopy
from types import SimpleNamespace

import pytest

from finresearch.contracts.context_wire import WIRE
from finresearch.contracts.metrics import stable_sha256
from finresearch.contracts.research_v2 import PacketIdentity
from finresearch.storage.session_store import UnsafeResume
from finresearch.workflow.analysis.context_analysis import node_adoption_artifact
from finresearch.workflow.orchestration.context_profiles import (
    CANDIDATE_TREE_ANALYSIS, REVIEWED_CONTEXT_PROFILE, analysis_ingress_manifest)
from finresearch.workflow.orchestration.node_analysis import next_analysis_node


COMPANY = "002371.SZ"
ROOT = "q1"
BRANCH = "q1.1"
INCOME, CASH, COLLECTION, GAP = "q1.1.1", "q1.1.2", "q1.1.3", "q1.2"
LIMIT = "分子是经营活动现金流量净额，缺少同口径的客户销售收现。"
USES = {INCOME: ["D01","D02"], CASH: ["D03","D04"],
        COLLECTION: ["C04","C05","D01","D02","D03","D04"], GAP: ["C01","C02","C03","D01","D02","D03","D04"]}
TREE = {'answer_item_id': 'match',
 'nodes': [{'child_ids': ['q1.1', 'q1.2'],
            'combine': {'check': '依据直接孩子的方向与收现边界，以及已核验的增速差判断匹配程度。', 'when_incomplete': '保留已核验方向和增速，实际销售回款率受限时在根答标明。'},
            'id': 'q1',
            'kind': 'SPLIT',
            'question': '北方华创两年间收入和经营净现金流的增速与方向是否一致，现有报表能否核实客户实际销售回款率？',
            'reason': '先分别判断报表事实及其解释边界，再对照独立的增速差。'},
           {'child_ids': ['q1.1.1', 'q1.1.2', 'q1.1.3'],
            'combine': {'check': '综合两个方向叶，并说明相应比率能够支持到哪一步。', 'when_incomplete': '实际销售收现无法核实时，仅保留报表方向和已验比率。'},
            'id': 'q1.1',
            'kind': 'SPLIT',
            'question': '两项报表方向如何，现金流收入比能否独立核实真实销售收现？',
            'reason': '分别核对两项方向和真实收现的证据口径。'},
           {'check': '比较2024年合并营业收入与2023年比较值。',
            'evidence_ids': ['D01', 'D02'],
            'id': 'q1.1.1',
            'kind': 'LEAF',
            'question': '营业收入上升还是下降？',
            'reason': '比较两年同口径收入即可判断。'},
           {'check': '比较2024年合并经营活动现金流净额与2023年比较值。',
            'evidence_ids': ['D03', 'D04'],
            'id': 'q1.1.2',
            'kind': 'LEAF',
            'question': '经营活动现金流净额上升还是下降？',
            'reason': '比较两年同口径现金流净额即可判断。'},
           {'check': '核查两项同比及增速差，只有两个同比均有效时使用增速差。',
            'evidence_ids': ['C01', 'C02', 'C03'],
            'id': 'q1.2',
            'kind': 'LEAF',
            'question': '两项指标的变化幅度相差多少？',
            'reason': '已有明确的比较指标和公式。'},
           {'check': '核对两期比率与所用分子、分母；缺少匹配的销售收现证据时保留限定。',
            'evidence_ids': ['C04', 'C05'],
            'id': 'q1.1.3',
            'kind': 'LEAF',
            'question': '根据两年的经营净现金流收入比，能否核实客户实际销售回款率？',
            'reason': '合并报表可算经营净现金流与收入之比，但客户实际销售收现需要不同的分子和口径。'}],
 'root_id': 'q1'}
QUESTIONS = {n['id']: n['question'] for n in TREE['nodes']}
RECORD_IDS = {'C01': 'calc-period_growth_v1-fb8b325eb2a2ed85',
 'C02': 'calc-period_growth_v1-9741db98382437e1',
 'C03': 'calc-growth_gap_pp_v1-9615df8f79ad9ccf',
 'C04': 'calc-flow_to_flow_ratio_v1-0bfb301e96d6caec',
 'C05': 'calc-flow_to_flow_ratio_v1-3cb3e9da7dfe6d2f',
 'D01': 'obs-002371.SZ-revenue-2023-01-01_2023-12-31-v1-dc5ea4d5825b',
 'D02': 'obs-002371.SZ-revenue-2024-01-01_2024-12-31-v1-0c2188f9b21d',
 'D03': 'obs-002371.SZ-operating_cash_flow_net-2023-01-01_2023-12-31-v1-53dcd9ad12f8',
 'D04': 'obs-002371.SZ-operating_cash_flow_net-2024-01-01_2024-12-31-v1-4c82b46668d0'}

def ref(eid):
    return dict(record_id=RECORD_IDS[eid], version=1, kind='CALCULATION' if eid.startswith('C') else 'OBSERVATION')


def setup_case():
    tree = deepcopy(TREE)
    rows = {node: [dict(evidence_id=e, kind='CALCULATION' if e.startswith('C') else 'METRIC',
                       state='DELIVERED', refs=[ref(e)]) for e in ids] for node, ids in USES.items()}
    workset = dict(planning_sha256=stable_sha256(tree),company_id=COMPANY,trees=[tree],leaf_evidence=rows)
    base = dict(work_item_id="base",role="ANALYSIS",company_id=COMPANY,input_revision=16,
                spec_sha256=stable_sha256("spec"),packet_sha256=stable_sha256("base"),
                prompt_sha256=stable_sha256("prompt"),schema_sha256=stable_sha256("schema"),
                model_config_sha256=stable_sha256("model"),interpretation_sha256=stable_sha256("interpretation"))
    return workset, base


def select(store, ws, base):
    prepared = SimpleNamespace(identity=PacketIdentity.model_validate(base),
                               context={"projection":{"payload":{"planning_leaf_workset":ws}}})
    return next_analysis_node(store,prepared,"match")


class Registry:
    """Only the register/accept read interfaces used by the scheduler. No company graph writes."""
    def __init__(self, base):
        self.identities = {"base":base}
        self.commits = {}
        self.receipts = {}

    def work_ids(self):
        return list(self.identities)

    def packet(self, key):
        return {"identity":self.identities[key]}

    def analysis_result(self, key):
        return self.commits.get(key)

    def register(self, step):
        work = step["work_item_id"]
        self.identities[work] = dict(self.identities["base"],work_item_id=work,packet_sha256=stable_sha256(step))

    def accept(self, step, ws, *, status=None, foreign=False):
        key = step["node_id"]
        identity = self.identities[step["work_item_id"]]
        proof = dict(company_id=COMPANY,planning_sha256=ws["planning_sha256"],leaves={},roots={})
        evaluations = []
        if key in USES:
            ids = USES[key]
            status = status or ("LIMITED" if key==COLLECTION else "ANSWERED")
            answer = dict(leaf_id=key,status=status,conclusion="已核对报表或比率。",limitation=LIMIT if status!="ANSWERED" else "",evidence_ids=ids)
            evidence = [dict(evidence_id=r["evidence_id"],used_refs=r["refs"] if r["evidence_id"] in ids else [])
                        for r in ws["leaf_evidence"][key]]
            proof["leaves"][key] = dict(answer_item_id="match",question=QUESTIONS[key],answer=answer,
                evidence_sha256=stable_sha256(ws["leaf_evidence"][key]),evidence=evidence)
        else:
            status=status or "LIMITED"
            proof["roots"][key]=dict(answer_item_id="match",model_answer_status=status)
            evaluations=[dict(company_id=COMPANY,item_id="match",status=status,explanation="两项方向已核实，销售收现仍受限。",
                limitation_requirements=[dict(detail="报表口径有限。")],basis_refs=[ref("C03" if foreign else "D01")])]
        envelope=dict(identity=identity,raw_response_sha256=stable_sha256([key,status]),
                    response=dict(answer_item_evaluations=evaluations),context_acceptance=dict(planning_leaf_adoption=proof))
        self.commits["analysis-"+identity["packet_sha256"][:32]]={"accepted_analysis":envelope}


def test_four_leaves_two_parents_and_receipt_gate():
    ws,base=setup_case()
    store=Registry(base)
    def next_step():
        return select(store,ws,base)
    order=[]
    # Same measured tree with one extra delivered, unadopted input as a leakage control.
    ws["leaf_evidence"][COLLECTION].append(
        dict(evidence_id="unselected", kind="METRIC", state="DELIVERED",
             refs=[dict(record_id="unselected-observation", version=1, kind="OBSERVATION")]))
    for expected in [INCOME,CASH,COLLECTION,BRANCH,GAP,ROOT]:
        step=next_step()
        assert (step["state"],step["node_id"])==("READY",expected)
        order.append(step["work_item_id"])
        if expected==BRANCH:
            children=step["input"]["children"]
            assert [r["node_id"] for r in children]==[INCOME,CASH,COLLECTION]
            assert children[-1]["status"]=="LIMITED" and children[-1]["limitations"]==[LIMIT]
            assert all(r["record_id"] != "unselected-observation" for r in children[-1]["evidence_refs"])
            assert ref("C01") not in children[-1]["evidence_refs"]
            assert all(ref("C03") not in row["evidence_refs"] for row in children)
            assert all(set(r)=={"node_id","status","conclusion","limitations","evidence_refs"} for r in children)
        if expected==ROOT:
            children=step["input"]["children"]
            assert [r["node_id"] for r in children]==[BRANCH,GAP]
            assert children[0]["status"]=="LIMITED" and LIMIT in children[0]["limitations"]
            assert children[0]["evidence_refs"]==[ref("D01")]
            assert children[1]["status"]=="ANSWERED" and ref("C03") in children[1]["evidence_refs"]
        store.register(step)
        store.receipts[step["work_item_id"]]={"status":"ANSWERED","conclusion":"未核验的内容"}
        assert next_step()==dict(state="AWAITING_ACCEPTANCE",node_id=expected,work_item_id=step["work_item_id"])
        store.accept(step,ws)
    assert len(set(order))==6
    assert next_step()["state"]=="COMPLETE"


def test_use_child_links_and_preserve_an_independent_branch():
    ws,base=setup_case()
    root=next(n for n in ws["trees"][0]["nodes"] if n["id"]==ROOT)
    root["child_ids"].reverse()
    ws["planning_sha256"]=stable_sha256(ws["trees"])
    store=Registry(base)
    step=select(store,ws,base)
    assert step["node_id"]==GAP
    store.register(step)
    store.accept(step,ws,status="OPEN")
    assert select(store,ws,base)["node_id"]==INCOME


def test_raw_response_cannot_stand_in_for_an_adopted_result():
    ws,base=setup_case()
    store=Registry(base)
    step=select(store,ws,base)
    store.register(step)
    identity=store.packet(step["work_item_id"])["identity"]
    store.commits["analysis-"+identity["packet_sha256"][:32]]={"response":{"status":"ANSWERED"}}
    with pytest.raises(UnsafeResume, match="not an adoption"):
        select(store,ws,base)


def test_node_identity_binds_child_acceptance_and_ignores_unrelated_work():
    ws,base=setup_case()
    store=Registry(base)
    for expected in (INCOME,CASH,COLLECTION):
        step=select(store,ws,base)
        assert step["node_id"]==expected
        store.register(step)
        store.accept(step,ws)
    parent=select(store,ws,base)
    assert parent["node_id"]==BRANCH
    store.register(parent)
    store.accept(parent,ws)
    assert select(store,ws,base)["node_id"]==GAP

    # A newly verified version of the cash child cannot reuse the old branch.
    operation="analysis-"+store.identities[step["work_item_id"]]["packet_sha256"][:32]
    store.commits[operation]["accepted_analysis"]["raw_response_sha256"]=stable_sha256("new checked response")
    replacement=select(store,ws,base)
    assert replacement["node_id"]==BRANCH and replacement["input"]==parent["input"]
    assert replacement["work_item_id"]!=parent["work_item_id"]


@pytest.mark.parametrize("invalid",["wrong_ref","upgrade"])
def test_split_cannot_borrow_from_sibling_or_promote_limited_child(invalid):
    ws,base=setup_case()
    store=Registry(base)
    for key in [INCOME,CASH,COLLECTION,BRANCH]:
        step=select(store,ws,base)
        assert step["node_id"]==key
        store.register(step)
        store.accept(step,ws,status="ANSWERED" if invalid=="upgrade" and key==BRANCH else None,
                     foreign=invalid=="wrong_ref" and key==BRANCH)
    with pytest.raises(UnsafeResume):
        select(store,ws,base)


def adopt_company_root(*, reviewed=(), calculation=None, selected=("D01", "D02")):
    """One item with two direct children and a registered revenue growth calculation."""
    ws, base = setup_case()
    identity = PacketIdentity(**dict(base, work_item_id="first-analysis-002371-SZ"))
    inputs = [ref("D01"), ref("D02")]
    growth = ref("C01")
    children = [
        dict(node_id=BRANCH, status="LIMITED", conclusion="已核实收入方向。", limitations=[LIMIT],
             evidence_refs=inputs),
        dict(node_id=GAP, status="ANSWERED", conclusion="已核实收入增速。", limitations=[],
             evidence_refs=[growth]),
    ]
    node = dict(node_id=ROOT, children=children)
    ws["node_scope"] = dict(item_id="match", input=node, company_decision=True, adopted_ranges=True,
                            child_adoptions=[stable_sha256(child) for child in children])
    records = [dict(ref=r, lifecycle="CURRENT", payload=dict(kind="OBSERVATION",
                    observation=dict(company_id=COMPANY))) for r in inputs]
    records.append(dict(ref=growth, lifecycle="CURRENT", payload=dict(kind="CALCULATION",
        slot="revenue_growth", dependencies=inputs, calculation=dict(company_id=COMPANY, status="VALID", value="0.1"))))
    item = dict(item_id="match", company_ids=[COMPANY], parent_requirement_id="parent")
    packet = dict(company_id=COMPANY, work_item_id=identity.work_item_id, planning_leaf_workset=ws,
                  spec=dict(answer_items=[item], scope=dict(fiscal_years=[2023, 2024])), records=records)
    projection = dict(payload=dict(node=node), requested_schema={"x-node-company-decision": WIRE},
                      manifest=dict(record_refs=[*inputs, growth], anchor_quote_ids=[], source_slice_ids=[]))
    context = dict(artifact_id="fixture", canonical_packet=packet, projection=projection, requirements_binding={},
        analysis_ingress=analysis_ingress_manifest(REVIEWED_CONTEXT_PROFILE, CANDIDATE_TREE_ANALYSIS),
        registry=dict(requirements=[dict(company_id=COMPANY, item_id="match", required_calculation_slots=["revenue_growth"])]))
    evaluation = dict(company_id=COMPANY, item_id="match", status="LIMITED", explanation="仅核实收入变化。",
                      finding_refs=[], finding_reviews=[], gap_refs=[], limitation_requirements=[])
    proposal = dict(reviewed_refs=list(reviewed), mutations=[], relations=[], needs=[])
    if calculation:
        finding = dict(record_id="growth", kind="PHENOMENON", version=1)
        payload = dict(kind="PHENOMENON", company_id=COMPANY, fiscal_year=2024, phenomenon_type="NUMERIC",
                       relevance="比较收入变化。", limitations=[LIMIT], anchor=dict(calculation_ref=calculation))
        proposal["mutations"].append(dict(operation="CREATE", local_id="growth", payload=payload, reason="引用增速。"))
        evaluation["finding_refs"].append(finding)
        evaluation["finding_reviews"].append(dict(finding_ref=finding, contribution="DESCRIBE",
            observation="收入上升。", effect="说明收入方向。", boundary=LIMIT))
    company = dict(wire_contract=WIRE, contract_revision="unified_quality_1", proposal=proposal,
                   answer_item_evaluations=[evaluation], need_evaluations=[], evidence_uses=[], finding_boundaries=[])
    answer = dict(node_id=ROOT, status="LIMITED", conclusion=evaluation["explanation"], limitation=LIMIT,
                  evidence_refs=[ref(key) for key in selected], company_decision=company)
    receipt = dict(mode="OFFLINE_FIXTURE", identity=identity.model_dump(mode="json"),
                   response=dict(raw_text=json.dumps(answer, ensure_ascii=False)))
    return node_adoption_artifact(identity, context, receipt)["node_adoption"]


def test_company_review_is_not_a_claim():
    proof = adopt_company_root(reviewed=[ref("C01")])
    assert proof["summary"]["evidence_refs"] == [ref("D01"), ref("D02")]


def test_company_uses_child_calculation_without_repeating_it_in_root_answer():
    proof = adopt_company_root(calculation=ref("C01"))
    assert proof["answer"]["evidence_refs"] == [ref("D01"), ref("D02")]
    assert proof["summary"]["evidence_refs"] == [ref("D01"), ref("D02"), ref("C01")]
    assert proof["summary"]["program_calculation_refs"] == [ref("C01")]
    assert proof["summary"]["status"] == "LIMITED" and LIMIT in proof["summary"]["limitations"]


def test_review_cannot_supply_a_missing_calculation_input():
    with pytest.raises(ValueError, match="outside the adopted root"):
        adopt_company_root(selected=("D02",), reviewed=[ref("D01"), ref("C01")], calculation=ref("C01"))


def test_review_must_still_match_the_delivered_version():
    with pytest.raises(ValueError, match="WRONG_VERSION_OR_KIND"):
        adopt_company_root(reviewed=[dict(ref("C01"), version=2)])


def test_overstated_parent_keeps_child_limits_and_never_reuses_its_prose():
    ws, base = setup_case()
    identity = PacketIdentity(**base)
    source = ref("D01")
    child = dict(node_id=INCOME, status="LIMITED", limitations=[LIMIT], evidence_refs=[source])
    node = dict(node_id=BRANCH, children=[child])
    ws["node_scope"] = dict(item_id="match", input=node, adopted_ranges=True)
    record = dict(ref=source, lifecycle="CURRENT", payload=dict(kind="OBSERVATION", observation=dict(company_id=COMPANY)))
    packet = dict(company_id=COMPANY, work_item_id=base["work_item_id"], planning_leaf_workset=ws,
                  spec=dict(scope=dict(fiscal_years=[2023, 2024])), records=[record])
    projection = dict(payload=dict(node=node), requested_schema={}, manifest=dict(record_refs=[source]))
    context = dict(artifact_id="fixture", canonical_packet=packet, projection=projection, requirements_binding={},
        analysis_ingress=analysis_ingress_manifest(REVIEWED_CONTEXT_PROFILE, CANDIDATE_TREE_ANALYSIS))

    def submit(selected):
        answer = dict(node_id=BRANCH, status="ANSWERED", conclusion="已确认客户全部回款。",
                      evidence_refs=[selected], limitation="")
        receipt = dict(identity=identity.model_dump(mode="json"), mode="OFFLINE_FIXTURE",
                       response=dict(raw_text=json.dumps(answer)))
        return node_adoption_artifact(identity, context, receipt)["node_adoption"]["summary"]

    limited = submit(source)
    assert limited["status"] == "LIMITED" and LIMIT in limited["limitations"]
    assert limited["evidence_refs"] == [source] and "全部回款" not in limited["conclusion"]
    with pytest.raises(ValueError, match="outside"):
        submit(ref("D04"))


def open_filing_request():
    ws, base = setup_case()
    ref = dict(record_id="filing", version=1, kind="EVIDENCE")
    page = dict(document_id="annual", document_sha256="a"*64, snapshot_id="snapshot", pdf_page=7)
    loc = dict(**page, text="公司原文", line_start=1, line_end=1, document_published_on="2025-04-01")
    origin = dict(**page, source_ref=ref, locator_index=0, start=0, end=4)
    record = dict(ref=ref, lifecycle="CURRENT", payload=dict(kind="EVIDENCE", company_id=COMPANY,
                  fiscal_year=2024, dependencies=[], locators=[loc]))
    row = dict(evidence_id="excerpt", kind="TEXT_EVIDENCE", state="DELIVERED", refs=[ref],
               company_id=COMPANY, mandatory=True, required_ranges=[dict(**page, start=[1, 0], end=[1, 4])])
    node = dict(node_id=CASH, question="公司如何解释？", evidence=[row])
    ws["node_scope"] = dict(item_id="match", input=node, adopted_ranges=True)
    spec = dict(answer_items=[dict(item_id="match", parent_requirement_id="parent")],
                scope=dict(companies=[COMPANY], fiscal_years=[2023, 2024], as_of="2025-04-30"))
    packet = dict(company_id=COMPANY, work_item_id=base["work_item_id"], planning_leaf_workset=ws,
                  spec=spec, records=[record])
    projection = dict(payload=dict(node=node), requested_schema={}, manifest=dict(record_refs=[ref], source_ranges=[origin]))
    context = dict(artifact_id="fixture", canonical_packet=packet, projection=projection, requirements_binding={},
        analysis_ingress=analysis_ingress_manifest(REVIEWED_CONTEXT_PROFILE, CANDIDATE_TREE_ANALYSIS))
    need = dict(local_id="check-flow", company_id=COMPANY, kind="TEXT_EVIDENCE", mandatory=True,
                purpose="核对收款项目", completion_condition="核对变动方向", priority_reason="缺少对应原文",
                query="合并现金流量表", origin="ANALYSIS_GAP", target_refs=[ref])
    answer = dict(leaf_id=CASH, status="OPEN", evidence_ids=["excerpt"], conclusion="主要原因是销售回款增加。",
                  limitation="收款方向待查。", material_need=need,
                  refinement=dict(read_question="收款方向如何？", basis_question="公司提到了哪个项目？"))
    def adopt():
        identity = PacketIdentity(**base)
        receipt = dict(identity=identity.model_dump(mode="json"), mode="OFFLINE_FIXTURE",
                       response=dict(raw_text=json.dumps(answer)))
        return node_adoption_artifact(identity, context, receipt)["node_adoption"]
    return ws["node_scope"], answer, adopt, ref


def test_last_leaf_omitting_required_context_keeps_only_cited_sources():
    focus, answer, adopt, source = open_filing_request()
    focus.update(program_company_roots=True, company_decision=True, other_item_roots=[])
    evidence = focus['input']['evidence']
    evidence.append(dict(evidence[0], evidence_id='comparison'))
    answer.clear()
    answer.update(leaf_id=CASH, status='ANSWERED', conclusion='所有竞争对手均已确认。',
                  limitation='', evidence_ids=['excerpt'])
    result = adopt()
    assert result['answer']['status'] == result['summary']['status'] == 'LIMITED'
    assert result['summary']['evidence_refs'] == [source]
    assert [r['source_ref'] for r in result['summary']['source_ranges']] == [source]
    assert result['answer']['evidence_ids'] == ['excerpt']
    assert [row['evidence_id'] for row in result['evidence'] if row['refs']] == ['excerpt']
    assert '所有竞争对手' not in str(result)
    assert '未引用' in ''.join(result['summary']['limitations'])


def test_final_leaf_preserves_verified_sources_when_the_writer_has_the_last_call():
    focus, answer, adopt, ref = open_filing_request()
    focus.update(program_company_roots=True, company_decision=True, other_item_roots=[],
                 followup_calls=0)
    del answer["material_need"]["mandatory"]
    closed = adopt()
    assert closed["limitation_reason"] == "NODE_FOLLOWUP_BUDGET"
    assert closed["summary"]["status"] == "LIMITED"
    assert closed["summary"]["evidence_refs"] == [ref]
    assert not closed["answer"].get("material_need")


def test_last_filing_leaf_treats_omitted_requirement_like_an_ordinary_open_request():
    focus, answer, adopt, ref = open_filing_request()
    need = answer["material_need"]
    del need["mandatory"]
    ordinary = adopt()["answer"]
    focus.update(program_company_roots=True, company_decision=True, other_item_roots=[])
    accepted = adopt()["answer"]
    assert ordinary["material_need"] == accepted["material_need"]
    assert accepted["status"] == "OPEN"
    assert accepted["material_need"]["mandatory"] is True
    assert accepted["material_need"]["target_refs"] == [ref]
    need["mandatory"] = False
    assert adopt()["limitation_reason"] == "NO_AUTHORIZED_NODE_FOLLOWUP"
    need["mandatory"] = True
    need["fiscal_year"] = 2023
    with pytest.raises(ValueError, match="year conflicts"):
        adopt()
    del need["fiscal_year"]
    need["target_refs"] = [dict(ref, version=2)]
    with pytest.raises(ValueError, match="outside the delivered versions"):
        adopt()


def test_open_search_survives_rejected_causal_claim_only_for_an_adopted_anchor():
    focus, answer, adopt, ref = open_filing_request()
    need = answer["material_need"]
    adopted = adopt()
    assert adopted["summary"]["status"] == "OPEN"
    assert "主要原因" not in adopted["summary"]["conclusion"]
    assert adopted["answer"]["material_need"]["fiscal_year"] == 2024
    assert adopted["answer"]["refinement"] == answer["refinement"]
    # OPEN on an adopted annual filing can omit the redundant mandatory flag.
    # A constrained run preserves its last call for writing.
    need.pop("mandatory")
    focus["followup_calls"] = 3
    assert adopt()["answer"]["refinement"] == answer["refinement"]
    focus["followup_calls"] = 1
    one_read = adopt()["answer"]
    assert one_read["material_need"]["mandatory"] and not one_read["refinement"]
    focus["followup_calls"] = 0
    closed = adopt()
    assert closed["limitation_reason"] == "NODE_FOLLOWUP_BUDGET"
    assert closed["summary"]["evidence_refs"] == [ref]
    focus["followup_calls"] = 3
    need["mandatory"] = False
    assert adopt()["summary"]["status"] == "LIMITED"
    need["mandatory"] = True
    need["target_refs"] = [dict(ref, version=2)]
    assert adopt()["summary"]["status"] == "LIMITED"
