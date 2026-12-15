"""Operation-level work and scope checks on the real offline task boundary."""
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest

from finresearch.contracts.planning_tree import QUESTION_TREE_V1
from finresearch.interface.pipeline import ResearchPipeline
from finresearch.workflow.orchestration.context_profiles import CANDIDATE_TREE_ANALYSIS, REVIEWED_CONTEXT_PROFILE

ROOT = Path(__file__).resolve().parents[2]


def test_a_changed_expected_digest_or_new_receipt_invalidates_the_read():
    from hashlib import sha256
    from finresearch.storage.session_store import UnsafeResume
    from finresearch.workflow.orchestration.input_check_scope import static_input_scope
    from finresearch.workflow.orchestration.session_executor import validate_input_lock

    with TemporaryDirectory() as tmp:
        root = Path(tmp)
        config, receipt = 'configs/source.json', 'responses/answer.json'
        for name in (config, receipt):
            (root / name).parent.mkdir()
            (root / name).write_bytes(b'{}')
        locked = dict.fromkeys([config, receipt], sha256(b'{}').hexdigest())
        with static_input_scope():
            validate_input_lock(root, locked)
            with pytest.raises(UnsafeResume):
                validate_input_lock(root, {config: sha256(b'[]').hexdigest()})
            (root / receipt).write_bytes(b'[]')
            with pytest.raises(UnsafeResume):
                validate_input_lock(root, locked)


@pytest.mark.skipif(os.name != 'nt', reason='Exclusive input handles are a Windows optimization')
def test_new_task_reads_static_code_once_then_rechecks_on_next_operation(monkeypatch):
    api = pytest.importorskip('win32api')
    if api.GetVolumeInformation(ROOT.anchor)[-1] != 'NTFS':
        pytest.skip('Input handles require local NTFS')
    reads = []
    original = Path.open

    def count(path, *args, **kwargs):
        if path.name == 'pipeline.py' and path.parent.name == 'interface':
            reads.append(path)
        return original(path, *args, **kwargs)

    runs = ROOT / 'storage/pipeline_runs'
    runs.mkdir(parents=True, exist_ok=True)
    scope = dict(companies=['688082.SH'], fiscal_years=[2023, 2024], as_of='2025-04-30')
    monkeypatch.setattr(Path, 'open', count)
    with TemporaryDirectory(dir=runs) as tmp:
        pipeline = ResearchPipeline.create(ROOT, Path(tmp)/'run',
            dict(question='盛美上海2024年合并营业收入是多少？', request_id='checks', explicit_scope=scope),
            json.loads((ROOT / 'examples/context_pipeline/offline_envelope.json').read_bytes()),
            context_profile=REVIEWED_CONTEXT_PROFILE, planning_ingress=QUESTION_TREE_V1,
            analysis_ingress=CANDIDATE_TREE_ANALYSIS, public_filing_policy=dict(
                document_ids=[], local_document_ids=[], statement_companies=scope['companies'], maximum_requests=2))
        assert len(reads) == 1
        pending = pipeline.advance()['pending']
        assert len(reads) == 2
        pipeline.submit(pending['request_id'], '{}')
        assert len(reads) == 3
        assert ResearchPipeline.open(pipeline.directory).status()['pending']['request_id'] == pending['request_id']
        assert len(reads) == 4
