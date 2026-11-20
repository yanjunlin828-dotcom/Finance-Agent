"""U4b affected-company selection; U3a remains the only packet assembler."""
from finresearch.workflow.projection.analysis_packets import owner
from finresearch.workflow.orchestration.material_executor import content_fingerprint


def company_fingerprint(store, company):
    return content_fingerprint(r for r in store.current_view() if owner(r) == company)


def affected_companies(store, bundle, last_analyzed):
    """Select by actual content, not FOUND/new IDs or ranking/coverage alone.

    NO_HIT is retained for limitations and never classified as counterevidence.
    A company-wide recheck includes cards without an edge to the new material.
    """
    candidates = {owner(r) for r in bundle.records}
    return tuple(sorted(c for c in candidates if c is not None
        and company_fingerprint(store,c) != last_analyzed.get(c)))

