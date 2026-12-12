"""Verified publication data for the reading page."""
from collections import defaultdict
from decimal import Decimal, InvalidOperation

from finresearch.contracts.leaf_analysis import UNVERIFIED_NODE_QUANTITY
from finresearch.interface import ResearchPipeline

from .archive import CALC_LABELS, display_calculation, read, run_directory, run_title, saved_state
from . import local_revenue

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


def publication_view(root, name):
    local = local_revenue.read_result(root, name)
    if local is not None:
        body, result = local
        return local_revenue.publication(name, body, result['fact'])
    directory = run_directory(root, name)
    if saved_state(directory)['status'] != 'PUBLISHED':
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

    known_calculations, citations = {}, []
    for entry in mapping['targets']:
        if 'target' in entry:  # Earlier sealed citation-map layout.
            target = entry['target']
            entry = {'number': entry['number'], 'kind': target['ref']['kind'],
                     'ref': target['ref'], 'regions': target.get('locators', ()), 'record': entry['record']}
        kind = entry['kind']
        citation = {'number': entry['number'], 'kind': kind, 'inputs': entry.get('input_citation_numbers', [])}
        if kind == 'STRUCTURED_FIELD':
            citation['statement'] = entry['statement']
        elif kind == 'CALCULATION':
            ref = entry['ref']['record_id']
            item = _calculation(ref, entry['record']['payload'], by_input, entry['number'])
            known_calculations[ref] = item
            citation['calculation'] = ref
        else:
            citation['regions'] = [{'document': r['document_id'], 'page': r['pdf_page'],
                                    'firstLine': r['line_start'], 'lastLine': r['line_end'],
                                    'text': r.get('raw_text', r.get('text', ''))}
                                   for r in entry.get('regions', ())]
            if kind == 'QUOTE':
                citation['quotation'] = entry.get('raw_quote', '')
        citations.append(citation)
    research = final.get('research') or {}
    questions = {item['item_id']: item['question']
                 for item in (research.get('spec') or {}).get('answer_items', ())}
    limitations = [{'title': questions.get(item['item_id'], item['item_id']),
                    'text': (item.get('model_evaluation') or {}).get('explanation') or item['status']}
                   for item in research.get('answer_items', ()) if item['status'] != 'ANSWERED']
    for root in final.get('limited_item_roots', ()):
        title = questions.get(root['item_id'], root['item_id'])
        limitation = {'title': title, 'text': root['detail']}
        if limitation not in limitations:
            limitations.append(limitation)
    isolated = final.get('isolated_writer_paragraphs', ())
    if isolated:
        labels = {'QUOTE_NOT_IN_FROZEN_CATALOG': '引用不在本任务已核范围内',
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
    return {'runId': name, 'runTitle': run_title(name), 'title': question.removeprefix('请核查').split('，并分别')[0].rstrip('。？'),
            'question': question, 'scope': {'companies': scope.get('companies', ()),
                    'years': scope.get('fiscal_years', ()), 'asOf': scope.get('as_of')},
            'status': '有限发布' if final.get('overall_status') == 'PARTIAL' else '已发布',
            'limitations': limitations, 'blocks': _reading_blocks(mapping), 'citations': citations,
            'calculations': list(known_calculations.values()), 'markdown': outputs['report.md']}
