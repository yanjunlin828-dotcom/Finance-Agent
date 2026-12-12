"""Versioned candidate revision provenance; no repair, model call or acceptance.

R2 records explicit controller-declared relationships after two real candidate
receipts exist. R3 must separately freeze executable repair scope, verify input
freshness and run original C4/CAS. This ledger cannot authorize those actions.
"""
from collections import defaultdict, deque
import json
from finresearch.contracts.context_revisions import (
    CandidateRevisionRequest, CandidateRevisionRecord, RevisionCandidate,
    RevisionOrigin, RevisionUnitLineage)
from finresearch.contracts.context_candidates import parse_candidate_record
from finresearch.contracts.metrics import stable_sha256
from finresearch.storage.local_paths import comparison_path
from finresearch.storage.research_store_v2 import encoded
from finresearch.storage.session_store import UnsafeResume, task_lock
from finresearch.workflow.candidates.context_candidates import load_candidate_bundle
from finresearch.workflow.orchestration.session_executor import atomic_artifact

SECTIONS = {'source_facts', 'mutations', 'items', 'needs', 'need_evaluations', 'extra_relations'}


def candidate_handle(candidate, *, run_sha256):
    return RevisionCandidate(run_sha256=run_sha256, candidate_id=candidate.candidate_id, candidate_sha256=candidate.digest,
        candidate_record=candidate.contract_revision, binding=candidate.binding)


def _parts(path):
    if not path.startswith('/'):
        raise ValueError('Candidate origin requires an absolute JSON pointer')
    return [p.replace('~1', '/').replace('~0', '~') for p in path.split('/')[1:]]


def _value(raw, path):
    value = raw
    for part in _parts(path):
        value = value[int(part)] if isinstance(value, list) else value[part]
    return value


def _pointer(part):
    return str(part).replace('~', '~0').replace('/', '~1')


def _inventory(candidate):
    raw = candidate.parsed_response.model_dump(mode='json')
    roots, units = {}, {}
    for unit in candidate.units:
        parts = _parts(unit.json_path)
        if (parts[0] not in SECTIONS or stable_sha256(_value(raw, unit.json_path)) != unit.body_sha256
                or unit.unit_id in units):
            raise ValueError('Candidate unit does not retain its actual raw reply body')
        units[unit.unit_id] = unit
        if len(parts) == 2:
            roots[unit.unit_id] = unit
    expected = {'/' + field + '/' + _pointer(key)
        for field in SECTIONS if field in raw
        for key in (raw[field] if isinstance(raw[field], dict) else range(len(raw[field])))}
    if {u.json_path for u in roots.values()} != expected:
        raise ValueError('Candidate root inventory differs from its actual original response')
    return roots, units


def _origin(candidate, unit):
    return RevisionOrigin(candidate_id=candidate.candidate_id, unit_id=unit.unit_id,
        json_path=unit.json_path, body_sha256=unit.body_sha256)


def _descendants(root, units):
    return {key for key, unit in units.items()
        if unit.json_path == root.json_path or unit.json_path.startswith(root.json_path + '/')}


def _impact(units, seeds):
    incoming = defaultdict(set)
    for unit in units.values():
        for dependency in unit.dependencies:
            incoming[dependency].add(unit.unit_id)
    affected, pending = set(seeds), deque(seeds)
    while pending:
        for consumer in incoming[pending.popleft()]:
            if consumer not in affected:
                affected.add(consumer)
                pending.append(consumer)
    return affected


def build_revision(request, parent, child):
    """Pure declared lineage over caller-supplied bound candidates.

    Only save_revision/load_revision attest stored receipt reconstruction.
    Unchanged bytes are deliberately NOT a source-freshness or semantic proof.
    """
    request = CandidateRevisionRequest.model_validate(request)
    if (request.parent != candidate_handle(parent, run_sha256=request.parent.run_sha256)
            or request.child != candidate_handle(child, run_sha256=request.child.run_sha256)):
        raise ValueError('Revision source differs from its exact candidate/receipt binding')
    if (parent.contract_revision != child.contract_revision
            or parent.parsed_response.wire_contract != child.parsed_response.wire_contract
            or parent.binding.identity.company_id != child.binding.identity.company_id
            or parent.binding.identity.spec_sha256 != child.binding.identity.spec_sha256):
        raise ValueError('Revision cannot relabel another wire, company or research specification')
    if any(c.container_state != 'BOUND_SHAPE_AND_CATALOG' for c in (parent, child)):
        raise ValueError('Ambiguous candidate containers cannot acquire revision lineage')
    before, old_units = _inventory(parent)
    after, new_units = _inventory(child)
    if ({c.before_unit_id for c in request.changes if c.before_unit_id is not None} != set(before)
            or {c.after_unit_id for c in request.changes if c.after_unit_id is not None} != set(after)):
        raise ValueError('Every original root requires one explicit revision disposition')
    parent_seeds, child_seeds, selected = set(), set(), {}
    for change in request.changes:
        old = before.get(change.before_unit_id)
        new = after.get(change.after_unit_id)
        if old is not None and new is not None:
            if _parts(old.json_path)[0] != _parts(new.json_path)[0]:
                raise ValueError('A root crossing sections requires explicit REMOVE and ADD')
            if change.operation == 'UNCHANGED' and (old.body_sha256 != new.body_sha256
                    or old.kind != new.kind or (_parts(old.json_path)[0] == 'source_facts'
                    and _parts(old.json_path)[1] != _parts(new.json_path)[1])):
                raise ValueError('UNCHANGED must retain the exact declared root bytes and symbol')
        if old is not None and change.operation in {'REPLACE', 'REMOVE'}:
            parent_seeds.update(_descendants(old, old_units))
        if new is None:
            continue
        descendants = _descendants(new, new_units)
        if change.operation in {'REPLACE', 'ADD'}:
            child_seeds.update(descendants)
        previous = {u.json_path: u for u in old_units.values()} if change.operation == 'UNCHANGED' else {}
        for identifier in descendants:
            unit = new_units[identifier]
            prior = previous.get(old.json_path + unit.json_path[len(new.json_path):]) if previous else None
            if change.operation == 'UNCHANGED' and (prior is None or prior.body_sha256 != unit.body_sha256):
                raise ValueError('Unchanged descendant differs from its parent root')
            selected[identifier] = (unit, change.operation, prior,
                old.unit_id if change.operation == 'REPLACE' else None)
    old_impact = _impact(old_units, parent_seeds)
    new_impact = _impact(new_units, child_seeds)
    if set(selected) != set(new_units):
        raise ValueError('Revision must preserve the origin of every child unit')
    lineage = tuple(RevisionUnitLineage(origin=_origin(child, unit), operation=operation,
        parent_origin=_origin(parent, prior) if prior is not None else None,
        superseded_parent_root=replaced,
        declared_dependency_recheck_required=(unit.unit_id in new_impact or prior is not None and prior.unit_id in old_impact))
        for unit, operation, prior, replaced in sorted(selected.values(), key=lambda row: row[0].json_path))
    return CandidateRevisionRecord(revision_id='candidate-revision-' + stable_sha256(request.model_dump(mode='json'))[:40],
        request=request, units=lineage, declared_affected_parent_unit_ids=tuple(sorted(old_impact)),
        declared_affected_child_unit_ids=tuple(sorted(new_impact)))


def _stored_sources(request, parent_session, parent_assembler, child_session, child_assembler):
    if str(comparison_path(parent_session.source_root)).casefold() != str(comparison_path(child_session.source_root)).casefold():
        raise UnsafeResume('Candidate revision sources must belong to the same original project')
    if str(comparison_path(parent_session.directory)).casefold() == str(comparison_path(child_session.directory)).casefold():
        raise UnsafeResume('A candidate revision requires a distinct original task directory')
    parent = load_candidate_bundle(parent_session, parent_assembler, request.parent.candidate_id)[0]
    child = load_candidate_bundle(child_session, child_assembler, request.child.candidate_id)[0]
    for session, candidate, expected in ((parent_session, parent, request.parent), (child_session, child, request.child)):
        artifact = json.loads((session.directory / 'projection_candidates' / (candidate.binding.context_artifact_id + '.json')).read_text('utf8'))
        actual = candidate_handle(candidate, run_sha256=artifact['requirements_binding']['run_sha256'])
        if actual != expected:
            raise UnsafeResume('Revision run identity differs from the original registered C2/C3')
    return parent, child


def save_revision(request, *, parent_session, parent_assembler, child_session, child_assembler):
    """Explicit controller audit only; never resumes either original task."""
    request = CandidateRevisionRequest.model_validate(request)
    parent, child = _stored_sources(request, parent_session, parent_assembler, child_session, child_assembler)
    record = build_revision(request, parent, child)
    with task_lock(child_session.lock_path):
        child_assembler.sources.validate_stored_session(child_session)
        candidate_path = child_session.directory / 'analysis_candidates' / (child.candidate_id + '.json')
        receipt = child_session.store.work(child.binding.identity.work_item_id)['receipt']
        if (parse_candidate_record(json.loads(candidate_path.read_text('utf8'))) != child
                or stable_sha256(receipt) != child.binding.receipt_sha256):
            raise UnsafeResume('Revision target changed after original receipt reconstruction')
        atomic_artifact(child_session.directory / 'analysis_candidate_revisions' / (record.revision_id + '.json'),
                        encoded(record.model_dump(mode='json')))
    return record


def load_revision(child_session, child_assembler, revision_id, *, parent_session, parent_assembler):
    prefix = 'candidate-revision-'
    if (not revision_id.startswith(prefix) or len(revision_id) != len(prefix) + 40
            or any(c not in '0123456789abcdef' for c in revision_id[len(prefix):])):
        raise ValueError('Invalid candidate revision identity')
    path = child_session.directory / 'analysis_candidate_revisions' / (revision_id + '.json')
    with task_lock(child_session.lock_path):
        child_assembler.sources.validate_stored_session(child_session)
        record = CandidateRevisionRecord.model_validate(json.loads(path.read_text('utf8')))
    if record.revision_id != revision_id:
        raise UnsafeResume('Revision file identity changed')
    parent, child = _stored_sources(record.request, parent_session, parent_assembler, child_session, child_assembler)
    if build_revision(record.request, parent, child) != record:
        raise UnsafeResume('Revision differs from original receipt-bound reconstruction')
    return record
