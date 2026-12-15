"""Behavior of the research task, material and article boundaries without network IO."""
from workbench.research_review import protocol_review


def test_unresolved_amount_does_not_cancel_executable_business_question():
    firm = '688072.SH'
    needs = [dict(id='intro', kind='TEXT_EVIDENCE', company_id=firm, mandatory=True),
             dict(id='amount', kind='REPORTED_AMOUNT', company_id=firm, mandatory=True)]
    items = [dict(item_id='intro', company_ids=[firm], parent_requirement_id='a', answer_mode='BACKGROUND'),
             dict(item_id='amount', company_ids=[firm], parent_requirement_id='b', answer_mode='ANALYSIS')]
    tree = dict(proposal=dict(evidence_needs=needs, answer_items=items,
                answer_requirements=[dict(requirement_id='a', kind='DISCLOSURE_CONTEXT'),
                                     dict(requirement_id='b', kind='REVENUE_CHANGE')]),
                evidence_status=[dict(evidence_id=n['id'], company_id=firm, mandatory=True,
                    status=status, uses=[dict(answer_item_id=n['id'])])
                    for n, status in zip(needs, ['PENDING_SEARCH', 'AWAITING_C2'])])
    state = dict(planning_tree=tree, candidate_spec_sha256='a' * 64, expected_state_sha256='b' * 64,
                 status='PARENT_TEMPLATE_REVIEW_REQUIRED')
    profiles, requirements = protocol_review(state)
    assert [p['template'] for p in profiles] == ['DISCLOSURE_CONTEXT', 'DISCLOSURE_CONTEXT']
    assert requirements[firm][1]['facets'] == []
    assert '金额' in requirements[firm][1]['assertion_ceiling']
    tree['blocking'] = ['SOURCE_MISMATCH']
    assert protocol_review(state) is None


def test_empty_local_catalog_stops_before_subscription_planning(tmp_path):
    import shutil
    from pathlib import Path
    import pytest
    from workbench.research import ResearchDesk
    from workbench.candidate_subscription import CandidateSubscription, CONFIG

    root = Path(__file__).resolve().parents[2]
    for folder in ('configs', 'protocols', 'examples/context_pipeline'):
        shutil.copytree(root / folder, tmp_path / folder)
    sub = CandidateSubscription(
        fixture_catalog={'registration_sha256': '1' * 64, 'models': [{'slug': CONFIG.model}]},
        fixture_sender=lambda _: pytest.fail('No eligible local materials'))
    desk = ResearchDesk(tmp_path, subscription=sub)
    opts = desk.options()
    company = next(c for c in opts['companies'] if c['id'] == '002371.SZ')
    scope = dict(question='主要业务是什么？', companies=[company['id']], sourceMode='local',
                 years=opts['years'], asOf=opts['asOf'])
    grant = dict(sub.offer()['terms'], scope=scope, submissionId='2'*32, confirmed=True)
    assert company['localYears'] == [] and 2024 in company['publicYears']
    with pytest.raises(ValueError, match='NO_LOCAL_FILING'):
        desk.create(dict(**scope, mode='candidate-subscription', submissionId='2'*32, grant=grant))


def test_disclosure_selects_body_not_contents_or_unrelated_sales():
    from types import SimpleNamespace as Box
    from workbench.research_review import bind_protocol_ranges

    company = '688072.SH'
    rows = {1: '公司年度报告全文\n目录\n主要产品介绍 ........ 2',
            2: '公司年度报告全文\n主要业务\n主要产品为半导体设备及零部件。\n公司治理',
            3: '前五名客户销售额及占比'}
    def find(q, method):
        return Box(hits=[Box(chunk=Box(document_id='annual', pdf_page=p, line_start=1,
                   line_end=len(rows[p].splitlines()))) for p in (1, 3, 2)])
    sources = Box(retriever=Box(retrieve=find),
                  by_page={('annual', p): Box(normalized_text=t) for p, t in rows.items()},
                  inputs=Box(snapshot_id='snapshot', configs={'ranking': {'top_k': 5}}))
    def bind(query):
        need = dict(kind='TEXT_EVIDENCE', company_id=company, query=query, fiscal_year=2024)
        tree = dict(evidence_status=[dict(evidence_id='e', company_id=company, status='PENDING_SEARCH',
            mandatory=True, need=need, uses=[dict(answer_item_id='i')])],
            proposal=dict(scope=dict(as_of='2025-04-30'), answer_items=[{}], evidence_needs=[
                dict(id='e', kind='TEXT_EVIDENCE', purpose='原文', source_target=dict(kind='FILING_SECTION'))]))
        item = dict(item_id='i', facets=[])
        bind_protocol_ranges(sources, tree, {company: [item]})
        return [window for f in item['facets'] for group in f['alternatives'] for window in group]

    assert bind('2024年年度报告 管理层讨论与分析 主要产品 产品介绍') == [
        dict(document_id='annual', pdf_page=2, line_start=3, line_end=3)]
    assert not bind('量子海水养殖销售额XYZ')


def test_product_table_uses_the_product_group_and_period_amount_columns_only():
    from finresearch.retrieval.disclosure import revenue_group
    text = PRODUCT_TABLE
    table = revenue_group(text)
    assert table.years == (2024, 2023) and table.unit == '万元'
    assert table.start == 1 and table.end == 10
    assert table.rows == {'设备': ('80.00', '70.00'), '材料': ('30.00', '30.00')}
    assert revenue_group(text.replace('分产品', '分地区')) is None
    assert revenue_group(text.replace('80.00', '60.00')) is None
    assert revenue_group(text.replace('万元', '美元')) is None
    assert revenue_group(text.replace('2023年', '2024年')) is None
    assert revenue_group(text.replace('金额 占营业收入比重', '收入 成本')) is None
    assert revenue_group(text.replace('材料 30.00', '设备 30.00')) is None


PRODUCT_TABLE = """营业收入构成
单位：万元
2024年 2023年
金额 占营业收入比重 金额 占营业收入比重 同比增减
营业收入合计 110.00 100% 100.00 100% 10%
分行业
设备 110.00 100% 100.00 100% 10%
分产品
设备 80.00 72.73% 70.00 70% 14.29%
材料 30.00 27.27% 30.00 30% 0%
分地区
境内 110.00 100% 100.00 100% 10%"""


def test_shared_product_table_is_read_once_but_years_are_scoped_to_the_question():
    from types import SimpleNamespace as Box
    from workbench.research_review import bind_protocol_ranges

    hits = []
    def find(query, method):
        hits.append(query.question)
        return Box(hits=[Box(chunk=Box(document_id='doc', pdf_page=4, line_start=1, line_end=12))])

    company = '688072.SH'
    sources = Box(retriever=Box(retrieve=find), by_page={('doc', 4): Box(normalized_text=PRODUCT_TABLE)},
                  inputs=Box(snapshot_id='snapshot', configs={'ranking': {'top_k': 5}}))
    question = ''
    items, needs, bindings = [], [], []
    for key, clause in [('prior', '2023年分产品收入是多少？'), ('now', '2024年分产品收入是多少？')]:
        start = len(question)
        question += clause
        items.append(dict(item_id=key, question_spans=[dict(start=start, end=len(question), text=clause)]))
        needs.append(dict(id=key, kind='TEXT_EVIDENCE', purpose=clause, source_target=dict(kind='FILING_TABLE')))
        query = dict(kind='TEXT_EVIDENCE', query='分产品 营业收入构成', fiscal_year=2024, company_id=company)
        bindings.append(dict(need=query, company_id=company, evidence_id=key, mandatory=True,
                             uses=[dict(answer_item_id=key)]))
    scope = dict(as_of='2025-04-30', fiscal_years=[2023, 2024])
    tree = dict(evidence_status=bindings, proposal=dict(answer_items=items, scope=scope, evidence_needs=needs))
    rows = [dict(item_id=item['item_id'], facets=[]) for item in items]
    bind_protocol_ranges(sources, tree, {company: rows}, question=question)
    assert hits == ['分产品 营业收入构成']
    for row, year in zip(rows, (2023, 2024)):
        facet, = row['facets']
        assert {r['fiscal_year'] for r in facet['amount_rules']} == {year}
        assert [b['evidence_id'] for b in facet['planning_bindings']] == [row['item_id']]


def test_grouped_revenue_rules_verify_the_cell_and_its_exact_source():
    from types import SimpleNamespace as Box
    from decimal import Decimal
    from finresearch.contracts.context_quality_v2 import SourceRange
    from finresearch.workflow.evidence.context_derived_amounts import parse_reviewed_cell
    from workbench.research_review import bind_protocol_ranges

    doc, company = 'report', '688072.SH'
    chunk = Box(document_id=doc, pdf_page=4, line_start=1, line_end=12)
    source = Box(normalized_text=PRODUCT_TABLE)
    sources = Box(retriever=Box(retrieve=lambda *_: Box(hits=[Box(chunk=chunk)])), by_page={(doc, 4): source},
                  inputs=Box(snapshot_id='snapshot', configs={'ranking': {'top_k': 5}}))
    need = dict(kind='TEXT_EVIDENCE', query='分产品 营业收入构成', fiscal_year=2024, company_id=company)
    tree = dict(evidence_status=[dict(need=need, company_id=company, status='PENDING_SEARCH', evidence_id='sales',
                mandatory=True, uses=[dict(answer_item_id='breakdown')])],
                proposal=dict(answer_items=[{}], scope=dict(as_of='2025-04-30', fiscal_years=[2023, 2024]),
                evidence_needs=[dict(id='sales', kind='TEXT_EVIDENCE', purpose='核对分产品营收',
                                     source_target=dict(kind='FILING_TABLE'))]))
    declaration = dict(item_id='breakdown', facets=[])
    bind_protocol_ranges(sources, tree, {company: [declaration]})
    facet, = declaration['facets']
    assert facet['alternatives'][0][0]['line_end'] == 10
    text = '\n'.join(PRODUCT_TABLE.splitlines()[:10])
    origin = SourceRange(source_ref=dict(kind='EVIDENCE', record_id='excerpt', version=1), locator_index=0,
                         start=0, end=len(text), document_id=doc, document_sha256='a'*64, snapshot_id='snapshot', pdf_page=4)
    excerpt = Box(origin=origin, text=text, company_id=company, fiscal_year=2024, issuer='COMPANY', line_start=1)
    values = {}
    for rule in facet['amount_rules']:
        cell = parse_reviewed_cell([excerpt], rule)
        assert text[cell.source_range.start:cell.source_range.end] == cell.raw_literal
        values[rule['row_label'], cell.fiscal_year] = cell.standard_value
    assert values == {('设备', 2024): Decimal('800000'), ('设备', 2023): Decimal('700000'),
                      ('材料', 2024): Decimal('300000'), ('材料', 2023): Decimal('300000')}


def test_followup_skips_weak_matches_and_uses_the_group_not_other_tables():
    from finresearch.workflow.orchestration.planning_tree import _followup_excerpt
    origin = dict(document_id='a', document_sha256='a'*64, snapshot_id='index', pdf_page=1)
    def select(text):
        return _followup_excerpt('分产品 营业收入构成', [(origin, dict(text=text, line_start=5))])
    assert select('公司产品价格变化，营业收入增长。') is None
    assert select(PRODUCT_TABLE.split('分产品')[0]) is None
    selection, region = select(PRODUCT_TABLE)
    assert region['start'] == [5, 0] and region['end'][0] == 14
    assert PRODUCT_TABLE[selection['start']:selection['end']] == '\n'.join(PRODUCT_TABLE.splitlines()[:10])


def test_independent_queries_share_work_and_preserve_tree_order():
    from types import SimpleNamespace as Box
    from threading import Barrier
    from collections import Counter
    from workbench.research_review import bind_protocol_ranges

    calls, start = [], Barrier(2)
    def search(query, method):
        calls.append(query.question)
        start.wait(timeout=2)
        page = 1 if query.question == '研发投入' else 2
        return Box(hits=[Box(chunk=Box(document_id='doc', pdf_page=page, line_start=1, line_end=1))])

    firm = '688072.SH'
    sources = Box(retriever=Box(retrieve=search),
                  by_page={('doc', 1): Box(normalized_text='研发投入'), ('doc', 2): Box(normalized_text='员工数量')},
                  inputs=Box(snapshot_id='snapshot', configs={'ranking': {'top_k': 5}}))
    rows = [dict(item_id=x, facets=[]) for x in ('one','two','three')]
    proposals, bindings = [], []
    for row, query in zip(rows, ('研发投入', '员工数量', '研发投入')):
        name = row['item_id']
        proposals.append(dict(id=name, kind='TEXT_EVIDENCE', purpose=query, source_target=dict(kind='FILING_SECTION')))
        bindings.append(dict(need=dict(kind='TEXT_EVIDENCE', company_id=firm, query=query, fiscal_year=2024),
                             company_id=firm, evidence_id=name, mandatory=True, uses=[dict(answer_item_id=name)]))
    tree = dict(evidence_status=bindings, proposal=dict(answer_items=rows, evidence_needs=proposals,
                scope=dict(as_of='2025-04-30', fiscal_years=[2024])))
    bind_protocol_ranges(sources, tree, {firm: rows})
    assert Counter(calls) == Counter(['研发投入', '员工数量'])
    assert [row['facets'][0]['alternatives'][0][0]['pdf_page'] for row in rows] == [1, 2, 1]


def test_one_year_product_request_does_not_publish_a_comparator_or_relabel_changed_categories():
    from types import SimpleNamespace as Box
    from workbench.research_review import bind_protocol_ranges
    from finresearch.retrieval.disclosure import revenue_group
    firm = '688072.SH'
    chunk = Box(document_id='d', pdf_page=2, line_start=1, line_end=12)
    sources = Box(retriever=Box(retrieve=lambda *_: Box(hits=[Box(chunk=chunk)])),
                  by_page={('d', 2): Box(normalized_text=PRODUCT_TABLE)},
                  inputs=Box(snapshot_id='snapshot', configs={'ranking': {'top_k': 2}}))
    binding = dict(need=dict(kind='TEXT_EVIDENCE', query='营业收入构成 分产品', company_id=firm, fiscal_year=2024),
                   company_id=firm, evidence_id='products', mandatory=True, uses=[dict(answer_item_id='sales')])
    plan = dict(answer_items=[dict(item_id='sales')], scope=dict(as_of='2025-04-30', fiscal_years=[2023, 2024]),
                evidence_needs=[dict(id='products', kind='TEXT_EVIDENCE', purpose='找分产品表', source_target=dict(kind='FILING_TABLE'))])
    row = dict(item_id='sales', facets=[])
    bind_protocol_ranges(sources, dict(proposal=plan, evidence_status=[binding]), {firm:[row]},
                         question='只列2024年的分产品营收')
    assert [r['fiscal_year'] for r in row['facets'][0]['amount_rules']] == [2024,2024]
    assert revenue_group(PRODUCT_TABLE.replace('分产品', '分产品类别').replace('万元', '人民币万元'))
    assert revenue_group(PRODUCT_TABLE.split('材料')[0]) is None
    assert revenue_group(PRODUCT_TABLE + '\n注：本年产品分类发生变化，上期数据不可比。') is None


def test_local_review_rechecks_changed_inputs_after_a_provider_boundary(tmp_path):
    from hashlib import sha256
    import pytest
    from finresearch.storage.session_store import UnsafeResume
    from finresearch.workflow.orchestration.input_check_scope import static_input_scope, release_static_inputs
    from finresearch.workflow.orchestration.session_executor import validate_input_lock

    relative = 'configs/source.json'
    data = tmp_path / relative
    data.parent.mkdir()
    data.write_bytes(b'{}')
    locked = {relative: sha256(data.read_bytes()).hexdigest()}
    with static_input_scope():
        with static_input_scope():
            validate_input_lock(tmp_path, locked)
        validate_input_lock(tmp_path, locked)
        release_static_inputs()
        data.write_bytes(b'[]')
        with pytest.raises(UnsafeResume):
            validate_input_lock(tmp_path, locked)


def test_one_complete_selected_range_wins_over_overlapping_sibling_fragments():
    from finresearch.workflow.orchestration.planning_tree import _covered_text
    target = dict(document_id='report', document_sha256='a'*64, snapshot_id='index', pdf_page=16,
                  start=[3,0], end=[5,20])
    page = ('report', 'a'*64, 'index', 16)
    exact, near, other = [dict(kind='EVIDENCE', record_id=name, version=1) for name in ('own','sibling','page')]
    evidence = dict(required_ranges=[target], refs=[exact])
    fragments = [((1,0),(4,0),near), ((4,0),(5,20),other)]
    available = {page:[fragments[0], ((3,0),(5,20),exact), fragments[1]]}
    assert _covered_text(evidence, available) == ([exact], [target])
    refs, matched = _covered_text(evidence, {page:fragments})
    assert matched == [target] and {r['record_id'] for r in refs} == {'sibling','page'}
    assert _covered_text(evidence, {page:fragments[:1]}) == ([],[])


def test_registered_excerpt_does_not_promote_a_second_finding_for_the_same_cells():
    from finresearch.workflow.evidence.context_evidence import _cells, _registered_slices, _slice
    text = '业务介绍\n主要产品为设备和材料。'
    doc = dict(document_id='report', document_sha256='a'*64, snapshot_id='index', pdf_page=16)
    def record(identifier, line):
        loc = dict(doc, line_start=line, line_end=2, text='\n'.join(text.splitlines()[line-1:]),
                   document_published_on='2025-04-01')
        return dict(ref=dict(record_id=identifier, kind='EVIDENCE', version=1), lifecycle='CURRENT',
                    payload=dict(kind='EVIDENCE', company_id='688072.SH', fiscal_year=2024, locators=[loc]))
    packet = dict(spec=dict(scope=dict(companies=['688072.SH'], fiscal_years=[2024], as_of='2025-04-30')),
                  records=[record('sibling', 2), record('whole', 1)])
    full = dict(doc, source_ref=packet['records'][1]['ref'], locator_index=0, start=0, end=len(text))
    cells = _cells(_slice(packet, full))
    assert [s.text for s in _registered_slices(packet, cells)] == [text]


def test_cache_reuses_only_the_registered_pdf_and_intact_index(tmp_path):
    import json
    from hashlib import sha256
    from types import SimpleNamespace as Box
    from finresearch.workflow.orchestration.public_filings import PublicFilingPreparation

    cache = tmp_path / 'storage/public_filings/demo'
    cache.mkdir(parents=True)
    blob = b'%PDF-sample'
    pdf = cache / 'source.pdf'
    pdf.write_bytes(blob)
    record = Box(sha256=sha256(blob).hexdigest(), size_bytes=len(blob), local_path=pdf.relative_to(tmp_path))
    index, meta = cache / 'pages.jsonl', cache / 'snapshot.json'
    index.write_bytes(b'page')
    snapshot = dict(document_id='report', snapshot_id='s3-demo-pdfplumber-1', page_count=1,
                    pages_sha256=sha256(index.read_bytes()).hexdigest(), pages_path=index.relative_to(tmp_path),
                    snapshot_manifest_path=meta.relative_to(tmp_path))
    sources = Box(inputs=Box(root=tmp_path, public_filing_policy=None))
    preparation = PublicFilingPreparation(Box(store=None), sources)
    dest = tmp_path / 'task/pages'
    assert preparation._cached_pdf(record) == blob
    meta.write_bytes(b'{')
    preparation._seed_pages(snapshot, record, dest)
    assert not dest.exists()
    metadata = dict(snapshot_id=snapshot['snapshot_id'], document_id='report', page_count=1,
                    document_sha256=record.sha256, pages_sha256=snapshot['pages_sha256'], parser_version='1')
    meta.write_text(json.dumps(metadata), encoding='utf8')
    index.write_bytes(b'changed')
    preparation._seed_pages(snapshot, record, dest)
    assert not dest.exists()
    index.write_bytes(b'page')
    preparation._seed_pages(snapshot, record, dest)
    assert (dest / 'pages.jsonl').read_bytes() == b'page'
    pdf.write_bytes(b'%PDF-broken')
    assert preparation._cached_pdf(record) is None
    # Only missing files are populated from a completed task. Never replace
    # an existing original, even if that original is an invalid cache hit.
    verified = tmp_path / 'task/source.pdf'
    verified.write_bytes(blob)
    preparation._cache_verified(snapshot, record, verified, dest)
    assert pdf.read_bytes() == b'%PDF-broken'
    pdf.unlink()
    index.unlink()
    meta.unlink()
    preparation._cache_verified(snapshot, record, verified, dest)
    assert preparation._cached_pdf(record) == blob
    assert index.read_bytes() == b'page' and json.loads(meta.read_bytes()) == metadata


def _company_handoff(delivered_line=1, missing_detail=False):
    """The leaf cites a page. The same question was registered with an excerpt."""
    import json
    from types import SimpleNamespace
    from finresearch.contracts.context_wire import WIRE
    from finresearch.workflow.analysis.context_company_roots import complete_company
    from finresearch.workflow.evidence.context_evidence import build_registry

    company = '688072.SH'
    doc = dict(document_id='annual', document_sha256='a'*64, snapshot_id='report', pdf_page=3)
    records = []
    def source(identifier, line):
        ref = dict(record_id=identifier, kind='EVIDENCE', version=1)
        loc = dict(doc, line_start=line, line_end=line, text='公司生产设备。', document_published_on='2025-03-01')
        records.append(dict(ref=ref, lifecycle='CURRENT', payload=dict(kind='EVIDENCE',
            company_id=company, fiscal_year=2024, locators=[loc])))
        return dict(doc, source_ref=ref, locator_index=0, start=0, end=len(loc['text']))
    registered = source('excerpt', 1)
    product = source('page', delivered_line)
    profile = source('description', 4)
    def summary(item, status, region):
        return dict(node_id=item, status=status, conclusion='公司生产设备。', limitations=['只核对了业务范围。'],
                    evidence_refs=[region['source_ref']], source_ranges=[region])
    other = summary('products', 'ANSWERED', product)
    focus = dict(item_id='business', program_company_roots=True, other_item_roots=[
        dict(item_id='products', summary=other, validation_sha256='b'*64)])
    items = dict(products=registered, business=profile)
    spec = dict(scope=dict(companies=[company], fiscal_years=[2024], as_of='2025-04-30'),
        request=dict(question='公司业务和主要产品？'), answer_requirements=[],
        answer_items=[dict(item_id=i, question=i, company_ids=[company], mandatory=True) for i in items])
    packet = dict(spec=spec, company_id=company, records=records, planning_leaf_workset=dict(node_scope=focus))
    requirements = [dict(requirement_id=i, item_id=i, company_id=company, confirmed=True,
        authority='PROTOCOL', assertion_ceiling='年报原文', facets=[dict(facet_id=i, description='业务描述',
        scope_kind='FACT', boundary_authority='PROTOCOL', alternatives=[[origin]])]) for i, origin in items.items()]
    if missing_detail:
        requirements[0]['facets'].append(dict(facet_id='mix', description='分产品的收入占比', scope_kind='FACT',
                                              boundary_authority='PROTOCOL', alternatives=[[profile]]))
    registry = build_registry(packet, requirements)
    catalog = {company+':'+i:dict(facets={i:dict(scope_kind='FACT',
        alternatives=[dict(source_handles=['SOURCE_SLICE:'+i])])}) for i in items}
    if missing_detail:
        catalog[company+':products']['facets']['mix'] = dict(scope_kind='FACT', alternatives=[dict(source_handles=[])])
    manifest = dict(record_refs=[r['ref'] for r in records], source_slice_ranges=dict(products=product,business=profile))
    projection = dict(manifest=manifest, activated={}, payload=dict(fact_catalog=dict(items=catalog),
        source_slices={i:dict(issuer='COMPANY', fiscal_year=2024) for i in items}))
    ctx = dict(canonical_packet=packet, registry=registry.model_dump(mode='json'), projection=projection)
    decision = dict(wire_contract=WIRE, contract_revision='unified_quality_1',
        proposal=dict(reviewed_refs=[], mutations=[], relations=[], needs=[]),
        answer_item_evaluations=[], need_evaluations=[], evidence_uses=[], finding_boundaries=[])
    current = summary('business', 'LIMITED', profile)
    raw, trace = complete_company(SimpleNamespace(company_id=company), ctx, json.dumps(dict(company_decision=decision)),
                                  verified_root=dict(summary=current))
    return json.loads(raw)['company_decision'], trace, dict(products=other, business=current), manifest


def test_company_keeps_a_verified_page_excerpt_even_if_its_record_id_differs():
    decision, _, _, _ = _company_handoff()
    product, = [e for e in decision['answer_item_evaluations'] if e['item_id'] == 'products']
    assert product['status'] == 'ANSWERED' and len(product['finding_refs']) == 1
    assert [u['source_slice_ids'] for u in decision['evidence_uses'] if u['item_id']=='products'] == [['products']]


def test_unmatched_source_limits_one_item_without_dropping_supported_findings():
    decision, trace, roots, manifest = _company_handoff(delivered_line=2)
    items = {v['item_id']:v for v in decision['answer_item_evaluations']}
    assert items['products']['status'] == 'LIMITED' and not items['products']['finding_refs']
    assert '公司生产设备' not in items['products']['explanation']
    assert items['products']['limitation_requirements'][0]['reason_code'] == 'MISSING_EVIDENCE'
    assert items['business']['finding_refs'] and roots['products']['status'] == 'ANSWERED'
    assert list(trace['unbound_items']) == ['products']
    from finresearch.workflow.analysis.context_analysis import check_company_item_basis
    import pytest
    check_company_item_basis(decision, roots, manifest, [], completion=trace)
    with pytest.raises(ValueError, match='status'):
        check_company_item_basis(decision, roots, manifest, [])


def test_partial_item_keeps_its_verified_finding_and_names_only_the_missing_detail():
    decision, trace, roots, manifest = _company_handoff(missing_detail=True)
    product, = [e for e in decision['answer_item_evaluations'] if e['item_id'] == 'products']
    assert product['status'] == 'LIMITED' and len(product['finding_refs']) == 1
    assert '分产品的收入占比' in trace['limited_facets']['products']['mix']
    assert 'unbound_items' not in trace
    from finresearch.workflow.analysis.context_analysis import check_company_item_basis
    check_company_item_basis(decision, roots, manifest, [], completion=trace)
