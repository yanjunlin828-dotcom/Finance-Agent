"""Compact delivery of already verified rows from one reviewed cash-flow statement."""
from collections import defaultdict
from decimal import Decimal, ROUND_HALF_UP, localcontext
from hashlib import sha256
import re

from finresearch.contracts.derived_amounts import parse_cny_cell
from finresearch.workflow.evidence.context_evidence import _slice, ref_key

TABLE_VIEW = 'reviewed-cash-flow-rows-1'
SCHEMA_KEY = 'x-reviewed-table-view'
TITLE = '合并现金流量表'
HEADING = re.compile(r'(?:[0-9]+[、.．]\s*)?(?:合并|母公司)(?:资产负债|利润|现金流量|所有者权益变动)表')
COLUMNS = re.compile(r'项目\s+(\d{4})年度\s+(\d{4})年度')
SOURCE_KEYS = ('document_id', 'document_sha256', 'snapshot_id', 'pdf_page')


def candidate_table_input(content):
    evidence = content.get('evidence', ())
    kinds = [row['kind'] for row in evidence]
    return (kinds.count('TEXT_EVIDENCE') == 1
            and any(kind in {'METRIC', 'REPORTED_AMOUNT'} for kind in kinds)
            and set(kinds) <= {'TEXT_EVIDENCE', 'METRIC', 'REPORTED_AMOUNT', 'CALCULATION'}
            and all(row['state'] == 'DELIVERED' for row in evidence))


def _same_window(left, right):
    return all(left[key] == right[key] for key in SOURCE_KEYS)


def _metric_cell(packet, evidence, observation_record, origin, years):
    observation = observation_record['observation']
    ref, = evidence['refs']
    result, = [r for r in packet['material_results'] if r['status'] == 'FOUND'
        and r['actual_need']['local_id'] in evidence['need_ids'] and ref in r['refs']]
    proof = result.get('source_verification') or {}
    if proof.get('kind') != 'MAPPED_METRIC':
        raise ValueError('No verified reported table row for this observation')
    location = proof['location']
    year = observation['fiscal_year']
    column = years.index(year)
    physical_row = proof['row']
    expected = dict(document_id=origin['document_id'], company_id=packet['company_id'], table=TITLE,
        header_page=origin['pdf_page'], pdf_page=origin['pdf_page'], row_line_count=1, fiscal_year=year,
        unit='CNY_YUAN', statement_scope='CONSOLIDATED', column_index=column,
        metric_id=observation['metric_id'], reporting_year=years[0])
    if (not _same_window(physical_row, origin)
            or any(location.get(key) != value for key, value in expected.items())
            or proof['observation_id'] != ref['record_id']
            or proof['unit'] != 'CNY_YUAN' or proof['value'] != observation['standard_value']
            or physical_row['line_start'] != physical_row['line_end']
            or observation['review_status'] not in {'HUMAN_VERIFIED','SOURCE_CHECKED'}
            or observation['value_status'] != 'OBSERVED' or observation['standard_unit'] != 'CNY_YUAN'
            or observation['currency'] != 'CNY' or observation['period_kind'] != 'FLOW'
            or observation['statement_scope'] != 'CONSOLIDATED'
            or observation['company_id'] != packet['company_id']
            or observation['document_id'] != origin['document_id']
            or observation['document_sha256'] != origin['document_sha256']
            or not observation['document_published_on']
            or observation['document_published_on'] != physical_row['document_published_on']
            or observation['document_published_on'] > packet['spec']['scope']['as_of'][:10]
            or observation['period_start'] != f'{year}-01-01' or observation['period_end'] != f'{year}-12-31'):
        raise ValueError('Observation is not a current, comparable cell from this reviewed table')
    return ('METRIC', observation['metric_id']), location['row_prefix'], year, column, Decimal(proof['value']), physical_row


def _amount_cell(packet, evidence, origin, years, header, context):
    from finresearch.workflow.analysis.context_analysis import _reviewed_leaf_amount

    verified = _reviewed_leaf_amount(evidence, evidence['refs'], context)
    rule, = [r for r in context['projection']['amount_plan']['rules']
             if r['rule_id'] == verified['amount_rule_id']]
    year = verified['fiscal_year']
    column = years.index(year)
    if (rule['source_unit'] != '元' or rule['currency'] != 'CNY' or rule['value_column'] != column
            or rule['column_labels'] != [f'{y}年度' for y in years]
            or rule['header_sha256'] != sha256(header.encode()).hexdigest()
            or not all(_same_window(r, origin) for r in verified['source_ranges'])):
        raise ValueError('Reported amount belongs to another table, header, unit or column')
    return ('REPORTED_AMOUNT', rule['semantic_id']), rule['row_label'], year, column, Decimal(verified['standard_cny']), None


def reviewed_table_view(packet, payload, manifest, registry, amount_plan, records):
    """Return only a verified transport view. Adoption still uses the registered full evidence."""
    evidence = payload['node']['evidence']
    sources = payload.get('source_slices', ())
    if len(sources) != 1 or registry is None or not candidate_table_input(payload['node']):
        return None
    source, = sources
    origin = source['origin']
    if origin not in manifest['source_ranges']:
        return None
    lines = source['text'].splitlines(keepends=True)
    text = [line.rstrip('\r\n') for line in lines]
    if (source['company_id'] != packet['company_id'] or source['column_start'] != 0 or len(lines) < 4
            or not HEADING.fullmatch(text[0].strip()) or not text[0].strip().endswith(TITLE)
            or text[1].replace('：', ':').strip() != '单位:元'
            or any(HEADING.fullmatch(line.strip()) for line in text[1:])
            or not (columns := COLUMNS.fullmatch(text[2].strip()))):
        return None
    years = tuple(map(int, columns.groups()))
    if years != (source['fiscal_year'], source['fiscal_year']-1) or not set(years) <= set(packet['spec']['scope']['fiscal_years']):
        return None
    observations = {ref_key(ref) for entry in evidence if entry['kind'] == 'METRIC' for ref in entry['refs']}
    for entry in evidence:
        if entry['kind'] != 'CALCULATION':
            continue
        for ref in entry['refs']:
            record = records[ref_key(ref)]
            calc = record['payload']['calculation']
            dependencies = {ref_key(v) for v in record['payload']['dependencies']}
            if (record['lifecycle'] != 'CURRENT' or calc['status'] != 'VALID'
                    or calc['company_id'] != packet['company_id'] or set(calc['comparison_period']) != set(years)
                    or not dependencies or not dependencies <= observations):
                return None
    context = dict(canonical_packet=packet, registry=registry.model_dump(mode='json'),
                   projection=dict(amount_plan=amount_plan, manifest=manifest))
    rows = defaultdict(dict)
    physical = {}
    try:
        for entry in evidence:
            kind = entry['kind']
            if kind not in {'METRIC', 'REPORTED_AMOUNT'}:
                continue
            if kind == 'METRIC':
                ref, = entry['refs']
                payload_record = records[ref_key(ref)]['payload']
                fact = _metric_cell(packet, entry, payload_record, origin, years)
            else:
                if amount_plan is None:
                    return None
                fact = _amount_cell(packet, entry, origin, years, text[2], context)
            key, label, year, column, value, proof = fact
            index, = [i for i,line in enumerate(text)
                       if i >= 3 and line.lstrip().startswith(label) and line.lstrip()[len(label):len(label)+1].isspace()]
            tail = text[index].lstrip()[len(label):].split()
            if len(tail) != len(years) or parse_cny_cell(tail[column]) != value or year in rows[key]:
                return None
            if proof and (proof['text'] != text[index] or proof['line_start'] != source['line_start'] + index):
                return None
            if key in physical and physical[key] != index:
                return None
            physical[key] = index
            rows[key][year] = dict(value=str(value), evidence_id=entry['evidence_id'])
    except ValueError:
        # An unrecognized presentation or indeterminate cell stays on its original model path.
        return None
    if not rows or len(set(physical.values())) != len(rows) or any(set(v) != set(years) for v in rows.values()):
        return None
    table_rows = []
    latest, prior = years
    for key, values in sorted(rows.items(), key=lambda row: physical[row[0]]):
        index = physical[key]
        start, end = (Decimal(values[y]['value']) for y in (prior, latest))
        with localcontext() as arithmetic:
            arithmetic.prec = max(arithmetic.prec, len(format(start, 'f')) + len(format(end, 'f')) + 6)
            delta = end - start
            row = dict(kind=key[0], measure_id=key[1], line=source['line_start']+index, text=text[index],
                       values=values, difference=str(delta))
            if start > 0:
                change = (delta * 100 / start).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
                row['year_over_year_percent'] = str(change)
        table_rows.append(row)
    table = dict(document_id=origin['document_id'], pdf_page=origin['pdf_page'], source_ref=origin['source_ref'],
                 unit='CNY_YUAN', heading=dict(line=source['line_start'], text='\n'.join(text[:3])), rows=table_rows)
    positions = [0]
    for line in lines:
        positions.append(positions[-1]+len(line))
    ranges = [dict(origin, start=origin['start']+positions[i], end=origin['start']+positions[j])
              for i,j in [(0,3),*((i,i+1) for i in sorted(physical.values()))]]
    # Resolve the actual ranges from the canonical record; no model text supplies positions.
    for region in ranges:
        _slice(packet, region)
    return table, ranges
