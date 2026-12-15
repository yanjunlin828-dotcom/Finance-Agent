"""C2 exact sources, requirement ranges and selection. No fetch or meaning verdict."""
from datetime import date
import hashlib

from finresearch.contracts.context_quality_v2 import (
    SourceRange, SourceSlice, EvidenceRegistry, QuestionEvidenceRequirement, CompletenessAssessment)
from finresearch.contracts.metrics import stable_sha256
from finresearch.contracts.quality_v1 import RecordVersionQuality, SourceSection
from finresearch.workflow.evidence.evidence_units import verify_unit

SELECTION_VERSION = 'context-evidence-2.1-union-and-reviewed-slices'


def ref_key(ref):
    data = ref.model_dump(mode='json') if hasattr(ref, 'model_dump') else ref
    return data['record_id'], data['version'], data['kind']


def ranges_overlap(left, right):
    """Unknown ranges cannot justify different directional roles on one source."""
    if not left or not right:
        return True
    for first in left:
        for second in right:
            if (ref_key(first['source_ref']) == ref_key(second['source_ref'])
                    and first['locator_index'] == second['locator_index']
                    and max(first['start'], second['start']) < min(first['end'], second['end'])):
                return True
    return False


def fact_ranges(packet, projection, payload):
    """Exact declared anchor ranges; None means an existing unscoped fact."""
    anchor = payload.get('anchor')
    if not anchor or 'calculation_ref' in anchor:
        return None
    if 'quote_id' in anchor:
        unit = next(q for q in packet['quote_units'] if q['quote_id'] == anchor['quote_id'])
        values = quote_ranges(packet, unit)
    else:
        values = [projection['payload']['source_slices'][anchor['source_slice_id']]['origin']]
    return [v.model_dump(mode='json') if hasattr(v, 'model_dump') else v for v in values]


def records_by_ref(packet):
    rows = packet['records'] if 'records' in packet else packet['effective_records']
    current = [r for r in rows if r['lifecycle'] == 'CURRENT']
    result = {ref_key(r['ref']): r for r in current}
    if len(result) != len(current):
        raise ValueError('Duplicate current record identity')
    return result


def _source(packet, region):
    region = SourceRange.model_validate(region)
    record = records_by_ref(packet).get(ref_key(region.source_ref))
    if record is None or record['payload']['kind'] != 'EVIDENCE':
        raise ValueError('Range source missing, stale or wrong kind')
    if region.locator_index >= len(record['payload']['locators']):
        raise ValueError('Locator outside canonical evidence')
    loc = record['payload']['locators'][region.locator_index]
    if (region.document_id, region.document_sha256, region.snapshot_id, region.pdf_page) != (
            loc['document_id'], loc['document_sha256'], loc['snapshot_id'], loc['pdf_page']):
        raise ValueError('Source range identity does not match canonical locator')
    if not 0 <= region.start < region.end <= len(loc['text']):
        raise ValueError('Source range offset outside canonical text')
    if loc['line_end'] - loc['line_start'] + 1 != len(loc['text'].splitlines()):
        raise ValueError('Locator text does not match its physical line bounds')
    scope = packet['spec']['scope']
    if (record['payload']['company_id'] not in scope['companies']
            or record['payload']['fiscal_year'] not in scope['fiscal_years']
            or date.fromisoformat(loc['document_published_on']) > date.fromisoformat(scope['as_of'])):
        raise ValueError('Source company, report year or disclosure date outside frozen scope')
    return record, loc


def _slice(packet, region):
    region = SourceRange.model_validate(region)
    record, loc = _source(packet, region)
    prefix = loc['text'][:region.start]
    text = loc['text'][region.start:region.end]
    issuers = {s['issuer'] for s in packet.get('source_sections', ())
               if s['document_id'] == region.document_id and s['document_sha256'] == region.document_sha256
               and s['page_start'] <= region.pdf_page <= s['page_end']}
    return SourceSlice(origin=region, company_id=record['payload']['company_id'],
        fiscal_year=record['payload']['fiscal_year'], document_published_on=loc['document_published_on'],
        line_start=loc['line_start'] + prefix.count('\n'), column_start=len(prefix.rsplit('\n', 1)[-1]),
        text=text, text_sha256=hashlib.sha256(text.encode('utf-8')).hexdigest(),
        issuer=next(iter(issuers)) if len(issuers) == 1 else 'UNKNOWN')


def range_coordinates(packet, region):
    source = _slice(packet, region)
    text = source.text
    start = source.line_start, source.column_start
    end = (start[0] + text.count('\n'), len(text.rsplit('\n', 1)[-1]) if '\n' in text else start[1] + len(text))
    r = source.origin
    return (r.document_id, r.document_sha256, r.snapshot_id, r.pdf_page), start, end


def _cells(source):
    r = source.origin
    space = (r.document_id, r.document_sha256, r.snapshot_id, r.pdf_page,
             source.company_id, source.fiscal_year, source.document_published_on, source.issuer)
    line, column = source.line_start, source.column_start
    result = {}
    for char in source.text:
        result[space, line, column] = char
        line, column = (line + 1, 0) if char == '\n' else (line, column + 1)
    return result


def _union(parts):
    result = {}
    for part in parts:
        for coordinate, char in part.items():
            if coordinate in result and result[coordinate] != char:
                raise ValueError('Conflicting text at the same physical source coordinates')
            result[coordinate] = char
    return result


def _covered(required, actual):
    return all(actual.get(position) == char for position, char in required.items())


def _goal_identity(packet):
    spec = packet['spec']
    return stable_sha256(dict(scope=spec['scope'], question=spec['request']['question'],
                              answer_items=spec['answer_items'], answer_requirements=spec['answer_requirements']))


def build_registry(packet, requirements):
    requirements = tuple(QuestionEvidenceRequirement.model_validate(r) for r in requirements)
    expected = {(c, i['item_id']) for i in packet['spec']['answer_items'] for c in i['company_ids']
                if 'company_id' not in packet or packet['company_id'] == c}
    if {(r.company_id, r.item_id) for r in requirements} != expected:
        raise ValueError('Registry requirements must match all actual company/items')
    slices = {}
    for requirement in requirements:
        for facet in requirement.facets:
            for alternative in facet.alternatives:
                for region in alternative:
                    source = _slice(packet, region)
                    if source.company_id != requirement.company_id:
                        raise ValueError('Requirement range belongs to another company')
                    slices[region.model_dump_json()] = source
    return EvidenceRegistry(canonical_packet_sha256=stable_sha256(packet), goal_sha256=_goal_identity(packet), requirements=requirements,
                            slices=tuple(slices[k] for k in sorted(slices)))


def _registry(registry, requirement=None, packet=None):
    if registry is None:
        return None
    registry = EvidenceRegistry.model_validate(registry)
    if requirement is not None and requirement not in registry.requirements:
        raise ValueError('Requirements differ from frozen registry; cannot lower a gate')
    if packet is not None and registry.goal_sha256 != _goal_identity(packet):
        raise ValueError('Frozen requirements belong to another question or scope')
    return {s.origin.model_dump_json(): s for s in registry.slices}


def _required(packet, regions, registry):
    sources = []
    for region in regions:
        r = SourceRange.model_validate(region)
        source = _slice(packet, r) if registry is None else registry.get(r.model_dump_json())
        if source is None:
            raise ValueError('Required range is not in the frozen registry')
        scope = packet['spec']['scope']
        if (source.company_id not in scope['companies'] or source.fiscal_year not in scope['fiscal_years']
                or source.document_published_on > date.fromisoformat(scope['as_of'])):
            raise ValueError('Frozen requirement source outside actual task scope')
        sources.append(_cells(source))
    return _union(sources)


def covers(packet, required, adopted, *, registry=None):
    required_cells = _required(packet, required, _registry(registry))
    return _covered(required_cells, _union(_cells(_slice(packet, r)) for r in adopted))


class _Quotes:
    def __init__(self, packet):
        self.packet, self.units = packet, {}
        for unit in packet['quote_units']:
            if unit['quote_id'] in self.units:
                raise ValueError('Duplicate quote identity')
            self.units[unit['quote_id']] = unit
        self.records = tuple(RecordVersionQuality.model_validate(r) for r in records_by_ref(packet).values()
                             if r['payload']['kind'] == 'EVIDENCE')
        self.sections = tuple(SourceSection.model_validate(s) for s in packet.get('source_sections', ()))
        self.cache = {}

    def read(self, identifier):
        if identifier in self.cache:
            return self.cache[identifier]
        if identifier not in self.units:
            raise ValueError('Adopted quote is not delivered')
        unit = verify_unit(self.units[identifier], self.records, sections=self.sections,
                           page_line_counts=self.packet.get('page_line_counts', {}))
        regions = []
        for span in unit.ordered_ranges:
            record = records_by_ref(self.packet)[ref_key(span.source_ref)]
            loc = record['payload']['locators'][span.locator_index]
            regions.append(SourceRange(source_ref=span.source_ref, document_id=loc['document_id'],
                document_sha256=loc['document_sha256'], snapshot_id=loc['snapshot_id'],
                locator_index=span.locator_index, pdf_page=loc['pdf_page'], start=span.start, end=span.end))
        sources = [_slice(self.packet, r) for r in regions]
        value = unit, tuple(regions), _union(_cells(s) for s in sources), {s.company_id for s in sources}
        self.cache[identifier] = value
        return value


def quote_ranges(packet, unit):
    quotes = _Quotes(packet)
    if quotes.units.get(unit['quote_id']) != unit:
        raise ValueError('Quote differs from actual canonical candidate')
    return quotes.read(unit['quote_id'])[1]


def _active(requirement, active_facets):
    active = set(active_facets)
    if not active <= {f.facet_id for f in requirement.facets}:
        raise ValueError('Unknown activated evidence facet')
    return [f for f in requirement.facets if f.mandatory or f.facet_id in active]


def _assess(requirement, facets, lookup, packet, actual, calculation_slots):
    missing, unknown, status = [], [], {}
    for facet in facets:
        if not facet.alternatives or facet.boundary_authority == 'UNKNOWN':
            unknown.append(facet.facet_id)
            status[facet.facet_id] = 'UNKNOWN'
        elif any(_covered(_required(packet, group, lookup), actual) for group in facet.alternatives):
            status[facet.facet_id] = 'COVERED'
        else:
            missing.append(facet.facet_id)
            status[facet.facet_id] = 'MISSING'
    if not facets and not requirement.required_calculation_slots:
        unknown.append('REQUIREMENT_EMPTY')
    missing_slots = sorted(set(requirement.required_calculation_slots) - set(calculation_slots))
    complete = bool(requirement.confirmed and not (missing or unknown or missing_slots))
    def dimension(kind):
        states = [status[f.facet_id] for f in facets if f.scope_kind == kind]
        return 'UNKNOWN' if 'UNKNOWN' in states else 'MISSING' if 'MISSING' in states else 'COVERED' if states else 'NOT_APPLICABLE'
    assessment = CompletenessAssessment(source_ranges='VALID', table_context=dimension('TABLE_CONTEXT'),
        note_closure=dimension('CLOSED_NOTE'), structural_coverage=complete)
    return dict(company_id=requirement.company_id, item_id=requirement.item_id, missing_facets=missing,
        unknown_facets=unknown, missing_calculation_slots=missing_slots, requirements_confirmed=requirement.confirmed,
        structural_coverage=complete, completeness=assessment.model_dump(mode='json'),
        facet_status=status, semantic_certification=False)


def node_read_registry(packet, registry):
    """Add the exact new read as a separate obligation, never an alternative to the original ones."""
    work = packet.get('planning_leaf_workset') or {}
    read = work.get('node_read') or {}
    item = read.get('protocol_item')
    if not item:
        return registry
    base = EvidenceRegistry.model_validate(registry)
    company = packet['company_id']
    req, = [r for r in base.requirements if (r.company_id, r.item_id) == (company, item)]
    need, = [n for n in packet['research_needs'] if stable_sha256(n) == read['need_sha256']]
    row, = [r for r in work['leaf_evidence'][read['node_id']] if r.get('read_origins')]
    region, = row['read_origins']
    source = _slice(packet, region)
    result, = [r for r in packet['material_results'] if r['action_id'] == read['action_id']]
    if (req.authority != 'PROTOCOL' or not req.confirmed
            or req.requirement_id != 'protocol-' + stable_sha256([company, item])[:20]
            or need['origin'] != 'ANALYSIS_GAP' or need['kind'] != 'TEXT_EVIDENCE'
            or need['answer_item_ids'] != [item] or need['company_id'] != company
            or result['status'] != 'FOUND' or region['source_ref'] not in result['refs']
            or result['actual_need'] != dict(need, local_id='need-' + read['need_sha256'][:28])
            or row['need_ids'] != [result['actual_need']['local_id']]
            or region['source_ref'] not in row['refs'] or source.company_id != company
            or source.fiscal_year != need['fiscal_year']
            or not any(s.origin.document_id == region['document_id']
                       and s.origin.document_sha256 == region['document_sha256']
                       and s.origin.snapshot_id == region['snapshot_id']
                       for s in base.slices if s.company_id == company)):
        raise ValueError('Supplement must belong to the verified question, filing and read')
    data = base.model_dump(mode='json')
    target, = [r for r in data['requirements'] if r['requirement_id'] == req.requirement_id]
    target['facets'].append(dict(facet_id=row['evidence_id'], description=need['purpose'],
        mandatory=True, scope_kind='FACT', boundary_authority='PROTOCOL', alternatives=[[region]]))
    if not any(s.origin == source.origin for s in base.slices):
        data['slices'].append(source.model_dump(mode='json'))
    return EvidenceRegistry.model_validate(data)


def reviewed_source_cells(packet, requirement, lookup, *, active_facets=(), permitted_facets=None):
    """The original exact SourceSlice allowance, shared by C3 choices and C4.

    UNKNOWN facets grant no cells. A union never grants another question's
    ranges; callers still bind the actual company, requirement and registry.
    """
    requirement = QuestionEvidenceRequirement.model_validate(requirement)
    return _union(_required(packet, group, lookup) for f in _active(requirement,
        active_facets if permitted_facets is None else permitted_facets)
        if f.boundary_authority != 'UNKNOWN' for group in f.alternatives)


def assess_use(packet, requirement, quote_ids, calculation_slots=(), *, registry=None, active_facets=(), source_slices=(),
               permitted_facets=None):
    requirement = QuestionEvidenceRequirement.model_validate(requirement)
    lookup = _registry(registry, requirement, packet)
    if len(set(quote_ids)) != len(quote_ids):
        raise ValueError('Adopted quote is duplicated')
    quotes, parts = _Quotes(packet), []
    for identifier in quote_ids:
        _, _, cells, owners = quotes.read(identifier)
        if owners != {requirement.company_id}:
            raise ValueError('Adopted source belongs to another company')
        parts.append(cells)
    if source_slices:
        if lookup is None:
            raise ValueError('SourceSlice selection requires a frozen reviewed registry')
        allowed = reviewed_source_cells(packet, requirement, lookup,
            active_facets=active_facets, permitted_facets=permitted_facets)
        for value in source_slices:
            source = SourceSlice.model_validate(value)
            if source.company_id != requirement.company_id or _slice(packet, source.origin) != source:
                raise ValueError('Selected SourceSlice is not exact current material')
            cells = _cells(source)
            if not _covered(cells, allowed):
                raise ValueError('Selected SourceSlice is outside reviewed active ranges')
            parts.append(cells)
    return _assess(requirement, _active(requirement, active_facets), lookup, packet, _union(parts), calculation_slots)


def _registered_slices(packet, required, *, allow_partial=False):
    """Resolve reviewed physical text into actual current excerpt versions.

    This separate representation does not change a legacy quote's COMPLETE label.
    Runs remain separate slices; no skipped line or page is joined into raw text.
    """
    candidates = []
    for record in records_by_ref(packet).values():
        if record['payload']['kind'] != 'EVIDENCE':
            continue
        for index, loc in enumerate(record['payload']['locators']):
            if not loc['text']:
                continue
            full = SourceRange(source_ref=record['ref'], document_id=loc['document_id'],
                document_sha256=loc['document_sha256'], snapshot_id=loc['snapshot_id'],
                locator_index=index, pdf_page=loc['pdf_page'], start=0, end=len(loc['text']))
            try:
                source = _slice(packet, full)
            except ValueError:
                continue  # An invalid current source can never be a reviewed slice.
            run = None
            for offset, (position, char) in enumerate(_cells(source).items()):
                if required.get(position) == char:
                    if run is None:
                        run = offset
                elif run is not None:
                    candidates.append(_slice(packet, full.model_copy(update={'start': run, 'end': offset})))
                    run = None
            if run is not None:
                candidates.append(_slice(packet, full.model_copy(update={'start': run})))
    # An intact reviewed passage must win over a shorter overlapping excerpt.
    # Every candidate already contains only the requested physical cells.
    candidates.sort(key=lambda s: (len(s.text) != len(required), len(s.text), s.origin.model_dump_json()))
    pending, selected = dict(required), []
    for source in candidates:
        cells = _cells(source)
        if any(pending.get(p) == c for p, c in cells.items()):
            selected.append(source)
            pending = {p: c for p, c in pending.items() if cells.get(p) != c}
        if not pending:
            return selected
    return selected if allow_partial and selected else None


def select_quotes(packet, requirement, *, registry=None, active_facets=(), include_partial=False, prefer_registered=False):
    """Prefer one closed candidate, otherwise a deterministic covering union.

    This does not promise global minimum size. Every added unit covers actual
    missing characters; ranking scores never stand in for evidence or meaning.
    """
    requirement = QuestionEvidenceRequirement.model_validate(requirement)
    lookup = _registry(registry, requirement, packet)
    quotes, candidates, rejected = _Quotes(packet), [], []
    for identifier in sorted(quotes.units):
        try:
            unit, regions, cells, owners = quotes.read(identifier)
            if owners != {requirement.company_id}:
                reason = 'OTHER_COMPANY'
            elif unit.completeness != 'COMPLETE':
                reason = 'RESTRICTED_CANDIDATE_' + unit.completeness
            else:
                candidates.append((identifier, len(unit.raw_quote), cells))
                continue
        except (ValueError, KeyError, IndexError) as exc:
            reason = 'INVALID_SOURCE_OR_QUOTE_' + type(exc).__name__
        rejected.append(dict(quote_id=identifier, reason=reason))
    candidates.sort(key=lambda c: (c[1], c[0]))
    chosen, unavailable, reasons, slices = set(), [], {}, {}
    partial_delivered = False
    for facet in _active(requirement, active_facets):
        if not facet.alternatives or facet.boundary_authority == 'UNKNOWN':
            unavailable.append(facet.facet_id)
            reasons[facet.facet_id] = 'BOUNDARY_OR_REQUIREMENT_UNKNOWN'
            continue
        protocol_text = (packet.get('planning_leaf_workset') and requirement.authority == 'PROTOCOL'
                         and facet.scope_kind == 'FACT' and facet.boundary_authority == 'PROTOCOL')
        if (prefer_registered or protocol_text) and lookup is not None and requirement.confirmed:
            exact = [_registered_slices(packet, _required(packet, group, lookup)) for group in facet.alternatives]
            exact = [ss for ss in exact if ss]
            if exact:
                selected = min(exact, key=lambda ss: (sum(len(s.text) for s in ss),
                    tuple(s.origin.model_dump_json() for s in ss)))
                slices.update((stable_sha256(s.model_dump(mode='json')), s.model_dump(mode='json')) for s in selected)
                continue
        options = []
        for group in facet.alternatives:
            required = _required(packet, group, lookup)
            single = next((c for c in candidates if _covered(required, c[2])), None)
            if single:
                options.append([single])
                continue
            pending, units = dict(required), []
            while pending:
                gains = [(sum(pending.get(p) == char for p, char in c[2].items()), c) for c in candidates
                         if c[0] not in {u[0] for u in units}]
                gain, candidate = max(gains, key=lambda v: (v[0], -v[1][1], v[1][0]), default=(0, None))
                if gain == 0:
                    break
                units.append(candidate)
                pending = {p: char for p, char in pending.items() if candidate[2].get(p) != char}
            if not pending:
                options.append(units)
        if not options:
            resolved = []
            if lookup is not None and requirement.confirmed:
                for group in facet.alternatives:
                    exact = _registered_slices(packet, _required(packet, group, lookup))
                    if exact:
                        resolved.append(exact)
            if resolved:
                selected = min(resolved, key=lambda ss: (sum(len(s.text) for s in ss),
                    tuple(s.origin.model_dump_json() for s in ss)))
                slices.update((stable_sha256(s.model_dump(mode='json')), s.model_dump(mode='json')) for s in selected)
            else:
                unavailable.append(facet.facet_id)
                reasons[facet.facet_id] = 'NO_VERIFIED_QUOTE_OR_REGISTERED_SLICE_UNION_COVERS_REQUIRED_RANGE'
                # Only the new explicit workset requests incomplete material.
                # Resolve exact intersections from current task records; never
                # copy the reference text into delivered evidence or assert closure.
                partials = []
                if include_partial and lookup is not None and requirement.confirmed:
                    for group in facet.alternatives:
                        required = _required(packet, group, lookup)
                        actual = _registered_slices(packet, required, allow_partial=True)
                        if actual:
                            cells = _union(_cells(s) for s in actual)
                            gain = sum(cells.get(p) == char for p, char in required.items())
                            partials.append((gain, actual))
                if partials:
                    _, selected = min(partials, key=lambda row: (-row[0], sum(len(s.text) for s in row[1]),
                        tuple(s.origin.model_dump_json() for s in row[1])))
                    slices.update((stable_sha256(s.model_dump(mode='json')), s.model_dump(mode='json')) for s in selected)
                    partial_delivered = True
        else:
            selected = min(options, key=lambda us: (sum(u[1] for u in us), tuple(u[0] for u in us)))
            chosen.update(u[0] for u in selected)
    excluded = rejected + [dict(quote_id=c[0], reason='NOT_REQUIRED_OR_COVERED_BY_SELECTED_RANGE')
                            for c in candidates if c[0] not in chosen]
    return dict(quote_ids=sorted(chosen), unavailable_facets=unavailable, unavailable_reasons=reasons,
                source_slices=[slices[k] for k in sorted(slices)],
                excluded=sorted(excluded, key=lambda r: r['quote_id']),
                selection_version='context-evidence-2.2-explicit-partial-workset' if partial_delivered else SELECTION_VERSION,
                semantic_certification=False)


def acquisition_view(packet, requirement, *, registry, active_facets=()):
    """Only current verified material is acquired; selection is never delivery."""
    requirement = QuestionEvidenceRequirement.model_validate(requirement)
    lookup = _registry(registry, requirement, packet)
    parts, slots = [], []
    for record in records_by_ref(packet).values():
        payload = record['payload']
        if payload['kind'] == 'EVIDENCE' and payload['company_id'] == requirement.company_id:
            for index, loc in enumerate(payload['locators']):
                if not loc['text']:
                    continue
                region = SourceRange(source_ref=record['ref'], document_id=loc['document_id'],
                    document_sha256=loc['document_sha256'], snapshot_id=loc['snapshot_id'],
                    locator_index=index, pdf_page=loc['pdf_page'], start=0, end=len(loc['text']))
                parts.append(_cells(_slice(packet, region)))
        elif payload['kind'] == 'CALCULATION' and payload['calculation']['company_id'] == requirement.company_id and payload['calculation']['status'] == 'VALID':
            slots.append(payload['slot'])
    actual = _union(parts)
    facets = _active(requirement, active_facets)
    report = _assess(requirement, facets, lookup, packet, actual, slots)
    gaps = []
    for facet in facets:
        if report['facet_status'][facet.facet_id] == 'COVERED':
            continue
        alternatives = []
        for alternative in facet.alternatives:
            missing = []
            for region in alternative:
                source = lookup[region.model_dump_json()]
                if _covered(_cells(source), actual):
                    continue
                end = source.line_start + len(source.text.splitlines()) - 1
                anchors = [r['ref'] for r in records_by_ref(packet).values()
                    if r['payload']['kind'] == 'EVIDENCE' and r['payload']['company_id'] == requirement.company_id
                    and any(loc['document_id'] == region.document_id and loc['document_sha256'] == region.document_sha256
                        and loc['snapshot_id'] == region.snapshot_id and abs(loc['pdf_page'] - region.pdf_page) <= 1
                        for loc in r['payload']['locators'])]
                missing.append(dict(document_id=region.document_id, pdf_page=region.pdf_page,
                    line_start=source.line_start, line_end=end, text_sha256=source.text_sha256,
                    suggested_windows=[dict(source_ref=ref, pdf_page=region.pdf_page,
                        line_start=source.line_start, line_end=end) for ref in anchors],
                    disposition='REGISTERED_EXCERPT_REQUIRES_EXISTING_BUDGET_CHECK' if anchors else 'NEEDS_REGISTERED_SEARCH_OR_INPUT'))
            alternatives.append(missing)
        gaps.append(dict(facet_id=facet.facet_id, alternatives=alternatives,
                         reason=report['facet_status'][facet.facet_id]))
    return report | {'acquisition_state': 'ACQUIRED_NOT_DELIVERED' if report['structural_coverage'] else 'MISSING_OR_UNKNOWN',
                     'delivery_state': 'NOT_ASSESSED', 'adoption_state': 'NOT_ASSESSED', 'gaps': gaps}


def evidence_report(packet, registry, *, activated=None):
    """Derived C2 inspection; does not modify a packet or create a second ledger."""
    registry = EvidenceRegistry.model_validate(registry)
    _registry(registry, packet=packet)
    expected = {(c, i['item_id']) for i in packet['spec']['answer_items'] for c in i['company_ids']
                if 'company_id' not in packet or c == packet['company_id']}
    if {(r.company_id, r.item_id) for r in registry.requirements} != expected:
        raise ValueError('Registry is not bound to this task company/item set')
    activated = activated or {}
    keys = {r.company_id + ':' + r.item_id for r in registry.requirements}
    if not set(activated) <= keys:
        raise ValueError('Activated condition belongs to another company/item')
    rows = []
    for requirement in registry.requirements:
        active = activated.get(requirement.company_id + ':' + requirement.item_id, ())
        acquisition = acquisition_view(packet, requirement, registry=registry, active_facets=active)
        selection = select_quotes(packet, requirement, registry=registry, active_facets=active)
        rows.append(dict(company_id=requirement.company_id, item_id=requirement.item_id,
            acquisition=acquisition, selection=selection,
            selected_scope=assess_use(packet, requirement, selection['quote_ids'],
                registry=registry, active_facets=active, source_slices=selection['source_slices'])))
    return dict(registry_sha256=stable_sha256(registry.model_dump(mode='json')),
        input_packet_sha256=stable_sha256(packet), selection_version=SELECTION_VERSION,
        items=rows, semantic_certification=False, model_calls=0, material_actions=0,
        delivery_state='NOT_ASSESSED', adoption_state='NOT_ASSESSED')
