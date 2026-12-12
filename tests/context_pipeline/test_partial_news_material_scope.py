"""Material-review scope at the public planning boundary, using one frozen reply."""
import hashlib
import json
from pathlib import Path
from uuid import uuid4

import pytest

from finresearch.contracts.research_v2 import FinancialScope
from finresearch.interface import ResearchPipeline
from finresearch.interface.http import run_path
from finresearch.storage.local_paths import io_path


ROOT = io_path(Path(__file__).resolve().parents[2])
FROZEN = ROOT / 'storage/test_workspaces/b5_frozen_20261201'


def submit(scenario):
    inputs = json.loads((FROZEN / 'task.json').read_bytes())
    reply = json.loads((FROZEN / 'response.json').read_bytes())
    raw = reply['raw_text']
    assert hashlib.sha256(raw.encode()).hexdigest() == reply['sha256']
    proposal = json.loads(raw)
    pipe = ResearchPipeline.create(
        ROOT, run_path(ROOT, 'test-b5b1-' + uuid4().hex[:12]), inputs['request'], inputs['envelope'],
        context_profile='CONTEXT_PIPELINE_OFFLINE_2', planning_ingress='QUESTION_TREE_V1',
    )
    leaves = {n['id']: n for tree in proposal['question_trees'] for n in tree['nodes']}
    if scenario == 'shared-news':
        leaves['q1']['evidence_ids'].append('N01')
    if scenario == 'wrong-source':
        scope = FinancialScope.model_validate(proposal['scope'])
        location = next(m for m in pipe.inputs.planning_catalog(scope).metric_locations
                        if m.metric_id == 'revenue' and m.fiscal_year == 2024)
        proposal['evidence_needs'].append({
            'id': 'D02', 'company_id': location.company_id, 'mandatory': True,
            'kind': 'METRIC', 'metric_id': 'operating_cash_flow_net', 'fiscal_year': 2024,
            'unit': location.unit, 'statement_scope': location.statement_scope,
            'source_target': {'mode': 'EXACT', 'locator_id': location.locator_id},
            'purpose': '取经营现金流净额以对照公开报道，本对照错配到营收定位。',
        })
        leaves['q2']['evidence_ids'].append('D02')
    pending = pipe.advance()['pending']
    pipe.submit(pending['request_id'], raw if scenario == 'independent' else json.dumps(proposal, ensure_ascii=False))
    return pipe, proposal, pipe.advance()


@pytest.mark.parametrize('scenario', ['independent', 'shared-news', 'wrong-source'])
def test_local_amount_review_scope(scenario):
    pipe, proposal, state = submit(scenario)
    view = state['planning_tree']
    assert view['proposal']['question_trees'] == proposal['question_trees']
    assert view['proposal']['answer_items'] == proposal['answer_items']
    assert pipe.session.store.planning().accepted is None
    assert not pipe.session.store.material_acquisitions()
    assert not view.get('analysis_leaf_adoption') and not state.get('pending')
    bindings = {row['evidence_id']: row for row in view['evidence_status']}
    assert bindings['D01']['status'] == 'AWAITING_C2'
    assert bindings['N01']['mandatory'] and bindings['N01']['status'] == 'UNMAPPED'
    assert not bindings['N02']['mandatory']
    if scenario != 'independent':
        assert state['status'] == 'PLANNING_MATERIAL_MAPPING_REQUIRED'
        assert 'material_review_scope' not in view
        if scenario == 'shared-news':
            assert {u['leaf_id'] for u in bindings['N01']['uses']} == {'q1', 'q2'}
        else:
            assert bindings['D02']['status'] == 'SOURCE_MISMATCH'
            assert set(view['source_mapping']['blocked_evidence_ids']) == {'D02', 'N01'}
        return

    assert state['status'] == 'PARENT_TEMPLATE_REVIEW_REQUIRED'
    assert state['candidate_spec']['answer_items'] == proposal['answer_items']
    scope = view['material_review_scope']
    assert scope['company_id'] == '688082.SH' and scope['amount_evidence_id'] == 'D01'
    assert scope['amount_leaf'] == bindings['D01']['uses'][0]
    assert scope['amount_leaf']['leaf_id'] == 'q1'
    assert scope['missing_required_evidence_ids'] == ['N01']
    assert {leaf['leaf_id'] for leaf in scope['deferred_leaves']} == {'q2', 'q3'}
    assert view['source_mapping']['blocked_evidence_ids'] == ['N01']
    reopened = ResearchPipeline.open(pipe.directory)
    assert reopened.status()['planning_tree'] == view
