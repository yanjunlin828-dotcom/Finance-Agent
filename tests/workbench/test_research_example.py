"""A saved planner response can only suggest reviews for its own validated tree."""
from pathlib import Path

from finresearch.contracts.planning_tree import PlanningTreeProposal
from workbench.research_example import example_action, example_scope


def test_review_suggestion_tracks_the_exact_plan_and_stops_before_analysis():
    root = Path(__file__).resolve().parents[2]
    scope = example_scope(root)
    pending = {'status': 'AWAITING_RESPONSE', 'pending': {'identity': {'role': 'PLANNER'}, 'request_id': 'r1'}}
    operation, body = example_action(root, pending)
    assert operation == 'response' and body['request_id'] == 'r1'
    tree = PlanningTreeProposal.model_validate_json(body['raw_text']).model_dump(mode='json')
    assert scope['question'] == tree['answer_items'][0]['question_spans'][0]['text']
    assert scope['companies'] == ['688072.SH']

    state = {'status': 'PARENT_TEMPLATE_REVIEW_REQUIRED', 'planning_tree': {'proposal': tree},
             'expected_state_sha256': 'a' * 64, 'candidate_spec_sha256': 'b' * 64}
    action, review = example_action(root, state)
    assert action == 'review-templates' and review['expected_state_sha256'] == state['expected_state_sha256']
    assert review['profiles'][0]['spec_sha256'] == state['candidate_spec_sha256']
    state.update(status='EVIDENCE_REQUIREMENTS_REQUIRED', companies=['688072.SH'])
    action, standard = example_action(root, state)
    assert action == 'requirements' and standard['declarations'][0]['item_id'] == tree['answer_items'][0]['item_id']
    tree['evidence_needs'][0]['fiscal_year'] = 2023
    assert example_action(root, state) is None
    pending['pending']['identity']['role'] = 'ANALYSIS'
    assert example_action(root, pending) is None
