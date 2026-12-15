"""Reviewed P1 authority in the original task DB, never reconstructed from JSON.

Only an explicitly selected candidate input profile can initialize these tables,
before any planner packet. The candidate public workflow remains explicit and
offline, without native LIVE/q2 execution or changing an accepted plan. Consumers load the
same frozen snapshot; JSON is a checked, reconstructible export only.
"""
import json
from dataclasses import dataclass

from finresearch.contracts.context_requirements import (
    CompanyRequirementFreeze, ParentRequirementProfile, RunRequirementFreeze, PlanningTemplateFreeze,
    AnalysisRequirementBinding)
from finresearch.contracts.metrics import stable_sha256
from finresearch.contracts.context_requirements import EVIDENCE_PREPARATION
from finresearch.storage.research_store_v2 import CommitConflict, encoded
from finresearch.storage.session_store import UnsafeResume, task_lock
from finresearch.workflow.evidence.context_requirements import compile_requirements, compile_execution_plan, compile_planning_needs
from finresearch.workflow.orchestration.quality_planning import read_key
from finresearch.workflow.orchestration.session_executor import atomic_artifact
from finresearch.workflow.orchestration.unified_inputs import REVIEWED_CONTEXT_PROFILE, DEFAULT_CONTEXT_PROFILE, PROFILE_PROTOCOLS

_TABLES = frozenset({'context_requirement_authority', 'context_company_requirements',
                     'context_run_requirements', 'context_parent_templates'})


@dataclass(frozen=True)
class RequirementSnapshot:
    companies: tuple[CompanyRequirementFreeze, ...]
    run: RunRequirementFreeze | None
    planning: PlanningTemplateFreeze | None = None

    def analysis_binding(self, company):
        if self.run is None:
            raise ValueError('ALL_COMPANY_REQUIREMENTS_REQUIRED')
        frozen = next((c for c in self.companies if c.company_id == company), None)
        if frozen is None:
            raise ValueError('No frozen requirements for the requested company')
        run = self.run
        return AnalysisRequirementBinding(task_id=run.task_id, company_id=company,
            spec_sha256=run.spec_sha256, source_lock_sha256=run.source_lock_sha256,
            accepted_plan_sha256=run.accepted_plan_sha256, run_sha256=run.digest,
            planning_templates_sha256=run.planning_templates_sha256,
            authority_identity_sha256=run.authority_identity_sha256,
            company_freeze_sha256=run.company_freezes[company], compiled=frozen.compiled,
            activation_plan=frozen.activation_plan,
            amount_plan=frozen.reference_artifact.get('amount_plan'),
            writer_facts=frozen.reference_artifact.get('writer_facts', ()),
            scope_reviews=frozen.reference_artifact.get('scope_reviews', ()))

    @property
    def execution_needs(self):
        if self.run is None:
            raise ValueError('ALL_COMPANY_REQUIREMENTS_REQUIRED')
        by_id = {n.local_id: n for c in self.companies
                 for n in (*c.execution.base_needs, *c.execution.planned_needs)}
        return (tuple(by_id[i] for i in self.run.base_need_ids),
                tuple(by_id[i] for i in self.run.planned_need_ids))

    @property
    def material_calculation_slots(self):
        """Mandatory frozen bindings only; optional children cannot block a parent."""
        slots = {(c.company_id, r.requirement_id): set()
                 for c in self.companies for r in c.compiled.parent_resolutions}
        for c in self.companies:
            for calculation in c.compiled.calculations:
                for binding in calculation.bindings:
                    if binding.mandatory:
                        slots[c.company_id, binding.parent_requirement_id].add(calculation.calculation_slot)
        return {k: tuple(sorted(v)) for k, v in slots.items()}


class ContextRequirementStore:
    def __init__(self, session, sources):
        self.session = session
        self.sources = getattr(sources, 'requirement_sources', sources)
        self.inputs = sources.inputs
        self.export_root = session.directory / 'context_requirements'

    def _identity(self, task):
        manifest = task['manifest']
        if (self.session.source_root != self.inputs.root
                or self.inputs.context_profile != REVIEWED_CONTEXT_PROFILE
                or self.session.runtime.live_enabled
                or self.session.codec.revision != 'unified_quality_1'
                or manifest['input_lock'] != self.inputs.lock):
            raise UnsafeResume('Reviewed authority requires explicit candidate inputs and offline q1')
        return authority_identity(manifest)

    @classmethod
    def initialize(cls, session, sources):
        """Explicit new-task action only. Opening never calls this method."""
        self = cls(session, sources)
        with task_lock(session.lock_path):
            session._check_inputs(allow_planning=True)
            task = session.store.task()
            identity = self._identity(task)
            with session.store.transaction() as conn:
                tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                if tables & _TABLES:
                    raise UnsafeResume('Requirement authority already exists or is incomplete; do not initialize')
                if self._receipts(conn, 'CONTEXT_REQUIREMENTS_INITIALIZED'):
                    raise UnsafeResume('Original authority initialization receipt exists; do not recreate lost tables')
                if (task['manifest']['spec'] is not None
                        or session.store._revision(conn) != 0
                        or conn.execute('SELECT 1 FROM packet_manifest').fetchone()
                        or conn.execute('SELECT 1 FROM material_meter').fetchone()
                        or conn.execute('SELECT 1 FROM record_version').fetchone()):
                    raise UnsafeResume('Requirement authority must be initialized before planning packets or research')
                conn.execute('CREATE TABLE context_requirement_authority (id INTEGER PRIMARY KEY CHECK(id=1), payload TEXT NOT NULL, digest TEXT NOT NULL)')
                conn.execute('CREATE TABLE context_company_requirements (company TEXT PRIMARY KEY, payload TEXT NOT NULL, digest TEXT NOT NULL)')
                conn.execute('CREATE TABLE context_run_requirements (id INTEGER PRIMARY KEY CHECK(id=1), payload TEXT NOT NULL, digest TEXT NOT NULL)')
                conn.execute('CREATE TABLE context_parent_templates (id INTEGER PRIMARY KEY CHECK(id=1), payload TEXT NOT NULL, digest TEXT NOT NULL)')
                conn.execute('INSERT INTO context_requirement_authority VALUES(1,?,?)',
                             (encoded(identity), stable_sha256(identity)))
                session.store._emit(conn, {'event': 'CONTEXT_REQUIREMENTS_INITIALIZED',
                    'revision': 0, 'key': stable_sha256(identity)})
        return self

    @classmethod
    def _check_authority(cls, conn, identity):
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not _TABLES <= tables:
            raise UnsafeResume('Original requirement authority tables missing; exports cannot restore authority')
        row = conn.execute('SELECT payload,digest FROM context_requirement_authority WHERE id=1').fetchone()
        if row is None or cls._decode(row) != identity:
            raise UnsafeResume('Original requirement authority identity missing or changed')
        receipts = cls._receipts(conn, 'CONTEXT_REQUIREMENTS_INITIALIZED')
        if len(receipts) != 1 or receipts[0].get('key') != stable_sha256(identity):
            raise UnsafeResume('Original authority initialization receipt missing or changed')

    @staticmethod
    def _receipts(conn, event):
        return [value for row in conn.execute('SELECT payload FROM event')
                if (value := json.loads(row[0])).get('event') == event]

    @staticmethod
    def _decode(row):
        try:
            value = json.loads(row[0])
            if stable_sha256(value) != row[1]:
                raise UnsafeResume('Requirement authority row digest changed')
            return value
        except (ValueError, TypeError) as exc:
            raise UnsafeResume('Requirement authority row is corrupt') from exc

    @staticmethod
    def sorted_profiles(profiles):
        return tuple(sorted((ParentRequirementProfile.model_validate(p) for p in profiles),
                            key=lambda p: (p.company_id, p.requirement_id)))

    def check_initialized(self):
        identity = self._identity(self.session.store.task())
        with self.session.store.transaction() as conn:
            self._check_authority(conn, identity)

    def _planning_needs(self, spec, proposal, profiles, tree):
        text = self.inputs.path(self.inputs.config_paths['protocol']).read_bytes().decode('utf-8')
        return compile_planning_needs(spec, proposal, profiles, self.inputs.protocol, protocol_text=text,
            allow_single_value=self.inputs.planning_ingress is not None, additional_companies=self.inputs.additional_companies,
            material_scope=tree.material_review_scope if tree is not None else None,
            unmapped_background_parents=tree.unmapped_optional_background_parents if tree is not None else (),
            unqueried_disclosures=tree.unqueried_disclosures if tree is not None else ())

    def _parent_templates(self, conn, identity, spec, proposal, tree):
        row = conn.execute('SELECT payload,digest FROM context_parent_templates WHERE id=1').fetchone()
        receipts = self._receipts(conn, 'CONTEXT_PARENT_TEMPLATES_FROZEN')
        if row is None:
            if receipts:
                raise UnsafeResume('Original planning template freeze missing; do not rebuild it')
            return None
        try:
            freeze = PlanningTemplateFreeze.model_validate(self._decode(row))
            if (len(receipts) != 1 or receipts[0].get('key') != row[1]
                    or freeze.task_id != identity['task_id'] or freeze.spec_sha256 != spec.digest
                    or freeze.goal_version != spec.goal_version
                    or freeze.source_lock_sha256 != identity['source_lock_sha256']
                    or freeze.protocol_sha256 != self.inputs.protocol_sha256
                    or freeze.planning_proposal_sha256 != stable_sha256(proposal.model_dump(mode='json'))):
                raise ValueError('Planning freeze identity differs')
            base, planned = self._planning_needs(spec, proposal, freeze.parent_profiles, tree)
            if freeze.base_needs != base or freeze.planned_needs != planned:
                raise ValueError('Planning freeze cannot be reproduced')
        except (ValueError, KeyError, TypeError) as exc:
            raise UnsafeResume('Original planning template freeze cannot be verified') from exc
        return freeze

    def parent_templates(self, spec, proposal):
        """Immutable read, also callable while the planner holds executor.lock."""
        self.session._check_inputs(allow_planning=True)
        identity = self._identity(self.session.store.task())
        tree = self.session.store.planning_tree() if self.inputs.planning_ingress is not None else None
        with self.session.store.transaction() as conn:
            self._check_authority(conn, identity)
            return self._parent_templates(conn, identity, spec, proposal, tree)

    def freeze_parent_templates(self, spec, proposal, profiles, expected_state_sha256):
        """Trusted planner caller holds executor.lock across freeze and accept.

        A crash after this transaction leaves POST_INPUT and the same immutable
        freeze. Retrying accepts it without another receipt, call, or template.
        """
        self.session._check_inputs(allow_planning=True)
        task = self.session.store.task()
        identity = self._identity(task)
        state = self.session.store.planning()
        if (task['manifest']['spec'] is not None or state is None or state.phase != 'POST_INPUT'
                or state.reason != 'PARENT_TEMPLATE_REVIEW_REQUIRED'
                or state.digest != expected_state_sha256 or state.proposal != proposal):
            raise CommitConflict('Planning template review does not match the current pending proposal')
        from finresearch.workflow.orchestration.research_planner import ResearchPlanner
        if ResearchPlanner(self.session, self.inputs, requirements=self).candidate_spec(
                proposal, state.resolved_scope) != spec:
            raise CommitConflict('Planning template spec differs from the original pending goal')
        profiles = self.sorted_profiles(profiles)
        tree = self.session.store.planning_tree() if self.inputs.planning_ingress is not None else None
        base, planned = self._planning_needs(spec, proposal, profiles, tree)
        freeze = PlanningTemplateFreeze(task_id=identity['task_id'], goal_version=spec.goal_version,
            spec_sha256=spec.digest, planning_proposal_sha256=stable_sha256(proposal.model_dump(mode='json')),
            reviewed_state_sha256=state.digest, source_lock_sha256=identity['source_lock_sha256'],
            protocol_sha256=self.inputs.protocol_sha256, parent_profiles=profiles,
            base_needs=base, planned_needs=planned)
        data = freeze.model_dump(mode='json')
        with self.session.store.transaction() as conn:
            self._check_authority(conn, identity)
            old = self._parent_templates(conn, identity, spec, proposal, tree)
            if old is not None:
                if old != freeze:
                    raise CommitConflict('Planning template freeze is immutable')
            else:
                if (self.session.store._revision(conn) != 0
                        or conn.execute('SELECT 1 FROM material_meter').fetchone()
                        or conn.execute('SELECT 1 FROM record_version').fetchone()):
                    raise CommitConflict('Planning templates must freeze before material execution')
                conn.execute('INSERT INTO context_parent_templates VALUES(1,?,?)', (encoded(data), stable_sha256(data)))
                self.session.store._emit(conn, {'event': 'CONTEXT_PARENT_TEMPLATES_FROZEN',
                    'revision': 0, 'key': stable_sha256(data)})
        return freeze

    def _context(self):
        task = self.session.store.task()
        if task['manifest']['spec'] is None:
            self.session._check_inputs(allow_planning=True)
        else:
            self.sources.validate_session(self.session)
        return self._accepted_context(task)

    def _accepted_context(self, task):
        identity = self._identity(task)
        state = self.session.store.planning()
        plan = state.accepted if state is not None else None
        proposal = state.proposal if state is not None else None
        if plan is not None:
            if (state.phase != 'ACCEPTED' or proposal is None
                    or plan.spec.model_dump(mode='json') != task['manifest']['spec']):
                raise UnsafeResume('Requirement authority differs from accepted planning state')
        return identity, plan, proposal

    def _compile(self, plan, proposal, company, declarations, profiles, *, evidence_preparation=EVIDENCE_PREPARATION,
                 tree=None):
        from finresearch.workflow.orchestration.context_pipeline import compile_page_requirements
        from finresearch.workflow.evidence.context_activation import build_plan, reviewed_rules_from_declarations
        material_scope = tree.material_review_scope if tree is not None else None
        if material_scope is not None:
            deferred = material_scope.deferred_item_ids
            for declaration in declarations:
                if (declaration.get('required_calculation_slots')
                        or declaration['item_id'] in deferred and (declaration.get('facets') or declaration.get('scope_review'))):
                    raise ValueError('Material-only declarations cannot add calculations or sources for deferred items')
        artifact = compile_page_requirements(self.sources, plan, company, declarations)
        if material_scope is not None:
            artifact['material_review_scope'] = material_scope.model_dump(mode='json')
        profiles = tuple(sorted((ParentRequirementProfile.model_validate(p) for p in profiles),
                                key=lambda p: p.requirement_id))
        text = self.inputs.path(self.inputs.config_paths['protocol']).read_bytes().decode('utf-8')
        compiled = compile_requirements(plan, company, artifact['registry'], self.inputs.protocol,
            stable_sha256(self.inputs.lock), profiles, protocol_text=text, additional_companies=self.inputs.additional_companies,
            material_scope=material_scope)
        if compiled.status == 'REVIEW_REQUIRED':
            raise ValueError('REVIEW_REQUIRED: parent profiles and item requirements must be confirmed before freeze')
        execution = compile_execution_plan(plan, proposal, compiled, self.inputs.protocol, protocol_text=text,
            evidence_preparation=evidence_preparation, material_scope=material_scope,
            unmapped_background_parents=tree.unmapped_optional_background_parents if tree is not None else (),
            unqueried_disclosures=tree.unqueried_disclosures if tree is not None else ())
        activation = build_plan({**artifact['reference_packet'], 'source_lock_sha256': compiled.source_lock_sha256},
            artifact['registry'], reviewed_rules_from_declarations(company, declarations), material_scope=material_scope)
        from finresearch.workflow.evidence.context_derived_amounts import freeze_amount_plan
        amounts = freeze_amount_plan(artifact['reference_packet'], artifact['registry'], declarations,
                                     compiled.source_lock_sha256)
        if amounts is not None:
            artifact['amount_plan'] = amounts.model_dump(mode='json')
        if self.inputs.planning_ingress is not None:
            from finresearch.workflow.orchestration.planning_tree import review_tree_execution, verify_single_value_review
            if tree is None:
                raise UnsafeResume('Missing original tree planning result')
            if any(profile.template == 'SINGLE_VALUE' for profile in profiles):
                if amounts is not None:
                    raise ValueError('单值模板使用该指标的登记取值，不追加独立金额规则')
                verify_single_value_review(tree, artifact['registry'], self.sources.by_page)
            execution = review_tree_execution(execution, tree, artifact['registry'], declarations, amounts,
                source_pages=self.sources.by_page, row_aliases=self.inputs.protocol.get('reported_amount_row_aliases', {}))
        from finresearch.workflow.writing.context_writer_facts import freeze_facts
        facts = freeze_facts(artifact['registry'], declarations)
        if facts:
            artifact['writer_facts'] = [f.model_dump(mode='json') for f in facts]
        from finresearch.workflow.evidence.context_scope import freeze_scope_reviews
        scopes = freeze_scope_reviews(plan.spec.model_dump(mode='json'), company, declarations)
        if scopes:
            artifact['scope_reviews'] = scopes
        return CompanyRequirementFreeze(company_id=company, reference_artifact=artifact,
            parent_profiles=profiles, compiled=compiled, execution=execution, activation_plan=activation)

    def _run(self, identity, plan, proposal, companies, planning):
        all_base = [n for c in companies for n in c.execution.base_needs]
        all_planned = [n for c in companies for n in c.execution.planned_needs]
        all_needs = [n for c in companies for n in (*c.execution.base_needs, *c.execution.planned_needs)]
        if len({n.local_id for n in all_needs}) != len(all_needs):
            raise ValueError('Run execution need identities collide across companies')
        if len({read_key(n) for n in all_base}) > self.inputs.material_limits.maximum_initial_actions:
            raise ValueError('Combined company execution exceeds the existing initial action envelope')
        base_ids = {n.local_id for n in all_base}
        planned_ids = {n.local_id for n in all_planned}
        deferred = {nid for c in companies if c.execution.tree_review
                    for nid in c.execution.tree_review.deferred_need_ids}
        if (not {n.local_id for n in plan.needs} <= base_ids | deferred
                or not {n.local_id for n in plan.planned_needs} <= planned_ids | deferred):
            raise ValueError('Execution must preserve accepted needs and their preparation pools')
        # Preserve accepted global priority; C2-only dependencies follow in the
        # deterministic company/compiler order. No new allocator or read pool.
        rank = {n.local_id: i for i, n in enumerate((*plan.needs, *plan.planned_needs))}
        order = lambda needs: tuple(n.local_id for n in sorted(needs,
            key=lambda n: rank.get(n.local_id, len(rank))))
        return RunRequirementFreeze(task_id=identity['task_id'], goal_version=plan.spec.goal_version,
            spec_sha256=plan.spec.digest, accepted_plan_sha256=stable_sha256(plan.model_dump(mode='json')),
            original_proposal_sha256=stable_sha256(proposal.model_dump(mode='json')),
            source_lock_sha256=identity['source_lock_sha256'], authority_identity_sha256=stable_sha256(identity),
            planning_templates_sha256=stable_sha256(planning.model_dump(mode='json')),
            base_need_ids=order(all_base), planned_need_ids=order(all_planned),
            company_freezes={c.company_id: stable_sha256(c.model_dump(mode='json')) for c in companies})

    def _snapshot(self, conn, identity, plan, proposal, *, tree=None):
        self._check_authority(conn, identity)
        planning = self._parent_templates(conn, identity, plan.spec, proposal, tree) if plan is not None else None
        if plan is not None and (planning is None or plan.needs != planning.base_needs
                                 or plan.planned_needs != planning.planned_needs):
            raise UnsafeResume('Accepted plan does not consume its original planning template freeze')
        rows = conn.execute('SELECT company,payload,digest FROM context_company_requirements ORDER BY company').fetchall()
        saved_run = conn.execute('SELECT payload,digest FROM context_run_requirements WHERE id=1').fetchone()
        applicable = tuple(c for c in plan.spec.scope.companies
            if any(c in i.company_ids for i in plan.spec.answer_items)) if plan is not None else ()
        companies = {}
        for company, payload, digest in rows:
            if company not in applicable:
                raise UnsafeResume('Frozen company is outside the accepted applicable scope')
            try:
                saved = CompanyRequirementFreeze.model_validate(self._decode((payload, digest)))
                if saved.parent_profiles != tuple(p for p in planning.parent_profiles if p.company_id == company):
                    raise ValueError('C2 cannot change a planning template')
                rebuilt = self._compile(plan, proposal, company,
                    saved.reference_artifact['declarations'], saved.parent_profiles,
                    evidence_preparation=saved.execution.evidence_preparation, tree=tree)
                if saved.company_id != company or saved != rebuilt:
                    raise ValueError('Frozen compilation differs')
            except (ValueError, KeyError, TypeError) as exc:
                raise UnsafeResume('Company authority cannot be reproduced from frozen inputs') from exc
            companies[company] = saved
        ordered = tuple(companies[c] for c in applicable if c in companies)
        receipts = self._receipts(conn, 'CONTEXT_COMPANY_REQUIREMENTS_FROZEN')
        actual = {c.company_id: stable_sha256(c.model_dump(mode='json')) for c in ordered}
        if len(receipts) != len(actual) or {r.get('action'): r.get('key') for r in receipts} != actual:
            raise UnsafeResume('Original company freeze receipt differs from authority rows')
        run_receipts = self._receipts(conn, 'CONTEXT_RUN_REQUIREMENTS_FROZEN')
        complete = bool(applicable) and len(ordered) == len(applicable)
        if complete:
            expected = self._run(identity, plan, proposal, ordered, planning)
            if (saved_run is None or self._decode(saved_run) != expected.model_dump(mode='json')
                    or len(run_receipts) != 1
                    or run_receipts[0].get('key') != stable_sha256(expected.model_dump(mode='json'))):
                raise UnsafeResume('Original all-company freeze missing or changed; do not rebuild authority')
            return RequirementSnapshot(ordered, expected, planning)
        if saved_run is not None or run_receipts:
            raise UnsafeResume('Run freeze cannot exist before every applicable company is frozen')
        return RequirementSnapshot(ordered, None, planning)

    def _load_locked(self, *, require_complete=True):
        """Caller already holds executor.lock; never acquire it recursively."""
        identity, plan, proposal = self._context()
        return self._snapshot_exports(identity, plan, proposal, require_complete=require_complete)

    def _snapshot_exports(self, identity, plan, proposal, *, require_complete):
        tree = self.session.store.planning_tree() if self.inputs.planning_ingress is not None and plan is not None else None
        with self.session.store.transaction() as conn:
            result = self._snapshot(conn, identity, plan, proposal, tree=tree)
        if require_complete and result.run is None:
            raise ValueError('ALL_COMPANY_REQUIREMENTS_REQUIRED')
        self._exports(result)
        return result

    def load(self, *, require_complete=True):
        with task_lock(self.session.lock_path):
            return self._load_locked(require_complete=require_complete)

    def read_review(self, *, require_complete=True):
        """Read original authority even after cancellation, never grant execution.

        Exports may be restored only from verified original DB records. Normal
        load/register/material/analysis/writer paths retain lifecycle checks.
        """
        with task_lock(self.session.lock_path):
            self.sources.validate_stored_session(self.session)
            identity, plan, proposal = self._accepted_context(self.session.store.task())
            return self._snapshot_exports(identity, plan, proposal, require_complete=require_complete)

    def read_published(self, *, require_complete=True):
        """Verify frozen authority without granting finalized tasks execution."""
        with task_lock(self.session.lock_path):
            self.sources.validate_published_session(self.session)
            identity, plan, proposal = self._accepted_context(self.session.store.task())
            return self._snapshot_exports(identity, plan, proposal, require_complete=require_complete)

    def register(self, company, declarations, parent_profiles):
        """Trusted reviewed registration; last company and run freeze commit together."""
        with task_lock(self.session.lock_path):
            identity, plan, proposal = self._context()
            if plan is None:
                raise ValueError('Accepted planning is required before company registration')
            tree = self.session.store.planning_tree() if self.inputs.planning_ingress is not None else None
            frozen = self._compile(plan, proposal, company, declarations, parent_profiles, tree=tree)
            data = frozen.model_dump(mode='json')
            with self.session.store.transaction() as conn:
                snapshot = self._snapshot(conn, identity, plan, proposal, tree=tree)
                # Validate existing exports before changing authoritative rows.
                # Missing copies may be reconstructed only from this old snapshot.
                self._exports(snapshot)
                if frozen.parent_profiles != tuple(p for p in snapshot.planning.parent_profiles if p.company_id == company):
                    raise CommitConflict('Planning templates are immutable; C2 cannot replace them')
                old = next((c for c in snapshot.companies if c.company_id == company), None)
                if old is not None:
                    if old != frozen:
                        raise CommitConflict('Company requirement freeze is immutable; derive a new task')
                else:
                    # No late registration into a research task, even after damaged metadata.
                    if (self.session.store._revision(conn) != 0
                            or conn.execute('SELECT 1 FROM material_meter').fetchone()
                            or conn.execute('SELECT 1 FROM record_version').fetchone()
                            or any(json.loads(r[0])['identity']['role'] != 'PLANNER'
                                   for r in conn.execute('SELECT payload FROM packet_manifest'))):
                        raise CommitConflict('Requirements must freeze before initial material execution')
                    conn.execute('INSERT INTO context_company_requirements VALUES(?,?,?)',
                                 (company, encoded(data), stable_sha256(data)))
                    self.session.store._emit(conn, {'event': 'CONTEXT_COMPANY_REQUIREMENTS_FROZEN',
                        'revision': 0, 'action': company, 'key': stable_sha256(data)})
                    companies = {c.company_id: c for c in (*snapshot.companies, frozen)}
                    applicable = tuple(c for c in plan.spec.scope.companies
                        if any(c in i.company_ids for i in plan.spec.answer_items))
                    if set(companies) == set(applicable):
                        run = self._run(identity, plan, proposal, tuple(companies[c] for c in applicable), snapshot.planning)
                        conn.execute('INSERT INTO context_run_requirements VALUES(1,?,?)',
                                     (encoded(run.model_dump(mode='json')), stable_sha256(run.model_dump(mode='json'))))
                        self.session.store._emit(conn, {'event': 'CONTEXT_RUN_REQUIREMENTS_FROZEN',
                            'revision': 0, 'key': stable_sha256(run.model_dump(mode='json'))})
                result = self._snapshot(conn, identity, plan, proposal, tree=tree)
            self._exports(result)
            return result

    def _exports(self, snapshot):
        if not self.export_root.resolve().is_relative_to(self.session.directory.resolve()):
            raise UnsafeResume('Requirement export path escaped task directory')
        expected = {c.company_id + '.json': c.model_dump(mode='json') for c in snapshot.companies}
        if snapshot.planning is not None:
            expected['planning.json'] = snapshot.planning.model_dump(mode='json')
        if snapshot.run is not None:
            expected['run.json'] = snapshot.run.model_dump(mode='json')
        existing = list(self.export_root.iterdir()) if self.export_root.exists() else []
        if any(p.name not in expected or not p.is_file() or p.is_symlink() for p in existing):
            raise UnsafeResume('Unexpected requirement export; cannot infer authority from files')
        # Check every present export before reconstructing any missing one.
        for path in existing:
            try:
                if json.loads(path.read_text(encoding='utf-8')) != expected[path.name]:
                    raise ValueError('Changed export')
            except (ValueError, OSError) as exc:
                raise UnsafeResume('Requirement export conflicts with original database') from exc
        for name, value in expected.items():
            path = self.export_root / name
            if not path.exists():
                atomic_artifact(path, encoded(value))


def authority_identity(manifest):
    from finresearch.workflow.orchestration.context_profiles import context_profile
    profile = context_profile(REVIEWED_CONTEXT_PROFILE)
    path = PROFILE_PROTOCOLS[REVIEWED_CONTEXT_PROFILE]
    if (path not in manifest['input_lock']
            or manifest['execution_contract_revision'] != 'unified_quality_1'):
        raise UnsafeResume('Task does not declare the reviewed q1 input profile')
    return {'authority_revision': profile.versions['authority'], 'profile_manifest_sha256': profile.digest,
        'context_profile': REVIEWED_CONTEXT_PROFILE, 'task_id': manifest['task_id'],
        'source_lock_sha256': stable_sha256(manifest['input_lock']),
        'protocol_sha256': manifest['input_lock'][path],
        'execution_contract_revision': manifest['execution_contract_revision'],
        'runtime_sha256': manifest['runtime_sha256']}


def load_execution_requirements(session, sources, plan, *, locked=False):
    """One explicit adapter for material, analysis and author consumers."""
    profile = getattr(sources.inputs, 'context_profile', DEFAULT_CONTEXT_PROFILE)
    if profile == DEFAULT_CONTEXT_PROFILE:
        return None
    if profile != REVIEWED_CONTEXT_PROFILE:
        raise UnsafeResume('Unknown execution requirement profile')
    plan = session.codec.plan.model_validate(plan)
    authority = ContextRequirementStore(session, sources)
    snapshot = authority._load_locked() if locked else authority.load()
    if (snapshot.run.spec_sha256 != plan.spec.digest
            or snapshot.run.accepted_plan_sha256 != stable_sha256(plan.model_dump(mode='json'))):
        raise CommitConflict('Frozen execution does not belong to the exact accepted plan')
    return snapshot


def verify_requirement_binding(store, conn, packet, context):
    """Current DB check inside the original C4 transaction; no nested DB/OS lock.

    Preparation/load already recompile against actual sources. CAS repeats the
    original authority/event/hash chain, never trusts the archive by itself.
    """
    from finresearch.workflow.evidence.context_requirements import bound_analysis_requirements
    manifest = store._task(conn)['manifest']
    bound = bound_analysis_requirements(packet, context)
    if PROFILE_PROTOCOLS[REVIEWED_CONTEXT_PROFILE] not in manifest['input_lock']:
        if bound is not None:
            raise UnsafeResume('Legacy task cannot adopt a reviewed-profile binding')
        return None
    if bound is None:
        raise UnsafeResume('Reviewed analysis requires its original requirement binding')
    identity = authority_identity(manifest)
    S = ContextRequirementStore
    S._check_authority(conn, identity)
    def read(table, cls):
        row = conn.execute(f'SELECT payload,digest FROM {table} WHERE id=1').fetchone()
        if row is None:
            raise UnsafeResume('Original frozen requirement record missing: ' + table)
        return cls.model_validate(S._decode(row))
    planning = read('context_parent_templates', PlanningTemplateFreeze)
    run = read('context_run_requirements', RunRequirementFreeze)
    for event, digest in [('CONTEXT_PARENT_TEMPLATES_FROZEN', stable_sha256(planning.model_dump(mode='json'))),
                          ('CONTEXT_RUN_REQUIREMENTS_FROZEN', run.digest)]:
        receipts = S._receipts(conn, event)
        if len(receipts) != 1 or receipts[0].get('key') != digest:
            raise UnsafeResume('Original requirement freeze receipt missing or changed')
    row = conn.execute('SELECT payload,digest FROM planning_state WHERE id=1').fetchone()
    state = store.codec.planning_state.model_validate(S._decode(row)) if row else None
    if (state is None or state.phase != 'ACCEPTED' or state.accepted.spec != packet.spec
            or stable_sha256(state.accepted.model_dump(mode='json')) != run.accepted_plan_sha256
            or stable_sha256(state.proposal.model_dump(mode='json')) != planning.planning_proposal_sha256
            or state.accepted.needs != planning.base_needs or state.accepted.planned_needs != planning.planned_needs
            or run.planning_templates_sha256 != stable_sha256(planning.model_dump(mode='json'))
            or run.authority_identity_sha256 != stable_sha256(identity)
            or planning.spec_sha256 != run.spec_sha256 or planning.task_id != run.task_id
            or planning.source_lock_sha256 != run.source_lock_sha256
            or planning.protocol_sha256 != packet.spec.protocol_sha256
            or run.original_proposal_sha256 != planning.planning_proposal_sha256
            or run.goal_version != packet.spec.goal_version or planning.goal_version != run.goal_version
            or run.source_lock_sha256 != identity['source_lock_sha256']
            or run.spec_sha256 != packet.spec.digest or run.task_id != identity['task_id']):
        raise UnsafeResume('Analysis requirement authority differs from current accepted planning')
    rows = conn.execute('SELECT company,payload,digest FROM context_company_requirements').fetchall()
    companies, hashes = {}, {}
    for company, payload, digest in rows:
        value = CompanyRequirementFreeze.model_validate(S._decode((payload, digest)))
        if (value.company_id != company or value.compiled.spec_sha256 != run.spec_sha256
                or value.compiled.source_lock_sha256 != run.source_lock_sha256
                or value.compiled.accepted_plan_sha256 != run.accepted_plan_sha256
                or value.compiled.protocol_sha256 != packet.spec.protocol_sha256
                or value.compiled.registry_sha256 != stable_sha256(value.reference_artifact['registry'])
                or value.parent_profiles != tuple(p for p in planning.parent_profiles if p.company_id == company)):
            raise UnsafeResume('Company requirement authority identity changed')
        companies[company], hashes[company] = value, digest
    applicable = tuple(c for c in packet.spec.scope.companies if any(c in i.company_ids for i in packet.spec.answer_items))
    receipts = S._receipts(conn, 'CONTEXT_COMPANY_REQUIREMENTS_FROZEN')
    if (set(companies) != set(applicable) or run.company_freezes != hashes
            or len(receipts) != len(hashes) or {r.get('action'): r.get('key') for r in receipts} != hashes):
        raise UnsafeResume('Analysis requires the original complete company requirement set')
    snapshot = RequirementSnapshot(tuple(companies[c] for c in applicable), run, planning)
    if snapshot.analysis_binding(packet.company_id) != bound:
        raise UnsafeResume('Analysis attachment differs from original SQLite authority')
    return snapshot
