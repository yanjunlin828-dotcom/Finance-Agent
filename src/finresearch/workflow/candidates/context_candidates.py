"""Capture candidates at the original compiler boundary; original C4 still stops.

The only independent checks reuse the existing finite membership binder. Graph
edges are declared dependencies, not proof of valid closure or future reuse.
Raw replies stay in the original reliable receipt. No repair or model call.
"""
import hashlib
import json
from types import SimpleNamespace
from collections import defaultdict, deque
from finresearch.contracts.context_candidates import (
    VERSION, SHARED_VERSION, PURPOSE_SHARED_VERSION, PurposeSharedCandidateRecord, CandidateBinding, CandidateRecord, SharedCandidateRecord,
    parse_candidate_record, CandidateUnit, CandidateCheck, CandidateObservation,
    CandidateUnitAssessment, CandidateAssessment)
from finresearch.contracts.context_choices import INTENT, PURPOSE_POLICY
from finresearch.contracts.context_shared_choices import WIRE as SHARED_WIRE, shared_response_model
from finresearch.contracts.metrics import stable_sha256
from finresearch.storage.research_store_v2 import encoded
from finresearch.storage.session_store import UnsafeResume, task_lock
from finresearch.workflow.choices.context_choices import _bind_verified_choices, purpose_selection_members
from finresearch.workflow.orchestration.session_executor import atomic_artifact

RULES = {'version': VERSION, 'checks': 'EXISTING_FINITE_MEMBERSHIP_ONLY',
         'dependencies': 'EXPLICIT_REFERENCES_AND_CONTAINMENT', 'reuse_authorized': False}
SHARED_RULES = {**RULES, 'version': SHARED_VERSION,
    'fact_symbols': 'EXACT_C3_FACT_DIRECTORY_WITH_EXPLICIT_RAW_DEFINITIONS'}
PURPOSE_SHARED_RULES = {**SHARED_RULES, 'version': PURPOSE_SHARED_VERSION, 'adoption_policy': PURPOSE_POLICY}
ASSESSMENT_RULES = {'version': 'context-candidate-assessment-1',
    'authority': 'ACTUAL_FINITE_CHECK_IMPACT_ONLY', 'unexecuted_business_checks': 'PENDING_NOT_PASS',
    'propagation': 'REVERSE_DECLARED_DEPENDENCIES', 'reuse_authorized': False}


def assess_candidate(record):
    """Propagate existing failed checks, without another business validator.

    PENDING means safe to inspect further, never that the unit is correct.
    Unresolved/cyclic declarations cannot become a usable partial result.
    """
    record = parse_candidate_record(record.model_dump(mode='json'))
    rows = assess_dependency_units(record.units,record.container_state)
    rules_sha = stable_sha256(ASSESSMENT_RULES)
    identity = {'candidate_id': record.candidate_id, 'candidate_sha256': record.digest, 'rules_sha256': rules_sha}
    return CandidateAssessment(assessment_id='candidate-assessment-' + stable_sha256(identity)[:40],
        **identity, units=rows)


def assess_dependency_units(declared_units,container_state):
    """Finite graph checks only, also usable by explicit derived compiler views."""
    units = {u.unit_id: u for u in declared_units}
    if len(units)!=len(declared_units) or any(not set(u.dependencies)<=set(units) for u in declared_units):
        raise ValueError('Dependency assessment requires unique units and exact internal edges')
    own, causes, status = {}, {}, {}
    incoming, remaining = defaultdict(set), {}
    for identifier, unit in units.items():
        failed = [c for c in unit.checks if c.status == 'FAIL']
        own[identifier] = ('FAILED_MEMBERSHIP' if failed else
            'UNRESOLVED_DECLARATIONS' if unit.unresolved_declarations else None)
        causes[identifier] = {identifier} if own[identifier] else set()
        remaining[identifier] = len(unit.dependencies)
        for dependency in unit.dependencies:
            incoming[dependency].add(identifier)
    pending = deque(sorted(i for i, degree in remaining.items() if degree == 0))
    while pending:
        identifier = pending.popleft()
        status[identifier] = own[identifier] or ('BLOCKED_DEPENDENCY' if causes[identifier] else 'PENDING_VALIDATION')
        for consumer in sorted(incoming[identifier]):
            causes[consumer].update(causes[identifier])
            remaining[consumer] -= 1
            if remaining[consumer] == 0:
                pending.append(consumer)
    unresolved = set(units) - set(status)
    for identifier in unresolved:
        status[identifier] = own[identifier] or 'BLOCKED_GRAPH'
        causes[identifier].update(d for d in units[identifier].dependencies if d in unresolved)
    if container_state != 'BOUND_SHAPE_AND_CATALOG':
        status = dict.fromkeys(units, 'BLOCKED_CONTAINER')
    rows = []
    for unit in sorted(declared_units, key=lambda u: u.json_path):
        failed = [c for c in unit.checks if c.status == 'FAIL']
        rows.append(CandidateUnitAssessment(unit_id=unit.unit_id, json_path=unit.json_path, body_sha256=unit.body_sha256,
            status=status[unit.unit_id], own_failure_paths=tuple(sorted(c.json_path for c in failed)),
            own_failure_codes=tuple(sorted({c.error_code for c in failed} |
                ({'UNRESOLVED_DECLARATION'} if unit.unresolved_declarations else set()))),
            blocking_unit_ids=tuple(sorted(causes[unit.unit_id])),
            eligible_for_further_validation=status[unit.unit_id] == 'PENDING_VALIDATION'))
    return tuple(rows)


def _objects(value):
    if isinstance(value, dict):
        yield value
        for child in value.values():
            yield from _objects(child)
    elif isinstance(value, list):
        for child in value:
            yield from _objects(child)


def choice_dependency_graph(context, catalog, response, namespace):
    """Pure explicit-choice graph, with no receipt, record or execution authority.

    Real candidates use their original candidate ID as namespace. Derived repair
    compositions use an explicit derived namespace and never fabricate a receipt.
    """
    shared = response.wire_contract == SHARED_WIRE
    facts = None
    if response.catalog_sha256 != catalog.digest:
        raise UnsafeResume('Dependency graph uses another choice catalog')
    if shared:
        from finresearch.workflow.choices.context_shared_choices import _fact_catalog
        facts = _fact_catalog(context, catalog)
        if response.fact_catalog_sha256 != facts.digest:
            raise UnsafeResume('Dependency graph uses another shared fact catalog')
    candidate_id = namespace
    raw = response.model_dump(mode='json')
    rows, local, revised, actions, fact_units = [], defaultdict(list), defaultdict(list), defaultdict(list), {}

    def add(path, body, kind):
        row = {'path': path, 'body': body, 'kind': kind,
               'id': 'unit-' + stable_sha256({'candidate': candidate_id, 'path': path})[:40], 'children': []}
        rows.append(row)
        return row

    if shared:
        for symbol, definition in sorted(raw['source_facts'].items()):
            from finresearch.workflow.choices.context_shared_choices import _pointer
            row = add('/source_facts/' + _pointer(symbol), definition, 'SHARED_FACT_' + definition['operation'])
            row['fact_symbol'] = symbol
            fact_units[symbol] = row['id']
            if definition['operation'] == 'REVISE':
                target = definition['reference_choice_id']
                actions[target].append(row['id'])
                revised[target].append(row['id'])
    for index, mutation in enumerate(raw['mutations']):
        path = '/mutations/' + str(index)
        row = add(path, mutation, mutation['operation'])
        if mutation['operation'] == 'CREATE':
            local[mutation['local_id']].append(row['id'])
        else:
            actions[mutation['reference_choice_id']].append(row['id'])
            if mutation['operation'] == 'REVISE':
                revised[mutation['reference_choice_id']].append(row['id'])
        payload = mutation.get('payload', {})
        for j, value in enumerate(payload.get('inputs', [])):
            child = add(path + '/payload/inputs/' + str(j) + '/fact', value['fact'], value['fact']['kind'])
            row['children'].append(child['id'])
    for field in ('items', 'needs', 'need_evaluations', 'extra_relations'):
        for index, body in enumerate(raw[field]):
            row = add('/' + field + '/' + str(index), body, field)
            if field == 'items':
                for j, finding in enumerate(body['findings']):
                    child = add(row['path'] + '/findings/' + str(j), finding, 'OWNED_FINDING')
                    row['children'].append(child['id'])
    existing_ids = {r.ref.record_id for r in catalog.references.values()}
    ambiguous = any(len(v) != 1 or key in existing_ids for key, v in local.items()) or any(
        len(v) != 1 for v in revised.values())
    if shared:
        ambiguous = ambiguous or bool(set(local) & set(facts.choices)) or bool(set(fact_units) & existing_ids)

    def membership(path, *, item=None, numbers=(), disclosures=(), card_actions=()):
        value = {'contract_revision': INTENT, 'catalog_sha256': catalog.digest,
            'items': [] if item is None else [{'item_id': item, 'numbers': list(numbers), 'disclosures': list(disclosures)}],
            'card_actions': list(card_actions)}
        rule = 'EXISTING_ACTION_MEMBERSHIP' if card_actions else 'EXISTING_SELECTION_MEMBERSHIP'
        try:
            result = _bind_verified_choices(catalog, value)
        except ValueError:
            return CandidateCheck(json_path=path, rule=rule, status='FAIL', error_code='INVALID_EXPLICIT_CHOICE')
        return CandidateCheck(json_path=path, rule=rule, status='PASS', result=result)

    units = []
    for row in rows:
        body, path = row['body'], row['path']
        checks = []
        if not ambiguous:
            if row['kind'].startswith('SHARED_FACT_'):
                from finresearch.workflow.choices.context_shared_choices import _fact_payload, ChoiceCompileError
                if body['operation'] == 'REVISE':
                    checks.append(membership(path + '/reference_choice_id', card_actions=[{
                        'reference_choice_id': body['reference_choice_id'], 'action': 'REVISE', 'reason': body['relevance']}]))
                try:
                    fact = _fact_payload(facts, row['fact_symbol'], response.source_facts[row['fact_symbol']])
                except ChoiceCompileError as exc:
                    checks.append(CandidateCheck(json_path=exc.path, rule='EXISTING_SELECTION_MEMBERSHIP',
                        status='FAIL', error_code=exc.code))
                else:
                    checks.append(membership(path, item=fact['item_id'],
                        numbers=[{'calculation_choice_id': fact['calculation_choice_id'], 'purpose': fact['purpose']}]
                            if fact['kind'] == 'NUMBER' else (),
                        disclosures=[fact['selection']] if fact['kind'] == 'DISCLOSURE' else ()))
            if row['kind'] in {'KEEP', 'REVISE', 'WITHDRAW'}:
                checks.append(membership(path + '/reference_choice_id', card_actions=[{
                    'reference_choice_id': body['reference_choice_id'], 'action': body['operation'], 'reason': body['reason']}]))
            fact = body.get('payload') if row['kind'] in {'CREATE', 'REVISE'} else body
            fact_path = path + '/payload' if fact is not body else path
            if fact and fact.get('kind') == 'NUMBER':
                checks.append(membership(fact_path, item=fact['item_id'], numbers=[{
                    'calculation_choice_id': fact['calculation_choice_id'], 'purpose': fact['purpose']}]))
            elif fact and fact.get('kind') == 'DISCLOSURE':
                checks.append(membership(fact_path + '/selection', item=fact['item_id'], disclosures=[fact['selection']]))
            if row['kind'] == 'OWNED_FINDING':
                item_index = int(path.split('/')[2])
                for j, adoption in enumerate(body['adoptions']):
                    if adoption['kind'] == 'PURPOSE':
                        selection_path = path + '/adoptions/' + str(j)
                        try:
                            selected = purpose_selection_members(catalog, raw['items'][item_index]['item_id'],
                                response.items[item_index].findings[int(path.split('/')[-1])].adoptions[j].selection)
                            check = CandidateCheck(json_path=selection_path, rule='EXISTING_SELECTION_MEMBERSHIP',
                                status='PASS', result={'numbers': [], 'disclosures': [selected], 'card_actions': []})
                        except ValueError:
                            check = CandidateCheck(json_path=selection_path, rule='EXISTING_SELECTION_MEMBERSHIP',
                                status='FAIL', error_code='INVALID_EXPLICIT_CHOICE')
                        checks.append(check)
                    elif adoption['kind'] == 'SELECTION':
                        checks.append(membership(path + '/adoptions/' + str(j), item=raw['items'][item_index]['item_id'],
                                                 disclosures=[adoption['selection']]))
        dependencies, external, unresolved, selected_sources = set(row['children']), {}, set(), set()
        declarations = list(_objects(body))
        for check in checks:
            if check.result is None:
                continue
            declarations.extend(_objects(check.result))
            for disclosure in check.result['disclosures']:
                selected_sources.update(disclosure['source_choice_ids'])
        for identifier in selected_sources:
            for ref_id in catalog.sources[identifier].reference_choice_ids:
                ref = catalog.references[ref_id].ref.model_dump(mode='json')
                external[stable_sha256(ref)] = ref
        for declaration in declarations:
            kind = declaration.get('kind')
            if shared and kind == 'FACT' and set(declaration) == {'kind', 'fact_choice_id'}:
                symbol = declaration['fact_choice_id']
                if symbol in fact_units:
                    dependencies.add(fact_units[symbol])
                else:
                    unresolved.add('FACT:' + symbol)
            elif kind == 'LOCAL' and set(declaration) == {'kind', 'local_id'}:
                candidates = local.get(declaration['local_id'], ())
                if len(candidates) == 1:
                    dependencies.add(candidates[0])
                else:
                    unresolved.add('LOCAL:' + declaration['local_id'])
            elif kind in {'EXISTING', 'REVISED'} and set(declaration) == {'kind', 'reference_choice_id'}:
                identifier = declaration['reference_choice_id']
                if kind == 'REVISED':
                    targets = revised.get(identifier, ())
                    if len(targets) == 1:
                        dependencies.add(targets[0])
                    else:
                        unresolved.add('REVISED:' + identifier)
                elif identifier not in catalog.references:
                    unresolved.add('EXISTING:' + identifier)
                else:
                    ref = catalog.references[identifier].ref.model_dump(mode='json')
                    external[stable_sha256(ref)] = ref
            elif set(declaration) == {'record_id', 'version', 'kind'}:
                if shared and declaration['record_id'] in fact_units:
                    if kind == 'PHENOMENON' and declaration['version'] == 1:
                        dependencies.add(fact_units[declaration['record_id']])
                    else:
                        unresolved.add('FACT_NATIVE:' + declaration['record_id'])
                    continue
                targets = local.get(declaration['record_id'], ())
                if len(targets) == 1:
                    dependencies.add(targets[0])
                elif targets:
                    unresolved.add('LOCAL:' + declaration['record_id'])
                else:
                    external[stable_sha256(declaration)] = declaration
        units.append(CandidateUnit(unit_id=row['id'], json_path=path, kind=row['kind'], body_sha256=stable_sha256(body),
            dependencies=tuple(sorted(dependencies)), declared_external_refs=tuple(external[k] for k in sorted(external)),
            unresolved_declarations=tuple(sorted(unresolved)), selected_source_choice_ids=tuple(sorted(selected_sources)),
            checks=tuple(checks)))
    return tuple(units), {key: tuple(value) for key, value in sorted(actions.items())}, ambiguous


class CandidateCapture:
    def __init__(self, prepared, receipt):
        self.prepared, self.receipt = prepared, receipt
        self.record = None

    def observe(self, catalog, response):
        """Called only after the original compiler verified the entire catalog."""
        context = self.prepared.context
        if (self.receipt['identity'] != self.prepared.identity.model_dump(mode='json')
                or response.catalog_sha256 != catalog.digest or self.prepared.identity.role != 'ANALYSIS'
                or self.prepared.identity.company_id != catalog.company_id
                or self.prepared.identity.input_revision != context['canonical_packet']['input_revision']):
            raise UnsafeResume('Candidate cannot use a different receipt or source catalog')
        raw_text = self.receipt['response']['raw_text']
        from finresearch.workflow.analysis.context_analysis import _strict_json
        from finresearch.workflow.choices.context_choice_compiler import validate_choice_shape
        shared = response.wire_contract == SHARED_WIRE
        if validate_choice_shape(_strict_json(raw_text), model=shared_response_model(context) if shared else type(response)) != response:
            raise UnsafeResume('Candidate choices differ from the original raw response')
        facts = None
        if shared:
            from finresearch.workflow.choices.context_shared_choices import _fact_catalog
            facts = _fact_catalog(context, catalog)
            if response.fact_catalog_sha256 != facts.digest:
                raise UnsafeResume('Candidate shared facts differ from the original C3 directory')
        binding = CandidateBinding(task_id=context['requirements_binding']['task_id'],
            identity=self.prepared.identity, context_artifact_id=context['artifact_id'],
            context_sha256=stable_sha256(context), source_lock_sha256=context['canonical_packet']['source_lock_sha256'],
            catalog_sha256=catalog.digest, receipt_sha256=stable_sha256(self.receipt),
            raw_response_sha256=hashlib.sha256(raw_text.encode('utf-8')).hexdigest(),
            rules_sha256=stable_sha256((PURPOSE_SHARED_RULES if context.get('analysis_ingress', {}).get('adoption_policy') else SHARED_RULES) if shared else RULES))
        candidate_id = 'candidate-' + stable_sha256(binding.model_dump(mode='json'))[:40]
        units, actions, ambiguous = choice_dependency_graph(context, catalog, response, candidate_id)
        record_type = (PurposeSharedCandidateRecord if context.get('analysis_ingress', {}).get('adoption_policy') else SharedCandidateRecord) if shared else CandidateRecord
        self.record = record_type(candidate_id=candidate_id, binding=binding, parsed_response=response, units=tuple(units),
            container_state='AMBIGUOUS_LOCAL_BINDINGS' if ambiguous else 'BOUND_SHAPE_AND_CATALOG',
            declared_action_targets={key: tuple(value) for key, value in sorted(actions.items())},
            **({'fact_catalog_sha256': facts.digest} if shared else {}))

    def save(self, session, diagnostic):
        if self.record is None:
            return None
        record = self.record
        if (diagnostic['packet_sha256'] != record.binding.identity.packet_sha256
                or diagnostic['receipt_sha256'] != record.binding.receipt_sha256
                or diagnostic['raw_response_sha256'] != record.binding.raw_response_sha256):
            raise UnsafeResume('Candidate observation differs from the original diagnostic receipt')
        observation = CandidateObservation(candidate_id=record.candidate_id,
            candidate_sha256=record.digest, diagnostic_sha256=stable_sha256(diagnostic))
        assessment = assess_candidate(record)
        with task_lock(session.lock_path):
            session._check_inputs()
            if (session.store.task()['manifest']['task_id'] != record.binding.task_id
                    or stable_sha256(session.store.work(record.binding.identity.work_item_id)['receipt']) != record.binding.receipt_sha256):
                raise UnsafeResume('Candidate does not belong to this original task receipt')
            diagnostic_path = session.directory / 'analysis_diagnostics' / (observation.diagnostic_sha256 + '.json')
            if not diagnostic_path.is_file() or json.loads(diagnostic_path.read_text('utf-8')) != diagnostic:
                raise UnsafeResume('Candidate observation requires the original saved diagnostic')
            root = session.directory / 'analysis_candidates'
            atomic_artifact(root / (record.candidate_id + '.json'), encoded(record.model_dump(mode='json')))
            atomic_artifact(root / 'observations' / record.candidate_id / (stable_sha256(observation.model_dump(mode='json')) + '.json'),
                            encoded(observation.model_dump(mode='json')))
            atomic_artifact(root / 'assessments' / record.candidate_id / (assessment.assessment_id + '.json'),
                            encoded(assessment.model_dump(mode='json')))
        # Retain the original candidate and member assessment even if an
        # internal scoped-check defect interrupts this subsequent computation.
        from finresearch.workflow.candidates.context_candidate_validation import validate_candidate_findings
        finding_checks = validate_candidate_findings(record, self.prepared.context, self.receipt)
        with task_lock(session.lock_path):
            session._check_inputs()
            if stable_sha256(session.store.work(record.binding.identity.work_item_id)['receipt']) != record.binding.receipt_sha256:
                raise UnsafeResume('Candidate scoped checks require the same original receipt')
            atomic_artifact(root / 'finding_checks' / record.candidate_id / (finding_checks['validation_id'] + '.json'),
                            encoded(finding_checks))
        from finresearch.workflow.candidates.context_candidate_validation import validate_candidate_items
        item_checks = validate_candidate_items(record, self.prepared.context, self.receipt)
        with task_lock(session.lock_path):
            session._check_inputs()
            if stable_sha256(session.store.work(record.binding.identity.work_item_id)['receipt']) != record.binding.receipt_sha256:
                raise UnsafeResume('Candidate item checks require the same original receipt')
            atomic_artifact(root / 'item_checks' / record.candidate_id / (item_checks['validation_id'] + '.json'),
                            encoded(item_checks))
        return record


def load_candidate(session, assembler, candidate_id):
    """Rebuild from the original registered context/receipt, never an export DB.

    Loading does not authorize reuse, certify observations or change records.
    Dependency freshness and scoped validation belong to the later R3 consumer.
    """
    if not candidate_id.startswith('candidate-') or len(candidate_id) != 50 or any(
            c not in '0123456789abcdef' for c in candidate_id[10:]):
        raise ValueError('Invalid candidate identity')
    with task_lock(session.lock_path):
        if assembler.session is not session:
            raise UnsafeResume('Candidate reader requires the original session assembler')
        assembler.sources.validate_stored_session(session)
        path = session.directory / 'analysis_candidates' / (candidate_id + '.json')
        record = parse_candidate_record(json.loads(path.read_text('utf-8')))
        if record.candidate_id != candidate_id or session.store.task()['manifest']['task_id'] != record.binding.task_id:
            raise UnsafeResume('Candidate task or file identity changed')
        receipt = session.store.work(record.binding.identity.work_item_id)['receipt']
        identity, raw_packet = session.read_packet_artifact(record.binding.identity.work_item_id)
        packet = session.codec.packet.model_validate(raw_packet)
        from finresearch.workflow.analysis.context_analysis import load_context, verify_task_ingress
        context = load_context(session.directory, identity, packet)
        if context is None or identity != record.binding.identity:
            raise UnsafeResume('Candidate does not retain its original registered context identity')
        verify_task_ingress(session.directory, session.store.task()['manifest'], context.get('analysis_ingress'))
        from finresearch.workflow.evidence.context_requirement_store import verify_requirement_binding
        with session.store.transaction() as conn:
            verify_requirement_binding(session.store, conn, packet, context)
        messages = json.loads((session.directory / 'analysis_messages' / (identity.prompt_sha256 + '.json')).read_text('utf-8'))
        if stable_sha256(messages) != identity.prompt_sha256 or messages != context['projection']['messages']:
            raise UnsafeResume('Candidate original messages changed')
    prepared = SimpleNamespace(context=context, identity=identity)
    from finresearch.workflow.analysis.context_analysis import _strict_json
    from finresearch.workflow.choices.context_choice_compiler import validate_choice_shape
    from finresearch.workflow.choices.context_choices import build_choice_catalog
    response = validate_choice_shape(_strict_json(receipt['response']['raw_text']),
        **({'model': shared_response_model(context)} if record.contract_revision in {SHARED_VERSION, PURPOSE_SHARED_VERSION} else {}))
    capture = CandidateCapture(prepared, receipt)
    capture.observe(build_choice_catalog(prepared.context), response)
    if capture.record != record:
        raise UnsafeResume('Candidate differs from original receipt-bound reconstruction')
    return record


def load_candidate_bundle(session, assembler, candidate_id):
    """Read original diagnostic references alongside the reconstructed record."""
    from finresearch.contracts.context_analysis import AnalysisDiagnostics
    record = load_candidate(session, assembler, candidate_id)
    observations = []
    with task_lock(session.lock_path):
        assembler.sources.validate_stored_session(session)
        directory = session.directory / 'analysis_candidates/observations' / candidate_id
        for path in sorted(directory.glob('*.json')):
            row = CandidateObservation.model_validate(json.loads(path.read_text('utf-8')))
            if (row.candidate_id != candidate_id or row.candidate_sha256 != record.digest
                    or path.stem != stable_sha256(row.model_dump(mode='json'))):
                raise UnsafeResume('Candidate observation identity changed')
            diagnostic_path = session.directory / 'analysis_diagnostics' / (row.diagnostic_sha256 + '.json')
            diagnostic = AnalysisDiagnostics.model_validate(json.loads(diagnostic_path.read_text('utf-8')))
            if (stable_sha256(diagnostic.model_dump(mode='json')) != row.diagnostic_sha256
                    or diagnostic.receipt_sha256 != record.binding.receipt_sha256
                    or diagnostic.raw_response_sha256 != record.binding.raw_response_sha256
                    or diagnostic.packet_sha256 != record.binding.identity.packet_sha256):
                raise UnsafeResume('Candidate observation is not the original receipt diagnostic')
            observations.append((row, diagnostic))
    return record, tuple(observations)


def load_candidate_assessment(session, assembler, candidate_id):
    """Read actual failed-check propagation, never grant acceptance or reuse."""
    record, _ = load_candidate_bundle(session, assembler, candidate_id)
    expected = assess_candidate(record)
    path = session.directory / 'analysis_candidates/assessments' / candidate_id / (expected.assessment_id + '.json')
    with task_lock(session.lock_path):
        assembler.sources.validate_stored_session(session)
        actual = CandidateAssessment.model_validate(json.loads(path.read_text('utf8')))
    if actual != expected:
        raise UnsafeResume('Candidate assessment differs from original receipt-bound checks and dependencies')
    return actual
