"""Read the saved Tuojing planning response and the review for this exact case."""
from hashlib import sha256
import json

from finresearch.contracts.planning_tree import PlanningTreeProposal


EXAMPLE = 'examples/context_pipeline/tuojing_annual_revenue_planner.json'
RESPONSE_SHA256 = '34e9b9ad368b1f5efa98cd4c2f0bd78bd51c7638f72ac902402f6fb852244c78'


def _read_example(root):
    case = json.loads((root / EXAMPLE).read_bytes())
    if sha256(case['raw_text'].encode('utf-8')).hexdigest() != RESPONSE_SHA256:
        raise ValueError('EXAMPLE_RESPONSE_CHANGED')
    return case


def example_scope(root):
    case = _read_example(root)
    scope = case['scope']
    original = json.loads(case['raw_text'])
    span, = original['answer_items'][0]['question_spans']
    if scope != original['scope'] or case['question'] != span['text']:
        raise ValueError('EXAMPLE_SCOPE_CHANGED')
    return {'question': case['question'], 'companies': scope['companies'],
            'years': scope['fiscal_years'], 'asOf': scope['as_of']}


def example_action(root, state):
    """Return the suggestion for the current gate; the caller records its confirmation."""
    status = state['status']
    if status == 'AWAITING_RESPONSE':
        pending = state['pending']
        if pending['identity']['role'] == 'PLANNER':
            return 'response', {'request_id': pending['request_id'], 'raw_text': _read_example(root)['raw_text']}
        return None
    if status not in ('PARENT_TEMPLATE_REVIEW_REQUIRED', 'EVIDENCE_REQUIREMENTS_REQUIRED'):
        return None

    original = PlanningTreeProposal.model_validate_json(_read_example(root)['raw_text'])
    if state.get('planning_tree', {}).get('proposal') != original.model_dump(mode='json'):
        return None
    company, = original.scope.companies
    item, = original.answer_items
    if status == 'PARENT_TEMPLATE_REVIEW_REQUIRED':
        profile = {'company_id': company, 'requirement_id': item.parent_requirement_id,
                   'template': 'SINGLE_VALUE', 'authority': 'DEVELOPMENT_REVIEW',
                   'review_basis_sha256': RESPONSE_SHA256, 'spec_sha256': state['candidate_spec_sha256'],
                   'confirmed': True, 'explanation': '原题只问一个年度的合并营业收入，并指定年报合并利润表本期列。'}
        return 'review-templates', {'profiles': [profile], 'expected_state_sha256': state['expected_state_sha256']}
    if company not in state['companies']:
        return None
    declaration = {'company_id': company, 'item_id': item.item_id, 'requirement_id': 'single-annual-revenue',
                   'authority': 'DEVELOPMENT_REVIEW', 'confirmed': True, 'facets': [],
                   'required_calculation_slots': [], 'assertion_ceiling': '核验 2024 年本期合并营业收入及其年报原文定位。'}
    return 'requirements', {'company_id': company, 'declarations': [declaration]}
