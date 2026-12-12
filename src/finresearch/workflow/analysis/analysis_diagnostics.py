"""Observe executed validation boundaries, without repairing or accepting data."""
from contextlib import contextmanager
import hashlib

from pydantic import ValidationError

from finresearch.contracts.context_analysis import (
    AnalysisDiagnostics, DiagnosticIssue, DiagnosticStageResult)
from finresearch.contracts.metrics import stable_sha256

STAGES = ('JSON_SYNTAX', 'WIRE_SHAPE', 'REFERENCE_BINDING',
          'DECISION_CONSISTENCY', 'BUSINESS_CONTRACT', 'ADOPTION_COVERAGE',
          'COMMIT_CONFLICT', 'INTERNAL_ERROR')
# These are existing C1 categories, not new budget-policy or failure-limit keys.
BUDGET_CATEGORY = {
    'JSON_SYNTAX': 'JSON_SCHEMA', 'WIRE_SHAPE': 'JSON_SCHEMA',
    'REFERENCE_BINDING': 'ANALYSIS_CONTRACT',
    'DECISION_CONSISTENCY': 'ANALYSIS_CONTRACT',
    'BUSINESS_CONTRACT': 'ANALYSIS_CONTRACT',
    'ADOPTION_COVERAGE': 'ADOPTION_COVERAGE',
    'COMMIT_CONFLICT': 'ANALYSIS_CONTRACT', 'INTERNAL_ERROR': 'ANALYSIS_CONTRACT',
}
RULES = {'version': 'analysis-diagnostics-1', 'stages': STAGES,
         'budget_mapping': BUDGET_CATEGORY, 'authority': 'EXECUTION_TRACE_ONLY',
         'static_checks': 'SHALLOW_FROZEN_SCHEMA_AND_CREATE_LOCAL_ID_ONLY',
         'semantic_certification': False}


def _pointer(parts):
    return ''.join('/' + str(p).replace('~', '~0').replace('/', '~1') for p in parts)


class DiagnosticTrace:
    """One raw receipt. Repeated normalization checks retain prior failures.

    Only known raw-field KeyErrors at WIRE_SHAPE are model-shape failures.
    KeyErrors elsewhere and unexpected exceptions remain internal failures.
    Issue records contain paths/types, never raw source text or exception input.
    """
    def __init__(self, packet_sha256, raw_text, receipt_sha256):
        self.packet_sha256 = packet_sha256
        self.raw_sha256 = hashlib.sha256(raw_text.encode('utf-8')).hexdigest()
        self.receipt_sha256 = receipt_sha256
        self.status = {stage: 'NOT_EXECUTED' for stage in STAGES}
        self.issues = {stage: [] for stage in STAGES}
        self.primary = None
        self._last_exception = None
        self.static_issues = []

    def inspect_wire(self, data, schema):
        """Supplementary independent observations, never acceptance decisions.

        Inspect only explicitly frozen required/extra fields on known wire
        objects plus CREATE's decoder-required ID. No schema coercion, graph
        reconstruction or semantic validation is performed here.
        """
        if not isinstance(data, dict):
            return
        definitions = schema.get('$defs', {})
        def issue(path, code, rule='C4.STATIC_SCHEMA'):
            value = DiagnosticIssue(stage='WIRE_SHAPE', code=code,
                json_path=_pointer(path), exception_type='StaticObservation',
                rule_id=rule, origin='STATIC_INSPECTION')
            if value not in self.static_issues:
                self.static_issues.append(value)
        def inspect(value, definition, path):
            if not isinstance(value, dict):
                return
            for key in definition.get('required', ()):
                if key not in value:
                    issue((*path, key), 'missing')
            if definition.get('additionalProperties') is False:
                for key in sorted(set(value) - set(definition.get('properties', {}))):
                    issue((*path, key), 'extra_forbidden')
        inspect(data, schema, ())
        proposal = data.get('proposal')
        inspect(proposal, definitions.get('AnalysisProposalQuality', {}), ('proposal',))
        mutations = proposal.get('mutations', ()) if isinstance(proposal, dict) else ()
        if isinstance(mutations, list):
            for index, mutation in enumerate(mutations):
                path = ('proposal', 'mutations', index)
                inspect(mutation, definitions.get('RecordMutationQuality', {}), path)
                if isinstance(mutation, dict) and mutation.get('operation') == 'CREATE' and 'local_id' not in mutation:
                    issue((*path, 'local_id'), 'missing', 'C4.DECODER.CREATE_REQUIRED')
        for key, definition in [('answer_item_evaluations', 'AnswerItemEvaluation'),
                                ('evidence_uses', 'EvidenceUse'), ('finding_boundaries', 'FindingBoundary')]:
            values = data.get(key, ())
            if isinstance(values, list):
                for index, value in enumerate(values):
                    inspect(value, definitions.get(definition, {}), (key, index))

    def passed(self, stage):
        if self.status[stage] != 'FAIL':
            self.status[stage] = 'PASS'

    def failed(self, stage, exc, path=()):
        if self._last_exception is exc:
            return
        self._last_exception = exc
        if (isinstance(exc, KeyError) and stage != 'WIRE_SHAPE'
                or not isinstance(exc, (ValueError, TypeError, KeyError, ValidationError))):
            stage = 'INTERNAL_ERROR'
        self.status[stage] = 'FAIL'
        if self.primary is None:
            self.primary = stage
        from finresearch.workflow.choices.context_wire import WireShapeError, WireBindingError
        if isinstance(exc, WireShapeError):
            errors = exc.issues
        elif isinstance(exc, WireBindingError):
            errors = [(exc.path, exc.code)]
        elif isinstance(exc, ValidationError):
            errors = [(tuple(e['loc']), e['type']) for e in exc.errors(
                include_input=False, include_context=False, include_url=False)]
        else:
            suffix = (exc.args[0],) if stage == 'WIRE_SHAPE' and isinstance(exc, KeyError) and exc.args else ()
            errors = [(suffix, 'required_field' if suffix else type(exc).__name__)]
        for suffix, code in errors:
            issue = DiagnosticIssue(stage=stage, code=code,
                json_path=_pointer((*path, *suffix)), exception_type=type(exc).__name__,
                rule_id='C4.' + stage)
            if issue not in self.issues[stage]:
                self.issues[stage].append(issue)

    def report(self, *, accepted):
        return AnalysisDiagnostics(rules_sha256=stable_sha256(RULES),
            packet_sha256=self.packet_sha256, raw_response_sha256=self.raw_sha256,
            receipt_sha256=self.receipt_sha256,
            stages=tuple(DiagnosticStageResult(stage=s, status=self.status[s],
                issues=tuple(self.issues[s])) for s in STAGES),
            static_issues=tuple(self.static_issues),
            business_accepted=accepted,
            budget_category=BUDGET_CATEGORY[self.primary] if self.primary else None)


@contextmanager
def diagnostic_scope(trace, stage, path=()):
    """Disabled for receipt/proof replay unless explicitly requested by caller."""
    try:
        yield
    except Exception as exc:
        if trace is not None:
            trace.failed(stage, exc, path)
        raise
    else:
        if trace is not None:
            trace.passed(stage)
