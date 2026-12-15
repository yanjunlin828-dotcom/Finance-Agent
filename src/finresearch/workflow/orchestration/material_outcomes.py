"""Read-only, channel-neutral summaries of material receipts. No new evidence is created."""

ISSUES = {
    'NOT_AUTHORIZED': '此来源不在获准范围内，已停止该路径。',
    'NO_FILE': '没有可用的原件或索引。',
    'NO_HIT': '在获准资料中未找到相符内容。',
    'NO_NEW_RANGE': '补查没有找到此前未读的相关内容。',
    'TABLE_CONTEXT': '缺少可核对的表头、单位或金额列。',
    'INCOMPARABLE': '期间、单位或统计口径不一致，不能直接比较。',
    'TEMPORARY': '来源暂时无法读取，不能据此判断是否披露。',
    'IDENTITY_CONFLICT': '资料的主体或版本与请求不符，已拒绝采用。',
    'AFTER_CUTOFF': '资料版本晚于研究截止日。',
    'BUDGET': '已达到本次取材额度。',
    'UNKNOWN': '请求结果未知，未重复发送。',
    'READ_ERROR': '读取或解析失败，原因已保留在取材记录中。',
    'MISSING_REGISTERED_INPUT': '计算缺少已核实的输入。',
}


def source_issue(reason, status=None):
    if reason in ISSUES:
        return reason
    if reason in ('PermissionError', 'ACCESS_DENIED'):
        return 'NOT_AUTHORIZED'
    if reason in ('FileNotFoundError', 'SOURCE_UNAVAILABLE', 'PUBLIC_FILING_NOT_CONFIRMED'):
        return 'NO_FILE'
    if reason in ('TimeoutError', 'Timeout', 'ReadTimeout', 'ConnectTimeout', 'ConnectionError',
                  'TransientReadError', 'OSError') or status == 'TRANSIENT_FAILURE':
        return 'TEMPORARY'
    if reason in ('SourceIdentityError', 'Income statement issuer, period, scope or currency disagrees'):
        return 'IDENTITY_CONFLICT'
    if reason == 'Income statement version unavailable at the requested cutoff':
        return 'AFTER_CUTOFF'
    if reason in ('TableContextError', 'AMOUNT_RULE_UNAVAILABLE', 'AMBIGUOUS') or status == 'AMBIGUOUS':
        return 'TABLE_CONTEXT'
    if reason == 'QUERY_NO_HIT' or status == 'NO_HIT':
        return 'NO_HIT'
    if status in ('UNKNOWN', 'BUDGET_EXHAUSTED'):
        return 'BUDGET' if status == 'BUDGET_EXHAUSTED' else 'UNKNOWN'
    if reason in ('NEGATIVE_BASE', 'ZERO_BASE', 'ZERO_DENOMINATOR'):
        return 'INCOMPARABLE'
    return 'READ_ERROR' if reason or status in ('FAILED', 'REJECTED', 'REQUIRES_NEW_SNAPSHOT') else None


def describe_materials(tree, cached_ids=()):
    """Match the actual verified result, which may differ from the planned channel."""
    attempts = tree.get('public_filing_retrieval', ())
    for attempt in attempts:
        if not attempt.get('source_confirmed'):
            discovery = attempt.get('discovery') or {}
            issue = source_issue(attempt.get('failure_type') or discovery.get('failure_type'), attempt.get('state'))
            if issue:
                attempt['issue'] = issue
    for row in tree.get('reviewed_execution', ()):
        need, reads = row['need'], row['actual_reads']
        found = [r for r in reads if r['status'] == 'FOUND' and r.get('refs')]
        result = row['outcome'] = {k: need.get(k) for k in ('company_id', 'fiscal_year', 'metric_id')}
        if len(found) != 1:
            remote = row.get('public_filing_retrieval') or {}
            failure = next((r for r in reads if r['status'] != 'FOUND'), {})
            issue = remote.get('issue') or source_issue(failure.get('failure_type'), failure.get('status'))
            if issue:
                result.update(issue=issue, detail=ISSUES[issue])
            continue
        read, = found
        proof = read.get('source_verification') or {}
        area = proof.get('row') or proof.get('locator') or {}
        if not area and len(read.get('actual_sources', ())) == 1:
            area = read['actual_sources'][0]
        location = {k: area[k] for k in ('document_id', 'pdf_page', 'line_start', 'line_end') if k in area}
        origin = proof.get('location') or proof
        remote = row.get('public_filing_retrieval') or {}
        channel = 'LOCAL'
        if need['kind'] == 'CALCULATION':
            channel = 'CALCULATION'
        elif proof.get('kind') == 'STATEMENT_FIELD':
            channel = 'STRUCTURED_API'
            location = {k: proof[k] for k in ('provider', 'json_pointer', 'version_date')}
        elif area.get('document_id') in cached_ids or remote.get('local') == 'VERIFIED_CACHE':
            channel = 'VERIFIED_CACHE'
        elif remote.get('document_id') and remote.get('document_id') == area.get('document_id'):
            channel = 'PUBLIC_FILING'
        result.update(channel=channel, location=location, version=area.get('document_sha256') or proof.get('response_sha256'),
                      statement_scope=origin.get('statement_scope'), unit=proof.get('unit'))
        if proof.get('value') is not None:
            result.update(value=proof['value'], raw_value=proof.get('raw_value', proof['value']),
                          raw_unit=proof.get('raw_unit', proof.get('unit')))
        row['selected_material'] = dict(source='LOCAL' if channel == 'VERIFIED_CACHE' else channel,
                                        action_id=read['action_id'], refs=read['refs'])
