"""Read-only projection of durable pipeline records for the research workbench."""
import json
import re
from collections import defaultdict
from decimal import Decimal
from hashlib import sha256

from finresearch.contracts.metrics import stable_sha256
from finresearch.interface import ResearchPipeline
from finresearch.interface.http import run_path
from finresearch.storage.local_paths import io_path
from finresearch.storage.session_store import UnsafeResume
from integrations.chatgpt_subscription.ledger import Ledger
from .titles import short_title

NODES = ('plan', 'freeze', 'material', 'analysis', 'route', 'handoff', 'writer', 'publish', 'loop')
ROLES = {'PLANNER': 'plan', 'ANALYSIS': 'analysis', 'WRITER': 'writer'}
STOP_LABELS = {
    'MODEL_OUTPUT_INVALID': '校验停止', 'RESOURCE_STOPPED': '资源停止',
    'CANCELLED': '已取消', 'UNKNOWN': '发送结果未知', 'CONTEXT_INSUFFICIENT': '上下文不足',
    'PARENT_TEMPLATE_REVIEW_REQUIRED': '等待模板审阅',
    'EVIDENCE_REQUIREMENTS_REQUIRED': '等待证据标准',
    'PLANNING_MATERIAL_MAPPING_REQUIRED': '缺少必需证据来源',
    'PLANNING_LEAF_REVIEW_REQUIRED': '叶节点需复核',
    'REQUIRES_NEW_SNAPSHOT': '需要新来源快照', 'WAITING_INPUT': '等待输入',
    'REPLAN_REQUIRED': '需要重新规划', 'INVALID': '校验停止', 'REJECTED': '未通过',
    'API_REFERENCE_THRESHOLD_REACHED': '达到参考费用停止线',
    'UNKNOWN_USAGE': '用量未知，已停止', 'USER_CANCELLED': '已取消',
    'FAILED_RESPONSE': '模型调用失败',
}
SUPPLEMENT_EXAMPLE = 'test-public-demo'
CALC_LABELS = {
    'ocf_revenue_ratio_2023': '2023 年经营净现金流／收入',
    'ocf_revenue_ratio_2024': '2024 年经营净现金流／收入',
    'operating_cash_flow_net_growth': '经营净现金流同比',
    'revenue_growth': '营业收入同比',
    'revenue_difference': '营业收入增减额',
    'revenue_ocf_growth_gap_pp': '收入与经营净现金流两项增速差',
}

def result_item(key, title, summary='', *, status='done', details=()):
    return {'id': key, 'title': title, 'summary': summary, 'status': status, 'details': list(details)}


def display_calculation(calculation):
    number, unit = calculation.get('value'), calculation.get('output_unit')
    if number is None:
        return calculation['status']
    if unit == 'RATIO':
        return f'{Decimal(number) * 100:.2f}%'
    if unit == 'CNY_YUAN':
        return f'{Decimal(number):,.2f} 元'
    if unit == 'PERCENTAGE_POINT':
        return f'{Decimal(number):.2f} 个百分点'
    return f'{number} {unit or ""}'.rstrip()


def read(path):
    return json.loads(path.read_bytes())


def within(parent, path):
    return path.is_relative_to(parent) and path.resolve().is_relative_to(parent.resolve())


def records(folder):
    return [(path, read(path)) for path in sorted(folder.glob('*.json')) if within(folder, path)]


def matches(folder, predicate):
    return next(((path, value) for path, value in records(folder) if predicate(value)), (None, {}))


def run_directory(root, name):
    directory = run_path(root, name)
    if not within(directory.parent, directory) or not directory.is_dir():
        raise FileNotFoundError(name)
    return directory


def saved_state(directory):
    pointer = directory / 'state.json'
    if not pointer.is_file():
        return {'status': 'CREATED'}
    key = read(pointer)['sha256']
    if not re.fullmatch('[0-9a-f]{64}', key):
        raise ValueError('INVALID_STATE_POINTER')
    value = read(directory / 'states' / (key + '.json'))
    if stable_sha256(value) != key:
        raise ValueError('INVALID_STATE_DIGEST')
    return value


def run_title(name, question=None):
    if name.startswith('research-') and isinstance(question, str) and question.strip():
        return question.strip()
    if name == SUPPLEMENT_EXAMPLE:
        return '离线补查样例'
    numbered = re.fullmatch(r'sevenq_subscription_live_(\d{4})(\d{2})(\d{2})_(\d+)', name)
    if numbered:
        year, month, day, number = numbered.groups()
        return f'Run {int(number)} · {year}-{month}-{day}'
    if name.startswith('workbench-'):
        return '工作台 · ' + name.removeprefix('workbench-')[:8]
    return name


def list_runs(root):
    parent = io_path(root) / 'storage/pipeline_runs'
    if not parent.is_dir():
        return []
    entries = []
    for directory in parent.iterdir():
        name = directory.name
        if name.startswith('test-') and name != SUPPLEMENT_EXAMPLE:
            continue
        if not re.fullmatch('[A-Za-z0-9][A-Za-z0-9_-]{0,99}', name) or not within(parent, directory):
            continue
        config = directory / 'pipeline.json'
        if config.is_file():
            question = None
            if re.fullmatch(r'research-[a-f0-9]{32}', name) and within(directory, config):
                try:
                    question = read(config)['request']['question']
                except (OSError, ValueError, KeyError, TypeError):
                    pass  # A damaged run can still be selected to inspect its read error.
            binding = directory / 'subscription' / 'binding.json'
            try:
                if binding.is_file() and read(binding)['policy']['execution_mode'] == 'SUBSCRIPTION_FIXTURE':
                    continue
                created = config.stat().st_mtime
            except (OSError, ValueError, KeyError, TypeError):
                created = 0
            title = short_title(question) if isinstance(question, str) and question.strip() else run_title(name)
            entries.append({'id': name, 'title': title, 'created': created, 'question': question})
    return sorted(entries, key=lambda row: (row['id'] != SUPPLEMENT_EXAMPLE, row['id']), reverse=True)


class RunView:
    def __init__(self, root, name):
        self.root = root
        self.name = name
        self.directory = run_directory(root, name)
        self.research = self.directory / 'research'
        self.config = read(self.directory / 'pipeline.json')
        if read(self.directory / 'pipeline_identity.json') != {'sha256': stable_sha256(self.config)}:
            raise ValueError('INVALID_RUN_IDENTITY')
        self.state = saved_state(self.directory)
        self.nodes = {node: [] for node in NODES}
        self.path = []
        self.artifacts = {}
        self.failed_node = None
        self.active_node = None
        self.result = self.optional('research/research_result.json')
        self.requests = records(self.directory / 'requests')
        self.by_role = defaultdict(list)
        for request_path, request in self.requests:
            self.by_role[request.get('identity', {}).get('role')].append((request_path, request))
        provider = self.directory / 'subscription/binding.json'
        self.binding = read(provider) if provider.is_file() else {}
        self.subscription = Ledger(provider.parent, self.binding).snapshot() if self.binding else {}
        stop = self.subscription.get('stop')
        self.status = self.state['status'] if stop == 'PLANNING_EVALUATION_COMPLETE' else (stop or self.state['status'])
        if self.status != 'USER_CANCELLED' and any(row['state'] == 'UNKNOWN'
                                                 for row in self.subscription.get('calls_by_state', ())):
            self.status = 'UNKNOWN'

    def optional(self, relative):
        path = self.directory / relative
        return read(path) if path.is_file() and within(self.directory, path) else {}

    def link(self, label, path):
        if path is None or not path.is_file() or not within(self.directory, path):
            return None
        key = sha256(path.relative_to(self.directory).as_posix().encode()).hexdigest()
        self.artifacts[key] = path
        return [label, f'/api/runs/{self.name}/artifacts/{key}']

    def add(self, node, label, summary, rows=(), links=(), *, items=(), work_item=None, tree_plan=None):
        self.nodes[node].append({'label': label, 'summary': summary, 'rows': list(rows),
                                 'links': [link for link in links if link], 'items': list(items),
                                 'workItem': work_item, **({'treePlan': tree_plan} if tree_plan is not None else {})})
        self.path.append(node)

    def response(self, request):
        request_id = request['request_id']
        if not re.fullmatch('[A-Za-z0-9_-]+', request_id):
            return None
        return self.link('查看原始回复', self.directory / 'responses' / (request_id + '.json'))

    def planning(self, projections):
        query = self.config['request']['question']
        planning_checks = records(self.research / 'planner_validation')
        if not (planning_checks or self.by_role['PLANNER'] or self.result):
            return
        projected_spec = projections[0][1]['canonical_packet'].get('spec') if projections else None
        spec = self.result.get('spec') or self.state.get('spec') or self.state.get('candidate_spec') or projected_spec or {}
        planning = self.state.get('planning') or {}
        proposal = planning.get('proposal') or {}
        tree_plan = self.state.get('planning_tree')
        original = tree_plan['proposal'] if tree_plan is not None else {}
        items = original.get('answer_items') or spec.get('answer_items') or proposal.get('answer_items') or []
        rows = [(f'问项 {i}', row['question']) for i, row in enumerate(items, 1)]
        if self.state['status'] == 'PARENT_TEMPLATE_REVIEW_REQUIRED':
            rows.append(('审阅状态', '请核对本次规划问项与预设标准。标准缺失的任务停在证据要求阶段。'))
        if tree_plan is not None:
            rows.extend(('未取得的必需证据', gap['evidence_id'] + ' · ' + gap['reason'])
                        for gap in tree_plan['blocking'])
            rows.extend(('叶节点需复核', finding['leaf_id'] + ' · ' + finding['detail'])
                        for finding in tree_plan.get('semantic_findings', ()))
        for path, record in planning_checks:
            rows.extend(('拦截原因', error) for error in record.get('errors', ()))
        status = 'pending' if self.state['status'] in {'PARENT_TEMPLATE_REVIEW_REQUIRED', 'WAITING_INPUT'} else 'done'
        blocked_items = {use['answer_item_id'] for gap in (tree_plan or {}).get('blocking', ()) for use in gap['uses']}
        blocked_items.update(finding['answer_item_id'] for finding in (tree_plan or {}).get('semantic_findings', ()))
        cards = [result_item(item['item_id'], item['question'], f'研究问项 {i}',
                             status='blocked' if item['item_id'] in blocked_items else status,
                             details=[('预期回答', text) for text in item.get('answer_expectations', ())])
                 for i, item in enumerate(items, 1)]
        cards.extend(result_item(f'plan-error-{i}', '规划校验拦截', error, status='blocked')
                     for i, (key, error) in enumerate(rows) if key == '拦截原因')
        self.add('plan', '研究问题与规划', query, rows,
                 (self.link('查看规划校验', path) for path, _ in planning_checks), items=cards, tree_plan=tree_plan)
        if any(label == '拦截原因' for label, _ in rows):
            self.failed_node = 'plan'

    def frozen_requirements(self, projections):
        frozen = [(path, value) for path, value in records(self.research / 'context_requirements')
                  if value.get('company_id') and value.get('compiled')]
        if not (frozen or projections):
            if self.state['status'] in {'PARENT_TEMPLATE_REVIEW_REQUIRED', 'EVIDENCE_REQUIREMENTS_REQUIRED'}:
                spec = self.state.get('candidate_spec') or self.state.get('spec') or {}
                rows = [(f"问项 {i}", item['question']) for i, item in enumerate(spec.get('answer_items', ()), 1)]
                notice = ('以下是实际规划问项。工作台仅能登记已审阅且逐项匹配的标准；'
                          '请核对问项与期间，必要时提交独立审阅。')
                self.add('freeze', STOP_LABELS[self.state['status']], notice, rows)
            return
        spec = self.result.get('spec') or (projections[0][1]['canonical_packet'].get('spec') if projections else None) or {}
        items = spec.get('answer_items', ())
        questions = {item['item_id']: item['question'] for item in items}
        rows, cards = [], []
        for _, value in frozen:
            for declaration in value.get('reference_artifact', {}).get('declarations', ()):
                facets = declaration.get('facets', ())
                titles = [str(facet.get('label') or facet.get('facet_id') or '') for facet in facets]
                item_id = declaration['item_id']
                rows.append((questions.get(item_id, item_id), ' · '.join(t for t in titles if t) or f'{len(facets)} 项证据要求'))
                details = []
                for facet in facets:
                    windows = [f"{source['document_id']} · PDF 第 {source['pdf_page']} 页，第 {source['line_start']}–{source['line_end']} 行"
                               for group in facet.get('alternatives', ()) for source in group]
                    description = facet.get('description') or facet['facet_id']
                    details.append((description, '\n'.join(windows)))
                cards.append(result_item(f"{value['company_id']}/{item_id}", questions.get(item_id, item_id),
                                         f'{len(facets)} 项证据要求', details=details))
        self.add('freeze', '冻结证据要求', '按本任务登记的问项、来源范围和判定标准取材。', rows,
                 (self.link('查看冻结标准', path) for path, _ in frozen), items=cards)

    def materials(self, path, projection):
        packet = projection['canonical_packet']
        calculations, cards = [], []
        for record in packet.get('records', ()):
            payload = record.get('payload') or {}
            calculation = payload.get('calculation')
            if not calculation:
                continue
            slot = payload.get('slot') or calculation.get('formula_id') or record['ref']['record_id']
            label = CALC_LABELS.get(slot, slot)
            value = display_calculation(calculation)
            calculations.append((label, value))
            cards.append(result_item(record['ref']['record_id'], label, value,
                                     status='done' if calculation.get('status') == 'VALID' else 'limited',
                                     details=[('计算口径', calculation['expression'])]))
        for result in (projection.get('material_bundle') or {}).get('results', ()):
            need = result.get('actual_need') or {}
            if need.get('kind') == 'CALCULATION':
                continue
            title = need.get('query') or need.get('metric_id') or need.get('purpose') or '登记材料'
            found = result['status'] == 'FOUND'
            details = [('年度', str(need['fiscal_year']))] if need.get('fiscal_year') else []
            if result.get('failure_type'):
                details.append(('读取情况', result['failure_type']))
            cards.append(result_item(result['action_id'], title, f"已登记 {len(result['refs'])} 条依据" if found else '未取得材料',
                                     status='done' if found else 'limited', details=details))
        self.add('material', '取材与计算', f"归档记录 {len(packet.get('material_results', []))} 个取材结果。", calculations,
                 [self.link('查看材料和登记计算', path)], items=cards)

    def analyses(self, projections):
        reviews = {value.get('packet_binding', {}).get('work_item_id'): (path, value)
                   for path, value in records(self.research / 'analysis_content_review')}
        checks = {value.get('work_item_id'): (path, value['report'])
                  for path, value in records(self.research / 'analysis_validation') if 'report' in value}
        calls = {call['identity']['work_item_id']: call for _, call in self.by_role['ANALYSIS']}
        trace = self.result.get('trace', ())
        rounds = {work: step for step in trace for work in step.get('analysis_work_ids', ())}
        previous_round = 0
        for projection_path, projection in projections:
            work = projection.get('work_item_id')
            if work not in calls and work not in checks and work not in reviews:
                continue
            step = rounds.get(work, {})
            round_number = step.get('round', 0)
            if round_number > previous_round:
                self.add('route', '检查证据缺口', '运行记录显示流程进入补查。')
                self.add('loop', f'补查第 {round_number} 轮', '增量材料回到分析节点复核。',
                         [('复核任务', value) for value in step.get('analysis_work_ids', ())],
                         [self.link('查看补查与复核记录', self.research / 'research_result.json')])
                previous_round = round_number
            review_path, review = reviews.get(work, (None, {}))
            check_path, check = checks.get(work, (None, {}))
            items = {item['item_id']: item['question'] for item in review.get('items', ())}
            rows = [(items.get(ev['item_id'], ev['item_id']), ev.get('explanation') or ev['status'])
                    for ev in review.get('evaluations', ())]
            rows.extend(('拦截原因', error) for error in check.get('errors', ()))
            accepted = check.get('accepted')
            summary = {True: '分析结果已通过证据采用校验。', False: '分析回复已返回，证据采用校验未通过。'}.get(
                accepted, '本阶段分析任务已准备。')
            cards = [result_item(ev['item_id'], items.get(ev['item_id'], ev['item_id']), ev.get('explanation') or '',
                                 status='blocked' if accepted is False else 'pending' if accepted is None else
                                 'done' if ev['status'] == 'ANSWERED' else 'limited',
                                 details=[('证据采用', f"{len(ev.get('basis_refs', ()))} 条依据")])
                     for ev in review.get('evaluations', ())]
            cards.extend(result_item(f'analysis-error-{i}', '证据校验拦截', error, status='blocked')
                         for i, error in enumerate(check.get('errors', ()), 1))
            self.add('analysis', f'第 {round_number} 轮复核' if round_number else '首轮分析', summary, rows,
                     [self.link('查看各问项和证据采用', review_path), self.link('查看分析校验', check_path),
                      self.response(calls[work]) if work in calls else None], items=cards, work_item=work)
            if accepted is False:
                self.failed_node = 'analysis'
        if self.result and self.failed_node != 'analysis':
            rows = [('路由结果', self.result['status']), ('补查轮次', str(self.result.get('rounds', 0)))]
            if self.result.get('stop_reason'):
                rows.append(('停止或交接依据', self.result['stop_reason']))
            self.add('route', '最终路由', '按归档中的研究结果说明后续路径。', rows,
                     [self.link('查看路由记录', self.research / 'research_result.json')])

    def writing(self):
        for path, record in records(self.research / 'author_handoffs'):
            handoff = record.get('handoff', {})
            units = handoff.get('writing_units', ())
            facts = handoff.get('catalog', {}).get('facts', {})
            rows = [('写作单元', f'{len(units)} 项'), ('必需事实', f'{len(facts)} 项')]
            spec = self.result.get('spec') or {}
            questions = {item['item_id']: item['question'] for item in spec.get('answer_items', ())}
            self.add('handoff', '作者交接', '交接冻结的写作单元、事实和引用范围。', rows,
                     [self.link('查看作者交接包', path)],
                     items=[result_item(f"{unit.get('company_id', '')}/{unit['item_id']}",
                                        questions.get(unit['item_id'], unit['item_id']),
                                        f"已交接 {len(unit.get('adopted_uses', ()))} 项证据用途")
                            for unit in units])
        validation = self.state.get('validation') or {}
        path, record = matches(self.research / 'article_validation',
                               lambda row: bool(validation) and row.get('validation') == validation)
        if not validation and self.by_role['WRITER']:
            path, record = matches(self.research / 'article_validation', lambda row: 'validation' in row)
            validation = record.get('validation', {})
        calls = self.by_role['WRITER']
        if not (calls or validation):
            return
        passed = validation.get('accepted')
        result = {True: '通过', False: '未通过'}.get(passed, '待校验')
        self.add('writer', '正文校验', f'正文校验状态为{result}。',
                 [('校验结果', result), *(('拦截原因', reason) for reason in validation.get('errors', ()))],
                 [self.link('查看正文校验', path), *(self.response(req) for _, req in calls)],
                 items=[result_item(f'writer-error-{i}', '正文校验拦截', reason, status='blocked')
                        for i, reason in enumerate(validation.get('errors', ()), 1)],
                 work_item=calls[-1][1]['identity']['work_item_id'] if calls else None)
        if passed is False:
            self.failed_node = 'writer'

    def publication(self):
        from .limited_report import article_result, limited_report
        if self.status in {'USER_CANCELLED', 'CANCELLED', 'UNKNOWN', 'UNKNOWN_USAGE'}:
            return
        if self.state['status'] != 'PUBLISHED':
            if report := limited_report(self.name, self.state):
                self.status = report['resultKind']
                self.add('publish', report['status'], report['blocks'][0]['text'],
                         links=[['查看' + report['status'], f'/reports/{self.name}']])
            return
        try:
            archived = ResearchPipeline.read_archive(self.root, self.directory)['publication']
        except UnsafeResume:
            self.status = 'ARCHIVE_UNVERIFIED'
            self.failed_node = 'publish'
            self.add('publish', '归档核验失败', '原发布记录或产物未通过归档完整性核验。')
            return
        folder = io_path(archived['directory'])
        output = archived['outputs']
        if self.nodes['writer']:
            paragraphs = output['citation_map.json'].get('paragraphs', ())
            self.nodes['writer'][-1]['items'] = [
                result_item(p['paragraph_id'], p.get('heading') or f'第 {i} 段', p.get('text', ''))
                for i, p in enumerate(paragraphs, 1)
            ]
        self.status, label = article_result(output)
        report = output['report.md']
        conclusion = re.search(r'^## 研究结论\s*\n(.+?)(?=^## |\Z)', report, re.M | re.S)
        summary = (conclusion[1].strip() if conclusion else '已通过发布归档核验。')
        summary = re.sub(r'\[\^ref-\d+\]', '', summary)
        summary = re.sub(r'\\([^\w\s])', r'\1', summary)
        self.add('publish', label, summary, [('归档核验', '通过')],
                 [['阅读' + label, f'/reports/{self.name}'],
                  self.link('查看引用映射', folder / 'citation_map.json')])

    def build(self):
        projections = [(path, data) for path, data in records(self.research / 'projection_candidates')
                       if 'canonical_packet' in data]
        projections.sort(key=lambda pair: (pair[1]['canonical_packet']['input_revision'], pair[0].name))
        self.planning(projections)
        self.frozen_requirements(projections)
        if projections:
            self.materials(*projections[0])
        self.analyses(projections)
        self.writing()
        self.publication()
        pending = self.state.get('pending') or {}
        self.active_node = ROLES.get(pending.get('identity', {}).get('role'))
        if self.status in {'PARENT_TEMPLATE_REVIEW_REQUIRED', 'EVIDENCE_REQUIREMENTS_REQUIRED'}:
            self.active_node = 'freeze'
        if self.status == 'UNKNOWN':
            self.failed_node = self.active_node
            self.active_node = None
        if self.status in {'USER_CANCELLED', 'CANCELLED'}:
            self.active_node = None
        sending = next((row for row in self.subscription.get('calls_by_state', ())
                        if row['id'] == pending.get('request_id')), {})
        usage = [usage['total_tokens'] for usage in self.subscription.get('known_usage', ())
                 if usage and usage.get('total_tokens') is not None]
        mode = self.binding.get('policy', {}).get('execution_mode')
        origin = {'CHATGPT_SUBSCRIPTION_LIVE': '真实订阅研究',
                  'SUBSCRIPTION_FIXTURE': '订阅离线验收'}.get(mode, '本地任务归档')
        if self.binding.get('policy', {}).get('purpose') == 'PLANNING_EVALUATION':
            origin = '真实订阅 · 规划测试' if mode == 'CHATGPT_SUBSCRIPTION_LIVE' else '订阅离线 · 规划测试'
        if self.name == SUPPLEMENT_EXAMPLE:
            origin = '离线工程样例'
        status = {'PUBLISHED': '完整文章', 'PARTIAL_PUBLISHED': '有限文章',
                  'SOURCES_ONLY': '资料整理', 'NO_MATERIAL': '未取得可用资料',
                  'ARCHIVE_UNVERIFIED': '归档核验失败', 'CREATED': '已创建',
                  'AWAITING_RESPONSE': '等待回复'}.get(self.status, STOP_LABELS.get(self.status, self.status))
        return {'title': run_title(self.name, self.config['request']['question']),
                'question': self.config['request']['question'], 'origin': origin,
                'status': status, 'statusCode': self.status, 'failed': self.failed_node,
                'active': self.active_node, 'sendState': sending.get('state'),
                'node': self.nodes, 'path': self.path, 'rounds': self.result.get('rounds', 0),
                'tokens': sum(usage) if usage else None, 'executionMode': mode,
                'calls': self.subscription.get('calls'), 'maximumCalls': self.subscription.get('maximum_calls')}
