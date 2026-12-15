"""Workbench-only guarantees around the closed, durable two-stage pipeline."""
from pathlib import Path

import pytest

from finresearch.contracts.metrics import stable_sha256
from finresearch.workflow.orchestration.session_executor import atomic_artifact, json_text
from workbench.research import ResearchDesk


ROOT = Path(__file__).resolve().parents[2]


def test_registered_scope_controls_local_and_public_choices():
    desk = ResearchDesk(ROOT)
    options = desk.options()
    bank, = [company for company in options['companies'] if company['id'] == '000001.SZ']
    assert bank['publicOnly']
    body = {**options['example'], 'mode': 'exchange', 'sourceMode': 'local', 'submissionId': 'f' * 32}
    with pytest.raises(ValueError, match='UNSUPPORTED_RESEARCH_SCOPE'):
        desk.create({**body, 'companies': [bank['id']]})
    with pytest.raises(ValueError, match='UNSUPPORTED_RESEARCH_SCOPE'):
        desk.create({**body, 'asOf': options['asOf'] + 'T00:00:00'})
    with pytest.raises(ValueError, match='EXAMPLE_SCOPE_MISMATCH'):
        desk.create({**body, 'mode': 'example', 'question': '另一个问题'})


def test_question_search_includes_registered_aliases_and_public_issuers():
    options = ResearchDesk(ROOT).options()
    aliases = {row["id"]: row["aliases"] for row in options["companies"]}
    assert "NAURA" in aliases["002371.SZ"]
    assert "ACMR Shanghai" in aliases["688082.SH"]
    assert "平安银行" in aliases["000001.SZ"]
    assert all(row["name"] in row["aliases"] for row in options["companies"])


def test_handoff_exposes_proven_local_reads_and_preserves_the_archive(tmp_path):
    name = 'research-' + '1' * 32
    form = {'question': '核查年报', 'companies': ['002371.SZ'], 'years': [2024], 'asOf': '2025-04-30',
            'submissionId': '1' * 32, 'mode': 'exchange', 'sourceMode': 'local'}
    config = {'workflow': 'CONTEXT_PIPELINE_OFFLINE_2', 'planning_ingress': 'QUESTION_TREE_V1',
              'request': {'request_id': name, 'question': form['question'], 'explicit_scope':
                  {'companies': form['companies'], 'fiscal_years': form['years'], 'as_of': form['asOf']}}}
    found = {'status': 'FOUND', 'refs': [{'record_id': 'e1', 'version': 1}], 'action_id': 'a1'}
    miss = {'status': 'NOT_FOUND', 'refs': [], 'action_id': 'a2'}
    state = {'status': 'AWAITING_RESPONSE', 'pending': {'request_id': 'next',
        'identity': {'role': 'ANALYSIS'}, 'messages': ['private downstream input']},
        'planning_tree': {'reviewed_execution': [
            {'need': {'kind': 'METRIC'}, 'actual_reads': reads}
            for reads in ([found], [miss], [dict(found, refs=[])], [found, dict(found, action_id='a3')])]}}
    desk = ResearchDesk(tmp_path)
    base = desk.root / 'storage/pipeline_runs' / name
    digest = stable_sha256(state)
    for path, value in ((desk.registry / (name + '.json'), form), (base / 'pipeline.json', config),
                        (base / 'pipeline_identity.json', {'sha256': stable_sha256(config)}),
                        (base / 'state.json', {'sha256': digest}), (base / 'states' / (digest + '.json'), state)):
        atomic_artifact(path, json_text(value))
    result = desk.snapshot(name)
    assert result['state']['pending'] == {'request_id': 'next', 'identity': {'role': 'ANALYSIS'}}
    assert result['maximumSourceRequests'] == 0
    rows = result['state']['planning_tree']['reviewed_execution']
    assert rows[0]['selected_material'] == {'source': 'LOCAL', 'action_id': 'a1', 'refs': found['refs']}
    assert all('selected_material' not in row for row in rows[1:])
    assert desk.snapshot(name) == result
    with pytest.raises(ValueError, match='RESEARCH_STAGE_MISMATCH'):
        desk.action(name, 'response', {'request_id': 'next', 'raw_text': 'out of scope'})
    with pytest.raises(ValueError, match='RESEARCH_STAGE_MISMATCH'):
        desk.action(name, 'advance', {})
    assert (base / 'states' / (digest + '.json')).read_text(encoding='utf-8') == json_text(state)


@pytest.mark.parametrize('run', [None, 'research-' + 'b' * 32])
def test_research_launcher_keeps_the_access_fragment_out_of_terminal(run, monkeypatch, capsys):
    import sys
    import webbrowser
    from contextlib import nullcontext
    from types import SimpleNamespace
    from workbench import server

    session = SimpleNamespace(server_port=8767, workbench_token='placeholder', serve_forever=lambda: None)
    monkeypatch.setattr(server, 'make_server', lambda *args, **kwargs: nullcontext(session))
    monkeypatch.setattr(sys, 'argv', ['workbench', '--open-research'] + ([run] if run else []))
    opened = []
    monkeypatch.setattr(webbrowser, 'open', lambda url: opened.append(url) is None)
    server.main(ROOT)
    url = 'http://127.0.0.1:8767/research' + ('?run=' + run if run else '')
    assert capsys.readouterr().out.strip() == url
    assert opened == [url + '#token=placeholder']


def test_node_board_pending_is_bound_to_the_company_packet(tmp_path):
    import json
    import sqlite3
    from hashlib import sha256

    from workbench.research_nodes import node_board

    company = '002371.SZ'
    other = '300316.SZ'
    owner = {'answer_item_id': 'owner', 'root_id': 'q1', 'nodes': [
        {'id': 'q1', 'kind': 'LEAF', 'question': '核查年度报告中的营业收入',
         'reason': '使用合并利润表', 'check': '核对相应年度列', 'evidence_ids': ['D01']},
    ]}
    other_tree = {**owner, 'answer_item_id': 'other', 'root_id': 'q2',
                  'nodes': [{**owner['nodes'][0], 'id': 'q2'}]}
    planning_sha = '1' * 64
    state = {'status': 'AWAITING_RESPONSE', 'planning_tree': {'planning_sha256': planning_sha,
        'proposal': {'answer_items': [{'item_id': 'owner', 'company_ids': [company]},
                                      {'item_id': 'other', 'company_ids': [other]}],
                     'question_trees': [owner, other_tree]}}}
    packet = {'company_id': company, 'input_revision': 3, 'work_item_id': 'native-work',
              'planning_leaf_workset': {'company_id': company, 'planning_sha256': planning_sha, 'trees': [owner],
                                        'node_scope': {'item_id': 'owner', 'input': {'node_id': 'q1'}}}}
    wire = json.dumps(packet).encode()
    digest = sha256(wire).hexdigest()
    identity = {'role': 'ANALYSIS', 'company_id': company, 'work_item_id': 'native-work',
                'input_revision': 3, 'packet_sha256': digest}
    registration = {'identity': identity, 'relative_path': 'packets/' + digest + '.json',
                    'context_binding': {'wire': 'NODE_POSTORDER_1', 'artifact_id': 'artifact'}}
    packets = tmp_path / 'research/packets'
    packets.mkdir(parents=True)
    path = packets / (digest + '.json')
    path.write_bytes(wire)
    conn = sqlite3.connect(packets.parent / 'session.sqlite')
    try:
        with conn:
            conn.execute('CREATE TABLE packet_manifest(work_id TEXT PRIMARY KEY, digest TEXT, payload TEXT)')
            conn.execute('INSERT INTO packet_manifest VALUES(?, ?, ?)',
                         ('native-work', stable_sha256(registration), json.dumps(registration)))
    finally:
        conn.close()

    pending = {'identity': identity, 'messages': ['not part of the whiteboard projection']}
    view = node_board(tmp_path, state, pending)
    assert view['pending'] == {'companyId': company, 'itemId': 'owner', 'nodeId': 'q1'}
    assert view['versions'] == view['supplements'] == []
    assert set(view) == {'pending', 'versions', 'supplements', 'revision'}
    assert node_board(tmp_path, state, {'identity': {**identity, 'company_id': other}}) is None
    path.write_bytes(wire + b' ')
    assert node_board(tmp_path, state, pending) is None



def test_tree_quote_offsets_follow_the_frozen_verbatim_text():
    import json
    from pydantic import ValidationError
    from finresearch.contracts.planning_tree import PlanningTreeProposal

    fixture = json.loads((ROOT / 'examples/context_pipeline/tuojing_annual_revenue_planner.json').read_bytes())
    correct = PlanningTreeProposal.model_validate_json(fixture['raw_text'])
    proposal = json.loads(fixture['raw_text'])
    item, = proposal['answer_items']
    span, = item['question_spans']
    original = fixture['question']
    duplicate = original + original
    assert PlanningTreeProposal.from_receipt(fixture['raw_text'], duplicate) == correct

    span['end'] += 1
    broken = json.dumps(proposal)
    with pytest.raises(ValidationError):
        PlanningTreeProposal.model_validate_json(broken)
    fixed = PlanningTreeProposal.from_receipt(broken, original)
    assert fixed == correct
    assert json.loads(broken)['answer_items'][0]['question_spans'][0]['end'] == len(original) + 1

    with pytest.raises(ValidationError):
        PlanningTreeProposal.from_receipt(broken, duplicate)
    with pytest.raises(ValidationError):
        PlanningTreeProposal.from_receipt(broken, original.replace('营业收入', '利润总额'))
    del span['start']
    with pytest.raises(ValidationError):
        PlanningTreeProposal.from_receipt(json.dumps(proposal), original)


@pytest.mark.parametrize('question', [
    '北方华创2024年合并营业收入是多少，较上年增长多少？',
    '北方华创2024年合并营业收入是多少？并解释增长原因。',
    '北方华创2024年合并营业收入是多少？母公司的呢？',
    '北方华创2024年合并营业收入是多少？给出可比口径，不用年报。',
    '北方华创（688072.SH）2024年合并营业收入是多少？',
    '北方华创2024年营业收入是多少？',
    '北方华创2024年合并营业收入是多少？并指出2023年年报原文出处。',
])
def test_local_revenue_uses_a_complete_bounded_match(question):
    from workbench.local_revenue import matches_request

    company = {'id': '002371.SZ', 'name': '北方华创'}
    body = {'mode': 'exchange', 'sourceMode': 'local', 'companies': [company['id']],
            'years': [2024], 'question': question}
    assert not matches_request(body, company)
    assert matches_request({**body, 'question': '查询002371.SZ 2024 年的合并营业收入为多少元？'}, company)


def test_local_revenue_publication_and_immutable_submission(tmp_path, monkeypatch):
    from workbench import local_revenue
    from workbench.report import publication_view

    desk = ResearchDesk(tmp_path)
    options = ResearchDesk(ROOT).options()
    monkeypatch.setattr(desk, 'options', lambda: options)
    read_fact = local_revenue.resolve
    reads = []

    def resolve_candidate(_root, body, years):
        reads.append(body['submissionId'])
        return read_fact(ROOT, body, years)

    monkeypatch.setattr(local_revenue, 'resolve', resolve_candidate)
    body = {'submissionId': 'b' * 32, 'mode': 'exchange', 'sourceMode': 'local', 'asOf': options['asOf'],
            'companies': ['002371.SZ'], 'years': [2024],
            'question': '北方华创2024年合并营业收入是多少？请列出精确到分的人民币金额，并注明年报的原文出处。'}
    task = desk.create(body)
    assert task['state']['status'] == 'PUBLISHED' and task['maximumSourceRequests'] == 0
    assert task['localRevenue'] and not task['acceptsResponse']
    assert task['study']['version'] == 2 and task['study']['subjects'] == ['002371.SZ']
    assert task['study']['time'] == {'fiscalYears': [2024]} and task['study']['budget']['maximumCalls'] == 0
    assert desk.create(body) == task and desk.snapshot(task['id']) == task
    assert reads == [body['submissionId']]

    report = publication_view(tmp_path, task['id'])
    assert report['status'] == '已发布'
    assert '29,838,069,162.26 元' in report['markdown']
    assert '合并利润表' in report['markdown'] and '2024年度' in report['markdown']
    region, = report['citations'][0]['regions']
    assert (region['page'], region['firstLine'], region['lastLine']) == (95, 29, 33)
    assert region['text'].splitlines()[4].startswith('其中:营业收入 29,838,069,162.26')
    with pytest.raises(ValueError, match='SUBMISSION_ID_ALREADY_USED'):
        desk.create({**body, 'question': body['question'].replace('请列出', '请提供')})
    with pytest.raises(ValueError, match='RESEARCH_STAGE_MISMATCH'):
        desk.action(task['id'], 'advance', {})

    def missing_evidence(*_args):
        raise ValueError('Unverified original source')

    monkeypatch.setattr(local_revenue, 'resolve', missing_evidence)
    missing = desk.create({**body, 'submissionId': 'c' * 32})
    assert missing['state']['status'] == 'CONTEXT_INSUFFICIENT'
    with pytest.raises(FileNotFoundError):
        publication_view(tmp_path, missing['id'])



def test_saved_planning_tree_reopens_with_original_off_by_one_receipt():
    import json
    from uuid import uuid4
    from finresearch.interface import ResearchPipeline
    from finresearch.interface.http import run_path
    from finresearch.workflow.orchestration.context_profiles import REVIEWED_CONTEXT_PROFILE

    base = ROOT / 'examples/context_pipeline'
    case = json.loads((base / 'tuojing_annual_revenue_planner.json').read_bytes())
    envelope = json.loads((base / 'offline_envelope.json').read_bytes())
    raw = json.loads(case['raw_text'])
    raw['answer_items'][0]['question_spans'][0]['end'] += 1
    receipt = json.dumps(raw, ensure_ascii=False)
    directory = run_path(ROOT, 'test-plan-span-readback-' + uuid4().hex[:12])
    pipeline = ResearchPipeline.create(ROOT, directory,
        {'request_id': 'span-readback', 'question': case['question'], 'explicit_scope': case['scope']},
        envelope, context_profile=REVIEWED_CONTEXT_PROFILE, planning_ingress='QUESTION_TREE_V1')
    first = pipeline.advance()
    assert first['pending']['identity']['role'] == 'PLANNER'
    pipeline.submit(first['pending']['request_id'], receipt)
    accepted = pipeline.advance()
    assert accepted['status'] == 'PARENT_TEMPLATE_REVIEW_REQUIRED'
    del pipeline

    reopened = ResearchPipeline.open(directory)
    state = reopened.status()
    assert state == accepted
    item, = reopened.session.store.planning_tree().proposal.answer_items
    span, = item.question_spans
    assert (span.start, span.end, span.text) == (0, len(case['question']), case['question'])
    assert reopened.session.store.work('planner-goal-1')['receipt']['response']['raw_text'] == receipt

