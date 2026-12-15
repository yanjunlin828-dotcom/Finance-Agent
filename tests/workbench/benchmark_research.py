"""Offline single-process pair. Run this file in three fresh processes for the medians.

Measures full reads by Path.read_bytes/read_text and the input-lock hasher.
Repeated bytes refer to the same path and content within one new task. Excludes
partial reads, database pages and OS caches. Stage durations can overlap.
Use --siblings separately to compare independent, already received leaf replies.
"""
import hashlib
import json
import socket
import sys
from collections import Counter
from functools import wraps
from pathlib import Path
from threading import Lock
from time import perf_counter

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / 'src'), str(ROOT)]
import test_research_continuity as case
from finresearch.workflow.analysis.unified_analysis import UnifiedAnalysis
from finresearch.workflow.orchestration import session_executor
from finresearch.workflow.orchestration.material_executor import MaterialExecutor
from finresearch.workflow.writing import context_writer
from workbench.research import unpack_user


def offline(*args, **kwargs):
    raise RuntimeError('This benchmark cannot use a network')


def run(label):
    times, reads, calls = Counter(), Counter(), Counter()
    lock = Lock()
    versions = set()
    material_ids = set()
    stages = []
    started = perf_counter()

    def record(path, digest, length):
        key = (path, digest)
        with lock:
            reads['full_reads'] += 1
            reads['bytes'] += length
            if key in versions:
                reads['repeat_bytes'] += length
            versions.add(key)

    def time_method(owner, attr, key):
        original = getattr(owner, attr)
        @wraps(original)
        def timed(*args, **kwargs):
            start = perf_counter()
            try:
                return original(*args, **kwargs)
            finally:
                times[key] += perf_counter() - start
                if attr == 'run':
                    stages.append([args[1].identity.work_item_id, round(perf_counter() - start, 4)])
        patch.setattr(owner, attr, timed)

    def measure_path(attr):
        original = getattr(Path, attr)
        def measured(path, *args, **kwargs):
            value = original(path, *args, **kwargs)
            raw = value.encode() if isinstance(value, str) else value
            record(path, hashlib.sha256(raw).digest(), len(raw))
            return value
        patch.setattr(Path, attr, measured)

    hasher = session_executor.file_sha256
    def measured_hash(path):
        digest = hasher(path)
        record(path, bytes.fromhex(digest), path.stat().st_size)
        return digest

    def statement(params):
        calls['source_fetches'] += 1
        return case.statement(params)

    def complete(pipe, state):
        pending = state['pending']
        payload = unpack_user(json.loads(pending['messages'][1]['content']))['projection']
        assert payload['node']['node_id'] == 'leaf-income'
        for row in state['planning_tree']['reviewed_execution']:
            material_ids.update(x['action_id'] for x in row['actual_reads'])
        response = dict(leaf_id='leaf-income', status='ANSWERED', conclusion='已核对当期合并营业收入。',
                        evidence_ids=['income'], limitation='仅限合并口径。')
        pipe.submit(pending['request_id'], json.dumps(response, ensure_ascii=False))
        state = pipe.advance()
        assert state['pending']['identity']['role'] == 'WRITER'
        article = case.submit_amount_article(pipe, state, '经营现金流和主营业务资料不足，暂时无法核实。')
        elapsed = perf_counter() - started
        io = dict(reads)
        for path in (pipe.directory / 'requests').glob('*.json'):
            calls[json.loads(path.read_bytes())['identity']['role']] += 1
        assert calls == {'PLANNER': 1, 'ANALYSIS': 1, 'WRITER': 1, 'source_fetches': 1}
        assert len(material_ids) == 5
        assert article['final_state.json']['overall_status'] == 'PARTIAL'
        field, = article['citation_map.json']['targets']
        assert field['statement']['company_id'] == case.COMPANY
        assert field['statement']['json_pointer'] == '/data/0/OPERATE_INCOME'
        # The immutable published report is now available. No new model or material actions.
        warm = perf_counter()
        saved = pipe.read_archive(ROOT, pipe.directory)['publication']['outputs']
        hit = perf_counter() - warm
        assert saved['report.md'] == article['report.md']
        return dict(label=label, elapsed_s=round(elapsed, 4), archive_hit_s=round(hit, 4),
                    stages_s={k: round(v, 4) for k, v in times.items()}, nodes_s=stages,
                    material_actions=len(material_ids), calls=dict(calls), io=io,
                    provider_wait_s=0, report_sha256=hashlib.sha256(saved['report.md'].encode()).hexdigest())

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(socket.socket, 'connect', offline)
        patch.setattr(socket, 'create_connection', offline)
        measure_path('read_bytes')
        measure_path('read_text')
        patch.setattr(session_executor, 'file_sha256', measured_hash)
        time_method(session_executor, '_verify_input_files', 'file_checks')
        time_method(MaterialExecutor, 'execute', 'materials')
        time_method(UnifiedAnalysis, 'run', 'analysis')
        time_method(context_writer, 'execution_messages', 'writer_context')
        return case.advance_plan(case.example_plan(), patch, fetch=statement, check=complete)


def sibling_check():
    """Replay registered independent leaf responses. No concurrent store access or sends."""
    from concurrent.futures import ThreadPoolExecutor
    from statistics import median
    from finresearch.workflow.analysis.context_analysis import node_adoption_artifact
    from finresearch.storage.session_store import UnsafeResume

    def compare(pipe, state):
        jobs = []
        for leaf in ('previous', 'income'):
            pending = state['pending']
            work = pending['identity']['work_item_id']
            node = unpack_user(json.loads(pending['messages'][1]['content']))['projection']['node']
            assert node['node_id'] == leaf and 'children' not in node
            reply = dict(leaf_id=leaf, status='ANSWERED', conclusion='已核对合并营业收入。',
                         evidence_ids=[leaf], limitation='仅限合并报表。')
            pipe.submit(pending['request_id'], json.dumps(reply, ensure_ascii=False))
            state = pipe.advance()
            prepared = pipe.assembler.load(work)
            jobs.append((prepared.identity, prepared.context, pipe.session.store.work(work)['receipt']))
        parent = unpack_user(json.loads(state['pending']['messages'][1]['content']))['projection']['node']
        assert parent['node_id'] == 'compare' and 'evidence' not in parent
        assert [c['observations'][0]['year'] for c in parent['children']] == [2023, 2024]
        with pytest.raises(UnsafeResume):
            node_adoption_artifact(jobs[0][0], jobs[0][1], jobs[1][2])
        expected = [node_adoption_artifact(*job) for job in jobs]
        assert all(j['node_adoption']['summary']['status'] == 'ANSWERED' for j in expected)
        times = {'serial': [], 'threads': []}
        with ThreadPoolExecutor(max_workers=2) as pool:
            for i in range(6):
                for mode in (('serial', 'threads') if i % 2 else ('threads', 'serial')):
                    start = perf_counter()
                    for _ in range(20):
                        if mode == 'threads':
                            futures = [pool.submit(node_adoption_artifact, *job) for job in reversed(jobs)]
                            actual = [f.result() for f in reversed(futures)]
                        else:
                            actual = [node_adoption_artifact(*job) for job in jobs]
                        assert actual == expected
                    times[mode].append((perf_counter() - start) * 1000 / 20)
        return {mode + '_ms_per_pair': round(median(rows), 3) for mode, rows in times.items()}

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(socket.socket, 'connect', offline)
        patch.setattr(socket, 'create_connection', offline)
        return case.advance_plan(case.comparison_plan(), patch, check=compare)


if __name__ == '__main__':
    if sys.argv[1:] == ['--siblings']:
        print(json.dumps(sibling_check()))
    else:
        for mode in ('first', 'repeat'):
            print(json.dumps(run(mode), ensure_ascii=False), flush=True)
