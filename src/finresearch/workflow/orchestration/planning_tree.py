"""Compile validated question trees against the application-owned directory."""

from collections import defaultdict
import re
from typing import Literal
import unicodedata

from pydantic import Field

from finresearch.contracts.metrics import stable_sha256
from finresearch.contracts.planning_tree import (
    PLANNING_EXECUTION_POLICY, SOURCE_MAPPING_RECOVERY,
    AnnualMetricTarget, CalculationNeed, ExactSourceConstraint, ExactTarget, FilingSearchTarget,
    LeafNode, MappedMetricLocation, MetricNeed, NewsSearchTarget, PlanningCatalog,
    PlanningTreeProposal, ReportedAmountNeed, ReviewedExcerptLocation,
    ReviewedNeedTrace, TextEvidenceNeed, TreeExecutionReview, explicit_request_constraints,
)
from finresearch.contracts.quality_v1 import MaterialNeedQuality, PlanProposalQuality
from finresearch.contracts.research_v2 import Company, Digest, Identifier, PlanningRequest, V2Model


class EvidenceUse(V2Model):
    answer_item_id: Identifier
    parent_requirement_id: Identifier
    leaf_id: Identifier


from finresearch.contracts.planning_tree import StatementField


class MaterialBinding(V2Model):
    evidence_id: Identifier
    company_id: Company
    uses: tuple[EvidenceUse, ...]
    mandatory: bool
    status: Literal["READY", "PENDING_SEARCH", "AWAITING_C2", "UNMAPPED", "SOURCE_MISMATCH"]
    reason: str
    need: MaterialNeedQuality | None = None
    metric_location: MappedMetricLocation | None = None
    fallback_metric: MappedMetricLocation | None = Field(default=None, exclude_if=lambda value: value is None)
    statement: StatementField | None = Field(default=None, exclude_if=lambda v: v is None)


class LeafReviewFinding(V2Model):
    answer_item_id: Identifier
    leaf_id: Identifier
    code: Literal["NUMERIC_EVIDENCE_INSUFFICIENT", "LEAF_COMPANY_MISMATCH",
                  "COLLECTION_EVIDENCE_MIXED", "INDIRECT_COLLECTION_CLAIM"]
    detail: str


class TreeMaterialCompilation(V2Model):
    planning_sha256: Digest
    catalog_sha256: Digest
    bindings: tuple[MaterialBinding, ...]
    semantic_findings: tuple[LeafReviewFinding, ...] = Field(default=(), exclude_if=lambda value: not value)

    direct_routes: dict[Identifier, dict[Identifier, tuple[Identifier, ...]]] = Field(
        default_factory=dict, exclude_if=lambda value: not value)

    def route_gaps(self):
        """Parent -> child -> unmapped prerequisites, using the final bindings."""
        mapped = {b.evidence_id for b in self.bindings if b.need is not None
                  and b.status in {"READY", "PENDING_SEARCH"}}
        return {parent: {child: [ref for ref in required if ref not in mapped]
                         for child, required in routes.items()} for parent, routes in self.direct_routes.items()}

    def _bypassed_leaves(self):
        return {child for routes in self.route_gaps().values() if any(not gap for gap in routes.values())
                for child, gap in routes.items() if gap}

    def execution_bindings(self):
        """Retain every complete route and every use outside a bypassed leaf."""
        skipped = self._bypassed_leaves()
        rows = {}
        for binding in self.bindings:
            uses = tuple(use for use in binding.uses if use.leaf_id not in skipped)
            if not uses:
                continue
            if uses != binding.uses:
                need = binding.need
                if need is not None:
                    need = need.model_copy(update={
                        "answer_item_ids": tuple(dict.fromkeys(use.answer_item_id for use in uses)),
                        "answer_requirement_ids": tuple(dict.fromkeys(use.parent_requirement_id for use in uses)),
                    })
                binding = binding.model_copy(update={"uses": uses, "need": need})
            rows[binding.evidence_id] = binding
        return rows

    @property
    def digest(self):
        return stable_sha256(self.model_dump(mode="json"))

    @property
    def blocking(self):
        skipped = self._bypassed_leaves()
        return tuple(b for b in self.bindings if b.mandatory and (
            b.status == "SOURCE_MISMATCH" or
            (b.status == "UNMAPPED" and any(use.leaf_id not in skipped for use in b.uses))))

    def legacy_proposal(self, proposal):
        """Adapt only executable needs to the existing review contract."""
        data = proposal.model_dump(mode="json")
        if self.planning_sha256 != stable_sha256(data):
            raise ValueError("Original tree proposal differs from its material compilation")
        return PlanProposalQuality.model_validate({
            **{key: value for key, value in data.items()
               if key not in {"schema_version", "question_trees", "evidence_needs"}},
            "needs": tuple(b.need for b in self.execution_bindings().values() if b.need is not None),
        })


class MaterialReviewScope(V2Model):
    """Original leaf and evidence identities eligible for local amount review."""
    company_id: Company
    amount_leaf: EvidenceUse
    amount_evidence_id: Identifier
    deferred_leaves: tuple[EvidenceUse, ...]
    missing_required_evidence_ids: tuple[Identifier, ...]

    @property
    def deferred_item_ids(self):
        return frozenset(leaf.answer_item_id for leaf in self.deferred_leaves)


class TreePlanningResult(V2Model):
    request: PlanningRequest
    proposal: PlanningTreeProposal
    catalog: PlanningCatalog
    compilation: TreeMaterialCompilation | None
    work_item_id: Identifier
    receipt_sha256: Digest
    source_lock_sha256: Digest
    allow_local_item_limits: bool = Field(default=False, exclude_if=lambda value: not value)

    @property
    def semantic_blockers(self):
        findings = self.compilation.semantic_findings if self.compilation is not None else ()
        if not self.allow_local_item_limits:
            return findings
        return tuple(f for f in findings if f.code == 'LEAF_COMPANY_MISMATCH')

    @property
    def unqueried_disclosures(self):
        """A mandatory disclosure is isolated only alongside an executable required parent."""
        if not self.allow_local_item_limits or self.compilation is None:
            return frozenset()
        needs = self.compilation.legacy_proposal(self.proposal).needs
        required = {r.requirement_id for r in self.proposal.answer_requirements if r.mandatory}
        disclosure = {r.requirement_id for r in self.proposal.answer_requirements if r.kind == 'DISCLOSURE_CONTEXT'}
        result = set()
        for company in self.catalog.scope.companies:
            applicable = {i.parent_requirement_id for i in self.proposal.answer_items
                          if company in i.company_ids and i.mandatory}
            available = tuple(n for n in needs if n.company_id == company)
            queried = {rid for n in available if n.kind == 'TEXT_EVIDENCE' for rid in n.answer_requirement_ids}
            missing = (required & disclosure & applicable) - queried
            ready = {rid for n in available for rid in n.answer_requirement_ids if rid in applicable - missing}
            if ready:
                result.update((company, parent) for parent in missing)
        return frozenset(result)

    @property
    def unavailable_inputs(self):
        """Keep absent financial inputs on their own leaves when another read can run."""
        if not self.allow_local_item_limits or not self.compilation:
            return frozenset()
        rows = self.compilation.execution_bindings()
        if not any(row.need and row.status in {"READY", "PENDING_SEARCH"} for row in rows.values()):
            return frozenset()
        missing = {key for key, row in rows.items() if row.status == "UNMAPPED"}
        return frozenset(n.id for n in self.proposal.evidence_needs if n.id in missing and (
            isinstance(n, MetricNeed) and not isinstance(n.source_target, ExactTarget)
            or isinstance(n, CalculationNeed) and missing.intersection(n.input_ids)))

    @property
    def execution_blockers(self):
        blockers = self.compilation.blocking if self.compilation is not None else ()
        deferred = self.unqueried_disclosures
        unavailable = self.unavailable_inputs
        evidence = {n.id: n for n in self.proposal.evidence_needs}
        return tuple(b for b in blockers if b.evidence_id not in unavailable and (
                     b.status != 'UNMAPPED' or not isinstance(evidence[b.evidence_id], TextEvidenceNeed)
                     or any((b.company_id, use.parent_requirement_id) not in deferred for use in b.uses)))

    @property
    def digest(self):
        return stable_sha256(self.model_dump(mode="json"))


    @property
    def unmapped_optional_background_parents(self) -> frozenset[tuple[str, str]]:
        """Only original optional news with no executable binding may skip retrieval."""
        compilation = self.compilation
        limits = explicit_request_constraints(self.request.question)
        if compilation is None or self.execution_blockers or self.semantic_blockers or not limits["optional_news"]:
            return frozenset()

        optional_items = set()
        for item in self.proposal.answer_items:
            if item.mandatory or item.answer_mode != "BACKGROUND" or item.origin != "EXPLICIT_USER_REQUEST":
                continue
            obligations = [o for o in limits["news_obligations"]
                           if any(span.start <= o["start"] < span.end for span in item.question_spans)]
            overlaps_directive = any(span.start < clause["end"] and clause["start"] < span.end
                                     for span in item.question_spans for clause in limits["clauses"])
            if obligations and not any(o["mandatory"] for o in obligations) and not overlaps_directive:
                optional_items.add(item.item_id)

        news_ids = {n.id for n in self.proposal.evidence_needs if isinstance(n, TextEvidenceNeed)
                    and isinstance(n.source_target, NewsSearchTarget)}
        skippable = set()
        for parent in self.proposal.answer_requirements:
            if parent.mandatory or parent.kind != "DISCLOSURE_CONTEXT":
                continue
            for company in self.catalog.scope.companies:
                items = {i.item_id for i in self.proposal.answer_items
                         if i.parent_requirement_id == parent.requirement_id and company in i.company_ids}
                if not items or not items <= optional_items:
                    continue
                bindings = [binding for binding in compilation.bindings if binding.company_id == company
                            and any(use.answer_item_id in items for use in binding.uses)]
                covered = {use.answer_item_id for binding in bindings for use in binding.uses} & items
                if covered == items and all(binding.evidence_id in news_ids and not binding.mandatory
                                            and binding.status == "UNMAPPED" and binding.need is None
                                            for binding in bindings):
                    skippable.add((company, parent.requirement_id))
        return frozenset(skippable)

    @property
    def material_review_scope(self) -> MaterialReviewScope | None:
        """One independent local amount may enter review while required news is unmapped."""
        compilation = self.compilation
        if (compilation is None or not compilation.blocking or compilation.semantic_findings
                or len(self.catalog.scope.companies) != 1
                or any(len(tree.nodes) != 1 for tree in self.proposal.question_trees)):
            return None

        evidence = {need.id: need for need in self.proposal.evidence_needs}
        amounts, news = [], []
        for binding in compilation.execution_bindings().values():
            need = evidence[binding.evidence_id]
            if (isinstance(need, ReportedAmountNeed) and binding.status == "AWAITING_C2"
                    and binding.mandatory and binding.need is not None and len(binding.uses) == 1
                    and isinstance(need.source_target, FilingSearchTarget) and need.source_target.kind == "FILING_TABLE"
                    and need.table_target is not None and need.unit == "CNY_YUAN"):
                amounts.append(binding)
            elif (isinstance(need, TextEvidenceNeed) and isinstance(need.source_target, NewsSearchTarget)
                    and binding.status == "UNMAPPED" and binding.need is None):
                news.append(binding)
            else:
                return None
        if len(amounts) != 1:
            return None
        amount, = amounts
        leaf, = amount.uses
        deferred = []
        for binding in news:
            for use in binding.uses:
                if use.parent_requirement_id != leaf.parent_requirement_id:
                    deferred.append(use)
                elif binding.mandatory or use != leaf:
                    return None
        item = next(i for i in self.proposal.answer_items if i.item_id == leaf.answer_item_id)
        parent = next(r for r in self.proposal.answer_requirements if r.requirement_id == leaf.parent_requirement_id)
        need = evidence[amount.evidence_id]
        report_year = need.source_target.reporting_year
        if (not item.mandatory or not parent.mandatory or item.answer_mode != "ANALYSIS"
                or need.fiscal_year > report_year
                or not any(doc.company_id == amount.company_id and doc.reporting_year == report_year
                           and doc.document_type == "ANNUAL_REPORT_FULL" and doc.published_on <= self.catalog.scope.as_of
                           for doc in self.catalog.documents)):
            return None
        return MaterialReviewScope(company_id=amount.company_id, amount_leaf=leaf, amount_evidence_id=amount.evidence_id,
            deferred_leaves=tuple(dict.fromkeys(deferred)),
            missing_required_evidence_ids=tuple(binding.evidence_id for binding in compilation.blocking))


def _evidence_uses(proposal, evidence):
    items = {item.item_id: item for item in proposal.answer_items}
    uses = defaultdict(list)
    for tree in proposal.question_trees:
        item = items[tree.answer_item_id]
        for node in tree.nodes:
            if not isinstance(node, LeafNode):
                continue
            use = EvidenceUse(answer_item_id=item.item_id,
                parent_requirement_id=item.parent_requirement_id, leaf_id=node.id)
            pending, visited = list(node.evidence_ids), set()
            while pending:
                evidence_id = pending.pop()
                if evidence_id in visited:
                    continue
                visited.add(evidence_id)
                uses[evidence_id].append(use)
                desc = evidence[evidence_id]
                if isinstance(desc, CalculationNeed):
                    pending.extend(desc.input_ids)
    return {evidence_id: tuple(entries) for evidence_id, entries in uses.items()}


def _need(desc, uses, purpose, **arguments):
    return MaterialNeedQuality(local_id=desc.id, company_id=desc.company_id, purpose=desc.purpose,
        mandatory=desc.mandatory, answer_item_ids=tuple(dict.fromkeys(use.answer_item_id for use in uses)),
        answer_requirement_ids=tuple(dict.fromkeys(use.parent_requirement_id for use in uses)),
        origin="BASE_PREPARATION", completion_condition=purpose, priority_reason="来自规划树的证据需求",
        **arguments)


def matching_cells(desc, locations):
    target = desc.source_target
    if not (isinstance(target, AnnualMetricTarget) or
            isinstance(target, FilingSearchTarget) and target.kind == "FILING_TABLE"):
        return []
    return [loc for loc in locations
            if (loc.company_id, loc.metric_id, loc.fiscal_year, loc.statement_scope, loc.unit)
            == (desc.company_id, desc.metric_id, desc.fiscal_year, desc.statement_scope, desc.unit)
            and (isinstance(target, AnnualMetricTarget) or loc.reporting_year == target.reporting_year)]


def _source_binding(desc, uses, locations):
    fields = dict(evidence_id=desc.id, company_id=desc.company_id, mandatory=desc.mandatory, uses=uses)
    target = desc.source_target
    if isinstance(target, ExactTarget):
        location = locations.get(target.locator_id)
        if location is None:
            return MaterialBinding(**fields, status="UNMAPPED", reason="所填精确定位未在本次任务目录登记")
        if (not isinstance(desc, MetricNeed) or (location.company_id, location.metric_id,
                location.fiscal_year, location.statement_scope, location.unit) !=
                (desc.company_id, desc.metric_id, desc.fiscal_year, desc.statement_scope, desc.unit)):
            return MaterialBinding(**fields, status="SOURCE_MISMATCH",
                reason="所填定位与请求的公司、指标、财年、报表口径或单位不一致")
        reason = "按登记的文档、表头、页、行标签和指定列取值，并核对实际来源"
        return MaterialBinding(**fields, status="READY", reason=reason, metric_location=location,
            need=_need(desc, uses, reason, kind="METRIC", metric_id=desc.metric_id, fiscal_year=desc.fiscal_year))
    if isinstance(target, NewsSearchTarget):
        return MaterialBinding(**fields, status="UNMAPPED", reason="当前离线入口未登记第三方新闻通路")
    if isinstance(desc, ReportedAmountNeed):
        if desc.table_target is None or target.kind != "FILING_TABLE":
            return MaterialBinding(**fields, status="UNMAPPED", reason="报表金额缺少结构化目标报表或项目")
        reason = "等待审阅登记原文范围和相应年度的金额取值规则"
        return MaterialBinding(**fields, status="AWAITING_C2", reason=reason,
            need=_need(desc, uses, reason, kind="TEXT_EVIDENCE", fiscal_year=target.reporting_year, query=target.query))
    if isinstance(desc, MetricNeed):
        matches = matching_cells(desc, locations.values())
        if len(matches) == 1:
            reason = "按本地已核验年报行列读取"
            return MaterialBinding(**fields, status="READY", reason=reason, metric_location=matches[0],
                need=_need(desc, uses, reason, kind="METRIC", metric_id=desc.metric_id, fiscal_year=desc.fiscal_year))
        if matches:
            return MaterialBinding(**fields, status="UNMAPPED", reason="有多份同口径报表，尚未确定唯一版本")
        return MaterialBinding(**fields, status="UNMAPPED", reason="该指标还缺少与所需口径和年度对应的登记定位")
    reason = "在指定报告年度内按检索词寻找来源，保留实际命中的出处"
    return MaterialBinding(**fields, status="PENDING_SEARCH", reason=reason,
        need=_need(desc, uses, reason, kind="TEXT_EVIDENCE", fiscal_year=target.reporting_year, query=target.query))


def _registered_input(desc):
    if isinstance(desc, MetricNeed):
        return f"{desc.metric_id}_{desc.fiscal_year}"
    if isinstance(desc, CalculationNeed):
        return desc.calculation_slot
    return None


_STRONG_CLAIM = re.compile(
    r"(?<!不)(?<!不能)(?<!不得)(?<!无法)(?<!不足以)(?<!能否)(?<!能不能)(?<!是否能)"
    r"(?:证明|证实)[^。；！？\n]{0,35}(?:因果|长期经营质量)"
)


def _company_findings(tree, companies, evidence, aliases):
    if not aliases:
        return []
    nodes = {node.id: node for node in tree.nodes}
    pending = [(tree.root_id, set(companies))]
    findings = []
    while pending:
        node_id, inherited = pending.pop()
        node = nodes[node_id]
        question = node.question.casefold()
        named = {code for code, names in aliases.items()
                 if any(name.casefold() in question for name in (code, *names))}
        expected = named or inherited
        if not isinstance(node, LeafNode):
            pending.extend((child, expected) for child in reversed(node.child_ids))
        elif {evidence[ref].company_id for ref in node.evidence_ids} != expected:
            findings.append(LeafReviewFinding(answer_item_id=tree.answer_item_id, leaf_id=node.id,
                code="LEAF_COMPANY_MISMATCH", detail="叶节点引用的证据须覆盖该问明确适用的公司：" + "、".join(sorted(expected))))
    return findings


_RECEIPT_FACT = re.compile(r"(?:实际|逐笔)(?:回款|收款)(?:日|时间|时点|天数|周期|记录)?|期后(?:收回|回款)")
_AGING = re.compile(r"账龄|逾期(?:余额|金额|情况)")
_AFFIRM_COLLECTION = re.compile(r"(?:证明|证实|断定|认定|判定|判断)[^。；，,？?\n]{0,24}(?:回款|收款)"
                                r"[^。；，,？?\n]{0,12}(?:变慢|放缓|延长|拉长)")
_QUALIFIED_CLAIM = re.compile(r"(?:不|未|不能|不应|不得|无法|不足以|难以|能否|是否(?:能|足以)?)"
                              r"(?:单独|直接|据此|独立|由此|有证据)*$")


def _collection_finding(node, texts):
    if not re.search(r"收款|回款", node.question + node.check):
        return None
    indirect = False
    direct = False
    for need in texts:
        query = getattr(need.source_target, "query", "")
        has_receipts = bool(_RECEIPT_FACT.search(query))
        has_aging = bool(_AGING.search(query))
        if has_receipts and has_aging:
            return "COLLECTION_EVIDENCE_MIXED", f"{need.id} 同时检索实际收款与账龄或逾期线索，请分别列需求并核查"
        indirect |= has_aging or need.evidence_role in {"INDIRECT_INDICATOR", "COMPANY_STATEMENT"}
        direct |= (has_receipts and need.evidence_role not in {"INDIRECT_INDICATOR", "COMPANY_STATEMENT"}
                   or need.evidence_role == "DIRECT_OBSERVATION" and not has_aging)
    if indirect and not direct and any(not _QUALIFIED_CLAIM.search(node.check[:m.start()])
                                       for m in _AFFIRM_COLLECTION.finditer(node.check)):
        return "INDIRECT_COLLECTION_CLAIM", "账龄、逾期余额或公司解释只能作为线索，判断实际回款变慢需要可比的收款证据"
    return None


def _inspect_leaf_evidence(proposal, evidence, catalog):
    findings = []
    owners = {item.item_id: item.company_ids for item in proposal.answer_items}
    for tree in proposal.question_trees:
        findings.extend(_company_findings(tree, owners[tree.answer_item_id], evidence, catalog.company_aliases))
        for node in tree.nodes:
            if not isinstance(node, LeafNode):
                continue
            texts = [evidence[ref] for ref in node.evidence_ids if isinstance(evidence[ref], TextEvidenceNeed)]
            finding = _collection_finding(node, texts)
            if not texts and _STRONG_CLAIM.search(node.check):
                finding = ("NUMERIC_EVIDENCE_INSUFFICIENT", "此叶仅列数值和登记计算，现有证据不足以证明所写的因果或长期经营质量结论")
            if finding:
                findings.append(LeafReviewFinding(answer_item_id=tree.answer_item_id, leaf_id=node.id,
                    code=finding[0], detail=finding[1]))
    return tuple(findings)


def compile_tree_materials(proposal, catalog):
    """Keep unsupported requests visible and do not substitute a different source."""
    proposal = PlanningTreeProposal.model_validate(proposal)
    catalog = PlanningCatalog.model_validate(catalog)
    if proposal.scope != catalog.scope or proposal.clarification_questions:
        raise ValueError("Material compilation requires a complete proposal and matching catalog scope")
    evidence = {desc.id: desc for desc in proposal.evidence_needs}
    locations = {entry.locator_id: entry for entry in catalog.metric_locations}
    uses = _evidence_uses(proposal, evidence)
    bindings = {desc.id: _source_binding(desc, uses[desc.id], locations) for desc in evidence.values()
                if not isinstance(desc, CalculationNeed)}
    pending = {desc.id: desc for desc in evidence.values() if isinstance(desc, CalculationNeed)}
    while pending:
        ready = [desc for desc in pending.values() if all(ref in bindings for ref in desc.input_ids)]
        for desc in ready:
            references = tuple(_registered_input(evidence[ref]) for ref in desc.input_ids)
            definition = catalog.calculation_slots.get(desc.calculation_slot)
            fields = dict(evidence_id=desc.id, company_id=desc.company_id, mandatory=desc.mandatory, uses=uses[desc.id])
            if definition is None or (references, desc.formula_id) != (definition.inputs, definition.formula):
                binding = MaterialBinding(**fields, status="SOURCE_MISMATCH", reason="计算公式或输入顺序与登记计算槽不一致")
            elif any(bindings[ref].need is None for ref in desc.input_ids):
                binding = MaterialBinding(**fields, status="UNMAPPED", reason="计算所需的规划证据尚无可执行来源")
            else:
                reason = "使用对应证据和登记计算槽，保留不可计算的具体状态"
                binding = MaterialBinding(**fields, status="READY", reason=reason,
                    need=_need(desc, uses[desc.id], reason, kind="CALCULATION", formula_id=desc.formula_id,
                               calculation_slot=desc.calculation_slot))
            bindings[desc.id] = binding
            del pending[desc.id]
    return TreeMaterialCompilation(planning_sha256=stable_sha256(proposal.model_dump(mode="json")),
        catalog_sha256=catalog.digest, bindings=tuple(bindings[desc.id] for desc in proposal.evidence_needs),
        semantic_findings=_inspect_leaf_evidence(proposal, evidence, catalog), direct_routes=proposal.direct_route_groups())


_STATEMENT_LABELS = {
    "BALANCE_SHEET": "资产负债表",
    "INCOME_STATEMENT": "利润表",
    "CASH_FLOW_STATEMENT": "现金流量表",
    "CHANGES_IN_EQUITY": "所有者权益变动表",
}
_STATEMENT_HEADING = re.compile(
    r"(?:\d+[、.．]\s*)?((?:合并|母公司)(?:资产负债|利润|现金流量|所有者权益变动)表)"
)


def _normalized_row(label):
    return "".join(unicodedata.normalize("NFKC", label).split())


def verify_single_value_review(tree, registry, source_pages):
    """A single metric permits C2 evidence for its own original header and row."""
    from finresearch.contracts.context_quality_v2 import EvidenceRegistry

    registry = EvidenceRegistry.model_validate(registry)
    company, = {r.company_id for r in registry.requirements}
    bindings = [b for b in tree.compilation.bindings if b.company_id == company] if tree.compilation else ()
    if len(bindings) != 1:
        raise ValueError("单值模板缺少唯一的登记指标及来源位置")
    if bindings[0].evidence_id in tree.unavailable_inputs and not registry.slices:
        return
    location = bindings[0].metric_location
    if location is None:
        if bindings[0].statement is not None and not registry.slices:
            return
        raise ValueError("单值模板的原文范围须属于已登记的报表位置")
    if not registry.slices:
        return
    heading = source_pages[location.document_id, location.header_page].normalized_text.splitlines()
    header_lines = [number for number, line in enumerate(heading, 1)
                    if any(text in line for text in location.header_excerpts)]
    value = source_pages[location.document_id, location.pdf_page].normalized_text.splitlines()
    row_starts = [number for number, line in enumerate(value, 1) if line.startswith(location.row_prefix)]
    if not header_lines or len(row_starts) != 1:
        raise ValueError("单值模板无法建立登记表头和目标行的唯一核验范围")
    permitted = defaultdict(list)
    permitted[location.header_page].extend(header_lines)
    permitted[location.pdf_page].extend((row_starts[0], row_starts[0] + location.row_line_count - 1))
    for source in registry.slices:
        page = source.origin.pdf_page
        if (source.origin.document_id != location.document_id or source.fiscal_year != location.reporting_year
                or page not in permitted or source.line_start < min(permitted[page])
                or source.line_start + source.text.count("\n") > max(permitted[page])):
            raise ValueError("单值模板的 C2 原文超出该指标登记表头和目标行")


def _verify_amount_target(desc, rule, sources, source_pages, row_aliases):
    from finresearch.workflow.evidence.context_derived_amounts import parse_reviewed_cell

    approved = desc.table_target
    if approved is None:
        raise ValueError("C2 amount binding is missing its structured financial table target")
    scope_label = "合并" if desc.statement_scope == "CONSOLIDATED" else "母公司"
    statement = scope_label + _STATEMENT_LABELS[approved.statement]
    allowed_rows = {_normalized_row(label) for label in
                    (approved.row_label, *row_aliases.get(statement, {}).get(approved.row_label, ()))}
    if _normalized_row(rule.row_label) not in allowed_rows:
        raise ValueError("C2 amount rule row does not match the original financial item")

    cell = rule.reference_value_range
    parent = next(source for source in sources
                  if source.origin.source_ref == cell.source_ref and source.origin.locator_index == cell.locator_index
                  and source.origin.start <= cell.start < cell.end <= source.origin.end)
    value_position = (cell.pdf_page, parent.line_start + parent.text[:cell.start - parent.origin.start].count("\n"))
    headings = sorted(((page_number, number), heading[1])
                      for (document_id, page_number), page in source_pages.items()
                      if document_id == cell.document_id
                      for number, line in enumerate(page.normalized_text.splitlines(), 1)
                      if (heading := _STATEMENT_HEADING.fullmatch(line.strip())) is not None)
    following = next((position for position, _ in headings if position > value_position), None)
    matched = next(((position, name) for position, name in reversed(headings) if position <= value_position), None)
    if matched is None or matched[1] != statement:
        raise ValueError("C2 amount rule cell does not belong to the requested statement")
    preceding = matched[0]
    if not any((source.origin.pdf_page, number) == preceding and (heading := _STATEMENT_HEADING.fullmatch(line.strip()))
               and heading[1] == statement
               for source in sources for number, line in enumerate(source.text.splitlines(), source.line_start)):
        raise ValueError("C2 amount window must include the requested statement heading")

    def inside_statement(page, line):
        position = page, line
        return preceding <= position and (following is None or position < following)

    # The chosen row, units and columns must be justified inside the very same
    # physical statement. Supplying an approved header from another statement
    # cannot make a real row sufficient.
    parsed = parse_reviewed_cell(sources, rule, line_allowed=inside_statement)
    if parsed.source_range != cell or parsed.header_sha256 != rule.header_sha256:
        raise ValueError("C2 amount column is outside the requested statement")


def review_tree_execution(execution, tree, registry, declarations, amounts, *, source_pages, row_aliases):
    """Attach program-owned source bindings and provenance to the C2 plan."""
    from finresearch.contracts.context_requirements import FrozenExecutionPlan
    from finresearch.contracts.context_quality_v2 import EvidenceRegistry

    if (tree.compilation is None or tree.semantic_blockers
            or tree.execution_blockers and tree.material_review_scope is None):
        raise ValueError("Tree execution requires a complete and executable original plan")
    registry = EvidenceRegistry.model_validate(registry)
    company = execution.company_id
    bindings = {ref: b for ref, b in tree.compilation.execution_bindings().items() if b.company_id == company}
    evidence = {n.id: n for n in tree.proposal.evidence_needs if n.company_id == company}
    slices = {source.origin: source for source in registry.slices}
    requirements = {r.item_id: r for r in registry.requirements}
    amount_rules = {(rule.item_id, rule.facet_id, rule.rule_id): rule for rule in amounts.rules} if amounts else {}
    base = {need.local_id: need for need in execution.base_needs}
    planned = {need.local_id: need for need in execution.planned_needs}
    traces, constraints, upgraded = {}, {}, {}
    amount_owners = defaultdict(dict)
    for declaration in declarations:
        requirement = requirements[declaration["item_id"]]
        for facet_input in declaration.get("facets", ()):
            facet = next(f for f in requirement.facets if f.facet_id == facet_input["facet_id"])
            for link in facet_input.get("planning_bindings", ()):
                if (not requirement.confirmed or set(link) - {"evidence_id", "alternative_index", "amount_rule_id"}
                        or "evidence_id" not in link or type(link.get("alternative_index")) is not int):
                    raise ValueError("C2 planning binding needs a confirmed evidence ID and alternative index")
                evidence_id = link["evidence_id"]
                desc, binding = evidence.get(evidence_id), bindings.get(evidence_id)
                alt, rule_id = link["alternative_index"], link.get("amount_rule_id")
                if (binding is None or not isinstance(desc, (ReportedAmountNeed, TextEvidenceNeed))
                        or not isinstance(desc.source_target, FilingSearchTarget)
                        or not 0 <= alt < len(facet.alternatives)
                        or not any(use.answer_item_id == requirement.item_id for use in binding.uses)):
                    raise ValueError("C2 planning binding does not match the original question, source or evidence target")
                if isinstance(desc, ReportedAmountNeed):
                    rule = amount_rules.get((requirement.item_id, facet.facet_id, rule_id))
                    if (rule is None or rule.alternative_index != alt or rule.fiscal_year != desc.fiscal_year
                            or desc.unit != "CNY_YUAN"):
                        raise ValueError("C2 amount binding must use the matching reviewed rule, fiscal year and unit")
                    regions = rule.reference_regions
                    _verify_amount_target(desc, rule, tuple(slices[region] for region in regions), source_pages, row_aliases)
                    # A shared read must still authorize the very same cell for
                    # each owner. Only the per-item registration may differ.
                    owners = amount_owners[evidence_id]
                    if requirement.item_id in owners:
                        raise ValueError("Duplicate amount binding for the same question")
                    owners[requirement.item_id] = rule_id
                    target = rule.model_dump(mode='json', exclude={'rule_id', 'item_id', 'facet_id'})
                else:
                    if rule_id is not None:
                        raise ValueError("C2 text evidence cannot impersonate a reviewed amount")
                    regions = facet.alternatives[alt]
                    target = regions
                if evidence_id in upgraded:
                    if upgraded[evidence_id] == target:
                        continue
                    raise ValueError("Conflicting C2 planning binding for the same evidence ID")
                upgraded[evidence_id] = target
                previous = base.pop(evidence_id, None) or planned.pop(evidence_id, None)
                for index, region in enumerate(regions):
                    source = slices[region]
                    if source.fiscal_year != desc.source_target.reporting_year:
                        raise ValueError("C2 actual document reporting year differs from the original evidence target")
                    location = ReviewedExcerptLocation(company_id=company, reporting_year=source.fiscal_year,
                        document_id=region.document_id, document_sha256=region.document_sha256,
                        corpus_snapshot_id=region.snapshot_id, pdf_page=region.pdf_page, line_start=source.line_start,
                        line_end=source.line_start + source.text.count("\n"), text_sha256=source.text_sha256)
                    reason = "C2 审阅登记的原文范围" + (f"及金额规则 {rule_id}" if rule_id else "")
                    need = _need(desc, binding.uses, reason, kind="TEXT_EVIDENCE",
                                 fiscal_year=source.fiscal_year, query=desc.source_target.query)
                    need_id = evidence_id if index == 0 else "tree-range-" + stable_sha256([evidence_id, index])[:24]
                    origin = previous.origin if previous is not None else "BASE_PREPARATION"
                    need = MaterialNeedQuality.model_validate({**need.model_dump(mode="json"), "local_id": need_id, "origin": origin})
                    (base if origin == "BASE_PREPARATION" else planned)[need_id] = need
                    constraints[need_id] = ExactSourceConstraint(excerpt=location)
                    traces[need_id] = ReviewedNeedTrace(need_id=need_id, origin="C2_REVIEW", reason=reason,
                        answer_item_ids=need.answer_item_ids, leaf_ids=tuple(use.leaf_id for use in binding.uses),
                        evidence_id=evidence_id, amount_rule_id=rule_id)
    for key, trace in traces.items():
        owners = amount_owners.get(trace.evidence_id)
        if owners and len(trace.answer_item_ids) > 1:
            traces[key] = trace.model_copy(update={'amount_rules_by_item': dict(owners)})
    unresolved = [b.evidence_id for b in bindings.values()
                  if b.mandatory and b.status == "AWAITING_C2" and b.evidence_id not in upgraded]
    if unresolved:
        # Never execute a raw amount query as a free-text substitute. The
        # immutable binding stays on its leaf, outside the executable reads.
        if not (tree.allow_local_item_limits and tree.material_review_scope is None
                and all(r.authority == 'PROTOCOL' and r.confirmed for r in registry.requirements)):
            raise ValueError("REVIEW_REQUIRED: 未登记必需金额证据的审阅规则：" + ", ".join(unresolved))
        for evidence_id in unresolved:
            base.pop(evidence_id, None)
            planned.pop(evidence_id, None)
    for need in (*base.values(), *planned.values()):
        if need.local_id in traces:
            continue
        binding = bindings.get(need.local_id)
        if binding is not None and binding.need is not None:
            if binding.metric_location is not None:
                constraints[need.local_id] = ExactSourceConstraint(metric=binding.metric_location)
            elif binding.statement is not None:
                constraints[need.local_id] = ExactSourceConstraint(statement=binding.statement,
                                                                  fallback_metric=binding.fallback_metric)
            traces[need.local_id] = ReviewedNeedTrace(need_id=need.local_id, origin="MODEL_PROPOSAL",
                reason=binding.reason, answer_item_ids=need.answer_item_ids,
                leaf_ids=tuple(use.leaf_id for use in binding.uses), evidence_id=binding.evidence_id)
        else:
            origin = "C2_REVIEW" if need.local_id.startswith("review-calc-") else "PARENT_TEMPLATE"
            traces[need.local_id] = ReviewedNeedTrace(need_id=need.local_id, origin=origin,
                reason=need.priority_reason, answer_item_ids=need.answer_item_ids)
    unqueried = tree.unqueried_disclosures
    review = TreeExecutionReview(planning_sha256=tree.compilation.planning_sha256,
        catalog_sha256=tree.catalog.digest, source_constraints=constraints, needs=tuple(traces.values()),
        deferred_need_ids=tuple(unresolved),
        unqueried_item_ids=tuple(i.item_id for i in tree.proposal.answer_items if company in i.company_ids
                                and (company, i.parent_requirement_id) in unqueried))
    return FrozenExecutionPlan.model_validate({**execution.model_dump(mode="json"),
        "contract_revision": "context_execution_plan_3", "base_needs": tuple(base.values()),
        "planned_needs": tuple(planned.values()), "tree_review": review})


def _duplicate_leaves(proposal):
    first, repeated = {}, {}
    for tree in proposal.question_trees:
        for node in tree.nodes:
            if isinstance(node, LeafNode):
                key = (node.question, node.check, frozenset(node.evidence_ids))
                original = first.setdefault(key, node.id)
                if original != node.id:
                    repeated[node.id] = original
    return repeated


def _show_material_amount(rows, company, scope, current, spec):
    """Join the frozen cell to this evidence ID's own successful read receipts."""
    from finresearch.contracts.derived_amounts import FrozenAmountRule, parse_cny_cell, standardize_cny
    from finresearch.workflow.evidence.context_evidence import _slice

    amount_rows = [row for row in rows if row["trace"]["evidence_id"] == scope.amount_evidence_id]
    records, receipts = {}, {}
    for row in amount_rows:
        found = [read for read in row["actual_reads"] if read["status"] == "FOUND"]
        if not found:
            return  # A missing window can hold the unit, the header or the amount.
        read, = found
        ref, = read["refs"]
        proof = read["source_verification"]
        record = current.get(ref["record_id"])
        if (record is None or record["ref"] != ref or record["lifecycle"] != "CURRENT"
                or record["payload"]["company_id"] != company.company_id
                or proof["kind"] != "REVIEWED_EXCERPT" or proof["excerpt_id"] != ref["record_id"]
                or proof["source_sha256"] != stable_sha256(row["expected_source"])
                or record["payload"]["locators"] != [proof["locator"]]):
            raise ValueError("金额取材回执与已核验的当前来源不一致")
        records[ref["record_id"]] = record
        receipts[ref["record_id"]] = (row, read)

    rule_id, = {row["trace"]["amount_rule_id"] for row in amount_rows}
    frozen, = [r for r in company.reference_artifact["amount_plan"]["rules"]
               if r["rule_id"] == rule_id and r["item_id"] == scope.amount_leaf.answer_item_id
               and r["company_id"] == company.company_id]
    rule = FrozenAmountRule.model_validate(frozen)
    packet = {"spec": spec.model_dump(mode="json"), "records": list(records.values())}
    if tuple(_slice(packet, region).text_sha256 for region in rule.reference_regions) != rule.reference_text_sha256:
        raise ValueError("实取金额表格与 C2 审阅原文不一致")
    cell = _slice(packet, rule.reference_value_range)
    if cell.text_sha256 != rule.reference_value_sha256:
        raise ValueError("实取金额单元格与 C2 审阅原文不一致")
    row, read = receipts[cell.origin.source_ref.record_id]
    proof = read["source_verification"]
    locator = proof["locator"]
    line = cell.line_start
    display = {**proof,
        "value": format(standardize_cny(parse_cny_cell(cell.text), rule.source_unit), "f"), "unit": "CNY_YUAN",
        "row": {**locator, "line_start": line, "line_end": line,
                "text": locator["text"].splitlines()[line - locator["line_start"]]}}
    row["actual_reads"] = [{**r, "source_verification": display} if r is read else r for r in row["actual_reads"]]


def tree_view(store, tree, snapshot):
    """One stable original planning identity with progressively verified execution."""
    from finresearch.workflow.orchestration.quality_preparation import preparation_delivery_id

    state = store.planning()
    compilation = tree.compilation
    compiled = {binding.evidence_id: binding for binding in compilation.bindings} if compilation is not None else {}
    execution_bindings = compilation.execution_bindings() if compilation is not None else {}
    reviews = {company.company_id: company.execution.tree_review for company in snapshot.companies}
    rows = []
    analysis_leaves = {}
    if state.accepted is not None:
        for need in (*state.accepted.needs, *state.accepted.planned_needs):
            if need.company_id not in reviews:
                binding = execution_bindings.get(need.local_id)
                trace = ReviewedNeedTrace(need_id=need.local_id,
                    origin="MODEL_PROPOSAL" if binding else "PARENT_TEMPLATE",
                    reason=binding.reason if binding else need.priority_reason,
                    answer_item_ids=need.answer_item_ids,
                    leaf_ids=tuple(use.leaf_id for use in binding.uses) if binding else (),
                    evidence_id=binding.evidence_id if binding else None)
                rows.append({"trace": trace.model_dump(mode="json"), "need": need.model_dump(mode="json"),
                             "expected_source": None, "actual_reads": []})
    actual = defaultdict(dict)
    current = {record.ref.record_id: record.model_dump(mode="json") for record in store.current_view()}
    for acquisition in store.material_acquisitions().values():
        result = acquisition["result"]
        sources, numbers = [], []
        for ref in result["refs"]:
            record = current.get(ref["record_id"])
            if record is None or record["ref"] != ref or record["lifecycle"] != "CURRENT":
                continue
            payload = record["payload"]
            if payload["kind"] == "EVIDENCE":
                sources.extend({key: value for key, value in location.items() if key != "text"}
                               for location in payload["locators"])
            elif payload["kind"] == "CALCULATION":
                calculation = payload["calculation"]
                numbers.append({"value": calculation["value"], "unit": calculation["output_unit"]})
        view = {**result, "actual_sources": sources, "calculated_values": numbers}
        for binding in acquisition["bindings"]:
            actual[binding["need"]["local_id"]][result["action_id"]] = view
    preparation = {}
    if snapshot.run is not None:
        delivery = store.material_delivery(preparation_delivery_id(state.accepted.spec.digest, snapshot.run.digest))
        if delivery is not None:
            preparation = delivery.get("preparation_status", {})
    for company in snapshot.companies:
        execution = company.execution
        review = execution.tree_review
        if review is None or review.planning_sha256 != compilation.planning_sha256 or review.catalog_sha256 != tree.catalog.digest:
            raise ValueError("Planning execution view does not match the original planning and catalog")
        needs = {need.local_id: need for need in (*execution.base_needs, *execution.planned_needs)}
        commit = store.latest_quality_commit(company.company_id)
        accepted = (commit.get("accepted_analysis") or {}) if commit else {}
        acceptance = accepted.get("context_acceptance") or {}
        amounts = acceptance.get("derived_numeric_bindings", ())
        if leaf_adoption := acceptance.get("planning_leaf_adoption"):
            if (leaf_adoption["planning_sha256"] != tree.digest
                    or leaf_adoption["company_id"] != company.company_id):
                raise ValueError("分析采用结果与已冻结规划身份不一致")
            analysis_leaves[company.company_id] = leaf_adoption
        first_row = len(rows)
        for trace in review.needs:
            source = review.source_constraints.get(trace.need_id)
            amount = next((binding for binding in amounts
                           if binding["rule_id"] == trace.rule_for(binding["item_id"])), None)
            rows.append({"trace": trace.model_dump(mode="json"), "need": needs[trace.need_id].model_dump(mode="json"),
                "expected_source": source.model_dump(mode="json") if source is not None else None,
                "actual_reads": list(actual[trace.need_id].values()), "adopted_amount": amount,
                "preparation_status": preparation.get(trace.need_id)})
        if company.compiled.status == "MATERIAL_ONLY":
            _show_material_amount(rows[first_row:], company, tree.material_review_scope, current, state.accepted.spec)
    blockers = tree.execution_blockers
    stop_scope = PLANNING_EXECUTION_POLICY.mandatory_unmapped_stop_scope
    scope = tree.material_review_scope
    material_review = {}
    if scope is not None:
        material_review['material_review_scope'] = scope.model_dump(mode='json')
        if snapshot.planning is not None:
            frozen = next((c for c in snapshot.companies if c.company_id == scope.company_id), None)
            material_review['material_review_inputs'] = {
                'parent_profiles': [p.model_dump(mode='json') for p in snapshot.planning.parent_profiles],
                'declarations': frozen.reference_artifact['declarations'] if frozen else None,
                'compilation_status': frozen.compiled.status if frozen else None,
            }
    return {"planning_sha256": tree.digest, "source_catalog_sha256": tree.catalog.digest,
        "proposal": tree.proposal.model_dump(mode="json"), "source_catalog": tree.catalog.model_dump(mode="json"),
        "evidence_status": [binding.model_dump(mode="json") for binding in compiled.values()],
        "blocking": [{**binding.model_dump(mode="json"), "stop_scope": stop_scope,
                     "recovery": SOURCE_MAPPING_RECOVERY} for binding in blockers],
        "semantic_findings": [finding.model_dump(mode="json")
                              for finding in (compilation.semantic_findings if compilation is not None else ())],
        "source_mapping": {"run_paused": bool(blockers), "stop_scope": stop_scope if blockers else None,
                           "blocked_evidence_ids": [binding.evidence_id for binding in blockers],
                           "recovery": SOURCE_MAPPING_RECOVERY if blockers else None,
                           "ordinary_reply_can_register_source": PLANNING_EXECUTION_POLICY.ordinary_reply_can_register_source},
        **material_review,
        **({"unanswered_items": [
            {"company_id": company, "item_id": item.item_id, "status": "UNEVALUATED",
             "reason": "DISCLOSURE_QUERY_UNDEFINED"}
            for company, parent in sorted(tree.unqueried_disclosures)
            for item in tree.proposal.answer_items if item.parent_requirement_id == parent and company in item.company_ids
        ]} if tree.unqueried_disclosures else {}),
        "reviewed_execution": rows,
        **({"direct_route_missing_ids": compilation.route_gaps()} if compilation and compilation.direct_routes else {}),
        **({"duplicate_leaf_refs": refs} if (refs := _duplicate_leaves(tree.proposal)) else {}),
        **({"analysis_leaf_adoption": analysis_leaves} if analysis_leaves else {})}


def _reviewed_table_span(source, proof, document, company, *, allow_exact_row=False):
    """Match reviewed original lines to the exact page and row used for the observation."""
    loc, row = proof['location'], proof['row']
    origin = source.origin
    if (source.company_id != company or source.fiscal_year != loc['reporting_year']
            or document.company_id != company or document.fiscal_year != source.fiscal_year
            or origin.document_id != loc['document_id'] or origin.pdf_page != loc['pdf_page']
            or origin.document_sha256 != row['document_sha256']
            or origin.snapshot_id != row['snapshot_id'] or source.column_start != 0):
        return None
    lines = source.text.split('\n')
    first, last = source.line_start, source.line_start + len(lines) - 1
    exact_row = (allow_exact_row and (first, last, source.text) == (row['line_start'], row['line_end'], row['text']))
    if not exact_row and (origin.pdf_page != loc['header_page'] or last != row['line_end'] or first >= row['line_start']
            or not re.fullmatch(r'(?:\d+[、.]\s*)?' + re.escape(loc['table']), lines[0].strip())
            or not all(marker in source.text for marker in loc['header_excerpts'])):
        return None
    identity = origin.document_id, origin.document_sha256, origin.snapshot_id, origin.pdf_page
    for page in document.locators:
        if ((page.document_id, page.document_sha256, page.snapshot_id, page.pdf_page) == identity
                and page.line_start <= first <= last <= page.line_end
                and page.text.split('\n')[first-page.line_start:last-page.line_start+1] == lines):
            return dict(zip(('document_id', 'document_sha256', 'snapshot_id', 'pdf_page'), identity),
                        start=[first, 0], end=[last, len(lines[-1])])
    return None


def _include_reviewed_table_context(leaves, trees, records, mapped, company, registry):
    """Expose a single unambiguous reviewed excerpt for a leaf's verified metric."""
    from finresearch.workflow.evidence.context_evidence import ref_key

    slices = {source.origin: source for source in registry.slices}
    by_item = {
        req.item_id: [slices[group[0]] for facet in req.facets if facet.scope_kind == 'TABLE_CONTEXT'
                      for group in facet.alternatives if len(group) == 1]
        for req in registry.requirements if req.confirmed and req.company_id == company
    }
    automatic = {r.item_id for r in registry.requirements if r.authority == 'PROTOCOL' and r.company_id == company}
    for tree in trees:
        item_id = tree['answer_item_id']
        reviewed = by_item.get(item_id)
        if not reviewed:
            continue
        for leaf in tree['nodes']:
            rows = leaves.get(leaf['id'], [])
            if not rows or any(row['kind'] == 'TEXT_EVIDENCE' for row in rows):
                continue
            candidates = {}
            observations = [(ref_key(ref), row['need_ids']) for row in rows if row['kind'] == 'METRIC'
                            for ref in row['refs']]
            for key, need_ids in observations:
                for ref in records[key].payload.dependencies:
                    document = records.get(ref_key(ref))
                    if document is None or document.payload.kind != 'EVIDENCE':
                        continue
                    reference = ref.model_dump(mode='json')
                    for proof in mapped.get(key, ()):
                        for source in reviewed:
                            span = _reviewed_table_span(source, proof, document.payload, company, allow_exact_row=item_id in automatic)
                            if span is not None:
                                identifier = stable_sha256([item_id, span, reference])
                                candidate = candidates.setdefault(identifier, dict(
                                    evidence_id='table-context-' + identifier[:24], company_id=company,
                                    mandatory=False, kind='TEXT_EVIDENCE', need_ids=need_ids,
                                    amount_rule_ids=[], state='AVAILABLE', required_ranges=[span],
                                    refs=[reference], calculation_limits=[]))
                                if item_id in automatic:
                                    candidate.setdefault('verified_metrics', []).append(records[key].ref.model_dump(mode='json'))
            if len(candidates) == 1:
                rows.append(next(iter(candidates.values())))


def planning_leaf_workset(tree, execution, acquisitions, current, *, registry=None):
    """Bind each original leaf to reviewed needs and exact material versions."""
    from finresearch.workflow.projection.analysis_packets import ref_key

    review = execution.tree_review
    if (tree.compilation is None or review is None or review.planning_sha256 != tree.compilation.planning_sha256
            or review.catalog_sha256 != tree.catalog.digest):
        raise ValueError("叶节点工作集必须绑定原规划与审阅冻结")
    company = execution.company_id
    items = {item.item_id: item for item in tree.proposal.answer_items if company in item.company_ids}
    by_evidence = defaultdict(list)
    for trace in review.needs:
        if trace.evidence_id is not None:
            by_evidence[trace.evidence_id].append(trace)
    records = {ref_key(record.ref): record for record in current if record.lifecycle == "CURRENT"}
    frozen = {need.local_id: need.model_dump(mode="json") for need in (*execution.base_needs, *execution.planned_needs)}
    acquired = defaultdict(dict)
    mapped = defaultdict(list)
    attempted_missing = set()
    calculation_limits = {}
    unavailable = tree.unavailable_inputs
    for acquisition in acquisitions:
        result = acquisition["result"]
        if acquisition["company_id"] != company:
            continue
        for link in acquisition["bindings"]:
            need_id = link["need"]["local_id"]
            if link["need"] != frozen.get(need_id):
                continue
            constraint = review.source_constraints.get(need_id)
            if result["status"] in {"NO_HIT", "UNAVAILABLE", "TRANSIENT_FAILURE", "AMBIGUOUS"}:
                attempted_missing.add(need_id)
            # Failed calculations have no numeric ref. The exact frozen read
            # still tells us why a comparison was undefined.
            if (tree.allow_local_item_limits and result["status"] == "UNAVAILABLE"
                    and link["need"]["kind"] == "CALCULATION"
                    and result.get("failure_type") in {"NEGATIVE_BASE", "ZERO_DENOMINATOR", "INCOMPARABLE"}):
                calculation_limits[need_id] = result["failure_type"]
            if result["status"] != "FOUND":
                continue
            if constraint and (result.get("source_verification") or {}).get("source_sha256") != constraint.digest:
                continue
            for ref in result["refs"]:
                key = (ref["record_id"], ref["version"], ref["kind"])
                record = records.get(key)
                if record is not None:
                    acquired[need_id][key] = record
                    proof = result.get('source_verification') or {}
                    if (registry is not None and proof.get('kind') == 'MAPPED_METRIC'
                            and constraint is not None and constraint.metric is not None
                            and proof['observation_id'] == record.ref.record_id
                            and record.payload.kind == 'OBSERVATION'):
                        mapped[key].append(proof)
    descriptors = {need.id: need for need in tree.proposal.evidence_needs}
    leaves = defaultdict(list)
    read_limits = {}
    bypassed = tree.compilation._bypassed_leaves()
    for binding in tree.compilation.bindings:
        desc = descriptors[binding.evidence_id]
        traces = by_evidence[binding.evidence_id]
        refs = {}
        invalid = {calculation_limits[t.need_id] for t in traces if t.need_id in calculation_limits}
        required_ranges = []
        expected_kind = {"METRIC": "OBSERVATION", "CALCULATION": "CALCULATION",
                         "TEXT_EVIDENCE": "EVIDENCE", "REPORTED_AMOUNT": "EVIDENCE"}.get(desc.kind)
        for trace in traces:
            for key, record in acquired[trace.need_id].items():
                if expected_kind and record.payload.kind != expected_kind:
                    continue
                # A table header may also be delivered by a broader excerpt
                # from a sibling. Bind the exact page and lines, not its ID alone.
                if desc.kind in {"TEXT_EVIDENCE", "REPORTED_AMOUNT"} and record.payload.kind == "EVIDENCE":
                    for locator in record.payload.locators:
                        last_line = locator.text.rsplit("\n", 1)[-1]
                        region = dict(document_id=locator.document_id, document_sha256=locator.document_sha256,
                            snapshot_id=locator.snapshot_id, pdf_page=locator.pdf_page,
                            start=[locator.line_start, 0], end=[locator.line_end, len(last_line)])
                        if region not in required_ranges:
                            required_ranges.append(region)
                if record.payload.kind == "CALCULATION" and record.payload.calculation.status != "VALID":
                    invalid.add(record.payload.calculation.status)
                else:
                    refs[key] = record.ref.model_dump(mode="json")
        state = ("AVAILABLE" if refs else "NOT_COMPARABLE" if invalid else
                 "MISSING" if traces else binding.status)
        if desc.kind in {"TEXT_EVIDENCE", "REPORTED_AMOUNT"} and any(not acquired[t.need_id] for t in traces):
            state = "MISSING"
        required_ranges.sort(key=lambda r: (r["document_id"], r["document_sha256"], r["snapshot_id"],
                                            r["pdf_page"], r["start"], r["end"]))
        search_hits = (desc.kind == "TEXT_EVIDENCE" and required_ranges
                       and all(t.need_id not in review.source_constraints for t in traces))
        for use in binding.uses:
            if use.answer_item_id not in items:
                continue
            local = binding.company_id == company
            executed_here = local and use.leaf_id not in bypassed
            leaf_state = state if executed_here else binding.status
            if executed_here and binding.mandatory and binding.evidence_id in unavailable:
                read_limits[use.leaf_id] = 'MATERIAL_SOURCE_UNMAPPED'
            if (tree.allow_local_item_limits and executed_here and binding.mandatory
                    and state == "MISSING"
                    and any(t.need_id in attempted_missing and not acquired[t.need_id] for t in traces)):
                read_limits[use.leaf_id] = ("AUTHORIZED_DISCLOSURE_NOT_FOUND" if desc.kind == "TEXT_EVIDENCE"
                                                else "AUTHORIZED_MATERIAL_NOT_FOUND")
            leaves[use.leaf_id].append({"evidence_id": binding.evidence_id, "company_id": binding.company_id,
                "mandatory": binding.mandatory, "kind": desc.kind,
                "need_ids": [trace.need_id for trace in traces] if executed_here else [],
                "amount_rule_ids": sorted({rid for trace in traces if (rid := trace.rule_for(use.answer_item_id))})
                                   if executed_here else [],
                "state": leaf_state if local else "OTHER_COMPANY",
                **({"required_ranges": required_ranges} if executed_here and required_ranges else {}),
                **({"match_any_range": True} if executed_here and search_hits else {}),
                "refs": [refs[key] for key in sorted(refs)] if executed_here else [],
                "calculation_limits": sorted(invalid) if executed_here else []})
    trees = [value.model_dump(mode="json") for value in tree.proposal.question_trees if value.answer_item_id in items]
    if registry is not None:
        _include_reviewed_table_context(leaves, trees, records, mapped, company, registry)
    for leaf, rows in leaves.items():
        if any(r['mandatory'] and r['state'] == 'AWAITING_C2' for r in rows):
            read_limits[leaf] = 'AMOUNT_RULE_UNAVAILABLE'
    for question in trees:
        if question["answer_item_id"] in review.unqueried_item_ids:
            for node in question["nodes"]:
                read_limits[node["id"]] = "DISCLOSURE_QUERY_UNDEFINED"
    return {"planning_sha256": tree.digest, "company_id": company, "trees": trees, "leaf_evidence": dict(leaves),
            **({"node_limit_reasons": read_limits} if read_limits else {})}


def refinement_child_ids(trees, parent_id):
    from pydantic import TypeAdapter
    from finresearch.contracts.research_v2 import Identifier

    ids = tuple(TypeAdapter(Identifier).validate_python(parent_id + suffix) for suffix in ('.1', '.2'))
    if set(ids) & {n['id'] for tree in trees for n in tree['nodes']}:
        raise ValueError('Local child identity already belongs to the frozen plan')
    return ids


def local_refinement(record, trees):
    """Derive the permitted local change from the immutable, formally adopted OPEN receipt."""
    proof = record['node_adoption']
    questions = proof['answer'].get('refinement')
    if questions is None:
        return None
    node_id = proof['summary']['node_id']
    tree, = [t for t in trees if t['answer_item_id'] == proof['item_id']]
    old, = [n for n in tree['nodes'] if n['id'] == node_id and n['kind'] == 'LEAF']
    read_id, basis_id = refinement_child_ids(trees, node_id)
    need = proof['answer']['material_need']
    retained = [r for r in proof['evidence'] if r.get('source_ranges') and all(ref in need['target_refs'] for ref in r['refs'])]
    if not retained or proof['summary']['status'] != 'OPEN':
        raise ValueError('Local refinement has no approved original basis')
    revision = dict(item_id=proof['item_id'], node_id=node_id, planning_sha256=proof['planning_sha256'],
        original_node_sha256=stable_sha256(old), original_adoption_sha256=stable_sha256(record),
        need_sha256=stable_sha256(need), read_id=read_id, basis_id=basis_id, **questions,
        read_check=need['completion_condition'], boundary=proof['answer']['limitation'],
        basis=retained, basis_origins=[s for s in proof['summary']['source_ranges'] if s['source_ref'] in need['target_refs']])
    return dict(revision_sha256=stable_sha256(revision), **revision)


def effective_question_tree(workset, item_id):
    from finresearch.contracts.planning_tree import QuestionTree
    raw, = [t for t in workset['trees'] if t['answer_item_id'] == item_id]
    revision = workset.get('local_refinement')
    if not revision or revision['item_id'] != item_id:
        return QuestionTree.model_validate(raw)
    owner = revision['node_id']
    old, = [n for n in raw['nodes'] if n['id'] == owner and n['kind'] == 'LEAF']
    read_id, basis_id = refinement_child_ids(workset['trees'], owner)
    if (revision['revision_sha256'] != stable_sha256({k:v for k,v in revision.items() if k != 'revision_sha256'})
            or revision['planning_sha256'] != workset['planning_sha256'] or revision['original_node_sha256'] != stable_sha256(old)
            or (revision['read_id'], revision['basis_id']) != (read_id, basis_id)):
        raise ValueError('Local change differs from its frozen owner or children')
    join = dict(id=owner, kind='SPLIT', question=old['question'], reason=old['reason'], child_ids=[read_id, basis_id],
                combine=dict(check=old['check'], when_incomplete=revision['boundary']))
    nodes = [join if n['id'] == owner else n for n in raw['nodes']]
    for child, question, check in [(read_id, revision['read_question'], revision['read_check']),
                                   (basis_id, revision['basis_question'], old['check'])]:
        nodes.append(dict(id=child, kind='LEAF', question=question, reason=check, check=check,
                          evidence_ids=[r['evidence_id'] for r in workset['leaf_evidence'][child]]))
    return QuestionTree.model_validate(dict(raw, nodes=nodes))


def _followup_excerpt(query, hits):
    """Select one contiguous excerpt. Do not pass neighboring pages as the requested fact."""
    from finresearch.retrieval.disclosure import disclosure_lines

    best, excerpt = 0, None
    for origin, loc in hits:
        lines = loc['text'].split('\n')
        span = disclosure_lines(query, loc['text'], 1, len(lines))
        if not span or span[0] <= best:
            continue
        best, first, end = span
        start = first - 1
        left = sum(len(line) + 1 for line in lines[:start])
        right = left + len('\n'.join(lines[start:end]))
        region = {k: origin[k] for k in ('document_id', 'document_sha256', 'snapshot_id', 'pdf_page')}
        region.update(start=[loc['line_start'] + start, 0], end=[loc['line_start'] + end - 1, len(lines[end - 1])])
        excerpt = dict(origin, start=left, end=right), region
    return excerpt


def bind_node_read(packet, bundle, registry, owner):
    """Only this READ's current versions, clipped to complete reviewed ranges of its owning item."""
    from finresearch.workflow.orchestration.node_analysis import LocalGapUnavailable
    from finresearch.workflow.evidence.context_evidence import _cells, _slice
    from finresearch.workflow.projection.context_projection import adopted_source_ranges

    need = owner['need']
    result, = bundle.results
    routed = dict(need, local_id='need-' + stable_sha256(need)[:28])
    if result.actual_need.model_dump(mode='json') != routed:
        raise ValueError('Material delivery belongs to a different node need')
    data = packet.model_dump(mode='json')
    workset = data['planning_leaf_workset']
    if workset['planning_sha256'] != owner['planning_sha256'] or packet.company_id != owner['company_id']:
        raise ValueError('Node READ does not belong to this frozen tree')
    source_leaf = owner['node_id']
    read = dict(node_id=source_leaf, proof=owner['proof'], action_id=result.action_id)

    def without_new_evidence(outcome):
        # The authorized attempt is spent. Keep this leaf and its original
        # evidence, and allow the existing limited-answer path to finish it.
        workset['node_read'] = dict(read, no_new_evidence=True, outcome=outcome)
        if getattr(result, 'failure_type', None) == 'NO_NEW_RANGE':
            workset['node_read']['missing'] = need['purpose']
        return packet.model_copy(update={'planning_leaf_workset': workset})

    if result.status in ('NO_HIT', 'UNAVAILABLE', 'AMBIGUOUS', 'TRANSIENT_FAILURE'):
        return without_new_evidence(result.status)
    if result.status != 'FOUND':
        raise LocalGapUnavailable('Local material outcome: ' + result.status)
    sources, hits = {}, []
    for ref in result.refs:
        record, = [r for r in data['records'] if r['ref'] == ref.model_dump(mode='json') and r['lifecycle'] == 'CURRENT']
        payload = record['payload']
        if (payload['kind'] != 'EVIDENCE' or payload['company_id'] != packet.company_id
                or payload['fiscal_year'] != need['fiscal_year']):
            raise ValueError('Local result has the wrong kind, owner or period')
        for i, loc in enumerate(payload['locators']):
            if loc['document_id'] != owner['document_id'] or loc['snapshot_id'] != packet.spec.source_snapshot_id:
                raise ValueError('Local result is outside the authorized document or snapshot')
            origin = dict(source_ref=record['ref'], locator_index=i, start=0, end=len(loc['text']),
                          **{k: loc[k] for k in ('document_id','document_sha256','snapshot_id','pdf_page')})
            sources.setdefault(loc['pdf_page'], []).append(origin)
            if record['ref'] not in need['target_refs'] and loc['text'].strip():
                hits.append((origin, loc))
    requirement, = [r for r in registry.requirements if r.company_id == packet.company_id and r.item_id == owner['item_id']]
    reference = {s.origin: s for s in registry.slices}
    extra = []
    protocol = (requirement.authority == 'PROTOCOL'
                and requirement.requirement_id == 'protocol-' + stable_sha256([packet.company_id, owner['item_id']])[:20])
    for facet in (() if protocol else requirement.facets):
        for alt, group in enumerate(facet.alternatives):
            if not group:
                continue
            ranges, origins = [], []
            for region in group:
                source = reference[region]
                last = source.text.rsplit('\n', 1)[-1]
                target = dict(document_id=region.document_id, document_sha256=region.document_sha256,
                    snapshot_id=region.snapshot_id, pdf_page=region.pdf_page, start=[source.line_start,source.column_start],
                    end=[source.line_start+source.text.count('\n'),len(last)+(source.column_start if '\n' not in source.text else 0)])
                candidates = sources.get(region.pdf_page, [])
                clipped = list(adopted_source_ranges(data, candidates, [r['source_ref'] for r in candidates], [target]))
                cells = {k: v for r in clipped for k,v in _cells(_slice(data, r)).items()}
                if cells != _cells(source):
                    break
                ranges.append(target)
                origins.extend(clipped)
            else:
                refs = {stable_sha256(r['source_ref']):r['source_ref'] for r in origins}
                extra.append(dict(evidence_id='read-'+stable_sha256([owner['proof'],result.action_id,facet.facet_id,alt])[:24],
                    company_id=packet.company_id, mandatory=False, kind='TEXT_EVIDENCE', need_ids=[routed['local_id']],
                    amount_rule_ids=[], state='AVAILABLE', refs=list(refs.values()), calculation_limits=[],
                    required_ranges=ranges, read_origins=origins, facet_id=facet.facet_id))
    # Protocol keyword searches use the same actual, versioned excerpt boundaries
    # as first-pass text searches. A hit is a candidate, never an adopted claim.
    from finresearch.retrieval.disclosure import focus_query
    cuts = []
    if protocol and owner.get('read_ranges') and focus_query(need['query']) == '营业收入构成':
        # The material action already clipped the unit, continuation or note. Running
        # a second keyword filter would drop the unit and any wrapped row labels.
        for origin, loc in hits:
            region = {k: origin[k] for k in ('document_id', 'document_sha256', 'snapshot_id', 'pdf_page')}
            region.update(start=[loc['line_start'], 0], end=[loc['line_end'], len(loc['text'].split('\n')[-1])])
            cuts.append((origin, region))
    elif protocol and (hit := _followup_excerpt(need['query'], hits)):
        cuts.append(hit)
    for origin, region in cuts:
        if any(all(r[k] == region[k] for k in ('document_id', 'document_sha256', 'snapshot_id', 'pdf_page'))
               and r['start'] <= region['start'] and r['end'] >= region['end'] for r in owner.get('read_ranges', ())):
            continue
        key = [owner['proof'], result.action_id]
        if len(cuts) > 1:
            key.append(region)
        extra.append(dict(evidence_id='read-' + stable_sha256(key)[:24],
            company_id=packet.company_id, mandatory=False, kind='TEXT_EVIDENCE', need_ids=[routed['local_id']],
            amount_rule_ids=[], state='AVAILABLE', refs=[origin['source_ref']], calculation_limits=[],
            required_ranges=[region], read_origins=[origin], match_any_range=True))
    if not extra:
        return without_new_evidence('NO_REVIEWED_RANGE')
    if (revision := owner.get('local_refinement')) is not None:
        if (revision['original_adoption_sha256'] != owner['proof'] or revision['need_sha256'] != stable_sha256(need)
                or revision['node_id'] != source_leaf or revision['item_id'] != owner['item_id']):
            raise ValueError('Local change belongs to a different need or adopted leaf')
        original = {r['evidence_id']:r for r in workset['leaf_evidence'].pop(source_leaf)}
        retained = []
        for use in revision['basis']:
            row = original[use['evidence_id']]
            origins = [s for s in revision['basis_origins'] if s['source_ref'] in use['refs']]
            if row['kind'] != 'TEXT_EVIDENCE' or not origins:
                raise ValueError('Original-basis child lacks its exact adopted source')
            retained.append(dict(row, refs=use['refs'], required_ranges=use['source_ranges'], retained_origins=origins,
                                 match_any_range=False))
        workset['local_refinement'] = revision
        workset['leaf_evidence'][revision['basis_id']] = retained
        source_leaf = revision['read_id']
        workset['leaf_evidence'][source_leaf] = extra
        effective_question_tree(workset, owner['item_id'])
    else:
        workset['leaf_evidence'][source_leaf].extend(extra)
    workset['node_read'] = dict(node_id=source_leaf, proof=owner['proof'], action_id=result.action_id)
    if protocol:
        workset['node_read'].update(protocol_item=owner['item_id'], need_sha256=stable_sha256(need))
    return packet.model_copy(update={'planning_leaf_workset':workset})


def _covered_text(evidence, available):
    """Match every registered interval, or individual complete hits from a keyword search."""
    used = {}
    covered = []
    for target in evidence["required_ranges"]:
        contributors = {}
        page = tuple(target[k] for k in ("document_id", "document_sha256", "snapshot_id", "pdf_page"))
        cursor, end = tuple(target["start"]), tuple(target["end"])
        intervals = available.get(page, ())
        # Prefer the complete original locator to a patchwork of overlapping sibling excerpts.
        whole = [entry for entry in intervals if entry[0] <= cursor and entry[1] >= end]
        if whole:
            intervals = [min(whole, key=lambda entry: (entry[2] not in evidence.get("refs", ()),
                                                       entry[:2] != (cursor, end)))]
        for left, right, ref in intervals:
            if left > cursor or cursor >= end:
                break
            if right > cursor:
                cursor = right
                contributors[(ref["record_id"], ref["version"], ref["kind"])] = ref
        if cursor >= end:
            covered.append(target)
            used.update(contributors)
        elif not evidence.get("match_any_range"):
            return [], []
    return [used[k] for k in sorted(used)], covered


def _text_intervals(packet, ranges):
    from finresearch.workflow.evidence.context_evidence import range_coordinates

    intervals = defaultdict(list)
    for origin in ranges:
        page, start, end = range_coordinates(packet, origin)
        intervals[page].append((start, end, origin["source_ref"]))
    for rows in intervals.values():
        rows.sort(key=lambda entry: (entry[0], entry[1], entry[2]["record_id"], entry[2]["version"]))
    return intervals


def project_planning_leaves(workset, manifest, packet):
    from finresearch.workflow.evidence.context_evidence import ref_key

    delivered = {ref_key(row["ref"]) for row in manifest["record_delivery"]
                 if row["lifecycle"] == "CURRENT" and (
                     row["ref"]["kind"] != "EVIDENCE" or "SELECTED_RANGES_ONLY" in row["text_delivery"])}
    leaf_evidence = {}
    ranges = list(manifest["source_slice_ranges"].values())
    ranges.extend(r for group in manifest["quote_source_ranges"].values() for r in group)
    intervals = _text_intervals(packet, ranges)
    for leaf_id, rows in workset["leaf_evidence"].items():
        selected = []
        pinned = workset.get('original_leaf_refs', {}).get(leaf_id, {})
        for row in rows:
            original_refs = pinned.get(row['evidence_id'])
            if original_refs is not None and any(ref_key(ref) not in delivered for ref in original_refs):
                raise ValueError('Previously delivered node evidence is no longer current and available')
            refs = [ref for ref in row["refs"] if ref_key(ref) in delivered]
            if row.get("required_ranges"):
                frozen_origins = row.get('read_origins', row.get('retained_origins'))
                if frozen_origins is not None:
                    eligible = _text_intervals(packet, [r for r in ranges if r in frozen_origins])
                elif original_refs is not None:
                    eligible = _text_intervals(packet, [r for r in ranges if r['source_ref'] in original_refs])
                else:
                    eligible = intervals
                refs, _ = _covered_text(row, eligible)
            if original_refs is not None and refs != original_refs:
                raise ValueError('Previously delivered node evidence differs from the original input')
            state = row["state"] if row["state"] != "AVAILABLE" else "DELIVERED" if refs else "NOT_DELIVERED"
            selected.append({**row, "refs": refs, "state": state})
        leaf_evidence[leaf_id] = selected
    result = {k: v for k, v in workset.items() if k != "previous_answers"}
    result["leaf_evidence"] = leaf_evidence
    if "previous_answers" in workset:
        needs = packet.get("research_needs", ())
        affected = {item for need in needs for item in need.get("answer_item_ids", ())}
        # A company-wide follow-up without item ownership can change any answer.
        scoped = bool(needs) and all(need.get("answer_item_ids") for need in needs)
        retained = {}
        for tree in workset["trees"]:
            if not scoped or tree["answer_item_id"] in affected:
                continue
            for node in tree["nodes"]:
                leaf = node["id"]
                old = workset["previous_answers"].get(leaf)
                if old and old["evidence_sha256"] == stable_sha256(leaf_evidence[leaf]):
                    retained[leaf] = old["answer"]
        result["retained_answers"] = retained
    return result


def planning_leaf_adoption(packet, projection, response, adoption, amounts):
    """Intersect each reviewed, delivered leaf input with the actual C4 use."""
    from finresearch.workflow.evidence.context_adoption import candidate_view, closure
    from finresearch.workflow.evidence.context_evidence import ref_key

    workset = projection["payload"].get("planning_leaf_workset")
    if workset is None:
        return None
    company = workset["company_id"]
    view = candidate_view(packet, response)
    evaluations = {row["item_id"]: row for row in response["answer_item_evaluations"] if row["company_id"] == company}
    manifest = projection["manifest"]
    rules = {(value.item_id, value.rule_id, ref_key(value.source_range.source_ref)) for value in amounts}
    leaf_rows, roots = {}, {}
    for tree in workset["trees"]:
        item = tree["answer_item_id"]
        reached = closure(view, evaluations[item]["finding_refs"])
        adopted = adoption["adopted_quotes"][company + ":" + item]
        ranges = [r for quote in adopted["quote_ids"] for r in manifest["quote_source_ranges"][quote]]
        ranges.extend(manifest["source_slice_ranges"][slice_id] for slice_id in adopted["source_slice_ids"])
        text_refs = {ref_key(origin["source_ref"]) for origin in ranges}
        intervals = _text_intervals(packet, (r for r in ranges if ref_key(r["source_ref"]) in reached))
        pending = []
        for node in tree["nodes"]:
            if node["kind"] != "LEAF":
                continue
            rows = []
            for evidence in workset["leaf_evidence"][node["id"]]:
                used, covered = [], []
                candidate_refs = evidence["refs"]
                if evidence["kind"] == "TEXT_EVIDENCE" and evidence.get("required_ranges"):
                    candidate_refs = []
                    if evidence["state"] == "DELIVERED":
                        used, covered = _covered_text(evidence, intervals)
                for ref in candidate_refs:
                    key = ref_key(ref)
                    if key not in reached:
                        continue
                    if evidence["kind"] == "REPORTED_AMOUNT":
                        if not any((item, rule, key) in rules for rule in evidence["amount_rule_ids"]):
                            continue
                    elif ref["kind"] == "EVIDENCE" and key not in text_refs:
                        continue
                    used.append(ref)
                row = {"evidence_id": evidence["evidence_id"], "mandatory": evidence["mandatory"],
                       "delivery_state": evidence["state"], "used_refs": used}
                if covered:
                    row["source_ranges"] = covered
                if evidence["kind"] == "REPORTED_AMOUNT" and used:
                    used_keys = {ref_key(ref) for ref in used}
                    row["values"] = [value.model_dump(mode="json", include={
                        "rule_id", "label", "fiscal_year", "standard_value", "standard_unit", "source_range"})
                        for value in amounts if value.item_id == item and value.rule_id in evidence["amount_rule_ids"]
                        and ref_key(value.source_range.source_ref) in used_keys]
                rows.append(row)
            leaf_rows[node["id"]] = {"answer_item_id": item, "evidence": rows}
            if any(row["mandatory"] and not row["used_refs"] for row in rows):
                pending.append(node["id"])
        roots[tree["root_id"]] = {"answer_item_id": item, "model_answer_status": evaluations[item]["status"],
            "pending_required_leaf_ids": pending,
            "required_evidence_state": "PENDING" if pending else "USED"}
    return {"planning_sha256": workset["planning_sha256"], "company_id": company, "leaves": leaf_rows, "roots": roots}
