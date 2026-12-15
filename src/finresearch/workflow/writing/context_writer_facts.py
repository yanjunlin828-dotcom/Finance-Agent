"""Small reviewed categorical facts: frozen scope -> actual C4 use -> C5/C6.

The reviewed sentence is not a model inference or semantic certification.
It is available only after its entire declared source group was adopted by
an actual finding; names on a retrieved but unused page do not qualify.
"""
import re

from finresearch.contracts.context_author import ReviewedWriterFact, FrozenWriterFact
from finresearch.contracts.context_quality_v2 import EvidenceRegistry
from finresearch.contracts.metrics import stable_sha256
from finresearch.workflow.evidence.context_evidence import _slice, _cells, _union, _covered, quote_ranges, ref_key


def freeze_facts(registry, declarations):
    registry = EvidenceRegistry.model_validate(registry)
    sources = {s.origin.model_dump_json(): s for s in registry.slices}
    requirements = {(r.company_id, r.item_id): r for r in registry.requirements}
    result, ids = [], set()
    for declaration in declarations:
        requirement = requirements[declaration['company_id'], declaration['item_id']]
        for facet in declaration['facets']:
            for value in facet.get('writer_facts', ()):
                rule = ReviewedWriterFact.model_validate(value)
                frozen = next(f for f in requirement.facets if f.facet_id == rule.facet_id)
                if (rule.fact_id in ids or rule.facet_id != facet['facet_id'] or not requirement.confirmed
                        or rule.authority != requirement.authority or len(frozen.alternatives) != 1
                        or not frozen.mandatory or re.search(r'[0-9{}\r\n]', rule.text)
                        or len(set(rule.source_terms)) != len(rule.source_terms)
                        or any(not t.strip() for t in rule.source_terms)):
                    raise ValueError('成文事实须为唯一、已审阅的必需事实面内无数字/标记的短事实')
                regions = frozen.alternatives[0]
                excerpts = [sources[r.model_dump_json()] for r in regions]
                text = '\n'.join(s.text for s in excerpts)
                if not all(term.strip() and term in text for term in (*rule.source_terms, *rule.required_quote_terms)):
                    raise ValueError('成文事实的审阅依据词未全部出现在冻结范围')
                result.append(FrozenWriterFact(**rule.model_dump(mode='json'), company_id=requirement.company_id,
                    item_id=requirement.item_id, reference_regions=regions,
                    reference_text_sha256=tuple(s.text_sha256 for s in excerpts)))
                ids.add(rule.fact_id)
    return tuple(result)


def adopted_facts(packet, registry, facts, uses, projection):
    registry = EvidenceRegistry.model_validate(registry)
    frozen_sources = {s.origin.model_dump_json(): s for s in registry.slices}
    quotes = {q['quote_id']: q for q in packet['quote_units']}
    result = []
    for rule in facts:
        rule = FrozenWriterFact.model_validate(rule)
        if rule.company_id != packet['company_id']:
            raise ValueError('成文事实不属于本公司')
        reference = [frozen_sources[r.model_dump_json()] for r in rule.reference_regions]
        if tuple(s.text_sha256 for s in reference) != rule.reference_text_sha256:
            raise ValueError('成文事实原审阅来源已变化')
        required = _union(_cells(s) for s in reference)
        findings = {}
        for use in uses:
            use = use.model_dump(mode='json') if hasattr(use, 'model_dump') else use
            if (use['company_id'], use['item_id']) != (rule.company_id, rule.item_id) or rule.facet_id not in use['facet_ids']:
                continue
            regions = [r for q in use['quote_ids'] for r in quote_ranges(packet, quotes[q])]
            regions.extend(projection['payload']['source_slices'][s]['origin'] for s in use['source_slice_ids'])
            findings.setdefault(stable_sha256(use['finding_ref']), []).extend(_slice(packet, r) for r in regions)
        eligible = sorted(key for key, excerpts in findings.items()
                          if _covered(required, _union(_cells(s) for s in excerpts)))
        if eligible:
            result.append({'fact_id': rule.fact_id, 'rule_sha256': stable_sha256(rule.model_dump(mode='json')),
                'company_id': rule.company_id, 'item_id': rule.item_id, 'text': rule.text,
                'finding_keys': eligible, 'semantic_certification': False,
                **({'required_quote_terms': list(rule.required_quote_terms)} if rule.required_quote_terms else {})})
    return tuple(result)


def fact_catalog(contexts, commits, claims, records, relations, units, errors):
    from finresearch.workflow.evidence.context_requirements import bound_analysis_requirements
    from finresearch.workflow.analysis.context_fulfillment import accepted_closure
    from finresearch.storage.research_store_v2 import remap
    result = {}
    for company, context in contexts.items():
        bound = bound_analysis_requirements(context['canonical_packet'], context)
        if bound is None or not bound.writer_facts:
            continue
        commit = commits[company]
        proof = commit['accepted_analysis']['context_acceptance']
        actual = adopted_facts(context['canonical_packet'], context['registry'], bound.writer_facts,
            proof['evidence_uses'], context['projection'])
        if list(actual) != proof.get('writer_fact_bindings'):
            raise ValueError('C5成文事实不等于原C4接受附件')
        roots = {stable_sha256(u['finding_ref']): remap(u['finding_ref'], commit['result']['assigned_refs'])
                 for u in proof['evidence_uses']}
        for rule in bound.writer_facts:
            fact = next((f for f in actual if f['fact_id'] == rule.fact_id), None)
            handles = [h for h, c in claims.items() if (c['company_id'], c['item_id']) == (company, rule.item_id)
                and fact is not None and any(ref_key(roots[key]) in accepted_closure((c['claim_ref'],), records, relations)
                    for key in fact['finding_keys'])]
            if not handles:
                unit = next(u for u in units if (u.company_id, u.item_id) == (company, rule.item_id))
                if unit.status != 'LIMITED':
                    errors.append(company + ':' + rule.item_id + ':REQUIRED_WRITER_FACT_MISSING:' + rule.fact_id)
                continue
            result['f' + str(len(result) + 1).zfill(4)] = dict(fact, allowed_claim_handles=handles)
    return result


def adopted_note_quotes(contexts, bindings, units, source_objects):
    """Build complete quotes from closed notes already adopted within C4 bounds."""
    from finresearch.contracts.context_quality_v2 import EvidenceRegistry
    from finresearch.contracts.quality_v1 import RecordVersionQuality, SourceSection
    from finresearch.workflow.evidence.context_derived_amounts import _clipped_ranges
    from finresearch.workflow.evidence.evidence_units import make_unit
    result = []
    for unit in units:
        binding = bindings.get(unit.company_id)
        if not binding:
            continue
        segments = {r.facet_id for r in getattr(getattr(binding, 'amount_plan', None), 'rules', ())
                    if r.item_id == unit.item_id and r.syntax == 'SEGMENT_REVENUE_CNY_1'}
        if not binding.scope_reviews and not segments:
            continue
        context = contexts[unit.company_id]
        packet = context['canonical_packet']
        registry = EvidenceRegistry.model_validate(context['registry'])
        requirement = next(r for r in registry.requirements if r.item_id == unit.item_id)
        reference = {s.origin.model_dump_json(): s for s in registry.slices}
        for facet in requirement.facets:
            segment = facet.facet_id in segments
            if not segment and (facet.scope_kind != 'CLOSED_NOTE' or not binding.scope_reviews):
                continue
            ids = sorted({i for use in unit.adopted_uses if facet.facet_id in use['facet_ids']
                for i in (*use['source_slice_ids'], *use['quote_ids'])})
            sources = [s for i in ids for s in source_objects[i]]
            actual = _union(_cells(s) for s in sources)
            for alternative in facet.alternatives:
                required = _union(_cells(reference[r.model_dump_json()]) for r in alternative)
                if not _covered(required, actual):
                    continue
                # Only an adopted complete explanation can carry disclosed
                # percentages. Never promote a table cell to a calculated rate.
                if segment:
                    alternative = [r for r in alternative if re.match(
                        r'^(?:主营业务)?分产品(?:收入)?变动说明[:：]', reference[r.model_dump_json()].text)]
                    if len(alternative) != 1:
                        continue
                ranges = []
                for target in alternative:
                    target_cells = _cells(reference[target.model_dump_json()])
                    candidates = [source for source in sources if _covered(target_cells, _cells(source))]
                    if not candidates:
                        break
                    source = min(candidates, key=lambda s: (len(s.text), s.origin.model_dump_json()))
                    ranges.extend(_clipped_ranges(source, target_cells))
                if len(ranges) != len(alternative):
                    continue
                ranges = sorted(ranges, key=lambda r: (r.pdf_page, r.start))
                if not 1 <= len(ranges) <= 2 or len({r.pdf_page for r in ranges}) != len(ranges):
                    continue
                from finresearch.contracts.quality_v1 import QuoteRange
                ordered = [QuoteRange(**{k: v for k, v in r.model_dump(mode='json').items()
                    if k in {'source_ref', 'locator_index', 'start', 'end'}}) for r in ranges]
                quote = make_unit([RecordVersionQuality.model_validate(r) for r in packet['records']], ordered,
                    sections=[SourceSection.model_validate(s) for s in packet['source_sections']],
                    page_line_counts=packet['page_line_counts'])
                if quote.completeness == 'COMPLETE' and (not segment or quote.unit_type == 'PARAGRAPH'):
                    result.append({'policy': 'adopted-product-note-1' if segment else 'adopted-closed-note-quote-1',
                        'company_id': unit.company_id, 'item_id': unit.item_id,
                        'quote': quote.model_dump(mode='json'),
                        'sources': [_slice(packet, r).model_dump(mode='json') for r in ranges]})
                break
    return result


def required_note_quotes(facts, quotes, source_objects, units, errors):
    """Bind reviewed mandatory literals to complete quotes of the same item."""
    result = {}
    for handle, fact in facts.items():
        terms = fact.get('required_quote_terms', ())
        if not terms:
            continue
        item_key = fact['company_id'] + ':' + fact['item_id']
        choices = [key for key, quote in quotes.items() if item_key in quote['item_keys']
            and all(term in '\n'.join(s.text for s in source_objects[quote['evidence_id']]) for term in terms)]
        if not choices:
            unit = next(u for u in units if (u.company_id, u.item_id) == (fact['company_id'], fact['item_id']))
            if unit.status != 'LIMITED':
                errors.append(item_key + ':REQUIRED_COMPLETE_QUOTE_MISSING:' + fact['fact_id'])
        result[handle] = {'policy': 'required-adopted-note-quote-1', 'fact_id': fact['fact_id'],
            'company_id': fact['company_id'], 'item_id': fact['item_id'],
            'source_terms': list(terms), 'quote_handles': choices,
            'disposition': 'REQUIRED' if choices else 'EXPLICIT_LIMITED'}
    return result
