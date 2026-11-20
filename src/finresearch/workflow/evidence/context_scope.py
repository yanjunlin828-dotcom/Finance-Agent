"""Reviewed question/report scope bound to the original task authority."""
from finresearch.contracts.context_requirements import ReviewedItemScope
from finresearch.contracts.metrics import stable_sha256


def freeze_scope_reviews(spec, company, declarations):
    items = {i['item_id']: i for i in spec['answer_items'] if company in i['company_ids']}
    result = []
    for declaration in declarations:
        review = declaration.get('scope_review')
        if review is None:
            continue
        item = items[declaration['item_id']]
        if declaration['company_id'] != company or not declaration['confirmed']:
            raise ValueError('Scope review requires the confirmed company declaration')
        frozen = ReviewedItemScope.model_validate({**review, 'item_id': item['item_id'],
            'original_question_sha256': stable_sha256(spec['request']['question']),
            'planner_expectations_sha256': stable_sha256(item['answer_expectations'])})
        facets = {f['facet_id'] for f in declaration['facets'] if f['mandatory']}
        if (not set(frozen.report_facet_ids) <= facets
                or not set(frozen.comparison_years) <= set(spec['scope']['fiscal_years'])
                or not set(frozen.required_report_years) <= set(spec['scope']['fiscal_years'])):
            raise ValueError('Reviewed scope exceeds the original item, years or mandatory facets')
        result.append(frozen.model_dump(mode='json'))
    if len({r['item_id'] for r in result}) != len(result):
        raise ValueError('Duplicate reviewed item scope')
    return result


def adopted_report_coverage(review, requirement, registry, unit, source_objects):
    """Count report years only when the reviewed physical text was adopted."""
    from finresearch.contracts.context_quality_v2 import EvidenceRegistry, SourceRange
    from finresearch.workflow.evidence.context_evidence import _cells, _union, _covered
    registry = EvidenceRegistry.model_validate(registry)
    references = {s.origin.model_dump_json(): s for s in registry.slices}
    facets = {f['facet_id']: f for f in requirement['facets']}
    covered, missing_facets = [], {}
    for year in review.required_report_years:
        applicable, failed = [], []
        for facet_id in review.report_facet_ids:
            sources = []
            for use in unit.adopted_uses:
                if facet_id in use['facet_ids']:
                    for key in (*use['source_slice_ids'], *use['quote_ids']):
                        sources.extend(s for s in source_objects[key] if s.fiscal_year == year)
            actual = _union(_cells(s) for s in sources)
            alternatives = []
            for alternative in facets[facet_id]['alternatives']:
                target = [references[SourceRange.model_validate(r).model_dump_json()] for r in alternative]
                target = [s for s in target if s.fiscal_year == year]
                if target:
                    alternatives.append(_union(_cells(s) for s in target))
            if alternatives:
                applicable.append(facet_id)
                if not any(_covered(target, actual) for target in alternatives):
                    failed.append(facet_id)
        if applicable and not failed:
            covered.append(year)
        else:
            missing_facets[str(year)] = failed
    missing = sorted(set(review.required_report_years) - set(covered))
    return {**review.model_dump(mode='json'), 'adopted_report_years': covered,
        'missing_report_years': missing, 'missing_report_facets': missing_facets, 'coverage_status': 'MISSING' if missing else 'COVERED'}


def scope_completion(coverage, outcomes):
    """Reuse verified fulfillment outcomes for registered missing report facets."""
    if not coverage['missing_report_years']:
        return coverage
    by_facet = {o.facet_id: o for o in outcomes
        if o.item_id == coverage['item_id'] and o.kind == 'EVIDENCE_FACET'}
    missing = coverage['missing_report_facets']
    limited = all(missing[str(year)] and all(
        facet in by_facet and by_facet[facet].disposition == 'ALLOWED_LIMITED'
        and by_facet[facet].limitation_refs for facet in missing[str(year)])
        for year in coverage['missing_report_years'])
    return dict(coverage, coverage_status='LIMITED' if limited else 'MISSING')
