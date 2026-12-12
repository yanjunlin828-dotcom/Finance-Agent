"""Freeze a single independent, reviewed amount while the original news items remain unresolved."""
from copy import deepcopy
from hashlib import sha256
import json

import pytest

from finresearch.interface import ResearchPipeline
from test_partial_news_material_scope import FROZEN, submit


COMPANY = '688082.SH'
DOC = 'cninfo-688082-2024-ar-1222651596'


def review_templates(pipe, proposal, waiting):
    reply = json.loads((FROZEN / 'response.json').read_bytes())
    templates = [{'company_id': COMPANY, 'requirement_id': r['requirement_id'], 'template': 'DISCLOSURE_CONTEXT',
                  'authority': 'DEVELOPMENT_REVIEW', 'review_basis_sha256': reply['sha256'], 'confirmed': True,
                  'explanation': r['description'], 'spec_sha256': waiting['candidate_spec_sha256']}
                 for r in proposal['answer_requirements']]
    pipe.review_templates(templates, expected_state_sha256=waiting['expected_state_sha256'])
    return templates


def declarations(pipe, proposal):
    lines = pipe.sources.by_page[DOC, 130].normalized_text.splitlines()
    rule = {'rule_id': 'rd-expense-2024', 'semantic_id': 'rd-expense', 'label': '研发费用',
            'confirmed': True, 'authority': 'DEVELOPMENT_REVIEW',
            'review_basis_sha256': sha256('\n'.join(lines[21:43]).encode()).hexdigest(),
            'alternative_index': 0, 'region_indexes': [0], 'row_label': '研发费用',
            'column_labels': ['2024年度', '2023年度'], 'value_column': 0,
            'source_unit': '元', 'currency': 'CNY', 'fiscal_year': 2024, 'mandatory': True}
    facet = {'facet_id': 'rd-table', 'description': '合并利润表的研发费用、本期金额列及单位',
             'scope_kind': 'TABLE_CONTEXT', 'mandatory': True, 'boundary_authority': 'DEVELOPMENT_REVIEW',
             'alternatives': [[{'document_id': DOC, 'pdf_page': 130, 'line_start': 22, 'line_end': 43}]],
             'amount_rules': [rule], 'planning_bindings': [{'evidence_id': 'D01', 'alternative_index': 0,
                                                           'amount_rule_id': rule['rule_id']}]}
    return [{'company_id': COMPANY, 'item_id': item['item_id'], 'requirement_id': item['parent_requirement_id'],
             'confirmed': item['item_id'] == 'rd_expense', 'authority': 'DEVELOPMENT_REVIEW',
             'facets': [facet] if item['item_id'] == 'rd_expense' else [], 'required_calculation_slots': [],
             'assertion_ceiling': '仅报告经核验的合并研发费用' if item['item_id'] == 'rd_expense' else '无获准报道，仍未核查'}
            for item in proposal['answer_items']]


def test_confirmed_amount_freezes_for_material_only():
    pipe, proposal, waiting = submit('independent')
    scope = waiting['planning_tree']['material_review_scope']
    profiles = review_templates(pipe, proposal, waiting)
    inputs = declarations(pipe, proposal)
    submitted = deepcopy(inputs)
    pipe.register_requirements(COMPANY, inputs)
    snapshot = pipe.requirements.load()
    company, = snapshot.companies

    assert {p.requirement_id for p in snapshot.planning.parent_profiles} == {p['requirement_id'] for p in profiles}
    assert company.reference_artifact['declarations'] == submitted
    assert company.reference_artifact['material_review_scope'] == scope
    assert company.compiled.status == 'MATERIAL_ONLY'
    assert {(c.item_id, c.code) for c in company.compiled.conflicts} == {
        ('independent_news', 'UNCONFIRMED_ITEM_REQUIREMENT'), ('product_background', 'UNCONFIRMED_ITEM_REQUIREMENT')}
    needs = (*company.execution.base_needs, *company.execution.planned_needs)
    assert all(n.answer_item_ids == ('rd_expense',) and n.answer_requirement_ids == ('rd_expense',) for n in needs)
    assert [trace.evidence_id for trace in company.execution.tree_review.needs if trace.evidence_id] == ['D01']
    rule, = company.reference_artifact['amount_plan']['rules']
    assert rule['rule_id'] == 'rd-expense-2024' and rule['reference_value_range']['pdf_page'] == 130
    assert {d.item_id for d in company.activation_plan.definitions} == {'rd_expense'}
    with pytest.raises(ValueError, match='ready compilation'):
        snapshot.analysis_binding(COMPANY)

    reopened = ResearchPipeline.open(pipe.directory)
    assert reopened.requirements.load() == snapshot
    view = reopened.status()['planning_tree']
    assert view['material_review_scope'] == scope and view['proposal']['question_trees'] == proposal['question_trees']
    review = view['material_review_inputs']
    assert review['parent_profiles'] == [p.model_dump(mode='json') for p in snapshot.planning.parent_profiles]
    assert review['declarations'] == submitted and review['compilation_status'] == 'MATERIAL_ONLY'
    assert view['source_mapping']['blocked_evidence_ids'] == ['N01']
    assert not reopened.session.store.material_acquisitions()
    assert set(reopened.session.store.work_ids()) == {'planner-goal-1'}


def test_unconfirmed_amount_still_cannot_freeze():
    pipe, proposal, waiting = submit('independent')
    review_templates(pipe, proposal, waiting)
    inputs = declarations(pipe, proposal)
    next(d for d in inputs if d['item_id'] == 'rd_expense')['confirmed'] = False
    with pytest.raises(ValueError, match='REVIEW_REQUIRED'):
        pipe.register_requirements(COMPANY, inputs)
    snap = pipe.requirements.load(require_complete=False)
    assert not snap.companies and snap.run is None
    assert not pipe.session.store.material_acquisitions()


def test_shared_required_news_still_stops_before_templates():
    pipe, proposal, waiting = submit('shared-news')
    assert waiting['status'] == 'PLANNING_MATERIAL_MAPPING_REQUIRED'
    assert 'material_review_scope' not in waiting['planning_tree']
    assert pipe.session.store.planning().accepted is None
    assert not pipe.requirements.load(require_complete=False).companies
