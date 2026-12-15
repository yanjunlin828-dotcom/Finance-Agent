"""A reading view of verified sources when the author could not finish.

The immutable run keeps its original outcome. No rejected answer or unverified
draft contributes text to this view.
"""
from collections import defaultdict
from decimal import Decimal

from finresearch.contracts.metrics import stable_sha256


REASONS = {
    'MODEL_OUTPUT_INVALID': '部分分析或成稿未通过核验',
    'NODE_COMPANY_COMMIT_REQUIRED': '公司汇总尚未通过核验',
    'NODE_GAP_UNRESOLVED': '补查后仍有问题无法确认',
    'RESOURCE_STOPPED': '本次研究已达到资源上限',
    'CONTEXT_INSUFFICIENT': '现有证据不足以完成全部分析',
    'REQUIRED_PUBLIC_FILING_UNAVAILABLE': '部分必需的公开资料未取得',
    'AUTHOR_BLOCKED': '成稿所需的证据不完整',
    'AUTHOR_HANDOFF_INCOMPLETE': '部分材料未满足成稿要求',
    'RESEARCH_PENDING': '部分判断未通过成稿前核验',
}
METRICS = {'revenue': '营业收入', 'operating_cash_flow_net': '经营活动现金流量净额',
           'accounts_receivable': '应收账款'}


def article_result(outputs):
    """Classify the sealed result, never a draft or a successful source read."""
    final = outputs['final_state.json']
    limited = (final.get('overall_status') == 'PARTIAL' or final.get('limited_item_roots')
               or final.get('isolated_writer_paragraphs'))
    return ('PARTIAL_PUBLISHED', '有限文章') if limited else ('PUBLISHED', '完整文章')


def _read(row):
    expected = row.get('expected_source')
    hits = [r for r in row['actual_reads'] if r['status'] == 'FOUND' and r.get('refs')]
    if not expected or len(hits) != 1:
        return
    receipt, = hits
    proof = receipt.get('source_verification') or {}
    if proof.get('source_sha256') != stable_sha256(expected):
        return
    ids = {r['record_id'] for r in receipt['refs']}
    need = row['need']
    if proof.get('kind') == 'STATEMENT_FIELD' and expected.get('statement'):
        if (proof['provider'] == 'EASTMONEY' and proof['statement_scope'] == 'CONSOLIDATED'
                and proof['metric_id'] == 'revenue' and proof['unit'] == 'CNY_YUAN'
                and any(r['kind'] == 'OBSERVATION' for r in receipt['refs'])
                and all(proof[k] == need[k] for k in ('company_id','fiscal_year','metric_id'))):
            return proof, Decimal(proof['value'])
        return
    if proof.get('kind') == 'MAPPED_METRIC' and proof['observation_id'] in ids:
        loc, area = proof['location'], proof['row']
        selected = expected.get('metric')
        if expected.get('statement') and expected.get('fallback_metric'):
            selected = expected['fallback_metric']
            if (proof.get('selected_source_sha256') != stable_sha256(dict(metric=selected, excerpt=None))
                    or any(expected['statement'].get(k) != need[k] for k in ('company_id', 'fiscal_year'))):
                return
        if (loc != selected or loc['statement_scope'] != 'CONSOLIDATED'
                or loc['unit'] != proof['unit'] or proof['unit'] != 'CNY_YUAN'
                or loc['metric_id'] not in METRICS or any(loc[k] != need[k] for k in ('company_id','fiscal_year','metric_id'))):
            return
        value = Decimal(proof['value'])
        if not value.is_finite():
            return
    elif proof.get('kind') == 'REVIEWED_EXCERPT' and proof['excerpt_id'] in ids:
        loc, area = expected['excerpt'], proof['locator']
        if (loc['company_id'] != need['company_id'] or loc['document_sha256'] != area['document_sha256']
                or loc['reporting_year'] != need['fiscal_year'] or not area.get('text')):
            return
        value = None
    else:
        return
    if all(loc[k] == area[k] for k in ('document_id','pdf_page')):
        return area, value


def limited_report(name, state, *, question=None):
    if state['status'] == 'RESEARCH_PENDING' and not (state.get('research') or {}).get('writer_blockers'):
        return
    reason = REASONS.get(state['status'])
    tree = state.get('planning_tree') or {}
    plan = tree.get('proposal')
    if not reason or not plan or state.get('pending') or tree.get('blocking'):
        return
    if (state.get('validation') or {}).get('accepted') is False:
        reason = '写作稿未通过核验，未采用草稿内容'
    scope = plan['scope']
    descriptors = {n['id']: n for n in plan['evidence_needs']}
    titles = {doc['document_id']: doc['title'] for doc in tree.get('source_catalog', {}).get('documents', ())}
    blocks, citations, limits = [], [], []
    seen, failures, growth, details = {}, {}, {}, {}
    series, excerpts, verified = defaultdict(dict), defaultdict(list), set()

    def add(title, text, numbers):
        blocks.append(dict(id=f'fact-{len(blocks)+1}', title=title, text=text,
            spans=[dict(display_start=0, display_end=len(text), citation_numbers=numbers)]))

    for row in tree.get('reviewed_execution', ()):
        company, key = row['need']['company_id'], row['trace'].get('evidence_id')
        descriptor = descriptors.get(key)
        if not descriptor or descriptor['company_id'] != company or company not in scope['companies']:
            continue
        if descriptor.get('formula_id') == 'period_growth_v1':
            for read in row['actual_reads']:
                if (read['status'] == 'FOUND' and any(r['kind'] == 'CALCULATION' for r in read['refs'])
                        and len(read['calculated_values']) == 1 and read['calculated_values'][0]['unit'] == 'RATIO'):
                    growth[company, tuple(descriptor['input_ids'])] = key, Decimal(read['calculated_values'][0]['value'])
        hit = _read(row)
        if not hit:
            if detail := (row.get('outcome') or {}).get('detail'):
                details[key] = detail
            for read in row['actual_reads']:
                if read.get('status') != 'FOUND':
                    failures[key] = read.get('failure_type') or read['status']
            continue
        area, value = hit
        year = row['need']['fiscal_year']
        if value is not None and (year not in scope['fiscal_years'] or year != descriptor.get('fiscal_year')
                or descriptor.get('metric_id') != row['need']['metric_id']):
            continue
        digest = stable_sha256(area)
        if digest not in seen:
            number = seen[digest] = len(citations) + 1
            if area.get('kind') == 'STATEMENT_FIELD':
                citations.append(dict(number=number, kind='STATEMENT_FIELD', statement=area, inputs=[]))
            else:
                region = dict(document=area['document_id'], title=titles.get(area['document_id']),
                              page=area['pdf_page'], documentSha256=area['document_sha256'],
                              firstLine=area['line_start'], lastLine=area['line_end'], text=area['text'])
                citations.append(dict(number=number, kind='EVIDENCE', regions=[region], inputs=[]))
        number = seen[digest]
        if value is not None:
            series[company, descriptor['metric_id']][year] = value, number, key
            verified.add(key)
        else:
            excerpts[company, key].append((area['text'], number))

    for (company, metric), values in series.items():
        label = METRICS[metric]
        numbers = [values[y][1] for y in sorted(values)]
        text = '，'.join(f'{y} 年为 {values[y][0]:,.2f} 元' for y in sorted(values)) + '。'
        if len(values) == 2:
            base, year = sorted(values)
            first, last = values[base][0], values[year][0]
            direction = '两期持平。' if first == last else ('较前期增加。' if last > first else '较前期减少。')
            text += '该项由负转正。' if first < 0 < last else direction
            receipt = growth.get((company, (values[year][2], values[base][2])))
            if receipt and year == base + 1 and first > 0 and receipt[1] == (last - first) / first:
                text += f'同比变动为 {receipt[1]:.2%}。'
                verified.add(receipt[0])
        add(f'{company} · 合并{label}', text, list(dict.fromkeys(numbers)))
    for (company, key), rows in excerpts.items():
        source = descriptors[key]
        if source['kind'] == 'REPORTED_AMOUNT':
            label = source['table_target']['row_label']
            refs = [i for _, i in rows]
            if any(b['spans'][0]['citation_numbers'] == refs for b in blocks):
                continue
            add(company + ' · ' + label, '已定位到表头和金额行。尚未完成金额核对，不据此判断增减。', refs)
            continue
        if source['kind'] != 'TEXT_EVIDENCE':
            continue
        if source['source_target']['kind'] == 'FILING_TABLE':
            text = '已定位到年报表格，可在出处中核对原表。各行金额与列的对应关系仍需确认。'
        else:
            lines = rows[0][0].splitlines()
            first = 1 if len(lines) > 1 and len(lines[0]) <= 14 else 0
            text, complete, _ = ''.join(lines[first:]).partition('。')
            if not complete or not text or len(text) > 360:
                text = '已找到相关披露，可打开出处查阅原文。'
            else:
                text = '年报原文写道，“' + text + '”。'
                verified.add(key)
        topic = '年报表格' if source['source_target']['kind'] == 'FILING_TABLE' else '年报原文'
        add(company + ' · ' + topic, text, [n for _, n in rows])
    empty = not blocks
    # A broken proof is not a failed search. Do not manufacture a notice from it.
    if empty and not (failures or tree.get('public_filing_retrieval')
                      or state['status'] in {'CONTEXT_INSUFFICIENT', 'REQUIRED_PUBLIC_FILING_UNAVAILABLE'}):
        return
    for n in descriptors.values():
        if n['mandatory'] and n['id'] not in verified:
            target = n.get('source_target') or {}
            label = METRICS.get(n.get('metric_id')) or target.get('query') or n['purpose']
            year = n.get('fiscal_year') or target.get('reporting_year') or ''
            title = f"{n['company_id']} · {year} {label}".strip(' ·')
            why = {'TRANSIENT_FAILURE':'本次检索暂时失败。', 'NO_HIT':'在指定资料中没有命中。',
                   'AMBIGUOUS':'有多个可能的出处，尚未确定唯一来源。', 'NEGATIVE_BASE':'上期为负数，不列同比增速。',
                   'ZERO_BASE':'上期为零，不能计算同比增速。', 'ZERO_DENOMINATOR':'分母为零，无法计算。',
                   'INCOMPARABLE':'两项数据口径不同，无法比较。'}.get(failures.get(n['id']), '此项未形成可单独引用的结论。')
            limits.append(dict(title=title, text=details.get(n['id'], why)))
    question = question or plan['goal']
    kind, label = ('NO_MATERIAL', '未取得可用资料') if empty else ('SOURCES_ONLY', '资料整理')
    intro = reason + '，未形成正式文章。' + ('下方列出未能核实的项目。' if empty else '以下仅列出可回查的资料。')
    blocks.insert(0, dict(id='scope', title=label, text=intro, spans=[]))
    body = ['## ' + b['title'] + '\n\n' + b['text'] + ''.join(f'[{i}]' for s in b['spans']
            for i in s['citation_numbers']) for b in blocks]
    if limits:
        body.append('## 仍待核实\n\n' + '\n'.join('- ' + x['title'] + ' ' + x['text'] for x in limits))
    for c in citations:
        if field := c.get('statement'):
            body.append(f'[{c["number"]}] 东方财富 · {field["fiscal_year"]} 年合并利润表 · OPERATE_INCOME')
        else:
            r = c['regions'][0]
            body.append(f'[{c["number"]}] {r["document"]} · PDF 第 {r["page"]} 页')
    title = question.split('。', 1)[0].split('；', 1)[0].rstrip('？')
    if len(title) > 64:
        title = '、'.join(scope['companies']) + ' ' + label
    return dict(runId=name, runTitle=question, title=title, question=question, status=label,
                resultKind=kind, sourceOnly=not empty,
                scope=dict(companies=scope['companies'], years=scope['fiscal_years'], asOf=scope['as_of']),
                limitations=limits, blocks=blocks, citations=citations, calculations=[], markdown='\n\n'.join(body))
