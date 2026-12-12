"""U5b content-addressed output followed by a single authoritative DB publish."""
import hashlib
import json
from finresearch.contracts.article_v2 import SealedPublicationV2
from finresearch.contracts.metrics import stable_sha256
from finresearch.storage.session_store import task_lock, UnsafeResume
from finresearch.storage.research_store_v2 import encoded
from finresearch.workflow.orchestration.session_executor import atomic_artifact
from finresearch.workflow.writing.article_validation import validate_article
from finresearch.workflow.writing.article_renderer import render_article

FILES={'article_sha256':'article.json','citation_map_sha256':'citation_map.json',
    'report_sha256':'report.md','final_state_sha256':'final_state.json',
    'context_sha256':'context.json','validation_sha256':'validation.json'}


class ArticlePublication:
    def __init__(self, assembler):
        self.assembler, self.session, self.ledger = assembler, assembler.session, assembler.ledger

    def read(self):
        """Read original published bytes; does not execute/upgrade a historical task."""
        saved = self.ledger.get('publication')
        if saved is None:
            return None
        manifest_class = self.session.codec.publication
        manifest = manifest_class.model_validate(saved['manifest'])
        task = self.session.store.task()
        if manifest.task_id != task['manifest']['task_id'] or manifest.final_revision != self.session.store.revision or task['cancel_requested']:
            raise UnsafeResume('发布任务/revision/取消身份不符')
        if task['status'] not in {'COMPLETED','PARTIAL'} or self.session.store.stages()['publication']!='PUBLISHED':
            raise UnsafeResume('发布与任务阶段不一致')
        directory=self.session.directory/'publications'/stable_sha256(saved['manifest'])
        def read_bytes(name):
            try:
                return (directory/name).read_bytes()
            except OSError as exc:
                raise UnsafeResume('发布产物不可读：'+name) from exc
        raw=read_bytes('manifest.json')
        if raw != encoded(saved['manifest']).encode():
            raise UnsafeResume('发布manifest字节损坏')
        outputs={}
        for field,name in FILES.items():
            content=read_bytes(name)
            if hashlib.sha256(content).hexdigest()!=getattr(manifest,field):
                raise UnsafeResume('发布产物hash不符：'+name)
            outputs[name]=content.decode('utf-8') if name.endswith('.md') else json.loads(content)
        if stable_sha256(self.session.store.work(manifest.work_item_id)['receipt'])!=manifest.receipt_sha256:
            raise UnsafeResume('发布作者回执损坏')
        identity, packet = self.session.read_packet_artifact(manifest.work_item_id)
        context = outputs['context.json']
        if (identity.role!='WRITER' or identity.packet_sha256!=manifest.final_packet_sha256
            or identity.spec_sha256!=manifest.spec_sha256 or identity.input_revision!=manifest.final_revision
            or self.session.codec.spec.model_validate(task['manifest']['spec']).digest!=manifest.spec_sha256
            or context['writer_packet']!=packet or context['identity']!=identity.model_dump(mode='json')
            or stable_sha256(context['actual_messages'])!=identity.prompt_sha256
            or outputs['final_state.json']['overall_status']!=task['status']):
            raise UnsafeResume('发布/作者/目标/上下文身份不一致')
        if manifest.semantic_review!='NOT_INDEPENDENTLY_VERIFIED':
            raise UnsafeResume('本入口没有独立人工语义审核授权')
        context_binding = context.get('context_author_binding', {})
        if context_binding.get('execution_scope') == 'CONTEXT_PIPELINE_OFFLINE':
            from finresearch.workflow.orchestration.context_pipeline import PipelineAuthor
            if type(self.assembler) is not PipelineAuthor:
                raise UnsafeResume('Pipeline publication requires its explicit profile adapter')
            profile = self.assembler.profile
            if (outputs['final_state.json']['workflow'] != profile.name
                    or context_binding['stage'].get('workflow') != profile.name):
                raise UnsafeResume('Publication workflow differs from its original profile')
            if profile.reviewed:
                self.assembler.load()
                if context_binding['stage'] != self.assembler.binding:
                    raise UnsafeResume('Publication profile manifest or requirements no longer match')
        result = {'manifest':saved['manifest'],'directory':str(directory),'outputs':outputs,'status':'PUBLISHED'}
        if self.session.codec.quality:
            from finresearch.workflow.analysis.quality_result import read_result_summary
            result['result_summary'] = read_result_summary(self.session.directory, process_ended=True)
        return result

    def publish(self, prepared, outcome, *, hooks=None):
        self.session.codec.require_stage('PUBLICATION', live=self.session.runtime.live_enabled)
        if self.ledger.get('publication'):
            return self.read()
        if outcome['status']!='VALIDATED':
            return None
        from finresearch.workflow.review.context_article_review import publication_guard
        independent_review=publication_guard(self.assembler,prepared,outcome)
        hooks=hooks or {}
        actual=self.assembler.load()
        if prepared!=actual:
            raise UnsafeResume('发布与冻结资料包不一致')
        draft=outcome['draft']
        validation=validate_article(prepared,draft)
        if self.session.codec.quality:
            validation = json.loads(encoded(validation))  # Compare the exact persisted JSON contract.
        if not validation['accepted'] or validation!=self.ledger.get('validation') or draft.model_dump(mode='json')!=self.ledger.get('draft'):
            raise UnsafeResume('发布前草稿/核验记录不一致')
        receipt=self.session.store.work(prepared.identity.work_item_id)['receipt']
        if receipt!=outcome['receipt']:
            raise UnsafeResume('发布作者回执不一致')
        writer_projection = ()
        if self.session.codec.quality:
            from finresearch.workflow.writing.context_writer import decode_prepared
            actual_draft,writer_projection=decode_prepared(prepared,receipt['response']['raw_text'])
            if actual_draft!=draft:
                raise UnsafeResume('发布草稿不等于真实作者回执的确定性投影')
        isolated = next((event['paragraphs'] for event in writer_projection
                         if event['kind'] == 'WRITER_PARAGRAPHS_ISOLATED'), ())
        report,mapping=render_article(prepared.packet,draft)
        control=self.session.research_control
        state=control.cursor.load()
        final_state={'schema_version':2,'workflow':'UNIFIED_V2','research':state['result'],
            'final_revision':prepared.packet.final_revision,'article_status':'VALIDATED','publication_status':'PUBLISHED',
            'model_budget':control.budget.snapshot(),'semantic_certification':False,
            'overall_status':'PARTIAL' if isolated or state['result']['status']=='LIMITED_READY_FOR_WRITER' else 'COMPLETED'}
        if self.session.codec.quality:
            final_state.update(schema_version=3, contract_revision='unified_quality_1',
                process_state='STOPPED', research_state='LIMITED' if final_state['overall_status']=='PARTIAL' else 'READY',
                article_state='VALIDATED', publication_state='PUBLISHED',
                semantic_review='NOT_INDEPENDENTLY_VERIFIED', maximum_writer_repairs=0)
        context={'writer_packet':prepared.packet.model_dump(mode='json'),'identity':prepared.identity.model_dump(mode='json'),
            'actual_messages':prepared.messages,'measurement':prepared.measurement,
            'authority':'FROZEN_AUTHOR_VIEW_NOT_NEW_FINANCIAL_FACTS'}
        if writer_projection:
            context['writer_projection']=writer_projection
        from finresearch.workflow.writing.context_writer import PreparedContextArticle, ADAPTER
        from finresearch.workflow.writing.context_writer_repair_ingress import PreparedWriterRepair
        if type(prepared) in {PreparedContextArticle, PreparedWriterRepair}:
            from finresearch.workflow.writing.context_writer import PIPELINE_SCOPE
            pipeline = prepared.packet.context_policy.get('execution_scope') == PIPELINE_SCOPE
            if pipeline:
                from finresearch.workflow.orchestration.context_pipeline import PipelineAuthor
                if type(self.assembler) is not PipelineAuthor:
                    raise UnsafeResume('Full pipeline publication requires its original author adapter')
                final_state.update(workflow=self.assembler.profile.name, execution_scope=PIPELINE_SCOPE,
                    research_execution='EXECUTED_SAME_TASK_C4_C7', paid_calls=0)
                binding = self.assembler.binding
            else:
                final_state.update(workflow='CONTEXT_WRITER_STAGE',
                    execution_scope='WRITER_STAGE_ONLY_NOT_FULL_RESEARCH',
                    research_execution='NOT_EXECUTED_CHECKED_PARENT_SNAPSHOT',
                    parent_stage_id=prepared.packet.context_policy['stage_id'])
                binding = self.session.stage_envelope
            preflight = prepared.context_artifact['handoff']['preflight']
            for key in ('scope_coverage', 'limited_item_roots'):
                if preflight.get(key):
                    final_state[key] = preflight[key]
            if isolated:
                final_state['isolated_writer_paragraphs'] = isolated
            context['context_author_binding'] = {'adapter': ADAPTER,
                'stage': binding,
                'c5_artifact_sha256': stable_sha256(prepared.context_artifact),
                'c5_projection_identity': prepared.context_artifact['projection']['identity'],
                'c5_delivered_manifest': prepared.context_artifact['projection']['manifest'],
                'author_obligations': prepared.context_artifact['handoff']['obligations'],
                'execution_scope': PIPELINE_SCOPE if pipeline else 'WRITER_STAGE_ONLY_NOT_FULL_RESEARCH'}
        if type(prepared) is PreparedWriterRepair:
            context['writer_repair_binding'] = validation['writer_repair_binding']
            final_state.update(writer_generation='EXPLICIT_OFFLINE_DELTA_WITH_INHERITANCE',
                maximum_writer_repairs=1, automatic_writer_repair=False)
        if independent_review is not None:
            context['independent_review']=independent_review
            final_state['independent_review']='ADVISORY_REVIEW_EXPLICITLY_RELEASED'
        contents={'article.json':encoded(draft.model_dump(mode='json')),'citation_map.json':encoded(mapping),
            'report.md':report,'final_state.json':encoded(final_state),'context.json':encoded(context),'validation.json':encoded(validation)}
        hashes={field:hashlib.sha256(contents[name].encode()).hexdigest() for field,name in FILES.items()}
        from finresearch.contracts.quality_v1 import SealedPublicationQuality
        manifest_class = SealedPublicationQuality if self.session.codec.quality else SealedPublicationV2
        manifest=manifest_class(task_id=self.session.store.task()['manifest']['task_id'],spec_sha256=prepared.packet.spec.digest,
            final_revision=prepared.packet.final_revision,final_packet_sha256=prepared.identity.packet_sha256,
            work_item_id=prepared.identity.work_item_id,receipt_sha256=stable_sha256(receipt),
            semantic_review='NOT_INDEPENDENTLY_VERIFIED',**hashes).model_dump(mode='json')
        directory=self.session.directory/'publications'/stable_sha256(manifest)
        for name,content in contents.items():
            atomic_artifact(directory/name,content)
        atomic_artifact(directory/'manifest.json',encoded(manifest))
        if 'after_outputs' in hooks:
            hooks['after_outputs']()
        with task_lock(self.session.lock_path):
            self.session._check_inputs()
            # Check actual bytes immediately before the authoritative commit.
            # A staging directory/file existing is not publication evidence.
            for name,content in contents.items():
                if (directory/name).read_bytes()!=content.encode():
                    raise UnsafeResume('发布提交前产物字节损坏：'+name)
            if (directory/'manifest.json').read_bytes()!=encoded(manifest).encode():
                raise UnsafeResume('发布提交前manifest字节损坏')
            from finresearch.workflow.review.context_article_review import publication_commit_guard
            publication_commit_guard(self.assembler,independent_review)
            self.ledger.publish({'manifest':manifest},partial=final_state['overall_status']=='PARTIAL')
        if 'after_publication' in hooks:
            hooks['after_publication']()
        return self.read()
