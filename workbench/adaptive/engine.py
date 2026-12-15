"""One question, one subscription ledger. Each durable receipt advances only its own actions."""
import hashlib
import json
from pathlib import Path
import re
import time
from datetime import datetime
from types import SimpleNamespace

from finresearch.interface.pipeline import IMPORTED_CODE
from finresearch.interface.http import run_path
from finresearch.storage.local_paths import io_path
from finresearch.storage.session_store import task_lock
from integrations.chatgpt_subscription.account import AccountStore
from integrations.chatgpt_subscription.contracts import (
    VERSION, adapter_inventory, digest, read_json, write_json, SubscriptionPolicy)
from integrations.chatgpt_subscription.provider import ChatGPTSubscriptionProvider as Provider, dependencies
from integrations.chatgpt_subscription.ledger import Ledger
from ..candidate_subscription import FAST_CONFIG
from ..progress import LivePlan, CompletedObjects
from ..titles import short_title, suggested_title
from . import filings, market, scope, rates, review, methods, signals
from .actions import apply_actions, reading_options
from .prompts import context
from .publication import publish, writer_packet

MODE = 'adaptive'
RUNTIME = digest({p.name:hashlib.sha256(p.read_bytes()).hexdigest() for p in Path(__file__).parent.glob('*.py')})


class PlanningPreview(LivePlan):
    def __init__(self, request_id):
        super().__init__(request_id)
        self.parsers = {'nodes':CompletedObjects('nodes')}
        self.first_card=None
        self.parents = {}
        self.activity = {}

    def _add(self,field,obj,visible):
        key = obj.get('id')
        parent = obj.get('parent')
        if parent and (not isinstance(parent,str) or len(parent)>160 or not visible(parent)):
            return False
        accepted=super()._add('answer_items',dict(item_id=key,question=obj.get('title')),visible)
        if accepted and parent:
            self.parents[key] = parent
        if accepted and self.first_card is None:
            self.first_card=time.time()
        return accepted

    def accepted(self,nodes):
        # Verified receipt, including later supplementary questions. Match
        # the order/parents used by the action engine before collection starts.
        with self.changed:
            self.items.clear()
            self.parents.clear()
            for key,n in nodes.items():
                parent = n.get('parent')
                self._add('nodes',dict(id=key,title=n['title'],parent=parent if parent in nodes else None),lambda value: True)
            self.seq += 1
            self.changed.notify_all()

    def working(self, node, phase):
        with self.changed:
            if self.activity.get(node) != phase and not self.finished:
                self.activity[node] = phase
                self.seq += 1
                self.changed.notify_all()

    def snapshot(self, previous=None, timeout=8):
        with self.changed:
            frame = super().snapshot(previous,timeout)
            frame['activity'] = self.activity.copy()
            # Keep the same node identities in the draft and saved tree.
            # A child received first waits for its parent instead of jumping columns.
            children = {}
            for key in self.items:
                children.setdefault(self.parents.get(key),[]).append(key)
            def branch(key):
                yield dict(id=key,question=self.items[key]['question'],child_ids=children.get(key,[]))
                for child in children.get(key,[]):
                    yield from branch(child)
            roots = children.get(None,[])
            frame['proposal'].update(answer_items=[self.items[k] for k in roots],question_trees=[
                dict(answer_item_id=k,root_id=k,nodes=list(branch(k))) for k in roots])
            return frame


def folder(root, name):
    if not re.fullmatch('research-[a-f0-9]{32}', name):
        raise FileNotFoundError(name)
    return io_path(root) / 'storage/workbench_adaptive' / name


def display_title(directory, question):
    try:
        title = suggested_title(read_json(directory/'title.json').get('title'))
    except (OSError, ValueError, AttributeError):
        title = ''
    return title or short_title(question)


def catalog(root):
    runs = []
    base = io_path(root)/'storage/workbench_adaptive'
    for path in base.glob('research-*/study.json'):
        if not re.fullmatch('research-[a-f0-9]{32}', path.parent.name) or not (path.parent/'state.json').is_file():
            continue
        try:
            binding = read_json(path.parent/'subscription/binding.json')
            if binding['policy']['execution_mode']=='CHATGPT_SUBSCRIPTION_LIVE':
                question = read_json(path)['question']
                runs.append(dict(id=path.parent.name, title=display_title(path.parent,question),
                                 question=question, created=binding.get('created_epoch',path.stat().st_mtime)))
        except (OSError,KeyError,TypeError,ValueError):
            continue
    return runs


def validate(sub, body):
    terms = sub.offer().get('fastTerms') if sub else None
    sid = body.get('submissionId')
    if not terms or not isinstance(sid,str) or not re.fullmatch('[a-f0-9]{32}',sid):
        raise ValueError('FRESH_CANDIDATE_SUBSCRIPTION_AUTHORIZATION_REQUIRED')
    allowed = dict(question=body.get('question'), sourceMode=body.get('sourceMode'), discovery=scope.offer())
    selected=[]
    if 'materials' in body:
        from .materials import validate as validate_materials
        selected=validate_materials(body)
        allowed.update(materials=body['materials'],shareMaterials=True)
    grant = dict(terms, scopeVersion=3, scope=allowed, confirmed=True, submissionId=sid)
    expected = dict(mode=MODE, submissionId=sid, grant=grant, **allowed)
    if selected:
        expected['contents']=body['contents']
    if (digest(body)!=digest(expected) or not isinstance(allowed['question'],str)
            or allowed['sourceMode'] not in ('public','local')):
        raise ValueError('FRESH_CANDIDATE_SUBSCRIPTION_AUTHORIZATION_REQUIRED')
    study=scope.mandate(body)
    if selected:
        study['materials']=selected
    return study


def create(desk, body):
    name = 'research-' + str(body.get('submissionId',''))
    path = folder(desk.root,name)
    marker = desk.registry/(name+'.json')
    with task_lock(marker.with_suffix('.lock')):
        if marker.exists():
            if read_json(marker) != body:
                raise ValueError('SUBMISSION_ID_ALREADY_USED')
            if (path/'state.json').exists():
                return snapshot(desk,name,body)
        study = validate(desk.subscription,body)
        if run_path(desk.root,name).exists():
            raise ValueError('RUN_NAME_ALREADY_USED')
        write_json(marker,body,immutable=True)
        write_json(path/'study.json',study,immutable=True)
        pipeline = Pipeline(desk,name,body)
        if not (path/'subscription').exists():
            catalog = desk.subscription.catalog or AccountStore().cached_models('main')
            policy = desk.subscription.policy_terms(body,study)
            policy['account_registration_sha256'] = catalog['registration_sha256']
            creation = dict(version=VERSION, config=FAST_CONFIG.model_dump(mode='json'), model_catalog=catalog,
                policy=SubscriptionPolicy.model_validate(policy).model_dump(mode='json'), account_alias='main',
                adapter_inventory=adapter_inventory(),dependencies=dependencies(),created_epoch=time.time(),
                core_inventory_sha256=digest(IMPORTED_CODE))
            Provider._initialize(pipeline,creation)
        else:
            pipeline.provider().pipeline.advance()
        return snapshot(desk,name,body)


def journal(path, body):
    binding = read_json(path/'subscription/binding.json')
    if (binding['policy']['authorization_reference'] != 'candidate-research:'+body['submissionId']+':'+digest(body)
            or binding['policy']['scope_sha256'] != digest(read_json(path/'study.json'))):
        raise ValueError('CANDIDATE_SUBSCRIPTION_BINDING_CHANGED')
    return Ledger(path/'subscription',binding)


def correction_for(study,state):
    """One targeted correction for unused sources or invalid parameters, never a blind retry."""
    from .series import capabilities
    issues={i for a in state['actions'] for i in a['issues']}
    if 'TOO_MANY_CELLS' in issues:
        return '上次读取表格范围过大。请缩小 startRow 和 endRow，必要时用 columns 选择少数列。'
    if any(a['reads'] for a in state['actions']) or issues-{
            'BAD_REF','BAD_QUERY','WRONG_SCOPE','BAD_FUNCTION','BAD_PLAN','GAP','NO_ROW','AWAIT_CHILD'}:
        return
    resolution=state['resolution']
    if study.get('materials'):
        return '先用 material 读取已选文件。若关键词未命中，可去掉关键词检查开头几行。'
    if apis:=capabilities(study,resolution):
        return '按 seriesLimits 中确认的指标、期限和窗口执行 series，先取实际数据。可用接口有 '+'、'.join(apis)
    if state['reports']:
        return '按 localReports 用 document 查年报，先核实能取得的部分。'
    if study['sourceMode']=='public' and 'nbs' in study['discovery']['publicSources'] and '国家统计局' in study['question']:
        return '用 nbs 主题检索公开发布目录，再读对应原文。'
    if study['sourceMode']=='public':
        if resolution['companies'] or resolution['kind']=='INDUSTRY':
            return '按已确认的研究对象选择有效的目录字段或原文，不得用空引用提交结论。'
        if 'tavily' in study['discovery']['publicSources']:
            return '尝试按原问的公开关键词检索主题并阅读原文。'


class Pipeline:
    """Implement the subscription provider's public pending/submit/advance contract."""
    def __init__(self, desk, name, body):
        self.desk, self.directory, self.name, self.body = desk, folder(desk.root,name), name, body
        self.study = read_json(self.directory/'study.json')
        self.config = dict(submission=body, study=self.study)
        self.session = SimpleNamespace(store=self)
        self.path = self.directory/'state.json'

    def task(self):
        return {'manifest':dict(task_id=self.name, runtime_sha256=RUNTIME, execution_contract_revision=3),
                'cancel_requested':(self.directory/'cancel').exists()}

    def provider(self):
        return Provider(self,journal(self.directory,self.body))

    def status(self):
        if not self.path.exists():
            return {'status':'CREATED'}
        state = read_json(self.path)
        return dict(status=state['status'],pending=state.get('pending'))

    def submit(self, identifier, text):
        write_json(self.directory/'responses'/(identifier+'.json'),
                   dict(request_id=identifier, raw_text=text),immutable=True)

    def finish(self,state,packet):
        start = time.monotonic()
        report = publish(self.name,self.study,review.writing_snapshot(state,self.study['asOf']),packet)
        report['executionMode'] = self.body['grant']['executionMode']
        state['timing']['publishMs'] = round((time.monotonic()-start)*1000)
        state['timing']['totalMs']=round((time.time()-state['timing']['created'])*1000)
        state.update(status='PUBLISHED', resultKind=report['resultKind'], resultLabel=report['status'])
        write_json(self.directory/'report.json',report,immutable=True)

    def options(self):
        config=self.desk.options()
        entries=filings.available(self.desk.root,self.study['asOf'])
        return dict(config,companies=filings.companies(config['companies'],entries))

    def begin(self, state):
        study = self.study
        config = self.options()
        state.update(timing=dict(documentMs=0, publishMs=0,created=time.time()),round=0,proofs={},nodes={},actions=[],
                     history=[],reports=[], index=market.INDEX,methodVersion=methods.VERSION)
        lookup = self.book(state)
        catalog = dict(rows=[],status='NOT_REQUESTED')
        directory_source=''
        if scope.needs_directory(study,config['companies']):
            catalog = lookup.directory()
            if catalog['rows']:
                directory_source='Tushare'
            elif ('cninfo' in study['discovery']['publicSources'] and
                  catalog['status'] not in ('STOP','LIMIT') and not lookup.stopped()):
                from .announcements import directory
                from .public_read import PublicRead,retrieve
                try:
                    rows=directory(PublicRead(lookup,self.desk.public_transport or retrieve))
                    if rows:
                        catalog=dict(rows=rows,status='OK')
                        directory_source='巨潮发行人名录'
                except (OSError,KeyError,TypeError,ValueError):
                    pass  # Both attempts are in the ledger. Registered local reports remain usable.
        state['resolution'] = scope.discover(study,catalog['rows'],config['companies'])
        resolution = state['resolution']
        resolution['directoryStatus'] = catalog['status']
        if directory_source:
            resolution['directorySource']=directory_source
        if catalog['status'] not in ('OK','NOT_REQUESTED'):
            resolution['unresolved'].append('公司名录'+market.REASONS[catalog['status']])
        choices=resolution['choices']
        if len(choices)==1 and choices[0].get('type') and (
                choices[0]['type']=='horizon' and re.search('过去|最近|走势|变化|回顾',study['question'])
                or resolution['companies'] or scope.MACRO.search(study['question'])):
            resolution['askAfterCollection']=choices.pop()
        if choices:
            state.update(status='WAITING_INPUT')
            return
        self.plan(state,config)

    def plan(self,state,config):
        resolution,study=state['resolution'],self.study
        if (study['sourceMode']=='local' and not resolution['companies'] and study['kind']=='DISCOVERY'
                and not study.get('materials')):
            resolution['unresolved'].append('本地未收录对应公司或资料')
        for c in resolution['companies']:
            for r in config['companies']:
                if r['id']==c['code']:
                    state['reports'].extend(dict(code=r['id'],year=y) for y in r['localYears'])
        if study['sourceMode']=='local' and study['time'].get('implicit') and state['reports']:
            resolution['localYears'] = sorted({r['year'] for r in state['reports']})
        self.request(state,'PLANNER')

    def request(self, state, role):
        if role=='WRITER':
            for node in state['nodes'].values():
                if node.get('unreviewed'):
                    node['issues'].append('UNREVIEWED')
            messages=context(self.study,review.writing_snapshot(state,self.study['asOf']),role)
        else:
            messages=context(self.study,state,role)
        identity = dict(role=role, run=self.name, step=state['round'], mandate=digest(self.config))
        state.update(status='AWAITING_RESPONSE',pending=dict(identity=identity, messages=messages,
                     request_id=digest([identity,messages])))
        if role=='ANALYSIS':
            state['pending']['visible']=review.visible_inputs(json.loads(messages[1]['content']))

    def book(self, state):
        binding = read_json(self.directory/'subscription/binding.json')
        until = binding['created_epoch'] + binding['policy']['maximum_elapsed_seconds']
        book=market.Market(self.directory,self.study,state,
                             sender=self.desk.market_sender or market.fetch,
                             stopped=lambda:self.task()['cancel_requested'] or time.time()>=until)
        book.contents=self.body.get('contents',[])
        return book

    def advance(self):
        if not self.path.exists():
            state = {}
            self.begin(state)
            self.save(state)
            return self.status()
        state = read_json(self.path)
        if not state.get('pending'):
            return self.status()
        pending = state['pending']
        identifier = pending['request_id']
        response = self.directory/'responses'/(identifier+'.json')
        if not response.exists():
            return self.status()
        role = pending['identity']['role']
        raw = read_json(response)['raw_text'].strip()
        packet = writer_packet(raw)
        state['round'] += 1
        state.pop('pending')
        row = journal(self.directory,self.body).row(identifier)
        start_time = datetime.fromisoformat(json.loads(row['request'])['started_at_utc'])
        finish = datetime.fromisoformat(json.loads(row['receipt'])['finished_at_utc'])
        guidance=json.loads(pending['messages'][1]['content'])
        state['history'].append(dict(role=role,id=identifier,parsed=bool(packet),
                                     visible=pending.get('visible',{}),
                                     methods=list(guidance.get('methods',{})),methodVersion=guidance.get('methodVersion'),
                                     rawFacts=[r for r,p in guidance.get('facts',{}).items() if 'value' in p],
                                     summaryFacts=[r for r,p in guidance.get('facts',{}).items() if 'value' not in p],
                                     handoffRefs=list(dict.fromkeys(r for rows in guidance.get('childResults',{}).values()
                                                                  for child in rows for r in child['adopted'])),
                                     childResults={k:[c['node'] for c in v] for k,v in guidance.get('childResults',{}).items()},
                                     signals=[s['driver'] for s in guidance.get('signals',[])],
                                     milliseconds=round((finish-start_time).total_seconds()*1000)))
        timing=state['timing']
        timing.setdefault('created',start_time.timestamp())
        timing['modelMs']=sum(r['milliseconds'] for r in state['history'])
        phase=role
        preview=self.desk.live_plans.get((self.name,identifier))
        if preview and preview.first_card:
            timing['firstPreviewMs']=round((preview.first_card-timing['created'])*1000)
        if role == 'WRITER':
            state['history'][-1]['decision']='published'
            self.finish(state,packet)
        else:
            if (role == 'PLANNER' and (title := suggested_title(packet.get('shortTitle')))
                    and title != self.study['question'].strip(' 。？?')):
                try:
                    write_json(self.directory/'title.json', {'title': title})
                except OSError:
                    pass  # Optional history metadata must never block a study.
            resolution=state['resolution']
            for word in packet.get('unresolved',[])[:16]:
                if not isinstance(word,str) or not 0<len(word.strip())<=160:
                    continue
                if word in self.study['question'] and word not in resolution['unresolved']:
                    resolution['unresolved'].append(word)
                elif word not in self.study['question'] and word not in state.setdefault('pendingGaps',[]):
                    state['pendingGaps'].append(word)
            before = (len(state['proofs']),len(state.get('candidates',{})),len(state.get('peers',{})))
            prior=review.checkpoint(state)
            accepted=review.save_decisions(state)
            examined={}
            for key,delivered in pending.get('visible',{}).items():
                node=state['nodes'][key]
                if node.get('unreviewed') and set(node['unreviewed'])<=set(delivered['facts']):
                    examined[key]=dict(unreviewed=node.pop('unreviewed'),provisional=node.pop('provisional'))
            start=time.monotonic()
            shown={r for h in state['history'] for r in h['rawFacts']}
            if role=='ANALYSIS' and packet.get('nodes'):
                packet=review.followups(state,packet,guidance)
            want_write = apply_actions(self.book(state),packet,self.desk,progress=preview,delivered=shown)
            if 'mix' in guidance.get('methods',{}):
                signals.record_mix(state,before[0])
            review.review_supplements(state,prior,accepted,examined,shown)
            agenda=state['agenda']=review.changes(state,prior)
            if role=='ANALYSIS' and state['round']<review.round_limit(self.study):
                if repairs:=review.repairable_references(state,agenda):
                    agenda['repairRefs']=repairs
            if state.get('corrections'):
                state['history'][-1]['corrections']=state['corrections']
            state['history'][-1].update(toolMs=round((time.monotonic()-start)*1000),changes=agenda)
            if role=='ANALYSIS':
                parents={v.get('parent') for v in state['nodes'].values()}
                batch=[a for a in state['actions'] if a['round']==state['round']]
                summaries=sum(a['node'] in parents and a['request'].get('op')=='conclude' for a in batch)
                if summaries:
                    phase='SUMMARY' if summaries==len(batch) else 'JOINT_ANALYSIS'
            if state['nodes']:
                timing.setdefault('firstPlanMs',round((finish.timestamp()-timing['created'])*1000))
            after = (len(state['proofs']),len(state.get('candidates',{})),len(state.get('peers',{})))
            if not packet:
                state['nodes'][next(iter(state['nodes']))]['issues'].append('BAD_PLAN')
            # A relabelled question or a cache hit on the same node buys no extra round.
            revisit=review.needs_review(state)
            no_progress=before==after and not revisit and not agenda['newEvidence'] and state['round']>=2
            repairable = any(r['round']==state['round'] and set(r['issues']).intersection(
                {'BAD_QUERY','BAD_FUNCTION','BAD_REF','AWAIT_CHILD'}) for r in state['actions'])
            # A later search also needs a chance to read the original. No extra round for
            # the same search, a repeated failed read, or a completed branch.
            leads=reading_options(state)
            new_lead=after[1]>before[1] and leads
            ready = want_write and not new_lead and not revisit and (role!='PLANNER' or not any(after))
            if (not any(after) and self.study['sourceMode']=='local' and not state['reports']
                    and self.study.get('materials')):
                empty={a['request'].get('id') for a in state['actions'] if 'EMPTY_TABLE' in a['issues']}
                if all(m['id'] in empty for m in self.study['materials']):
                    ready=True
            alternate=leads and any(a['round']==state['round'] and a['request'].get('op')=='open'
                                    and a['issues'] for a in state['actions'])
            correction=correction_for(self.study,state) if role=='PLANNER' and not any(after) and not state.get('corrections') else None
            missed,stalled={},[]
            if (role=='ANALYSIS' and (ready or no_progress) and not alternate
                    and state['round']<review.round_limit(self.study)
                    and not any(h.get('decision') in ('review_contrast','finish_tables') for h in state['history'])):
                missed=review.missed_contrasts(state,guidance)
                if no_progress:
                    stalled=review.stalled_tables(state,guidance)
            if choice:=resolution.pop('askAfterCollection',None):
                decision='waiting_input'
                resolution['choices'].append(choice)
                state.update(status='WAITING_INPUT')
            elif correction and state['round']<review.round_limit(self.study):
                decision='correct_request'
                state['correction']=correction
                self.request(state,'ANALYSIS')
            elif missed or stalled:
                decision='review_contrast' if missed else 'finish_tables'
                if missed:
                    agenda['unresolved']=missed
                if stalled:
                    agenda['finish']=stalled
                self.request(state,'ANALYSIS')
            elif state['round']>=review.round_limit(self.study) or ready or (no_progress and not alternate and (
                    state.get('correction') or not repairable or state['round']>=3)):
                if any(not p.get('disputed') for p in state['proofs'].values()):
                    decision=('round_limit' if state['round']>=review.round_limit(self.study)
                              else 'ready_to_write' if ready else 'no_progress')
                    self.request(state,'WRITER')
                else:
                    decision='no_evidence'
                    if not state['actions'] and not state.get('pendingGaps'):
                        if self.study['sourceMode']=='local':
                            state['pendingGaps']=['仅使用本地资料。请为本题选择可核对的表格、原文或已登记的年报。']
                        elif resolution['kind']=='GENERAL' and 'tavily' not in self.study['discovery']['publicSources']:
                            state['pendingGaps']=['通用网页搜索未启用。可添加相关原文或表格后再研究。']
                    self.finish(state,{})
            else:
                decision='correct_branch' if state.get('corrections') else 'read_original' if new_lead or alternate else 'review'
                self.request(state,'ANALYSIS')
            state['history'][-1]['decision']=decision
        row=state['history'][-1]
        row['phase']=phase
        durations=timing.setdefault('modelByPhaseMs',{})
        durations[phase]=durations.get(phase,0)+row['milliseconds']
        for label,cached in (('source',False),('reuse',True)):
            events=[c for c in state['calls'] if c['cached']==cached]
            timing[label+'Calls']=len(events)
            timing[label+'Ms']=sum(c.get('milliseconds',0) for c in events)
        self.save(state)
        return self.status()

    def save(self,state):
        write_json(self.path,state)


def prior_version(ledger):
    identity=ledger.binding.get('task_identity') or {}
    return identity.get('runtime_sha256')!=RUNTIME or identity.get('execution_contract_revision')!=3


def advance(desk,name,body,action,params):
    if not desk.subscription or desk.subscription.mode != body['grant']['executionMode']:
        raise ValueError('CANDIDATE_SUBSCRIPTION_DISABLED_OR_STOPPED')
    if prior_version(journal(folder(desk.root,name),body)):
        raise ValueError('RESEARCH_RUNTIME_CHANGED')
    if action=='reply':
        with task_lock(desk.registry/(name+'.lock')):
            current = snapshot(desk,name,body)
            if not current.get('choice') or params.get('expectedRevision') != current['revision']:
                raise ValueError('STALE_RESEARCH_STATE')
            pipeline = Pipeline(desk,name,body)
            state = read_json(pipeline.path)
            result = state['resolution']
            choice = result['choices'].pop(0)
            if choice.get('type'):
                rates.clarify(result,choice,params)
            else:
                row = next((r for r in choice['options'] if r['code']==params.get('code')),None)
                if not row:
                    raise ValueError('UNSUPPORTED_RESEARCH_SCOPE')
                result['companies'].append(row)
                result.update(version=result['version']+1,kind='COMPANY',sample='')
            if not result['choices']:
                if state['round']:
                    pipeline.request(state,'ANALYSIS')
                else:
                    pipeline.plan(state,pipeline.options())
            pipeline.save(state)
        return snapshot(desk,name,body)
    if action != 'subscription-step' or set(params) != {'request_id'}:
        raise ValueError('STALE_SUBSCRIPTION_REQUEST')
    pipeline = Pipeline(desk,name,body)
    session = pipeline.provider()
    view = session.ledger.snapshot()
    active = next((x['id'] for x in view['calls_by_state'] if x['state']!='APPLIED'),None)
    if not active:
        active = (pipeline.status().get('pending') or {}).get('request_id')
    if not active or view['stop'] or active!=params['request_id']:
        raise ValueError('STALE_SUBSCRIPTION_REQUEST')
    preview = None
    role = (pipeline.status().get('pending') or {}).get('identity',{}).get('role')
    if not recover_pending(view) and role in ('PLANNER','ANALYSIS'):
        preview = desk.live_plans[name,active] = PlanningPreview(active)
    try:
        session.advance(expected_request_id=active,fixture_sender=desk.subscription.sender,
                        observe_output=preview.observe if preview and role=='PLANNER' else None)
    finally:
        if preview:
            preview.finish()
            desk.live_plans.pop((name,active),None)
    return snapshot(desk,name,body)


def recover_pending(usage):
    return next((x for x in usage['calls_by_state'] if x['state']!='APPLIED'),None)


def snapshot(desk,name,body):
    from .views import project
    path = folder(desk.root,name)
    ledger = journal(path,body)
    usage = ledger.snapshot()
    state = read_json(path/'state.json')
    study = read_json(path/'study.json')
    pending = state.get('pending')
    recover = recover_pending(usage)
    archived=state['status']!='PUBLISHED' and prior_version(ledger)
    bound = dict(terms=body['grant'],calls=usage['calls'],writerReserved=usage['writer_reserved_calls'],
                 stop=usage['stop'], recovery=recover, enabled=bool(not archived and desk.subscription and
                 desk.subscription.mode==body['grant']['executionMode']),
                 lastResponseTier=next((x['response_tier'] for x in reversed(usage['calls_by_state']) if x.get('response_tier')),None))
    plan,board,note = project(state,study)
    result = dict(id=name,question=study['question'],title=display_title(path,study['question']),
        study=study,mode=MODE,sourceMode=study['sourceMode'],
        companies=[x['code'] for x in state['resolution']['companies']],
        years=state['resolution'].get('localYears',study['time']['fiscalYears']),asOf=study['asOf'],
        resolution=state['resolution'],scopeNote=note,subscription=bound,maximumSourceRequests=(
            study['discovery']['maximumRequests'] if study['sourceMode']=='public' else 0),
        state=dict(status=state['status'],planning_tree=plan),nodeBoard=board,
        acceptsResponse=False,responseStored=False,revision=digest([state,bound]),
        diagnostics={k:state[k] for k in ('history','actions','calls','timing','agenda','methodVersion','releaseStatus') if k in state})
    if archived:
        result['readOnlyReason']='任务使用旧版研究流程，已保留已有资料和进度。如需继续研究，请新建任务。'
    elif state['resolution'].get('choices'):
        result['choice'] = state['resolution']['choices'][0]
    if pending:
        result['state']['pending']={k:pending[k] for k in ('identity','request_id')}
        if (name,pending['request_id']) in desk.live_plans:
            result['previewRequest'] = pending['request_id']
    if state.get('resultKind'):
        result.update(resultKind=state['resultKind'],resultLabel=state['resultLabel'])
        if (path/'reading-v2.json').is_file():
            version = read_json(path/'reading-v2.json')
            result.update(resultKind=version['resultKind'],resultLabel=version['status'])
    return result
