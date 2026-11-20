"""U5a one author call; reliable response recovery never reruns research."""
from dataclasses import dataclass, field
import json
from pydantic import ValidationError
from finresearch.contracts.article_v2 import ArticleDraft
from finresearch.contracts.metrics import stable_sha256
from finresearch.storage.research_store_v2 import encoded
from finresearch.storage.session_store import task_lock, Cancelled
from finresearch.workflow.orchestration.session_executor import atomic_artifact
from finresearch.workflow.writing.article_validation import validate_article
from finresearch.model.live_v2 import assert_role_client, invoke_role
from finresearch.model.experiment_budget import BatchLimit


@dataclass
class ReplayWriter:
    """Explicit offline transport only; records the exact author messages."""
    response: object
    calls: list = field(default_factory=list)

    def send(self, messages):
        self.calls.append(json.loads(encoded(messages)))
        result = self.response(messages) if callable(self.response) else self.response
        return result if isinstance(result,str) else encoded(result)


class ArticleWriter:
    def __init__(self, assembler):
        self.assembler, self.session, self.ledger = assembler, assembler.session, assembler.ledger

    def run(self, prepared, client, *, hooks=None):
        """Durable receipt -> immutable draft/validation, no automatic repair call."""
        self.session.codec.require_stage('WRITER', live=self.session.runtime.live_enabled)
        if getattr(prepared, 'execution_enabled', True) is False:
            raise ValueError('C5冻结交接仅供审阅；实际作者执行等待C6适配')
        assert_role_client(self.session,client,ReplayWriter,'WRITER')
        stopped = self.ledger.get('resource_stop')
        if stopped:
            return {'status': 'RESOURCE_STOPPED', 'publication': None, 'resource_stop': stopped}
        if prepared.status!='READY':
            return {'status':prepared.status,'publication':None}
        actual = self.assembler.load()
        if actual!=prepared:
            raise ValueError('作者消息不是冻结唯一组装结果')
        hooks = hooks or {}
        work = prepared.identity.work_item_id
        try:
            receipt = invoke_role(self.session,work,client,prepared.messages,
                **{k:hooks[k] for k in ('after_reservation','after_receipt','after_journal') if k in hooks})
        except BatchLimit as exc:
            if self.session.store.task()['status'] == 'BLOCKED':
                raise  # Unknown effects retain the original block and reserves.
            self.ledger.resource_stop(str(exc))
            return {'status': 'RESOURCE_STOPPED', 'publication': None,
                'resource_stop': self.ledger.get('resource_stop')}
        except Cancelled:
            self.ledger.fail('CANCELLED','CANCELLED')
            raise
        except Exception as exc:
            if self.session.store.work(work)['receipt'] is None:
                self.ledger.fail('BLOCKED',type(exc).__name__)
            raise
        if receipt['identity'] != prepared.identity.model_dump(mode='json'):
            raise ValueError('作者回执身份不符')
        from finresearch.workflow.writing.context_writer import PreparedContextArticle
        if type(prepared) is PreparedContextArticle:
            from finresearch.workflow.writing.context_writer_candidates import save_candidate
            save_candidate(self.session, prepared, receipt)
        batch_failure = None
        try:
            if self.session.codec.quality:
                from finresearch.workflow.writing.context_writer import decode_prepared
                draft,projection = decode_prepared(prepared,receipt['response']['raw_text'])
                if projection:
                    atomic_artifact(self.session.directory/'writer_wire_projection'/f'{work}.json',
                        encoded({'projection':projection,'draft':draft.model_dump(mode='json')}))
            else:
                draft = self.session.codec.article_draft.model_validate_json(receipt['response']['raw_text'])
            validation = validate_article(prepared,draft)
        except (ValidationError,ValueError,KeyError,TypeError) as exc:
            batch_failure = 'JSON_SCHEMA' if isinstance(exc, (ValidationError, json.JSONDecodeError)) else 'AUTHOR_BINDING'
            draft = None
            details = [str(e['loc'])+': '+e['msg'] for e in exc.errors(include_input=False,include_context=False)] if isinstance(exc,ValidationError) else [str(exc)]
            validation = {'accepted':False,'errors':['结构/解析错误：'+type(exc).__name__,*details],
                'semantic_review':'NOT_INDEPENDENTLY_VERIFIED','review_samples':[]}
        with task_lock(self.session.lock_path):
            self.session._check_inputs()
            if draft is not None:
                self.ledger.save('draft',draft.model_dump(mode='json'))
            self.ledger.save('validation',validation,stage='VALIDATED' if validation['accepted'] else 'FAILED')
            if self.session.codec.quality and 'semantic_review_bundle' in validation:
                self.ledger.save('semantic_review_bundle', validation['semantic_review_bundle'])
        artifact = {'receipt_sha256':stable_sha256(receipt),'validation':validation}
        atomic_artifact(self.session.directory/'article_validation'/f'{stable_sha256(artifact)}.json',encoded(artifact))
        if self.session.codec.quality and 'semantic_review_bundle' in validation:
            atomic_artifact(self.session.directory/'semantic_review_bundle'/f'{prepared.identity.packet_sha256}.json',
                encoded(validation['semantic_review_bundle']))
        if 'after_draft' in hooks:
            hooks['after_draft']()
        from finresearch.workflow.experiments.experiment_calls import record_batch_result
        record_batch_result(self.session, work, None if validation['accepted'] else batch_failure or 'AUTHOR_BINDING')
        return {'status':'VALIDATED' if validation['accepted'] else 'MODEL_OUTPUT_INVALID',
            'draft':draft,'validation':validation,'receipt':receipt,'publication':None}
