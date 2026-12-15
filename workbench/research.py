"""The same-origin workbench controller. All research runs use the public pipeline."""
from copy import deepcopy
import json
import re

from finresearch.contracts.metrics import stable_sha256
from finresearch.contracts.planning_tree import QUESTION_TREE_V1
from finresearch.contracts.research_v2 import PlanningRequest
from finresearch.contracts.study import company_study
from finresearch.finance.eastmoney_statements import COMPANY_TYPES
from finresearch.interface import ResearchPipeline
from finresearch.workflow.orchestration.input_check_scope import static_input_scope
from finresearch.interface.http import run_path
from finresearch.storage.local_paths import io_path
from finresearch.storage.session_store import UnsafeResume, task_lock
from finresearch.workflow.orchestration.context_profiles import CANDIDATE_TREE_ANALYSIS, PROFILE_PROTOCOLS, REVIEWED_CONTEXT_PROFILE, analysis_ingress_manifest
from finresearch.workflow.projection.role_context import unpack_user
from finresearch.workflow.orchestration.session_executor import atomic_artifact, json_text
from finresearch.workflow.orchestration.unified_inputs import (
    ADDITIONAL_FILINGS, CONFIGS, REGISTRY, REMOTE_REGISTRY, cached_filing, verified_filing,
)

from .archive import read, run_directory, saved_state
from . import local_results, local_revenue, local_series
from .research_example import example_action, example_scope
from .research_nodes import node_board
from .adaptive import engine as adaptive


RESEARCH_ID = r'research-[a-f0-9]{32}'
SCOPE_FIELDS = ('question', 'companies', 'years', 'asOf')
CREATE_FIELDS = {*SCOPE_FIELDS, 'submissionId', 'sourceMode', 'mode'}
ACTIONS = {'response': {'request_id', 'raw_text'}, 'review-templates': {'profiles', 'expected_state_sha256'},
           'requirements': {'company_id', 'declarations'}, 'reply': {'reply'}, 'advance': set()}


class ResearchDesk:
    def __init__(self, root, *, subscription=None, market_sender=None, public_transport=None):
        self.public_transport = public_transport
        self.market_sender = market_sender
        self.subscription = subscription
        self.live_plans = {}
        self.root = io_path(root)
        self.registry = self.root / 'storage/workbench_submissions'

    def _filings(self, *, repair=()):
        local = read(self.root / REGISTRY)['documents'] if (self.root / REGISTRY).is_file() else []
        def selected(entry):
            doc = entry['manifest']
            return (doc['ts_code'], int(doc['reporting_period'])) in repair
        ready = {e['manifest']['document_id']: item for e in local
                 if (item := verified_filing(self.root, e, rebuild=selected(e)))}
        for entry in read(self.root / REMOTE_REGISTRY)['reviewed_remote']:
            key = entry['manifest']['document_id']
            if key not in ready:
                ready[key] = cached_filing(self.root, entry, rebuild=selected(entry)) or entry
        for entry in local:
            ready.setdefault(entry['manifest']['document_id'],dict(entry,status='INDEX_MISSING'))
        return list(ready.values())

    def _local_ready(self, entry):
        snapshot = entry['snapshot']
        return entry['status'] == 'READY' and all((self.root / path).is_file() for path in (
            entry['manifest']['local_path'], snapshot['pages_path'], snapshot['snapshot_manifest_path']))

    def options(self):
        protocol = read(self.root / PROFILE_PROTOCOLS[REVIEWED_CONTEXT_PROFILE])
        ranking = read(self.root / CONFIGS['ranking'])
        aliases = ranking['aliases']
        companies = [{'id': code, 'name': aliases[code][0], 'aliases': aliases[code], 'publicOnly': False}
                     for code in protocol['companies']]
        entries = self._filings()
        for path in ADDITIONAL_FILINGS.values():
            extension = read(self.root / path)
            issuer = extension['issuer']
            entries.append(extension['entry'])
            companies.append({'id': issuer['ts_code'], 'name': issuer['aliases'][0],
                              'aliases': issuer['aliases'], 'publicOnly': True})
        for row in companies:
            local, available, cached = set(), set(), set()
            for entry in entries:
                doc = entry['manifest']
                if (doc['ts_code'] != row['id'] or doc['document_type'] != 'ANNUAL_REPORT_FULL'
                        or entry['status'] not in ('READY', 'REVIEWED_REMOTE')
                        or not doc.get('published_on') or doc['published_on'][:10] > protocol['as_of'][:10]):
                    continue
                year = int(doc['reporting_period'])
                available.add(year)
                if self._local_ready(entry):
                    local.add(year)
                elif (self.root / doc['local_path']).is_file():
                    cached.add(year)
            row.update(localYears=sorted(local), publicYears=sorted(available), cachedYears=sorted(cached))
        # These are search hints for the registered sample, never coverage of an entire industry.
        groups = []
        if ranking.get('corpus_snapshot_id') == 's3-semiconductor-equipment-ar-v1':
            groups.append(dict(terms=['半导体设备', '芯片设备', '半导体行业'],
                               companies=list(protocol['companies'])))
        banks = [c['id'] for c in companies if c['id'] in COMPANY_TYPES and COMPANY_TYPES[c['id']][1] == '银行']
        if banks:
            groups.append(dict(terms=['银行业', '银行股'], companies=banks))
        from .adaptive import filings
        discovery=adaptive.scope.offer()
        cached=filings.companies([],filings.available(self.root,discovery['createdOn']))
        return {'companies': companies, 'cachedFilings':cached, 'groups': groups, 'years': protocol['fiscal_years'], 'asOf': protocol['as_of'],
                'seriesSamples': deepcopy(local_series.SAMPLES), 'discovery': discovery,
                'example': example_scope(self.root), 'candidateSubscription': self.subscription.offer() if self.subscription else None}

    def _source_policy(self, scope):
        companies, years = scope.companies, scope.fiscal_years
        documents, local, issuers = [], [], {}
        for entry in self._filings():
            doc = entry['manifest']
            if (doc['ts_code'] not in companies or int(doc['reporting_period']) not in years
                    or doc['document_type'] != 'ANNUAL_REPORT_FULL' or entry['status'] not in ('READY', 'REVIEWED_REMOTE')):
                continue
            if self._local_ready(entry):
                local.append(doc['document_id'])
            if doc['document_id'] not in documents:
                documents.append(doc['document_id'])
        for doc_id, path in ADDITIONAL_FILINGS.items():
            issuer = read(self.root / path)['issuer']
            if issuer['ts_code'] in companies:
                # This reviewed extension also registers its issuer for the selected research scope.
                documents.append(doc_id)
                issuers[issuer['ts_code']] = issuer['org_id']
        statements = [code for code in companies if code in COMPANY_TYPES]
        return {'document_ids': documents, 'local_document_ids': local, 'allow_reviewed_revenue_fallback': True,
                'discovery_issuers': issuers, 'statement_companies': statements,
                'maximum_requests': len(documents) + len(issuers) + len(years) * len(statements)}

    @static_input_scope()
    def create(self, body):
        if body.get('mode') == adaptive.MODE:
            return adaptive.create(self,body)
        if body.get('mode') == 'series':
            if not isinstance(body.get('submissionId'), str) or not re.fullmatch('[a-f0-9]{32}', body['submissionId']):
                raise ValueError('INVALID_RESEARCH_REQUEST')
            name = 'research-' + body['submissionId']
            record = dict(body, study=local_series.scope(body))
            marker = self.registry / (name + '.json')
            with task_lock(self.registry / (name + '.lock')):
                if marker.is_file():
                    if read(marker) != record:
                        raise ValueError('SUBMISSION_ID_ALREADY_USED')
                    if local_results.read_result(self.root, name, record):
                        return self.snapshot(name)
                elif run_path(self.root, name).exists() or local_results.read_result(self.root, name, record):
                    raise ValueError('RUN_NAME_ALREADY_USED')
                result = local_series.resolve(name, record['study'])
                atomic_artifact(marker, json_text(record))
                local_results.store_result(self.root, name, record, result)
                return self.snapshot(name)
        subscription = body.get('mode') == 'candidate-subscription'
        fields = CREATE_FIELDS | {'grant'} if subscription else CREATE_FIELDS
        if subscription:
            if self.subscription is None:
                raise ValueError('CANDIDATE_SUBSCRIPTION_DISABLED')
        if (set(body) != fields or not isinstance(body['submissionId'], str)
                or not re.fullmatch('[a-f0-9]{32}', body['submissionId'])
                or body['mode'] not in ('exchange', 'example', 'candidate-subscription') or body['sourceMode'] not in ('local', 'public')):
            raise ValueError('INVALID_RESEARCH_REQUEST')
        if subscription:
            self.subscription.validate(body)
        options = self.options()
        if (body['asOf'] != options['asOf'] or not isinstance(body['years'], list)
                or not all(type(year) is int and year in options['years'] for year in body['years'])
                or not isinstance(body['companies'], list)):
            raise ValueError('UNSUPPORTED_RESEARCH_SCOPE')
        if body['mode'] == 'example' and {k: body[k] for k in SCOPE_FIELDS} != options['example']:
            raise ValueError('EXAMPLE_SCOPE_MISMATCH')
        name = 'research-' + body['submissionId']
        enabled = {company['id']: company for company in options['companies']
                   if body['sourceMode'] == 'public' or not company['publicOnly']}
        companies, years = body['companies'], body['years']
        if (not 1 <= len(companies) <= 3 or not all(isinstance(code, str) and code in enabled for code in companies)
                or not years or len(set(years)) != len(years)
                or not isinstance(body['question'], str) or len(body['question']) > 4000
                or len(body['question'].strip()) < 2):
            raise ValueError('UNSUPPORTED_RESEARCH_SCOPE')
        if subscription and years != options['years']:
            raise ValueError('SUBSCRIPTION_SCOPE_YEARS_REQUIRED')
        direct = not subscription and local_revenue.matches_request(body, enabled[companies[0]])
        request = None if direct else PlanningRequest.model_validate({
            'request_id': name, 'question': body['question'],
            'explicit_scope': {'companies': companies, 'fiscal_years': years, 'as_of': body['asOf']}})
        directory = run_path(self.root, name)
        marker = self.registry / (name + '.json')
        with task_lock(self.registry / (name + '.lock')):
            if marker.is_file():
                stored = read(marker)
                if {k: v for k, v in stored.items() if k != 'study'} != body:
                    raise ValueError('SUBMISSION_ID_ALREADY_USED')
                body = stored
                if ((directory.exists() and not subscription) or local_results.read_result(self.root, name, body)):
                    return self.snapshot(name)
            elif directory.exists() or local_results.read_result(self.root, name, body):
                raise ValueError('RUN_NAME_ALREADY_USED')
            if not marker.is_file() and any(not set(years) <= set(enabled[c]['localYears']) for c in companies):
                self._filings(repair={(c, y) for c in companies for y in years})
                if subscription and body['sourceMode'] == 'local':
                    enabled = {c['id']: c for c in self.options()['companies']}
            if direct:
                if not marker.is_file():
                    body = dict(body, study=company_study(body))
                atomic_artifact(marker, json_text(body))
                try:
                    fact = local_revenue.resolve(self.root, body, options['years'])
                except (OSError, ValueError, KeyError, TypeError, ArithmeticError):
                    fact = None
                local_results.store_result(self.root, name, body, fact)
                return self.snapshot(name)
            if (subscription and not marker.is_file() and body['sourceMode'] == 'local'
                    and not any(set(years).intersection(enabled[c]['localYears']) for c in companies)):
                raise ValueError('NO_LOCAL_FILING')
            policy = self._source_policy(request.explicit_scope) if body['sourceMode'] == 'public' else None
            envelope = read(self.root / 'examples/context_pipeline/offline_envelope.json')
            if not marker.is_file():
                body = dict(body, study=company_study(body, envelope['limits']))
                if subscription:
                    self.subscription.validate(body)
            atomic_artifact(marker, json_text(body))
            if subscription:
                self.subscription.create_or_recover(self.root, directory, body, request.model_dump(mode='json'), envelope,
                                                    public_filing_policy=policy)
                return self.snapshot(name)
            pipeline = ResearchPipeline.create(self.root, directory, request, envelope,
                context_profile=REVIEWED_CONTEXT_PROFILE, planning_ingress=QUESTION_TREE_V1,
                analysis_ingress=CANDIDATE_TREE_ANALYSIS, public_filing_policy=policy)
            pipeline.advance()
            return self.snapshot(name)

    def snapshot(self, name, *, include_node_board=True):
        if not re.fullmatch(RESEARCH_ID, name):
            raise FileNotFoundError(name)
        record = read(self.registry / (name + '.json'))
        if record['mode'] == adaptive.MODE:
            return adaptive.snapshot(self,name,record)
        descriptor = {'study': record['study']} if 'study' in record else {}
        local = local_results.read_result(self.root, name, record)
        if local is not None:
            _, saved = local
            fact = saved['fact']
            if saved['kind'] == local_results.SERIES:
                return {**record, 'id': name, 'state': {'status': 'PUBLISHED'}, 'revision': stable_sha256(saved),
                        'maximumSourceRequests': 0, 'acceptsResponse': False, 'responseStored': False,
                        'resultKind': 'LOCAL_SERIES'}
            return {**descriptor, **{k: record[k] for k in (*SCOPE_FIELDS, 'mode', 'sourceMode')}, 'id': name,
                    'state': {'status': 'PUBLISHED' if fact is not None else 'CONTEXT_INSUFFICIENT'},
                    'revision': stable_sha256(saved), 'localRevenue': True,
                    'maximumSourceRequests': 0, 'acceptsResponse': False, 'responseStored': False}
        if record['mode'] == 'candidate-subscription':
            directory = run_path(self.root, name)
            if not (directory/'subscription/binding.json').is_file() or not (directory/'state.json').is_file():
                # Only the recorded creation body can resume this path. Reading it never creates a task.
                if record['submissionId'] != name.removeprefix('research-'):
                    raise UnsafeResume('Candidate creation record differs from its run')
                return {**descriptor, **{k:record[k] for k in (*SCOPE_FIELDS, 'mode', 'sourceMode')}, 'id':name,
                        'state':{'status':'SUBSCRIPTION_INITIALIZATION_REQUIRED'}, 'revision':stable_sha256(record),
                        'maximumSourceRequests':0, 'acceptsResponse':False, 'responseStored':False,
                        'canRecoverInitialization':bool(self.subscription and self.subscription.mode == record['grant']['executionMode'])}
        directory = run_directory(self.root, name)
        config = read(directory / 'pipeline.json')
        scope = config['request']['explicit_scope']
        if descriptor and record['study'] != company_study(record, config['envelope']['limits']):
            raise UnsafeResume('Stored study differs from its authorized company scope')
        if (read(directory / 'pipeline_identity.json') != {'sha256': stable_sha256(config)}
                or config.get('planning_ingress') != QUESTION_TREE_V1 or config['workflow'] != REVIEWED_CONTEXT_PROFILE
                or config['request']['request_id'] != name or record['submissionId'] != name.removeprefix('research-')
                or record['question'] != config['request']['question'] or record['companies'] != scope['companies']
                or record['years'] != scope['fiscal_years'] or record['asOf'] != scope['as_of']
                or (record['sourceMode'] == 'public') != ('public_filing_policy' in config)):
            raise UnsafeResume('Research run metadata differs from its locked inputs')
        subscribed = record['mode'] == 'candidate-subscription'
        if subscribed != (directory/'subscription').is_dir():
            raise UnsafeResume('Research submission and subscription binding differ')
        state = saved_state(directory)
        revision = stable_sha256(state)
        pending = state.get('pending') or {}
        board = node_board(directory, state, pending) if include_node_board else None
        role = pending.get('identity', {}).get('role')
        candidate = (record['mode'] == 'exchange' and
                     config.get('analysis_ingress') == analysis_ingress_manifest(REVIEWED_CONTEXT_PROFILE, CANDIDATE_TREE_ANALYSIS))
        accepts = not subscribed and state['status'] == 'AWAITING_RESPONSE' and (role == 'PLANNER' or candidate and role in ('ANALYSIS', 'WRITER'))
        stored = accepts and (directory / 'responses' / (pending['request_id'] + '.json')).is_file()
        if pending and not accepts:
            state['pending'] = {'request_id': pending['request_id'], 'identity': {'role': pending['identity']['role']}}
        # Local-only runs carry the verified read and refs without the optional public-policy decoration.
        if record['sourceMode'] == 'local':
            for row in state.get('planning_tree', {}).get('reviewed_execution', []):
                found = [r for r in row['actual_reads'] if r['status'] == 'FOUND' and r['refs']]
                if len(found) == 1 and 'selected_material' not in row:
                    source = 'CALCULATION' if row['need']['kind'] == 'CALCULATION' else 'LOCAL'
                    row['selected_material'] = {'source': source, 'action_id': found[0]['action_id'], 'refs': found[0]['refs']}
        policy = config.get('public_filing_policy') or {}
        view = {**descriptor, **{k: record[k] for k in (*SCOPE_FIELDS, 'mode', 'sourceMode')}, 'id': name, 'state': state,
                'maximumSourceRequests': policy.get('maximum_requests', 0), 'acceptsResponse': accepts,
                'revision': stable_sha256([revision, stored]), 'responseStored': bool(stored)}
        if board is not None:
            view['nodeBoard'] = board
        if subscribed:
            from .candidate_subscription import CandidateSubscription
            bound = CandidateSubscription.inspect(directory, record, config)
            bound['enabled'] = self.subscription is not None and self.subscription.mode == bound['terms']['executionMode']
            from .research_review import REVIEW_STATES, protocol_review
            if state['status'] in REVIEW_STATES and record['grant'].get('automaticReview'):
                bound['canReview'] = protocol_review(state, question=record['question']) is not None
            view['subscription'] = bound
            if (name, pending.get('request_id')) in self.live_plans:
                view['previewRequest'] = pending['request_id']
            view['revision'] = stable_sha256([revision, bound])
        if candidate:
            view['exchangeCallLimit'] = config['envelope']['limits']['maximum_total_model_calls']
        from .limited_report import REASONS, limited_report
        if state['status'] in REASONS and not (view.get('subscription') or {}).get('recovery'):
            report = limited_report(name, state)
            view['sourceOnlyReport'] = bool(report and report['sourceOnly'])
            if report:
                view.update(resultKind=report['resultKind'], resultLabel=report['status'])
        if state['status'] == 'WAITING_INPUT' and state.get('research', {}).get('waiting'):
            result = state['research']
            view['researchReply'] = dict(expected_state_sha256=result['waiting']['expected_state_sha256'],
                                         expected_revision=result['research_revision'], scope=scope)
        if accepts and role == 'ANALYSIS':
            message = unpack_user(json.loads(pending['messages'][1]['content']))
            node = message.get('projection', {}).get('node')
            if node:
                view['analysisNode'] = node['node_id']
        if state['status'] in ('PRE_INPUT', 'POST_INPUT'):
            planning = state['planning']
            view['replyContext'] = {'request_id': config['request']['request_id'],
                'expected_goal_version': planning['goal_version'], 'expected_state_sha256': stable_sha256(planning)}
            if planning.get('proposal'):
                view['replyContext']['confirm_proposal_sha256'] = stable_sha256(planning['proposal'])
        if record['mode'] == 'example':
            if {k: record[k] for k in SCOPE_FIELDS} != example_scope(self.root):
                raise UnsafeResume('Research example scope changed')
            recommendation = example_action(self.root, state) if not stored else None
            if recommendation:
                action, body = recommendation
                view['exampleAction'] = {'action': action, 'body': body}
        return view

    @static_input_scope()
    def action(self, name, action, body):
        from finresearch.workflow.projection.context_projection import candidate_projection_checks

        if not re.fullmatch(RESEARCH_ID, name) or not (self.registry / (name + '.json')).is_file():
            raise FileNotFoundError(name)
        record = read(self.registry/(name+'.json'))
        if record['mode'] == adaptive.MODE:
            return adaptive.advance(self,name,record,action,body)
        if action == 'recover-subscription':
            current = self.snapshot(name, include_node_board=False)
            if (not current.get('canRecoverInitialization') or body != {'expectedRevision': current['revision']}):
                raise ValueError('STALE_OR_DISABLED_SUBSCRIPTION_RECOVERY')
            record = read(self.registry / (name + '.json'))
            return self.create({k: v for k, v in record.items() if k != 'study'})
        with task_lock(self.registry / (name + '.lock')), candidate_projection_checks():
            current = self.snapshot(name, include_node_board=False)
            if current.get('subscription'):
                bound = current['subscription']
                if not bound['enabled'] or bound['stop']:
                    raise ValueError('CANDIDATE_SUBSCRIPTION_DISABLED_OR_STOPPED')
                if action == 'protocol-review':
                    if (not bound.get('canReview') or bound['recovery']
                            or body != {'expectedRevision': current['revision']}):
                        raise ValueError('STALE_RESEARCH_STATE')
                    self.subscription.review(run_path(self.root, name), read(self.registry / (name + '.json')))
                    return self.snapshot(name)
                if action == 'subscription-step':
                    pending = current['state'].get('pending') or {}
                    target = bound['recovery']['id'] if bound['recovery'] else pending.get('request_id')
                    if not target or set(body) != {'request_id'} or body['request_id'] != target:
                        raise ValueError('STALE_SUBSCRIPTION_REQUEST')
                    record = read(self.registry/(name+'.json'))
                    if pending.get('identity', {}).get('role') == 'PLANNER' and not bound['recovery']:
                        from .progress import LivePlan
                        progress = self.live_plans[name, target] = LivePlan(target)
                        try:
                            self.subscription.advance(run_path(self.root, name), record, target, observe_output=progress.observe)
                        finally:
                            progress.finish()
                            self.live_plans.pop((name, target), None)
                    else:
                        self.subscription.advance(run_path(self.root, name), record, target)
                    return self.snapshot(name)
                if bound['recovery'] or action not in ('review-templates','requirements','reply'):
                    raise ValueError('CANDIDATE_SUBSCRIPTION_ACTION_REQUIRED')
            if current['mode'] == 'example' and action not in ('example-step', 'advance'):
                raise ValueError('EXAMPLE_STEP_REQUIRED')
            if action == 'example-step':
                if set(body) != {'expectedRevision'} or body['expectedRevision'] != current['revision']:
                    raise ValueError('STALE_RESEARCH_STATE')
                if 'exampleAction' not in current:
                    raise ValueError('NO_EXAMPLE_ACTION')
                action, body = current['exampleAction']['action'], current['exampleAction']['body']
            if action not in ACTIONS or set(body) != ACTIONS[action]:
                raise ValueError('INVALID_RESEARCH_ACTION')
            state = current['state']
            status = state['status']
            pending = state.get('pending') or {}
            accepts = current['acceptsResponse']
            allowed = {'response': accepts and pending.get('request_id') == body.get('request_id'),
                       'review-templates': status == 'PARENT_TEMPLATE_REVIEW_REQUIRED',
                       'requirements': status == 'EVIDENCE_REQUIREMENTS_REQUIRED' and body.get('company_id') in state.get('companies', []),
                       'reply': status in ('PRE_INPUT', 'POST_INPUT') or 'researchReply' in current,
                       'advance': status in ('CREATED', 'PRE_INPUT', 'POST_INPUT', 'PARENT_TEMPLATE_REVIEW_REQUIRED',
                                             'EVIDENCE_REQUIREMENTS_REQUIRED') or accepts}
            if not allowed[action]:
                if (action == 'requirements' and status == 'AWAITING_RESPONSE'
                        and pending.get('identity', {}).get('role') == 'ANALYSIS'):
                    # A lost HTTP response may cause the browser to repeat the
                    # same registration after its first analysis was prepared.
                    # Read the verified DB freeze, then return the current view
                    # without registering again, advancing or sending the request.
                    pipeline = ResearchPipeline.open(run_path(self.root, name))
                    if pipeline.profile.reviewed:
                        frozen = pipeline.requirements.load(require_complete=False)
                        for company in frozen.companies:
                            if (company.company_id == body['company_id']
                                    and stable_sha256(company.reference_artifact['declarations'])
                                    == stable_sha256(body['declarations'])):
                                return self.snapshot(name)
                raise ValueError('RESEARCH_STAGE_MISMATCH')
            if action == 'advance' and accepts and not current['responseStored']:
                return current
            pipeline = ResearchPipeline.open(run_path(self.root, name))
            if action == 'response':
                pipeline.submit(body['request_id'], body['raw_text'])
            elif action == 'review-templates':
                pipeline.review_templates(body['profiles'], expected_state_sha256=body['expected_state_sha256'])
            elif action == 'requirements':
                pipeline.register_requirements(body['company_id'], body['declarations'])
            elif action == 'reply':
                if status == 'WAITING_INPUT':
                    pipeline.reply(body['reply'], research=True)
                else:
                    pipeline.reply(body['reply'])
            pipeline.advance()
            return self.snapshot(name)
