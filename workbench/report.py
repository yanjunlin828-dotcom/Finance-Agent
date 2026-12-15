"""Verified publication data for the reading page."""
from collections import defaultdict
from decimal import Decimal, InvalidOperation

from finresearch.contracts.leaf_analysis import UNVERIFIED_NODE_QUANTITY
from finresearch.interface import ResearchPipeline

from .archive import CALC_LABELS, display_calculation, read, run_directory, run_title, saved_state
from . import local_revenue, local_results
from .research_nodes import node_board
from .sources import citation_links

METRIC_LABELS = {'operating_cash_flow_net': '经营现金流净额', 'revenue': '营业收入'}
UNIT_LABELS = {'CNY_YUAN': '元'}
FORMULA_TITLES = {'period_difference_v1': '两期差额', 'period_growth_v1': '同比增速', 'flow_to_flow_ratio_v1': '流量比率',
                  'stock_to_flow_ratio_v1': '存量与流量比率', 'growth_gap_pp_v1': '增速差'}


def _canonical_number(value):
    try:
        n = Decimal(str(value))
        return format(n, ',.2f') if n.is_finite() else str(value)
    except (InvalidOperation, ValueError):
        return str(value)


def _calculation(ref, payload, by_input, citation):
    calc = payload['calculation']
    slot = payload['slot']
    metric = {'ref': ref, 'slot': slot, 'title': CALC_LABELS.get(slot, slot),
              'display': display_calculation(calc), 'value': calc['value'], 'unit': calc['output_unit'],
              'status': calc['status'], 'period': calc['comparison_period'], 'expression': calc['expression'],
              'formula': calc['formula_id'], 'formulaTitle': FORMULA_TITLES.get(calc['formula_id'], '登记公式'),
              'reasons': calc['errors'], 'citation': citation, 'inputs': []}
    for identity in calc['input_ids']:
        candidate = by_input.get(identity, {})
        if obs := candidate.get('observation'):
            value = obs['standard_value']
            unit = UNIT_LABELS.get(obs['standard_unit'], obs['standard_unit'])
            metric['inputs'].append({
                'label': METRIC_LABELS.get(obs['metric_id'], obs['metric_id']),
                'period': obs['fiscal_year'], 'display': _canonical_number(value) + ' ' + unit
                if value is not None else obs['value_status'],
            })
        elif other := candidate.get('calculation'):
            metric['inputs'].append({
                'label': CALC_LABELS.get(candidate['slot'], candidate['slot']),
                'period': other['comparison_period'], 'display': display_calculation(other),
            })
        else:
            metric['inputs'].append({'label': '登记输入', 'display': '未取得数值'})
    return metric


def _reading_blocks(mapping):
    spans = defaultdict(list)
    for span in mapping.get('spans', ()):
        spans[span['paragraph_id']].append(span)
    return [{'id': p['paragraph_id'], 'title': p['heading'], 'text': p['text'],
             'spans': sorted(spans[p['paragraph_id']], key=lambda span: span.get('display_start', 0))}
            for p in mapping.get('paragraphs', ()) if 'text' in p and 'heading' in p]


def _reading_title(question):
    title = question.removeprefix('请核查').split('，并分别')[0].strip()
    if len(title) > 72:
        end = max(title.rfind(mark, 0, 72) for mark in '？?')
        if end > 0:
            return title[:end + 1]
    return title.rstrip('。？')


def _reading_limit(item):
    if item['status'] == 'MATERIAL_UNAVAILABLE':
        return item['company_id'] + ' 缺少本问所需资料，暂时无法判断。'
    evaluation = item.get('model_evaluation') or {}
    limits = [q for q in evaluation.get('limitation_requirements', ()) if q.get('detail')]
    missing = [q['detail'] for q in limits if q.get('reason_code') == 'MISSING_EVIDENCE']
    if missing:
        return ' '.join(dict.fromkeys(missing))
    # The parent states the final scope before inheriting local child caveats.
    return limits[0]['detail'] if limits else evaluation.get('explanation') or item['status']


def publication_view(root, name):
    if name.startswith('research-'):
        from .adaptive.engine import display_title, folder, read_json
        directory = folder(root,name)
        report = directory/'reading-v2.json' if (directory/'reading-v2.json').is_file() else directory/'report.json'
        if report.is_file():
            article = read_json(report)
            if article.get('question') and article['question'] == article.get('title'):
                article['displayTitle'] = display_title(directory, article['question'])
            return article
    local = local_results.read_result(root, name)
    if local is not None:
        body, result = local
        if result['kind'] == local_results.SERIES:
            return result['fact']
        return local_revenue.publication(name, body, result['fact'])
    directory = run_directory(root, name)
    state = saved_state(directory)
    from .limited_report import article_result, limited_report
    if state['status'] != 'PUBLISHED':
        if report := limited_report(name, state, question=read(directory / 'pipeline.json')['request']['question']):
            return report
        raise FileNotFoundError('REPORT_NOT_PUBLISHED')
    sealed = ResearchPipeline.read_archive(root, directory)['publication']
    outputs = sealed['outputs']
    final = outputs['final_state.json']
    mapping = outputs['citation_map.json']
    scope = final.get('research', {}).get('spec', {}).get('scope', {})
    question = read(directory / 'pipeline.json')['request']['question']
    writer_packet = outputs['context.json'].get('writer_packet', {})
    records = writer_packet.get('effective_records', ())
    by_input = {}
    for record in records:
        payload = record['payload']
        if observation := payload.get('observation'):
            by_input[observation['observation_id']] = payload
        elif calc := payload.get('calculation'):
            by_input[calc['calculation_id']] = payload

    board = node_board(directory, state, {}) or {}
    plan = state.get('planning_tree') or {}
    lookup = citation_links(plan, records, board.get('versions', ()))
    titles = {(d['document_id'], d.get('document_sha256')): d.get('title')
              for d in (plan.get('source_catalog') or {}).get('documents', ())}
    if plan.get('public_filing_retrieval'):
        from finresearch.workflow.orchestration.unified_inputs import REMOTE_REGISTRY
        catalog = root / REMOTE_REGISTRY
        if catalog.is_file():
            for row in read(catalog)['reviewed_remote']:
                doc = row['manifest']
                titles.setdefault((doc['document_id'], doc['sha256']), doc['title'])
    known_calculations, citations = {}, []
    for entry in mapping['targets']:
        if 'target' in entry:  # Earlier sealed citation-map layout.
            target = entry['target']
            entry = {'number': entry['number'], 'kind': target['ref']['kind'],
                     'ref': target['ref'], 'regions': target.get('locators', ()), 'record': entry['record']}
        kind = entry['kind']
        citation = {'number': entry['number'], 'kind': kind, 'inputs': entry.get('input_citation_numbers', [])}
        if nodes := lookup(entry):
            citation['nodes'] = nodes
        if kind == 'STRUCTURED_FIELD':
            citation['statement'] = entry['statement']
        elif kind == 'CALCULATION':
            ref = entry['ref']['record_id']
            item = _calculation(ref, entry['record']['payload'], by_input, entry['number'])
            known_calculations[ref] = item
            citation['calculation'] = ref
        else:
            citation['regions'] = [{'document': r['document_id'], 'page': r['pdf_page'],
                                    'title': titles.get((r['document_id'], r.get('document_sha256'))),
                                    'documentSha256': r.get('document_sha256'),
                                    'firstLine': r['line_start'], 'lastLine': r['line_end'],
                                    'text': r.get('raw_text', r.get('text', ''))}
                                   for r in entry.get('regions', ())]
            if kind == 'QUOTE':
                citation['quotation'] = entry.get('raw_quote', '')
        citations.append(citation)
    research = final.get('research') or {}
    questions = {item['item_id']: item['question']
                 for item in (research.get('spec') or {}).get('answer_items', ())}
    samples = research.get('stop_detail', {}).get('sample_coverage', ())
    missing = {(s['item_id'], c) for s in samples for c in s['without_evidence']}
    limitations = [{'title': questions[s['item_id']], 'text': s['detail']} for s in samples]
    limitations.extend({'title': questions.get(item['item_id'], item['item_id']),
                    'text': _reading_limit(item)}
                   for item in research.get('answer_items', ()) if item['status'] != 'ANSWERED'
                   and not (item['status'] == 'MATERIAL_UNAVAILABLE' and (item['item_id'], item['company_id']) in missing))
    for root in final.get('limited_item_roots', ()):
        title = questions.get(root['item_id'], root['item_id'])
        limitation = {'title': title, 'text': root['detail']}
        if limitation not in limitations:
            limitations.append(limitation)
    isolated = final.get('isolated_writer_paragraphs', ())
    if isolated:
        labels = {'QUOTE_NOT_IN_FROZEN_CATALOG': '引用不在本任务已核范围内',
                  'REFERENCE_NOT_IN_FROZEN_CATALOG': '引用不在本任务已核范围内',
                  'INSUFFICIENT_COMPANY_COVERAGE': '缺少可比公司的证据',
                  'UNSUPPORTED_FINANCIAL_ASSERTION': '存在未核实的财务表述'}
        reasons = '、'.join(sorted({labels[row['reason']] for row in isolated}))
        limitations.append({'title': '原稿片段未刊出',
                            'text': f'{len(isolated)} 个自然段因{reasons}未收入正文。其余正文已重新通过完整校验。'})
    for item in research.get('answer_items', ()):
        qualifiers = (item.get('model_evaluation') or {}).get('limitation_requirements', ())
        if any(q.get('detail') == UNVERIFIED_NODE_QUANTITY for q in qualifiers):
            limitations.append({'title': questions.get(item['item_id'], item['item_id']), 'text': UNVERIFIED_NODE_QUANTITY})
    table_limits = writer_packet.get('context_policy', {}).get('table_context_limits', ())
    for item_id in dict.fromkeys(row['item_id'] for row in table_limits):
        limitations.append({'title': questions.get(item_id, item_id),
                            'text': '表格已核对到所引数值。整段表文未被此问采用，引用范围仍待复核。'})
    kind, label = article_result(outputs)
    return {'runId': name, 'runTitle': run_title(name), 'title': _reading_title(question),
            'question': question, 'subject': next(iter(questions.values())) if len(questions) == 1 else None,
            'scope': {'companies': scope.get('companies', ()),
                    'years': scope.get('fiscal_years', ()), 'asOf': scope.get('as_of')},
            'status': label, 'resultKind': kind, 'sourceOnly': False,
            'limitations': limitations, 'blocks': _reading_blocks(mapping), 'citations': citations,
            'calculations': list(known_calculations.values()), 'markdown': outputs['report.md']}
