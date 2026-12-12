"""Located operator decisions over unchanged model opinions and original C5.

This validates identity, coverage, quotations and existing written limitations.
It cannot prove the operator's semantic judgment and grants no financial
acceptance, source completion, new model call or automatic publication.
"""
import hashlib

from finresearch.contracts.context_semantic_review import SemanticReviewDisposition
from finresearch.contracts.metrics import stable_sha256
from finresearch.storage.session_store import UnsafeResume
from finresearch.workflow.review.context_semantic_review import _subject_valid,resolve_text_span

NONBLOCKING={'RECHECKED_NO_CHANGE','ALREADY_QUALIFIED_LIMITATION'}


def _context(subject,unit_id):
    unit=next((u for u in subject['units'] if u['unit_id']==unit_id),None)
    if unit is None:raise ValueError('Unknown disposition unit')
    return unit,{k:subject['contexts'][v]['value'] for k,v in unit['context_refs'].items()}


def written_qualifiers(subject,unit_id):
    """Only qualifiers actually expressed by this paragraph or its dependency."""
    unit,context=_context(subject,unit_id)
    projections=context.get('paragraph_projections',[])
    if len(projections)!=1:raise ValueError('Existing qualifier review requires an exact original paragraph')
    financial=any(s['kind'] in {'PROSE','NUMBER','QUOTE'} for s in projections[0]['segments'])
    sources=[(unit['source_path'],projections[0],context.get('qualifiers',{}))]
    for path,dependency in context.get('document_dependencies',{}).items():
        if 'projection' in dependency:
            sources.append((path,dependency['projection'],dependency.get('qualifiers',{})))
    result=[]
    for path,paragraph,qualifiers in sources:
        for i,segment in enumerate(paragraph['segments']):
            if segment['kind']!='AUTHORED_QUALIFIER':continue
            for q in segment['qualifier_ids']:
                if q not in qualifiers:raise UnsafeResume('Written qualifier lacks its original C5 rule')
                qualifier=qualifiers[q]
                scoped=bool(qualifier.get('applies_to_refs') or qualifier.get('company_ids') or qualifier.get('item_ids'))
                result.append({'witness':{'source_path':path,'paragraph_id':paragraph['paragraph_id'],
                    'segment_index':i,'qualifier_id':q,
                    'text_sha256':hashlib.sha256(segment['text'].encode('utf8')).hexdigest()},
                    'text':segment['text'],'qualifier':qualifier,
                    'usable_for_this_unit':not financial or scoped})
    return result


def validate_disposition(subject,report,value,*,stage_id):
    """Pure checks; the controller must separately verify the actual receipt."""
    _subject_valid(subject)
    if subject['source_kind']!='WRITER':raise ValueError('This disposition adapter requires the explicit article review source')
    request=SemanticReviewDisposition.model_validate(value)
    if (request.stage_id!=stage_id or request.subject_id!=subject['subject_id']
            or request.review_sha256!=stable_sha256(report)
            or request.source_identity.model_dump(mode='json')!=subject['source_binding']['identity']):
        raise UnsafeResume('Disposition requires this exact source, stage and review')
    if report['status'] not in {'REVIEW_FEEDBACK_AVAILABLE','REVIEW_FEEDBACK_WITH_UNKNOWNS'}:
        raise UnsafeResume('Invalid or unreliable model output cannot be cleared by a semantic disposition')
    parsed=report['feedback']
    if parsed['subject_id']!=subject['subject_id']:
        raise UnsafeResume('Disposition review describes another source subject')
    expected={}
    for row in parsed['feedback']['units']:
        if row['outcome']=='CONCERNS':
            expected.update({(row['unit_id'],i):concern for i,concern in enumerate(row['concerns'])})
        elif row['outcome']=='UNABLE_TO_REVIEW':expected[(row['unit_id'],None)]=None
    if not expected or {(r.unit_id,r.concern_index) for r in request.issues}!=set(expected):
        raise ValueError('Disposition must account for every located concern and unable unit exactly once')
    resolved=[];witnesses=[];blocked=set()
    for issue in request.issues:
        unit,context=_context(subject,issue.unit_id)
        concern=expected[(issue.unit_id,issue.concern_index)]
        targets=[s.model_dump(mode='json') for s in issue.target_spans]
        nonblocking=issue.outcome in NONBLOCKING
        if nonblocking:
            if concern is not None and targets!=[concern['target']]:
                raise ValueError('A concern disposition must address its exact original target')
            if concern is None and (len(targets)!=len(unit['target_texts']) or
                    {s['text_id'] for s in targets}!=set(unit['target_texts']) or
                    any(s['start']!=0 or s['end']!=len(unit['target_texts'][s['text_id']]['text']) for s in targets)):
                raise ValueError('Clearing an unable unit requires its entire target-text scope')
        else:blocked.add(issue.unit_id)
        resolved.extend(resolve_text_span(subject,issue.unit_id,s,target=True) for s in issue.target_spans)
        resolved.extend(resolve_text_span(subject,issue.unit_id,s) for s in issue.basis_spans)
        financial=any(s['kind'] in {'PROSE','NUMBER','QUOTE'}
            for p in context.get('paragraph_projections',[]) for s in p['segments'])
        if issue.outcome=='RECHECKED_NO_CHANGE' and financial and not any(
                subject['evidence'][s.text_id]['kind'] in {'ORIGINAL_SOURCE','REGISTERED_BASIS'} for s in issue.basis_spans):
            raise ValueError('A financial recheck needs actual source or registered calculation basis, not only a qualifier')
        if issue.qualifier_witnesses:
            available=written_qualifiers(subject,issue.unit_id)
            for witness in issue.qualifier_witnesses:
                match=next((w for w in available if w['witness']==witness.model_dump(mode='json')),None)
                if match is None or not match['usable_for_this_unit']:
                    raise ValueError('Disposition cannot invent a qualifier or use a generic document boundary as a financial qualification')
                witnesses.append({'unit_id':issue.unit_id,**match})
    result={'request':request.model_dump(mode='json'),'blocking_unit_ids':sorted(blocked),
        'cleared_scope_allowed':not blocked,'resolved_citations':resolved,'written_qualifiers':witnesses,
        'authority':'EXPLICIT_OPERATOR_DISPOSITION_NOT_SEMANTIC_CERTIFICATION',
        'reliable_review_receipt_verified':False,'source_revalidation_required':True,
        'semantic_certification':False,'financial_acceptance_granted':False,'automatic_repair':False}
    return {'disposition_id':'review-disposition-'+stable_sha256(result)[:40],**result}
