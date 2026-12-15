"""Keep report links and original document pages scoped to the saved run."""
from hashlib import sha256

import pytest


def test_citation_matches_only_adopted_version_and_its_inputs():
    from workbench.sources import citation_links

    ref = {'kind': 'EVIDENCE', 'record_id': 'report:p1', 'version': 1}
    obs = {'kind': 'OBSERVATION', 'record_id': 'sales', 'version': 2}
    records = [{'ref': obs, 'payload': {'dependencies': [ref]}}]
    leaf = {'answer_item_id': 'item', 'evidence': [{'used_refs': [obs]}]}
    plan = {'analysis_leaf_adoption': {'A': {'leaves': {'q': leaf}}}}
    version = {'itemId': 'item', 'companyId': 'B', 'nodeId': 'q', 'inputRevision': 1,
               'sources': [{'kind': 'EVIDENCE', 'recordId': ref['record_id'], 'version': 1}]}
    lookup = citation_links(plan, records, [version, {**version, 'inputRevision': 2, 'sources': []}])
    assert lookup({'ref': ref}) == [{'itemId': 'item', 'companyId': 'A', 'nodeId': 'q'}]
    assert not lookup({'ref': {**ref, 'version': 2}})
    assert not lookup({'ref': {**ref, 'kind': 'OTHER'}})
    assert not lookup({'regions': [{'pdf_page': 1}]})
    assert not lookup({'ref': {'record_id': 'report:p1', 'version': 1}})
    assert not lookup({'ref': {**ref, 'version': True}})
    both = citation_links(plan, records, [version])
    assert {n['companyId'] for n in both({'regions': [{'source_ref': ref}]})} == {'A', 'B'}


def test_page_requires_same_document_bytes_and_reviewed_page(tmp_path, monkeypatch):
    from workbench import sources

    body = b'only an approved file may reach the renderer'
    digest = sha256(body).hexdigest()
    pdf = tmp_path / 'storage/s3/official/doc.pdf'
    pdf.parent.mkdir(parents=True)
    pdf.write_bytes(body)
    loc = {'pdf_page': 3, 'document_id': 'doc', 'document_sha256': digest}
    read = {'status': 'FOUND', 'refs': [{}], 'source_verification': {'row': loc}}
    plan = {'reviewed_execution': [{'actual_reads': [read]}]}
    monkeypatch.setattr(sources, 'run_directory', lambda *_: tmp_path)
    monkeypatch.setattr(sources, 'saved_state', lambda *_: {'planning_tree': plan, 'status': 'AWAITING_RESPONSE'})
    monkeypatch.setattr(sources, '_render', lambda blob, page: (blob, page))
    assert sources.page_preview(tmp_path, 'run', digest, 3) == (body, 3)
    for key, page in [(digest, 2), ('0' * 64, 3)]:
        with pytest.raises(FileNotFoundError):
            sources.page_preview(tmp_path, 'run', key, page)
    read['status'] = 'MISSING'
    with pytest.raises(FileNotFoundError):
        sources.page_preview(tmp_path, 'run', digest, 3)
    read['status'] = 'FOUND'
    pdf.write_bytes(b'different')
    with pytest.raises(FileNotFoundError):
        sources.page_preview(tmp_path, 'run', digest, 3)
    cached = tmp_path / 'storage/public_filings/doc/source.pdf'
    cached.parent.mkdir(parents=True)
    cached.write_bytes(body)
    assert sources.page_preview(tmp_path, 'run', digest, 3) == (body, 3)
    with pytest.raises(FileNotFoundError):
        sources.page_preview(tmp_path, 'run', digest, 4)
