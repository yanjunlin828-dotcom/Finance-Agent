"""Bounded, read-only workbench previews of complete model output items."""
from copy import deepcopy
import json
import re
from threading import Condition
from time import time

from finresearch.workflow.orchestration.material_executor import MaterialExecutor

from .archive import CALC_LABELS, display_calculation, result_item

STREAM_FIELDS = {
    'PLANNER': ('plan', 'answer_items', 'item_id'),
    'ANALYSIS': ('analysis', 'items', 'item_id'),
    'WRITER': ('writer', 'paragraphs', 'paragraph_id'),
}


class CompletedObjects:
    """Recognize objects in one top-level JSON array without reparsing prefixes."""

    def __init__(self, field):
        self.field = field
        self.stack = []
        self.key = None
        self.key_chars = None
        self.awaiting_key = False
        self.quoted = self.escaped = self.in_array = False
        self.object_chars = None
        self.bytes_left = 1_000_000

    def feed(self, text):
        self.bytes_left -= len(text.encode())
        if self.bytes_left < 0:
            return
        for char in text:
            if self.object_chars is not None:
                self.object_chars.append(char)
            if self.quoted:
                if self.key_chars is not None:
                    self.key_chars.append(char)
                if self.escaped:
                    self.escaped = False
                elif char == '\\':
                    self.escaped = True
                elif char == '"':
                    self.quoted = False
                    if self.key_chars is not None:
                        self.key = json.loads(''.join(self.key_chars))
                        self.key_chars = None
                        self.awaiting_key = False
                continue
            depth = len(self.stack)
            if char == '"':
                self.quoted = True
                if depth == 1 and self.awaiting_key:
                    self.key_chars = ['"']
            elif char in '{[':
                if depth == 0:
                    if char != '{':
                        raise ValueError('Preview expects a JSON object')
                    self.awaiting_key = True
                elif depth == 1 and char == '[' and self.key == self.field:
                    self.in_array = True
                elif depth == 2 and self.in_array and char == '{':
                    self.object_chars = ['{']
                self.stack.append(char)
                if len(self.stack) > 128:
                    raise ValueError('Preview JSON too deeply nested')
            elif char in '}]':
                if not self.stack or '{}[]'.index(char) != '{}[]'.index(self.stack.pop()) + 1:
                    raise ValueError('Preview JSON unmatched delimiter')
                if depth == 3 and self.object_chars is not None:
                    raw = ''.join(self.object_chars)
                    self.object_chars = None
                    yield json.loads(raw)
                elif depth == 2:
                    self.in_array = False
            elif char == ',' and depth == 1:
                self.key = None
                self.awaiting_key = True
            elif depth == 0 and not char.isspace():
                raise ValueError('Preview expects JSON')


class Progress:
    """One shallow snapshot per stage. The durable run remains authoritative."""

    def __init__(self):
        self.changed = Condition()
        self.seq = 0
        self.finished = False
        self.stages = {}
        self.current = None

    def _update(self):
        self.seq += 1
        self.changed.notify_all()

    def snapshot(self, previous=None, timeout=12):
        with self.changed:
            if self.seq == previous and not self.finished:
                self.changed.wait_for(lambda: self.seq != previous or self.finished, timeout)
            return {'seq': self.seq, 'finished': self.finished, 'currentStage': self.current, 'stages': {
                stage: {**data, 'items': deepcopy(list(data['items'].values()))}
                for stage, data in self.stages.items()
            }}

    def _stage(self, stage, work_item=None):
        data = self.stages.get(stage)
        if data is None or (work_item is not None and data['workItem'] != work_item):
            data = {'workItem': work_item, 'status': 'waiting', 'startedAt': None,
                    'items': {}, 'discard': False}
            self.stages[stage] = data
        return data

    def add(self, stage, item, *, focus=False):
        with self.changed:
            data = self._stage(stage)
            prior = data['items'].get(item['id'])
            if (prior is not None or len(data['items']) < 192) and prior != item:
                data['items'][item['id']] = item
                if focus:
                    self.current = stage
                self._update()

    def freeze(self, declarations, titles, company):
        for requirement in declarations:
            item_id = requirement['item_id']
            facets = requirement['facets']
            self.add('freeze', result_item(f'{company}/{item_id}', titles.get(item_id, item_id),
                                           f'{len(facets)} 项证据要求已冻结'), focus=True)

    def model(self, pending, titles):
        stage, field, id_key = STREAM_FIELDS[pending['identity']['role']]
        work_item = pending['identity']['work_item_id']
        with self.changed:
            data = self._stage(stage, work_item)
            self.current = stage
            data['status'] = 'waiting'
            data['startedAt'] = int(time()*1000)
            self._update()
        parser = CompletedObjects(field)

        def observe(kind, text, visible):
            nonlocal parser
            with self.changed:
                stage_data = self._stage(stage, work_item)
                state = 'checking' if kind == 'response.completed' else 'receiving'
                if stage_data['status'] != state:
                    stage_data['status'] = state
                    self._update()
            if parser is None or text is None:
                return
            try:
                for obj in parser.feed(text):
                    key = obj.get(id_key)
                    if not isinstance(key, str) or not key or len(key)>160:
                        continue
                    title, summary = {
                        'plan': (obj.get('question'), '研究问项'),
                        'analysis': (titles.get(key, key), obj.get('explanation')),
                        'writer': (obj.get('optional_heading') or f'第 {len(stage_data["items"])+1} 段', obj.get('text')),
                    }[stage]
                    if not isinstance(title, str) or not isinstance(summary, str):
                        continue
                    if visible(key + title + summary):
                        if stage == 'writer':
                            summary = re.sub(r'\{\{[^{}]*\}\}', '', summary).strip()
                        self.add(stage, result_item(key, title[:260], summary[:6000], status='pending'))
            except (ValueError, TypeError, AttributeError, RecursionError):
                parser = None

        def resolved(state, ledger):
            if ledger.get('stop') and state not in {'PUBLISHED', 'MODEL_OUTPUT_INVALID', 'INVALID'}:
                outcome = 'interrupted'
            elif state in {'MODEL_OUTPUT_INVALID', 'INVALID', 'REJECTED'}:
                outcome = 'blocked'
            elif stage == 'plan' and state in {'PARENT_TEMPLATE_REVIEW_REQUIRED', 'WAITING_INPUT'}:
                return
            else:
                outcome = 'ready'
            self.resolve(stage, outcome)

        return observe, resolved

    def resolve(self, stage, outcome):
        with self.changed:
            data = self._stage(stage)
            data['discard'] = outcome == 'ready'
            data['status'] = outcome
            if outcome in {'blocked', 'interrupted'}:
                data['items'] = {key: row | {'status': outcome} for key, row in data['items'].items()}
            self._update()

    def finish(self):
        with self.changed:
            for data in self.stages.values():
                if not data['discard'] and data['status'] not in {'blocked', 'interrupted'}:
                    data['items'] = {key: row | {'status': 'interrupted'} if row['status']=='pending' else row
                                     for key, row in data['items'].items()}
            self.finished = True
            self.current = None
            self._update()


class ObservedMaterialExecutor(MaterialExecutor):
    """Use existing verified-record hooks for transient display only."""

    def __init__(self, executor, progress):
        super().__init__(executor.session, executor.sources)
        self.progress = progress

    def execute(self, plan, *, phase='INITIAL', after_register=None, **options):
        stage = 'loop' if phase == 'INCREMENTAL' and options.get('round', 0) > 0 else 'material'

        def registered(ref):
            if after_register is not None:
                after_register(ref)
            try:
                record = self.session.store.current(ref.record_id).model_dump(mode='json')
                payload = record['payload']
                calculation = payload.get('calculation')
                if calculation:
                    slot = payload.get('slot', calculation['formula_id'])
                    item = result_item(ref.record_id, CALC_LABELS.get(slot, slot), display_calculation(calculation))
                else:
                    kind = {'EVIDENCE': '已登记来源片段', 'OBSERVATION': '已登记数据', 'COMPARISON': '已登记比较'}.get(ref.kind)
                    if kind is None:
                        return
                    if ref.kind == 'EVIDENCE' and payload.get('locators'):
                        source = payload['locators'][0]
                        name = f"PDF 第 {source['pdf_page']} 页 · 第 {source['line_start']}–{source['line_end']} 行"
                    else:
                        observation = payload.get('observation') or {}
                        name = payload.get('title') or observation.get('metric_id') or payload.get('fiscal_year') or ref.record_id
                    item = result_item(ref.record_id, f'{kind} · {name}')
                self.progress.add(stage, item, focus=True)
            except Exception:
                pass  # Display failures cannot alter material registration.

        bundle = super().execute(plan, phase=phase, after_register=registered, **options)
        self.progress.resolve(stage, 'ready')
        return bundle
