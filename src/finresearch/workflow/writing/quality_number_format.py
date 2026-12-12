"""Explicit adopted-EVIDENCE amount branch; all old kinds use old formatter."""
import hashlib
from decimal import localcontext

from finresearch.contracts.derived_amounts import DerivedNumericBinding, FrozenAmountRule
from finresearch.contracts.metrics import stable_sha256
from finresearch.workflow.writing.article_validation import format_number, format_decimal
from finresearch.workflow.evidence.context_evidence import _slice


def format_quality_number(number, record, packet, slot):
    if record.payload.kind != 'EVIDENCE':
        return format_number(number, record)
    entry = packet.context_policy.get('derived_amounts', {}).get(slot.number_slot_id)
    if packet.context_policy.get('adapter') != 'context-writer-1-offline' or entry is None:
        raise ValueError('EVIDENCE数字必须有当前候选C4派生金额附件')
    binding = DerivedNumericBinding.model_validate(entry['binding'])
    rule = FrozenAmountRule.model_validate(entry['rule'])
    if (record.lifecycle != 'CURRENT' or record.validation == 'REJECTED'
            or binding.rule_sha256 != stable_sha256(rule.model_dump(mode='json'))
            or binding.source_range.source_ref != record.ref or slot.record_ref != record.ref
            or slot.number_slot_id != 'derived-'+binding.binding_id[:32]
            or (slot.company_id, slot.fiscal_year, slot.metric_or_slot, slot.period, slot.output_unit, slot.allowed_format) !=
               (binding.company_id, binding.fiscal_year, binding.semantic_id, (binding.fiscal_year,), 'CNY_YUAN', 'AMOUNT_CNY')
            or (number.company_id, number.fiscal_year, number.format) != (binding.company_id, binding.fiscal_year, 'AMOUNT_CNY')
            or (binding.company_id, binding.item_id, binding.facet_id, binding.rule_id, binding.semantic_id,
                binding.fiscal_year, binding.source_unit, binding.review_basis_sha256, binding.header_sha256) !=
               (rule.company_id, rule.item_id, rule.facet_id, rule.rule_id, rule.semantic_id,
                rule.fiscal_year, rule.source_unit, rule.review_basis_sha256, rule.header_sha256)):
        raise ValueError('派生金额的当前版本/公司/期间/单位/规则不符')
    # C5/C6 loaders already revalidate the original C4 receipt and attachment.
    # Rendering independently checks the exact current raw token, too.
    source = _slice(packet.model_dump(mode='json'), binding.source_range)
    if source.text != binding.raw_literal or hashlib.sha256(source.text.encode('utf-8')).hexdigest() != binding.raw_literal_sha256:
        raise ValueError('派生金额当前原文与C4精确字符范围不符')
    with localcontext() as ctx:
        ctx.prec = max(ctx.prec, len(binding.standard_value.as_tuple().digits)
                       + abs(binding.standard_value.as_tuple().exponent) + number.decimal_places + 2)
        return format_decimal(binding.standard_value, '元', number.decimal_places)
