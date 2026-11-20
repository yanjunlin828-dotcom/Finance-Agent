"""Finite checks against current adopted disclosure text, not corpus guesses.

No source retrieval, amount extraction or universal semantic certification.
The caller supplies the actual current claim closure and same-item known facts.
"""
import re

from finresearch.workflow.writing.quality_article_validation import _CLAUSES, _predicate_denied

VERSION = 'context-financial-assertions-1'
SCHEMA_KEY = 'x-financial-assertion-contract'
PAYMENT_LINE = '购买商品、接受劳务支付的现金'
_AGE = r'(?:超过[一1]年|[一1]年以上)'
_TOPICS = ('应付账款', '其他应付款', '预收款项')


def disclosure_texts(payloads):
    """Only accepted/candidate disclosure phenomena, never unadopted raw pages."""
    return [p['statement'] for p in payloads if p['kind'] == 'PHENOMENON'
            and p.get('phenomenon_type') == 'DISCLOSURE']


def _compact(text):
    return re.sub(r'\s+', '', text)


def _has_flow(sources):
    return any(PAYMENT_LINE in _compact(s) or re.search(r'(?:本期|当期)(?:实际)?支付(?:流量|金额|款项|现金)', _compact(s))
               for s in sources)


def _has_stock(sources):
    return any(re.search(r'期末余额|期初余额|账龄|(?:应付|预付|预收|合同负债)[^。；]{0,16}余额', _compact(s)) for s in sources)


def financial_type_errors(attribution, sources):
    kind = attribution.fact_type if hasattr(attribution, 'fact_type') else attribution['fact_type']
    stock, flow = _has_stock(sources), _has_flow(sources)
    if kind == 'PERIOD_FLOW' and stock and not flow:
        return ['期末余额或账龄材料不能声明为已取得的当期支付流量']
    if kind in {'PERIOD_END_BALANCE', 'AGE_DISTRIBUTION'} and flow and not stock:
        return ['当期支付流量不能改作期末余额或账龄构成']
    return []


def source_financial_risks(text, sources, *, item_sources=(), enforce_conditions=True):
    """Known disclosure availability is item-scoped; age conditions claim-scoped."""
    errors = []
    known = [*sources, *item_sources]
    payment_known = any(PAYMENT_LINE in _compact(s) for s in known)
    topics = {topic for topic in _TOPICS if any(re.search(
        _AGE + r'或(?:已)?逾期[^，,。；\n]{0,12}' + topic, _compact(s)) for s in sources)}
    for clause in filter(None, _CLAUSES.split(text)):
        if payment_known:
            for m in re.finditer(r'(?:尚未|未|没有)(?:取得|交付|获取|获得)[^，。；！？]{0,32}'
                    r'(?:报表实际支付流量|购买商品、?接受劳务支付的现金)', clause):
                if not _predicate_denied(clause, m.start(), m.end()):
                    errors.append('已采用的报表采购支付流量不能声明为尚未取得')
        if not enforce_conditions or not topics:
            continue
        for topic in topics:
            # Do not apply one note's condition to a clearly different account.
            if any(t in clause for t in _TOPICS if t != topic) and topic not in clause:
                continue
            # Merely mentioning overdue items cannot excuse their explicit
            # exclusion. Preserve the actual disjunction, not a keyword veto.
            exclusions = list(re.finditer(r'(?:不包括|不包含|不含|排除|剔除|不涉及)[^，。；！？]{0,8}逾期', clause))
            for match in exclusions:
                if not _predicate_denied(clause, match.start(), match.end()):
                    errors.append('原披露的超过一年或逾期条件不能缩为仅超过一年：' + topic)
            if re.search(_AGE + r'或(?:已|已经)?逾期|逾期或' + _AGE, clause):
                continue
            if re.search(_AGE + r'(?:的)?(?:重要)?' + topic + r'(?:以及|及|和|与|或)(?:已|已经)?逾期', clause):
                continue
            patterns = [_AGE + r'(?:的)?(?:重要)?' + topic,
                        r'(?:均为|都为|都是|全部|仅为|仅指|只包括|只有|仅有)[^，。；！？]{0,12}' + _AGE]
            for pattern in patterns:
                for m in re.finditer(pattern, clause):
                    if not _predicate_denied(clause, m.start(), m.end()):
                        errors.append('原披露的超过一年或逾期条件不能缩为仅超过一年：' + topic)
    return list(dict.fromkeys(errors))
