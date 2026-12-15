"""Apply the registered question protocol to a validated, immutable planning tree."""
import re
from concurrent.futures import ThreadPoolExecutor

from finresearch.contracts.metrics import stable_sha256
from finresearch.contracts.retrieval import RetrievalQuery
from finresearch.retrieval.disclosure import (
    disclosure_lines, disclosure_queries, focus_query, product_windows, revenue_group, revenue_label, segment_cells,
)
from finresearch.storage.session_store import TransientReadError
from finresearch.workflow.orchestration.quality_planning import direction_only, item_question
from finresearch.workflow.orchestration.input_check_scope import static_input_scope


REVIEW_STATES = {'PARENT_TEMPLATE_REVIEW_REQUIRED', 'EVIDENCE_REQUIREMENTS_REQUIRED'}


def _direction_only(question, tree, company, item):
    ids = {b['evidence_id'] for b in tree['evidence_status'] if b['company_id'] == company
           and any(u['answer_item_id'] == item for u in b['uses'])}
    pair = [n for n in tree['proposal']['evidence_needs'] if n['id'] in ids and n['company_id'] == company]
    return direction_only(question, pair)


def _disclosure_group(tree, company, group):
    """Use the item-bound formulas, without assigning a topic's formulas to its siblings."""
    items = {row['item_id'] for row in group}
    covered, metrics, formulas = set(), set(), set()
    for binding in tree['evidence_status']:
        if binding['company_id'] != company or not binding['mandatory']:
            continue
        owners = items.intersection(use['answer_item_id'] for use in binding['uses'])
        kind = (binding.get('need') or {}).get('kind')
        if kind == 'TEXT_EVIDENCE':
            covered.update(owners)
        elif kind == 'METRIC':
            metrics.update(owners)
        elif kind == 'CALCULATION':
            formulas.update(owners)
        elif owners:
            return False
    # Metric-only comparisons still rely on the approved template for implicit formulas.
    return bool(covered) and metrics <= formulas and items <= covered | formulas


def _single_metric_companies(plan):
    """Use the single-value protocol only for companies with one independent lookup."""
    # A disclosure-only range preview can omit the full question and owner lists.
    # It cannot opt into the single-value shortcut without that binding.
    if not any(n.get('kind') == 'METRIC' for n in plan['evidence_needs']) or any(
            not item.get('company_ids') or not item.get('answer_mode') for item in plan['answer_items']):
        return set()
    result = set()
    for item in plan['answer_items']:
        owners = set(item['company_ids'])
        if item['answer_mode'] == 'BACKGROUND' or any(
                other is not item and owners.intersection(other['company_ids']) for other in plan['answer_items']):
            continue
        needs = [n for n in plan['evidence_needs'] if n['company_id'] in owners]
        if (len(needs) == len(owners) and {n['company_id'] for n in needs} == owners
                and all(n['kind'] == 'METRIC' and n['mandatory'] for n in needs)
                and len({(n['metric_id'], n['fiscal_year']) for n in needs}) == 1):
            result.update(owners)
    return result


def protocol_review(state, *, question=''):
    tree = state['planning_tree']
    if tree.get('blocking') or tree.get('material_review_scope'):
        return None
    plan = tree['proposal']
    needs, items = plan['evidence_needs'], plan['answer_items']
    evidence = {n['id']: n for n in needs}
    pending = [b for b in tree['evidence_status'] if b['mandatory'] and b['status'] == 'AWAITING_C2']
    # Review grants a search for the statement row. Only an exact rule found
    # in bind_protocol_ranges can authorize the actual amount.
    limited = set()
    for binding in pending:
        desc = evidence.get(binding.get('evidence_id'))
        if not desc or desc['kind'] != 'REPORTED_AMOUNT':
            return None
        limited.update((binding['company_id'], u['answer_item_id']) for u in binding['uses'])
    singles = _single_metric_companies(plan)
    by_parent = {parent['requirement_id']: parent['kind'] for parent in plan['answer_requirements']}
    profiles, declarations = {}, {}
    for item in items:
        parent = item['parent_requirement_id']
        for company in item['company_ids']:
            single = company in singles
            key = company, parent
            if state['status'] == 'PARENT_TEMPLATE_REVIEW_REQUIRED' and key not in profiles:
                group = [i for i in items if i['parent_requirement_id'] == parent and company in i['company_ids']]
                background = any(i['answer_mode'] == 'BACKGROUND' for i in group)
                direction = len(group) == 1 and _direction_only(
                    item_question(question, item, single=len(items) == 1), tree, company, item['item_id'])
                disclosure = (any((company, row['item_id']) in limited for row in group)
                              or _disclosure_group(tree, company, group))
                template = ('SINGLE_VALUE' if single else 'DISCLOSURE_CONTEXT'
                            if background or direction or disclosure else by_parent[parent])
                if template not in {'SINGLE_VALUE', 'DISCLOSURE_CONTEXT', 'FULL_COMPARISON', 'REVENUE_CHANGE',
                                    'CASH_MATCHING', 'RECEIVABLE_RELATION'}:
                    return None
                profiles[key] = dict(company_id=company, requirement_id=parent, template=template,
                    authority='PROTOCOL', confirmed=True, spec_sha256=state['candidate_spec_sha256'],
                    review_basis_sha256=stable_sha256(['workbench-protocol-v1', state['expected_state_sha256'], key, template]),
                    explanation='按已校验的问题树和登记协议匹配问项，保留原始证据约束及缺项。')
            slots = {b['need']['calculation_slot'] for b in tree['evidence_status']
                     if b['company_id'] == company and b['mandatory'] and b.get('need')
                     and b['need']['kind'] == 'CALCULATION'
                     and any(u['answer_item_id'] == item['item_id'] for u in b['uses'])}
            declarations.setdefault(company, []).append(dict(company_id=company, item_id=item['item_id'],
                requirement_id='protocol-' + stable_sha256([company, item['item_id']])[:20],
                authority='PROTOCOL', confirmed=True, facets=[], required_calculation_slots=sorted(slots),
                assertion_ceiling=('仅采纳已核原文。未登记金额不得列值、推算或比较。' if (company, item['item_id']) in limited else
                                   '仅核对指定年度合并报表该项金额及出处，不延伸解释变动原因。' if single else
                                   '仅限本问项核验通过的指标、计算及原文。缺少依据时标出受限结论，不推断原因。')))
    return list(profiles.values()), declarations


def _annual_documents(sources, company, year, cutoff):
    corpus = getattr(sources, 'corpus', None)
    return [key for key, doc in getattr(corpus, 'documents', {}).items() if doc.ts_code == company
            and doc.reporting_period == str(year) and doc.document_type == 'ANNUAL_REPORT_FULL'
            and doc.published_on and str(doc.published_on) <= str(cutoff)[:10]]


def _disclosure_window(sources, need, cutoff, retriever):
    if focus_query(need['query']) == '营业收入构成':
        docs = _annual_documents(sources, need['company_id'], need['fiscal_year'], cutoff)
        if len(docs) == 1 and (regions := product_windows(sources.by_page, docs[0])):
            return regions
    for terms in disclosure_queries(need['query']):
        if window := _ranked_window(sources, need, terms, cutoff, retriever):
            return window


def _ranked_window(sources, need, terms, cutoff, retriever):
    query = RetrievalQuery(question=terms, company_id=need['company_id'],
        reporting_year=need['fiscal_year'], as_of_date=cutoff,
        corpus_snapshot_id=sources.inputs.snapshot_id, top_k=sources.inputs.configs['ranking']['top_k'])
    best, window = 0, None
    for hit in retriever.retrieve(query, 'bm25').hits:
        chunk = hit.chunk
        page = sources.by_page.get((chunk.document_id, chunk.pdf_page))
        if page is None:
            continue
        span = disclosure_lines(need['query'], page.normalized_text, chunk.line_start, chunk.line_end)
        if span and span[0] > best:
            best, first, last = span
            window = dict(document_id=chunk.document_id, pdf_page=chunk.pdf_page, line_start=first, line_end=last)
    return window


def _product_rules(sources, window, item, years, reporting_year):
    if isinstance(window, list):
        parts = ['\n'.join(sources.by_page[w['document_id'], w['pdf_page']].normalized_text.splitlines()[
            w['line_start']-1:w['line_end']]) for w in window]
        if not (parsed := segment_cells(parts, reporting_year)):
            return []
        unit, cells = parsed
        return [dict(rule_id='product-' + stable_sha256([item, window, label, year])[:24],
                     semantic_id='product-' + stable_sha256(label)[:20], label=revenue_label(label),
                     confirmed=True, authority='PROTOCOL', review_basis_sha256=stable_sha256([window, parts]),
                     syntax='SEGMENT_REVENUE_CNY_1', alternative_index=0, region_indexes=list(range(len(parts))),
                     row_label=label, column_labels=[f'{year}年度'], value_column=0,
                     source_unit=unit, currency='CNY', fiscal_year=year, mandatory=True)
                for label, year in cells if year in years]
    page = sources.by_page[window['document_id'], window['pdf_page']]
    text = '\n'.join(page.normalized_text.splitlines()[window['line_start']-1:window['line_end']])
    table = revenue_group(text)
    if not table:
        return []
    return [dict(rule_id='product-' + stable_sha256([item, window, label, year])[:24],
                 semantic_id='product-' + stable_sha256(label)[:20], label=revenue_label(label),
                 confirmed=True, authority='PROTOCOL', review_basis_sha256=stable_sha256([window, text]),
                 syntax='PRODUCT_REVENUE_CNY_1', alternative_index=0, region_indexes=[0],
                 row_label=label, column_labels=[f'{y}年' for y in table.years], value_column=column,
                 source_unit=table.unit, currency='CNY', fiscal_year=year, mandatory=True)
            for label in table.rows for column, year in enumerate(table.years) if year in years]


def _income_range(sources, source, cutoff):
    from finresearch.workflow.evidence.context_derived_amounts import income_row
    from finresearch.workflow.orchestration.planning_tree import _STATEMENT_HEADING

    table = source.get('table_target') or {}
    if (table.get('statement') != 'INCOME_STATEMENT' or source['unit'] != 'CNY_YUAN'
            or source['statement_scope'] != 'CONSOLIDATED'):
        return
    label = table['row_label']
    year = source['source_target']['reporting_year']
    years = [year, year - 1]
    docs = _annual_documents(sources, source['company_id'], year, cutoff)
    if len(docs) != 1 or source['fiscal_year'] not in years:
        return
    document, = docs
    columns = [f'{y}年度' for y in years]
    header, candidates = None, []
    for (doc, page), record in sorted(sources.by_page.items()):
        if doc != document:
            continue
        lines = record.normalized_text.splitlines()
        for i, line in enumerate(lines):
            heading = _STATEMENT_HEADING.fullmatch(line.strip())
            if heading:
                header = None
                if heading[1] != '合并利润表':
                    continue
                for j in range(i+1, min(i+7, len(lines))):
                    if not re.fullmatch(r'项目\s+(?:附注\s+)?' + r'\s+'.join(columns), lines[j]):
                        continue
                    if [s for s in lines[i:j] if s.startswith('单位')] in (['单位:元'], ['单位:元 币种:人民币']):
                        header = dict(document_id=doc, pdf_page=page, line_start=i+1, line_end=j+1)
            if not header or '净利润' not in line or page > header['pdf_page'] + 1:
                continue
            match = income_row('\n'.join(lines[i:i+2]), label)
            if match and match.start() == 0:
                row = dict(document_id=doc, pdf_page=page, line_start=i+1, line_end=i+1+match[0].count('\n'))
                candidates.append([header, row])
    if len(candidates) != 1:
        return
    windows, = candidates
    rule = dict(rule_id='income-' + stable_sha256([source['id'], windows])[:24],
                semantic_id='income-' + stable_sha256(label)[:20], label=label, row_label=label,
                confirmed=True, authority='PROTOCOL', review_basis_sha256=stable_sha256([source, windows]),
                syntax='INCOME_CNY_1', alternative_index=0, region_indexes=[0, 1],
                column_labels=columns, value_column=years.index(source['fiscal_year']),
                source_unit='元', currency='CNY', fiscal_year=source['fiscal_year'], mandatory=True)
    return windows, rule


def bind_protocol_ranges(sources, tree, declarations, *, question=''):
    """Freeze candidate lines, never a claim. Acquisition rechecks the same page and exact text."""
    plan = tree['proposal']
    descriptors = {e['id']: e for e in plan['evidence_needs']}
    questions = {i['item_id']: item_question(question, i, single=len(plan['answer_items']) == 1)
                 for i in plan['answer_items'] if 'item_id' in i}
    singles = _single_metric_companies(plan)
    def query_key(need):
        return need['company_id'], need['fiscal_year'], need['query']

    def table_scope(binding, source):
        owners = frozenset((u['answer_item_id'], u.get('leaf_id')) for u in binding['uses'])
        return binding['company_id'], source['source_target']['reporting_year'], owners

    # Resolve the statement once per amount, independent of planning order.
    # A table excerpt can reuse its own leaf's rows, never its amount permissions.
    amounts, tables = {}, {}
    for binding in tree['evidence_status']:
        company = binding['company_id']
        if not binding.get('need') or not binding['mandatory'] or company in singles or company not in declarations:
            continue
        source = descriptors[binding['evidence_id']]
        if source.get('kind') != 'REPORTED_AMOUNT':
            continue
        if found := _income_range(sources, source, plan['scope']['as_of']):
            amounts[source['id']] = found
            rows = tables.setdefault(table_scope(binding, source), [])
            for region in found[0]:
                if region not in rows:
                    rows.append(region)

    queries, excerpts = {}, {}
    for binding in tree['evidence_status']:
        need = binding.get('need')
        if (need and need['kind'] == 'TEXT_EVIDENCE' and binding['mandatory']
                and binding['company_id'] in declarations
                and descriptors[binding['evidence_id']].get('kind') != 'REPORTED_AMOUNT'
                and descriptors[binding['evidence_id']]['source_target']['kind'] in ('FILING_SECTION', 'FILING_TABLE')):
            source = descriptors[binding['evidence_id']]
            query = need['query']
            if (tables and source['source_target']['kind'] == 'FILING_TABLE'
                    and '合并利润表' in query and '净利润' in query and ('单位' in query or '表头' in query)
                    and (rows := tables.get(table_scope(binding, source)))):
                excerpts[source['id']] = sorted(rows, key=lambda r: (r['pdf_page'], r['line_start']))
            else:
                queries[query_key(need)] = need

    retriever = sources.retriever if queries else None

    def locate(need):
        try:
            return _disclosure_window(sources, need, plan['scope']['as_of'], retriever)
        except (OSError, TransientReadError):
            # This optional preselection grants no evidence. The normal read
            # still records the result under the original need and budget.
            return None

    if len(queries) > 1:
        # Prepare the verified corpus once. Workers return candidates only, in plan order.
        with ThreadPoolExecutor(max_workers=min(len(queries), 4)) as pool:
            windows = dict(zip(queries, pool.map(locate, queries.values())))
    else:
        windows = {key: locate(need) for key, need in queries.items()}

    for binding in tree['evidence_status']:
        need = binding.get('need')
        company = binding['company_id']
        if not need or company in singles or company not in declarations or not binding['mandatory']:
            continue
        source = descriptors[binding['evidence_id']]
        location = binding.get('metric_location')
        if source.get('kind') == 'REPORTED_AMOUNT':
            found = amounts.get(source['id'])
            if found:
                regions, rule = found
                owners = {u['answer_item_id'] for u in binding['uses']}
                for row in declarations[company]:
                    item = row['item_id']
                    if item not in owners:
                        continue
                    facet_id = 'income-' + stable_sha256([company, item, regions])[:20]
                    facet = next((f for f in row['facets'] if f['facet_id'] == facet_id), None)
                    if facet is None:
                        facet = dict(facet_id=facet_id, scope_kind='TABLE_CONTEXT', boundary_authority='PROTOCOL',
                                     description=source['purpose'], mandatory=True, alternatives=[regions],
                                     amount_rules=[], planning_bindings=[])
                        row['facets'].append(facet)
                    local = (rule if len(owners) == 1 else
                             dict(rule, rule_id='income-' + stable_sha256([rule['rule_id'], item])[:24]))
                    facet['amount_rules'].append(local)
                    facet['planning_bindings'].append(dict(evidence_id=source['id'], alternative_index=0,
                                                           amount_rule_id=local['rule_id']))
            continue
        if need['kind'] == 'TEXT_EVIDENCE' and source['source_target']['kind'] in ('FILING_SECTION', 'FILING_TABLE'):
            window = excerpts.get(source['id']) or windows.get(query_key(need))
            if not window:
                continue
            kind = 'FACT'
        elif need['kind'] == 'METRIC' and location:
            page = sources.by_page.get((location['document_id'], location['pdf_page']))
            if not page:
                continue
            lines = page.normalized_text.splitlines()
            start = [i for i, line in enumerate(lines, 1) if line.startswith(location['row_prefix'])]
            if len(start) != 1 or start[0] + location['row_line_count'] - 1 > len(lines):
                continue
            kind = 'TABLE_CONTEXT'
            window = dict(document_id=location['document_id'], pdf_page=location['pdf_page'],
                          line_start=start[0], line_end=start[0] + location['row_line_count'] - 1)
        else:
            continue
        for row in declarations[company]:
            if not any(u['answer_item_id'] == row['item_id'] for u in binding['uses']):
                continue
            facet = dict(facet_id='range-' + stable_sha256([company, row['item_id'], window])[:20],
                         scope_kind=kind, boundary_authority='PROTOCOL', description=source['purpose'],
                         mandatory=True, alternatives=[window if isinstance(window, list) else [window]])
            prior = next((f for f in row['facets'] if f['facet_id'] == facet['facet_id']), None)
            if prior is None:
                row['facets'].append(facet)
            if kind == 'FACT':
                target = prior or facet
                target.setdefault('planning_bindings', []).append(dict(evidence_id=source['id'], alternative_index=0))
                if (source['source_target']['kind'] == 'FILING_TABLE' and '分产品' in need['query']
                        and focus_query(need['query']) == '营业收入构成'):
                    years = plan['scope']['fiscal_years']
                    clause = questions.get(row['item_id'], question)
                    explicit = {int(y) for y in re.findall(r'(?<!\d)(20\d{2})(?!\d)', clause)}
                    if len(explicit) == 1 and not re.search(r'同比|两年|2年|上年|比较|增长|变化|对比', clause):
                        years = explicit.intersection(years)
                    rules = _product_rules(sources, window, row['item_id'], years, need['fiscal_year'])
                    if rules:
                        target['amount_rules'] = rules
                        row['assertion_ceiling'] = '只按已核对的分产品表列示来源年度和各列金额，不分摊或推算单个产品。'


@static_input_scope()
def advance_review(pipeline):
    """No model IO. Both gates still pass through the engine's original validators."""
    state = pipeline.status()
    if state['status'] not in REVIEW_STATES:
        return
    review = protocol_review(state, question=pipeline.config['request']['question'])
    if review is None:
        return
    profiles, declarations = review
    if profiles:
        pipeline.review_templates(profiles, expected_state_sha256=state['expected_state_sha256'])
        state = pipeline.status()
    if state['status'] == 'EVIDENCE_REQUIREMENTS_REQUIRED':
        if pipeline.public_filings is not None:
            pipeline.public_filings.prepare_disclosures(fetch=True)
        bind_protocol_ranges(pipeline.sources, state['planning_tree'], declarations,
                             question=pipeline.config['request']['question'])
        for company in state['companies']:
            pipeline.register_requirements(company, declarations[company])
        pipeline.advance()
