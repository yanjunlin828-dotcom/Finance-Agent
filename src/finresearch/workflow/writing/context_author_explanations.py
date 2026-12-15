"""Registered noncomparability -> scoped explanation, no new financial reason.

The finite expression screen is not a general semantic certifier. C5 retains
the original calculation statuses/errors; C6 requires actual authored text.
"""
import re

from finresearch.contracts.context_author import ExplanationObligation
from finresearch.contracts.metrics import stable_sha256
from finresearch.workflow.evidence.context_evidence import ref_key
from finresearch.workflow.analysis.context_fulfillment import accepted_closure, missing_calculation_inputs, noncomparable_reads
from finresearch.workflow.writing.quality_article_validation import _predicate_denied

VERSION = 'context-author-explanations-1'


def build_explanations(units, claims, records, relations, bindings, contexts=None):
    from finresearch.contracts.quality_v1 import RecordVersionQuality
    from finresearch.workflow.writing.final_packets import number_label
    qualifiers, explanations = {}, []
    for unit in units:
        binding = bindings[unit.company_id]
        required = {c.calculation_slot for c in binding.compiled.calculations if any(
            owner.mandatory and owner.parent_requirement_id == unit.parent_requirement_id
            and (owner.item_id is None or owner.item_id == unit.item_id) for owner in c.bindings)}
        matched = {}
        limits = noncomparable_reads(unit, records, contexts[unit.company_id]) if contexts else {}
        for handle in unit.claim_handles:
            reached = accepted_closure((claims[handle]['claim_ref'],), records, relations)
            for key, record in (reached | limits).items():
                p = record['payload']
                if (p['kind'] == 'CALCULATION' and p['slot'] in required
                        and p['calculation']['status'] in binding.compiled.completion_rules.noncomparable_statuses
                        and p['calculation']['value'] is None
                        and not missing_calculation_inputs(record['ref'], records)):
                    matched.setdefault(key, []).append(handle)
        for key, handles in sorted(matched.items()):
            record = records[key]; payload = record['payload']; c = payload['calculation']
            reached = accepted_closure((record['ref'],), records, relations)
            reasons = [{'record_ref': r['ref'], 'slot': r['payload']['slot'],
                'status': r['payload']['calculation']['status'], 'errors': r['payload']['calculation']['errors']}
                for _, r in sorted(reached.items()) if r['payload']['kind'] == 'CALCULATION'
                and r['payload']['calculation']['status'] in binding.compiled.completion_rules.noncomparable_statuses]
            label = number_label(RecordVersionQuality.model_validate(record)).rstrip('：')
            q = {'requirement': {'reason_code': 'SOURCE_BOUNDARY',
                    'detail': label + '不计算常规数值；' + '；'.join(dict.fromkeys(e for r in reasons for e in r['errors'])),
                    'refs': [record['ref']]}, 'applies_to_refs': [] if key in limits else [record['ref']],
                'item_ids': [unit.item_id], 'company_ids': [unit.company_id], 'mandatory': True, 'local_only': True}
            qid = 'qual-' + stable_sha256(q)[:32]
            qualifiers[qid] = {'qualifier_id': qid, **q}
            explanations.append(ExplanationObligation(obligation_id='explain-' + stable_sha256({
                'company': unit.company_id, 'item': unit.item_id, 'calculation': record['ref']})[:24],
                company_id=unit.company_id, parent_requirement_id=unit.parent_requirement_id, item_id=unit.item_id,
                calculation_slot=payload['slot'], calculation_ref=record['ref'], status=c['status'],
                metric_label=label, registered_reasons=reasons, qualifier_id=qid,
                allowed_claim_handles=sorted(set(handles))))
    return qualifiers, tuple(explanations)


def _positive(text, pattern):
    return any(not re.search(r'(?:不|未)\s*$', text[:m.start('predicate')])
               and not _predicate_denied(text, m.start('predicate'), m.end('predicate'))
               for m in re.finditer(pattern, text))


def expressed(obligation, text):
    """Known registered causes + noncomparable stance, in the scoped boundary."""
    reasons = {r['status'] for r in obligation.registered_reasons}
    label = obligation.metric_label.split('年 ', 1)[-1]
    subjects = [label, obligation.calculation_slot]
    if obligation.calculation_slot == 'operating_cash_flow_net_growth':
        subjects += ['经营现金流', '经营净现金流', '经营活动现金流量净额']
    elif obligation.calculation_slot == 'revenue_ocf_growth_gap_pp':
        subjects += ['增速差', '增长率差', '增长率缺口']
    elif obligation.calculation_slot == 'revenue_growth':
        subjects += ['营业收入', '营收']
    if not any(s in text for s in subjects):
        return False
    if 'NEGATIVE_BASE' in reasons and not _positive(text,
            r'(?:基期|前期|上期|基数)[^。；]{0,12}(?P<predicate>为负|负值|负数|小于零)'):
        # A separate simple form keeps the same denial handling.
        if not _positive(text, r'(?P<predicate>负基数)'):
            return False
    if 'ZERO_DENOMINATOR' in reasons and not _positive(text,
            r'分母[^。；]{0,8}(?P<predicate>为零|是零|等于零)'):
        return False
    stance = r'(?P<predicate>不可比|不具备[^。；]{0,8}可比|不具有[^。；]{0,8}可比|不计算[^。；]{0,8}(?:数值|增长率|增速差|增长率差)|不能[^。；]{0,12}(?:计算|比较|给出)|不适用)'
    if not _positive(text, stance):
        return False
    if _positive(text, r'(?P<predicate>(?:仍可|仍然可以|照常|可以正常)[^。；]{0,8}计算[^。；]{0,8}(?:增长率|增速差|增长率差)|已具备可比性)'):
        return False
    if reasons == {'INCOMPARABLE'} and not re.search(r'口径|有效增长率|增长结果|输入|上游', text):
        return False
    return True
