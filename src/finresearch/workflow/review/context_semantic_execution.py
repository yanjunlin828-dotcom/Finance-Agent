"""One explicitly budgeted offline review; the original journal owns its receipt.

ANALYSIS is the existing model/billing envelope, not financial acceptance.
The isolated checking packet has no financial records and its head is frozen.
Feedback remains advisory. No supplier client, repair loop or publisher exists.
"""
from dataclasses import dataclass,field
from decimal import Decimal
import hashlib
import json
from pathlib import Path
import time

from finresearch.contracts.context_semantic_review import SemanticReviewRequest
from finresearch.contracts.context_quality_v2 import ProjectionIdentity
from finresearch.contracts.experiment import StageExperimentIdentity,BatchMemberBudget
from finresearch.contracts.metrics import stable_sha256
from finresearch.contracts.quality_v1 import AnalysisPacketQuality
from finresearch.contracts.research_v2 import RuntimePolicy,PacketIdentity
from finresearch.model.persistent_budget import PersistentBudgetGuard
from finresearch.model.probe_guard import redact_sensitive
from finresearch.storage.local_paths import io_path,comparison_path
from finresearch.storage.research_store_v2 import encoded
from finresearch.storage.session_store import UnsafeResume,Cancelled,task_lock
from finresearch.workflow.review.context_semantic_review import load_analysis_subject,load_writer_subject,build_request,parse_feedback
from finresearch.workflow.orchestration.session_executor import atomic_artifact,validate_input_lock
from finresearch.workflow.experiments.stage_experiments import code_identity
from finresearch.workflow.orchestration.unified_session import UnifiedSession

ROOT=io_path(__file__).parents[4]
ADAPTER='context-semantic-review-1-offline'


def _read(path):return json.loads(io_path(path).read_text('utf8'))
def _location(path):return str(comparison_path(path)).casefold()


@dataclass
class ReplaySemanticReviewer:
    response:object
    calls:list=field(default_factory=list)

    def send(self,messages):
        self.calls.append(json.loads(encoded(messages)))
        response=self.response(messages) if callable(self.response) else self.response
        return response if isinstance(response,str) else encoded(response)


def _current_subject(source,kind,candidate_id,unit_ids):
    source.session.store.check_cancelled()
    task=source.session.store.task()
    if source.session.runtime.live_enabled or task['status'] in {'BLOCKED','FAILED','CANCELLED','COMPLETED','PARTIAL','WAITING_INPUT'}:
        raise UnsafeResume('Review requires a current uncancelled offline source, not a revived terminal task')
    if kind=='ANALYSIS':return load_analysis_subject(source,candidate_id,unit_ids)
    if kind=='WRITER':return load_writer_subject(source,candidate_id,unit_ids)
    raise ValueError('Unknown original review source kind')


def _authority(batch,member):
    with batch.transaction() as conn:
        exists=conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='semantic_review_preparation'").fetchone()
        row=conn.execute('SELECT payload,digest FROM semantic_review_preparation WHERE member_id=?',(member,)).fetchone() if exists else None
    if row is None:return None
    data=json.loads(row[0])
    if stable_sha256(data)!=row[1]:raise UnsafeResume('Original review preparation authority changed')
    return data


def _source_state(source):
    """Versioned authority plus input locks; no expensive validator replay."""
    sessions=[source.session]
    if getattr(source,'stages',None) is not None and source.stages.session is not source.session:
        sessions.append(source.stages.session)
    state=[]
    for session in sessions:
        task=session.store.task();session.store.check_cancelled()
        if task['status'] in {'BLOCKED','FAILED','CANCELLED','COMPLETED','PARTIAL','WAITING_INPUT'} or session.runtime.live_enabled:
            raise UnsafeResume('Semantic review source lifecycle does not allow a fresh call')
        validate_input_lock(session.source_root,task['manifest']['input_lock'])
        if session.research_control:session.research_control.check_time()
        state.append({'directory':_location(session.directory),'manifest_sha256':stable_sha256(task['manifest']),
            'revision':session.store.revision,
            'records_sha256':stable_sha256([r.model_dump(mode='json') for r in session.store.current_view()]),
            'relations_sha256':stable_sha256(session.store.relations())})
    return state


def _source_files(source,kind,candidate_id,identity):
    directory=source.session.directory
    registration=source.session.store.packet(identity['work_item_id'])
    files=[directory/registration['relative_path']]
    folder='author_messages' if kind=='WRITER' else 'analysis_messages'
    files.append(directory/folder/(identity['prompt_sha256']+'.json'))
    wire=registration.get('context_binding',{}).get('wire')
    derived=kind=='WRITER' and wire=='CONTEXT_WRITER_DELTA_1'
    analysis_delta=kind=='ANALYSIS' and wire=='CONTEXT_ANALYSIS_DELTA_1'
    if derived:
        archive=directory/'writer_repair_inputs'/(registration['context_binding']['artifact_id']+'.json')
        files.append(archive)
        files.extend(ROOT/p for p in _read(archive)['repair']['source_seal']['files'])
    elif not analysis_delta:
        files.append(directory/('writer_candidates' if kind=='WRITER' else 'analysis_candidates')/(candidate_id+'.json'))
    if kind=='WRITER':
        if (directory/'c5_artifact.json').exists():files.append(directory/'c5_artifact.json')
        if (directory/'pipeline_author.json').exists():
            files.append(directory/'pipeline_author.json')
            files.append(directory/'author_handoffs'/(_read(directory/'pipeline_author.json')['binding']['c5_artifact_id']+'.json'))
        files.extend((directory/'writer_candidates/checks'/candidate_id).glob('*.json'))
    else:
        index=directory/'analysis_context'/(identity['packet_sha256']+'.json')
        archive=directory/'projection_candidates'/(_read(index)['artifact_id']+'.json')
        files.extend([index,archive])
        if analysis_delta:
            repair=_read(archive)['repair'];base=repair['freeze']['scope']['target_base_identity']
            base_registration=source.session.store.packet(base['work_item_id'])
            files.extend([directory/base_registration['relative_path'],
                directory/'analysis_messages'/(base['prompt_sha256']+'.json'),
                directory/'analysis_context'/(base['packet_sha256']+'.json'),
                directory/'projection_candidates'/(repair['base_context']['artifact_id']+'.json'),
                directory/'analysis_repair_scopes'/(base['packet_sha256']+'.json'),
                directory/'analysis_candidate_reuse'/(repair['reuse_proof']['proof_id']+'.json')])
            files.extend(ROOT/p for p in repair['source_seal']['files'])
    return {p.relative_to(ROOT).as_posix():hashlib.sha256(p.read_bytes()).hexdigest() for p in files}


class SemanticReviewSession(UnifiedSession):
    def __init__(self,stage):
        self.review_stage=stage;self.stage_envelope=stage.envelope
        super().__init__(stage.directory,ROOT,RuntimePolicy(),contract_revision='unified_quality_1')

    def check_parent(self):self.review_stage.guard_fresh()

    def _check_inputs(self,*,allow_planning=False):
        super()._check_inputs(allow_planning=allow_planning)
        self.check_parent()

    def register_packet(self,packet,**kwargs):
        if packet.model_dump(mode='json')!=self.review_stage.record['packet']:
            raise UnsafeResume('Review stage can register only its exact empty checking packet')
        return super().register_packet(packet,**kwargs)

    def review_output_cap(self,identity):
        if identity!=self.review_stage.identity:raise UnsafeResume('Review call identity changed')
        return self.review_stage.request.limits.maximum_output_tokens


class SemanticReviewStage:
    @classmethod
    def freeze(cls,source,source_kind,candidate_id,request,batch,directory,experiment_id,
               public_model_config,context_limits,estimated_simulated_cost,authorization_reference):
        """Explicit controller action; no call or permission inherited from source."""
        directory=io_path(directory).resolve()
        if not directory.is_relative_to(ROOT/'storage') or directory.is_relative_to(source.session.directory):
            raise ValueError('Review execution must have an independent directory inside project storage')
        directory.parent.mkdir(parents=True,exist_ok=True)
        request=SemanticReviewRequest.model_validate(request)
        if _location(source.session.source_root)!=_location(ROOT):
            raise UnsafeResume('Semantic review cannot upgrade an old frozen source checkout')
        estimate=Decimal(estimated_simulated_cost)
        if (not estimate.is_finite() or estimate<0 or estimate>request.limits.maximum_simulated_cost
                or redact_sensitive(public_model_config)!=public_model_config):
            raise ValueError('Review requires finite explicit simulated cost and public model identity')
        policy=batch.policy;role=policy.role_envelopes.get('ANALYSIS')
        if (policy.mode!='OFFLINE_SIMULATED' or role is None
                or stable_sha256(public_model_config) not in policy.allowed_model_config_sha256
                or request.limits.maximum_output_tokens>role.maximum_output_tokens
                or estimate>role.maximum_call_reserve):
            raise UnsafeResume('Review model or envelope is outside the original offline batch')
        if request.limits.maximum_simulated_cost>policy.currency_limit:
            raise UnsafeResume('Explicit review member ceiling exceeds original batch grant')
        with task_lock(directory.parent/(directory.name+'.preparation.lock')):
            subject=_current_subject(source,source_kind,candidate_id,request.unit_ids)
            compiled=build_request(subject,request,context_limits)
            if compiled['measurement']['context_utf8_bytes']>role.maximum_wire_utf8_bytes:
                raise UnsafeResume('Actual review messages exceed original batch role wire limit')
            parent=source.session.store.task()['manifest'];revision=source.session.store.revision
            spec=parent['spec']
            if stable_sha256(spec['scope'])!=policy.scope_sha256:
                raise UnsafeResume('Review scope differs from its original batch authorization')
            seed=stable_sha256({'subject':subject['subject_id'],'request':request.model_dump(mode='json'),
                'directory':_location(directory),'compiled':stable_sha256(compiled)})
            work='semantic-review-'+seed[:32]
            packet=AnalysisPacketQuality(spec=spec,company_id=spec['scope']['companies'][0],work_item_id=work,
                input_revision=revision,objective='仅独立语义核对，不形成财务研究接受',records=[],
                delta={'effective_content_sha256':subject['subject_id']},coverage=[],protocol_limits=['NO_FINANCIAL_COMMIT'],
                capabilities=[],global_limits=['OFFLINE_SEMANTIC_REVIEW_ONLY'],
                context_policy={'adapter':ADAPTER,'subject_id':subject['subject_id'],
                    'authority':'EMPTY_REVIEW_CHECKING_VIEW_NOT_FINANCIAL_ANALYSIS'})
            projection=ProjectionIdentity(role='ANALYSIS',input_revision=revision,
                canonical_packet_sha256=stable_sha256(packet.model_dump(mode='json')),
                requirements_sha256=stable_sha256(request.model_dump(mode='json')),
                projection_sha256=stable_sha256(json.loads(compiled['messages'][1]['content'])),
                delivered_manifest_sha256=subject['subject_id'],schema_sha256=compiled['schema_sha256'],
                messages_sha256=compiled['prompt_sha256'],selection_rules_sha256=stable_sha256({'adapter':ADAPTER}))
            identity=StageExperimentIdentity(experiment_id=experiment_id,batch_id=policy.batch_id,
                batch_policy_sha256=batch.policy_sha256,parent_task_id=parent['task_id'],
                parent_manifest_sha256=stable_sha256(parent),parent_contract_revision='unified_quality_1',role='ANALYSIS',
                input_revision=revision,source_lock_sha256=stable_sha256(parent['input_lock']),
                accepted_findings_sha256=stable_sha256([r.model_dump(mode='json') for r in source.session.store.current_view()]),
                frozen_artifact_sha256=seed,projection_identity=projection,code_sha256=code_identity(ROOT),
                model_config_sha256=stable_sha256(public_model_config))
            member=BatchMemberBudget(member_id=experiment_id,member_kind='STAGE_EXPERIMENT',
                batch_policy_sha256=batch.policy_sha256,member_identity_sha256=stable_sha256(identity.model_dump(mode='json')),
                currency_limit=request.limits.maximum_simulated_cost,maximum_calls=1,
                authorization_reference=authorization_reference)
            stable={'adapter':ADAPTER,'identity':identity.model_dump(mode='json'),'member_budget':member.model_dump(mode='json'),
                'subject':subject,'compiled':compiled,'packet':packet.model_dump(mode='json'),
                'source':{'kind':source_kind,'candidate_id':candidate_id,'directory':_location(source.session.directory)},
                'public_model_config':public_model_config,'estimated_simulated_cost':str(estimate),
                'execution_directory':_location(directory),'scope':'SEMANTIC_REVIEW_ONLY_NOT_FULL_RESEARCH',
                'source_state':_source_state(source),
                'source_files':_source_files(source,source_kind,candidate_id,subject['source_binding']['identity']),
                'code_lock':{p.relative_to(ROOT).as_posix():hashlib.sha256(p.read_bytes()).hexdigest()
                    for p in sorted((ROOT/'src/finresearch').rglob('*.py'))}}
            existing=_authority(batch,experiment_id)
            export=directory.parent/(directory.name+'.preparation.json')
            if existing is not None:
                if any(existing.get(k)!=v for k,v in stable.items()):
                    raise UnsafeResume('Review preparation cannot change source, directory, scope or grant')
                if batch.member_budget(experiment_id)!=member:raise UnsafeResume('Original review member budget missing')
                atomic_artifact(export,encoded(existing))
                return cls(source,batch,directory,experiment_id)
            if export.exists():raise UnsafeResume('Unbound review export cannot recreate original authority')
            batch._can_send(batch.snapshot())
            parent_clock=source.session.research_control.time_snapshot() if source.session.research_control else None
            if parent_clock and parent_clock['expired']:raise UnsafeResume('Original source task time expired')
            now=time.time();remaining=min(request.limits.maximum_valid_seconds,parent_clock['remaining_seconds']) if parent_clock else request.limits.maximum_valid_seconds
            record={**stable,'frozen_at':now,'expires_at':now+remaining}
            record={'stage_id':stable_sha256(record),**record}
            batch.initialize_member_budget(identity.model_dump(mode='json'),member)
            with batch.transaction() as conn:
                conn.execute('CREATE TABLE IF NOT EXISTS semantic_review_preparation (member_id TEXT PRIMARY KEY,payload TEXT NOT NULL,digest TEXT NOT NULL)')
                old=conn.execute('SELECT payload FROM semantic_review_preparation WHERE member_id=?',(experiment_id,)).fetchone()
                if old is not None:raise UnsafeResume('Concurrent review preparation already exists')
                conn.execute('INSERT INTO semantic_review_preparation VALUES(?,?,?)',(experiment_id,encoded(record),stable_sha256(record)))
            atomic_artifact(export,encoded(record))
            return cls(source,batch,directory,experiment_id)

    def __init__(self,source,batch,directory,experiment_id):
        self.source,self.batch,self.directory=source,batch,io_path(directory).resolve()
        self.record=record=_authority(batch,experiment_id)
        if record is None or record['execution_directory']!=_location(self.directory):
            raise UnsafeResume('Review requires its original preparation authority and directory')
        if record['stage_id']!=stable_sha256({k:v for k,v in record.items() if k!='stage_id'}):
            raise UnsafeResume('Review preparation digest changed')
        export=self.directory.parent/(self.directory.name+'.preparation.json')
        if _read(export)!=record or batch.member_budget(experiment_id)!=BatchMemberBudget.model_validate(record['member_budget']):
            raise UnsafeResume('Review export or original member budget changed')
        validate_input_lock(ROOT,record['code_lock'])
        self.request=SemanticReviewRequest.model_validate(record['compiled']['identity']['request'])
        self.envelope={'stage_id':record['stage_id'],'identity':record['identity'],'member_budget':record['member_budget'],
            'adapter':ADAPTER,'scope':record['scope']}
        self.task_id='semantic-review-'+record['stage_id'][:32]
        binding={'adapter':ADAPTER,'stage':self.envelope,'task_id':self.task_id,'reservation_member_id':experiment_id,
            'task_directory':_location(self.directory),'preparation_sha256':stable_sha256(record)}
        with task_lock(self.directory.parent/(self.directory.name+'.execution.lock')):
            database=self.directory/'session.sqlite';budget_file=self.directory/'review_budget.sqlite'
            new=not self.directory.exists()
            batch.bind_stage_execution(experiment_id,record['identity'],binding)
            batch.stage_initialization(experiment_id,binding,new_execution=new,database_exists=database.exists())
            if self.directory.exists() and not (self.directory/'execution.json').exists():
                raise UnsafeResume('Review execution marker is missing; never reconstruct a consumed task')
            if database.exists() and not budget_file.exists():raise UnsafeResume('Review task budget missing; never reset')
            atomic_artifact(self.directory/'execution.json',encoded(binding))
            config={'provider':'OFFLINE_FIXTURE','model':record['identity']['model_config_sha256'],
                'credential_present':True,'status':'READY_FOR_LIVE_PROBE','approved_external_data_scope':'OFFLINE_SEMANTIC_REVIEW_ONLY',
                'currency_limit':str(self.request.limits.maximum_simulated_cost),'maximum_total_calls':1,
                'maximum_attempts_per_probe':1,'online_probe_ids':['offline'],
                'single_call_timeout_seconds':self.request.limits.maximum_valid_seconds,
                'maximum_input_tokens':self.request.limits.maximum_request_utf8_bytes,
                'maximum_output_tokens':self.request.limits.maximum_output_tokens}
            self.budget=PersistentBudgetGuard(config,budget_file)
            self.session=SemanticReviewSession(self)
            manifest={'schema_version':2,'task_id':self.task_id,'draft':None,'spec':record['packet']['spec'],
                'input_lock':record['code_lock'],'runtime_sha256':stable_sha256(self.session.runtime.model_dump(mode='json')),
                'execution_contract_revision':'unified_quality_1','context_semantic_review_stage':{
                    'adapter':ADAPTER,'stage_id':record['stage_id'],'preparation_sha256':stable_sha256(record)}}
            with self.session.store.transaction() as conn:
                old=conn.execute('SELECT manifest FROM task WHERE id=1').fetchone()
                if old is None:
                    conn.execute("INSERT INTO task VALUES(1,?,?, 'CREATED',0)",(encoded(manifest),stable_sha256(manifest)))
                    conn.execute('INSERT INTO research_head VALUES(1,?,?,0)',(record['identity']['input_revision'],stable_sha256(manifest['spec'])))
                    conn.execute("INSERT INTO stage_status VALUES(1,'NOT_STARTED','NOT_STARTED','NOT_AVAILABLE')")
                elif json.loads(old[0])!=manifest:raise UnsafeResume('Review task manifest changed')
            from finresearch.workflow.experiments.experiment_calls import attach_batch
            attach_batch(self.session,batch,_stage=self.envelope)
            packet=AnalysisPacketQuality.model_validate(record['packet']);compiled=record['compiled']
            if packet.work_item_id not in self.session.store.work_ids():
                self.identity=self.session.register_packet(packet,prompt_sha256=compiled['prompt_sha256'],
                    schema_sha256=compiled['schema_sha256'],model_config_sha256=record['identity']['model_config_sha256'],
                    interpretation_sha256=stable_sha256({'adapter':ADAPTER,'stage_id':record['stage_id']}))
                atomic_artifact(self.directory/'analysis_messages'/(self.identity.prompt_sha256+'.json'),encoded(compiled['messages']))
            else:self.identity=self.session.read_packet_artifact(packet.work_item_id)[0]
            actual,raw=self.session.read_packet_artifact(packet.work_item_id)
            expected=PacketIdentity(work_item_id=packet.work_item_id,role='ANALYSIS',company_id=packet.company_id,
                spec_sha256=packet.spec.digest,goal_version=packet.spec.goal_version,input_revision=packet.input_revision,
                packet_sha256=stable_sha256(record['packet']),prompt_sha256=compiled['prompt_sha256'],
                schema_sha256=compiled['schema_sha256'],model_config_sha256=record['identity']['model_config_sha256'],
                interpretation_sha256=stable_sha256({'adapter':ADAPTER,'stage_id':record['stage_id']}))
            if (actual!=expected or raw!=record['packet']
                    or _read(self.directory/'analysis_messages'/(actual.prompt_sha256+'.json'))!=compiled['messages']):
                raise UnsafeResume('Actual review packet or messages changed')
            with self.session.store.transaction() as conn:
                conn.execute('UPDATE research_head SET frozen=1 WHERE id=1')
            batch.stage_initialization(experiment_id,binding,new_execution=False,database_exists=True,ready=True)

    def guard_fresh(self):
        if time.time()>=self.record['expires_at']:raise UnsafeResume('Original semantic review deadline expired')
        self.guard_source()

    def guard_source(self):
        """A completed review may outlive its send deadline, never its source."""
        if _location(self.source.session.directory)!=self.record['source']['directory']:
            raise UnsafeResume('Review source directory changed')
        if stable_sha256(self.source.session.store.task()['manifest'])!=self.record['identity']['parent_manifest_sha256'] or self.source.session.store.revision!=self.record['identity']['input_revision']:
            raise UnsafeResume('Review original source manifest or revision changed')
        if _source_state(self.source)!=self.record['source_state']:
            raise UnsafeResume('Review original versioned source authority changed')
        binding=self.record['subject']['source_binding']
        receipt=self.source.session.store.work(binding['identity']['work_item_id'])['receipt']
        if receipt is None or stable_sha256(receipt)!=binding['receipt_sha256']:
            raise UnsafeResume('Review original source receipt changed')
        validate_input_lock(ROOT,self.record['source_files'])
        if _authority(self.batch,self.record['identity']['experiment_id'])!=self.record:
            raise UnsafeResume('Original review preparation changed')

    def run(self,client,*,hooks=None):
        if type(client) is not ReplaySemanticReviewer:raise ValueError('Only explicit offline ReplaySemanticReviewer is executable')
        validate_input_lock(ROOT,self.record['code_lock'])
        # Original coordinator recovers reliable replies before fresh-call guards.
        receipt=self.session.batch_calls.call(self.identity.work_item_id,
            callback=lambda:{'raw_text':client.send(self.record['compiled']['messages'])},
            simulation_budget=self.budget,estimated_cost=Decimal(self.record['estimated_simulated_cost']),
            messages=self.record['compiled']['messages'],**(hooks or {}))
        if receipt['identity']!=self.identity.model_dump(mode='json'):
            raise UnsafeResume('Reliable review receipt belongs to another identity')
        raw=receipt['response']['raw_text']
        try:
            feedback=parse_feedback(self.record['subject'],self.record['compiled'],raw)
            status='REVIEW_FEEDBACK_WITH_UNKNOWNS' if feedback['unable_unit_ids'] else 'REVIEW_FEEDBACK_AVAILABLE'
            report={'status':status,'feedback':feedback,'actual_reliable_review_receipt_verified':True,
                'receipt_sha256':stable_sha256(receipt),'identity':receipt['identity'],
                'requires_source_revalidation_before_any_repair':True,'semantic_certification':False,
                'formal_acceptance_granted':False,'automatic_repair':False}
            category=None
        except ValueError as exc:
            from pydantic import ValidationError
            category='JSON_SCHEMA' if isinstance(exc,(json.JSONDecodeError,ValidationError)) else 'CONTENT_SEMANTIC'
            report={'status':'MODEL_OUTPUT_INVALID','errors':[str(exc)],'failure_category':category,
                'receipt_sha256':stable_sha256(receipt),'actual_reliable_review_receipt_verified':True,
                'semantic_certification':False,'formal_acceptance_granted':False,'automatic_repair':False}
        with task_lock(self.session.lock_path):
            self.session.store.check_cancelled()
            with self.session.store.transaction() as conn:
                conn.execute('CREATE TABLE IF NOT EXISTS semantic_review_feedback (id INTEGER PRIMARY KEY,payload TEXT NOT NULL,digest TEXT NOT NULL)')
                old=conn.execute('SELECT payload FROM semantic_review_feedback WHERE id=1').fetchone()
                if old and json.loads(old[0])!=report:raise UnsafeResume('Reliable review feedback cannot be overwritten')
                conn.execute('INSERT OR IGNORE INTO semantic_review_feedback VALUES(1,?,?)',(encoded(report),stable_sha256(report)))
            atomic_artifact(self.directory/'feedback.json',encoded(report))
        self.session.batch_calls.result(self.identity.work_item_id,category)
        return report
