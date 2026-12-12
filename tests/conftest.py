"""Test-only compatibility for explicitly loaded immutable workflow snapshots.

Production modules use the new packages directly. This installs aliases to current
modules for old relative imports in preserved-source comparison tests; it never
loads archive code or changes historical bytes and is not used by agent.py.
"""
import importlib
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'src'))


def pytest_configure(config):
    import finresearch.workflow as workflow
    for path in sorted((ROOT / 'src/finresearch/workflow').glob('*/*.py')):
        if path.stem == '__init__':
            continue
        canonical = 'finresearch.workflow.' + path.parent.name + '.' + path.stem
        module = importlib.import_module(canonical)
        legacy = 'finresearch.workflow.' + path.stem
        if legacy in sys.modules and sys.modules[legacy] is not module:
            raise RuntimeError('Conflicting preserved workflow import: ' + legacy)
        sys.modules[legacy] = module
        setattr(workflow, path.stem, module)
