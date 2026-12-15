"""Pure reviewed obligation compilation, without material reads or model calls."""
import hashlib
import json
import re
from dataclasses import dataclass
from finresearch.contracts.context_requirements import (
    ParentRequirementProfile, RequirementBinding, CalculationObligation,
    ItemObligation, RequirementConflict, ParentResolution, CompiledRequirements, FrozenExecutionPlan, CompletionRules,
    EVIDENCE_PREPARATION)
from finresearch.contracts.context_quality_v2 import EvidenceRegistry
from finresearch.contracts.quality_v1 import AcceptedPlanQuality, PlanProposalQuality, MaterialNeedQuality
from finresearch.contracts.research_v2 import FinancialScope, FORMULA_UNITS, PlanningRequest
from finresearch.contracts.metrics import stable_sha256
from finresearch.workflow.evidence.context_evidence import _goal_identity

POLICY = 'REVIEWED_PARENT_TEMPLATES_1'
COMPILER = 'reviewed-parent-templates-2'
PROTOCOL_REVISION = '2.1.0'


def bound_analysis_requirements(packet, context):
    """Self-contained attachment checks; current DB authority is checked by CAS.

    The attachment participates in artifact/interpretation hashes. It does not
    become an arbitrary extra field in the canonical q1 financial packet.
    """
    from finresearch.contracts.context_requirements import AnalysisRequirementBinding
    value = context.get('requirements_binding')
    if value is None:
        return None
    bound = AnalysisRequirementBinding.model_validate(value)
    raw = packet.model_dump(mode='json') if hasattr(packet, 'model_dump') else packet
    from finresearch.workflow.evidence.context_activation import validate_plan
    validate_plan(bound.activation_plan, raw, context['registry'])
    c = bound.compiled
    applicable = {i['item_id']: i for i in raw['spec']['answer_items']
                  if raw['company_id'] in i['company_ids']}
    if (bound.company_id != raw['company_id'] or bound.spec_sha256 != stable_sha256(raw['spec'])
            or bound.source_lock_sha256 != raw['source_lock_sha256']
            or c.protocol_sha256 != raw['spec']['protocol_sha256']
            or c.registry_sha256 != stable_sha256(context['registry'])
            or {i.item_id for i in c.items} != set(applicable)
            or set(bound.parent_calculation_slots) != {i['parent_requirement_id'] for i in applicable.values()}
            or raw['requirement_calculation_slots'] !=
                {k: list(v) for k, v in bound.parent_calculation_slots.items()}):
        raise ValueError('Analysis packet/registry differs from its frozen requirement binding')
    for review in bound.scope_reviews:
        item = applicable.get(review.item_id)
        if (item is None or review.original_question_sha256 != stable_sha256(raw['spec']['request']['question'])
                or review.planner_expectations_sha256 != stable_sha256(item['answer_expectations'])):
            raise ValueError('Reviewed scope differs from the frozen question or planner expectation')
    registry = {r['item_id']: r for r in context['registry']['requirements']}
    for item in c.items:
        if (item.parent_requirement_id != applicable[item.item_id]['parent_requirement_id']
                or item.evidence_requirement_sha256 != stable_sha256(registry[item.item_id])):
            raise ValueError('Analysis item requirement differs from the frozen compilation')
    return bound


_EXPLICIT_SINGLE_VALUE = re.compile(r"(?:只|仅)(?:需要|需|要|取|查|给出|看)|(?:只|仅)用本期")


def compile_planning_needs(spec, proposal, profiles, protocol, *, protocol_text, allow_single_value=False,
                           additional_companies=(), material_scope=None, unmapped_background_parents=(), unqueried_disclosures=()):
    """The same allocator as C2 execution, before the accepted plan exists."""
    proposal = PlanProposalQuality.model_validate(proposal)
    if (protocol.get('context_requirement_policy') != POLICY
            or protocol.get('version') != PROTOCOL_REVISION
            or json.loads(protocol_text) != protocol
            or hashlib.sha256(protocol_text.encode('utf-8')).hexdigest() != spec.protocol_sha256):
        raise ValueError('Planning templates require the exact reviewed protocol')
    if (proposal.input_goal_version != spec.goal_version or proposal.goal != spec.confirmed_goal
            or proposal.answer_requirements != spec.answer_requirements
            or proposal.answer_items != spec.answer_items
            or proposal.scope is not None and proposal.scope != spec.scope):
        raise ValueError('Planning templates differ from the frozen proposal and goal')
    if (tuple(protocol['fiscal_years']) != tuple(spec.scope.fiscal_years)
            or not set(spec.scope.companies) <= set((*protocol['companies'], *additional_companies))
            or protocol['as_of'] != spec.scope.model_dump(mode='json')['as_of']):
        raise ValueError('Planning templates are outside the registered financial scope')
    expected = {(c, i.parent_requirement_id) for i in spec.answer_items for c in i.company_ids}
    templates = {}
    for value in profiles:
        profile = ParentRequirementProfile.model_validate(value)
        key = profile.company_id, profile.requirement_id
        if (profile.spec_sha256 != spec.digest or key not in expected or key in templates
                or not profile.confirmed):
            raise ValueError('Planning templates must be unique, confirmed and bound to the exact spec')
        if profile.template != 'DISCLOSURE_CONTEXT' and any(
                i.answer_mode == 'BACKGROUND' and i.parent_requirement_id == profile.requirement_id
                and profile.company_id in i.company_ids for i in spec.answer_items):
            raise ValueError('Background-only items cannot acquire a numeric parent template')
        templates[key] = profile.template
    if set(templates) != expected:
        raise ValueError('Planning template review must cover every applicable company and parent')
    single_value = set(templates.values()) == {'SINGLE_VALUE'}
    if any(company in additional_companies and template != 'SINGLE_VALUE'
           for (company, _), template in templates.items()):
        raise ValueError('新增发行人当前仅审阅了单一年度指标及出处')
    # Validate the complete cohort of a shared question. An unrelated company's
    # own question and formulas cannot turn this lookup into a comparison.
    for item in spec.answer_items:
        owners = set(item.company_ids)
        kinds = {templates[c, item.parent_requirement_id] for c in owners}
        if 'SINGLE_VALUE' not in kinds:
            continue
        needs = [n for n in proposal.needs if n.company_id in owners]
        if (not allow_single_value or kinds != {'SINGLE_VALUE'}
                or any(other.item_id != item.item_id and owners.intersection(other.company_ids)
                       for other in spec.answer_items)
                or not needs or len({n.company_id for n in needs}) != len(needs)
                or not all(n.kind == 'METRIC' and n.mandatory and tuple(n.answer_item_ids) == (item.item_id,)
                           for n in needs)
                or len({(n.metric_id, n.fiscal_year) for n in needs}) != 1):
            raise ValueError('单值模板只用于一个独立问项中各公司同年度的同一个登记指标')
    if (allow_single_value and len(expected) == len(spec.answer_items) == len(proposal.needs) == 1
            and proposal.needs[0].kind == 'METRIC' and _EXPLICIT_SINGLE_VALUE.search(spec.request.question)
            and not single_value):
        raise ValueError('用户明确限制单值取材，须选择 SINGLE_VALUE 模板')
    return _expand_reviewed_needs(spec, proposal.needs, protocol, templates, material_scope,
                                  unmapped_background_parents, unqueried_disclosures)


def slot_shape(protocol, slot):
    """Registered formula metadata only; never infer periods from output values."""
    definition = protocol['calculation_slots_per_company'][slot]
    formula = definition['formula']
    if formula in {'flow_to_flow_ratio_v1', 'stock_to_flow_ratio_v1'}:
        years = {int(value.rsplit('_', 1)[1]) for value in definition['inputs']}
        if len(years) != 1:
            raise ValueError('Registered ratio has ambiguous years')
        year = years.pop()
        if year not in protocol['fiscal_years']:
            raise ValueError('Registered ratio inputs are outside the frozen fiscal years')
        return (year, year), 'RATIO'
    if formula not in {'period_growth_v1', 'growth_gap_pp_v1', 'period_difference_v1'}:
        raise ValueError('Unknown registered obligation formula')
    years = tuple(protocol['fiscal_years'])
    if len(years) != 2 or years[0] >= years[1]:
        raise ValueError('Registered comparison period must be ordered')
    return years, FORMULA_UNITS[formula]


def compile_requirements(plan, company, registry, protocol, source_lock_sha256, profiles, *, protocol_text,
                         additional_companies=(), material_scope=None):
    """New-profile rule. The caller verifies the accepted plan/store/source lock.

    Legacy protocols cannot silently adopt reviewed-template semantics. Missing
    confirmation yields an explicit incomplete artifact, which is not usable
    for material execution, model packets, acceptance or authoring.
    """
    plan = AcceptedPlanQuality.model_validate(plan)
    spec = plan.spec
    registry = EvidenceRegistry.model_validate(registry)
    if (protocol.get('context_requirement_policy') != POLICY
            or protocol.get('version') != PROTOCOL_REVISION):
        raise ValueError('An explicit new protocol revision must opt into reviewed templates')
    if (json.loads(protocol_text) != protocol
            or hashlib.sha256(protocol_text.encode('utf-8')).hexdigest() != spec.protocol_sha256):
        raise ValueError('Obligation protocol differs from the frozen task')
    if company not in spec.scope.companies:
        raise ValueError('Compilation company is outside the task')
    if (tuple(protocol['fiscal_years']) != tuple(spec.scope.fiscal_years)
            or not set(spec.scope.companies) <= set((*protocol['companies'], *additional_companies))
            or protocol['as_of'] != spec.scope.model_dump(mode='json')['as_of']):
        raise ValueError('Obligation protocol is outside the frozen financial scope')
    if registry.goal_sha256 != _goal_identity({'spec': spec.model_dump(mode='json')}):
        raise ValueError('Evidence requirements belong to a different question or item graph')
    items = {item.item_id: item for item in spec.answer_items if company in item.company_ids}
    if not items:
        raise ValueError('No applicable items for this company')
    if {(r.company_id, r.item_id) for r in registry.requirements} != {(company, i) for i in items}:
        raise ValueError('Evidence registry must contain exactly this company and all applicable items')
    parents = {r.requirement_id: r for r in spec.answer_requirements
               if any(i.parent_requirement_id == r.requirement_id for i in items.values())}
    reviewed = {}
    for value in profiles:
        profile = ParentRequirementProfile.model_validate(value)
        if (profile.company_id != company or profile.requirement_id not in parents
                or profile.spec_sha256 != spec.digest):
            raise ValueError('Reviewed parent profile is outside the exact frozen task')
        if profile.requirement_id in reviewed:
            raise ValueError('Reviewed parent profile duplicated')
        reviewed[profile.requirement_id] = profile
    definitions = protocol['calculation_slots_per_company']
    conflicts, resolutions, bindings, item_obligations = [], [], {}, []

    def add_calculation(slot, binding):
        if slot not in definitions:
            raise ValueError('Obligation references an unregistered calculation')
        bindings.setdefault(slot, []).append(binding)

    for rid, parent in sorted(parents.items()):
        profile = reviewed.get(rid)
        if profile is None or not profile.confirmed:
            conflicts.append(RequirementConflict(company_id=company, requirement_id=rid,
                code='MISSING_PARENT_PROFILE' if profile is None else 'UNCONFIRMED_PROFILE'))
            continue
        slots = tuple(protocol['question_calculation_slots'][profile.template])
        if profile.template != 'DISCLOSURE_CONTEXT' and any(
                i.answer_mode == 'BACKGROUND' and i.parent_requirement_id == rid for i in items.values()):
            raise ValueError('Background-only items cannot acquire a numeric parent template')
        resolutions.append(ParentResolution(company_id=company, requirement_id=rid,
            planner_kind=parent.kind, selected_template=profile.template,
            legacy_calculation_slots=protocol['question_calculation_slots'][parent.kind],
            selected_calculation_slots=slots, profile_sha256=stable_sha256(profile.model_dump(mode='json')),
            authority=profile.authority, review_basis_sha256=profile.review_basis_sha256))
        for slot in slots:
            add_calculation(slot, RequirementBinding(parent_requirement_id=rid,
                origin='PARENT_TEMPLATE', mandatory=parent.mandatory,
                required_writer_use='VALUE_OR_EXPLICIT_LIMITATION' if parent.mandatory else 'EVIDENCE_ONLY'))
    for requirement in sorted(registry.requirements, key=lambda r: r.item_id):
        item = items[requirement.item_id]
        profile = reviewed.get(item.parent_requirement_id)
        if profile is not None and profile.template == 'SINGLE_VALUE' and requirement.required_calculation_slots:
            raise ValueError('单值模板不可追加计算义务')
        if not requirement.confirmed:
            conflicts.append(RequirementConflict(company_id=company,
                requirement_id=item.parent_requirement_id, item_id=item.item_id,
                code='UNCONFIRMED_ITEM_REQUIREMENT'))
        item_obligations.append(ItemObligation(company_id=company, item_id=item.item_id,
            parent_requirement_id=item.parent_requirement_id,
            evidence_requirement_id=requirement.requirement_id, mandatory=item.mandatory,
            required_facet_ids=tuple(f.facet_id for f in requirement.facets if f.mandatory),
            optional_facet_ids=tuple(f.facet_id for f in requirement.facets if not f.mandatory),
            required_calculation_slots=requirement.required_calculation_slots,
            assertion_ceiling=requirement.assertion_ceiling,
            evidence_requirement_sha256=stable_sha256(requirement.model_dump(mode='json'))))
        for slot in requirement.required_calculation_slots:
            add_calculation(slot, RequirementBinding(parent_requirement_id=item.parent_requirement_id,
                item_id=item.item_id, origin='ITEM_REQUIREMENT', mandatory=item.mandatory,
                required_writer_use='VALUE_OR_EXPLICIT_LIMITATION' if item.mandatory else 'EVIDENCE_ONLY'))
    calculations = []
    for slot, uses in sorted(bindings.items()):
        period, unit = slot_shape(protocol, slot)
        identity = {'company_id': company, 'slot': slot, 'period': period, 'output_unit': unit,
                    'formula_id': definitions[slot]['formula'], 'formula_version': protocol['formula_version'],
                    'source_lock_sha256': source_lock_sha256, 'scope': spec.scope.model_dump(mode='json')}
        calculations.append(CalculationObligation(obligation_id='obligation-' + stable_sha256(identity)[:32],
            company_id=company, calculation_slot=slot, formula_id=definitions[slot]['formula'],
            formula_version=protocol['formula_version'], period=period, output_unit=unit,
            bindings=tuple(sorted(uses, key=lambda b: (b.parent_requirement_id, b.item_id or '', b.origin)))))
    policy_sha = stable_sha256({'policy': POLICY, 'compiler': COMPILER,
        'completion_rules': CompletionRules().model_dump(mode='json'),
        'templates': protocol['question_calculation_slots'], 'dependencies': protocol['question_dependencies']})
    status = 'REVIEW_REQUIRED' if conflicts else 'READY'
    scope_sha256 = None
    if material_scope is not None:
        deferred = material_scope.deferred_item_ids
        if all(c.code == 'UNCONFIRMED_ITEM_REQUIREMENT' and c.item_id in deferred for c in conflicts):
            status = 'MATERIAL_ONLY'
            scope_sha256 = stable_sha256(material_scope.model_dump(mode='json'))
    return CompiledRequirements(company_id=company, status=status, material_scope_sha256=scope_sha256,
        spec_sha256=spec.digest, accepted_plan_sha256=stable_sha256(plan.model_dump(mode='json')),
        source_lock_sha256=source_lock_sha256, protocol_sha256=spec.protocol_sha256,
        policy_sha256=policy_sha, registry_sha256=stable_sha256(registry.model_dump(mode='json')),
        calculations=tuple(calculations), items=tuple(item_obligations),
        parent_resolutions=tuple(resolutions), conflicts=tuple(conflicts))


@dataclass(frozen=True)
class _ExpansionView:
    scope: FinancialScope
    answer_items: tuple
    answer_requirements: tuple
    request: PlanningRequest


def _expand_reviewed_needs(spec, needs, protocol, templates, material_scope, unmapped_background_parents,
                           unqueried_disclosures):
    from finresearch.workflow.orchestration.quality_planning import expand_quality_needs

    if material_scope is not None:
        leaf = material_scope.amount_leaf
        key = material_scope.company_id, leaf.parent_requirement_id
        if (set(templates.values()) != {'DISCLOSURE_CONTEXT'} or key not in templates
                or tuple(n.local_id for n in needs) != (material_scope.amount_evidence_id,)):
            raise ValueError('Material-only expansion requires the reviewed disclosure templates and amount need')
        spec = _ExpansionView(spec.scope, tuple(i for i in spec.answer_items if i.item_id == leaf.answer_item_id),
                              tuple(r for r in spec.answer_requirements if r.requirement_id == leaf.parent_requirement_id), spec.request)
        templates = {key: templates[key]}
    return expand_quality_needs(spec, needs, protocol, parent_templates=templates,
                                unmapped_background_parents=unmapped_background_parents,
                                unqueried_disclosures=unqueried_disclosures)


def compile_execution_plan(plan, proposal, compiled, protocol, *, protocol_text,
                           evidence_preparation=EVIDENCE_PREPARATION, material_scope=None,
                           unmapped_background_parents=(), unqueried_disclosures=()):
    """Reuse the original closure/queue allocator with explicit reviewed rules."""
    plan = AcceptedPlanQuality.model_validate(plan)
    proposal = PlanProposalQuality.model_validate(proposal)
    compiled = CompiledRequirements.model_validate(compiled)
    scope_sha256 = stable_sha256(material_scope.model_dump(mode='json')) if material_scope is not None else None
    expected_status = 'MATERIAL_ONLY' if material_scope is not None else 'READY'
    if (compiled.status != expected_status or compiled.material_scope_sha256 != scope_sha256
            or compiled.spec_sha256 != plan.spec.digest
            or compiled.accepted_plan_sha256 != stable_sha256(plan.model_dump(mode='json'))
            or proposal.input_goal_version != plan.spec.goal_version
            or stable_sha256(proposal.model_dump(mode='json')) != plan.proposal_sha256
            or protocol.get('context_requirement_policy') != POLICY
            or json.loads(protocol_text) != protocol
            or hashlib.sha256(protocol_text.encode('utf-8')).hexdigest() != compiled.protocol_sha256):
        raise ValueError('Execution compilation requires exact accepted and reviewed inputs')
    company = compiled.company_id
    items = tuple(i for i in plan.spec.answer_items if company in i.company_ids)
    parent_rules = {r.requirement_id: r for r in compiled.parent_resolutions}
    expected_parents = {i.parent_requirement_id for i in items}
    if set(parent_rules) != expected_parents:
        raise ValueError('Reviewed parent resolutions are incomplete or outside the company')
    descriptors = tuple(p for p in plan.spec.answer_requirements
        if p.requirement_id in expected_parents)
    view = _ExpansionView(FinancialScope(companies=(company,), fiscal_years=plan.spec.scope.fiscal_years,
        as_of=plan.spec.scope.as_of), items, descriptors, plan.spec.request)
    if any(n.company_id not in plan.spec.scope.companies for n in proposal.needs):
        raise ValueError('An original need belongs to a company outside the accepted scope')
    originals = [n for n in proposal.needs if n.company_id == company]
    # Preserve every original request. Add a review request only where no
    # existing calculation covers this item with the required strength.
    extra = []
    compiled_sha = stable_sha256(compiled.model_dump(mode='json'))
    parent_mandatory = {p.requirement_id: p.mandatory for p in plan.spec.answer_requirements}
    for item in compiled.items:
        for slot in item.required_calculation_slots:
            if (slot in parent_rules[item.parent_requirement_id].selected_calculation_slots
                    and (parent_mandatory[item.parent_requirement_id] or not item.mandatory)):
                continue
            if any(n.kind == 'CALCULATION' and n.calculation_slot == slot
                   and item.item_id in n.answer_item_ids and (n.mandatory or not item.mandatory)
                   for n in originals):
                continue
            extra.append(MaterialNeedQuality(local_id='review-calc-' + stable_sha256({
                'compiled': compiled_sha, 'item': item.item_id, 'slot': slot})[:24],
                company_id=company, kind='CALCULATION', calculation_slot=slot,
                formula_id=protocol['calculation_slots_per_company'][slot]['formula'],
                answer_requirement_ids=(item.parent_requirement_id,), answer_item_ids=(item.item_id,),
                origin='BASE_PREPARATION', mandatory=item.mandatory,
                purpose='执行经确认的问项计算义务',
                completion_condition='读取登记输入并验证公司、期间、单位及登记计算状态',
                priority_reason='冻结问项要求明确指定，不由研究类别隐式追加'))
    templates = {(company, rid): r.selected_template for rid, r in parent_rules.items()}
    base, planned = _expand_reviewed_needs(view, (*originals, *extra), protocol, templates, material_scope,
                                           unmapped_background_parents, unqueried_disclosures)
    return FrozenExecutionPlan(company_id=company, spec_sha256=plan.spec.digest,
        evidence_preparation=evidence_preparation,
        accepted_plan_sha256=compiled.accepted_plan_sha256,
        original_proposal_sha256=plan.proposal_sha256, compiled_requirements_sha256=compiled_sha,
        base_needs=base, planned_needs=planned)
