"""Trusted reviewed table grammar and immutable adopted-source amount binding."""
from decimal import Decimal
import hashlib
from typing import Annotated, Literal
import unicodedata
import re

from pydantic import Field, model_validator
from .research_v2 import V2Model, Identifier, Company, Digest
from .context_quality_v2 import SourceRange
from .metrics import stable_sha256
from .numeric import parse_amount_text

UNIT_EXPONENTS = {'元': 0, '万元': 4}
# Explicit reviewed financial column labels; no period inference from filenames.
PERIOD_COLUMNS = {'期末余额': (0, 'STOCK'), '期初余额': (-1, 'STOCK'),
                  '本期金额': (0, 'FLOW'), '上期金额': (-1, 'FLOW'),
                  '本期发生额': (0, 'FLOW'), '上期发生额': (-1, 'FLOW')}


def parse_cny_cell(literal):
    text = unicodedata.normalize('NFKC', literal).strip().replace('−', '-')
    if text.startswith('(') and text.endswith(')'):
        inner = text[1:-1]
        if inner.startswith(('+', '-')):
            raise ValueError('括号负数不得再带符号')
        return parse_amount_text(inner).copy_negate()
    return parse_amount_text(text)


def standardize_cny(value, unit):
    """Exact unit exponent adjustment, independent of Decimal context precision."""
    if not value.is_finite():
        raise ValueError('金额须为有限Decimal')
    sign, digits, exponent = value.as_tuple()
    return Decimal((sign, digits, exponent + UNIT_EXPONENTS[unit]))


class ReviewedAmountRule(V2Model):
    rule_id: Identifier
    semantic_id: Identifier
    label: str = Field(min_length=2)
    confirmed: bool = Field(strict=True)
    authority: Literal['DEVELOPMENT_REVIEW', 'HUMAN_REGISTERED', 'PROTOCOL']
    review_basis_sha256: Digest
    syntax: Literal['WHITESPACE_CNY_TABLE_1', 'PRODUCT_REVENUE_CNY_1', 'SEGMENT_REVENUE_CNY_1',
                    'INCOME_CNY_1'] = 'WHITESPACE_CNY_TABLE_1'
    alternative_index: int = Field(ge=0, strict=True)
    region_indexes: tuple[Annotated[int, Field(strict=True, ge=0)], ...] = Field(min_length=1)
    row_label: str = Field(min_length=1)
    column_labels: tuple[str, ...] = Field(min_length=1)
    value_column: int = Field(ge=0, strict=True)
    source_unit: Literal['元', '万元']
    currency: Literal['CNY']
    fiscal_year: Literal[2023, 2024]
    mandatory: bool = Field(strict=True)

    @model_validator(mode='after')
    def reviewed_shape(self):
        grouped = self.syntax == 'PRODUCT_REVENUE_CNY_1'
        if (grouped or self.syntax in {'INCOME_CNY_1', 'SEGMENT_REVENUE_CNY_1'}) != (self.authority == 'PROTOCOL'):
            raise ValueError('协议取值仅适用于已核对的分产品收入表和利润表')
        if (not self.confirmed or any(type(i) is not int or i < 0 for i in self.region_indexes)
                or len(set(self.region_indexes)) != len(self.region_indexes)
                or len(set(self.column_labels)) != len(self.column_labels)
                or self.value_column >= len(self.column_labels)
                or (not grouped and self.column_labels[self.value_column] not in PERIOD_COLUMNS and
                    self.column_labels[self.value_column] != str(self.fiscal_year) + '年度')):
            raise ValueError('金额规则须明确审阅范围、唯一列及受支持期间表头')
        return self


class FrozenAmountRule(ReviewedAmountRule):
    company_id: Company
    item_id: Identifier
    facet_id: Identifier
    reference_regions: tuple[SourceRange, ...] = Field(min_length=1)
    reference_text_sha256: tuple[Digest, ...]
    reference_value_range: SourceRange
    reference_value_sha256: Digest
    header_sha256: Digest


class AmountBindingPlan(V2Model):
    contract_revision: Literal['context_amount_binding_plan_1'] = 'context_amount_binding_plan_1'
    company_id: Company
    spec_sha256: Digest
    source_lock_sha256: Digest
    registry_sha256: Digest
    rules: tuple[FrozenAmountRule, ...]


class DerivedNumericBinding(V2Model):
    contract_revision: Literal['context_derived_numeric_binding_1'] = 'context_derived_numeric_binding_1'
    binding_id: Digest
    plan_sha256: Digest
    rule_sha256: Digest
    rule_id: Identifier
    review_basis_sha256: Digest
    company_id: Company
    item_id: Identifier
    facet_id: Identifier
    semantic_id: Identifier
    label: str
    fiscal_year: Literal[2023, 2024]
    period_kind: Literal['STOCK', 'FLOW']
    source_kind: Literal['ADOPTED_EVIDENCE_AMOUNT'] = 'ADOPTED_EVIDENCE_AMOUNT'
    source_range: SourceRange
    context_ranges: tuple[SourceRange, ...] = Field(min_length=1)
    source_issuer: Literal['COMPANY', 'AUDITOR', 'UNKNOWN']
    raw_literal: str
    raw_literal_sha256: Digest
    raw_value: Decimal
    source_unit: Literal['元', '万元']
    standard_value: Decimal
    standard_unit: Literal['CNY_YUAN'] = 'CNY_YUAN'
    currency: Literal['CNY'] = 'CNY'
    header_sha256: Digest
    finding_keys: tuple[Digest, ...] = Field(min_length=1)
    semantic_certification: Literal[False] = False

    @model_validator(mode='after')
    def exact_value_and_identity(self):
        if (not self.raw_value.is_finite() or not self.standard_value.is_finite()
                or self.source_range.source_ref.kind != 'EVIDENCE'
                or any(r.source_ref.kind != 'EVIDENCE' for r in self.context_ranges)
                or parse_cny_cell(self.raw_literal) != self.raw_value
                or self.standard_value != standardize_cny(self.raw_value, self.source_unit)
                or hashlib.sha256(self.raw_literal.encode('utf-8')).hexdigest() != self.raw_literal_sha256
                or self.source_range.end - self.source_range.start != len(self.raw_literal)
                or self.binding_id != stable_sha256(self.model_dump(mode='json', exclude={'binding_id'}))):
            raise ValueError('派生金额的原文、单位、精确范围、值或绑定身份不一致')
        return self
