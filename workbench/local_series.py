"""Small, explicitly synthetic, point-in-time inputs for the normal workbench reader."""
from decimal import Decimal, ROUND_HALF_UP

from finresearch.contracts.metrics import stable_sha256
from finresearch.contracts.study import study_scope

AT = '2025-01-02T16:00:00+08:00'
SAMPLES = {
    'gold': dict(mode='series', seriesId='gold', sourceMode='local', question='黄金每盎司的美元报价折合每克多少人民币？',
                 asOf='2025-01-02', time=dict(at=AT), currency='CNY'),
    'macro': dict(mode='series', seriesId='macro', sourceMode='local', question='1 月的居民消费价格同比涨幅比上月变化了多少？',
                  asOf='2025-02-15', time=dict(start='2024-12', end='2025-01')),
}
# Series, observation period, published on, raw value, unit, label.
OBSERVATIONS = (
    ('XAU_USD', AT, '2025-01-02', '3110.34768', '美元/金衡盎司', '黄金报价'),
    ('USD_CNY', AT, '2025-01-02', '7.2', '元/美元', '美元兑人民币'),
    ('USD_CNY', '2025-01-02T17:00:00+08:00', '2025-01-02', '7.3', '元/美元', '美元兑人民币'),
    ('SAMPLE_CPI_YOY', '2024-12', '2025-01-10', '1.00', '%', '居民消费价格同比涨幅'),
    ('SAMPLE_CPI_YOY', '2025-01', '2025-02-10', '1.30', '%', '居民消费价格同比涨幅'),
    ('SAMPLE_CPI_YOY', '2025-01', '2025-03-10', '1.50', '%', '居民消费价格同比涨幅'),
)


def scope(body):
    if body.get('sourceMode') != 'local':
        raise ValueError('UNSUPPORTED_SERIES_SOURCE')
    preset = SAMPLES.get(body.get('seriesId')) if isinstance(body.get('seriesId'), str) else None
    if (not preset or set(body) != {*preset, 'submissionId'}
            or any(body[k] != v for k, v in preset.items() if k != 'asOf')):
        raise ValueError('UNSUPPORTED_RESEARCH_SCOPE')
    gold = body['seriesId'] == 'gold'
    return study_scope(body, kind='COMMODITY' if gold else 'MACRO', subjects=['XAU' if gold else 'SAMPLE_CPI_YOY'],
                       time=body['time'], maximum_calls=0, total_seconds=0, currency=body.get('currency'))


def _select(series, period, cutoff):
    eligible = [r for r in OBSERVATIONS if r[:2] == (series, period) and r[2] <= cutoff]
    if not eligible:
        raise ValueError('SERIES_NOT_AVAILABLE_AT_CUTOFF')
    latest = max(r[2] for r in eligible)
    row, = [r for r in eligible if r[2] == latest]
    return dict(id=series, period=period, published=latest, value=row[3], unit=row[4], label=row[5],
                version=stable_sha256(list(row)))


def resolve(name, study):
    if study['kind'] == 'COMMODITY':
        at = study['time']['at']
        rows = [_select(key, at, study['asOf']) for key in ('XAU_USD', 'USD_CNY')]
        price, rate = (Decimal(r['value']) for r in rows)
        value = (price * rate / Decimal('31.1034768')).quantize(Decimal('.01'), rounding=ROUND_HALF_UP)
        unit, title = '元/克', '黄金报价换算'
        formula, expression = 'troy_ounce_fx', '美元/金衡盎司 × 元/美元 ÷ 31.1034768 克/金衡盎司'
        text = f'按 {at} 的样例金价和同时点汇率换算，黄金折合 {value} 元/克。'
    else:
        rows = [_select(study['subjects'][0], study['time'][key], study['asOf']) for key in ('start', 'end')]
        previous, current = (Decimal(r['value']) for r in rows)
        value = current - previous
        unit, title = '个百分点', '居民消费价格同比涨幅的变化'
        formula, expression = 'percentage_point_change', '当月同比涨幅减去上月同比涨幅'
        change = '扩大' if value > 0 else '收窄'
        comparison = f'比上月{change} {abs(value)} 个百分点' if value else '与上月相同'
        text = (f"截至 {study['asOf']}，样例中 {rows[1]['period']} 的同比涨幅为 {current}%，{comparison}。"
                f"本期采用 {rows[1]['published']} 发布的数值。")
    inputs = [dict(label=r['label'], period=r['period'], display=r['value']+' '+r['unit']) for r in rows]
    citations = [dict(number=i, kind='SERIES', inputs=[], series=r) for i, r in enumerate(rows, 1)]
    ref = stable_sha256([formula, [r['version'] for r in rows]])
    number = len(rows)+1
    calc = dict(ref=ref, formula=formula, title=title, formulaTitle=title, expression=expression, status='VALID',
                value=str(value), unit=unit, display=f'{value} {unit}', inputs=inputs, reasons=[], citation=number)
    citations.append(dict(number=number, kind='CALCULATION', inputs=list(range(1, number)), calculation=ref))
    note = '本地固定样例，数据由程序预设，仅用于检验研究流程。'
    sources = [f"[{i}] {r['label']} · {r['period']} · {r['value']} {r['unit']} · 发布于 {r['published']}"
               for i, r in enumerate(rows, 1)]
    return dict(runId=name, runTitle=study['question'], question=study['question'], title=title, scope=study,
                status='本地固定样例', resultKind='LOCAL_SERIES', limitations=[dict(title='资料范围', text=note)],
                blocks=[dict(id='result', title='', text=text, spans=[dict(display_start=0,
                             display_end=len(text), citation_numbers=[number])])],
                citations=citations, calculations=[calc],
                markdown='\n\n'.join([text+f'[{number}]', note, *sources, f'[{number}] {expression} = {value} {unit}']))
