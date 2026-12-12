"""Explicit deterministic engineering demo over real sources, not an AI article."""
import importlib.util
import json
from pathlib import Path

from finresearch.interface import ResearchPipeline
from finresearch.storage.research_store_v2 import encoded

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location('pipeline_engineering_fixtures', HERE / 'replay_fixtures.py')
fixtures = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fixtures)


def proposal(request):
    titles = ('营业收入与经营活动现金流是否匹配', '现金流变动说明', '采购付款', '合同负债与客户预付款',
              '应付账款账龄附注', '预付款项附注', '审计报告收入确认关键事项')
    queries = ('经营活动现金流量净额 变动 原因',) * 3 + ('合同负债 客户预付款', '应付账款 账龄 一年以上',
              '预付款项 账龄', '审计报告 收入确认 关键审计事项')
    items, needs = [], []
    for i, (title, query) in enumerate(zip(titles, queries)):
        start = request['question'].index(title)
        items.append({'item_id': f'i{i}', 'parent_requirement_id': 'r1',
            'company_ids': request['explicit_scope']['companies'], 'question': title, 'origin': 'EXPLICIT_USER_REQUEST',
            'question_spans': [{'start': start, 'end': start + len(title), 'text': title}],
            'answer_expectations': ['具体发现、来源、实际采用与限定；工程演示不认证语义']})
        for company in request['explicit_scope']['companies']:
            needs.append({'local_id': f'n{i}-' + company.replace('.', '-'), 'company_id': company,
                'kind': 'TEXT_EVIDENCE', 'fiscal_year': 2024, 'query': query, 'purpose': '核对' + title,
                'answer_requirement_ids': ['r1'], 'answer_item_ids': [f'i{i}'],
                'completion_condition': '取得原文并交给模型，仍须实际采用', 'priority_reason': '原问题顺序',
                'origin': 'BASE_PREPARATION' if i == 0 else 'PLANNED_PREPARATION', 'mandatory': True})
    return {'input_goal_version': 1, 'contract_revision': 'unified_quality_1',
            'scope': request['explicit_scope'], 'goal': '逐问项核查收入现金流关系及附注，不认证独立因果',
            'answer_requirements': [{'requirement_id': 'r1', 'kind': 'CASH_MATCHING', 'description': '收入与经营现金流匹配'}],
            'answer_items': items, 'needs': needs}


def fixture_response(pipeline, request, pending, *, incremental=False):
    identity = pending['identity']
    if identity['role'] == 'PLANNER':
        return proposal(request)
    if identity['role'] == 'ANALYSIS':
        prepared = pipeline.assembler.load(identity['work_item_id'])
        previous = pipeline.session.store.latest_quality_commit(identity['company_id'])
        if previous is None:
            return fixtures.first_wire(prepared, supplement=incremental)
        return fixtures.recheck_wire(prepared, previous=previous)
    return fixtures.synthetic_wire(pipeline.author.load())


def run(root, directory, *, incremental=False):
    request = json.loads((HERE / 'request.json').read_text(encoding='utf-8'))
    envelope = json.loads((HERE / 'offline_envelope.json').read_text(encoding='utf-8'))
    declarations = json.loads((HERE / 'naura_requirements.json').read_text(encoding='utf-8'))
    pipeline = ResearchPipeline.create(root, directory, request, envelope)
    trace = []
    for _ in range(envelope['limits']['maximum_total_model_calls'] + 3):
        state = pipeline.advance()
        trace.append({'status': state['status'], 'role': state.get('pending', {}).get('identity', {}).get('role')})
        if state['status'] == 'EVIDENCE_REQUIREMENTS_REQUIRED':
            pipeline.register_requirements('002371.SZ', declarations)
        elif state['status'] == 'AWAITING_RESPONSE':
            pending = state['pending']
            response = fixture_response(pipeline, request, pending, incremental=incremental)
            pipeline.submit(pending['request_id'], encoded(response))
        else:
            return {'scope': 'SYNTHETIC_ENGINEERING_DEMO_NOT_AI_RESEARCH_QUALITY', 'trace': trace,
                    'result': state, 'run_directory': str(directory)}
        # Exercise reopening from the actual durable interface, not in-memory
        # fixture state. Missing responses never become a billed/unknown call.
        pipeline = ResearchPipeline.open(directory)
    raise RuntimeError('Engineering demo exceeded its explicit finite driver bound')
