"""A local workbench answer for one explicit consolidated annual revenue value."""
from decimal import Decimal
import re
from types import SimpleNamespace

from finresearch.contracts.metrics import stable_sha256
from finresearch.contracts.planning_tree import QUESTION_TREE_V1
from finresearch.contracts.research_v2 import FinancialScope
from finresearch.retrieval.corpus import ResearchCorpus
from finresearch.workflow.orchestration.context_profiles import REVIEWED_CONTEXT_PROFILE
from finresearch.workflow.orchestration.material_verification import excerpt, read_mapped_metric
from finresearch.workflow.orchestration.unified_inputs import UnifiedInputs

from .archive import run_title


def matches_request(body, company):
    """Full-match a value request plus supported precision and citation clauses."""
    if (body['mode'] != 'exchange' or body['sourceMode'] != 'local'
            or len(body['companies']) != 1 or len(body['years']) != 1):
        return False
    year = body['years'][0]
    code, name = re.escape(company['id']), re.escape(company['name'])
    issuer = rf'(?:{name}(?:[（(]{code}[）)])?|{code})'
    value = (rf'(?:请问|查询)?{issuer}\s*{year}\s*年(?:度)?(?:的)?\s*合并(?:口径(?:的)?)?营业收入'
             r'(?:是多少(?:元)?|为多少(?:元)?|多少(?:元)?)')
    precision = r'(?:请)?(?:给出|列出|提供)(?:精确到分的)?(?:人民币)?金额'
    source = (rf'(?:并|同时)?(?:请)?(?:指出|注明|附上)\s*(?:{year}\s*年(?:度)?)?年报(?:中)?的?'
              r'(?:表名[、，,]年度列和原文出处|表名和原文出处|原文出处)')
    tail = rf'(?:[？?，,。；;]\s*{precision})?(?:[？?，,。；;]\s*{source})?'
    return re.fullmatch(value + tail + r'[？?。]?', body['question'].strip(), re.IGNORECASE) is not None


def resolve(root, body, registered_years):
    """Use the registered metric adapter against the selected, verified annual report."""
    company, = body['companies']
    year, = body['years']
    # The existing catalog API takes the registered protocol horizon. Below, the
    # selected document year and observation year must both equal this request.
    scope = FinancialScope(companies=(company,), fiscal_years=tuple(registered_years), as_of=body['asOf'])
    inputs = UnifiedInputs(root, context_profile=REVIEWED_CONTEXT_PROFILE, planning_ingress=QUESTION_TREE_V1,
                           local_companies=[company])
    catalog = inputs.planning_catalog(scope)
    documents = [doc for doc in catalog.documents if doc.reporting_year == year]
    document, = documents
    location, = [loc for loc in catalog.metric_locations
                 if (loc.document_id, loc.fiscal_year, loc.metric_id, loc.statement_scope, loc.unit, loc.column_index)
                 == (document.document_id, year, 'revenue', 'CONSOLIDATED', 'CNY_YUAN', 0)
                 and loc.raw_unit in (None, 'CNY_YUAN') and loc.pdf_page == loc.header_page]

    entries = [entry for entry in inputs.registry['documents']
               if entry['manifest']['document_id'] == document.document_id]
    corpus = ResearchCorpus(inputs.root, {**inputs.registry, 'documents': entries})
    sources = SimpleNamespace(corpus=corpus, material_catalog=inputs.planning_catalog,
                              mapping=inputs.configs['mapping'], dictionary=inputs.configs['dictionary'],
                              by_page={(page.document_id, page.pdf_page): page for page in corpus.pages.values()})
    spec = SimpleNamespace(scope=scope)
    _, proof = read_mapped_metric(sources, spec, location)
    row = proof['row']
    value = Decimal(proof['value'])
    if not value.is_finite() or value != value.quantize(Decimal('0.01')):
        raise ValueError('UNVERIFIED_REVENUE_PRECISION')

    lines = sources.by_page[document.document_id, location.pdf_page].normalized_text.splitlines()
    prior = lines[:row['line_start'] - 1]
    titles = [i for i, line in enumerate(prior, 1)
              if re.fullmatch(r'(?:\d+[、.] *)?' + re.escape(location.table), line)]
    if not titles:
        raise ValueError("UNVERIFIED_REVENUE_TABLE_TITLE")
    header = titles[-1]
    if not all(any(marker in line for line in prior[header - 1:]) for marker in location.header_excerpts):
        raise ValueError('UNVERIFIED_REVENUE_TABLE_WINDOW')
    region, = excerpt(sources, spec, document.document_id, location.pdf_page,
                      header, row['line_end'])['payload']['locators']
    inputs.validate()
    return {'title': document.title, 'table': location.table, 'year': year, 'value': str(value),
            'row': row['text'].split()[0], 'region': region, 'locatorId': location.locator_id,
            'observationId': proof['observation_id'], 'sourceLockSha256': stable_sha256(inputs.lock)}


def publication(name, body, fact):
    if fact is None:
        raise FileNotFoundError(name)
    year, region = fact['year'], fact['region']
    text = (f'{year} 年度合并营业收入为 {Decimal(fact["value"]):,.2f} 元。'
            f'取自《{fact["title"]}》{fact["table"]}的「{year}年度」列和「{fact["row"]}」行。')
    citation = {'number': 1, 'kind': 'EVIDENCE', 'inputs': [], 'regions': [{
        'document': region['document_id'], 'title': fact['title'], 'page': region['pdf_page'],
        'firstLine': region['line_start'],
        'lastLine': region['line_end'], 'text': region['text'], 'documentSha256': region.get('document_sha256')}]}
    return {'runId': name, 'runTitle': run_title(name, body['question']), 'title': f'{year} 年度合并营业收入',
            'question': body['question'], 'scope': {k: body[k] for k in ('companies', 'years', 'asOf')},
            'status': '已发布', 'localRevenue': True, 'limitations': [], 'calculations': [],
            'blocks': [{'id': 'annual-revenue', 'title': '', 'text': text,
                        'spans': [{'display_start': 0, 'display_end': len(text), 'citation_numbers': [1]}]}],
            'citations': [citation],
            'markdown': (f'{text}[1]\n\n[1] {region["document_id"]} · PDF 第 {region["pdf_page"]} 页 · '
                         f'第 {region["line_start"]}–{region["line_end"]} 行。\n')}
