"""U2b shared initial/incremental, read-only material execution.

All journaled raw outputs are reverified before task-local registration. A
receipt survives process death; registering the same content never adds a new
version. FOUND describes acquisition only, never closes a judgment/gap.
"""
from __future__ import annotations

from collections import defaultdict
from pydantic import TypeAdapter
from finresearch.contracts.metrics import stable_sha256
from finresearch.contracts.retrieval import RetrievalQuery
from finresearch.contracts.research_v2 import (MaterialNeed, MaterialAction, MaterialResult, MaterialDelta,
    CoverageItem, ReadWindow, RecordPayload)
from finresearch.contracts.materials_v2 import AcceptedPlan, MaterialBundle, RawMaterialGroup
from finresearch.storage.research_store_v2 import CommitConflict
from finresearch.storage.session_store import task_lock, TransientReadError
from finresearch.workflow.orchestration.material_verification import (
    excerpt, verify_excerpt, metric_records, calculation_record, verify_numeric,
    verify_material_group, read_mapped_metric, read_reviewed_excerpt, verify_exact_source,
)
from finresearch.workflow.orchestration.material_coverage import build_coverage, owner as material_owner
from finresearch.workflow.orchestration.research_router import ResearchStop
from finresearch.workflow.orchestration.session_executor import atomic_artifact, json_text

TOOL_VERSION = "u2b-1.0"
TOOLS = {"METRIC": "REGISTERED_METRIC", "CALCULATION": "REGISTERED_CALCULATION", "BACKGROUND": "CORPUS_SEARCH",
         "TEXT_EVIDENCE": "CORPUS_SEARCH", "EXTEND_EXCERPT": "REGISTERED_EXCERPT", "HUMAN_REVIEW": "REQUEST_INPUT", "CLARIFICATION": "REQUEST_INPUT"}


def source_constraints(requirements):
    if requirements is None:
        return {}
    return {need_id: constraint for company in requirements.companies
            if company.execution.tree_review is not None
            for need_id, constraint in company.execution.tree_review.source_constraints.items()}


def source_constraint(need, constraints):
    direct = constraints.get(need.local_id)
    if direct is not None or need.kind != "METRIC":
        return direct
    # Program-added formula inputs use the same registered row and column as
    # the original approved request. Analysis gaps have their own preparation.
    matches = {constraint.digest: constraint for constraint in constraints.values()
               if constraint.metric is not None and (constraint.metric.company_id, constraint.metric.metric_id,
                   constraint.metric.fiscal_year) == (need.company_id, need.metric_id, need.fiscal_year)}
    matches.update({constraint.digest: constraint for constraint in constraints.values()
                    if constraint.statement and (constraint.statement.company_id, constraint.statement.metric_id,
                    constraint.statement.fiscal_year) == (need.company_id, need.metric_id, need.fiscal_year)})
    if len(matches) > 1:
        raise ValueError("同一登记计算输入存在多个不一致的精确指标来源")
    return next(iter(matches.values()), None)


def content_fingerprint(records):
    """Canonical knowledge, insensitive to overlap, rank, need IDs and versions."""
    lines, numeric = set(), set()
    for record in records:
        if record.lifecycle != "CURRENT":
            continue
        payload = record.payload
        if payload.kind == "EVIDENCE":
            for loc in payload.locators:
                for i, text in enumerate(loc.text.splitlines(), loc.line_start):
                    lines.add((loc.document_sha256, loc.pdf_page, i, text))
        elif payload.kind in {"OBSERVATION", "CALCULATION"}:
            numeric.add(stable_sha256(payload.model_dump(mode="json")))
    return stable_sha256({"lines": sorted(lines), "numeric": sorted(numeric)})


class MaterialExecutor:
    def __init__(self, session, sources):
        self.session, self.sources = session, sources
        self.protocol = sources.inputs.protocol
        self.limits = sources.inputs.material_limits

    def execution_requirements(self, plan, *, locked=False):
        """Explicit candidate adapter; the default executor keeps its old plan."""
        from finresearch.workflow.evidence.context_requirement_store import load_execution_requirements
        return load_execution_requirements(self.session, self.sources, plan, locked=locked)

    def inspect_evidence(self, plan, registry, *, activated=None):
        """Explicit C2 read-only view over the accepted plan/current materials.

        Existing execution, meters and bundles are unchanged. This verifies the
        reviewed registry against locked pages but never acquires those pages on
        behalf of the task, sends messages, or marks anything delivered/adopted.
        """
        from finresearch.contracts.context_quality_v2 import EvidenceRegistry
        from finresearch.workflow.evidence.context_evidence import evidence_report
        from finresearch.workflow.evidence.evidence_units import build_units, register_sections
        registry = EvidenceRegistry.model_validate(registry)
        with task_lock(self.session.lock_path):
            self.sources.validate_session(self.session)
            plan = self.session.codec.plan.model_validate(plan)
            spec = self.session.codec.spec.model_validate(self.session.store.task()['manifest']['spec'])
            if not self.session.codec.quality or plan.spec != spec or self.session.store.planning().accepted != plan:
                raise ValueError('C2 inspection requires the current accepted quality plan')
            sections = register_sections(self.sources)
            for source in registry.slices:
                region = source.origin
                data = excerpt(self.sources, spec, region.document_id, region.pdf_page)['payload']
                loc = data['locators'][0]
                prefix = '\n'.join(loc['text'].split('\n')[:source.line_start - 1])
                start = (len(prefix) + 1 if source.line_start > 1 else 0) + source.column_start
                issuers = {s.issuer for s in sections if s.document_id == region.document_id
                    and s.document_sha256 == region.document_sha256 and s.page_start <= region.pdf_page <= s.page_end}
                issuer = next(iter(issuers)) if len(issuers) == 1 else 'UNKNOWN'
                if (data['company_id'] != source.company_id or data['fiscal_year'] != source.fiscal_year
                        or loc['snapshot_id'] != region.snapshot_id or loc['document_sha256'] != region.document_sha256
                        or loc['document_published_on'] != source.document_published_on.isoformat()
                        or issuer != source.issuer or loc['text'][start:start + len(source.text)] != source.text):
                    raise ValueError('Reviewed SourceSlice differs from locked canonical source')
            current = self.session.store.current_view()
            for record in current:
                if record.lifecycle == 'CURRENT' and record.payload.kind == 'EVIDENCE':
                    verify_excerpt(self.sources, spec, record.payload)
            counts = {f'{loc.document_id}:{loc.pdf_page}': len(self.sources.by_page[
                (loc.document_id, loc.pdf_page)].normalized_text.splitlines())
                for r in current if r.lifecycle == 'CURRENT' and r.payload.kind == 'EVIDENCE' for loc in r.payload.locators}
            packet = dict(spec=spec.model_dump(mode='json'), records=[r.model_dump(mode='json') for r in current],
                quote_units=[u.model_dump(mode='json') for u in build_units(current, sections=sections, page_line_counts=counts)],
                source_sections=[s.model_dump(mode='json') for s in sections], page_line_counts=counts,
                input_revision=self.session.store.revision)
            return evidence_report(packet, registry, activated=activated)

    def _compile(self, spec, needs, read_windows, *, constraints=None):
        """Close formula dependencies, merge executable reads, retain each reason."""
        originals = tuple(self.session.codec.need.model_validate(n) for n in needs)
        constraints = constraints or {}
        ids = [n.local_id for n in originals]
        if len(set(ids)) != len(ids):
            raise ValueError("同批需求ID重复")
        allowed = {r.requirement_id for r in spec.answer_requirements}
        for n in originals:
            if n.company_id not in spec.scope.companies or not n.answer_requirement_ids or not set(n.answer_requirement_ids) <= allowed:
                raise ValueError("需求超出冻结公司/回答要求")
            if self.session.codec.quality:
                items = {i.item_id: i for i in spec.answer_items}
                if not n.answer_item_ids or any(i not in items or n.company_id not in items[i].company_ids or items[i].parent_requirement_id not in n.answer_requirement_ids for i in n.answer_item_ids):
                    raise ValueError('读取需求超出冻结问项/公司绑定')
            for ref in (*n.target_refs, *((n.locator_ref,) if n.locator_ref else ())):
                current = self.session.store.current(ref.record_id)
                owner = current.payload.observation if current.payload.kind == "OBSERVATION" else current.payload.calculation if current.payload.kind == "CALCULATION" else current.payload
                if current.ref != ref or current.lifecycle != "CURRENT" or getattr(owner, "company_id", None) != n.company_id:
                    raise CommitConflict("需求引用不存在、过期或串公司")
        slots = self.protocol["calculation_slots_per_company"]
        expanded = list(originals)
        def closure(need, slot, stack=()):
            if slot in stack:
                raise ValueError("计算依赖成环")
            for arg in slots[slot]["inputs"]:
                if arg in slots:
                    arguments = {"kind": "CALCULATION", "calculation_slot": arg, "formula_id": slots[arg]["formula"]}
                else:
                    metric, year = arg.rsplit("_", 1)
                    arguments = {"kind": "METRIC", "metric_id": metric, "fiscal_year": int(year)}
                data = {"local_id": "input-" + stable_sha256({"parent": need.local_id, "arg": arg})[:24],
                    "company_id": need.company_id, "purpose": f"{need.local_id}的登记公式输入：{arg}",
                    "answer_requirement_ids": need.answer_requirement_ids, "mandatory": need.mandatory,
                    "target_refs": need.target_refs, "completion_condition": "取得可比且来源核验通过的公式输入",
                    "priority_reason": need.priority_reason, **arguments}
                dep = self.session.codec.need(**data, **({"answer_item_ids": need.answer_item_ids, "origin": need.origin} if self.session.codec.quality else {}))
                expanded.append(dep)
                if arg in slots:
                    closure(dep, arg, (*stack, slot))
        for n in originals:
            if n.kind == "CALCULATION":
                closure(n, n.calculation_slot)
        groups = defaultdict(list)
        windows_by_key = {}
        for need in expanded:
            source = source_constraint(need, constraints)
            windows = tuple(ReadWindow.model_validate(w) for w in read_windows.get(need.local_id, ()))
            if need.kind == "EXTEND_EXCERPT":
                self._windows(spec, need, windows)
            elif windows:
                raise ValueError("只有EXTEND_EXCERPT可以携读取窗口")
            arguments = {"company_id": need.company_id, "kind": TOOLS[need.kind], "metric_id": need.metric_id,
                "fiscal_year": need.fiscal_year or 2024, "slot": need.calculation_slot,
                "query": " ".join((need.query or "").split()), "windows": [w.model_dump(mode="json") for w in windows]}
            if source is not None:
                arguments["exact_source_sha256"] = source.digest
                if source.excerpt is not None:
                    arguments.update(kind="REGISTERED_EXCERPT", query="")
            key = stable_sha256(arguments)
            groups[key].append(need)
            windows_by_key[key] = windows
        def depth(need):
            return 0 if need.kind == "METRIC" else 2 if need.calculation_slot == "revenue_ocf_growth_gap_pp" else 1 if need.kind == "CALCULATION" else 3
        return originals, sorted([(key, values, windows_by_key[key]) for key, values in groups.items()],
                                 key=lambda item: (depth(item[1][0]), item[0]))

    def _windows(self, spec, need, windows):
        if not windows or len(windows) > self.limits.maximum_pages_per_expansion:
            raise ValueError("原文扩展须明确1—2个登记页行窗口")
        record = self.session.store.current(need.locator_ref.record_id)
        if record.payload.kind != "EVIDENCE" or record.ref != need.locator_ref or record.lifecycle != "CURRENT" or record.payload.company_id != need.company_id:
            raise ValueError("扩展只能基于当前同公司登记证据")
        locations = record.payload.locators
        doc_ids = {loc.document_id for loc in locations}
        if len(doc_ids) != 1:
            raise ValueError("扩展来源必须来自同一登记文档")
        document = next(iter(doc_ids))
        for window in windows:
            if window.source_ref != need.locator_ref or not any(abs(window.pdf_page - loc.pdf_page) <= 1 for loc in locations):
                raise ValueError("只能读取登记原文及紧邻页，不能任意换文档")
            excerpt(self.sources, spec, document, window.pdf_page, window.line_start, window.line_end)

    def _actual_source(self, source):
        if (source is not None and source.fallback_metric is not None
                and source.digest in getattr(self.sources, "late_statement_fallbacks", ())
                and source.fallback_metric.document_id in self.sources.corpus.documents):
            from finresearch.contracts.planning_tree import ExactSourceConstraint
            return ExactSourceConstraint(metric=source.fallback_metric)
        return source

    def _verify_source(self, spec, source, items):
        actual = self._actual_source(source)
        proof = verify_exact_source(self.sources, spec, actual, items)
        if actual is not source:
            proof.update(selected_source_sha256=actual.digest, source_sha256=source.digest)
        return proof

    def _inputs(self, company, slot, *, need=None, constraints=None):
        view = self.session.store.current_view()
        selected = ()
        if constraints and getattr(self.sources.inputs, "public_filing_policy", None) is not None:
            from finresearch.contracts.planning_tree import CalculationNeed
            tree = self.session.store.planning_tree()
            declared = next((item for item in tree.proposal.evidence_needs
                             if isinstance(item, CalculationNeed) and item.id == need.local_id), None) if tree and need else None
            if declared is not None:
                selected = tuple(constraints.get(ref) for ref in declared.input_ids)
        values = []
        for index, arg in enumerate(self.protocol["calculation_slots_per_company"][slot]["inputs"]):
            if arg in self.protocol["calculation_slots_per_company"]:
                candidates = [r for r in view if r.payload.kind == "CALCULATION" and r.payload.calculation.company_id == company and r.payload.slot == arg and r.lifecycle == "CURRENT"]
            else:
                metric, year = arg.rsplit("_", 1)
                candidates = [r for r in view if r.payload.kind == "OBSERVATION" and r.payload.observation.company_id == company and r.payload.observation.metric_id == metric and r.payload.observation.fiscal_year == int(year) and r.lifecycle == "CURRENT"]
                if constraints and getattr(self.sources.inputs, "public_filing_policy", None) is not None:
                    exact = selected[index] if index < len(selected) else None
                    choices = [exact] if exact is not None else [
                        item for item in constraints.values() if (loc := item.metric or item.statement)
                        and (loc.company_id, loc.metric_id, loc.fiscal_year) == (company, metric, int(year))]
                    if len({item.digest for item in choices}) > 1:
                        return None
                    if choices:
                        source = self._actual_source(choices[0])
                        if source.statement is not None:
                            rows = self.sources.statement_records.get(source.statement)
                            candidates = [r for r in candidates if rows and r.ref.record_id == rows[1]["record_id"]
                                          and r.payload.model_dump(mode="json") == rows[1]["payload"]]
                        elif source.metric is not None:
                            candidates = [r for r in candidates if r.payload.observation.document_id == source.metric.document_id]
            if len(candidates) != 1:
                return None
            values.append(candidates[0])
        return values

    def _read(self, spec, need, windows, inputs, *, source=None):
        result = {"status": "FOUND", "records": [], "failure_type": None, "read_bytes": 0}
        local_sources = getattr(self.sources, "requirement_sources", self.sources)
        source = self._actual_source(source)
        if source is not None and source.statement is not None:
            records = self.sources.statement_records.get(source.statement)
            if not records:
                return {"status": "UNAVAILABLE", "records": [], "failure_type": "STATEMENT_NOT_CONFIRMED",
                        "read_bytes": 0}
            result["records"] = records
        elif source is not None:
            if (source.metric is not None and source.metric.document_id in getattr(self.sources.inputs, "public_filing_entries", {})
                    and source.metric.document_id not in self.sources.corpus.documents):
                return {"status": "UNAVAILABLE", "records": [], "failure_type": "PUBLIC_FILING_NOT_CONFIRMED",
                        "read_bytes": 0}
            result["records"] = (read_mapped_metric(self.sources, spec, source.metric)[0]
                                 if source.metric is not None else [read_reviewed_excerpt(self.sources, spec, source.excerpt)])
        elif need.kind == "METRIC":
            evidence, values, status = metric_records(local_sources, spec, need.company_id, need.metric_id)
            result.update(status=status, records=[*evidence, *(v for v in values if v["payload"]["observation"]["fiscal_year"] == need.fiscal_year)])
        elif need.kind == "CALCULATION":
            if inputs is None:
                result.update(status="UNAVAILABLE", failure_type="MISSING_REGISTERED_INPUT")
            else:
                item = calculation_record(need.calculation_slot, inputs)
                result["records"] = [item]
                # Retain explicit zero/negative-base results as verified status,
                # but do not claim the requested ordinary ratio was acquired.
                if item["payload"]["calculation"]["status"] != "VALID":
                    result.update(status="UNAVAILABLE", failure_type=item["payload"]["calculation"]["status"])
        elif need.kind in {"BACKGROUND", "TEXT_EVIDENCE"}:
            from finresearch.retrieval.disclosure import focus_query, product_supplement
            focused = (need.kind == "TEXT_EVIDENCE" and getattr(self.sources.inputs, "planning_ingress", None)
                       and self.session.store.planning_tree().allow_local_item_limits)
            query = RetrievalQuery(question=need.query, company_id=need.company_id, reporting_year=need.fiscal_year or 2024,
                as_of_date=spec.scope.as_of.date(), corpus_snapshot_id=spec.source_snapshot_id,
                top_k=self.sources.inputs.configs["ranking"]["top_k"])
            gap = None
            if focused and need.target_refs and self.session.research_control:
                gap = self.session.research_control.cursor.load().get('node_gap')
            if (gap and gap.get('read_ranges') and gap['need']['query'] == need.query
                    and focus_query(need.query) == '营业收入构成'):
                doc = gap['document_id']
                if self.sources.corpus.eligible_documents(query) != [doc]:
                    raise CommitConflict("补查不能超出已采纳资料的授权范围")
                passages = product_supplement(self.sources.by_page, doc, need.query, gap['read_ranges'])
                if not passages:
                    return dict(status='NO_HIT', failure_type='NO_NEW_RANGE', records=[], read_bytes=0)
                result['records'] = [excerpt(self.sources, spec, doc, r['pdf_page'], r['line_start'], r['line_end'])
                                     for r in passages]
            else:
                self._search_text(spec, need, query, focused, result)
        elif need.kind == "EXTEND_EXCERPT":
            old = self.session.store.current(need.locator_ref.record_id)
            doc = old.payload.locators[0].document_id
            result["records"] = [excerpt(self.sources, spec, doc, w.pdf_page, w.line_start, w.line_end) for w in windows]
        else:
            result.update(status="NEEDS_INPUT")
        # Dedup within one result, and count actual returned canonical text bytes.
        result["records"] = list({r["record_id"]: r for r in result["records"]}.values())
        result["read_bytes"] = sum(len(loc["text"].encode("utf-8")) for r in result["records"] if r["payload"]["kind"] == "EVIDENCE" for loc in r["payload"]["locators"])
        return result

    def _search_text(self, spec, need, query, focused, result):
        from finresearch.retrieval.disclosure import disclosure_lines, disclosure_queries
        for terms in disclosure_queries(need.query) if focused else (need.query,):
            # Include only the task's mounted, verified filings for a disclosure query.
            try:
                found = self.sources.retriever.retrieve(query.model_copy(update={'question': terms}), "bm25")
            except (FileNotFoundError, PermissionError):
                raise
            except OSError as exc:
                raise TransientReadError("本次资料检索暂时失败") from exc
            for hit in found.hits:
                chunk = hit.chunk
                if focused:
                    page = self.sources.by_page.get((chunk.document_id, chunk.pdf_page))
                    if page is None:
                        continue
                    if not disclosure_lines(need.query, page.normalized_text, chunk.line_start, chunk.line_end):
                        continue
                result["records"].append(excerpt(self.sources, spec, chunk.document_id, chunk.pdf_page))
                for neighbor in (() if focused else hit.adjacent_context):
                    result["records"].append(excerpt(self.sources, spec, neighbor["document_id"], neighbor["pdf_page"]))
            if result['records']:
                return
        result.update(status="NO_HIT" if found.eligible_documents else "UNAVAILABLE",
                      failure_type="QUERY_NO_HIT" if found.eligible_documents else "SOURCE_UNAVAILABLE")

    def _register(self, spec, item):
        payload = verify_excerpt(self.sources, spec, item["payload"]) if item["payload"]["kind"] == "EVIDENCE" else verify_numeric(self.sources, spec, item, self.session.store)
        existing = next((r for r in self.session.store.current_view() if r.ref.record_id == item["record_id"]), None)
        if existing and (existing.lifecycle != "CURRENT" or existing.payload != payload):
            raise CommitConflict("同锁资料与已有版本冲突；需新快照或显式修订，禁止自动更正")
        return self.session.store.register_verified(item["record_id"], payload, expected_revision=self.session.store.revision,
            expected_version=existing.ref.version if existing else None)

    def execute(self, plan: AcceptedPlan, *, needs=None, phase="INITIAL", batch=0, round=0, work_item_id="materials-initial", read_windows=None, after_read=None, after_register=None):
        """One shared interface for first and subsequent material needs.

Caller selects authorized needs/windows; this module neither chooses gaps nor
assembles model context. Test hooks expose crash boundaries, never model tools.
"""
        plan = self.session.codec.plan.model_validate(plan)
        if self.session.codec.quality and self.session.research_control is None:
            raise ValueError('质量合同读取必须先绑定全任务预算')
        if phase not in {"INITIAL", "INCREMENTAL"}:
            raise ValueError("未知取材阶段")
        if phase == "INITIAL" and needs is not None:
            raise ValueError("首轮执行冻结AcceptedPlan，不能替换其需求")
        with task_lock(self.session.lock_path):
            spec = self.sources.validate_session(self.session)
            accepted = self.session.store.planning()
            if spec != plan.spec or accepted is None or accepted.accepted != plan:
                raise CommitConflict("输入计划不是本任务唯一接受的规划")
            requirements = self.execution_requirements(plan, locked=True)
            requirements_sha = requirements.run.digest if requirements is not None else None
            base_needs, planned_needs = requirements.execution_needs if requirements is not None else (plan.needs, ())
            if requirements is not None and phase == 'INCREMENTAL':
                if needs is None:
                    raise ValueError('Candidate incremental execution requires explicit authorized needs')
                typed_needs = tuple(self.session.codec.need.model_validate(n) for n in needs)
                if not typed_needs:
                    raise ValueError('Candidate incremental execution requires at least one authorized need')
                allowed = {n.local_id: n for n in planned_needs}
                from finresearch.workflow.orchestration.context_preparation import authorized_completion
                origins = {n.origin for n in typed_needs}
                if (not origins <= {'PLANNED_PREPARATION', 'ANALYSIS_GAP'} or len(origins) > 1
                        or any(n.origin == 'PLANNED_PREPARATION' and allowed.get(n.local_id) != n
                               and not authorized_completion(requirements, spec, self.session.store.current_view(), n,
                                   (read_windows or {}).get(n.local_id, ())) for n in typed_needs)):
                    raise CommitConflict('Incremental preparation must match the frozen queue, separately from analysis gaps')
                needs = typed_needs
            constraints = ({} if phase == 'INCREMENTAL' and needs and getattr(needs[0], 'origin', None) == 'ANALYSIS_GAP'
                           else source_constraints(requirements))
            original, groups = self._compile(spec, base_needs if needs is None else needs, read_windows or {}, constraints=constraints)
            if phase == "INITIAL" and len(groups) > self.limits.maximum_initial_actions:
                raise ValueError("首轮读取超过协议上限51")
            if phase == "INCREMENTAL" and len(groups) > self.session.runtime.maximum_actions:
                raise ValueError("单批补查含公式依赖超过剩余动作上限")
            delivery_id = "delivery-" + stable_sha256({"work": work_item_id, "spec": spec.digest,
                "needs": [n.model_dump(mode="json") for n in original], "windows": {k: [ReadWindow.model_validate(w).model_dump(mode="json") for w in v] for k, v in (read_windows or {}).items()},
                "phase": phase, "batch": batch, "round": round,
                **({'requirements_sha256': requirements_sha} if requirements_sha is not None else {})})
            old_delivery = self.session.store.material_delivery(delivery_id)
            if old_delivery is not None:
                bundle = self.session.codec.bundle.model_validate(old_delivery)
                for record in bundle.records:
                    if self.session.store.current(record.ref.record_id).ref != record.ref or self.session.store.current(record.ref.record_id).lifecycle != "CURRENT":
                        raise CommitConflict("既有交付资料已失效；不能重播为有效新资料")
                if constraints:
                    self.verify_frozen_sources(spec, bundle, constraints)
                self._publish_bundle(delivery_id, bundle)
                return bundle
            # Conservative preflight prevents partially spending an oversized batch.
            projected = 0
            for key, grouped, _ in groups:
                n = grouped[0]
                deps = self._inputs(n.company_id, n.calculation_slot) if n.kind == "CALCULATION" else None
                sig = self._signature(key, spec, deps)
                with self.session.store.transaction() as conn:
                    exists = conn.execute("SELECT 1 FROM material_meter WHERE signature=?", (sig,)).fetchone()
                projected += int(exists is None)
            usage_before = self.session.store.material_usage()
            cap = self.limits.maximum_initial_actions if phase == "INITIAL" else self.session.runtime.maximum_actions
            if usage_before["initial" if phase == "INITIAL" else "incremental"] + projected > cap:
                raise CommitConflict("取材批次超过剩余动作预算，未执行本批新读取")
            start = self.session.store.begin_material_delivery(delivery_id, {
                "revision_before": self.session.store.revision,
                "content_before": content_fingerprint(self.session.store.current_view()),
                "coverage_before": self.session.store.material_coverage(),
                "original_needs": [n.model_dump(mode="json") for n in original]})
            if self.session.store.task()["status"] == "CREATED":
                self.session.store.set_status("RUNNING")
            before = start["revision_before"]
            old_content = start["content_before"]
            actions, results, acquired, read_sizes = [], [], {}, {}
            found_by_original = defaultdict(list)
            acquisitions = self.session.store.material_acquisitions()
            updates = {}
            for key, grouped, windows in groups:
                need = grouped[0]
                source = source_constraint(need, constraints)
                dependencies = (self._inputs(need.company_id, need.calculation_slot, need=need, constraints=constraints)
                                if need.kind == "CALCULATION" else None)
                signature = self._signature(key, spec, dependencies)
                control = self.session.research_control
                if control is not None:
                    with self.session.store.transaction() as conn:
                        cached = conn.execute("SELECT 1 FROM material_meter WHERE signature=?", (signature,)).fetchone() is not None
                    known = self.session.store.action_state("V2_MATERIAL_READ", {"signature":signature}) in {"DONE", "FAILED"}
                    if not known:
                        control.check_time()
                    if not cached:
                        if phase == "INCREMENTAL":
                            active = control.cursor.load()["active"]
                            preparation_bound = False
                            if self.session.codec.quality and need.origin == 'PLANNED_PREPARATION':
                                from finresearch.workflow.orchestration.quality_preparation import PreparationQueue
                                queue = PreparationQueue.__new__(PreparationQueue)
                                queue.store = self.session.store
                                prepared = queue.load()
                                preparation_bound = bool(prepared and prepared['active'] and prepared['active']['work'] == work_item_id
                                    and prepared.get('requirements_sha256') == requirements_sha
                                    and signature in prepared['active']['new_signatures'] and control.cursor.load()['phase'] == 'FIRST_PASS')
                            if not preparation_bound and (active is None or signature not in active["request"]["new_signatures"]):
                                raise CommitConflict("补查动作未绑定当前有界批次")
                tool = "REGISTERED_EXCERPT" if source is not None and source.excerpt is not None else TOOLS[need.kind]
                action = self.session.codec.material_action(action_id="material-" + signature[:32], need_ids=tuple(dict.fromkeys(n.local_id for n in grouped)),
                    need=need, scope=spec.scope, snapshot_id=spec.source_snapshot_id, tool=tool, tool_version=TOOL_VERSION,
                    signature=signature, batch=batch, round=round, work_item_id=work_item_id, read_windows=windows,
                    **({"exact_source_sha256": source.digest} if source is not None else {}))
                self.session.store.reserve_material(signature, phase, maximum_initial=self.limits.maximum_initial_actions, maximum_incremental=self.session.runtime.maximum_actions)
                arguments = {"signature": signature}
                def read_attempt():
                    if control is not None:
                        control.check_time()  # Each retry is a new read, not an in-flight continuation.
                    return self._read(spec, need, windows, dependencies, **({"source": source} if source is not None else {}))
                try:
                    raw = self.session.store.call("V2_MATERIAL_READ", arguments,
                        read_attempt, maximum_attempts=self.session.runtime.read_only_maximum_attempts)
                except ResearchStop:
                    raise
                except TransientReadError:
                    raw = self._failed_read(arguments)
                except (ValueError, KeyError, OSError):
                    raw = self._failed_read(arguments)
                except RuntimeError:
                    if self.session.store.action_state("V2_MATERIAL_READ", arguments) != "FAILED":
                        raise
                    raw = self._failed_read(arguments)
                if after_read:
                    after_read(action, raw)
                self.session._check_inputs()
                try:
                    group = RawMaterialGroup.model_validate(raw)
                    raw = group.model_dump(mode="json")
                    self._check_read_contract(need, raw)
                    if group.read_bytes != group.actual_read_bytes:
                        raise ValueError("工具结果组读取字节与实际内容不一致")
                    proof = (self._verify_source(spec, source, raw["records"])
                             if source is not None and raw["status"] == "FOUND" else None)
                    verified_items = verify_material_group(self.sources, spec, raw["records"], self.session.store)
                except ValueError as exc:
                    self.session.store.event({"event": "MATERIAL_GROUP_REJECTED", "action": action.action_id,
                        "exception_type": type(exc).__name__, "reason": "整组预核验拒绝；未登记本动作任何资料"})
                    raise
                self.session._check_inputs()
                refs = []
                for item in verified_items:
                    ref = self._register(spec, item)
                    acquired[ref.record_id] = ref
                    if after_register:
                        after_register(ref)
                    if need.kind != "METRIC" or ref.kind == "OBSERVATION":
                        refs.append(ref)
                if raw["status"] != "FOUND":
                    refs = []
                read_sizes[signature] = raw["read_bytes"]
                requirement_ids = tuple(sorted({rid for n in grouped for rid in n.answer_requirement_ids}))
                result = self.session.codec.material_result(action_id=action.action_id, status=raw["status"], refs=tuple(refs),
                    content_sha256=stable_sha256(raw["records"]), actual_need=need, coverage=requirement_ids,
                    failure_type=raw["failure_type"], actual_read_windows=windows,
                    **({"source_verification": proof} if proof is not None else {}))
                actions.append(action)
                results.append(result)
                for n in grouped:
                    found_by_original[n.local_id].append(result.status)
                for rid in requirement_ids:
                    acquisition_key = stable_sha256({"request_key": key, "requirement_id": rid, "work": work_item_id})
                    value = {"company_id": need.company_id, "requirement_id": rid, "request_key": key,
                        "result": result.model_dump(mode="json"), "bindings": [
                            {"binding_id": "need-" + stable_sha256([work_item_id, n.local_id])[:32],
                             "work_item_id": work_item_id, "need": n.model_dump(mode="json")}
                            for n in grouped if rid in n.answer_requirement_ids]}
                    acquisitions[acquisition_key] = updates[acquisition_key] = value
            previous_coverage = start["coverage_before"]
            coverage = build_coverage(spec, acquisitions, self.session.store.current_view(), self.protocol,
                calculation_slots=requirements.material_calculation_slots if requirements is not None else None)
            records = tuple(self.session.store.current(r.record_id) for r in acquired.values())
            now_content = content_fingerprint(self.session.store.current_view())
            new_refs = tuple(r.ref for r in records if r.revision > before)
            changed_coverage = [c for c in coverage if c.key not in previous_coverage
                or CoverageItem.model_validate(previous_coverage[c.key]).content_digest != c.content_digest]
            changes = tuple(sorted({c.requirement_id for c in changed_coverage}))
            effective = old_content != now_content
            affected = effective or bool(changes)
            expanded_ids = {r.record_id for action, result in zip(actions, results) if action.tool == "REGISTERED_EXCERPT" for r in result.refs}
            delta = MaterialDelta(new_refs=new_refs, expanded_refs=tuple(r for r in new_refs if r.record_id in expanded_ids),
                coverage_changes=changes, affected_companies=tuple(sorted(
                    {c.company_id for c in changed_coverage} | {material_owner(r) for r in records if r.revision > before})) if affected else (),
                affected_need_ids=tuple(n.local_id for n in original) if affected else (), effective_content_sha256=now_content)
            missing = tuple(n.local_id for n in original if not found_by_original[n.local_id] or any(s != "FOUND" for s in found_by_original[n.local_id]))
            usage = self.session.store.material_usage()
            byte_total = usage["bytes"] + sum(max(0, size - self._previous_bytes(sig)) for sig, size in read_sizes.items())
            # Finite upper bound derived from maximum allowed pages per action and
            # the locked corpus, rather than an invented model token allowance.
            largest_pages = sorted((len(p.normalized_text.encode("utf-8")) for p in self.sources.corpus.pages.values()), reverse=True)[:10]
            if byte_total > (self.limits.maximum_initial_actions + self.session.runtime.maximum_actions) * sum(largest_pages):
                raise CommitConflict("读取字节超过锁定语料推导上限")
            bundle = self.session.codec.bundle(spec_sha256=spec.digest, requested_needs=original, revision_before=before, revision_after=self.session.store.revision,
                actions=tuple(actions), results=tuple(results), records=records, coverage=tuple(coverage), delta=delta,
                missing_need_ids=missing, initial_actions_used=usage["initial"], incremental_actions_used=usage["incremental"],
                read_attempts=usage["attempts"], read_utf8_bytes=byte_total, source_acceptance_sha256=self.sources.acceptance_sha256)
            self.session.store.save_material_delivery(delivery_id, bundle.model_dump(mode="json"), coverage, read_sizes=read_sizes, acquisitions=updates)
            self._publish_bundle(delivery_id, bundle)
            return bundle

    def verify_frozen_sources(self, spec, bundle, constraints):
        """Discard an unbound or changed cached proof before reusing a delivery."""
        records = {record.ref: record for record in bundle.records}
        for action, result in zip(bundle.actions, bundle.results, strict=True):
            source = source_constraint(action.need, constraints)
            if source is None:
                continue
            if action.exact_source_sha256 != source.digest:
                raise CommitConflict("交付缓存与冻结的读取来源不一致")
            if result.status != "FOUND":
                if result.source_verification is not None:
                    raise CommitConflict("未取得的来源不能保留通过核验的证明")
                continue
            refs = set(result.refs)
            if source.metric is not None or source.statement is not None:
                refs.update(dep for ref in result.refs for dep in records[ref].payload.dependencies)
            if any(self.session.store.current(ref.record_id) != records[ref] for ref in refs):
                raise CommitConflict("交付缓存的精确来源记录已失效")
            items = [{"record_id": ref.record_id, "payload": records[ref].payload.model_dump(mode="json")} for ref in refs]
            if self._verify_source(spec, source, items) != result.source_verification:
                raise CommitConflict("交付缓存的实际来源证明与锁定记录不一致")

    def _previous_bytes(self, signature):
        with self.session.store.transaction() as conn:
            row = conn.execute("SELECT read_bytes FROM material_meter WHERE signature=?", (signature,)).fetchone()
            return row[0] if row else 0

    def _signature(self, key, spec, dependencies):
        return stable_sha256({"request": key, "spec": spec.digest, "source_lock": stable_sha256(self.sources.inputs.lock),
            "tool_version": TOOL_VERSION, "dependencies": [r.ref.model_dump(mode="json") for r in dependencies] if dependencies else None})

    def _failed_read(self, arguments):
        from .material_outcomes import source_issue
        kind = self.session.store.material_failure_type(arguments)
        status = {"TEMPORARY": "TRANSIENT_FAILURE", "IDENTITY_CONFLICT": "REQUIRES_NEW_SNAPSHOT"}.get(
            source_issue(kind), "UNAVAILABLE")
        return {"status": status, "failure_type": kind or "NONRETRYABLE_TOOL_FAILURE", "records": [], "read_bytes": 0}

    def _publish_bundle(self, delivery_id, bundle):
        """Recreate absent review artifacts from the authoritative committed DB."""
        atomic_artifact(self.session.directory / "materials" / f"{delivery_id}.json", json_text(bundle.model_dump(mode="json")))
        atomic_artifact(self.session.directory / "source_acceptance.json", json_text(self.sources.acceptance))
        self.session._checkpoint()

    @staticmethod
    def _check_read_contract(need, raw):
        """A genuine source from another company is still wrong for this action.

Check the whole raw group before registering its first record. Source-specific
row/locator/value verification must also finish in verify_material_group before
the first registration. Valid accepted groups retain per-record recovery.
"""
        allowed = {"METRIC": {"EVIDENCE", "OBSERVATION"}, "CALCULATION": {"CALCULATION"},
            "BACKGROUND": {"EVIDENCE"}, "TEXT_EVIDENCE": {"EVIDENCE"}, "EXTEND_EXCERPT": {"EVIDENCE"},
            "HUMAN_REVIEW": set(), "CLARIFICATION": set()}[need.kind]
        primary = "OBSERVATION" if need.kind == "METRIC" else "CALCULATION" if need.kind == "CALCULATION" else "EVIDENCE"
        if raw["status"] == "FOUND" and not any(item["payload"]["kind"] == primary for item in raw["records"]):
            raise ValueError("工具声称FOUND但未返回请求资料，拒绝部分入账")
        for item in raw["records"]:
            payload = TypeAdapter(RecordPayload).validate_python(item["payload"])
            owner = payload.observation if payload.kind == "OBSERVATION" else payload.calculation if payload.kind == "CALCULATION" else payload
            if payload.kind not in allowed or owner.company_id != need.company_id:
                raise ValueError("工具输出类型/公司与请求不一致，拒绝整组入账")
            if payload.kind == "OBSERVATION" and (owner.metric_id != need.metric_id or owner.fiscal_year != need.fiscal_year):
                raise ValueError("工具输出指标/财年与请求不一致")
            if payload.kind == "CALCULATION" and payload.slot != need.calculation_slot:
                raise ValueError("工具输出计算槽与请求不一致")
            if payload.kind == "CALCULATION" and ((raw["status"] == "FOUND") != (owner.status == "VALID")):
                raise ValueError("工具状态与计算可比状态不一致")
            if raw["status"] != "FOUND" and payload.kind != "CALCULATION":
                raise ValueError("未取得状态不得登记来源/观察")
            if payload.kind == "EVIDENCE" and need.kind in {"BACKGROUND", "TEXT_EVIDENCE"} and payload.fiscal_year != (need.fiscal_year or 2024):
                raise ValueError("工具输出文本报告年度与请求不一致")
