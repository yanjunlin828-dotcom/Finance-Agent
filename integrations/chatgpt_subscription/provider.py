"""Optional response producer using only the existing public research boundary."""
from importlib.metadata import version as package_version
import json
import time

from finresearch.interface import ResearchPipeline
from finresearch.interface.pipeline import IMPORTED_CODE
from finresearch.contracts.planning_tree import QUESTION_TREE_V1
from finresearch.contracts.research_v2 import PlanningRequest
from finresearch.storage.local_paths import io_path
from finresearch.storage.session_store import task_lock
from finresearch.workflow.orchestration.input_check_scope import release_static_inputs

from .account import AccountStore
from .contracts import (VERSION, IntegrationError, SubscriptionConfig, SubscriptionPolicy,
    adapter_inventory, digest, encoded, read_json, utc_now, write_json)
from .ledger import Ledger
from .transport import request_body, send, completed_text, StreamFailure, known_failure_usage

STOP_STATES = frozenset(('MODEL_OUTPUT_INVALID','INVALID','REJECTED','RESOURCE_STOPPED',
    'CONTEXT_INSUFFICIENT','REQUIRES_NEW_SNAPSHOT','CANCELLED','PUBLISHED'))


def dependencies():
    return {name:package_version(name) for name in ('openai','httpx','cryptography','pydantic','portalocker')}


def task_identity(pipeline):
    manifest=pipeline.session.store.task()['manifest']
    return {k:manifest[k] for k in ('task_id','runtime_sha256','execution_contract_revision')}


class ChatGPTSubscriptionProvider:
    @classmethod
    def create(cls, root, directory, request, envelope, config, policy, *, account_alias, model_catalog,
               context_profile='CONTEXT_PIPELINE_OFFLINE_2',analysis_ingress='CONTEXT_ANALYSIS_CHOICES_2', planning_ingress=None,
               public_filing_policy=None):
        root,directory=io_path(root),io_path(directory)
        config=SubscriptionConfig.model_validate(config)
        policy=SubscriptionPolicy.model_validate(policy)
        if policy.purpose not in {'RESEARCH','PLANNING_EVALUATION'}:
            raise IntegrationError('RESEARCH_PROVIDER_REQUIRES_RESEARCH_POLICY')
        if (policy.scope_sha256!=digest(request['explicit_scope'])
                or policy.maximum_calls>envelope['limits']['maximum_total_model_calls']
                or policy.maximum_elapsed_seconds>envelope['limits']['maximum_elapsed_seconds']
                or policy.maximum_response_utf8_bytes>envelope['maximum_response_utf8_bytes']
                or config.maximum_wire_utf8_bytes>envelope['maximum_message_utf8_bytes']):
            raise IntegrationError('SUBSCRIPTION_POLICY_EXCEEDS_OR_DIFFERS_FROM_RESEARCH_SCOPE')
        AccountStore.alias(account_alias)
        if (model_catalog.get('registration_sha256')!=policy.account_registration_sha256
                or config.model not in [m.get('slug') for m in model_catalog.get('models',[])]):
            raise IntegrationError('MODEL_NOT_AVAILABLE_FOR_AUTHORIZED_ACCOUNT')
        if directory.exists():raise IntegrationError('NEW_SUBSCRIPTION_TASK_REQUIRED_NO_RETROFIT')
        if not directory.is_relative_to(root/'storage/pipeline_runs') or directory==root/'storage/pipeline_runs':
            raise IntegrationError('RESEARCH_OUTPUT_DIRECTORY_OUTSIDE_SUPPORTED_ROOT')
        # Freeze the same normalized request used by the public core. Optional
        # defaults must not turn an interrupted creation into a different task.
        request=PlanningRequest.model_validate(request).model_dump(mode='json')
        creation={'version':VERSION,'directory':str(directory),'config':config.model_dump(mode='json'),
            'policy':policy.model_dump(mode='json'),'account_alias':account_alias,'model_catalog':model_catalog,
            'request':request,'envelope':envelope,'context_profile':context_profile,'analysis_ingress':analysis_ingress,
            'adapter_inventory':adapter_inventory(),'dependencies':dependencies(),'created_epoch':time.time(),
            'core_inventory_sha256':digest(IMPORTED_CODE)}
        if planning_ingress is not None:
            if planning_ingress != QUESTION_TREE_V1:
                raise IntegrationError('UNSUPPORTED_SUBSCRIPTION_PLANNING_INGRESS')
            creation['planning_ingress'] = planning_ingress
        if public_filing_policy is not None:
            from finresearch.workflow.orchestration.public_filings import PublicFilingPolicy
            if planning_ingress != QUESTION_TREE_V1 or policy.purpose != 'RESEARCH':
                raise IntegrationError('PUBLIC_SOURCES_REQUIRE_TREE_RESEARCH')
            creation['public_filing_policy'] = PublicFilingPolicy.model_validate(public_filing_policy).model_dump(mode='json')
        # A durable, per-path creation intent precedes creation of the core run.
        init_path=root/'storage/subscription_initializations'/(digest(str(directory))+'.json')
        with task_lock(init_path.with_suffix('.lock')):
            if init_path.exists():raise IntegrationError('ORIGINAL_CREATION_INTENT_EXISTS_RECOVER_DO_NOT_RESET')
            write_json(init_path,creation,immutable=True)
            pipeline=cls._create_pipeline(root,directory,creation)
            return cls._initialize(pipeline,creation)

    @staticmethod
    def _create_pipeline(root,directory,creation):
        evaluation=creation['policy']['purpose']=='PLANNING_EVALUATION'
        return ResearchPipeline.create(root,directory,creation['request'],creation['envelope'],
            context_profile=creation['context_profile'],analysis_ingress=creation['analysis_ingress'],
            public_filing_policy=creation.get('public_filing_policy'),
            planning_ingress=creation.get('planning_ingress', QUESTION_TREE_V1 if evaluation else None))

    @classmethod
    def _binding_for(cls,pipeline,creation):
        return {**{k:creation[k] for k in ('version','config','policy','account_alias','model_catalog',
            'adapter_inventory','dependencies','created_epoch','core_inventory_sha256')},'directory':str(pipeline.directory),
            'pipeline_sha256':digest(pipeline.config),'task_identity':task_identity(pipeline)}

    @classmethod
    def _initialize(cls,pipeline,creation):
        binding=cls._binding_for(pipeline,creation)
        ledger=Ledger(pipeline.directory/'subscription',binding,create=True)
        obj=cls(pipeline,ledger)
        pipeline.advance()  # Only creates the next request; never sends to a model.
        return obj

    @classmethod
    def recover_initialization(cls,root,directory):
        root,directory=io_path(root),io_path(directory)
        path=root/'storage/subscription_initializations'/(digest(str(directory))+'.json')
        if not path.is_file():raise IntegrationError('ORIGINAL_CREATION_INTENT_MISSING')
        with task_lock(path.with_suffix('.lock')):
            creation=read_json(path)
            if (creation['directory']!=str(directory) or creation['adapter_inventory']!=adapter_inventory()
                    or creation['dependencies']!=dependencies()
                    or creation.get('core_inventory_sha256')!=digest(IMPORTED_CODE)):
                raise IntegrationError('CREATION_IDENTITY_CHANGED')
            if not directory.exists():
                pipeline=cls._create_pipeline(root,directory,creation)
            else:
                pipeline=ResearchPipeline.open(directory)
            expected=creation['request']
            from finresearch.workflow.orchestration.context_profiles import analysis_ingress_manifest
            planning = creation.get('planning_ingress', QUESTION_TREE_V1 if creation['policy']['purpose']=='PLANNING_EVALUATION' else None)
            analysis = analysis_ingress_manifest(creation['context_profile'], creation['analysis_ingress'])
            if (pipeline.config['request']!=expected or pipeline.envelope!=creation['envelope']
                    or pipeline.config['workflow'] != creation['context_profile']
                    or pipeline.config.get('planning_ingress') != planning or pipeline.config.get('analysis_ingress') != analysis
                    or pipeline.config.get('public_filing_policy') != creation.get('public_filing_policy')
                    or (directory/'provider').exists()):
                raise IntegrationError('PARTIAL_INITIALIZATION_NOT_SAFE_TO_COMPLETE')
            if (directory/'subscription/execution.sqlite').is_file():
                Ledger.restore_binding_export(directory/'subscription',cls._binding_for(pipeline,creation))
                return cls.open(directory)
            if (pipeline.batch.snapshot()['calls'] or (directory/'responses').exists()
                    or (directory/'subscription').exists()):
                raise IntegrationError('PARTIAL_INITIALIZATION_NOT_SAFE_TO_COMPLETE')
            return cls._initialize(pipeline,creation)

    @classmethod
    def open(cls,directory):
        directory=io_path(directory)
        if (directory/'provider').exists():raise IntegrationError('DEEPSEEK_TASK_CANNOT_USE_SUBSCRIPTION')
        path=directory/'subscription/binding.json'
        if not path.is_file():raise IntegrationError('ORIGINAL_SUBSCRIPTION_BINDING_MISSING')
        binding=read_json(path)
        return cls(ResearchPipeline.open(directory),Ledger(directory/'subscription',binding))

    def __init__(self,pipeline,ledger):
        self.pipeline,self.ledger=pipeline,ledger
        self.binding=ledger.binding
        self.config=SubscriptionConfig.model_validate(self.binding['config'])
        self.policy=SubscriptionPolicy.model_validate(self.binding['policy'])
        self._check()

    def _check(self):
        if (self.binding['version']!=VERSION or self.binding['directory']!=str(self.pipeline.directory)
                or self.binding['pipeline_sha256']!=digest(self.pipeline.config)
                or self.binding['task_identity']!=task_identity(self.pipeline)
                or self.binding.get('core_inventory_sha256')!=digest(IMPORTED_CODE)
                or self.binding['adapter_inventory']!=adapter_inventory()
                or self.binding['dependencies']!=dependencies()
                or (self.pipeline.directory/'provider').exists()):
            raise IntegrationError('ORIGINAL_ADAPTER_TASK_OR_MODEL_IDENTITY_CHANGED')
        if self.policy.purpose=='PLANNING_EVALUATION' and self.pipeline.planning_ingress!=QUESTION_TREE_V1:
            raise IntegrationError('PLANNING_EVALUATION_REQUIRES_QUESTION_TREE')

    def status(self):
        self._check()
        return {'adapter':VERSION,'execution_mode':self.policy.execution_mode,
            'model':self.config.model,'account_registration_sha256':self.policy.account_registration_sha256,
            'engine':self.pipeline.status(),'subscription':self.ledger.snapshot(),
            'semantic_certification':False,'invoice_verified':False}

    def preflight(self):
        self._check();engine=self.pipeline.status();pending=engine.get('pending')
        result={'engine_status':engine['status'],'generation_calls':0,'network_send':False,
            'account_quota_available':None,'subscription':self.ledger.snapshot()}
        if pending:
            body=request_body(self.config,pending)
            role=pending['identity']['role'];self.ledger.check_capacity(role)
            result.update(request_id=pending['request_id'],role=role,body_utf8_bytes=len(encoded(body).encode('utf8')),
                model=self.config.model,server_output_token_limit=None,
                maximum_stream_utf8_bytes=self.config.maximum_stream_utf8_bytes,
                maximum_event_utf8_bytes=self.config.maximum_event_utf8_bytes,
                maximum_stream_events=self.config.maximum_stream_events,
                maximum_response_utf8_bytes=self.policy.maximum_response_utf8_bytes)
        return result

    def _check_cancelled(self):
        if self.pipeline.session.store.task().get('cancel_requested'):
            raise IntegrationError('RESEARCH_TASK_CANCELLED')
        if time.time()>=self.binding['created_epoch']+self.policy.maximum_elapsed_seconds:
            raise IntegrationError('SUBSCRIPTION_ELAPSED_TIME_LIMIT')

    def _apply(self,identifier):
        row=self.ledger.row(identifier)
        receipt=json.loads(row['receipt']);self.ledger.export_receipt(identifier)
        if self.pipeline.session.store.task().get('cancel_requested'):
            if row['state']=='RECEIPT_COMPLETE':self.ledger.transition(identifier,'RECEIPT_COMPLETE','CANCELLED_RECEIPT')
            self.ledger.stop('USER_CANCELLED');return self.status()
        state=self.pipeline.status();pending=state.get('pending')
        # submit is idempotent only for the exact immutable reply. Validate exports too.
        response_path=self.pipeline.directory/'responses'/(identifier+'.json')
        if response_path.exists():
            saved=read_json(response_path)
            if saved.get('request_id')!=identifier or saved.get('raw_text')!=receipt['raw_text']:
                raise IntegrationError('RESEARCH_REPLY_DIFFERS_FROM_ORIGINAL_SUPPLIER_RECEIPT')
        else:
            if not pending or pending['request_id']!=identifier:
                raise IntegrationError('SUPPLIER_RECEIPT_IS_NOT_CURRENT_PENDING')
            self.pipeline.submit(identifier,receipt['raw_text'])
        if row['state']=='RECEIPT_COMPLETE':self.ledger.transition(identifier,'RECEIPT_COMPLETE','SUBMITTED')
        engine=self.pipeline.advance()
        self.ledger.transition(identifier,'SUBMITTED','APPLIED')
        if engine['status'] in STOP_STATES:self.ledger.stop(engine['status'])
        elif self.policy.purpose=='PLANNING_EVALUATION':self.ledger.stop('PLANNING_EVALUATION_COMPLETE')
        return self.status()

    def advance(self, *, fixture_sender=None, accounts=None, after_receipt=None, observe_output=None, expected_request_id=None):
        with task_lock(self.pipeline.directory/'subscription/execution.lock'):
            self._check()
            # Recover a reliable original receipt before any new generation.
            for item in self.ledger.snapshot()['calls_by_state']:
                if item['state'] in ('SEND_INTENT','RECEIPT_COMPLETE','SUBMITTED') and expected_request_id is not None and item['id'] != expected_request_id:
                    raise IntegrationError('STALE_SUBSCRIPTION_REQUEST')
                if item['state'] in ('UNKNOWN','FAILED_RESPONSE'):
                    receipt = json.loads(self.ledger.row(item['id'])['receipt'] or '{}')
                    self.ledger.stop(receipt.get('error_code') or item['state'])
                    return self.status()
                if item['state']=='SEND_INTENT':
                    self.ledger.transition(item['id'],'SEND_INTENT','UNKNOWN')
                    self.ledger.stop('UNKNOWN');return self.status()
                if item['state'] in ('RECEIPT_COMPLETE','SUBMITTED'):
                    return self._apply(item['id'])
            if self.ledger.snapshot()['stop']:return self.status()
            engine=self.pipeline.advance()
            if engine['status'] in STOP_STATES:
                self.ledger.stop(engine['status']);return self.status()
            if engine['status']!='AWAITING_RESPONSE':return self.status()
            pending=engine['pending'];role=pending['identity']['role'];identifier=pending['request_id']
            if expected_request_id is not None and identifier != expected_request_id:
                raise IntegrationError('STALE_SUBSCRIPTION_REQUEST')
            if self.ledger.row(identifier) is not None:
                raise IntegrationError('PENDING_REQUEST_ALREADY_HAS_A_CALL_NO_RESEND')
            try:
                body=request_body(self.config,pending)
                self.ledger.check_capacity(role)
                self._check_cancelled()
                release_static_inputs()
                token=None
                if self.policy.execution_mode=='SUBSCRIPTION_FIXTURE':
                    if not callable(fixture_sender) or accounts is not None:
                        raise IntegrationError('FIXTURE_REQUIRES_EXPLICIT_SENDER_AND_NO_ACCOUNT_ACCESS')
                else:
                    if fixture_sender is not None:raise IntegrationError('LIVE_MODE_CANNOT_USE_FIXTURE_SENDER')
                    accounts=accounts or AccountStore()
                    token=accounts.access_token(self.binding['account_alias'],self.policy.account_registration_sha256)
                self._check_cancelled()
                request={'request_id':identifier,'pending_identity':pending['identity'],'body':body,
                    'original_messages_sha256':digest(pending['messages']),'body_sha256':digest(body),
                    'binding_sha256':digest(self.binding),'started_at_utc':utc_now()}
                self.ledger.intent(identifier,role,request)
            except IntegrationError as exc:
                if expected_request_id is None or str(exc) not in {
                        'SUBSCRIPTION_CALL_LIMIT_OR_WRITER_HOLD', 'SUBSCRIPTION_ELAPSED_TIME_LIMIT',
                        'FULL_API_REQUEST_EXCEEDS_BYTE_LIMIT_NO_TRUNCATION'}:
                    raise
                self.ledger.stop(str(exc))
                return self.status()
            deadline=time.monotonic()+min(self.config.single_call_timeout_seconds,
                max(0,self.binding['created_epoch']+self.policy.maximum_elapsed_seconds-time.time()))
            try:
                preview = {'observe_output': observe_output} if observe_output is not None else {}
                result=(fixture_sender(body) if fixture_sender is not None else send(self.config,body,token,
                    maximum_bytes=self.policy.maximum_response_utf8_bytes,deadline=deadline,
                    check_cancelled=self._check_cancelled,**preview))
                if expected_request_id is not None and time.monotonic() >= deadline:
                    raise StreamFailure('SUBSCRIPTION_CALL_DEADLINE_EXCEEDED', evidence={'response':result['response']}, reliable=True)
                if (completed_text(result['response'])!=result['raw_text']
                        or result['response'].get('model')!=self.config.model):
                    raise StreamFailure('SUPPLIER_FINAL_TEXT_OR_MODEL_DIFFERS',evidence={'response':result['response']},reliable=True)
                if len(result['raw_text'].encode('utf8'))>self.policy.maximum_response_utf8_bytes:
                    raise StreamFailure('FINAL_OUTPUT_EXCEEDS_BYTE_LIMIT',reliable=True)
                if token and token in encoded(result):
                    raise StreamFailure('RESPONSE_CONTAINS_CREDENTIAL',reliable=True)
            except StreamFailure as failure:
                evidence=failure.evidence
                if token and token in encoded(evidence):evidence={'redacted':'CREDENTIAL_PRESENT'}
                self.ledger.receipt(identifier,{'error_code':failure.code,'evidence':evidence,
                    'finished_at_utc':utc_now(),'usage':known_failure_usage(failure)},state='FAILED_RESPONSE' if failure.reliable else 'UNKNOWN')
                self.ledger.stop(failure.code);return self.status()
            except Exception:
                self.ledger.receipt(identifier,{'error_code':'GENERATION_OUTCOME_UNKNOWN','usage':None,
                    'finished_at_utc':utc_now()},state='UNKNOWN')
                self.ledger.stop('UNKNOWN');return self.status()
            receipt={**result,'request_id':identifier,'pending_identity':pending['identity'],
                'body_sha256':digest(body),'binding_sha256':digest(self.binding),
                'execution_mode':self.policy.execution_mode,'finished_at_utc':utc_now()}
            self.ledger.receipt(identifier,receipt)
            if after_receipt:after_receipt(receipt)
            return self._apply(identifier)

    def cancel(self):
        # Core cancellation is visible to an in-flight stream without waiting for its lock.
        self.pipeline.cancel();self.ledger.stop('USER_CANCELLED')
        return self.status()


PROBE_MESSAGES=[{'role':'system','content':'This is a connectivity check. Return JSON only, with no tool calls.'},
    {'role':'user','content':'Reply with exactly this JSON object: {"connected":true}'}]
PROBE_SCOPE={'purpose':'CHATGPT_SUBSCRIPTION_CONNECTIVITY_PROBE','messages':PROBE_MESSAGES}


def probe(root,directory,config,policy, *, account_alias,model_catalog,accounts=None):
    """One explicitly authorized inference, durable and never retried on reopen."""
    root,directory=io_path(root),io_path(directory)
    config=SubscriptionConfig.model_validate(config);policy=SubscriptionPolicy.model_validate(policy)
    if (policy.purpose!='PROBE' or policy.execution_mode!='CHATGPT_SUBSCRIPTION_LIVE'
            or policy.maximum_calls!=1 or policy.scope_sha256!=digest(PROBE_SCOPE)):
        raise IntegrationError('PROBE_REQUIRES_EXACT_SINGLE_CALL_LIVE_AUTHORIZATION')
    if (directory.exists() or not directory.is_relative_to(root/'storage/pipeline_runs')
            or directory==root/'storage/pipeline_runs'):
        raise IntegrationError('PROBE_REQUIRES_NEW_SUPPORTED_DIRECTORY')
    if (model_catalog.get('registration_sha256')!=policy.account_registration_sha256
            or config.model not in [m.get('slug') for m in model_catalog.get('models',[])]):
        raise IntegrationError('PROBE_MODEL_OR_ACCOUNT_UNAVAILABLE')
    token=(accounts or AccountStore()).access_token(account_alias,policy.account_registration_sha256)
    pending={'identity':{'role':'PROBE'},'messages':PROBE_MESSAGES}
    body=request_body(config,pending);identifier=digest({'directory':str(directory),'body':body})
    binding={'version':VERSION,'config':config.model_dump(mode='json'),'policy':policy.model_dump(mode='json'),
        'account_alias':account_alias,'model_catalog':model_catalog,'directory':str(directory),
        'adapter_inventory':adapter_inventory(),'dependencies':dependencies(),'created_epoch':time.time()}
    directory.mkdir(parents=True,exist_ok=False)
    write_json(directory/'subscription_probe.json',{'binding_sha256':digest(binding),'not_financial_research':True},immutable=True)
    ledger=Ledger(directory/'subscription',binding,create=True)
    with task_lock(directory/'subscription/execution.lock'):
        ledger.intent(identifier,'PROBE',{'body':body,'body_sha256':digest(body),'started_at_utc':utc_now()})
        try:
            result=send(config,body,token,maximum_bytes=policy.maximum_response_utf8_bytes,
                deadline=time.monotonic()+min(config.single_call_timeout_seconds,policy.maximum_elapsed_seconds))
            if token in encoded(result):raise StreamFailure('RESPONSE_CONTAINS_CREDENTIAL',reliable=True)
            ledger.receipt(identifier,{**result,'finished_at_utc':utc_now(),'execution_mode':policy.execution_mode})
        except StreamFailure as failure:
            evidence=failure.evidence
            if token in encoded(evidence):evidence={'redacted':'CREDENTIAL_PRESENT'}
            ledger.receipt(identifier,{'error_code':failure.code,'evidence':evidence,'usage':known_failure_usage(failure)},
                state='FAILED_RESPONSE' if failure.reliable else 'UNKNOWN')
            ledger.stop(failure.code)
            return {'status':'PROBE_FAILED','subscription':ledger.snapshot()}
        except Exception:
            ledger.receipt(identifier,{'error_code':'PROBE_OUTCOME_UNKNOWN','usage':None},state='UNKNOWN')
            ledger.stop('UNKNOWN')
            return {'status':'PROBE_FAILED','subscription':ledger.snapshot()}
        try:accepted=json.loads(result['raw_text'])=={'connected':True} and result['response'].get('model')==config.model
        except ValueError:accepted=False
        ledger.transition(identifier,'RECEIPT_COMPLETE','APPLIED')
        ledger.stop('PROBE_COMPLETE' if accepted else 'PROBE_UNEXPECTED_ANSWER')
        return {'status':'CONNECTED' if accepted else 'PROBE_UNEXPECTED_ANSWER','subscription':ledger.snapshot(),
            'response_model':result['response'].get('model'),'usage':result['usage']}
