"""Frozen reviewed requirement rules; no model-supplied authority or dispatch."""
from typing import Literal

from pydantic import Field, model_validator

from finresearch.contracts.research_v2 import (
    V2Model, Company, Identifier, Digest, CalculationSlot, VersionRef)
from finresearch.contracts.quality_v1 import MaterialNeedQuality
from finresearch.contracts.metrics import CalculationUnit, stable_sha256
from finresearch.contracts.context_activation import FacetActivationPlan
from finresearch.contracts.derived_amounts import AmountBindingPlan
from finresearch.contracts.context_author import FrozenWriterFact
from finresearch.contracts.planning_tree import TreeExecutionReview

TEMPLATE = Literal['FULL_COMPARISON', 'REVENUE_CHANGE', 'CASH_MATCHING',
                   'RECEIVABLE_RELATION', 'DISCLOSURE_CONTEXT', 'SINGLE_VALUE']
AUTHORITY = Literal['PROTOCOL', 'DEVELOPMENT_REVIEW', 'HUMAN_REGISTERED']
LEGACY_EVIDENCE_PREPARATION = 'registered-required-range-preparation-1'
EVIDENCE_PREPARATION = 'registered-required-range-preparation-2'
LimitedStopReason = Literal['NO_REGISTERED_EXPANSION', 'NO_ACTIONABLE_REGISTERED_READ',
    'USER_REVIEW_STOP_LIMITED', 'NO_PROGRESS_LIMIT', 'MODEL_CALL_LIMIT_WRITER_RESERVED',
    'COST_LIMIT_WRITER_RESERVED', 'ELAPSED_TIME_LIMIT']


class ParentRequirementProfile(V2Model):
    company_id: Company
    requirement_id: Identifier
    spec_sha256: Digest
    template: TEMPLATE
    confirmed: bool = Field(strict=True)
    authority: AUTHORITY
    review_basis_sha256: Digest
    explanation: str = Field(min_length=2)


class PlanningTemplateFreeze(V2Model):
    """Reviewed before AcceptedPlan; no hash dependency on that future object."""
    contract_revision: Literal['context_planning_templates_1'] = 'context_planning_templates_1'
    task_id: Identifier
    goal_version: int = Field(gt=0, strict=True)
    spec_sha256: Digest
    planning_proposal_sha256: Digest
    reviewed_state_sha256: Digest
    source_lock_sha256: Digest
    protocol_sha256: Digest
    parent_profiles: tuple[ParentRequirementProfile, ...] = Field(min_length=1)
    base_needs: tuple[MaterialNeedQuality, ...]
    planned_needs: tuple[MaterialNeedQuality, ...]
    semantic_certification: Literal[False] = False


class RequirementBinding(V2Model):
    parent_requirement_id: Identifier
    item_id: Identifier | None = None
    origin: Literal['PARENT_TEMPLATE', 'ITEM_REQUIREMENT']
    mandatory: bool = Field(strict=True)
    required_writer_use: Literal['VALUE_OR_EXPLICIT_LIMITATION', 'EVIDENCE_ONLY']

    @model_validator(mode='after')
    def correct_owner(self):
        if (self.origin == 'PARENT_TEMPLATE') != (self.item_id is None):
            raise ValueError('Parent and item obligations must retain their own owner')
        return self


class CalculationObligation(V2Model):
    obligation_id: Identifier
    company_id: Company
    calculation_slot: CalculationSlot
    formula_id: str = Field(min_length=1)
    formula_version: str = Field(min_length=1)
    period: tuple[int, int]
    output_unit: CalculationUnit
    bindings: tuple[RequirementBinding, ...] = Field(min_length=1)


class ItemObligation(V2Model):
    company_id: Company
    item_id: Identifier
    parent_requirement_id: Identifier
    evidence_requirement_id: Identifier
    mandatory: bool = Field(strict=True)
    required_facet_ids: tuple[Identifier, ...]
    optional_facet_ids: tuple[Identifier, ...]
    required_calculation_slots: tuple[CalculationSlot, ...]
    assertion_ceiling: str = Field(min_length=2)
    # Conditions remain frozen declarations, not a current activation verdict.
    evidence_requirement_sha256: Digest


class RequirementConflict(V2Model):
    code: Literal['MISSING_PARENT_PROFILE', 'UNCONFIRMED_PROFILE',
                  'UNCONFIRMED_ITEM_REQUIREMENT']
    company_id: Company
    requirement_id: Identifier
    item_id: Identifier | None = None


class ParentResolution(V2Model):
    company_id: Company
    requirement_id: Identifier
    planner_kind: TEMPLATE
    selected_template: TEMPLATE
    legacy_calculation_slots: tuple[CalculationSlot, ...]
    selected_calculation_slots: tuple[CalculationSlot, ...]
    profile_sha256: Digest
    authority: AUTHORITY
    review_basis_sha256: Digest


class CompletionRules(V2Model):
    """Frozen program rules, never a model-supplied permission to omit facts."""
    contract_revision: Literal['context_completion_rules_1'] = 'context_completion_rules_1'
    noncomparable_statuses: tuple[Literal['ZERO_DENOMINATOR'], Literal['NEGATIVE_BASE'], Literal['INCOMPARABLE']] = (
        'ZERO_DENOMINATOR', 'NEGATIVE_BASE', 'INCOMPARABLE')
    calculation_missing_input: Literal['BLOCK'] = 'BLOCK'
    acquired_but_unadopted: Literal['BLOCK'] = 'BLOCK'
    evidence_limited: Literal['ACCEPTED_LIMITED_GAP_AND_PROGRAM_STOP'] = 'ACCEPTED_LIMITED_GAP_AND_PROGRAM_STOP'
    # Existing controller reasons only; NO_ACTIONABLE_GAP model self-evaluation
    # is deliberately not proof of capability/resource exhaustion.
    limited_stop_reasons: tuple[LimitedStopReason, ...] = (
        'NO_REGISTERED_EXPANSION', 'NO_ACTIONABLE_REGISTERED_READ', 'USER_REVIEW_STOP_LIMITED',
        'NO_PROGRESS_LIMIT', 'MODEL_CALL_LIMIT_WRITER_RESERVED', 'COST_LIMIT_WRITER_RESERVED', 'ELAPSED_TIME_LIMIT')


class CompiledRequirements(V2Model):
    contract_revision: Literal['compiled_context_requirements_2'] = 'compiled_context_requirements_2'
    compiler_revision: Literal['reviewed-parent-templates-2'] = 'reviewed-parent-templates-2'
    status: Literal['READY', 'REVIEW_REQUIRED', 'MATERIAL_ONLY']
    material_scope_sha256: Digest | None = Field(default=None, exclude_if=lambda value: value is None)
    company_id: Company
    spec_sha256: Digest
    accepted_plan_sha256: Digest
    source_lock_sha256: Digest
    protocol_sha256: Digest
    policy_sha256: Digest
    registry_sha256: Digest
    calculations: tuple[CalculationObligation, ...]
    items: tuple[ItemObligation, ...]
    parent_resolutions: tuple[ParentResolution, ...]
    conflicts: tuple[RequirementConflict, ...]
    completion_rules: CompletionRules = Field(default_factory=CompletionRules)
    semantic_certification: Literal[False] = False

    @model_validator(mode='after')
    def consistent_status(self):
        if (self.status == 'MATERIAL_ONLY') != (self.material_scope_sha256 is not None):
            raise ValueError('Material-only compilation must bind its original review scope')
        if self.status == 'MATERIAL_ONLY':
            if any(c.code != 'UNCONFIRMED_ITEM_REQUIREMENT' for c in self.conflicts):
                raise ValueError('Material-only compilation cannot waive a parent review conflict')
        elif (self.status == 'READY') != (not self.conflicts):
            raise ValueError('Unreviewed requirements cannot become ready')
        keys = [(i.company_id, i.item_id) for i in self.items]
        if len(set(keys)) != len(keys):
            raise ValueError('Duplicate compiled item')
        slots = [(c.company_id, c.calculation_slot, c.formula_id, c.formula_version,
                  c.period, c.output_unit) for c in self.calculations]
        if len(slots) != len(set(slots)):
            raise ValueError('Shared calculation must retain one obligation with all bindings')
        return self


class CalculationLimitation(V2Model):
    item_id: Identifier
    qualifier_id: Identifier
    node_proof_sha256: Digest


class ObligationFulfillment(V2Model):
    """Current, receipt-backed outcome; never a mutation of the frozen rule."""
    obligation_id: Identifier
    requirements_sha256: Digest
    input_revision: int = Field(ge=0, strict=True)
    disposition: Literal['SATISFIED', 'EXPLICIT_NONCOMPARABLE', 'ALLOWED_LIMITED', 'MISSING', 'INVALID']
    finding_refs: tuple[VersionRef, ...] = ()
    unusable_calculation_refs: tuple[VersionRef, ...] = ()
    limitation_refs: tuple[VersionRef, ...] = ()
    accepted_commit_ids: tuple[Identifier, ...] = ()
    limited_root_proof_sha256: Digest | None = Field(default=None, exclude_if=lambda value: value is None)
    calculation_limitations: tuple[CalculationLimitation, ...] = Field(default=(), exclude_if=lambda v: not v)
    reason: str | None = None
    semantic_certification: Literal[False] = False

    @model_validator(mode='after')
    def evidence_not_self_assertion(self):
        if self.disposition in {'SATISFIED', 'EXPLICIT_NONCOMPARABLE', 'ALLOWED_LIMITED'}:
            limited_basis = self.disposition == 'ALLOWED_LIMITED' and (
                self.limitation_refs or self.limited_root_proof_sha256 or self.calculation_limitations)
            if (not self.finding_refs and not limited_basis) or not self.accepted_commit_ids:
                raise ValueError('A ready disposition requires an accepted finding or verified limitation')
        if self.limited_root_proof_sha256 is not None and (
                self.disposition != 'ALLOWED_LIMITED' or self.finding_refs or self.limitation_refs):
            raise ValueError('A limited root without adopted evidence is not an accepted finding or gap')
        if (any(r.kind not in {'PHENOMENON', 'JUDGMENT'} for r in self.finding_refs)
                or any(r.kind != 'GAP' for r in self.limitation_refs)):
            raise ValueError('Findings and accepted limited-gap references must retain distinct types')
        if self.disposition != 'SATISFIED' and (self.reason is None or len(self.reason.strip()) < 2):
            raise ValueError('A non-complete outcome must preserve a concrete reason')
        if self.disposition == 'EXPLICIT_NONCOMPARABLE' and (
                not self.unusable_calculation_refs or
                any(r.kind != 'CALCULATION' for r in self.unusable_calculation_refs)):
            raise ValueError('Noncomparability must bind the actual unusable calculation')
        return self


class ScopedFulfillment(ObligationFulfillment):
    company_id: Company
    parent_requirement_id: Identifier
    item_id: Identifier | None
    kind: Literal['CALCULATION', 'EVIDENCE_FACET', 'ASSERTION_BOUNDARY']
    calculation_slot: str | None = None
    facet_id: Identifier | None = None
    mandatory: bool = Field(strict=True)
    allowed_claim_handles: tuple[str, ...] = ()
    calculation_refs: tuple[VersionRef, ...] = ()
    number_slot_ids: tuple[Identifier, ...] = ()

    @model_validator(mode='after')
    def scope_shape(self):
        if ((self.kind == 'CALCULATION') != (self.calculation_slot is not None)
                or (self.kind == 'EVIDENCE_FACET') != (self.facet_id is not None)
                or self.kind != 'CALCULATION' and self.item_id is None):
            raise ValueError('Fulfillment must retain its exact calculation/facet/assertion owner')
        if self.limited_root_proof_sha256 is not None and (self.kind == 'CALCULATION'
                or self.allowed_claim_handles or self.calculation_refs or self.number_slot_ids):
            raise ValueError('A limited root cannot stand in for an adopted fact or calculation')
        if self.calculation_limitations and (
                self.kind != 'CALCULATION' or self.disposition != 'ALLOWED_LIMITED'
                or self.allowed_claim_handles or self.calculation_refs or self.number_slot_ids
                or any(self.item_id and x.item_id != self.item_id for x in self.calculation_limitations)):
            raise ValueError('A calculation limitation must retain its own scope and cannot provide a value')
        return self


class ProgramLimitedBoundary(V2Model):
    """Program-derived per-facet stop proof; never accepted from model wire.

    P3 produces this from the actual router/gap path before final STOPPED. A
    legacy model NO_ACTIONABLE_GAP, or a plain LIMITED label, cannot create it.
    The stop-context hash excludes only this derived boundary list, avoiding a
    circular identity. It still binds the actual trace/budget/research result.
    """
    company_id: Company
    item_id: Identifier
    facet_id: Identifier
    gap_ref: VersionRef
    input_revision: int = Field(ge=0, strict=True)
    requirements_sha256: Digest
    source_lock_sha256: Digest
    accepted_commit_id: Identifier
    acceptance_sha256: Digest
    stop_reason: LimitedStopReason
    stop_context_sha256: Digest

    @model_validator(mode='after')
    def limited_gap(self):
        if self.gap_ref.kind != 'GAP':
            raise ValueError('Limited boundary requires an actual accepted GAP reference')
        return self


class RequirementFulfillmentReport(V2Model):
    contract_revision: Literal['context_requirement_fulfillment_1'] = 'context_requirement_fulfillment_1'
    company_id: Company
    run_sha256: Digest
    requirements_sha256: Digest
    input_revision: int = Field(ge=0, strict=True)
    accepted_commit_id: Identifier
    acceptance_sha256: Digest
    stop_sha256: Digest
    outcomes: tuple[ScopedFulfillment, ...]
    parent_statuses: dict[Identifier, Literal['MET', 'LIMITED', 'OPEN', 'INVALID']]
    author_ready: bool
    semantic_certification: Literal[False] = False


class FrozenExecutionPlan(V2Model):
    """Explicit second-layer plan, never substituted into AcceptedPlan.needs."""
    contract_revision: Literal['context_execution_plan_1', 'context_execution_plan_2', 'context_execution_plan_3'] = 'context_execution_plan_2'
    company_id: Company
    spec_sha256: Digest
    accepted_plan_sha256: Digest
    original_proposal_sha256: Digest
    compiled_requirements_sha256: Digest
    base_needs: tuple[MaterialNeedQuality, ...]
    planned_needs: tuple[MaterialNeedQuality, ...]
    evidence_preparation: Literal['registered-required-range-preparation-1', 'registered-required-range-preparation-2'] | None = Field(
        default=None, exclude_if=lambda v: v is None)
    tree_review: TreeExecutionReview | None = Field(default=None, exclude_if=lambda v: v is None)
    semantic_certification: Literal[False] = False

    @model_validator(mode='after')
    def scoped_unique_needs(self):
        if (self.contract_revision != 'context_execution_plan_1') != (self.evidence_preparation is not None):
            raise ValueError('Required range preparation needs its explicit execution revision')
        if (self.contract_revision == 'context_execution_plan_3') != (self.tree_review is not None):
            raise ValueError('A tree execution plan requires frozen planning review bindings')
        needs = (*self.base_needs, *self.planned_needs)
        if (any(n.company_id != self.company_id for n in needs)
                or len({n.local_id for n in needs}) != len(needs)):
            raise ValueError('Compiled execution needs must retain unique company-bound identities')
        if any(n.origin == 'ANALYSIS_GAP' for n in needs):
            raise ValueError('Frozen initial execution cannot impersonate an analysis gap')
        if self.tree_review is not None:
            by_id = {need.local_id: need for need in needs}
            review = self.tree_review
            if (len(review.needs) != len(needs) or {trace.need_id for trace in review.needs} != by_id.keys()
                    or not review.source_constraints.keys() <= by_id.keys()):
                raise ValueError('Tree review must trace every frozen execution need')
            for need_id, source in review.source_constraints.items():
                need = by_id[need_id]
                location = source.metric or source.statement
                if location is not None:
                    if (need.kind, need.company_id, need.metric_id, need.fiscal_year) != (
                            'METRIC', location.company_id, location.metric_id, location.fiscal_year):
                        raise ValueError('Frozen metric constraint does not match its read need')
                elif (need.kind, need.company_id, need.fiscal_year) != (
                        'TEXT_EVIDENCE', source.excerpt.company_id, source.excerpt.reporting_year):
                    raise ValueError('Frozen excerpt constraint does not match its read need')
        return self


class CompanyRequirementFreeze(V2Model):
    """Original reviewed inputs and reproducible outputs in the task database."""
    company_id: Company
    reference_artifact: dict
    parent_profiles: tuple[ParentRequirementProfile, ...]
    compiled: CompiledRequirements
    execution: FrozenExecutionPlan
    activation_plan: FacetActivationPlan

    @model_validator(mode='after')
    def same_company_and_compilation(self):
        scope = self.reference_artifact.get('material_review_scope')
        if self.compiled.status == 'MATERIAL_ONLY':
            if self.execution.tree_review is None or scope is None or stable_sha256(scope) != self.compiled.material_scope_sha256:
                raise ValueError('Material-only freeze requires its original tree review scope')
        elif self.compiled.status != 'READY' or scope is not None:
            raise ValueError('Company requirements are not ready for freeze')
        if (self.company_id != self.compiled.company_id
                or self.company_id != self.execution.company_id
                or self.execution.compiled_requirements_sha256 !=
                    stable_sha256(self.compiled.model_dump(mode='json'))
                or self.activation_plan.spec_sha256 != self.compiled.spec_sha256
                or self.activation_plan.source_lock_sha256 != self.compiled.source_lock_sha256
                or self.activation_plan.registry_sha256 != self.compiled.registry_sha256
                or any(d.company_id != self.company_id for d in self.activation_plan.definitions)):
            raise ValueError('Company freeze requires one reviewed and matching compilation')
        return self


class RunRequirementFreeze(V2Model):
    contract_revision: Literal['context_run_requirements_2'] = 'context_run_requirements_2'
    context_profile: Literal['CONTEXT_PIPELINE_OFFLINE_2'] = 'CONTEXT_PIPELINE_OFFLINE_2'
    task_id: Identifier
    goal_version: int = Field(gt=0, strict=True)
    spec_sha256: Digest
    accepted_plan_sha256: Digest
    original_proposal_sha256: Digest
    source_lock_sha256: Digest
    authority_identity_sha256: Digest
    planning_templates_sha256: Digest
    # Exact applicable companies; hashes bind each original row, not an export.
    company_freezes: dict[Company, Digest] = Field(min_length=1)
    # Ordered references into those exact company executions, not copied needs.
    base_need_ids: tuple[Identifier, ...]
    planned_need_ids: tuple[Identifier, ...]
    semantic_certification: Literal[False] = False

    @property
    def digest(self):
        return stable_sha256(self.model_dump(mode='json'))

    @model_validator(mode='after')
    def unique_execution_ids(self):
        ids = (*self.base_need_ids, *self.planned_need_ids)
        if len(ids) != len(set(ids)):
            raise ValueError('Run execution pools must retain unique need identities')
        return self


class ReviewedItemScope(V2Model):
    """Trusted item scope, distinct from model sufficiency declarations."""
    revision: Literal['reviewed-item-scope-1'] = 'reviewed-item-scope-1'
    item_id: Identifier
    comparison_years: tuple[int, ...] = Field(min_length=1)
    required_report_years: tuple[int, ...] = ()
    report_facet_ids: tuple[Identifier, ...] = ()
    explanation: str = Field(min_length=1)
    original_question_sha256: Digest
    planner_expectations_sha256: Digest

    @model_validator(mode='after')
    def explicit_report_scope(self):
        if (len(set(self.comparison_years)) != len(self.comparison_years)
                or len(set(self.required_report_years)) != len(self.required_report_years)
                or len(set(self.report_facet_ids)) != len(self.report_facet_ids)
                or bool(self.required_report_years) != bool(self.report_facet_ids)
                or not self.explanation.strip()):
            raise ValueError('Reviewed report scope requires unique years and explicit facets')
        return self


class AnalysisRequirementBinding(V2Model):
    """Typed archive attachment; q1 canonical financial types stay unchanged."""
    contract_revision: Literal['context_analysis_requirements_2'] = 'context_analysis_requirements_2'
    context_profile: Literal['CONTEXT_PIPELINE_OFFLINE_2'] = 'CONTEXT_PIPELINE_OFFLINE_2'
    task_id: Identifier
    company_id: Company
    spec_sha256: Digest
    source_lock_sha256: Digest
    accepted_plan_sha256: Digest
    run_sha256: Digest
    planning_templates_sha256: Digest
    authority_identity_sha256: Digest
    company_freeze_sha256: Digest
    compiled: CompiledRequirements
    activation_plan: FacetActivationPlan
    amount_plan: AmountBindingPlan | None = Field(default=None, exclude_if=lambda v: v is None)
    writer_facts: tuple[FrozenWriterFact, ...] = Field(default=(), exclude_if=lambda v: not v)
    scope_reviews: tuple[ReviewedItemScope, ...] = Field(default=(), exclude_if=lambda v: not v)

    @model_validator(mode='after')
    def exact_compilation(self):
        c = self.compiled
        if self.amount_plan is not None and (
                self.amount_plan.company_id != self.company_id
                or self.amount_plan.spec_sha256 != self.spec_sha256
                or self.amount_plan.source_lock_sha256 != self.source_lock_sha256
                or self.amount_plan.registry_sha256 != c.registry_sha256):
            raise ValueError('Amount plan must retain the exact frozen company compilation')
        if (c.status != 'READY' or c.company_id != self.company_id
                or c.spec_sha256 != self.spec_sha256 or c.source_lock_sha256 != self.source_lock_sha256
                or c.accepted_plan_sha256 != self.accepted_plan_sha256
                or self.activation_plan.spec_sha256 != self.spec_sha256
                or self.activation_plan.source_lock_sha256 != self.source_lock_sha256
                or self.activation_plan.registry_sha256 != c.registry_sha256
                or any(d.company_id != self.company_id for d in self.activation_plan.definitions)):
            raise ValueError('Analysis requirement binding must retain the exact ready compilation')
        return self

    @property
    def parent_calculation_slots(self):
        # Any MET assertion retains its declared parent template. Mandatory
        # child calculations also contribute; optional children do not add a floor.
        slots = {r.requirement_id: set(r.selected_calculation_slots) for r in self.compiled.parent_resolutions}
        for calc in self.compiled.calculations:
            for binding in calc.bindings:
                if binding.origin == 'ITEM_REQUIREMENT' and binding.mandatory:
                    slots[binding.parent_requirement_id].add(calc.calculation_slot)
        return {k: tuple(sorted(v)) for k, v in slots.items()}
