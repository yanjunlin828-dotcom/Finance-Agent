"""A local workbench answer for one explicit consolidated annual revenue value."""
from decimal import Decimal
import re
from types import SimpleNamespace

from finresearch.contracts.metrics import stable_sha256
from finresearch.contracts.planning_tree import QUESTION_TREE_V1
from finresearch.contracts.research_v2 import FinancialScope
from finresearch.interface.http import run_path
from finresearch.retrieval.corpus import ResearchCorpus
from finresearch.storage.local_paths import io_path
from finresearch.storage.session_store import UnsafeResume
from finresearch.workflow.orchestration.context_profiles import REVIEWED_CONTEXT_PROFILE
from finresearch.workflow.orchestration.material_verification import excerpt, read_mapped_metric
from finresearch.workflow.orchestration.session_executor import atomic_artifact, json_text
from finresearch.workflow.orchestration.unified_inputs import UnifiedInputs

from .archive import read, within, run_title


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
    inputs = UnifiedInputs(root, context_profile=REVIEWED_CONTEXT_PROFILE, planning_ingress=QUESTION_TREE_V1)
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


def _path(root, name):
    return io_path(root) / 'storage/workbench_local_revenue' / (name + '.json')


def store_result(root, name, body, fact):
    data = {'kind': 'LOCAL_ANNUAL_REVENUE_1', 'runId': name,
            'requestSha256': stable_sha256(body), 'fact': fact}
    atomic_artifact(_path(root, name), json_text({'sha256': stable_sha256(data), 'result': data}))


def read_result(root, name, body=None):
    if not re.fullmatch('research-[a-f0-9]{32}', name):
        return None
    path = _path(root, name)
    if not path.is_file():
        return None
    if not within(path.parent, path) or run_path(root, name).exists():
        raise UnsafeResume('Local revenue result conflicts with another task location')
    archived = read(path)
    data = archived['result']
    body = body if body is not None else read(io_path(root) / 'storage/workbench_submissions' / (name + '.json'))
    if (archived['sha256'] != stable_sha256(data) or data['kind'] != 'LOCAL_ANNUAL_REVENUE_1'
            or data['runId'] != name or data['requestSha256'] != stable_sha256(body)
            or body['submissionId'] != name.removeprefix('research-') or body['mode'] != 'exchange'
            or body['sourceMode'] != 'local' or len(body['companies']) != 1 or len(body['years']) != 1
            or (data['fact'] is not None and data['fact']['year'] != body['years'][0])):
        raise UnsafeResume('Local revenue result differs from its authorized submission')
    return body, data


def list_results(root):
    parent = _path(root, '').parent
    rows = []
    for file in parent.glob('research-*.json'):
        try:
            item = read_result(root, file.stem)
            if item is not None:
                rows.append({'id': file.stem, 'title': item[0]['question']})
        except (OSError, KeyError, TypeError, ValueError, UnsafeResume):
            continue
    return sorted(rows, key=lambda row: row['id'], reverse=True)


def publication(name, body, fact):
    if fact is None:
        raise FileNotFoundError(name)
    year, region = fact['year'], fact['region']
    text = (f'{year} 年度合并营业收入为 {Decimal(fact["value"]):,.2f} 元。'
            f'取自《{fact["title"]}》{fact["table"]}的「{year}年度」列和「{fact["row"]}」行。')
    citation = {'number': 1, 'kind': 'EVIDENCE', 'inputs': [], 'regions': [{
        'document': region['document_id'], 'page': region['pdf_page'], 'firstLine': region['line_start'],
        'lastLine': region['line_end'], 'text': region['text']}]}
    return {'runId': name, 'runTitle': run_title(name, body['question']), 'title': f'{year} 年度合并营业收入',
            'question': body['question'], 'scope': {k: body[k] for k in ('companies', 'years', 'asOf')},
            'status': '已发布', 'localRevenue': True, 'limitations': [], 'calculations': [],
            'blocks': [{'id': 'annual-revenue', 'title': '', 'text': text,
                        'spans': [{'display_start': 0, 'display_end': len(text), 'citation_numbers': [1]}]}],
            'citations': [citation],
            'markdown': (f'{text}[1]\n\n[1] {region["document_id"]} · PDF 第 {region["pdf_page"]} 页 · '
                         f'第 {region["line_start"]}–{region["line_end"]} 行。\n')}
