"""Explicit context workflow combinations over the unchanged q1 graph codec.

Recognizing the derived C3 tag unified_quality_2 never enables native q2/LIVE.
This manifest is program-owned, copied into new candidate runs and checked on
open. Historical runs need their matching implementation, not auto-migration.
"""
from dataclasses import dataclass
from types import MappingProxyType

from finresearch.contracts.leaf_analysis import LOCAL_REFINEMENT, LOCAL_READ_SCHEMAS, NODE_POSTORDER
from finresearch.contracts.metrics import stable_sha256

from finresearch.contracts.context_wire import WIRE as REVIEWED_WIRE

CANDIDATE_TREE_ANALYSIS = 'QUESTION_TREE_ANALYSIS_1'
DEFAULT_CONTEXT_PROFILE = 'CONTEXT_PIPELINE_OFFLINE_1'
REVIEWED_CONTEXT_PROFILE = 'CONTEXT_PIPELINE_OFFLINE_2'

_COMMON = (
    ('task_contract', 'unified_quality_1'), ('codec', 'unified_quality_1'),
    ('planning_contract', 'unified_quality_1'), ('analysis_packet', 'AnalysisPacketQuality'),
    ('c3_identity', 'unified_quality_2'), ('c3_rules', 'context-projection-2'),
    ('analysis_wire', 'CONTEXT_ANALYSIS_SELECTION_1'), ('generation', 'CONTEXT_ANALYSIS_GENERATION_2'),
    ('accepted_analysis', 'context_analysis_1'), ('c5_handoff', 'context_author_handoff_1'),
    ('c6_packet', 'WriterPacketQuality'), ('c6_adapter', 'context-writer-1-offline'),
    ('writer_wire', 'QUALITY_WRITER_SELECTION_3'), ('publication', 'unified_quality_1'),
    ('message_format', 'ROLE_CONTEXT_SHARED_1'))
_REVIEWED = (
    ('authority', 'context-requirement-authority-5'), ('planning_templates', 'context_planning_templates_1'),
    ('compiler', 'reviewed-parent-templates-2'), ('compiled_requirements', 'compiled_context_requirements_2'),
    ('execution_plan', 'context_execution_plan_2'), ('run_requirements', 'context_run_requirements_2'),
    ('analysis_binding', 'context_analysis_requirements_2'), ('completion_rules', 'context_completion_rules_1'),
    ('fulfillment', 'context_requirement_fulfillment_1'),
    ('base_generation', 'CONTEXT_ANALYSIS_GENERATION_2'),
    ('fact_catalog', 'context-fact-catalog-1'), ('fact_adoption', 'context-fact-adoption-1'),
    ('activation_definitions', 'context_activation_definitions_1'),
    ('activation_snapshot', 'context_activation_snapshot_1'), ('activation_policy', 'context-activation-policy-1'),
    ('writer_readiness', 'context_writer_readiness_1'),
    ('limited_boundaries', 'context-limited-boundary-1'), ('followup_policy', 'context-followup-1'),
    ('finding_attribution', 'context_finding_attribution_1'),
    ('known_risk_screen', 'known-financial-risks-2'),
    ('financial_assertions', 'context-financial-assertions-1'),
    ('author_numbers', 'context-author-numbers-1'),
    ('number_attribution', 'context_number_attribution_1'),
    ('author_explanations', 'context-author-explanations-1'),
    ('derived_amounts', 'context-derived-amounts-1'),
    ('role_view', 'CONTEXT_ROLE_VIEW_1'),
    ('finding_construction', 'context-finding-construction-2'))


@dataclass(frozen=True)
class ContextProfile:
    name: str
    protocol_path: str
    protocol_version: str
    reviewed: bool

    @property
    def versions(self):
        result = dict(_COMMON + (_REVIEWED if self.reviewed else ()))
        if self.reviewed:
            result.update(analysis_wire='CONTEXT_ANALYSIS_SELECTION_2', generation='CONTEXT_ANALYSIS_GENERATION_3')
        return result

    def manifest(self):
        return {'contract_revision': 'context_profile_manifest_1', 'profile': self.name,
            'protocol': {'path': self.protocol_path, 'version': self.protocol_version},
            'versions': self.versions,
            'capabilities': {'create': True, 'offline_execution': True,
                'default': not self.reviewed, 'native_context_live': False, 'native_q2_execution': False,
                'supplier_producer': 'CLOSED_UNTIL_P8' if self.reviewed else 'EXPLICIT_SEPARATE_AUTHORIZATION_ONLY',
                'resume': 'EXACT_SOURCE_INPUTS_AND_MANIFEST_ONLY',
                'artifact_review': 'ORIGINAL_IMMUTABLE_ARTIFACTS_NOT_AUTO_UPGRADE'},
            'quality': 'CANDIDATE_OFFLINE_NO_NATURAL_MODEL_CERTIFICATION' if self.reviewed else 'NO_INDEPENDENT_CONTENT_CERTIFICATION'}

    @property
    def digest(self):
        return stable_sha256(self.manifest())

    def validate_implementation(self):
        """Lazy imports avoid composition/codec cycles; drift fails before use."""
        from finresearch.contracts import quality_v1 as q, context_requirements as r
        from finresearch.contracts.codec import ContractCodec
        from finresearch.contracts.context_analysis import WIRE, ENVELOPE
        from finresearch.contracts.context_quality_v2 import ProjectionIdentity
        from finresearch.contracts.context_author import AuthorHandoff
        from finresearch.workflow.projection.context_projection import RULES
        from finresearch.workflow.analysis.context_generation import GENERATION, FOLLOWUP
        from finresearch.workflow.writing.context_writer import ADAPTER
        from finresearch.workflow.writing.quality_native_writer import WIRE as WRITER_WIRE
        from finresearch.workflow.projection.role_context import FORMAT
        from finresearch.workflow.evidence.context_requirements import COMPILER
        codec = ContractCodec(self.versions['codec'])
        actual = {'task_contract': q.TaskSpecQuality.model_fields['contract_revision'].default,
            'codec': codec.revision, 'planning_contract': q.PlanProposalQuality.model_fields['contract_revision'].default,
            'analysis_packet': codec.packet.__name__, 'c3_identity': ProjectionIdentity.model_fields['contract_revision'].default,
            'c3_rules': RULES['version'], 'analysis_wire': WIRE, 'generation': GENERATION,
            'accepted_analysis': ENVELOPE, 'c5_handoff': AuthorHandoff.model_fields['contract_revision'].default,
            'c6_packet': codec.writer_packet.__name__, 'c6_adapter': ADAPTER, 'writer_wire': WRITER_WIRE,
            'publication': codec.publication.model_fields['contract_revision'].default, 'message_format': FORMAT}
        if codec.spec is not q.TaskSpecQuality or not codec.capabilities.research_stages:
            raise ValueError('Context profile must retain the complete original q1 codec')
        if self.reviewed:
            from finresearch.contracts.context_wire import WIRE as STRICT_WIRE, ContextAnalysisWire
            from finresearch.workflow.choices.context_wire import GENERATION as STRICT_GENERATION
            from finresearch.workflow.evidence.context_fact_catalog import VERSION as FACT_CATALOG
            from finresearch.workflow.evidence.context_adoption import FACT_ADOPTION
            from finresearch.contracts.context_activation import FacetActivationPlan, FacetActivationSnapshot
            from finresearch.workflow.evidence.context_activation import POLICY as ACTIVATION_POLICY
            from finresearch.workflow.analysis.context_readiness import VERSION as READINESS
            from finresearch.workflow.analysis.context_limited import VERSION as LIMITED_BOUNDARIES
            from finresearch.workflow.analysis.context_attribution import VERSION as ATTRIBUTION
            from finresearch.workflow.writing.quality_article_validation import KNOWN_RISK_POLICY
            from finresearch.workflow.analysis.context_financial_assertions import VERSION as FINANCIAL
            from finresearch.workflow.writing.context_author import NUMBER_POLICY
            from finresearch.workflow.writing.context_author_explanations import VERSION as AUTHOR_EXPLANATIONS
            from finresearch.workflow.evidence.context_derived_amounts import VERSION as DERIVED_AMOUNTS
            from finresearch.workflow.projection.context_role_view import VERSION as ROLE_VIEW
            from finresearch.workflow.analysis.context_generation import CONSTRUCTION_VERSION as CONSTRUCTION
            from finresearch.contracts.context_analysis import NumericSourceAttribution
            from finresearch.contracts.context_analysis import FindingAttribution
            if FindingAttribution.model_fields['contract_revision'].default != ATTRIBUTION:
                raise ValueError('Attribution implementation differs from its registered contract')
            from finresearch.contracts.context_readiness import WriterReadinessReport
            if WriterReadinessReport.model_fields['contract_revision'].default != READINESS:
                raise ValueError('Readiness implementation differs from its registered contract')
            if ContextAnalysisWire.model_json_schema()['properties']['wire_contract']['const'] != STRICT_WIRE:
                raise ValueError('Strict raw model differs from its registered wire')
            for name, cls in [('planning_templates', r.PlanningTemplateFreeze), ('compiled_requirements', r.CompiledRequirements),
                    ('execution_plan', r.FrozenExecutionPlan), ('run_requirements', r.RunRequirementFreeze),
                    ('analysis_binding', r.AnalysisRequirementBinding), ('completion_rules', r.CompletionRules),
                    ('fulfillment', r.RequirementFulfillmentReport)]:
                actual[name] = cls.model_fields['contract_revision'].default
            actual.update(compiler=COMPILER, authority=self.versions['authority'],
                analysis_wire=STRICT_WIRE, generation=STRICT_GENERATION, base_generation=GENERATION,
                fact_catalog=FACT_CATALOG, fact_adoption=FACT_ADOPTION,
                activation_definitions=FacetActivationPlan.model_fields['contract_revision'].default,
                activation_snapshot=FacetActivationSnapshot.model_fields['contract_revision'].default,
                activation_policy=ACTIVATION_POLICY, writer_readiness=READINESS, limited_boundaries=LIMITED_BOUNDARIES, followup_policy=FOLLOWUP, finding_attribution=ATTRIBUTION, known_risk_screen=KNOWN_RISK_POLICY, financial_assertions=FINANCIAL,
                author_numbers=NUMBER_POLICY, number_attribution=NumericSourceAttribution.model_fields['contract_revision'].default,
                author_explanations=AUTHOR_EXPLANATIONS, derived_amounts=DERIVED_AMOUNTS, role_view=ROLE_VIEW,
                finding_construction=CONSTRUCTION)
        if actual != self.versions:
            raise ValueError('Context profile implementation differs from its frozen version combination')


PROFILES = MappingProxyType({
    DEFAULT_CONTEXT_PROFILE: ContextProfile(DEFAULT_CONTEXT_PROFILE, 'protocols/revenue_quality_v2.json', '2.0.0', False),
    REVIEWED_CONTEXT_PROFILE: ContextProfile(REVIEWED_CONTEXT_PROFILE, 'protocols/revenue_quality_context_v2_1.json', '2.1.0', True)})
PROFILE_PROTOCOLS = MappingProxyType({name: p.protocol_path for name, p in PROFILES.items()})


def context_profile(name=DEFAULT_CONTEXT_PROFILE):
    try:
        return PROFILES[name]
    except (KeyError, TypeError):
        raise ValueError('Unknown context input profile; no codec or protocol fallback') from None


def profile_matrix():
    for profile in PROFILES.values():
        profile.validate_implementation()
    return [p.manifest() for p in PROFILES.values()]


def analysis_ingress_manifest(profile, wire=None, *, schema_version=None):
    """Exact frozen combinations; only the latest is issued for new tasks."""
    if wire is None:
        return None
    if wire == CANDIDATE_TREE_ANALYSIS:
        node = analysis_ingress_manifest(profile, NODE_POSTORDER, schema_version=LOCAL_REFINEMENT)
        return dict(node, single_leaf_wire=REVIEWED_WIRE, company_roots='adopted-item-roots-1')
    if wire == 'NODE_POSTORDER_LOCAL_GAP_1':
        wire, schema_version = NODE_POSTORDER, 'node-local-gap-1'
    if wire == 'NODE_POSTORDER_LOCAL_REFINEMENT_1':
        wire, schema_version = NODE_POSTORDER, LOCAL_REFINEMENT
    if wire == NODE_POSTORDER:
        if profile != REVIEWED_CONTEXT_PROFILE or schema_version not in {None, 'node-answer-1', *LOCAL_READ_SCHEMAS}:
            raise ValueError('Unknown node analysis profile or schema')
        return {'contract_revision': 'context_node_ingress_1', 'wire': NODE_POSTORDER,
                'schema': schema_version or 'node-answer-1', 'canonical_profile_sha256': context_profile(profile).digest,
                'scheduler': 'accepted-direct-children-1', 'supplier_authorization': False}
    from finresearch.contracts.context_choices import WIRE, CATALOG, BOUNDARY_CATALOG, COMPILER, PURPOSE_POLICY
    from finresearch.workflow.choices.context_choice_schema import BOUNDARY_VERSION, READABLE_VERSIONS
    from finresearch.workflow.projection.context_role_view import CHOICE_VERSION
    from finresearch.contracts.context_candidates import VERSION as CANDIDATE
    from finresearch.contracts.context_shared_choices import WIRE as SHARED_WIRE
    shared = wire == SHARED_WIRE
    schema = schema_version or ('context-shared-choice-schema-6' if shared else BOUNDARY_VERSION)
    if profile != REVIEWED_CONTEXT_PROFILE or wire not in {WIRE, SHARED_WIRE}:
        raise ValueError('Unknown or incompatible explicit analysis ingress')
    result = {'contract_revision': 'context_analysis_ingress_2' if shared else 'context_analysis_ingress_1',
        'wire': wire, 'canonical_profile_sha256': context_profile(profile).digest,
        'catalog': BOUNDARY_CATALOG if schema in {BOUNDARY_VERSION, 'context-shared-choice-schema-6'} else CATALOG,
        'compiler': COMPILER, 'schema': schema, 'message_view': CHOICE_VERSION,
        'candidate_record': CANDIDATE, 'canonical_wire': 'CONTEXT_ANALYSIS_SELECTION_2',
        'acceptance': 'ORIGINAL_C4_BUSINESS_ADOPTION_NORMALIZATION_AND_CAS', 'supplier_authorization': False}
    if shared:
        from finresearch.contracts.context_shared_choices import CATALOG as FACT_CATALOG, COMPILER as LEGACY_COMPILER, PURPOSE_COMPILER
        from finresearch.contracts.context_candidates import SHARED_VERSION, PURPOSE_SHARED_VERSION
        from finresearch.workflow.choices.context_shared_schema import PURPOSE_VERSION, VERSION, READABLE_VERSIONS
        from finresearch.workflow.projection.context_role_view import SHARED_CHOICE_VERSION, LEGACY_SHARED_CHOICE_VERSION
        result.update(shared_fact_catalog=FACT_CATALOG,
            compiler=PURPOSE_COMPILER if schema == PURPOSE_VERSION else LEGACY_COMPILER,
            candidate_record=PURPOSE_SHARED_VERSION if schema == PURPOSE_VERSION else SHARED_VERSION,
            message_view=SHARED_CHOICE_VERSION if schema in {PURPOSE_VERSION, VERSION} else LEGACY_SHARED_CHOICE_VERSION)
        if schema in {PURPOSE_VERSION, VERSION}:
            result['writing_policy'] = 'context-writing-policy-2'
        if schema == PURPOSE_VERSION:
            result['adoption_policy'] = PURPOSE_POLICY
    if schema not in READABLE_VERSIONS:
        raise ValueError('Unknown explicit analysis schema')
    return result


def packet_ingress(manifest, workset):
    """Resolve new candidate tasks against their frozen original question tree."""
    if manifest and manifest.get('single_leaf_wire') == REVIEWED_WIRE:
        trees = (workset or {}).get('trees', ())
        if len(trees) == 1 and len(trees[0]['nodes']) == 1:
            node = trees[0]['nodes'][0]
            if node['kind'] == 'LEAF' and node['id'] == trees[0]['root_id']:
                return None
    return manifest


def validate_analysis_ingress(profile, manifest):
    if manifest is None:
        return None
    if not isinstance(manifest, dict) or not isinstance(manifest.get('wire'), str):
        raise ValueError('Original analysis ingress combination missing or changed')
    expected = analysis_ingress_manifest(profile, manifest['wire'], schema_version=manifest.get('schema'))
    known = [expected]
    if expected['wire'] == NODE_POSTORDER and expected['schema'] == LOCAL_REFINEMENT:
        known.append(dict(expected, single_leaf_wire=REVIEWED_WIRE))
        known.append(analysis_ingress_manifest(profile, CANDIDATE_TREE_ANALYSIS))
    # These are exact historical combinations, never hybrids of current flags.
    if expected['schema'] == 'context-shared-choice-schema-5':
        known.append({k: v for k, v in expected.items() if k != 'writing_policy'})
    if expected['schema'] == 'context-choice-schema-2':
        known.append(dict(expected, compiler='context-choice-compiler-1'))
    if manifest not in known:
        raise ValueError('Original analysis ingress combination missing or changed')
    return manifest
