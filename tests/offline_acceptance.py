"""Run local acceptance with bounded paths and no external socket connections.

Usage: python -B tests/offline_acceptance.py --round unique_name
       --artifacts docs/reviews/current_stage tests/context_pipeline
This runner does not authorize model calls; supplier tests must use fake clients.
"""
import argparse
import hashlib
import json
from pathlib import Path
import re
import socket
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'src'))
from finresearch.storage.local_paths import io_path


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--round', required=True)
    parser.add_argument('--artifacts', required=True)
    parser.add_argument('targets', nargs='+')
    args = parser.parse_args(argv)
    if not re.fullmatch(r'[A-Za-z][A-Za-z0-9_]*', args.round):
        parser.error('round must be a safe unique identifier')
    root = io_path(ROOT)
    artifacts = io_path(ROOT / args.artifacts).resolve()
    reviews = root / 'docs/reviews'
    workspaces = root / 'storage/test_workspaces'
    if (not artifacts.is_relative_to(root.resolve())
            or not workspaces.resolve().is_relative_to(root.resolve())
            or not any(artifacts != allowed.resolve() and artifacts.is_relative_to(allowed.resolve())
                       for allowed in (reviews, workspaces))):
        parser.error('artifacts must stay within project reviews or test workspaces')
    workspaces.mkdir(parents=True, exist_ok=True)
    temporary = workspaces / args.round
    cache = workspaces / (args.round + '_cache')
    metadata_path = artifacts / (args.round + '_workspace.json')
    xml_path = artifacts / (args.round + '.xml')
    if temporary.exists() or cache.exists() or metadata_path.exists() or xml_path.exists():
        parser.error('round already exists; no previous evidence may be overwritten')
    artifacts.mkdir(parents=True, exist_ok=True)
    inventory = {p.relative_to(root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
                 for p in (root / 'src').rglob('*.py') if '__pycache__' not in p.parts}
    runs = root / 'storage/pipeline_runs'
    before_runs = {p.name for p in runs.iterdir() if p.is_dir()} if runs.exists() else set()
    connect, connect_ex = socket.socket.connect, socket.socket.connect_ex

    def allow_local(address):
        if isinstance(address, tuple) and address[0] not in {'localhost', '127.0.0.1', '::1'}:
            raise AssertionError('Offline acceptance forbids external socket connections')

    def local_connect(sock, address):
        allow_local(address)
        return connect(sock, address)

    def local_connect_ex(sock, address):
        allow_local(address)
        return connect_ex(sock, address)

    socket.socket.connect, socket.socket.connect_ex = local_connect, local_connect_ex
    code = None
    try:
        import pytest
        code = int(pytest.main([*args.targets, '-q', '--basetemp', str(temporary),
            '--junitxml', str(xml_path), '-o', 'cache_dir=' + str(cache)]))
        return code
    finally:
        socket.socket.connect, socket.socket.connect_ex = connect, connect_ex
        after_runs = {p.name for p in runs.iterdir() if p.is_dir()} if runs.exists() else set()
        with metadata_path.open('x', encoding='utf-8') as stream:
            json.dump({'round': args.round, 'targets': args.targets, 'pytest_exit_code': code,
                'test_workspace': str(temporary), 'source_inventory': inventory,
                'new_pipeline_run_directories': sorted(after_runs - before_runs),
                'external_socket_connections_permitted': False,
                'network_guard_scope': 'THIS_PROCESS_ONLY_CHILD_WORKERS_MUST_USE_LOCAL_FIXTURES'},
                stream, ensure_ascii=False, indent=2)


if __name__ == '__main__':
    raise SystemExit(main())
