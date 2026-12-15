"""The public workbench boundary, without an account or network."""
from pathlib import Path

import pytest

from workbench.candidate_subscription import CandidateSubscription, CONFIG
from workbench.research import ResearchDesk


ROOT = Path(__file__).resolve().parents[2]


def fixture_subscription():
    return CandidateSubscription(
        fixture_catalog={'registration_sha256': '1' * 64, 'models': [{'slug': CONFIG.model}]},
        fixture_sender=lambda _: pytest.fail('Creating a run must not send a model request'))


def custom_request(subscription):
    scope = dict(question='拓荆科技2024年的合并营业收入是多少？', companies=['688072.SH'],
                 years=[2023, 2024], asOf='2025-04-30', sourceMode='local')
    return dict(**scope, submissionId='1' * 32, mode='candidate-subscription',
                grant=dict(subscription.offer()['terms'], scope=scope, submissionId='1' * 32, confirmed=True))


def test_authorization_is_for_one_submission_and_one_exact_question():
    sub = fixture_subscription()
    body = custom_request(sub)
    sub.validate(body)
    assert body['grant']['maximumCalls'] == 14 and body['grant']['totalSeconds'] == 3600
    for change in (dict(submissionId='2' * 32), dict(question='换一个问题'), dict(companies=['002371.SZ']),
                   dict(sourceMode='public'), dict(years=[2024]), dict(asOf='2026-01-01'),
                   dict(grant=dict(body['grant'], maximumCalls=15)), dict(grant=dict(body['grant'], confirmed=False))):
        with pytest.raises(ValueError, match='AUTHORIZATION_REQUIRED'):
            sub.validate({**body, **change})


def test_protocol_binds_exact_metric_without_self_approval_or_extra_calculation():
    from workbench.research_example import example_action
    from workbench.research_review import protocol_review
    from finresearch.contracts.planning_tree import PlanningTreeProposal
    raw = example_action(ROOT, dict(status='AWAITING_RESPONSE', pending={'request_id': 'p',
                         'identity': {'role': 'PLANNER'}}))[1]['raw_text']
    tree = {'proposal': PlanningTreeProposal.model_validate_json(raw).model_dump(mode='json'), 'evidence_status': []}
    state = dict(planning_tree=tree, candidate_spec_sha256='b' * 64, expected_state_sha256='e' * 64,
                 status='PARENT_TEMPLATE_REVIEW_REQUIRED')
    profiles, declarations = protocol_review(state)
    assert profiles[0]['authority'] == 'PROTOCOL'
    assert profiles[0]['template'] == 'SINGLE_VALUE'
    assert profiles[0]['spec_sha256'] == state['candidate_spec_sha256']
    item, = declarations['688072.SH']
    assert item['required_calculation_slots'] == [] and item['authority'] == 'PROTOCOL'
    tree['evidence_status'].append({'mandatory': True, 'status': 'AWAITING_C2'})
    assert protocol_review(state) is None


def test_public_policy_can_select_an_exact_reviewed_filing_without_local_files(tmp_path):
    import shutil
    from finresearch.contracts.research_v2 import FinancialScope
    from finresearch.workflow.orchestration.public_filings import PublicFilingPolicy
    shutil.copytree(ROOT / 'configs/s4', tmp_path / 'configs/s4')
    scope = FinancialScope(companies=['002371.SZ'], as_of='2025-04-30')
    policy = PublicFilingPolicy.model_validate(ResearchDesk(tmp_path)._source_policy(scope))
    assert policy.document_ids == ('cninfo-002371-2024-ar-1223309278',)
    assert policy.local_document_ids == ()
    assert policy.statement_companies == ('002371.SZ',)
    assert policy.maximum_requests == 3 and policy.allow_reviewed_revenue_fallback
    assert not PublicFilingPolicy(document_ids=[], maximum_requests=1,
                                  statement_companies=['002371.SZ']).allow_reviewed_revenue_fallback


def test_public_preview_is_confined_to_verified_task_artifact(tmp_path, monkeypatch):
    from hashlib import sha256
    from workbench import sources

    label = 'research-' + 'e' * 32
    task = tmp_path / 'storage/pipeline_runs' / label
    pdf = task / 'research/public_filings/registered/source.pdf'
    pdf.parent.mkdir(parents=True)
    data = b'public annual filing'
    pdf.write_bytes(data)
    digest = sha256(data).hexdigest()
    loc = dict(document_id='registered', document_sha256=digest, pdf_page=95)
    monkeypatch.setattr(sources, '_locations', lambda *args: [loc])
    monkeypatch.setattr(sources, '_render', lambda blob, page: (blob, page))
    assert sources.page_preview(tmp_path, label, digest, 95) == (data, 95)
    pdf.write_bytes(b'changed')
    with pytest.raises(FileNotFoundError):
        sources.page_preview(tmp_path, label, digest, 95)


def test_new_search_result_is_usable_only_in_its_own_leaf_and_version():
    from types import SimpleNamespace as Box
    from copy import deepcopy
    from finresearch.contracts.metrics import stable_sha256
    from finresearch.workflow.orchestration.planning_tree import bind_node_read

    company = '688072.SH'
    ref = {'record_id': 'excerpt-1', 'version': 1, 'kind': 'EVIDENCE'}
    need = dict(query='购买商品', fiscal_year=2024, target_refs=[])
    read = dict(need, local_id='need-' + stable_sha256(need)[:28])
    owner = dict(company_id=company, need=need, document_id='filing', node_id='leaf',
                 planning_sha256='abc', item_id='cash', proof='receipt', work_item_id='node-analysis-test')
    loc = dict(pdf_page=17, document_id='filing', document_sha256='f'*64, snapshot_id='snapshot',
               line_start=2, line_end=2, text='购买商品、接受劳务支付的现金')
    payload = dict(kind='EVIDENCE', company_id=company, fiscal_year=2024, locators=[loc])
    data = dict(planning_leaf_workset=dict(planning_sha256='abc', leaf_evidence={'leaf': [], 'peer': []}),
                records=[dict(ref=ref, lifecycle='CURRENT', payload=payload)])
    packet = Box(company_id=company, spec=Box(source_snapshot_id='snapshot'),
                 model_dump=lambda **_: deepcopy(data), model_copy=lambda update: update)
    result = Box(status='FOUND', action_id='read-1', actual_need=Box(model_dump=lambda **_: read),
                 refs=[Box(model_dump=lambda **_: ref)])
    binding = Box(company_id=company, item_id='cash', facets=[], authority='PROTOCOL',
                  requirement_id='protocol-' + stable_sha256([company, 'cash'])[:20])
    def resolve():
        return bind_node_read(packet, Box(results=[result]), Box(requirements=[binding], slices=[]), owner)['planning_leaf_workset']
    ws = resolve()
    assert ws['leaf_evidence']['peer'] == []
    assert ws['leaf_evidence']['leaf'][0]['refs'] == [ref]
    assert ws['leaf_evidence']['leaf'][0]['required_ranges'][0]['start'] == [2, 0]
    # An adjacent page with the original metric must not replace the row requested now.
    old = dict(loc, pdf_page=18, text='经营活动产生的现金流量净额 99 88')
    payload['locators'].insert(0, old)
    loc.update(text='合并现金流量表\n项目 本期 上期\n购买商品、接受劳务支付的现\n20 10\n金', line_end=6)
    need['query'] = '合并现金流量表 购买商品、接受劳务支付的现金'
    read.update(need, local_id='need-' + stable_sha256(need)[:28])
    row, = resolve()['leaf_evidence']['leaf']
    assert [o['pdf_page'] for o in row['read_origins']] == [17]
    assert row['required_ranges'][0]['end'] == [6, 1]
    need['target_refs'].append(ref)
    read['local_id'] = 'need-' + stable_sha256(need)[:28]
    assert resolve()['node_read']['no_new_evidence'] is True
    loc['document_id'] = 'other'
    with pytest.raises(ValueError, match='outside the authorized document'):
        resolve()


def test_public_gap_only_blocks_when_no_verified_material_is_left():
    from types import SimpleNamespace as Box
    from finresearch.workflow.orchestration.public_filings import PublicFilingPreparation

    needs = [Box(company_id='688072.SH', local_id=k, mandatory=True) for k in ('amount', 'disclosure')]
    review = Box(needs=[Box(need_id=n.local_id, evidence_id=n.local_id) for n in needs])
    snapshot = Box(companies=[Box(execution=Box(tree_review=review, base_needs=needs, planned_needs=[]))])
    reads = {}
    prep = PublicFilingPreparation(Box(store=Box(material_acquisitions=lambda: reads)),
                                   Box(inputs=Box(public_filing_policy=None)))
    assert prep.missing_reviewed_needs(snapshot, allow_partial=True) == ('amount', 'disclosure')
    reads['amount'] = dict(result=dict(status='FOUND', refs=[{'record_id': 'obs'}]),
                           bindings=[dict(need=vars(needs[0]))])
    assert prep.missing_reviewed_needs(snapshot) == ('disclosure',)
    assert not prep.missing_reviewed_needs(snapshot, allow_partial=True)
    reads['amount']['result']['refs'] = []
    assert prep.missing_reviewed_needs(snapshot, allow_partial=True) == ('amount', 'disclosure')


def test_page_label_must_belong_to_the_adopted_metric_not_a_sibling():
    from finresearch.workflow.analysis.leaf_answers import bind_leaf_answers

    company = '688072.SH'
    page = dict(kind='EVIDENCE', record_id='page', version=1)
    metric = dict(kind='OBSERVATION', record_id='value', version=1)
    def record(ref, **payload):
        return dict(lifecycle='CURRENT', validation='MECHANICALLY_VALIDATED', ref=ref,
                    payload=dict(kind=ref['kind'], company_id=company, **payload))
    def original(ref, number):
        return record(ref, locators=[dict(pdf_page=number, snapshot_id='s', document_id='annual',
            document_sha256='a'*64, document_published_on='2025-04-25', line_start=1, line_end=2,
            text='拓荆科技股份有限公司2024年年度报告\n合并利润表')])
    packet = dict(spec=dict(scope=dict(fiscal_years=[2023, 2024])), records=[
        record(metric, dependencies=[page], observation=dict(metric_id='revenue', fiscal_year=2024,
            standard_value='42', standard_unit='CNY_YUAN')), original(page, 156),
        original(dict(page, record_id='sibling'), 159)])
    workset = dict(company_id=company, trees=[dict(answer_item_id='i', root_id='q',
        nodes=[dict(kind='LEAF', id='q', question='本期收入？')])],
        leaf_evidence={'q': [dict(evidence_id='e', kind='METRIC', state='DELIVERED', refs=[metric])]})
    def check(text):
        proof = dict(roots={'q': dict(model_answer_status='ANSWERED')},
                     leaves={'q': dict(evidence=[dict(evidence_id='e', mandatory=True, used_refs=[])])})
        answer = dict(status='ANSWERED', evidence_ids=['e'], conclusion=text, limitation='')
        bind_leaf_answers(proof, workset, {'i': {'q': answer}}, packet)
    check('依据拓荆科技《2024年年度报告》PDF第156页合并利润表。')
    check('依据已核验观测，取拓荆科技《2024年年度报告》PDF第156页合并利润表。')
    check('核验记录将该指标定位到拓荆科技《2024年年度报告》PDF第156页。')
    for wrong in ('其他公司《2024年年度报告》PDF第156页', '第159页', '第156页列示42元', '第88页'):
        with pytest.raises(ValueError, match='数值必须来自核验字段'):
            check(wrong)


def test_protocol_pins_the_disclosure_paragraph_to_its_company_and_item():
    from types import SimpleNamespace as Box
    from workbench.research_review import bind_protocol_ranges

    company = '688072.SH'
    query = '本期净额变动原因说明'
    source = Box(normalized_text='年报\n本期净额变动原因说明：客户结算\n进度加快。\n其他事项：无。')
    chunk = Box(document_id='report', pdf_page=55, line_start=1, line_end=4)
    def find(q, method):
        assert q.company_id == company and q.question == query and q.reporting_year == 2024
        return Box(hits=[Box(chunk=chunk)])
    sources = Box(retriever=Box(retrieve=find), by_page={('report', 55): source},
                  inputs=Box(snapshot_id='snapshot', configs={'ranking': {'top_k': 2}}))
    need = dict(kind='TEXT_EVIDENCE', query=query, fiscal_year=2024, company_id=company)
    step = dict(need=need, company_id=company, status='PENDING_SEARCH', evidence_id='cause', mandatory=True,
                uses=[dict(answer_item_id='why')])
    tree = dict(evidence_status=[step], proposal=dict(answer_items=[{}, {}], scope=dict(as_of='2025-04-30'),
                evidence_needs=[dict(id='cause', purpose='查阅原因说明', source_target=dict(kind='FILING_SECTION'))]))
    rows = [dict(item_id=key, facets=[]) for key in ('why', 'peer')]
    bind_protocol_ranges(sources, tree, {company: rows})
    assert not rows[1]['facets']
    facet, = rows[0]['facets']
    window, = facet['alternatives'][0]
    assert window == dict(document_id='report', pdf_page=55, line_start=2, line_end=3)
    assert facet['planning_bindings'] == [dict(evidence_id='cause', alternative_index=0)]


def test_followup_is_a_separate_obligation_bound_to_its_material_receipt():
    from finresearch.contracts.metrics import stable_sha256
    from finresearch.workflow.evidence.context_evidence import _slice, node_read_registry

    company = '688072.SH'
    need = dict(company_id=company, fiscal_year=2024, kind='TEXT_EVIDENCE', origin='ANALYSIS_GAP',
                answer_item_ids=['item'], purpose='核对同表收款变动')
    digest = stable_sha256(need)
    packet = dict(company_id=company, research_needs=[need], records=[],
                  spec=dict(scope=dict(companies=[company], fiscal_years=[2024], as_of='2025-04-30')))
    def add_page(page):
        ref = dict(record_id='page-' + str(page), kind='EVIDENCE', version=1)
        paper = dict(document_id='filing', document_sha256='d'*64, snapshot_id='snapshot', pdf_page=page)
        loc = dict(**paper, document_published_on='2025-04-02', text='公司原文', line_start=1, line_end=1)
        packet['records'].append(dict(ref=ref, lifecycle='CURRENT',
            payload=dict(kind='EVIDENCE', company_id=company, fiscal_year=2024, locators=[loc])))
        return dict(**paper, source_ref=ref, locator_index=0, start=0, end=4)
    original, extra = add_page(7), add_page(12)
    req = dict(company_id=company, item_id='item', authority='PROTOCOL', confirmed=True,
               requirement_id='protocol-' + stable_sha256([company, 'item'])[:20], assertion_ceiling='只核对原文',
               facets=[dict(facet_id='base', description='公司披露', alternatives=[[original]],
                            scope_kind='FACT', boundary_authority='PROTOCOL')])
    registry = dict(canonical_packet_sha256='c'*64, goal_sha256='a'*64,
                    requirements=[req], slices=[_slice(packet, original).model_dump(mode='json')])
    routed = dict(need, local_id='need-' + digest[:28])
    packet['material_results'] = [dict(action_id='search', status='FOUND', actual_need=routed, refs=[extra['source_ref']])]
    read = dict(protocol_item='item', node_id='leaf', need_sha256=digest, action_id='search')
    evidence = dict(evidence_id='read-extra', refs=[extra['source_ref']], read_origins=[extra], need_ids=[routed['local_id']])
    packet['planning_leaf_workset'] = dict(node_read=read, leaf_evidence={'leaf': [evidence]})
    result = node_read_registry(packet, registry)
    assert [f.facet_id for f in result.requirements[0].facets if f.mandatory] == ['base', 'read-extra']
    assert len(registry['requirements'][0]['facets']) == 1
    packet['material_results'][0]['refs'] = [original['source_ref']]
    with pytest.raises(ValueError, match='verified question'):
        node_read_registry(packet, registry)


def test_only_explicit_direction_check_can_avoid_unrequested_ratios():
    from workbench.research_review import protocol_review
    company = '688072.SH'
    item = dict(item_id='direction', company_ids=[company], parent_requirement_id='p', answer_mode='ANALYSIS')
    plan = dict(answer_items=[item], answer_requirements=[dict(requirement_id='p', kind='CASH_MATCHING')],
                evidence_needs=[dict(id=str(y), kind='METRIC', mandatory=True, metric_id='net', fiscal_year=y, company_id=company)
                                for y in (2023, 2024)])
    bindings = [dict(mandatory=True, company_id=company, evidence_id=str(year), status='MAPPED',
                     uses=[dict(answer_item_id='direction')]) for year in (2023, 2024)]
    state = dict(status='PARENT_TEMPLATE_REVIEW_REQUIRED', candidate_spec_sha256='a'*64, expected_state_sha256='b'*64,
                 planning_tree=dict(proposal=plan, evidence_status=bindings))
    assert protocol_review(state)[0][0]['template'] == 'CASH_MATCHING'
    assert protocol_review(state, question='只需判断方向。')[0][0]['template'] == 'DISCLOSURE_CONTEXT'
    plan['evidence_needs'][0]['metric_id'] = 'revenue'
    assert protocol_review(state, question='只需判断方向。')[0][0]['template'] == 'CASH_MATCHING'


def test_reading_view_separates_questions_from_execution_details_and_reports_gaps():
    from workbench.report import _reading_title, _reading_limit

    topic = '甲公司的净流出收窄了吗？公司如何解释？'
    question = topic + '请区分公司解释、报表事实和条件限制。' * 5
    assert _reading_title(question) == topic
    assert _reading_limit(dict(status='LIMITED', model_evaluation=dict(
        explanation='有可核对的披露。', limitation_requirements=[
            dict(reason_code='MISSING_EVIDENCE', detail='缺少对应表项，不能判断方向。'),
            dict(reason_code='SOURCE_BOUNDARY', detail='子节点只收到部分材料。')]))) == '缺少对应表项，不能判断方向。'


def test_no_hit_can_share_an_input_revision_but_must_have_its_own_receipt():
    from types import SimpleNamespace
    from finresearch.contracts.metrics import stable_sha256
    from workbench.research_nodes import _supplement

    node = SimpleNamespace(id='leaf')
    tree = SimpleNamespace(nodes=[node])
    request = dict(purpose='核对销售收款行', priority_reason='缺收款明细')
    proof = dict(node_adoption=dict(answer=dict(material_need=request), summary=dict(status='OPEN')))
    focus = dict(item_id='item', input=dict(node_id='leaf'))
    prior = dict(company_id='688072.SH', input_revision=2, planning_leaf_workset=dict(node_scope=focus))
    read = dict(node_id='leaf', proof='old', action_id='search', no_new_evidence=True)
    result = dict(action_id='search', status='NO_HIT', refs=[],
                  actual_need=dict(request, local_id='need-' + stable_sha256(request)[:28]))
    packet = dict(prior, material_results=[result],
                  planning_leaf_workset=dict(node_scope=focus, node_read=read, leaf_evidence={'leaf': []}))
    def supplement():
        return _supplement(packet, tree, {'old': (proof, prior)})
    assert supplement()['noNewEvidence'] and supplement()['sourceRanges'] == []
    read['no_new_evidence'] = False
    assert supplement() is None
    read['no_new_evidence'] = True
    result['actual_need']['purpose'] = '另一个请求'
    assert supplement() is None


def test_fast_is_selected_per_submission_and_sent_for_every_stage():
    from integrations.chatgpt_subscription.transport import request_body
    sub = CandidateSubscription(fixture_catalog={'models':[{'slug':CONFIG.model}, {'slug':'gpt-6.1-terra'}]},
                                fixture_sender=lambda _: pytest.fail('Must stay offline'))
    normal = custom_request(sub)
    assert 'serviceTier' not in normal['grant']
    chosen = dict(sub.offer()['fastTerms'], scope=normal['grant']['scope'],
                  submissionId=normal['submissionId'], confirmed=True)
    assert chosen['model'] == 'gpt-6.1-terra' and chosen['serviceTier'] == 'priority'
    fast = sub.validate(dict(normal, grant=chosen))
    for role in ('PLANNER', 'ANALYSIS', 'WRITER'):
        pending = dict(identity={'role':role}, messages=[dict(role='system',content='test'),dict(role='user',content='example')])
        assert 'service_tier' not in request_body(sub.validate(normal), pending)
        body = request_body(fast, pending)
        assert body['model'] == 'gpt-6.1-terra' and body['service_tier'] == 'priority'
        assert body['reasoning']['effort'] == CONFIG.reasoning_effort
    for tamper in (dict(serviceTier='default'),dict(model=CONFIG.model),dict(maximumCalls=15)):
        with pytest.raises(ValueError, match='AUTHORIZATION_REQUIRED'):
            sub.validate(dict(normal, grant={**chosen, **tamper}))
    assert 'fastTerms' not in fixture_subscription().offer()
