"""Link only saved, versioned evidence and preview pages from this run."""
from collections import defaultdict
from hashlib import sha256
from io import BytesIO
import re
from threading import Lock

from finresearch.interface import ResearchPipeline

from . import local_results
from .archive import read as read_artifact, run_directory, saved_state, within
from .research_nodes import node_board


def _key(ref):
    if not isinstance(ref, dict):
        return None
    kind, identity, version = ref.get('kind'), ref.get('record_id') or ref.get('recordId'), ref.get('version')
    if not all(isinstance(v, str) and v for v in (kind, identity)) or type(version) is not int:
        return None
    return kind, identity, version


def citation_links(plan, records, versions):
    """Follow observation/calculation inputs back to the exact cited source."""
    inputs = {_key(r['ref']): r['payload'].get('dependencies') or () for r in records if r.get('ref')}
    links = defaultdict(dict)

    def bind(key, refs):
        pending = [_key(ref) for ref in refs]
        while pending:
            ref = pending.pop()
            if ref is None or key in links[ref]:
                continue
            links[ref][key] = dict(zip(('companyId', 'itemId', 'nodeId'), key))
            pending.extend(_key(dep) for dep in inputs.get(ref, ()))

    latest = {}
    for row in versions:
        key = row['companyId'], row['itemId'], row['nodeId']
        if key not in latest or row['inputRevision'] > latest[key]['inputRevision']:
            latest[key] = row
    for key, row in latest.items():
        bind(key, row['sources'])
    for company, review in (plan.get('analysis_leaf_adoption') or {}).items():
        for node, leaf in review.get('leaves', {}).items():
            key = company, leaf.get('answer_item_id'), node
            if key[1] and key not in latest:
                for item in leaf.get('evidence', []):
                    bind(key, item.get('used_refs', ()))

    def lookup(entry):
        refs = [entry.get('ref')] + [r.get('source_ref') for r in entry.get('regions', ())]
        result = {}
        for ref in refs:
            if ref:
                result.update(links.get(_key(ref), {}))
        return list(result.values())

    return lookup


def _locations(root, name):
    if re.fullmatch('research-[a-f0-9]{32}',name):
        from .adaptive.engine import folder, read_json
        task = folder(root,name)/'state.json'
        if task.is_file():
            for p in read_json(task)['proofs'].values():
                if p['api']=='filing':
                    yield dict(document_id=p['document'],document_sha256=p['sha256'],pdf_page=p['row'])
                elif p['api']=='filing_cell':
                    for page in {p['cell']['row'],p['cell'].get('headerPage')} - {None}:
                        yield dict(document_id=p['document'],document_sha256=p['sha256'],pdf_page=page)
                elif p['api']=='web' and p.get('page'):
                    yield dict(document_id=p['document'],document_sha256=p['sha256'],pdf_page=p['page'])
            return
    local = local_results.read_result(root, name)
    if local:
        if local[1]['kind'] == local_results.REVENUE and (fact := local[1].get('fact')):
            yield fact['region']
        return
    directory = run_directory(root, name)
    state = saved_state(directory)
    plan = state.get('planning_tree') or {}
    for row in plan.get('reviewed_execution', ()):
        for read in row.get('actual_reads', ()):
            if read.get('status') != 'FOUND' or not read.get('refs'):
                continue
            proof = read.get('source_verification') or {}
            yield proof.get('row') or proof.get('locator') or {}
            yield from read.get('actual_sources', ())
    # Follow-up reads live in adopted node packets instead of reviewed_execution.
    documents = {doc['document_id']: doc.get('document_sha256')
                 for doc in (plan.get('source_catalog') or {}).get('documents', ())}
    documents.update({r['document_id']: r['receipt']['sha256']
                      for r in plan.get('public_filing_retrieval', ())
                      if r.get('source_confirmed') and r.get('document_id') and r.get('receipt')})
    if documents:
        board = node_board(directory, state, state.get('pending') or {}) or {}
        for extra in board.get('supplements', ()):
            for area in extra['sourceRanges']:
                doc = area['documentId']
                yield {'document_id': doc, 'document_sha256': documents.get(doc), 'pdf_page': area['page']}
    if state['status'] == 'PUBLISHED':
        outputs = ResearchPipeline.read_archive(root, directory)['publication']['outputs']
        for entry in outputs['citation_map.json']['targets']:
            yield from entry.get('regions', entry.get('target', {}).get('locators', ()))


# PDFium cannot be called concurrently from the server's request threads.
_pdf_lock = Lock()


def _render(blob, page):
    import pypdfium2 as pdfium

    with _pdf_lock, pdfium.PdfDocument(blob) as pdf:
        if not 1 <= page <= len(pdf):
            raise FileNotFoundError
        sheet = pdf[page - 1]
        scale = min(2.5, 2000 / max(sheet.get_size()))
        bitmap = sheet.render(scale=scale)
        out = BytesIO()
        bitmap.to_pil().save(out, 'PNG')
        return out.getvalue()


def page_preview(root, name, digest, page):
    for loc in _locations(root, name):
        if (loc.get('document_sha256'), loc.get('pdf_page')) != (digest, page):
            continue
        doc = loc.get('document_id', '')
        if not re.fullmatch(r'[A-Za-z0-9][\w.-]{0,180}', doc):
            continue
        local = root / 'storage/s3/official'
        cache = root / 'storage/public_filings'
        candidates = [(local, local / (doc + '.pdf')), (cache, cache / doc / 'source.pdf')]
        if re.fullmatch(r'research-[a-f0-9]{32}', name):
            task = root / 'storage/pipeline_runs' / name
            candidates.append((task, task / 'research/public_filings' / doc / 'source.pdf'))
            adaptive = root / 'storage/workbench_adaptive' / name
            if (adaptive/'state.json').is_file():
                shared = adaptive.parent / 'filings'
                candidates.append((shared,shared/(digest+'.pdf')))
                for event in read_artifact(adaptive/'state.json')['calls']:
                    if (event.get('sha256')==digest and re.fullmatch('[a-f0-9]{64}',event.get('sourceKey',''))):
                        candidates.append((adaptive,adaptive/'sources'/(event['sourceKey']+'.bin')))
        for folder, pdf in candidates:
            if not within(root, folder) or not within(folder, pdf) or not pdf.is_file():
                continue
            blob = pdf.read_bytes()
            if sha256(blob).hexdigest() == digest:
                return _render(blob, page)
    raise FileNotFoundError('PAGE_NOT_AVAILABLE')
