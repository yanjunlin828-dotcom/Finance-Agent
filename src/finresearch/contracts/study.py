"""Versioned workbench scope. FinancialScope stays the financial-statements adapter's contract."""
from datetime import date

VERSION = 2


def study_scope(body, *, kind, subjects, time, maximum_calls, total_seconds, currency=None, benchmark=None):
    cutoff = body['asOf']
    if (not isinstance(cutoff, str) or date.fromisoformat(cutoff).isoformat() != cutoff
            or not isinstance(body.get('question'), str) or not 2 <= len(body['question'].strip()) <= 4000
            or not subjects or not time or body['sourceMode'] not in ('local', 'public')):
        raise ValueError('UNSUPPORTED_RESEARCH_SCOPE')
    scope = dict(version=VERSION, question=body['question'], kind=kind, subjects=list(subjects),
                 time=time, asOf=cutoff, sourceMode=body['sourceMode'],
                 budget=dict(maximumCalls=maximum_calls, totalSeconds=total_seconds))
    if currency:
        scope['currency'] = currency
    if benchmark:
        scope['benchmark'] = benchmark
    return scope


def company_study(body, limits=None):
    """Translate the existing registered company API without widening its financial protocol."""
    terms = body.get('grant') or {}
    limits = limits or {}
    return study_scope(body, kind='COMPANY_FINANCIALS', subjects=body['companies'],
                       time=dict(fiscalYears=body['years']),
                       maximum_calls=terms.get('maximumCalls', limits.get('maximum_total_model_calls', 0)),
                       total_seconds=terms.get('totalSeconds', limits.get('maximum_elapsed_seconds', 0)))
