"""Same pure material/obligation assessment before STOPPED and again at C5.

No lifecycle change, new fact, need, model call, author marker or freeze. Runtime
callers must first replay original C4 receipts and requirement authority.
"""
import copy
from dataclasses import dataclass

from finresearch.contracts.context_author import AuthorHandoff
from finresearch.contracts.context_readiness import WriterReadinessReport
from finresearch.contracts.metrics import stable_sha256

VERSION = 'context_writer_readiness_1'


@dataclass(frozen=True)
class ReadinessProjection:
    report: WriterReadinessReport
    handoff: AuthorHandoff | None
    archive: dict | None


def assess_readiness(spec, current, relations, commits, contexts, protocol, protocol_text,
                     stop, source_lock_sha256):
    """Preserve all C5 obligations, including missing and unusable numbers.

    Expected material-contract refusal is an explicit non-ready result. Missing
    fields/internal errors still propagate; they are not model/coverage faults.
    The stop hash belongs to this candidate projection and is never embedded
    back into that stop, avoiding a circular boundary/report identity.
    """
    from finresearch.workflow.writing.context_author import build_handoff
    from finresearch.workflow.orchestration.input_check_scope import input_check_scope
    # Reuse only the pure projection. The caller still rechecks every original receipt.
    scope = input_check_scope()
    if scope is not None:
        key = stable_sha256([spec.digest, current, relations, commits, contexts,
                             protocol, protocol_text, stop, source_lock_sha256])
        if scope.readiness and scope.readiness[0] == key:
            return copy.deepcopy(scope.readiness[1])
    handoff, archive = None, None
    try:
        handoff, archive = build_handoff(spec, current, relations, commits, contexts,
            protocol, protocol_text, stop, source_lock_sha256)
        preflight = copy.deepcopy(handoff.preflight)
    except ValueError as exc:
        preflight = {'accepted': False,
            'errors': ['AUTHOR_MATERIAL_CONTRACT: ' + str(exc)],
            'authority': 'STRUCTURAL_FEASIBILITY_NOT_SEMANTIC_CERTIFICATION'}
    if stop.get('writer_budget_available') is False:
        preflight['errors'] = sorted(set(preflight['errors']) | {'WRITER_BUDGET_UNAVAILABLE'})
        preflight['accepted'] = False
    if handoff is not None and preflight != handoff.preflight:
        handoff = handoff.model_copy(update={'preflight': copy.deepcopy(preflight)})
    report = WriterReadinessReport(input_revision=stop['research_revision'], spec_sha256=spec.digest,
        source_lock_sha256=source_lock_sha256, frozen_protocol_sha256=spec.protocol_sha256,
        candidate_stop_sha256=stable_sha256(stop), accepted_commits_sha256=stable_sha256(commits),
        accepted=preflight['accepted'], blockers=tuple(sorted(set(preflight['errors']))),
        preflight=preflight)
    projection = ReadinessProjection(report, handoff, archive)
    if scope is not None:
        scope.readiness = key, copy.deepcopy(projection)
    return projection
