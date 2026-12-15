"""Public review and cell binding with a small synthetic annual filing."""
from types import SimpleNamespace as Box

from finresearch.contracts.context_quality_v2 import SourceRange
from finresearch.workflow.evidence.context_derived_amounts import parse_reviewed_cell
from workbench.research_review import bind_protocol_ranges

FIRM = '688072.SH'
QUERY = '分产品 星河设备 2024年度 2023年度 营业收入 同比 单位 变动原因'


def review(pages, query=QUERY):
    doc = Box(ts_code=FIRM, reporting_period='2024', published_on='2025-03-01', document_type='ANNUAL_REPORT_FULL')
    searches = []
    def search(q, _):
        searches.append(q.question)
        return Box(hits=[])
    sources = Box(by_page={('ar', p): Box(normalized_text=text) for p, text in pages.items()},
                  retriever=Box(retrieve=search), corpus=Box(documents={'ar': doc}),
                  inputs=Box(snapshot_id='snapshot', configs={'ranking': {'top_k': 3}}))
    need = dict(id='sales', kind='TEXT_EVIDENCE', company_id=FIRM, fiscal_year=2024, query=query,
                source_target=dict(kind='FILING_TABLE', reporting_year=2024), purpose='核对分产品收入')
    row = dict(item_id='item', facets=[])
    tree = dict(proposal=dict(scope=dict(as_of='2025-04-30', fiscal_years=[2023, 2024]),
                answer_items=[row], evidence_needs=[need]), evidence_status=[dict(evidence_id='sales',
                company_id=FIRM, mandatory=True, need=need, uses=[dict(answer_item_id='item')])])
    bind_protocol_ranges(sources, tree, {FIRM: [row]})
    return row['facets'], searches


def read_cells(pages):
    (facet,), _ = review(pages)
    excerpts, values = [], {}
    for i, w in enumerate(facet['alternatives'][0]):
        text = '\n'.join(pages[w['pdf_page']].splitlines()[w['line_start']-1:w['line_end']])
        origin = SourceRange(source_ref=dict(kind='EVIDENCE', record_id=f'slice{i}', version=1),
            locator_index=0, start=0, end=len(text), document_id='ar', document_sha256='a'*64,
            snapshot_id='snapshot', pdf_page=w['pdf_page'])
        excerpts.append(Box(origin=origin, text=text, company_id=FIRM, fiscal_year=2024, issuer='COMPANY',
                            line_start=w['line_start']))
    for rule in facet.get('amount_rules', []):
        cell = parse_reviewed_cell([excerpts[i] for i in rule['region_indexes']], rule)
        ref = cell.source_range
        source, = [s for s in excerpts if s.origin.source_ref == ref.source_ref]
        assert source.text[ref.start:ref.end] == cell.raw_literal
        values[rule['row_label'], cell.fiscal_year] = cell.standard_value
    return '\n'.join(s.text for s in excerpts), values


def test_product_table_previous_page_units_swapped_columns_and_explanation():
    pages = {11: '主营业务分行业、分产品、分地区情况\n单位：万元 币种：人民币',
             12: '主营业务分行业情况\n设备 999.00\n主营业务分产品情况\n分产品 2024年营业成本 2024年营业收入 2023年营业收入 同比\n星河设备 30.00 120.00 100.00 20%',
             13: '探测设备 25.00 60.00 50.00 20%\n主营业务分地区情况\n境内 600.00\n主营业务分产品变动说明：星河设备销量增长。\n主营业务分地区变动说明：华南增长。'}
    text, amounts = read_cells(pages)
    assert '单位：万元' in text and '星河设备销量增长' in text and '同比' in text
    assert '999.00' not in text and '境内' not in text and '华南' not in text
    assert amounts == {('星河设备', 2024): 1200000, ('星河设备', 2023): 1000000,
                       ('探测设备', 2024): 600000, ('探测设备', 2023): 500000}
    pages[12] = pages[12].replace(' 2023年营业收入', '').replace(' 100.00', '')
    pages[13] = pages[13].replace(' 50.00', '')
    assert read_cells(pages)[1] == {('星河设备', 2024): 1200000, ('探测设备', 2024): 600000}
    pages[13] = pages[13].replace('星河设备销量增长', '产品分类发生变化，上期数据不可比')
    assert not read_cells(pages)[1]


def test_search_keeps_qualifiers_before_trying_shorter_terms():
    _, searches = review({10: '无相关内容'})
    assert searches[0] == QUERY and '营业收入构成' in searches
    assert len(searches) == len(set(searches))


def test_wrapped_product_labels_bind_to_the_income_column_only_with_matching_note():
    pages = {8: '单位:元 币种:人民币\n主营业务分产品情况\n营业收 营业成\n毛利率 入比上 本比上 毛利率比上年增减\n分产品 营业收入 营业成本\n(%) 年增减 年增减 (%)\n(%) (%)\n星河设\n123,000,000.00 50,000,000.00 59.35 23.00 12.00 减少1.10个百分点\n备\n检测设 250,000,000.00 40,000,000.00 84.00 25.00 15.00 增加1.19个百分点\n8 / 55',
             9: '甲公司2024年年度报告\n备(光学)\n主营业务分地区情况\n境内 99.00\n主营业务分产品变动说明:公司2024年星河设备收入为1.23亿元,同比增长约23.00%;公司2024年检测设备(光学)收入为2.50亿元,同比增长约25.00%。'}
    _, amounts = read_cells(pages)
    assert amounts == {('星河设备', 2024): 123000000, ('检测设备(光学)', 2024): 250000000}
    pages[9] = pages[9].replace('1.23亿元', '1.28亿元')
    assert not read_cells(pages)[1]


def test_supplement_only_returns_unread_intervals_inside_the_authorized_document():
    from finresearch.retrieval.disclosure import product_supplement
    page = '单位:元\n主营业务分产品情况\n分产品 营业收入 营业成本\n星河设备 120.00 30.00\n主营业务分地区情况\n境内 500.00\n主营业务分产品变动说明:星河设备收入增长。'
    index = {('ar', 14): Box(normalized_text=page), ('unapproved', 14): Box(normalized_text=page),
             ('ar', 38): Box(normalized_text='附注\n分产品 营业收入 上年同期\n星河设备 100.00\n分地区\n境内 100.00')}
    def prior(p, a, b):
        return dict(document_id='ar', pdf_page=p, start=[a, 0], end=[b, 30])
    seen = [prior(14, 2, 4)]
    def new():
        return [(r['document_id'], r['pdf_page'], r['line_start'], r['line_end'])
                for r in product_supplement(index, 'ar', QUERY+' 上年同期', seen)]
    assert new() == [('ar', 14, 1, 1), ('ar', 14, 7, 7)]
    seen.extend([prior(14, 1, 1), prior(14, 7, 7)])
    assert new() == [('ar', 38, 2, 3)]
    index['ar', 39] = Box(normalized_text='成本分析表\n分产品 本期金额 上年同期金额\n星河设备 直接材料 45.00 30.00')
    seen.append(prior(38, 2, 3))
    assert new() == []


def test_disclosed_growth_in_an_adopted_paragraph_can_be_quoted_without_promoting_numeric_rows():
    from finresearch.contracts.quality_v1 import RecordVersionQuality
    from finresearch.workflow.evidence.evidence_units import make_unit, verify_unit
    def quote(text):
        ref = dict(kind='EVIDENCE', record_id='note', version=1)
        area = dict(document_id='ar', document_sha256='a'*64, snapshot_id='index',
                    document_published_on='2025-03-01', pdf_page=16, line_start=1, line_end=1, text=text)
        record = RecordVersionQuality.model_validate(dict(ref=ref, lifecycle='CURRENT', revision=1,
            validation='MECHANICALLY_VALIDATED', semantic_evaluation_source='PROGRAM', reason='已核对',
            payload=dict(kind='EVIDENCE', company_id=FIRM, fiscal_year=2024,
                         attribution='COMPANY_DISCLOSURE', locators=[area])))
        span = dict(source_ref=ref, locator_index=0, start=0, end=len(text))
        return verify_unit(make_unit([record], [span]), [record])
    line = '主营业务分产品变动说明:公司2024年星河设备收入为1.23亿元,同比增长约23.00%。'
    assert quote(line).completeness == 'COMPLETE'
    assert quote(line).raw_quote == line
    assert quote('星河设备 1.23 23.00。').completeness != 'COMPLETE'
    assert quote(line[:-1]).completeness != 'COMPLETE'
