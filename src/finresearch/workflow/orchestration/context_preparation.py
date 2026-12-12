"""Program-owned missing-range reads under the original bounded read queue.

Frozen C2 coordinates authorize a request, never count as acquired material.
Only actual current task evidence can anchor the existing neighboring-page
extension tool. New-policy fallback declares the existing scoped text search;
this selector never executes reads/models, registers evidence or adds budget.
"""
from finresearch.contracts.context_quality_v2 import EvidenceRegistry, SourceRange
from finresearch.contracts.context_requirements import EVIDENCE_PREPARATION, LEGACY_EVIDENCE_PREPARATION
from finresearch.contracts.quality_v1 import MaterialNeedQuality
from finresearch.contracts.research_v2 import ReadWindow, VersionRef
from finresearch.contracts.metrics import stable_sha256
from finresearch.workflow.evidence.context_evidence import _cells, _covered, _slice, _union, ref_key


def _facets(snapshot, spec):
    if snapshot is None:
        return
    for frozen in snapshot.companies:
        if frozen.execution.evidence_preparation not in {EVIDENCE_PREPARATION, LEGACY_EVIDENCE_PREPARATION}:
            continue
        registry = EvidenceRegistry.model_validate(frozen.reference_artifact['registry'])
        items = {i.item_id: i for i in spec.answer_items if frozen.company_id in i.company_ids}
        slices = {s.origin.model_dump_json(): s for s in registry.slices}
        always = {(d.item_id, d.facet_id) for d in frozen.activation_plan.definitions if d.trigger == 'ALWAYS'}
        unqueried = frozen.execution.tree_review.unqueried_item_ids if frozen.execution.tree_review is not None else ()
        for requirement in registry.requirements:
            item = items[requirement.item_id]
            if not item.mandatory or item.item_id in unqueried:
                continue
            for facet in requirement.facets:
                if (item.item_id, facet.facet_id) in always:
                    yield frozen, item, facet, slices


def _records(records):
    return tuple(r.model_dump(mode='json') if hasattr(r, 'model_dump') else r for r in records
                 if (r.lifecycle if hasattr(r, 'lifecycle') else r['lifecycle']) == 'CURRENT')


def _anchors(records, source):
    region = source.origin
    result = []
    for record in records:
        payload = record['payload']
        if (payload['kind'] != 'EVIDENCE' or record['validation'] == 'REJECTED'
                or payload['company_id'] != source.company_id or payload['fiscal_year'] != source.fiscal_year):
            continue
        locators = payload['locators']
        if {loc['document_id'] for loc in locators} != {region.document_id}:
            continue
        distances = [abs(loc['pdf_page'] - region.pdf_page) for loc in locators
                     if loc['document_sha256'] == region.document_sha256
                     and loc['snapshot_id'] == region.snapshot_id
                     and loc['document_published_on'] == source.document_published_on.isoformat()]
        if distances and min(distances) <= 1:
            result.append((min(distances), ref_key(record['ref']), record['ref']))
    return [row[2] for row in sorted(result)]


def _request(snapshot, frozen, item, facet, source, anchor):
    window = ReadWindow(source_ref=VersionRef.model_validate(anchor), pdf_page=source.origin.pdf_page,
        line_start=source.line_start, line_end=source.line_start + source.text.count('\n'))
    identity = {'policy': frozen.execution.evidence_preparation, 'run': snapshot.run.digest,
        'item': item.item_id, 'facet': facet.facet_id, 'source': source.origin.model_dump(mode='json'),
        'window': window.model_dump(mode='json')}
    need = MaterialNeedQuality(local_id='required-range-' + stable_sha256(identity)[:32],
        company_id=frozen.company_id, fiscal_year=source.fiscal_year, kind='EXTEND_EXCERPT',
        locator_ref=window.source_ref, answer_requirement_ids=(item.parent_requirement_id,),
        answer_item_ids=(item.item_id,), origin='PLANNED_PREPARATION', mandatory=True,
        purpose='补齐冻结必需证据范围：' + facet.facet_id,
        completion_condition='通过原取材日志真实读取登记原文窗口；取得不代表采用或论证成立',
        priority_reason='原冻结查询顺序执行后，在同一剩余补查预算内补齐已知范围')
    return need, (window,)


def _source_key(source):
    r = source.origin
    return (source.company_id, source.fiscal_year, source.document_published_on.isoformat(),
            r.document_id, r.document_sha256, r.snapshot_id, r.pdf_page, source.issuer)


def _line_bounds(source):
    return source.line_start, source.line_start + source.text.count('\n')


def _bounded_group(group, slices, source, start, end):
    """Canonical frozen members wholly inside one exact contiguous window."""
    selected = {r.model_dump_json(): slices[r.model_dump_json()] for r in group
                if _source_key(slices[r.model_dump_json()]) == _source_key(source)
                and start <= _line_bounds(slices[r.model_dump_json()])[0]
                and _line_bounds(slices[r.model_dump_json()])[1] <= end}
    ordered = sorted(selected.values(), key=lambda s: (*_line_bounds(s), s.origin.model_dump_json()))
    if not ordered or _line_bounds(ordered[0])[0] != start:
        return ()
    reached = start - 1
    for member in ordered:
        left, right = _line_bounds(member)
        if left > reached + 1:
            return ()
        reached = max(reached, right)
    return tuple(ordered) if reached == end else ()


def _range_request(snapshot, frozen, item, facet, alternative, sources, anchor, start, end):
    need, _ = _request(snapshot, frozen, item, facet, sources[0], anchor)
    window = ReadWindow(source_ref=VersionRef.model_validate(anchor), pdf_page=sources[0].origin.pdf_page,
        line_start=start, line_end=end)
    identity = {'policy': frozen.execution.evidence_preparation, 'run': snapshot.run.digest,
        'item': item.item_id, 'facet': facet.facet_id, 'alternative': alternative,
        'sources': [s.origin.model_dump(mode='json') for s in sources], 'window': window.model_dump(mode='json')}
    return need.model_copy(update={'local_id': 'required-range-' + stable_sha256(identity)[:32]}), (window,)


def _search_request(snapshot, spec, frozen, item, facet, year):
    query = facet.description.strip()
    if year not in spec.scope.fiscal_years or not 2 <= len(query) <= 300:
        return None
    identity = {'policy': frozen.execution.evidence_preparation, 'run': snapshot.run.digest,
        'company': frozen.company_id, 'item': item.item_id, 'facet': facet.facet_id,
        'year': year, 'query': query}
    try:
        need = MaterialNeedQuality(local_id='required-search-' + stable_sha256(identity)[:32],
            company_id=frozen.company_id, fiscal_year=year, kind='TEXT_EVIDENCE', query=query,
            answer_requirement_ids=(item.parent_requirement_id,), answer_item_ids=(item.item_id,),
            origin='PLANNED_PREPARATION', mandatory=True, purpose='检索冻结必需证据范围：' + facet.facet_id,
            completion_condition='按原公司、财年、截止时点和快照检索；命中不等于登记范围完整或已采用',
            priority_reason='登记范围没有可用邻页锚，使用原文本检索并共享原准备预算')
    except ValueError:
        return None
    return need, ()


def _new_requests(snapshot, spec, frozen, item, facet, slices, alternative, possible, attempted, attempted_windows):
    group = facet.alternatives[alternative]
    buckets, disconnected = {}, set()
    for source, anchors in possible:
        if anchors:
            buckets.setdefault(_source_key(source), []).append((source, anchors))
        elif source.company_id == frozen.company_id and source.document_published_on <= spec.scope.as_of.date():
            disconnected.add(source.fiscal_year)
    requests = []
    for members in buckets.values():
        members.sort(key=lambda row: (*_line_bounds(row[0]), row[0].origin.model_dump_json()))
        windows = []
        for source, anchors in members:
            start, end = _line_bounds(source)
            if windows and start <= windows[-1][1] + 1:
                windows[-1][1] = max(windows[-1][1], end)
            else:
                windows.append([start, end, source, anchors])
        for start, end, source, anchors in windows:
            sources = _bounded_group(group, slices, source, start, end)
            if not sources:
                continue
            # A failed merged read must not be reissued as a smaller subwindow
            # after some other action happens to cover part of it.
            attempted_refs = {ref_key(a) for a in anchors}
            previously_covered = any(
                ref_key(w['source_ref']) in attempted_refs and w['pdf_page'] == source.origin.pdf_page
                and w['line_start'] <= start and end <= w['line_end']
                for identifier, prior in attempted_windows.items() if identifier in attempted for w in prior)
            if previously_covered or any(_range_request(snapshot, frozen, item, facet, alternative,
                    sources, anchor, start, end)[0].local_id in attempted for anchor in anchors):
                continue
            requests.append(_range_request(snapshot, frozen, item, facet, alternative,
                sources, anchors[0], start, end))
    for year in sorted(disconnected):
        request = _search_request(snapshot, spec, frozen, item, facet, year)
        if request is not None and request[0].local_id not in attempted:
            requests.append(request)
    return requests


def completion_requests(snapshot, spec, records, attempted=(), *, attempted_windows=None):
    """Choose one equivalent range set per required facet, only actual gaps.

    Legacy policy retains its original single-range neighbor requests. New
    policy coalesces bounded same-page ranges and declares a scoped existing
    text search for disconnected ranges. Neither policy can jump excerpt pages.
    """
    records = _records(records)
    attempted = set(attempted)
    attempted_windows = attempted_windows or {}
    actual_by_company = {}
    requests = []
    for frozen, item, facet, slices in _facets(snapshot, spec):
        if frozen.company_id not in actual_by_company:
            packet = {'spec': spec.model_dump(mode='json'), 'records': list(records),
                'source_sections': frozen.reference_artifact['reference_packet'].get('source_sections', [])}
            actual = []
            for record in records:
                if (record['payload']['kind'] != 'EVIDENCE' or record['validation'] == 'REJECTED'
                        or record['payload']['company_id'] != frozen.company_id):
                    continue
                for index, loc in enumerate(record['payload']['locators']):
                    region = SourceRange(source_ref=record['ref'], locator_index=index,
                        document_id=loc['document_id'], document_sha256=loc['document_sha256'],
                        snapshot_id=loc['snapshot_id'], pdf_page=loc['pdf_page'], start=0, end=len(loc['text']))
                    actual.append(_cells(_slice(packet, region)))
            actual_by_company[frozen.company_id] = _union(actual)
        actual = actual_by_company[frozen.company_id]
        alternatives = []
        for index, group in enumerate(facet.alternatives):
            missing = [slices[r.model_dump_json()] for r in group
                       if not _covered(_cells(slices[r.model_dump_json()]), actual)]
            possible = [(s, _anchors(records, s)) for s in missing]
            alternatives.append((sum(not anchors for _, anchors in possible), len(missing), index, possible))
        if not alternatives:
            continue
        if frozen.execution.evidence_preparation == EVIDENCE_PREPARATION:
            candidates = [(row, _new_requests(snapshot, spec, frozen, item, facet, slices,
                row[2], row[3], attempted, attempted_windows)) for row in alternatives]
            _, chosen = min(candidates, key=lambda pair: (pair[0][0], pair[0][1], pair[0][2]))
            requests.extend(chosen)
            continue
        _, _, _, possible = min(alternatives, key=lambda row: row[:3])
        for source, anchors in possible:
            if anchors:
                if any(_request(snapshot, frozen, item, facet, source, anchor)[0].local_id in attempted
                       for anchor in anchors):
                    continue
                need, windows = _request(snapshot, frozen, item, facet, source, anchors[0])
                if need.local_id not in attempted:
                    requests.append((need, windows))
    return tuple({need.local_id: (need, windows) for need, windows in requests}.values())


def authorized_completion(snapshot, spec, records, need, windows):
    """Recheck exact frozen derivation even after a crash delivered the range.

    Coverage is intentionally not required to remain missing: reliable original
    read recovery must work after registration. The queue's original batch and
    signatures are still checked by MaterialExecutor before any new read.
    """
    records = _records(records)
    windows = tuple(ReadWindow.model_validate(w) for w in windows)
    for frozen, item, facet, slices in _facets(snapshot, spec):
        if frozen.company_id != need.company_id or item.item_id not in need.answer_item_ids:
            continue
        if frozen.execution.evidence_preparation == EVIDENCE_PREPARATION:
            if need.kind == 'TEXT_EVIDENCE' and not windows:
                years = {slices[r.model_dump_json()].fiscal_year for group in facet.alternatives for r in group}
                if any(_search_request(snapshot, spec, frozen, item, facet, year) == (need, windows) for year in years):
                    return True
            if need.kind != 'EXTEND_EXCERPT' or len(windows) != 1:
                continue
            window = windows[0]
            for alternative, group in enumerate(facet.alternatives):
                for region in group:
                    source = slices[region.model_dump_json()]
                    if source.origin.pdf_page != window.pdf_page:
                        continue
                    sources = _bounded_group(group, slices, source, window.line_start, window.line_end)
                    if sources and any(_range_request(snapshot, frozen, item, facet, alternative, sources,
                            anchor, window.line_start, window.line_end) == (need, windows)
                            for anchor in _anchors(records, source)):
                        return True
            continue
        for group in facet.alternatives:
            for region in group:
                source = slices[region.model_dump_json()]
                for anchor in _anchors(records, source):
                    expected = _request(snapshot, frozen, item, facet, source, anchor)
                    if expected == (need, windows):
                        return True
    return False
