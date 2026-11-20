"""Explicit offline article-review stop, disposition and original publication.

The task must select this mode at creation. This module owns orchestration
metadata only: no financial acceptance, writer retry or model score authority.
"""
import json
import re

from finresearch.contracts.metrics import stable_sha256
from finresearch.storage.research_store_v2 import encoded
from finresearch.storage.session_store import UnsafeResume
from finresearch.storage.local_paths import comparison_path
from finresearch.workflow.review.context_semantic_execution import SemanticReviewStage
from finresearch.workflow.review.context_semantic_review import parse_feedback
from finresearch.workflow.orchestration.session_executor import atomic_artifact,validate_input_lock

REVIEW_MODE='EXPLICIT_OFFLINE_REVIEW_1'
MEMBER='explicit-article-semantic-review'


def _read(path):return json.loads(path.read_text('utf8'))


def _entry(session,name):
    with session.store.transaction() as conn:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='article_review_control'").fetchone():return None
        row=conn.execute('SELECT payload,digest FROM article_review_control WHERE name=?',(name,)).fetchone()
    if row is None:return None
    data=json.loads(row[0])
    if stable_sha256(data)!=row[1]:raise UnsafeResume('Article review control authority changed')
    return data


def _save(session,name,data):
    session.store.check_cancelled()
    with session.store.transaction() as conn:
        conn.execute('CREATE TABLE IF NOT EXISTS article_review_control (name TEXT PRIMARY KEY,payload TEXT NOT NULL,digest TEXT NOT NULL)')
        row=conn.execute('SELECT payload,digest FROM article_review_control WHERE name=?',(name,)).fetchone()
        if row and (json.loads(row[0])!=data or row[1]!=stable_sha256(data)):
            raise UnsafeResume('Article review control cannot be replaced')
        conn.execute('INSERT OR IGNORE INTO article_review_control VALUES(?,?,?)',(name,encoded(data),stable_sha256(data)))
    atomic_artifact(session.directory/'article_review_control'/(name+'.json'),encoded(data))


def _require(pipeline):
    if pipeline.config.get('publication_review')!=REVIEW_MODE:
        raise UnsafeResume('Article review requires its mode frozen at task creation')
    if pipeline.session.runtime.live_enabled or (pipeline.directory/'provider').exists():
        raise UnsafeResume('Article review controller is offline-only')
    pipeline.session.store.check_cancelled()
    if pipeline.session.store.task()['status'] in {'COMPLETED','PARTIAL','FAILED','BLOCKED'}:
        raise UnsafeResume('Article review cannot revive a terminal or blocked parent task')


def _snapshot(assembler,prepared=None):
    if prepared is None:prepared=assembler.load()
    receipt=assembler.session.store.work(prepared.identity.work_item_id)['receipt']
    validation=assembler.ledger.get('validation');draft=assembler.ledger.get('draft')
    if not validation or not validation.get('accepted') or draft is None or receipt is None:
        raise UnsafeResume('Article review requires an actual original complete C6 result')
    if receipt['identity']!=prepared.identity.model_dump(mode='json'):
        raise UnsafeResume('Article review source receipt identity changed')
    from finresearch.workflow.writing.context_writer_repair_ingress import PreparedWriterRepair
    if type(prepared) is PreparedWriterRepair:
        # Navigation only. Stage preparation reconstructs the actual delta and
        # checks the entire available-path set before this becomes authority.
        projection=_read(assembler.session.directory/'writer_wire_projection'/(prepared.identity.work_item_id+'.json'))
        first=projection['projection'][0]
        if first['kind']!='CONTEXT_WRITER_REPAIR_COMPOSITION' or projection['draft']!=draft:
            raise UnsafeResume('Derived article navigation differs from its actual C6 draft')
        binding={'identity':prepared.base.identity.model_dump(mode='json'),
            'handoff_sha256':stable_sha256(prepared.base.context_artifact),
            'derived_view_sha256':first['composed_response_sha256']}
        candidate_id='derived-writer-view-'+stable_sha256(binding)[:40]
        paths=[o['output_path'] for o in first['origins']]
    else:
        from finresearch.workflow.writing.context_writer_candidates import capture
        candidate=capture(prepared,receipt)
        if not candidate['header_eligible']:
            raise UnsafeResume('Article review source header cannot be interpreted')
        candidate_id=candidate['candidate_id']
        paths=['/paragraphs/'+str(i) for i in range(len(candidate['parsed_response']['paragraphs']))]
    return {'identity':prepared.identity.model_dump(mode='json'),'candidate_id':candidate_id,
        'available_unit_ids':paths,'receipt_sha256':stable_sha256(receipt),
        'draft_sha256':stable_sha256(draft),'validation_sha256':stable_sha256(validation)}


def _stage(pipeline,source=None,prepared=None):
    _require(pipeline)
    binding=_entry(pipeline.session,'binding')
    if binding is None:raise UnsafeResume('No explicit article review registered')
    if source is None:source=_snapshot(pipeline.author,prepared)
    if source!=binding['source']:
        raise UnsafeResume('Article review no longer describes the actual C6 article')
    stage=SemanticReviewStage(pipeline.author,pipeline.batch,pipeline.directory/'article_review',MEMBER)
    if stage.record['stage_id']!=binding['stage_id']:
        raise UnsafeResume('Article review execution differs from its original binding')
    return stage,binding


def prepare(pipeline,candidate_id,request,estimate,authorization_reference):
    _require(pipeline)
    if pipeline.author.ledger.get('publication'):
        raise UnsafeResume('Cannot start a review by reviving a published task')
    prepared=pipeline.author.load()
    source=_snapshot(pipeline.author,prepared)
    if source['candidate_id']!=candidate_id:raise UnsafeResume('Article review candidate identity changed')
    stage=SemanticReviewStage.freeze(source=pipeline.author,source_kind='WRITER',candidate_id=candidate_id,
        request=request,batch=pipeline.batch,directory=pipeline.directory/'article_review',experiment_id=MEMBER,
        public_model_config=pipeline.config['public_model'],context_limits=prepared.context_artifact['projection']['limits'],
        estimated_simulated_cost=estimate,authorization_reference=authorization_reference)
    if stage.record['subject']['available_unit_ids']!=source['available_unit_ids']:
        raise UnsafeResume('Article review navigation differs from exact original reconstruction')
    _save(pipeline.session,'binding',{'source':source,'stage_id':stage.record['stage_id']})
    return pipeline._save('ARTICLE_REVIEW_PREPARED',review={'stage_id':stage.record['stage_id'],
        'identity':stage.identity.model_dump(mode='json'),'messages':stage.record['compiled']['messages'],
        'measurement':stage.record['compiled']['measurement'],'network_send':False})


def _feedback(stage):
    receipt=stage.session.store.work(stage.identity.work_item_id)['receipt']
    if receipt is None:raise UnsafeResume('Article review has no reliable receipt; do not create another call')
    with stage.session.store.transaction() as conn:
        exists=conn.execute("SELECT 1 FROM sqlite_master WHERE name='semantic_review_feedback'").fetchone()
        row=conn.execute('SELECT payload,digest FROM semantic_review_feedback WHERE id=1').fetchone() if exists else None
    if row is None:raise UnsafeResume('Article review feedback must be recovered before disposition')
    report=json.loads(row[0])
    if (stable_sha256(report)!=row[1] or _read(stage.directory/'feedback.json')!=report
            or receipt['identity']!=stage.identity.model_dump(mode='json')
            or report['receipt_sha256']!=stable_sha256(receipt)
            or report['actual_reliable_review_receipt_verified'] is not True):
        raise UnsafeResume('Article review feedback or actual receipt changed')
    if report['status']!='MODEL_OUTPUT_INVALID':
        parsed=parse_feedback(stage.record['subject'],stage.record['compiled'],receipt['response']['raw_text'])
        if report['feedback']!=parsed:raise UnsafeResume('Article review differs from its original raw reply')
    return report


def run(pipeline,client,*,hooks=None):
    stage,_=_stage(pipeline)
    report=stage.run(client,hooks=hooks)
    return pipeline._save('ARTICLE_REVIEW_FEEDBACK',review=report,review_sha256=stable_sha256(report),
        automatic_publication=False,budget=pipeline.batch.snapshot())


def _clear_feedback(report):
    return (report['status']=='REVIEW_FEEDBACK_AVAILABLE'
        and all(u['outcome']=='NO_CONCERNS_IN_SCOPE' for u in report['feedback']['feedback']['units']))


def record_disposition(pipeline,value):
    from finresearch.workflow.review.context_review_disposition import validate_disposition
    stage,binding=_stage(pipeline)
    stage.guard_source()
    report=_feedback(stage)
    result=validate_disposition(stage.record['subject'],report,value,stage_id=stage.record['stage_id'])
    record={'binding_sha256':stable_sha256(binding),'result':result,'actual_reliable_review_receipt_verified':True}
    _save(pipeline.session,result['disposition_id'],record)
    return pipeline._save('ARTICLE_REVIEW_DISPOSITION_RECORDED',disposition_id=result['disposition_id'],
        blocking_unit_ids=result['blocking_unit_ids'],cleared_scope_allowed=result['cleared_scope_allowed'],
        automatic_publication=False,semantic_certification=False)


def _disposition(pipeline,stage,report,disposition_id):
    from finresearch.workflow.review.context_review_disposition import validate_disposition
    if not isinstance(disposition_id,str) or re.fullmatch(r'review-disposition-[0-9a-f]{40}',disposition_id) is None:
        raise ValueError('Invalid explicit article disposition identity')
    record=_entry(pipeline.session,disposition_id)
    if record is None:raise UnsafeResume('No registered operator disposition for this review')
    actual=validate_disposition(stage.record['subject'],report,record['result']['request'],stage_id=stage.record['stage_id'])
    if (actual!=record['result'] or actual['disposition_id']!=disposition_id
            or record['binding_sha256']!=stable_sha256(_entry(pipeline.session,'binding'))
            or record['actual_reliable_review_receipt_verified'] is not True):
        raise UnsafeResume('Operator disposition differs from its original source or review')
    return record


def _release_disposition(pipeline,stage,report,disposition_id):
    if _clear_feedback(report):
        if disposition_id is not None:raise ValueError('No located issues require an operator disposition')
        return None
    if disposition_id is None:raise UnsafeResume('Unresolved review feedback needs an explicit located operator disposition')
    record=_disposition(pipeline,stage,report,disposition_id)
    if not record['result']['cleared_scope_allowed']:
        raise UnsafeResume('Repair-required or unresolved review issues still block publication')
    return record


def release(pipeline,review_sha256,unreviewed_unit_ids,reason,disposition_id=None):
    stage,binding=_stage(pipeline)
    stage.guard_source()
    report=_feedback(stage)
    if not isinstance(reason,str) or len(reason.strip())<2:
        raise ValueError('Explicit article review disposition needs a reason')
    if review_sha256!=stable_sha256(report):raise UnsafeResume('Different review feedback cannot release publication')
    operator=_release_disposition(pipeline,stage,report,disposition_id)
    expected=report['feedback']['unreviewed_unit_ids']
    if not isinstance(unreviewed_unit_ids,(list,tuple)) or list(unreviewed_unit_ids)!=expected:
        raise ValueError('Explicit disposition must acknowledge the exact unreviewed units')
    release_record={'binding_sha256':stable_sha256(binding),'review_sha256':review_sha256,
        'unreviewed_unit_ids':expected,'reason':reason,'semantic_certification':False,'automatic_repair':False}
    if operator is not None:
        release_record.update(disposition_id=disposition_id,disposition_sha256=stable_sha256(operator))
    _save(pipeline.session,'release',release_record)
    return pipeline._save('ARTICLE_REVIEW_RELEASED',review_sha256=review_sha256,
        unreviewed_unit_ids=expected,semantic_certification=False)


def publication_guard(assembler,prepared,outcome):
    """The original publisher also enforces the frozen stop; no direct bypass."""
    from finresearch.workflow.orchestration.context_pipeline import PipelineAuthor
    if type(assembler) is not PipelineAuthor:return None
    session=assembler.session
    directory=session.directory.parent
    locks=session.store.task()['manifest']['input_lock']
    config_keys=[name for name in locks if name.replace('\\','/').rsplit('/',1)[-1]=='pipeline.json']
    identity_keys=[name for name in locks if name.replace('\\','/').rsplit('/',1)[-1]=='pipeline_identity.json']
    if not config_keys and not identity_keys:
        # A standalone stage has no public-interface review mode. Neighbouring
        # files cannot impose or remove authority from its original task.
        if _entry(session,'binding') is not None or _entry(session,'release') is not None:
            raise UnsafeResume('Article review control lacks its original frozen interface configuration')
        return None
    if (len(config_keys)!=1 or len(identity_keys)!=1
            or comparison_path(session.source_root/config_keys[0])!=comparison_path(directory/'pipeline.json')
            or comparison_path(session.source_root/identity_keys[0])!=comparison_path(directory/'pipeline_identity.json')):
        raise UnsafeResume('Article review interface configuration belongs to a different original task')
    validate_input_lock(session.source_root,{name:locks[name] for name in (*config_keys,*identity_keys)})
    config=_read(session.source_root/config_keys[0])
    if 'publication_review' not in config:return None
    if config['publication_review']!=REVIEW_MODE:raise UnsafeResume('Unknown frozen publication review mode')
    # Use the actual parent session/batch; never open/reset a separate ledger.
    from types import SimpleNamespace
    pipeline=SimpleNamespace(author=assembler,session=assembler.session,directory=directory,config=config,
        batch=assembler.session.batch_calls.batch)
    stage,binding=_stage(pipeline,prepared=prepared)
    stage.guard_source()
    report=_feedback(stage);release_record=_entry(assembler.session,'release')
    if (release_record is None
            or release_record['binding_sha256']!=stable_sha256(binding)
            or release_record['review_sha256']!=stable_sha256(report)
            or release_record['unreviewed_unit_ids']!=report['feedback']['unreviewed_unit_ids']
            or prepared.identity.model_dump(mode='json')!=binding['source']['identity']
            or stable_sha256(outcome['receipt'])!=binding['source']['receipt_sha256']
            or stable_sha256(outcome['draft'].model_dump(mode='json'))!=binding['source']['draft_sha256']):
        raise UnsafeResume('Original article review has not been explicitly released for this exact draft')
    operator=_release_disposition(pipeline,stage,report,release_record.get('disposition_id'))
    if operator is not None and release_record.get('disposition_sha256')!=stable_sha256(operator):
        raise UnsafeResume('Released operator disposition changed')
    audit={'stage_id':stage.record['stage_id'],'review_sha256':stable_sha256(report),
        'review_receipt_sha256':report['receipt_sha256'],'control_binding_sha256':stable_sha256(binding),
        'disposition':release_record,'scope':'ADVISORY_REVIEW_NOT_SEMANTIC_CERTIFICATION'}
    if operator is not None:audit['operator_disposition']=operator
    return audit


def publication_commit_guard(assembler,audit):
    """Caller holds the original session lock: do not re-enter author.load."""
    if audit is None:return
    binding=_entry(assembler.session,'binding')
    if (binding is None or stable_sha256(binding)!=audit['control_binding_sha256']
            or _entry(assembler.session,'release')!=audit['disposition']):
        raise UnsafeResume('Article review disposition changed before publication commit')
    if 'operator_disposition' in audit and _entry(assembler.session,
            audit['disposition']['disposition_id'])!=audit['operator_disposition']:
        raise UnsafeResume('Operator disposition changed before publication commit')
    from finresearch.workflow.review.context_semantic_execution import _authority,ROOT
    record=_authority(assembler.session.batch_calls.batch,MEMBER)
    if record is None or record['stage_id']!=audit['stage_id']:
        raise UnsafeResume('Original article review preparation changed before commit')
    validate_input_lock(ROOT,record['source_files'])
    directory=assembler.session.directory.parent/'article_review'
    if stable_sha256(_read(directory/'feedback.json'))!=audit['review_sha256']:
        raise UnsafeResume('Article review feedback changed before publication commit')


def resume(pipeline):
    _require(pipeline)
    source=_snapshot(pipeline.author)
    binding=_entry(pipeline.session,'binding')
    if binding is None:
        return pipeline._save('ARTICLE_REVIEW_REQUIRED',source=source,automatic_publication=False)
    stage,_=_stage(pipeline,source=source)
    if stage.session.store.work(stage.identity.work_item_id)['receipt'] is None:
        if stage.session.store.task()['status']=='BLOCKED':
            return pipeline._save('ARTICLE_REVIEW_BLOCKED',stage_id=stage.record['stage_id'],
                reason='UNKNOWN_REVIEW_EFFECT_NO_RESEND',automatic_publication=False,budget=pipeline.batch.snapshot())
        return pipeline._save('ARTICLE_REVIEW_PREPARED',stage_id=stage.record['stage_id'],automatic_publication=False)
    report=_feedback(stage)
    if _entry(pipeline.session,'release') is None:
        return pipeline._save('ARTICLE_REVIEW_FEEDBACK',review=report,review_sha256=stable_sha256(report),
            automatic_publication=False,budget=pipeline.batch.snapshot())
    prepared=pipeline.author.load()
    outcome={'status':'VALIDATED','draft':pipeline.session.codec.article_draft.model_validate(pipeline.author.ledger.get('draft')),
        'validation':pipeline.author.ledger.get('validation'),
        'receipt':pipeline.session.store.work(prepared.identity.work_item_id)['receipt']}
    from finresearch.workflow.writing.article_publication import ArticlePublication
    publication=ArticlePublication(pipeline.author).publish(prepared,outcome)
    return pipeline._save('PUBLISHED',publication=publication,validation=outcome['validation'],budget=pipeline.batch.snapshot())
