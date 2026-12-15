"""Immutable workbench receipts shared by local calculations and direct filing reads."""
import re
from finresearch.contracts.metrics import stable_sha256
from finresearch.interface.http import run_path
from finresearch.storage.local_paths import io_path
from finresearch.storage.session_store import UnsafeResume
from finresearch.workflow.orchestration.session_executor import atomic_artifact, json_text
from .archive import read, within
from .titles import short_title

REVENUE = 'LOCAL_ANNUAL_REVENUE_1'
SERIES = 'LOCAL_SERIES_1'


def _path(root, name, kind):
    folder = 'workbench_series' if kind == SERIES else 'workbench_local_revenue'
    return io_path(root) / 'storage' / folder / (name + '.json')


def store_result(root, name, body, fact):
    kind = SERIES if body['mode'] == 'series' else REVENUE
    data = {'kind': kind, 'runId': name, 'requestSha256': stable_sha256(body), 'fact': fact}
    atomic_artifact(_path(root, name, kind), json_text({'sha256': stable_sha256(data), 'result': data}))


def read_result(root, name, body=None):
    if not re.fullmatch('research-[a-f0-9]{32}', name):
        return None
    paths = [(k, p) for k in (SERIES, REVENUE) if (p := _path(root, name, k)).is_file()]
    if not paths:
        return None
    kind, path = paths[0]
    if len(paths) != 1 or not within(path.parent, path) or run_path(root, name).exists():
        raise UnsafeResume('Conflicting local result location')
    archived = read(path)
    data = archived['result']
    body = body if body is not None else read(io_path(root) / 'storage/workbench_submissions' / (name + '.json'))
    if (archived['sha256'] != stable_sha256(data) or data['kind'] != kind
            or data['runId'] != name or data['requestSha256'] != stable_sha256(body)
            or body['submissionId'] != name.removeprefix('research-') or body['sourceMode'] != 'local'):
        raise UnsafeResume('Local result differs from its authorized submission')
    if kind == REVENUE:
        if (body['mode'] != 'exchange' or len(body['companies']) != 1 or len(body['years']) != 1
                or (data['fact'] is not None and data['fact']['year'] != body['years'][0])):
            raise UnsafeResume('Local revenue scope changed')
    elif body['mode'] != 'series' or data['fact']['scope'] != body['study']:
        raise UnsafeResume('Local series scope changed')
    return body, data


def list_results(root):
    rows = []
    for kind in (REVENUE, SERIES):
        for file in _path(root, '', kind).parent.glob('research-*.json'):
            try:
                if item := read_result(root, file.stem):
                    rows.append({'id': file.stem, 'title': short_title(item[0]['question']), 'created': file.stat().st_mtime,
                                 'question': item[0]['question'], 'example': kind == SERIES})
            except (OSError, KeyError, TypeError, ValueError, UnsafeResume):
                continue
    return sorted(rows, key=lambda row: row['id'], reverse=True)
