"""Receipt-bound author candidates and original scoped C6 checks.

This is an audit consumer, not a second author store or repair sender. A local
PASS never grants reuse, complete C6 acceptance or publication permission.
"""
from collections import Counter
import hashlib
import json
import re
from types import SimpleNamespace

from finresearch.contracts.metrics import stable_sha256
from finresearch.contracts.quality_v1 import ArticleParagraphQuality, ArticleCoverageQuality
from finresearch.storage.research_store_v2 import encoded
from finresearch.storage.session_store import UnsafeResume, task_lock
from finresearch.workflow.writing.context_writer import _check_prepared, _writer_catalog, validate_paragraph_view
from finresearch.workflow.writing.quality_native_writer import WIRE, project_paragraph
from finresearch.workflow.orchestration.session_executor import atomic_artifact

VERSION = 'writer-candidate-1'
CHECKS = 'writer-paragraph-checks-1'


def _header_errors(data, prepared):
    expected = {'wire_contract', 'final_revision', 'final_packet_sha256', 'paragraphs'}
    if (not isinstance(data, dict) or set(data) != expected
            or data['wire_contract'] != WIRE or isinstance(data['final_revision'], bool)
            or not isinstance(data['final_revision'], (int, float))
            or data['final_revision'] != prepared.packet.final_revision
            or data['final_packet_sha256'] != prepared.identity.packet_sha256
            or not isinstance(data['paragraphs'], list) or not data['paragraphs']):
        return ['Original writer envelope/version/frozen identity is not eligible']
    return []


def capture(prepared, receipt):
    """Pure original-response capture; no task execution or scope approval."""
    _check_prepared(prepared)
    if prepared.identity.role != 'WRITER' or receipt['identity'] != prepared.identity.model_dump(mode='json'):
        raise UnsafeResume('Writer candidate requires its exact original receipt identity')
    raw = receipt['response']['raw_text']
    if not isinstance(raw, str):
        raise UnsafeResume('Writer candidate requires the original raw response text')
    from finresearch.workflow.analysis.context_analysis import _strict_json
    errors, data = [], None
    try:
        data = _strict_json(raw)
    except (ValueError, TypeError) as exc:
        errors.append(type(exc).__name__ + ': ' + str(exc))
    if not errors:
        errors = _header_errors(data, prepared)
    binding = {'identity': prepared.identity.model_dump(mode='json'),
        'receipt_sha256': stable_sha256(receipt),
        'raw_response_sha256': hashlib.sha256(raw.encode('utf8')).hexdigest(),
        'handoff_sha256': stable_sha256(prepared.context_artifact)}
    content = {'contract_revision': VERSION, 'binding': binding, 'parsed_response': data,
        'header_eligible': not errors, 'header_errors': errors,
        'authority': 'ORIGINAL_WRITER_RECEIPT_AUDIT_NOT_ACCEPTANCE',
        'full_response_accepted': False, 'reuse_authorized': False, 'execution_allowed': False}
    return {'candidate_id': 'writer-candidate-' + stable_sha256(content)[:40], **content}


def inspect_candidate(candidate, prepared, receipt):
    """Reconstruct raw paragraphs, qualify shared boundaries, check closures."""
    if capture(prepared, receipt) != candidate:
        raise UnsafeResume('Writer candidate differs from its exact receipt-bound reconstruction')
    return _inspect(candidate, prepared)


def inspect_derived_view(prepared, data):
    """Explicit compiler input, never a manufactured supplier/task receipt."""
    _check_prepared(prepared)
    data = json.loads(encoded(data))
    binding = {'identity': prepared.identity.model_dump(mode='json'),
        'handoff_sha256': stable_sha256(prepared.context_artifact), 'derived_view_sha256': stable_sha256(data)}
    errors = _header_errors(data, prepared)
    view = {'candidate_id': 'derived-writer-view-' + stable_sha256(binding)[:40],
        'binding': binding, 'parsed_response': data, 'header_eligible': not errors, 'header_errors': errors,
        'input_origin': 'DERIVED_WRITER_COMPILER_INPUT_NOT_SUPPLIER_REPLY'}
    return _inspect(view, prepared)


def _inspect(candidate, prepared):
    h = _check_prepared(prepared)
    choices = _writer_catalog(h)
    rows, projected = [], {}
    if candidate['header_eligible']:
        source = candidate['parsed_response']['paragraphs']
        names = Counter(p.get('paragraph_id') for p in source
            if isinstance(p, dict) and isinstance(p.get('paragraph_id'), str))
        for index, body in enumerate(source):
            row = {'source_path': '/paragraphs/' + str(index), 'body_sha256': stable_sha256(body),
                'paragraph_id': body.get('paragraph_id') if isinstance(body, dict) else None,
                'document_boundary': isinstance(body, dict) and body.get('boundary_scope') == 'DOCUMENT',
                'status': 'PARAGRAPH_NOT_INTERPRETABLE', 'errors': [], 'dependency_paths': [],
                'checks_executed': False, 'full_response_accepted': False}
            rows.append(row)
            if not isinstance(body, dict):
                row['errors'] = ['Paragraph must be an original object']; continue
            if isinstance(row['paragraph_id'], str) and names[row['paragraph_id']] > 1:
                row['errors'] = ['Duplicate original paragraph identity']; continue
            try:
                value, pairs, _, _ = project_paragraph(prepared.packet, body, choices)
                paragraph = ArticleParagraphQuality.model_validate(value)
                projected[index] = (paragraph, pairs)
            except (ValueError, KeyError, TypeError) as exc:
                row['errors'] = [type(exc).__name__ + ': ' + str(exc)]

    def view(indexes):
        coverage = {}
        for index in sorted(indexes):
            p, pairs = projected[index]
            for pair in pairs:
                coverage.setdefault(pair, []).append(p.paragraph_id)
        # A document-boundary-only view can have no item coverage. Do not
        # invent an item to satisfy the complete ArticleDraft's minimum size.
        return SimpleNamespace(authoring_mode='AI_PARAGRAPHS',
            final_revision=prepared.packet.final_revision, final_packet_sha256=prepared.identity.packet_sha256,
            paragraphs=tuple(projected[i][0] for i in sorted(indexes)),
            coverage=tuple(ArticleCoverageQuality(company_id=c, item_id=i, paragraph_ids=ids)
                for (c, i), ids in sorted(coverage.items())))

    def check(index, dependencies):
        report = validate_paragraph_view(prepared, view({index, *dependencies}))
        row = rows[index]
        row.update(status='PARAGRAPH_RULES_PASSED' if report['scope_accepted'] else 'FAILED_PARAGRAPH_RULES',
            errors=report['errors'], dependency_paths=[rows[i]['source_path'] for i in sorted(dependencies)],
            checks_executed=True, checks=report,
            checked_input_sha256=stable_sha256({'binding': candidate['binding'],
                'scope': [rows[i]['body_sha256'] for i in sorted({index, *dependencies})],
                'original_review': report['semantic_review_bundle']}))

    # Only a boundary that passes its own original local rules can supply a
    # shared qualifier. A malformed/risky boundary never blesses other prose.
    providers = {}
    for index, row in enumerate(rows):
        if index in projected and row['document_boundary']:
            check(index, set())
            if row['status'] == 'PARAGRAPH_RULES_PASSED':
                providers[index] = {q for s in projected[index][0].segments
                    if s.kind == 'AUTHORED_QUALIFIER' and s.scope == 'DOCUMENT' for q in s.qualifier_ids}
    by_claim = {(stable_sha256(c['claim_ref']), c['item_id']): c for c in h.catalog['statements'].values()}
    for index, row in enumerate(rows):
        if index not in projected or row['document_boundary']:
            continue
        paragraph = projected[index][0]
        present, required = set(), set()
        for segment in paragraph.segments:
            if segment.kind == 'AUTHORED_QUALIFIER':
                present.update(segment.qualifier_ids)
            refs = ([(r, item) for c in segment.clauses for r in c.claim_refs for item in c.item_ids]
                if segment.kind == 'PROSE' else [(r, item) for r in segment.claim_refs for item in segment.item_ids]
                if segment.kind == 'NUMBER' else [])
            for ref, item in refs:
                claim = by_claim.get((stable_sha256(ref.model_dump(mode='json')), item))
                if claim is not None:
                    required.update(claim['qualifier_ids'])
        missing = required - present
        dependencies = {p for p, ids in providers.items() if ids & missing}
        supplied = set().union(*(providers[p] for p in dependencies)) if dependencies else set()
        row['missing_shared_qualifier_ids'] = sorted(missing - supplied)
        check(index, dependencies)
    content = {'contract_revision': CHECKS, 'candidate_id': candidate['candidate_id'],
        'candidate_sha256': stable_sha256(candidate), 'binding': candidate['binding'], 'paragraphs': rows,
        'header_eligible': candidate['header_eligible'], 'header_errors': candidate['header_errors'],
        'full_response_accepted': False, 'reuse_authorized': False, 'execution_allowed': False,
        'semantic_certification': False,
        'not_checked': ['GLOBAL_REQUIRED_NUMBERS_AND_AMOUNTS', 'GLOBAL_NONCOMPARABLE_EXPLANATIONS',
            'GLOBAL_ITEM_COVERAGE', 'GLOBAL_REQUIRED_QUALIFIERS', 'INDEPENDENT_SEMANTICS', 'REPAIR_AUTHORIZATION', 'PUBLICATION']}
    if 'input_origin' in candidate:
        content['input_origin'] = candidate['input_origin']
    # The source validators expose typed tuples in review fields. Persist and
    # compare one canonical JSON representation, preserving the same digest.
    return json.loads(encoded({'validation_id': 'writer-checks-' + stable_sha256(content)[:40], **content}))


def _registered(session, prepared, receipt):
    session._check_inputs()
    identity, raw_packet = session.read_packet_artifact(prepared.identity.work_item_id)
    if (identity != prepared.identity or raw_packet != prepared.packet.model_dump(mode='json')
            or session.store.work(identity.work_item_id)['receipt'] != receipt):
        raise UnsafeResume('Writer candidate requires the actual registered packet and reliable receipt')
    messages = json.loads((session.directory / 'author_messages' / (identity.prompt_sha256 + '.json')).read_text('utf8'))
    if messages != prepared.messages or stable_sha256(messages) != identity.prompt_sha256:
        raise UnsafeResume('Writer candidate original messages changed')


def save_candidate(session, prepared, receipt):
    candidate = capture(prepared, receipt)
    root = session.directory / 'writer_candidates'
    with task_lock(session.lock_path):
        _registered(session, prepared, receipt)
        atomic_artifact(root / (candidate['candidate_id'] + '.json'), encoded(candidate))
    # Save raw provenance first: interrupted checks cannot erase the candidate.
    report = inspect_candidate(candidate, prepared, receipt)
    with task_lock(session.lock_path):
        _registered(session, prepared, receipt)
        atomic_artifact(root / 'checks' / candidate['candidate_id'] / (report['validation_id'] + '.json'), encoded(report))
    return candidate, report


def load_candidate(session, assembler, candidate_id):
    if not re.fullmatch(r'writer-candidate-[0-9a-f]{40}', candidate_id):
        raise ValueError('Invalid writer candidate identity')
    if assembler.session is not session:
        raise UnsafeResume('Writer candidate requires its original author assembler')
    prepared = assembler.load()
    path = session.directory / 'writer_candidates' / (candidate_id + '.json')
    candidate = json.loads(path.read_text('utf8'))
    receipt = session.store.work(prepared.identity.work_item_id)['receipt']
    with task_lock(session.lock_path):
        _registered(session, prepared, receipt)
    report = inspect_candidate(candidate, prepared, receipt)
    stored = session.directory / 'writer_candidates/checks' / candidate_id / (report['validation_id'] + '.json')
    if candidate['candidate_id'] != candidate_id or json.loads(stored.read_text('utf8')) != report:
        raise UnsafeResume('Writer candidate or scoped report changed from original reconstruction')
    return candidate, report
