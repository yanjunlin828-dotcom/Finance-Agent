"""Two allowed paths to one PDF, using a generated single-page test filing."""
import hashlib
import json
from pathlib import Path

from finresearch.ingestion.pdf_pages import PDFPageIngestor
from finresearch.workflow.orchestration.unified_inputs import cached_filing, REMOTE_REGISTRY

ROOT = Path(__file__).resolve().parents[2]


def paper(root):
    entry = json.loads((ROOT / REMOTE_REGISTRY).read_text('utf-8'))['reviewed_remote'][0]
    manifest = entry['manifest']
    pdf = root / manifest['local_path']
    pdf.parent.mkdir(parents=True)
    content = b'BT /F1 12 Tf 20 100 Td (Revenue 100.00) Tj ET'
    data = b'%PDF-1.4\n'
    for i, obj in enumerate([
        b'<< /Type /Catalog /Pages 2 0 R >>',
        b'<< /Type /Pages /Kids [3 0 R] /Count 1 >>',
        b'<< /Type /Page /Parent 2 0 R /MediaBox [0 0 300 200] /Resources << /Font << /F1 5 0 R >> >> /Contents 4 0 R >>',
        b'<< /Length %d >>\nstream\n' % len(content) + content + b'\nendstream',
        b'<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>'], 1):
        data += b'%d 0 obj\n' % i + obj + b'\nendobj\n'
    pdf.write_bytes(data + b'trailer\n<< /Root 1 0 R /Size 6 >>\n%%EOF\n')
    manifest.update(sha256=hashlib.sha256(pdf.read_bytes()).hexdigest(), size_bytes=pdf.stat().st_size, page_count=1)
    snap = PDFPageIngestor(root, pdf.parent, snapshot_prefix='s3').import_document(manifest)
    entry.update(content_checks=[dict(pdf_page=1, excerpts=['Revenue 100.00'])])
    entry['snapshot'].update(snapshot_id=snap.snapshot_id, pages_sha256=snap.pages_sha256, page_count=1,
        pages_path=snap.pages_path.relative_to(root).as_posix(),
        snapshot_manifest_path=snap.snapshot_manifest_path.relative_to(root).as_posix())
    return entry, pdf, snap.pages_path


def test_index_rebuilt_once_from_same_pdf_without_overwriting_or_accepting_changed_original(tmp_path):
    entry, pdf, index = paper(tmp_path)
    assert cached_filing(tmp_path, entry)
    original = index.read_bytes()
    index.write_bytes(b'bad index')
    assert not cached_filing(tmp_path, entry)
    repaired = cached_filing(tmp_path, entry, rebuild=True)
    assert (tmp_path / repaired['snapshot']['pages_path']).read_bytes() == original
    assert index.read_bytes() == b'bad index'
    assert cached_filing(tmp_path, entry) == repaired
    pdf.write_bytes(pdf.read_bytes().replace(b'100.00', b'200.00'))
    assert not cached_filing(tmp_path, entry, rebuild=True)


def test_failure_classification_keeps_diagnostics_and_limits_the_scope():
    from types import SimpleNamespace as Box
    from finresearch.workflow.orchestration.material_executor import MaterialExecutor
    from finresearch.workflow.orchestration.material_outcomes import describe_materials
    for original, category, status in [
        ('PermissionError', 'NOT_AUTHORIZED', 'UNAVAILABLE'),
        ('FileNotFoundError', 'NO_FILE', 'UNAVAILABLE'),
        ('TableContextError', 'TABLE_CONTEXT', 'UNAVAILABLE'),
        ('SourceIdentityError', 'IDENTITY_CONFLICT', 'REQUIRES_NEW_SNAPSHOT'),
        ('TimeoutError', 'TEMPORARY', 'TRANSIENT_FAILURE'),
        ('KeyError', 'READ_ERROR', 'UNAVAILABLE')]:
        tool = MaterialExecutor.__new__(MaterialExecutor)
        tool.session = Box(store=Box(material_failure_type=lambda _: original))
        read = tool._failed_read({})
        assert read['failure_type'] == original and read['status'] == status and not read['records']
        row = dict(need=dict(kind='METRIC'), actual_reads=[read])
        describe_materials(dict(reviewed_execution=[row]))
        assert row['outcome']['issue'] == category and '未披露' not in row['outcome']['detail']


def test_search_does_not_retry_missing_or_forbidden_originals():
    from types import SimpleNamespace as Box
    import pytest
    from finresearch.storage.session_store import TransientReadError
    from finresearch.workflow.orchestration.material_executor import MaterialExecutor
    executor = MaterialExecutor.__new__(MaterialExecutor)
    for error, expected in [(FileNotFoundError, FileNotFoundError), (PermissionError, PermissionError),
                            (TimeoutError, TransientReadError)]:
        def retrieve(*args):
            raise error('offline')
        executor.sources = Box(retriever=Box(retrieve=retrieve))
        with pytest.raises(expected):
            executor._search_text(None, Box(query='营业收入'), Box(model_copy=lambda **_: None), False, {})
