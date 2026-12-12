"""Manage new workbench jobs and execute the existing deterministic demo steps."""
import re
from datetime import datetime, timezone
from threading import Lock, Thread
from uuid import uuid4

from finresearch.interface import ResearchPipeline
from finresearch.contracts.metrics import stable_sha256
from finresearch.interface.http import run_path
from finresearch.storage.local_paths import io_path
from finresearch.storage.research_store_v2 import encoded
from finresearch.storage.session_store import task_lock
from examples.context_pipeline.offline_demo import HERE, fixture_response

from .archive import NODES, read
from .progress import ObservedMaterialExecutor, Progress

JOB_NAME = re.compile(r'workbench-[a-f0-9]{32}')


class Jobs:
    def __init__(self, root, *, subscription_enabled=False):
        self.root = io_path(root)
        self.registry = self.root / 'storage/workbench_submissions'
        self.guard = Lock()
        self.subscription_enabled = subscription_enabled
        self.worker = None
        self.running = None
        self.events = {}

    def stored(self, name):
        if not JOB_NAME.fullmatch(name):
            return None
        record = self.registry / (name + '.json')
        return read(record) if record.is_file() else None

    def _save(self, job, phase):
        update = job | {'phase': phase}
        name = job['id']
        pending = self.registry / (name + '.' + uuid4().hex + '.tmp')
        pending.write_text(encoded(update), encoding='utf-8')
        pending.replace(self.registry / (name + '.json'))

    def snapshot(self, name):
        job = self.stored(name)
        if not job:
            return None
        phase = job['phase']
        if phase == 'RUNNING' and self.running != name:
            phase = 'INTERRUPTED'
        return {'phase': phase, 'mode': job['mode'], 'cancelRequested': self.cancel_path(name).is_file()}

    def create(self, body):
        settings = None
        if body.get('mode') == 'subscription':
            if not self.subscription_enabled:
                raise ValueError('SUBSCRIPTION_NOT_ENABLED')
            if set(body) != {'submissionId', 'mode', 'authorized', 'model', 'reasoningEffort'} or body.get('authorized') is not True:
                raise ValueError('FRESH_SUBSCRIPTION_AUTHORIZATION_REQUIRED')
            from .subscription import subscription_settings
            settings = subscription_settings()
            if any(body[key] != settings[key] for key in ('model', 'reasoningEffort')):
                raise ValueError('SUBSCRIPTION_PRESET_CHANGED')
        elif set(body) != {'submissionId', 'mode'} or body.get('mode') not in ('offline', 'offline-supplement'):
            raise ValueError('INVALID_RESEARCH_SELECTION')
        if not isinstance(body['submissionId'], str) or not re.fullmatch('[a-f0-9]{32}', body['submissionId']):
            raise ValueError('INVALID_SUBMISSION_ID')
        name = 'workbench-' + body['submissionId']
        self.registry.mkdir(parents=True, exist_ok=True)
        with self.guard, task_lock(self.registry / 'submission.lock'):
            existing = self.stored(name)
            if existing:
                if existing['mode'] != body['mode'] or (settings and any(
                    existing['grant'].get(key) != settings[key] for key in ('model', 'reasoningEffort')
                )):
                    raise ValueError('SUBMISSION_ID_ALREADY_USED')
                return name
            if self.worker and self.worker.is_alive():
                raise ValueError('WORKBENCH_BUSY')
            if run_path(self.root, name).exists():
                raise ValueError('RUN_NAME_ALREADY_USED')
            job = {'id': name, 'mode': body['mode']}
            if settings:
                from .subscription import preset
                design = preset(self.root)
                standards = read(HERE / 'naura_core_requirements.json')
                job['grant'] = {'acceptedAt': datetime.now(timezone.utc).isoformat(),
                                **settings,
                                'scope': design['request']['explicit_scope'],
                                'presetSha256': stable_sha256(design), 'standardsSha256': stable_sha256(standards)}
            self._save(job, 'RUNNING')
            self.events[name] = Progress()
            if len(self.events) > 4:
                del self.events[next(iter(self.events))]
            self.running = name
            self.worker = Thread(target=self._run, args=(job,), daemon=True)
            self.worker.start()
        return name

    def cancel_path(self, name):
        return self.registry / (name + '.cancel')

    def cancel(self, name):
        with self.guard:
            job = self.stored(name)
            if not job:
                raise FileNotFoundError(name)
            if job['phase'] != 'RUNNING' or self.running != name:
                raise ValueError('NO_ACTIVE_WORKBENCH_JOB')
            self.cancel_path(name).touch(exist_ok=True)
        return self.snapshot(name)

    def recover(self, name):
        from .subscription import recover_saved_receipt
        with self.guard, task_lock(self.registry / 'submission.lock'):
            job = self.stored(name)
            if not job:
                raise FileNotFoundError(name)
            if job['mode'] != 'subscription' or job['phase'] not in {'RUNNING', 'WORKER_ERROR'} or self.running == name:
                raise ValueError('NO_INTERRUPTED_SUBSCRIPTION_JOB')
            result = recover_saved_receipt(self.root, name)
            self._save(job, result)
        return self.snapshot(name)

    def offline(self, job, progress):
        name = job['id']
        request = read(HERE / 'request.json') | {'request_id': name}
        envelope = read(HERE / 'offline_envelope.json')
        declarations = read(HERE / 'naura_requirements.json')
        pipeline = ResearchPipeline.create(self.root, run_path(self.root, name), request, envelope)
        pipeline.engine.executor = ObservedMaterialExecutor(pipeline.engine.executor, progress)
        for _ in range(envelope['limits']['maximum_total_model_calls'] + 3):
            if self.cancel_path(name).is_file():
                return pipeline.cancel()['status']
            state = pipeline.advance()
            if self.cancel_path(name).is_file() and state['status'] != 'PUBLISHED':
                return pipeline.cancel()['status']
            if state['status'] == 'EVIDENCE_REQUIREMENTS_REQUIRED':
                pipeline.register_requirements('002371.SZ', declarations)
                titles = {item['item_id']: item['question'] for item in state.get('spec', {}).get('answer_items', ())}
                progress.freeze(declarations, titles, '002371.SZ')
            elif state['status'] == 'AWAITING_RESPONSE':
                pending = state['pending']
                reply = fixture_response(pipeline, request, pending, incremental=job['mode'] == 'offline-supplement')
                pipeline.submit(pending['request_id'], encoded(reply))
            else:
                return state['status']
        raise RuntimeError('OFFLINE_DEMO_BOUND_EXCEEDED')

    def _run(self, job):
        progress = self.events[job['id']]
        try:
            if job['mode'] == 'subscription':
                from .subscription import run_subscription
                result = run_subscription(self.root, job, lambda: self.cancel_path(job['id']).is_file(), progress=progress)
            else:
                result = self.offline(job, progress)
        except Exception as error:
            print(f"{job['id']} 调度停止（{type(error).__name__}）", flush=True)
            result = 'WORKER_ERROR'
        finally:
            with self.guard:
                self._save(job, result)
                self.running = None
                progress.finish()

    def initializing_view(self, name, job):
        subscription = job['mode'] == 'subscription'
        question = (read(HERE / 'original_seven_case.json')['request'] if subscription else read(HERE / 'request.json'))['question']
        return {'title': name, 'question': question, 'origin': '订阅研究任务' if subscription else '离线工程任务',
                'status': '正在初始化' if job['phase'] == 'RUNNING' else '未完成初始化',
                'statusCode': job['phase'], 'failed': None, 'active': 'plan',
                'node': {node: [] for node in NODES}, 'path': [], 'rounds': 0, 'tokens': None, 'job': job}
