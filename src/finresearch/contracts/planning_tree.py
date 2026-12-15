"""Versioned planner output. Source authority and execution are validated separately."""

from __future__ import annotations

from collections import Counter
import json
import re
from typing import Annotated, Literal

from pydantic import Field, StringConstraints, model_validator

from . import research_v2 as r
from .quality_v1 import AnswerItem, validate_items

QUESTION_TREE_V1 = "QUESTION_TREE_V1"
Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
FiscalYear = Literal[2023, 2024]
StatementScope = Literal["CONSOLIDATED", "PARENT_COMPANY"]


class PlanningExecutionPolicy(r.V2Model):
    mandatory_unmapped_stop_scope: Literal["RUN"] = "RUN"
    external_news_lookup_available: Literal[False] = False
    ordinary_reply_can_register_source: Literal[False] = False
    source_mapping_recovery: tuple[Literal["AUTHORIZED_SOURCE_NEW_TASK", "CONFIRMED_SCOPE_DERIVED_TASK"], ...] = (
        "AUTHORIZED_SOURCE_NEW_TASK", "CONFIRMED_SCOPE_DERIVED_TASK",
    )


PLANNING_EXECUTION_POLICY = PlanningExecutionPolicy()
SOURCE_MAPPING_RECOVERY = "登记并启用获准来源后另建任务，或由用户确认调整范围后创建派生任务"


class PlanningComplexityLimits(r.V2Model):
    maximum_depth: int = Field(default=6, ge=1)
    maximum_nodes: int = Field(default=48, ge=1)
    maximum_evidence_needs: int = Field(default=80, ge=1)


_RESEARCH_DIRECTIVE = re.compile(
    r"\s*(?:(?:另外|其次|最后)[，,]?\s*)?"
    r"(?:(?:也?请(?:分别|同时)?|同时|并请)(?:核查|核对|判断|比较|计算|列出|分析))\s*"
)
_REQUIRED_NEWS = re.compile(
    r"(?:^|[，,。！？；!?;\n])\s*(?:我(?:要求|希望)|请你?|并请|另外|还要)?\s*"
    r"(?:(?:必须|务必)(?:核查|核对|查证|查阅)[^，,。！？；!?;\n]{0,24}(?:新闻|报道)"
    r"|(?:(?:这|该|那)(?:一?篇|条)?)?(?:第三方|独立|行业|媒体|原始|原创)*(?:新闻|报道)"
    r"(?:必须|务必)(?:核查|核对|查证|查阅)"
    r"|同时核查(?:第三方|独立)[^，,。！？；!?;\n]{0,20}(?:新闻|报道))"
)


def explicit_request_constraints(question):
    """Check a finite set of unambiguous requests against the original text."""
    clauses = []
    news_obligations = []
    for segment in re.finditer(r"[^。！？；!?;\n]+", question):
        original = segment.group()
        directive = _RESEARCH_DIRECTIVE.match(original)
        if directive is not None and original[directive.end():].strip():
            text = original[directive.end():].rstrip()
            start = segment.start() + directive.end()
            clauses.append({"start": start, "end": start + len(text), "text": text})
        mentions = list(re.finditer(r"新闻|报道", original))
        required = {m.start() for m in mentions for rule in _REQUIRED_NEWS.finditer(original)
                    if rule.start() <= m.start() < rule.end()}
        optional = set()
        for cue in re.finditer(r"如有|若有|可作补充|可选背景", original):
            if mentions:
                mention = min(mentions, key=lambda m: min(abs(m.end() - cue.start()), abs(cue.end() - m.start())))
                optional.add(mention.start())
        for pos in sorted(required | optional):
            news_obligations.append({"start": segment.start() + pos, "mandatory": pos in required})
    return {"clauses": clauses, "news_obligations": news_obligations,
            "required_news": any(o["mandatory"] for o in news_obligations),
            "optional_news": any(not o["mandatory"] for o in news_obligations),
            "consolidated_only": "母公司" not in question and bool(re.search(r"(?:仅|只|按)(?:使用|采用|以)?合并口径", question))}


class CatalogDocument(r.V2Model):
    document_id: r.Identifier
    company_id: r.Company
    title: Text
    document_type: r.Identifier
    reporting_year: FiscalYear
    published_on: r.FinancialDate
    document_sha256: r.Digest
    page_snapshot_id: r.Identifier
    pages_sha256: r.Digest


class MappedMetricLocation(r.V2Model):
    locator_id: r.Identifier
    document_id: r.Identifier
    company_id: r.Company
    reporting_year: FiscalYear
    fiscal_year: FiscalYear
    metric_id: r.Metric
    statement_scope: Literal["CONSOLIDATED"]
    unit: Literal["CNY_YUAN"]
    raw_unit: Literal["CNY_MILLION_YUAN"] | None = Field(default=None, exclude_if=lambda value: value is None)
    table: Text
    pdf_page: int = Field(gt=0)
    header_page: int = Field(gt=0)
    header_excerpts: tuple[Text, ...] = Field(min_length=1)
    row_prefix: str = Field(min_length=1)
    row_line_count: int = Field(gt=0)
    column_index: Literal[0, 1]


class ReviewedExcerptLocation(r.V2Model):
    company_id: r.Company
    reporting_year: FiscalYear
    document_id: r.Identifier
    document_sha256: r.Digest
    corpus_snapshot_id: r.Identifier
    pdf_page: int = Field(gt=0)
    line_start: int = Field(gt=0)
    line_end: int = Field(gt=0)
    text_sha256: r.Digest

    @model_validator(mode="after")
    def ordered_lines(self):
        if self.line_end < self.line_start:
            raise ValueError("Reviewed source needs an ordered line interval")
        return self


class StatementField(r.V2Model):
    company_id: r.Company
    fiscal_year: FiscalYear
    metric_id: Literal["revenue"] = "revenue"


class ExactSourceConstraint(r.V2Model):
    metric: MappedMetricLocation | None = None
    excerpt: ReviewedExcerptLocation | None = None
    statement: StatementField | None = Field(default=None, exclude_if=lambda v: v is None)

    fallback_metric: MappedMetricLocation | None = Field(default=None, exclude_if=lambda value: value is None)

    @model_validator(mode="after")
    def single_location(self):
        if sum(v is not None for v in (self.metric, self.excerpt, self.statement)) != 1:
            raise ValueError("Exact source constraint needs one location")
        if self.fallback_metric is not None:
            loc = self.fallback_metric
            if self.statement is None or (
                loc.company_id, loc.fiscal_year, loc.metric_id, loc.statement_scope, loc.unit
            ) != (self.statement.company_id, self.statement.fiscal_year, "revenue", "CONSOLIDATED", "CNY_YUAN"):
                raise ValueError("Fallback row must match the reviewed annual revenue field")
        return self

    @property
    def digest(self):
        from .metrics import stable_sha256
        return stable_sha256(self.model_dump(mode="json"))


class ReviewedNeedTrace(r.V2Model):
    need_id: r.Identifier
    origin: Literal["MODEL_PROPOSAL", "PARENT_TEMPLATE", "C2_REVIEW"]
    reason: Text
    answer_item_ids: tuple[r.Identifier, ...] = Field(min_length=1)
    leaf_ids: tuple[r.Identifier, ...] = ()
    evidence_id: r.Identifier | None = None
    amount_rule_id: r.Identifier | None = None
    amount_rules_by_item: dict[r.Identifier, r.Identifier] = Field(default_factory=dict, exclude_if=lambda v: not v)

    def rule_for(self, item_id):
        if self.amount_rules_by_item:
            return self.amount_rules_by_item.get(item_id)
        return self.amount_rule_id if item_id in self.answer_item_ids else None


class TreeExecutionReview(r.V2Model):
    planning_sha256: r.Digest
    catalog_sha256: r.Digest
    source_constraints: dict[r.Identifier, ExactSourceConstraint]
    needs: tuple[ReviewedNeedTrace, ...]
    deferred_need_ids: tuple[r.Identifier, ...] = Field(default=(), exclude_if=lambda value: not value)
    unqueried_item_ids: tuple[r.Identifier, ...] = Field(default=(), exclude_if=lambda value: not value)


class CatalogCalculation(r.V2Model):
    formula: r.Formula
    inputs: tuple[r.Identifier, ...] = Field(min_length=1)


class PlanningCatalog(r.V2Model):
    scope: r.FinancialScope
    corpus_snapshot_id: r.Identifier
    registry_sha256: r.Digest
    mapping_sha256: r.Digest
    protocol_sha256: r.Digest
    documents: tuple[CatalogDocument, ...]
    metric_locations: tuple[MappedMetricLocation, ...]
    calculation_slots: dict[r.CalculationSlot, CatalogCalculation]
    capabilities: tuple[r.Identifier, ...]
    company_aliases: dict[r.Company, tuple[Text, ...]] = Field(default_factory=dict, exclude_if=lambda v: not v)

    @property
    def digest(self):
        from .metrics import stable_sha256
        return stable_sha256(self.model_dump(mode="json"))


class SplitCheck(r.V2Model):
    check: Text
    when_incomplete: Text
    aggregation: Literal["COLLECT_FACTS"] | None = Field(default=None, exclude_if=lambda v: v is None)
    direct_route_mode: Literal["ANY_COMPLETE_CHILD"] | None = Field(
        default=None, exclude_if=lambda value: value is None,
        description="Only for interchangeable direct observations: each child leaf needs all its mandatory evidence.",
    )


class QuestionNode(r.V2Model):
    id: r.Identifier
    question: Text
    reason: Text


class SplitNode(QuestionNode):
    kind: Literal["SPLIT"]
    child_ids: tuple[r.Identifier, ...] = Field(min_length=2)
    combine: SplitCheck


class LeafNode(QuestionNode):
    kind: Literal["LEAF"]
    check: Text
    evidence_ids: tuple[r.Identifier, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def unique_evidence(self):
        if len(set(self.evidence_ids)) != len(self.evidence_ids):
            raise ValueError(f"Leaf {self.id} repeats evidence IDs")
        return self


Node = Annotated[SplitNode | LeafNode, Field(discriminator="kind")]


class QuestionTree(r.V2Model):
    answer_item_id: r.Identifier
    root_id: r.Identifier
    nodes: tuple[Node, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def connected_tree(self):
        nodes = {node.id: node for node in self.nodes}
        if len(nodes) != len(self.nodes) or self.root_id not in nodes:
            raise ValueError(f"Tree {self.answer_item_id} has duplicate nodes or a missing root")
        parents = Counter(child for node in self.nodes if isinstance(node, SplitNode) for child in node.child_ids)
        unknown = set(parents) - nodes.keys()
        if unknown:
            raise ValueError(f"Tree {self.answer_item_id} has unknown children: {sorted(unknown)}")
        if parents[self.root_id] or any(parents[node] != 1 for node in nodes if node != self.root_id):
            raise ValueError(f"Tree {self.answer_item_id} requires exactly one parent for each non-root node")
        reached = set()
        pending = [self.root_id]
        while pending:
            node_id = pending.pop()
            reached.add(node_id)
            node = nodes[node_id]
            if isinstance(node, SplitNode):
                pending.extend(node.child_ids)
        if reached != nodes.keys():
            raise ValueError(f"Tree {self.answer_item_id} has unreachable or cyclic nodes: {sorted(nodes.keys() - reached)}")
        return self


class ExactTarget(r.V2Model):
    mode: Literal["EXACT"]
    locator_id: r.Identifier


class FilingSearchTarget(r.V2Model):
    mode: Literal["SEARCH"]
    kind: Literal["FILING_SECTION", "FILING_TABLE"]
    reporting_year: FiscalYear
    query: str = Field(min_length=2, max_length=300)


NewsField = Literal["publisher", "title", "published_at", "url", "excerpt", "speaker", "primary_source"]


class NewsSearchTarget(r.V2Model):
    mode: Literal["SEARCH"]
    kind: Literal["NEWS"]
    published_from: r.FinancialDate | None = Field(default=None, exclude_if=lambda value: value is None)
    published_through: r.FinancialDate
    query: str = Field(min_length=2, max_length=300)
    required_metadata: tuple[NewsField, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def ordered_window(self):
        if self.published_from is not None and self.published_from > self.published_through:
            raise ValueError("News search window starts after it ends")
        return self


SearchTarget = Annotated[FilingSearchTarget | NewsSearchTarget, Field(discriminator="kind")]
SourceTarget = Annotated[ExactTarget | SearchTarget, Field(discriminator="mode")]


class EvidenceNeed(r.V2Model):
    id: r.Identifier
    company_id: r.Company
    mandatory: bool
    purpose: Text


class AnnualMetricTarget(r.V2Model):
    mode: Literal["ANNUAL_METRIC"]
    version: Literal["AS_OF"]


class MetricNeed(EvidenceNeed):
    kind: Literal["METRIC"]
    fiscal_year: FiscalYear
    metric_id: r.Metric
    statement_scope: StatementScope
    unit: r.Identifier
    source_target: Annotated[ExactTarget | FilingSearchTarget | AnnualMetricTarget, Field(discriminator="mode")]


class FinancialTableTarget(r.V2Model):
    statement: Literal["BALANCE_SHEET", "INCOME_STATEMENT", "CASH_FLOW_STATEMENT", "CHANGES_IN_EQUITY"]
    row_label: Text = Field(min_length=2, max_length=120)


class ReportedAmountNeed(EvidenceNeed):
    kind: Literal["REPORTED_AMOUNT"]
    fiscal_year: FiscalYear
    statement_scope: StatementScope
    unit: r.Identifier
    # Preserve the serialized identity of original proposals that predate
    # structural amount targets. Execution still requires an explicit target.
    table_target: FinancialTableTarget | None = Field(default=None, exclude_if=lambda value: value is None)
    source_target: Annotated[ExactTarget | FilingSearchTarget, Field(discriminator="mode")]


class TextEvidenceNeed(EvidenceNeed):
    kind: Literal["TEXT_EVIDENCE"]
    source_target: SourceTarget
    evidence_role: Literal["DIRECT_OBSERVATION", "INDIRECT_INDICATOR", "COMPANY_STATEMENT"] | None = Field(
        default=None, exclude_if=lambda value: value is None)


class CalculationNeed(EvidenceNeed):
    kind: Literal["CALCULATION"]
    calculation_slot: r.CalculationSlot
    formula_id: r.Formula
    output_unit: r.CalculationUnit
    input_ids: tuple[r.Identifier, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def registered_formula(self):
        if r.SLOT_FORMULAS[self.calculation_slot] != self.formula_id:
            raise ValueError(f"Calculation {self.id} does not match its registered formula")
        expected = r.FORMULA_UNITS[self.formula_id]
        if self.output_unit != expected or len(self.input_ids) != len(set(self.input_ids)):
            raise ValueError(f"Calculation {self.id} has duplicate inputs or an incorrect unit")
        return self


TreeEvidence = Annotated[MetricNeed | ReportedAmountNeed | TextEvidenceNeed | CalculationNeed,
                         Field(discriminator="kind")]


class PlanningTreeProposal(r.V2Model):
    schema_version: Literal["QUESTION_TREE_V1"]
    contract_revision: Literal["unified_quality_1"]
    protocol_id: Literal["revenue_quality_v2"]
    input_goal_version: int = Field(gt=0)
    scope: r.FinancialScope | None
    goal: str | None
    answer_requirements: tuple[r.AnswerRequirement, ...]
    answer_items: tuple[AnswerItem, ...]
    clarification_questions: tuple[Text, ...]
    question_trees: tuple[QuestionTree, ...]
    evidence_needs: tuple[TreeEvidence, ...]

    @classmethod
    def from_receipt(cls, raw_text, original_question):
        """Read immutable planner bytes against the original question for ingest and replay."""

        payload = json.loads(raw_text)
        items = payload.get("answer_items") if isinstance(payload, dict) else None
        changed = False
        if isinstance(items, list):
            for item in items:
                spans = item.get("question_spans") if isinstance(item, dict) else None
                if not isinstance(spans, list):
                    continue
                for span in spans:
                    if not isinstance(span, dict) or set(span) != {"start", "end", "text"}:
                        continue
                    start, end, text = span["start"], span["end"], span["text"]
                    if type(start) is not int or type(end) is not int or not isinstance(text, str) or not text:
                        continue
                    if 0 <= start < end <= len(original_question) and original_question[start:end] == text:
                        continue
                    first = original_question.find(text)
                    if first >= 0 and original_question.find(text, first + 1) < 0:
                        span.update(start=first, end=first + len(text))
                        changed = True
        return cls.model_validate_json(json.dumps(payload) if changed else raw_text)

    @model_validator(mode="after")
    def linked_plan(self):
        if self.clarification_questions:
            if self.question_trees or self.evidence_needs:
                raise ValueError("A clarification response cannot contain trees or evidence needs")
            return self
        if self.scope is None or not self.goal or len(self.goal.strip()) < 2 or not self.answer_items:
            raise ValueError("A complete tree proposal needs a scope, goal and answer items")
        items = {item.item_id: item for item in self.answer_items}
        requirements = {item.requirement_id for item in self.answer_requirements}
        if (len(items) != len(self.answer_items) or len(requirements) != len(self.answer_requirements)
                or {item.parent_requirement_id for item in items.values()} != requirements):
            raise ValueError("The proposal needs unique answer items and their exact parent requirements")
        if Counter(tree.answer_item_id for tree in self.question_trees) != Counter(items.keys()):
            raise ValueError("Each answer item requires exactly one question tree")
        node_ids = [node.id for tree in self.question_trees for node in tree.nodes]
        if len(set(node_ids)) != len(node_ids):
            raise ValueError("Node IDs must be unique across question trees")
        evidence = {need.id: need for need in self.evidence_needs}
        if len(evidence) != len(self.evidence_needs):
            raise ValueError("Evidence IDs must be unique")
        self._validate_calculation_graph(evidence)
        used: set[str] = set()
        for tree in self.question_trees:
            company_ids = items[tree.answer_item_id].company_ids
            seen: set[str] = set()
            pending = [ref for node in tree.nodes if isinstance(node, LeafNode) for ref in node.evidence_ids]
            while pending:
                ref = pending.pop()
                if ref in seen:
                    continue
                need = evidence.get(ref)
                if need is None or need.company_id not in company_ids:
                    raise ValueError(f"Answer item {tree.answer_item_id} has unresolved or out-of-company evidence {ref}")
                seen.add(ref)
                if isinstance(need, CalculationNeed):
                    pending.extend(need.input_ids)
            used.update(seen)
        if used != evidence.keys():
            raise ValueError(f"Unreferenced evidence: {sorted(evidence.keys() - used)}")
        self.direct_route_groups()
        return self

    def direct_route_groups(self):
        """Resolve explicitly declared alternatives, never infer them from prose."""
        evidence = {need.id: need for need in self.evidence_needs}
        groups = {}
        for tree in self.question_trees:
            nodes = {node.id: node for node in tree.nodes}
            for parent in tree.nodes:
                if not isinstance(parent, SplitNode) or parent.combine.direct_route_mode is None:
                    continue
                routes, companies = {}, set()
                for child_id in parent.child_ids:
                    child = nodes[child_id]
                    if not isinstance(child, LeafNode):
                        raise ValueError("直接证据路线必须是父问的直接叶节点")
                    required = [evidence[ref] for ref in child.evidence_ids if evidence[ref].mandatory]
                    if not required or any(
                        not isinstance(need, TextEvidenceNeed) or need.evidence_role != "DIRECT_OBSERVATION"
                        or isinstance(need.source_target, NewsSearchTarget) for need in required
                    ):
                        raise ValueError("每条直接证据路线须有独立的必需直接观测，不可替代计算输入、公司陈述或间接线索")
                    routes[child_id] = tuple(need.id for need in required)
                    companies.update(need.company_id for need in required)
                if len(companies) != 1:
                    raise ValueError("同一父问的直接证据路线须针对同一家公司")
                groups[parent.id] = routes
        return groups

    @staticmethod
    def _validate_calculation_graph(evidence):
        pending_counts = {}
        dependents: dict[str, list[str]] = {}
        for need in evidence.values():
            if not isinstance(need, CalculationNeed):
                continue
            pending_counts[need.id] = 0
            for ref in need.input_ids:
                source = evidence.get(ref)
                if not isinstance(source, (MetricNeed, ReportedAmountNeed, CalculationNeed)) or source.company_id != need.company_id:
                    raise ValueError(f"Calculation {need.id} has invalid numeric input {ref}")
                if isinstance(source, CalculationNeed):
                    pending_counts[need.id] += 1
                    dependents.setdefault(ref, []).append(need.id)
        ready = [ref for ref, count in pending_counts.items() if not count]
        while ready:
            ref = ready.pop()
            del pending_counts[ref]
            for dependent in dependents.get(ref, ()):
                pending_counts[dependent] -= 1
                if not pending_counts[dependent]:
                    ready.append(dependent)
        if pending_counts:
            raise ValueError(f"Cyclic calculation inputs: {sorted(pending_counts)}")

    def validate_request(self, request: r.PlanningRequest, scope: r.FinancialScope, goal_version: int,
                         complexity: PlanningComplexityLimits | None = None):
        """Validate supplied anchors and scope against the immutable planning request."""
        if self.input_goal_version != goal_version or (self.scope is not None and self.scope != scope):
            raise ValueError("Planning goal or resolved scope differs from the request")
        validate_items(self.answer_items, self.answer_requirements, scope, request.question)
        for need in self.evidence_needs:
            if need.company_id not in scope.companies:
                raise ValueError(f"Evidence {need.id} is outside the company scope")
            if isinstance(need, (MetricNeed, ReportedAmountNeed)) and need.fiscal_year not in scope.fiscal_years:
                raise ValueError(f"Evidence {need.id} is outside the observation periods")
            if isinstance(need, (MetricNeed, ReportedAmountNeed, TextEvidenceNeed)):
                target = need.source_target
                if isinstance(target, NewsSearchTarget) and target.published_through > scope.as_of:
                    raise ValueError(f"News evidence {need.id} ends after the cutoff")
        if self.clarification_questions:
            return
        if complexity is not None:
            self._validate_complexity(complexity)
        limits = explicit_request_constraints(request.question)
        covered = {offset for item in self.answer_items if item.origin == "EXPLICIT_USER_REQUEST"
                   for span in item.question_spans for offset in range(span.start, span.end)}
        for clause in limits["clauses"]:
            if any(offset not in covered and not request.question[offset].isspace()
                   for offset in range(clause["start"], clause["end"])):
                raise ValueError(f"原问明确要求未完整关联问项：{clause['text']}")
        news = {need.id: need.mandatory for need in self.evidence_needs if isinstance(need, TextEvidenceNeed)
                and isinstance(need.source_target, NewsSearchTarget)}
        for obligation in limits["news_obligations"]:
            owners = {item.item_id for item in self.answer_items if item.origin == "EXPLICIT_USER_REQUEST"
                      and any(span.start <= obligation["start"] < span.end for span in item.question_spans)}
            if not any(news.get(ref) == obligation["mandatory"] for tree in self.question_trees
                       if tree.answer_item_id in owners for node in tree.nodes if isinstance(node, LeafNode)
                       for ref in node.evidence_ids):
                raise ValueError("对应问项缺少必需的报道证据" if obligation["mandatory"] else "对应问项缺少可选的报道证据")
        if limits["consolidated_only"] and any(isinstance(need, (MetricNeed, ReportedAmountNeed))
                and need.statement_scope != "CONSOLIDATED" for need in self.evidence_needs):
            raise ValueError("规划数据与用户明确指定的合并口径冲突")

    def _validate_complexity(self, limits):
        if sum(len(tree.nodes) for tree in self.question_trees) > limits.maximum_nodes:
            raise ValueError(f"规划节点超过本任务上限 {limits.maximum_nodes}")
        if len(self.evidence_needs) > limits.maximum_evidence_needs:
            raise ValueError(f"证据需求超过本任务上限 {limits.maximum_evidence_needs}")
        for tree in self.question_trees:
            nodes = {node.id: node for node in tree.nodes}
            pending = [(tree.root_id, 1)]
            while pending:
                node_id, depth = pending.pop()
                if depth > limits.maximum_depth:
                    raise ValueError(f"问项 {tree.answer_item_id} 的节点 {node_id} 超过本任务深度 {limits.maximum_depth}")
                node = nodes[node_id]
                if isinstance(node, SplitNode):
                    pending.extend((child_id, depth + 1) for child_id in node.child_ids)
