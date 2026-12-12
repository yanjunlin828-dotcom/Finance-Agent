"""Public workbench delivery of one reviewed amount with a required, unmapped news branch."""
from contextlib import contextmanager
from hashlib import sha256
from http.client import HTTPConnection
import json
from pathlib import Path
from threading import Thread
from uuid import uuid4

import pytest

from finresearch.interface import ResearchPipeline
from finresearch.interface.http import run_path
from finresearch.retrieval.multi_document import MultiDocumentRetriever
from finresearch.workflow.orchestration.material_executor import MaterialExecutor
from workbench import research
from workbench.server import make_server

from test_partial_news_material_scope import FROZEN, ROOT
from test_partial_news_requirement_freeze import COMPANY, DOC, declarations


@contextmanager
def workbench(monkeypatch, envelope):
    # B's source-only copy omits the unrelated example. Use the matching workbench
    # package's example for its options menu and the original B5 call ceiling.
    demo_scope = research.example_scope
    menu_root = Path(research.__file__).resolve().parents[1]
    monkeypatch.setattr(research, 'example_scope', lambda root: demo_scope(menu_root))
    monkeypatch.setattr(research, 'ADDITIONAL_FILINGS', {k: v for k, v in research.ADDITIONAL_FILINGS.items()
                                                        if (ROOT / v).is_file()})
    read = research.read
    monkeypatch.setattr(research, 'read', lambda path: envelope if path.name == 'offline_envelope.json' else read(path))
    with make_server(ROOT, port=0) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()

        def request(path='', data=None):
            connection = HTTPConnection('127.0.0.1', server.server_port, timeout=240)
            try:
                connection.request('GET' if data is None else 'POST', '/api/research' + path,
                    body=json.dumps(data).encode() if data is not None else None,
                    headers={'X-FinResearch-Token': server.workbench_token, 'Content-Type': 'application/json'})
                response = connection.getresponse()
                result = json.loads(response.read())
                assert response.status == 200, result
                return result
            finally:
                connection.close()

        try:
            yield request
        finally:
            server.shutdown()
            thread.join()


@pytest.mark.parametrize('independent', [True, False], ids=['local-amount', 'shared-required-news'])
def test_material_handoff_at_workbench(independent, monkeypatch):
    frozen = json.loads((FROZEN / 'task.json').read_bytes())
    response = json.loads((FROZEN / 'response.json').read_bytes())
    raw = response['raw_text']
    assert sha256(raw.encode()).hexdigest() == response['sha256']
    proposal = json.loads(raw)
    if not independent:
        q1 = next(n for t in proposal['question_trees'] for n in t['nodes'] if n['id'] == 'q1')
        q1['evidence_ids'].append('N01')
        raw = json.dumps(proposal, ensure_ascii=False)
    scope = frozen['request']['explicit_scope']
    with workbench(monkeypatch, frozen['envelope']) as api:
        opened = api(data={'submissionId': uuid4().hex, 'question': frozen['request']['question'],
            'companies': scope['companies'], 'years': scope['fiscal_years'], 'asOf': scope['as_of'],
            'sourceMode': 'local', 'mode': 'exchange'})
        path = '/' + opened['id']
        directory = run_path(ROOT, opened['id'])
        state = api(path + '/response', {'request_id': opened['state']['pending']['request_id'], 'raw_text': raw})['state']
        if independent:
            profiles = [{'company_id': COMPANY, 'requirement_id': r['requirement_id'], 'template': 'DISCLOSURE_CONTEXT',
                'authority': 'DEVELOPMENT_REVIEW', 'review_basis_sha256': response['sha256'], 'confirmed': True,
                'explanation': r['description'], 'spec_sha256': state['candidate_spec_sha256']}
                for r in proposal['answer_requirements']]
            api(path + '/review-templates', {'profiles': profiles, 'expected_state_sha256': state['expected_state_sha256']})
            pipe = ResearchPipeline.open(directory)
            inputs = declarations(pipe, proposal)
            # Zero BM25 candidates at the ranking boundary for only the background
            # question. The actual amount read, source verification and ledger run normally.
            rankings = []
            def empty_background(retriever, query, eligible):
                assert query.question == '主营业务 主要产品' and eligible
                rankings.append(query.question)
                return []
            monkeypatch.setattr(MultiDocumentRetriever, '_sparse', empty_background)
            api(path + '/requirements', {'company_id': COMPANY, 'declarations': inputs})
        view = api(path)
        state = view['state']
        tree = state['planning_tree']
        assert state['status'] == 'PLANNING_MATERIAL_MAPPING_REQUIRED' and not state.get('pending')
        assert tree['proposal']['question_trees'] == proposal['question_trees']
        assert tree['source_mapping']['blocked_evidence_ids'] == ['N01']
        news, = tree['blocking']
        assert news['mandatory'] and news['status'] == 'UNMAPPED'
        assert {use['leaf_id'] for use in news['uses']} == ({'q2'} if independent else {'q1', 'q2'})
        assert not tree.get('analysis_leaf_adoption') and not state.get('publication')
        pipe = ResearchPipeline.open(directory)
        store = pipe.session.store
        def roles():
            return [json.loads(f.read_bytes())['identity']['role'] for f in (directory / 'requests').glob('*.json')]
        assert roles() == ['PLANNER'] and set(store.work_ids()) == {'planner-goal-1'}
        if not independent:
            assert not store.material_acquisitions() and store.material_usage()['attempts'] == 0
            return
        rows = tree['reviewed_execution']
        amount, = [r for r in rows if r['trace']['evidence_id'] == 'D01']
        background, = [r for r in rows if r['need']['kind'] == 'BACKGROUND']
        missing, = background['actual_reads']
        assert rankings == ['主营业务 主要产品'] and missing['status'] == 'NO_HIT' and not missing['refs']
        assert not background.get('selected_material') and amount['adopted_amount'] is None
        receipt, = amount['actual_reads']
        ref, = receipt['refs']
        assert receipt['status'] == 'FOUND'
        assert amount['selected_material'] == {'source': 'LOCAL', 'action_id': receipt['action_id'], 'refs': [ref]}
        proof = receipt['source_verification']
        assert (proof['value'], proof['unit']) == ('728953050.46', 'CNY_YUAN')
        assert ref == {'kind': 'EVIDENCE', 'record_id': proof['excerpt_id'], 'version': 1}
        source = store.current(ref['record_id']).model_dump(mode='json')
        assert source['ref'] == ref and source['lifecycle'] == 'CURRENT'
        locator, = source['payload']['locators']
        assert proof['locator'] == locator
        row = proof['row']
        assert (row['document_id'], row['pdf_page'], row['line_start'], row['line_end']) == (DOC, 130, 43, 43)
        assert row['text'] == locator['text'].splitlines()[43 - locator['line_start']]
        assert '728,953,050.46' in row['text']
        assert 'N01' not in {r['trace']['evidence_id'] for r in rows}
        acquisitions = store.material_acquisitions()
        actual, = [a['result'] for a in acquisitions.values() if a['result']['action_id'] == receipt['action_id']]
        assert actual['refs'] == [ref] and actual['source_verification']['locator'] == locator
        assert 'row' not in actual['source_verification']
        usage = store.material_usage()
        assert usage['attempts'] == 2 and usage['bytes'] > 0
        def unexpected_read(*args, **kwargs):
            pytest.fail('Reopen attempted a new material read')
        monkeypatch.setattr(MaterialExecutor, '_read', unexpected_read)
        assert ResearchPipeline.open(directory).advance()['status'] == state['status']
        assert api(path) == view
        assert store.material_usage() == usage and store.material_acquisitions() == acquisitions
        assert roles() == ['PLANNER']
