"""Actual analysis-delta receipt -> explicit derived checking view -> review.

No CandidateRecord, full supplier reply, financial commit or new call is made.
Original registration and compiler own provenance; original scoped validators
own eligibility. A pure builder is not an execution or receipt authority.
"""
import hashlib
import re
from dataclasses import dataclass

from finresearch.contracts.context_candidates import parse_candidate_record
from finresearch.contracts.context_shared_choices import shared_response_model
from finresearch.contracts.metrics import stable_sha256
from finresearch.contracts.research_v2 import PacketIdentity
from finresearch.storage.session_store import UnsafeResume
from finresearch.workflow.candidates.context_candidate_validation import ChoiceScopeInput,evaluate_choice_scopes
from finresearch.workflow.candidates.context_candidates import choice_dependency_graph,assess_dependency_units,ASSESSMENT_RULES
from finresearch.workflow.choices.context_choices import build_choice_catalog
from finresearch.workflow.choices.context_choice_compiler import validate_choice_shape
from finresearch.workflow.candidates.context_repair_compiler import compose_delta

VERSION='context-analysis-repair-review-1'
ORIGIN='DERIVED_ANALYSIS_REPAIR_VIEW_NOT_SUPPLIER_REPLY'


@dataclass(frozen=True)
class DerivedAnalysisReview:
    checking: ChoiceScopeInput
    context: dict
    composition: dict
    catalog: object


def view_id(identity,artifact_id,receipt):
    seed={'adapter':VERSION,'identity':identity,'context_artifact_id':artifact_id,
        'receipt_sha256':stable_sha256(receipt)}
    return 'derived-analysis-view-'+stable_sha256(seed)[:40]


def build_view(prepared,receipt):
    """Pure explicit provenance, without fabricating a CandidateBinding."""
    context=prepared.context
    if 'repair' not in context or context['repair']['version']!='context-repair-ingress-1':
        raise ValueError('Analysis repair review needs its explicit delta interpretation')
    if (receipt is None or receipt['identity']!=prepared.identity.model_dump(mode='json')
            or stable_sha256({k:v for k,v in context.items() if k!='artifact_id'})!=context['artifact_id']
            or stable_sha256(context['canonical_packet'])!=prepared.identity.packet_sha256
            or context['canonical_packet']!=prepared.packet.model_dump(mode='json')
            or context['projection']['identity']['messages_sha256']!=prepared.identity.prompt_sha256
            or context['projection']['identity']['schema_sha256']!=prepared.identity.schema_sha256):
        raise UnsafeResume('Derived analysis review differs from its actual delta identity or context')
    repair=context['repair'];base=repair['base_context']
    raw=receipt['response']['raw_text']
    composition=compose_delta(repair['freeze']['scope'],parse_candidate_record(repair['candidate']),
        repair['reuse_proof'],base,raw)
    response=validate_choice_shape(composition['composed_response'],
        **({'model':shared_response_model(base)} if 'source_facts' in composition['composed_response'] else {}))
    catalog=build_choice_catalog(base)
    identifier=view_id(prepared.identity.model_dump(mode='json'),context['artifact_id'],receipt)
    units,actions,ambiguous=choice_dependency_graph(base,catalog,response,identifier)
    assessment=assess_dependency_units(units,'AMBIGUOUS_LOCAL_BINDINGS' if ambiguous else 'BOUND_SHAPE_AND_CATALOG')
    binding={'identity':prepared.identity.model_dump(mode='json'),'context_artifact_id':context['artifact_id'],
        'context_sha256':stable_sha256(context),'receipt_sha256':stable_sha256(receipt),
        'raw_response_sha256':hashlib.sha256(raw.encode('utf8')).hexdigest(),'input_origin':ORIGIN,
        'base_identity':composition['target_base_identity'],'base_context_sha256':stable_sha256(base),
        'source_lock_sha256':base['canonical_packet']['source_lock_sha256'],
        'inheritance_source_candidate_id':repair['candidate']['candidate_id'],
        'inheritance_source_receipt_sha256':stable_sha256(repair['source_receipt']),
        'composition_id':composition['composition_id'],'composition_sha256':stable_sha256(composition),
        'derived_input_sha256':composition['composed_response_sha256']}
    digest=stable_sha256({'adapter':VERSION,'binding':binding,'response':response.model_dump(mode='json'),
        'units':[u.model_dump(mode='json') for u in units],'actions':actions})
    check=ChoiceScopeInput(identifier,digest,binding,PacketIdentity.model_validate(composition['target_base_identity']),
        response,units,actions,{'authority':'DERIVED_GRAPH_CHECKS_NOT_ORIGINAL_CANDIDATE_ASSESSMENT',
            'rules_sha256':stable_sha256(ASSESSMENT_RULES),'units':[u.model_dump(mode='json') for u in assessment]},ORIGIN)
    return DerivedAnalysisReview(check,base,composition,catalog)


def review_subject(derived,unit_ids):
    from finresearch.workflow.review.context_semantic_review import _analysis_roots,_analysis_subject
    from finresearch.workflow.projection.context_projection import candidate_projection_checks
    if type(derived) is not DerivedAnalysisReview:raise TypeError('Explicit derived analysis checking input required')
    checking=derived.checking
    roots=_analysis_roots(checking.units,unit_ids)
    reports=[]
    with candidate_projection_checks():
        for mode in (True,False):
            selected=[u for u in unit_ids if roots[u].json_path.startswith('/items/')==mode]
            if selected:reports.append(evaluate_choice_scopes(checking,derived.context,item_mode=mode,
                unit_ids=selected,catalog=derived.catalog))
        return _analysis_subject(checking.identifier,checking.digest,checking.binding,checking.canonical_identity,
            checking.response,checking.units,derived.context,reports,unit_ids,
            compiler_origins={r['output_path']:r for r in derived.composition['origins']})


def _load(source,work):
    source.assembler.sources.validate_stored_session(source.session)
    prepared=source.assembler.load(work)
    if prepared.identity.work_item_id!=work:raise UnsafeResume('Use the actual delta work identity, not its superseded base')
    receipt=source.session.store.work(work)['receipt']
    return build_view(prepared,receipt)


def load_by_paths(source,work,unit_paths):
    derived=_load(source,work)
    roots={u.json_path:u.unit_id for u in derived.checking.units if len(u.json_path.split('/'))==3}
    if not unit_paths or len(set(unit_paths))!=len(unit_paths) or not set(unit_paths)<=set(roots):
        raise ValueError('Derived review requires unique explicit compiler-root paths')
    return review_subject(derived,[roots[p] for p in unit_paths])


def load_by_id(source,identifier,unit_ids):
    if re.fullmatch(r'derived-analysis-view-[0-9a-f]{40}',identifier) is None:
        raise ValueError('Invalid derived analysis review identity')
    for work in source.session.store.work_ids():
        registration=source.session.store.packet(work)
        if registration.get('context_binding',{}).get('wire')!='CONTEXT_ANALYSIS_DELTA_1':continue
        receipt=source.session.store.work(work)['receipt']
        if receipt is not None and view_id(registration['identity'],registration['context_binding']['artifact_id'],receipt)==identifier:
            return review_subject(_load(source,work),unit_ids)
    raise UnsafeResume('No actual registered delta receipt matches this review identity')
