"""C2 table amount review on locked local annual-report pages."""
from decimal import Decimal
from hashlib import sha256
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from finresearch.contracts.context_quality_v2 import EvidenceRegistry, SourceRange
from finresearch.contracts.derived_amounts import ReviewedAmountRule
from finresearch.contracts.document_manifest import DocumentManifestRecord
from finresearch.contracts.metrics import stable_sha256
from finresearch.contracts.research_v2 import FinancialScope
from finresearch.storage.local_paths import io_path
from finresearch.workflow.evidence.context_derived_amounts import freeze_amount_plan, parse_reviewed_cell
from finresearch.workflow.evidence.context_evidence import _slice
from finresearch.workflow.orchestration.material_verification import excerpt

ROOT = io_path(Path(__file__).resolve().parents[2])
CORPUS = ROOT / 'storage/s3/corpora/s3-semiconductor-equipment-ar-v1/ready.json'


def report_table(document_id, page_number, first_line, last_line):
    corpus = json.loads(CORPUS.read_bytes())
    doc = next(d for d in corpus['documents'] if d['manifest']['document_id'] == document_id)
    manifest = DocumentManifestRecord.model_validate(doc['manifest'])
    pages = (ROOT / doc['snapshot']['pages_path']).read_bytes()
    assert sha256(pages).hexdigest() == doc['snapshot']['pages_sha256']
    page = next(p for p in map(json.loads, pages.splitlines()) if p['pdf_page'] == page_number)
    sources = SimpleNamespace(
        corpus=SimpleNamespace(snapshot_id=corpus['corpus_snapshot_id'], documents={document_id: manifest}),
        by_page={(document_id, page_number): SimpleNamespace(**page)},
    )
    scope = {'companies': [manifest.ts_code], 'fiscal_years': [2023, 2024], 'as_of': '2025-04-30'}
    spec = SimpleNamespace(scope=FinancialScope.model_validate(scope))
    evidence = excerpt(sources, spec, document_id, page_number, first_line, last_line)
    ref = {'record_id': evidence['record_id'], 'kind': 'EVIDENCE', 'version': 1}
    packet = {'company_id': manifest.ts_code, 'spec': {'scope': scope},
              'records': [{'ref': ref, 'lifecycle': 'CURRENT', 'payload': evidence['payload']}]}
    loc = evidence['payload']['locators'][0]
    region = SourceRange(source_ref=ref, document_id=document_id, document_sha256=manifest.sha256,
                         snapshot_id=loc['snapshot_id'], locator_index=0, pdf_page=page_number,
                         start=0, end=len(loc['text']))
    return packet, _slice(packet, region), doc['snapshot']['pages_sha256']


def amount_rule(source, row, column, year, semantic_id='revenue'):
    return ReviewedAmountRule(
        rule_id=f'{semantic_id}-{year}', semantic_id=semantic_id, label=row, row_label=row,
        confirmed=True, authority='DEVELOPMENT_REVIEW', review_basis_sha256=source.text_sha256,
        alternative_index=0, region_indexes=[0], column_labels=['2024年度', '2023年度'],
        value_column=column, source_unit='元', currency='CNY', fiscal_year=year, mandatory=True,
    )


def test_freeze_rd_with_note_reference():
    packet, source, lock = report_table('cninfo-688082-2024-ar-1222651596', 130, 22, 43)
    assert source.text_sha256 == 'c13cd7ec0bc873cff607678e35d834d25d95e49fbbc095d6dd7ca6ef11f16401'
    rule = amount_rule(source, '研发费用', 0, 2024, 'rd-expense')
    facet = {'facet_id': 'rd-table', 'description': '合并利润表的研发费用行及年度和单位',
             'scope_kind': 'TABLE_CONTEXT', 'boundary_authority': rule.authority,
             'alternatives': [[source.origin.model_dump(mode='json')]], 'mandatory': True}
    req = {'company_id': source.company_id, 'item_id': 'rd_expense', 'requirement_id': 'rd_expense',
           'facets': [facet], 'assertion_ceiling': '仅核验2024年度合并研发费用',
           'confirmed': True, 'authority': rule.authority}
    registry = EvidenceRegistry(canonical_packet_sha256=stable_sha256(packet),
                                goal_sha256=stable_sha256(packet['spec']), requirements=[req], slices=[source])
    review = {**req, 'facets': [{**facet, 'amount_rules': [rule.model_dump(mode='json')]}]}
    frozen, = freeze_amount_plan(packet, registry, [review], lock).rules
    cell = parse_reviewed_cell([source], frozen)
    position = frozen.reference_value_range
    assert cell.source_range == position
    assert position.source_ref.record_id == 'excerpt-52cd0ffd201a2542d486a6a3c8a42678'
    assert position.pdf_page == 130 and source.line_start + source.text[:position.start].count('\n') == 43
    assert source.text[position.start:position.end] == cell.raw_literal == '728,953,050.46'
    assert frozen.reference_value_sha256 == sha256(cell.raw_literal.encode()).hexdigest()
    assert cell.standard_value == Decimal('728953050.46') and cell.fiscal_year == 2024


@pytest.fixture
def ordinary_revenue():
    _, source, _ = report_table('cninfo-002371-2024-ar-1223309278', 95, 29, 33)
    return source


def test_missing_or_ambiguous_unit_refuses(ordinary_revenue):
    source = ordinary_revenue
    for declaration in ('', '单位:元\n单位:万元', '单位:元\n单位:元/万元'):
        changed = source.text.replace('单位:元', declaration)
        assert changed != source.text
        control = source.model_copy(update={
            'text': changed, 'text_sha256': sha256(changed.encode()).hexdigest(),
            'origin': source.origin.model_copy(update={'end': len(changed)}),
        })
        with pytest.raises(ValueError, match='单位'):
            parse_reviewed_cell([control], amount_rule(control, '其中:营业收入', 1, 2023))


def test_comparative_revenue_without_note_column(ordinary_revenue):
    source = ordinary_revenue
    cell = parse_reviewed_cell([source], amount_rule(source, '其中:营业收入', 1, 2023))
    pos = cell.source_range
    assert pos.pdf_page == 95 and source.line_start + source.text[:pos.start].count('\n') == 33
    assert source.text[pos.start:pos.end] == cell.raw_literal == '22,079,458,092.37'
    assert cell.standard_value == Decimal('22079458092.37') and cell.fiscal_year == 2023
