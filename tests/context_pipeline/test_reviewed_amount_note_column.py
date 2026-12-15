"""C2 table amount review on locked local annual-report pages."""
from decimal import Decimal
from hashlib import sha256
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from finresearch.contracts.context_quality_v2 import EvidenceRegistry, SourceRange
from finresearch.contracts.derived_amounts import ReviewedAmountRule
from finresearch.contracts.document_manifest import DocumentManifestRecord
from finresearch.contracts.metrics import stable_sha256
from finresearch.contracts.research_v2 import FinancialScope
from finresearch.storage.local_paths import io_path
from finresearch.workflow.evidence.context_derived_amounts import freeze_amount_plan, parse_reviewed_cell
from finresearch.workflow.evidence.context_evidence import _slice
from finresearch.workflow.orchestration.material_verification import excerpt

ROOT = io_path(Path(__file__).resolve().parents[2])
CORPUS = ROOT / 'storage/s3/corpora/s3-semiconductor-equipment-ar-v1/ready.json'


def report_table(document_id, page_number, first_line, last_line):
    corpus = json.loads(CORPUS.read_bytes())
    doc = next((d for d in corpus['documents'] if d['manifest']['document_id'] == document_id), None)
    if doc is None:
        from finresearch.workflow.orchestration.unified_inputs import REMOTE_REGISTRY, cached_filing
        entry = next(d for d in json.loads((ROOT / REMOTE_REGISTRY).read_bytes())['reviewed_remote']
                     if d['manifest']['document_id'] == document_id)
        doc = cached_filing(ROOT, entry)
        assert doc, 'Missing verified local annual report: ' + document_id
    manifest = DocumentManifestRecord.model_validate(doc['manifest'])
    pages = (ROOT / doc['snapshot']['pages_path']).read_bytes()
    assert sha256(pages).hexdigest() == doc['snapshot']['pages_sha256']
    page = next(p for p in map(json.loads, pages.splitlines()) if p['pdf_page'] == page_number)
    sources = SimpleNamespace(
        corpus=SimpleNamespace(snapshot_id=corpus['corpus_snapshot_id'], documents={document_id: manifest}),
        by_page={(document_id, page_number): SimpleNamespace(**page)},
    )
    scope = {'companies': [manifest.ts_code], 'fiscal_years': [2023, 2024], 'as_of': '2025-04-30'}
    spec = SimpleNamespace(scope=FinancialScope.model_validate(scope))
    evidence = excerpt(sources, spec, document_id, page_number, first_line, last_line)
    ref = {'record_id': evidence['record_id'], 'kind': 'EVIDENCE', 'version': 1}
    packet = {'company_id': manifest.ts_code, 'spec': {'scope': scope},
              'records': [{'ref': ref, 'lifecycle': 'CURRENT', 'payload': evidence['payload']}]}
    loc = evidence['payload']['locators'][0]
    region = SourceRange(source_ref=ref, document_id=document_id, document_sha256=manifest.sha256,
                         snapshot_id=loc['snapshot_id'], locator_index=0, pdf_page=page_number,
                         start=0, end=len(loc['text']))
    return packet, _slice(packet, region), doc['snapshot']['pages_sha256']


def amount_rule(source, row, column, year, semantic_id='revenue'):
    return ReviewedAmountRule(
        rule_id=f'{semantic_id}-{year}', semantic_id=semantic_id, label=row, row_label=row,
        confirmed=True, authority='DEVELOPMENT_REVIEW', review_basis_sha256=source.text_sha256,
        alternative_index=0, region_indexes=[0], column_labels=['2024年度', '2023年度'],
        value_column=column, source_unit='元', currency='CNY', fiscal_year=year, mandatory=True,
    )


def test_freeze_rd_with_note_reference():
    packet, source, lock = report_table('cninfo-688082-2024-ar-1222651596', 130, 22, 43)
    assert source.text_sha256 == 'c13cd7ec0bc873cff607678e35d834d25d95e49fbbc095d6dd7ca6ef11f16401'
    rule = amount_rule(source, '研发费用', 0, 2024, 'rd-expense')
    facet = {'facet_id': 'rd-table', 'description': '合并利润表的研发费用行及年度和单位',
             'scope_kind': 'TABLE_CONTEXT', 'boundary_authority': rule.authority,
             'alternatives': [[source.origin.model_dump(mode='json')]], 'mandatory': True}
    req = {'company_id': source.company_id, 'item_id': 'rd_expense', 'requirement_id': 'rd_expense',
           'facets': [facet], 'assertion_ceiling': '仅核验2024年度合并研发费用',
           'confirmed': True, 'authority': rule.authority}
    registry = EvidenceRegistry(canonical_packet_sha256=stable_sha256(packet),
                                goal_sha256=stable_sha256(packet['spec']), requirements=[req], slices=[source])
    review = {**req, 'facets': [{**facet, 'amount_rules': [rule.model_dump(mode='json')]}]}
    frozen, = freeze_amount_plan(packet, registry, [review], lock).rules
    cell = parse_reviewed_cell([source], frozen)
    position = frozen.reference_value_range
    assert cell.source_range == position
    assert position.source_ref.record_id == 'excerpt-52cd0ffd201a2542d486a6a3c8a42678'
    assert position.pdf_page == 130 and source.line_start + source.text[:position.start].count('\n') == 43
    assert source.text[position.start:position.end] == cell.raw_literal == '728,953,050.46'
    assert frozen.reference_value_sha256 == sha256(cell.raw_literal.encode()).hexdigest()
    assert cell.standard_value == Decimal('728953050.46') and cell.fiscal_year == 2024


@pytest.mark.parametrize('gap', [None, 'NODE_REFERENCE_UNAVAILABLE', 'NODE_EVIDENCE_UNAVAILABLE', 'NODE_RESPONSE_INVALID'])
def test_two_questions_share_the_same_statement_read_with_separate_amount_permissions(gap):
    from tempfile import TemporaryDirectory
    from finresearch.contracts.planning_tree import QUESTION_TREE_V1
    from finresearch.interface.pipeline import ResearchPipeline
    from finresearch.workflow.orchestration.context_profiles import CANDIDATE_TREE_ANALYSIS, REVIEWED_CONTEXT_PROFILE
    from workbench.research import unpack_user
    from workbench.research_review import advance_review

    company = '688082.SH'
    scope = dict(companies=[company], fiscal_years=[2023, 2024], as_of='2025-04-30')
    questions = {'value': '盛美上海2024年合并利润表中的净利润是多少？', 'sign': '它是盈利还是亏损？'}
    need = dict(company_id=company, fiscal_year=2024, id='profit', kind='REPORTED_AMOUNT', mandatory=True,
                purpose='核查2024年度合并净利润', statement_scope='CONSOLIDATED', unit='CNY_YUAN',
                table_target=dict(statement='INCOME_STATEMENT', row_label='净利润'),
                source_target=dict(kind='FILING_TABLE', mode='SEARCH', reporting_year=2024,
                                   query='盛美上海2024年年度报告合并利润表 净利润 本期'))
    goal = ''.join(questions.values())
    plan = dict(schema_version=QUESTION_TREE_V1, contract_revision='unified_quality_1', input_goal_version=1,
                protocol_id='revenue_quality_v2', scope=scope, goal=goal, answer_requirements=[],
                answer_items=[], clarification_questions=[], evidence_needs=[need], question_trees=[])
    for key, clause in questions.items():
        start = goal.index(clause)
        parent = 'req-' + key
        plan['answer_requirements'].append(dict(requirement_id=parent, description=clause,
                                               kind='DISCLOSURE_CONTEXT', mandatory=True))
        plan['answer_items'].append(dict(item_id=key, parent_requirement_id=parent, question=clause,
            company_ids=[company], question_spans=[dict(start=start, end=start + len(clause), text=clause)],
            origin='EXPLICIT_USER_REQUEST', answer_mode='ANALYSIS', mandatory=True, answer_expectations=['核对原表']))
        leaf = dict(id='leaf-' + key, kind='LEAF', question=clause, reason='原表可核对',
                    check='核实报表年份和口径', evidence_ids=['profit'])
        plan['question_trees'].append(dict(answer_item_id=key, root_id=leaf['id'], nodes=[leaf]))

    root = Path(__file__).resolve().parents[2]
    runs = root / 'storage/pipeline_runs'
    runs.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=runs) as tmp:
        pipe = ResearchPipeline.create(root, Path(tmp) / 'task',
            dict(question=goal, request_id='share', explicit_scope=scope),
            json.loads((root / 'examples/context_pipeline/offline_envelope.json').read_bytes()),
            context_profile=REVIEWED_CONTEXT_PROFILE, planning_ingress=QUESTION_TREE_V1,
            analysis_ingress=CANDIDATE_TREE_ANALYSIS)
        pipe.submit(pipe.advance()['pending']['request_id'], json.dumps(plan, ensure_ascii=False))
        assert pipe.advance()['status'] == 'PARENT_TEMPLATE_REVIEW_REQUIRED'
        advance_review(pipe)
        state = pipe.status()
        grants, reads = {}, []
        for index in range(len(questions)):
            pending = state['pending']
            node = unpack_user(json.loads(pending['messages'][1]['content']))['projection']['node']
            evidence, = node['evidence']
            grants[node['node_id']], = evidence['amount_rule_ids']
            reads.append(evidence['refs'])
            reply = dict(leaf_id=node['node_id'], status='ANSWERED', conclusion='净利润为正。',
                         evidence_ids=['profit'], limitation='仅限本年合并口径。')
            if gap and index == len(questions) - 1:
                if gap == 'NODE_REFERENCE_UNAVAILABLE':
                    reply.update(conclusion='所有业务均已盈利。', evidence_ids=['not-delivered'])
                elif gap == 'NODE_RESPONSE_INVALID':
                    reply.update(conclusion='所有业务均已盈利。', evidence_ids=[])
                else:
                    reply.update(status='LIMITED', conclusion='未能判断盈亏。', evidence_ids=[], limitation='缺乏依据。')
            pipe.submit(pending['request_id'], json.dumps(reply))
            state = pipe.advance()
        assert reads[0] == reads[1] and len(reads[0]) == 2
        assert grants['leaf-sign'] != grants['leaf-value']
        assert (state.get('pending') or {}).get('identity', {}).get('role') == 'WRITER', state['status']
        if gap:
            writer = unpack_user(json.loads(state['pending']['messages'][1]['content']))['projection']
            units = {u['item_id']: u for u in writer['writing_units']}
            rejected = units[node['node_id'].removeprefix('leaf-')]
            assert rejected['status'] == 'LIMITED' and not rejected['claim_handles']
            assert rejected['unanswered_limit']['reason'] == gap
            assert sum(bool(u['claim_handles']) for u in units.values()) == 1
            assert '所有业务均已盈利' not in str(writer)
        rows = [r for r in state['planning_tree']['reviewed_execution'] if r['trace']['evidence_id'] == 'profit']
        assert len(rows) == 2  # One header and one row, shared between both items.
        assert all(len(r['actual_reads']) == 1 for r in rows)


def test_income_amount_needs_both_approved_pages_of_the_same_item():
    from finresearch.workflow.evidence.context_derived_amounts import derive_bindings

    doc = 'cninfo-688082-2024-ar-1222651596'
    packet, header, lock = report_table(doc, 130, 22, 25)
    other, row, _ = report_table(doc, 131, 45, 46)
    packet['records'].extend(other['records'])
    packet['quote_units'] = []
    rule = amount_rule(row, '归属于母公司所有者的净利润', 0, 2024, 'attributable').model_copy(
        update={'syntax': 'INCOME_CNY_1', 'authority': 'PROTOCOL', 'region_indexes': (0, 1)})
    slices = {'header': header, 'row': row}
    facet = dict(facet_id='profits', description='归母利润行及表头', scope_kind='TABLE_CONTEXT',
                 boundary_authority=rule.authority, mandatory=True,
                 alternatives=[[s.origin.model_dump(mode='json') for s in slices.values()]])
    req = dict(company_id=row.company_id, item_id='income', requirement_id='income', facets=[facet],
               assertion_ceiling='仅限合并口径', confirmed=True, authority=rule.authority)
    registry = EvidenceRegistry(canonical_packet_sha256=stable_sha256(packet),
                                goal_sha256=stable_sha256(packet['spec']), requirements=[req], slices=list(slices.values()))
    plan = freeze_amount_plan(packet, registry, [{**req, 'facets': [{**facet,
                              'amount_rules': [rule.model_dump(mode='json')]}]}], lock)
    projection = dict(manifest={'source_slice_ids': list(slices)},
                      payload={'source_slices': {k: v.model_dump(mode='json') for k, v in slices.items()}})
    uses = [dict(company_id=row.company_id, item_id='income', finding_ref=dict(record_id=k),
                 facet_ids=['profits'], quote_ids=[], source_slice_ids=[k]) for k in slices]
    result, = derive_bindings(packet, registry, plan, uses, projection=projection)
    assert result.source_range.pdf_page == 131
    assert {p.pdf_page for p in result.context_ranges} == {130, 131}
    assert result.finding_keys == (stable_sha256(uses[1]['finding_ref']),)
    uses[0]['item_id'] = 'other'
    assert not derive_bindings(packet, registry, plan, uses, projection=projection)


@pytest.fixture
def ordinary_revenue():
    _, source, _ = report_table('cninfo-002371-2024-ar-1223309278', 95, 29, 33)
    return source


def test_missing_or_ambiguous_unit_refuses(ordinary_revenue):
    source = ordinary_revenue
    for declaration in ('', '单位:元\n单位:万元', '单位:元\n单位:元/万元'):
        changed = source.text.replace('单位:元', declaration)
        assert changed != source.text
        control = source.model_copy(update={
            'text': changed, 'text_sha256': sha256(changed.encode()).hexdigest(),
            'origin': source.origin.model_copy(update={'end': len(changed)}),
        })
        with pytest.raises(ValueError, match='单位'):
            parse_reviewed_cell([control], amount_rule(control, '其中:营业收入', 1, 2023))


def test_comparative_revenue_without_note_column(ordinary_revenue):
    source = ordinary_revenue
    cell = parse_reviewed_cell([source], amount_rule(source, '其中:营业收入', 1, 2023))
    pos = cell.source_range
    assert pos.pdf_page == 95 and source.line_start + source.text[:pos.start].count('\n') == 33
    assert source.text[pos.start:pos.end] == cell.raw_literal == '22,079,458,092.37'
    assert cell.standard_value == Decimal('22079458092.37') and cell.fiscal_year == 2023
