"""Opt-in retrieval of an already reviewed public filing for a local catalog gap."""
from __future__ import annotations

import os
import re
from copy import deepcopy
from datetime import date, datetime, timezone
from hashlib import sha256
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import urlsplit

import requests
from pydantic import Field, model_validator

from finresearch.contracts.document_manifest import DocumentManifestRecord
from finresearch.contracts.metrics import stable_sha256
from finresearch.contracts.planning_tree import CalculationNeed, FilingSearchTarget, MetricNeed
from finresearch.contracts.research_v2 import Identifier, V2Model
from finresearch.ingestion.pdf_pages import PDFPageIngestor
from finresearch.ingestion import cninfo_filings
from finresearch.finance import eastmoney_statements
from finresearch.finance.observations import build_definition_index
from finresearch.contracts.planning_tree import AnnualMetricTarget, StatementField
from finresearch.retrieval.corpus import file_sha256
from finresearch.storage.session_store import UnsafeResume, task_lock

ACTION = "PUBLIC_FILING_DOWNLOAD"
DISCOVERY = "PUBLIC_FILING_DISCOVERY"
STATEMENT = "PUBLIC_INCOME_STATEMENT"
STATEMENT_CONFIRMATION = "PUBLIC_INCOME_STATEMENT_CONFIRMATION"
CONFIRMATION = "PUBLIC_FILING_CONFIRMATION"


class PublicFilingPolicy(V2Model):
    """Operator-selected capabilities for one new task, not planner input."""
    document_ids: tuple[Identifier, ...]
    maximum_requests: int = Field(gt=0, strict=True)
    discovery_issuers: dict[Identifier, Identifier] = Field(default_factory=dict, exclude_if=lambda value: not value)
    statement_companies: tuple[Identifier, ...] = Field(default=(), exclude_if=lambda value: not value)
    annual_revenue_fallbacks: dict[Identifier, Identifier] = Field(default_factory=dict, exclude_if=lambda value: not value)
    local_document_ids: tuple[Identifier, ...] | None = Field(default=None, exclude_if=lambda value: value is None)

    @model_validator(mode="after")
    def known_sources(self):
        if not self.document_ids and not self.statement_companies:
            raise ValueError("Choose at least one public material source")
        if set(self.statement_companies) - eastmoney_statements.COMPANY_TYPES.keys():
            raise ValueError("Unknown structured statement issuer")
        return self


def _validate_url(url):
    parsed = urlsplit(url)
    if (parsed.scheme != "https" or parsed.netloc != "static.cninfo.com.cn"
            or parsed.query or parsed.fragment
            or not re.fullmatch(r"/finalpage/\d{4}-\d{2}-\d{2}/\d+\.PDF", parsed.path)):
        raise ValueError("The reviewed filing must point to an exact public CNINFO PDF")


def reviewed_entry(entry):
    record = DocumentManifestRecord.model_validate(entry["manifest"])
    _validate_url(record.source_url)
    if entry["status"] not in ("READY", "REVIEWED_REMOTE") or record.document_type != "ANNUAL_REPORT_FULL" or record.published_on is None:
        raise ValueError("Public filing authority requires a reviewed full annual disclosure")
    return record


def bind_filing_needs(proposal, catalog, approved, compiled, policy):
    """Keep local exact bindings; enable only reviewed annual-table searches."""
    from .planning_tree import _need

    bindings = {row.evidence_id: row for row in compiled.bindings}
    waiting = set()
    for evidence in proposal.evidence_needs:
        if isinstance(evidence, MetricNeed) and isinstance(evidence.source_target, AnnualMetricTarget):
            row = bindings[evidence.id]
            local = [loc for loc in catalog.metric_locations if
                     (loc.company_id, loc.metric_id, loc.fiscal_year, loc.statement_scope, loc.unit)
                     == (evidence.company_id, evidence.metric_id, evidence.fiscal_year,
                         evidence.statement_scope, evidence.unit)]
            if len(local) == 1:
                location, = local
                reason = "通用年度指标命中本地已核验报表"
                detail = {"metric_location": location, "status": "READY"}
            elif not local and evidence.company_id in policy.statement_companies and evidence.metric_id == "revenue" and evidence.unit == "CNY_YUAN" and evidence.statement_scope == "CONSOLIDATED":
                reason = "本地缺少对应观察，按截止日核验公开合并利润表字段"
                detail = {"statement": StatementField(company_id=evidence.company_id, fiscal_year=evidence.fiscal_year),
                          "status": "PENDING_SEARCH"}
                approved_locator = policy.annual_revenue_fallbacks.get(evidence.id)
                if approved_locator:
                    fallback = next((loc for loc in approved.metric_locations if loc.locator_id == approved_locator
                                     and loc.document_id in policy.document_ids
                                     and (loc.company_id, loc.fiscal_year, loc.metric_id, loc.statement_scope, loc.unit)
                                     == (evidence.company_id, evidence.fiscal_year, evidence.metric_id,
                                         evidence.statement_scope, evidence.unit)), None)
                    if fallback is None:
                        raise ValueError("Authorized annual revenue fallback does not match the reviewed need")
                    reason += "；接口版本晚于截止日时仅可取本项已审阅的年报行列"
                    detail["fallback_metric"] = fallback
                waiting.add(evidence.id)
            else:
                continue
            bindings[evidence.id] = row.model_copy(update={**detail, "reason": reason,
                "need": _need(evidence, row.uses, reason, kind="METRIC", metric_id=evidence.metric_id,
                              fiscal_year=evidence.fiscal_year)})
            continue
        if not isinstance(evidence, MetricNeed) or not isinstance(evidence.source_target, FilingSearchTarget):
            continue
        target = evidence.source_target
        if target.kind != "FILING_TABLE":
            continue

        def matches(location):
            return (location.company_id, location.metric_id, location.fiscal_year, location.reporting_year,
                    location.statement_scope, location.unit) == (
                        evidence.company_id, evidence.metric_id, evidence.fiscal_year, target.reporting_year,
                        evidence.statement_scope, evidence.unit)

        local = [location for location in catalog.metric_locations if matches(location)]
        choices = local or [location for location in approved.metric_locations if matches(location)]
        if len(choices) != 1:
            continue
        reason = ("按本地已核验年报行列读取" if local else
                  "本地目录缺档；等待 C2 冻结已核验年报的外部取回条件")
        row = bindings[evidence.id]
        bindings[evidence.id] = row.model_copy(update={
            "status": "READY" if local else "PENDING_SEARCH",
            "reason": reason, "metric_location": choices[0],
            "need": _need(evidence, row.uses, reason, kind="METRIC",
                          metric_id=evidence.metric_id, fiscal_year=evidence.fiscal_year)})
        if not local:
            waiting.add(evidence.id)

    pending = [need for need in proposal.evidence_needs if isinstance(need, CalculationNeed)]
    while pending:
        changed = False
        for need in tuple(pending):
            row = bindings[need.id]
            if any(bindings[ref].need is None for ref in need.input_ids):
                continue
            pending.remove(need)
            changed = True
            if row.status == "SOURCE_MISMATCH":
                continue
            depends_on_pending = bool(waiting.intersection(need.input_ids))
            reason = "等待登记计算的实际输入版本" if depends_on_pending else "使用对应证据和登记计算槽"
            bindings[need.id] = row.model_copy(update={
                "status": "PENDING_SEARCH" if depends_on_pending else "READY",
                "reason": reason,
                "need": _need(need, row.uses, reason, kind="CALCULATION",
                              formula_id=need.formula_id, calculation_slot=need.calculation_slot)})
            if depends_on_pending:
                waiting.add(need.id)
        if not changed:
            break
    return compiled.model_copy(update={"bindings": tuple(bindings.values())})


def fetch_public_pdf(url, size, *, timeout):
    """Fetch one reviewed PDF URL without credentials, redirects or retries."""
    _validate_url(url)
    with requests.Session() as client:
        client.trust_env = False
        with client.get(url, stream=True, timeout=(timeout, timeout), allow_redirects=False,
                        headers={"Accept-Encoding": "identity"}) as response:
            if response.status_code != 200:
                raise OSError(f"Public filing returned HTTP {response.status_code}")
            payload = bytearray()
            for chunk in response.iter_content(chunk_size=128 * 1024):
                if len(payload) + len(chunk) > size:
                    raise ValueError("Public filing exceeds the reviewed byte count")
                payload.extend(chunk)
            return bytes(payload)


class PublicFilingPreparation:
    def __init__(self, session, sources):
        self.session, self.sources = session, sources
        self.store = session.store
        self.policy = sources.inputs.public_filing_policy

    def requests(self, snapshot):
        """Read only the exact sources frozen by the trusted C2 review."""
        result = {}
        for company in snapshot.companies:
            execution = company.execution
            review = execution.tree_review
            if review is None:
                raise UnsafeResume("Public filing preparation requires a frozen tree review")
            traces = {trace.need_id: trace for trace in review.needs}
            for need in (*execution.base_needs, *execution.planned_needs):
                constraint = review.source_constraints.get(need.local_id)
                metric = constraint.metric if constraint else None
                if constraint and constraint.fallback_metric and constraint.digest in getattr(self.sources, "late_statement_fallbacks", ()):
                    metric = constraint.fallback_metric
                    if self.policy.annual_revenue_fallbacks.get(traces[need.local_id].evidence_id) != metric.locator_id:
                        raise UnsafeResume("Frozen fallback is outside the authorization for this evidence ID")
                if metric is None or metric.document_id in self.sources.inputs.local_filing_ids:
                    continue
                if metric.document_id not in self.sources.inputs.public_filing_entries:
                    raise UnsafeResume("Frozen public filing is outside this task's operator-approved catalog")
                result.setdefault(metric.document_id, []).append({
                    "need_id": need.local_id, "evidence_id": traces[need.local_id].evidence_id,
                    "mandatory": need.mandatory, "source_constraint_sha256": constraint.digest,
                })
        return result

    def _arguments(self, snapshot, doc_id, uses):
        return {"requirements": snapshot.run.digest, "document_id": doc_id,
                "uses_sha256": stable_sha256(uses)}

    def _statement_requests(self, snapshot):
        result = {}
        for company in snapshot.companies:
            review = company.execution.tree_review
            if review is None:
                raise UnsafeResume("Missing frozen source constraints")
            for trace in review.needs:
                bound = review.source_constraints.get(trace.need_id)
                field = bound.statement if bound else None
                if field is None:
                    continue
                if field.company_id not in self.policy.statement_companies:
                    raise UnsafeResume("Income statement is outside the approved company set")
                need = next(n for n in (*company.execution.base_needs, *company.execution.planned_needs)
                            if n.local_id == trace.need_id)
                use = {"need_id": trace.need_id, "evidence_id": trace.evidence_id,
                       "source_constraint_sha256": bound.digest, "mandatory": need.mandatory}
                if bound.fallback_metric is not None:
                    use["fallback_locator_id"] = bound.fallback_metric.locator_id
                result.setdefault(field, []).append(use)
        return result

    def _prepare_statements(self, snapshot, cutoff, fetch):
        pending = []
        activated = set()
        for field, uses in self._statement_requests(snapshot).items():
            args = {"requirements": snapshot.run.digest, "field": field.model_dump(mode="json"),
                    "uses_sha256": stable_sha256(uses)}
            params = eastmoney_statements.parameters(field.company_id, field.fiscal_year)
            def download():
                self.session._check_inputs()
                self.session.research_control.check_time()
                raw = eastmoney_statements.fetch_statement(params)
                return {"response": raw.decode("utf-8"), "sha256": sha256(raw).hexdigest()}
            receipt = self.store.completed_result(STATEMENT, args)
            if receipt is None and fetch and self._request_slot(args, STATEMENT):
                try:
                    receipt = self.store.call(STATEMENT, args, download, maximum_attempts=1)
                except UnsafeResume:
                    raise
                except (OSError, ValueError):
                    pass
            if receipt is not None:
                raw = receipt["response"].encode("utf-8")
                if sha256(raw).hexdigest() != receipt["sha256"]:
                    raise UnsafeResume("Structured response digest changed")
                confirm_args = {**args, "receipt_sha256": stable_sha256(receipt)}
                def verify():
                    try:
                        proof = eastmoney_statements.verify_annual_revenue(raw, field.company_id,
                                                                          field.fiscal_year, cutoff)
                    except (KeyError, TypeError, ValueError) as error:
                        return {"accepted": False, "reason": str(error)}
                    return {"accepted": True, "proof": proof}
                decision = self.store.completed_result(STATEMENT_CONFIRMATION, confirm_args)
                if decision is None and fetch:
                    decision = self.store.call(STATEMENT_CONFIRMATION, confirm_args, verify)
                if decision is not None and decision != verify():
                    raise UnsafeResume("Persisted statement confirmation differs from its actual response")
                if decision and decision["accepted"]:
                    definition = build_definition_index(self.sources.dictionary)[field.metric_id]
                    self.sources.statement_records[field] = eastmoney_statements.material_records(decision["proof"], definition)
                    continue
                if decision and not decision["accepted"] and any("fallback_locator_id" in use for use in uses):
                    # Run the same issuer, period, field and currency checks without the task cutoff.
                    # This classifies the rejection; the later observation is never registered.
                    try:
                        candidate = eastmoney_statements.verify_annual_revenue(raw, field.company_id, field.fiscal_year, date.max)
                    except (KeyError, TypeError, ValueError):
                        candidate = None
                    if candidate and date.fromisoformat(candidate["version_date"]) > cutoff:
                        activated.update(use["source_constraint_sha256"] for use in uses if "fallback_locator_id" in use)
            pending.extend(u["need_id"] for u in uses if u["mandatory"] and u["source_constraint_sha256"] not in activated)
        self.sources.late_statement_fallbacks = activated
        return pending

    def _path(self, doc_id):
        base = self.session.directory
        path = (base / "public_filings" / doc_id / "source.pdf").resolve()
        if not path.is_relative_to(base.resolve()):
            raise UnsafeResume("Public filing artifact escaped its task")
        return path

    def _used(self, conn):
        return conn.execute("SELECT COALESCE(SUM(attempts),0) FROM action WHERE name IN (?,?,?)",
                            (ACTION, DISCOVERY, STATEMENT)).fetchone()[0]

    def _request_slot(self, arguments, name=ACTION):
        key = self.store.action_key(name, arguments)
        with self.store.transaction() as conn:
            row = conn.execute("SELECT status FROM action WHERE key=?", (key,)).fetchone()
            if row:
                if row[0] == "RUNNING":
                    conn.execute("UPDATE action SET status='UNKNOWN',failure_type=? WHERE key=?",
                                 ("PUBLIC_FILING_RESULT_UNKNOWN", key))
                return False
            return self._used(conn) < self.policy.maximum_requests

    def _discovery(self, record, arguments, cutoff, fetch):
        issuer = self.policy.discovery_issuers.get(record.ts_code)
        if issuer is None:
            return True
        year = int(record.reporting_period)
        query = cninfo_filings.search_parameters(record.ts_code, issuer, year, cutoff)

        def search():
            self.session._check_inputs()
            self.session.research_control.check_time()
            raw = cninfo_filings.fetch_search(query)
            return {"response": raw.decode("utf-8"), "sha256": sha256(raw).hexdigest()}

        saved = self.store.completed_result(DISCOVERY, arguments)
        if saved is None and fetch and self._request_slot(arguments, DISCOVERY):
            try:
                saved = self.store.call(DISCOVERY, arguments, search, maximum_attempts=1)
            except UnsafeResume:
                raise
            except (OSError, ValueError):
                return False
        if saved is None:
            return False
        return self._selection(saved, record, cutoff)["status"] == "FOUND"

    def _selection(self, saved, record, cutoff):
        raw = saved["response"].encode("utf-8")
        if saved["sha256"] != sha256(raw).hexdigest():
            raise UnsafeResume("Stored CNINFO search response changed")
        try:
            result = cninfo_filings.select_annual_filing(raw, record.ts_code,
                self.policy.discovery_issuers[record.ts_code], int(record.reporting_period), cutoff)
        except (ValueError, TypeError, KeyError, OverflowError, OSError, AttributeError) as error:
            return {"status": "UNVERIFIABLE_SEARCH_RESULT", "reason": str(error)}
        selected = result["selected"]
        if selected is not None and selected["source_url"] != record.source_url:
            return {"status": "REGISTERED_VERSION_MISMATCH", "announcement_id": selected["announcement_id"]}
        selection = {"status": result["status"], "announcement_id": selected["announcement_id"] if selected else None,
                     "amendments": result["amendments"]}
        if selected is not None:
            selection.update(published_on=selected["published_on"], source_url=selected["source_url"])
        return selection

    def _download(self, record, path):
        self.session._check_inputs()
        self.session.research_control.check_time()
        if path.exists():
            raise UnsafeResume("Public filing artifact has no completed acquisition receipt")
        payload = fetch_public_pdf(record.source_url, record.size_bytes, timeout=12)
        if (len(payload) != record.size_bytes or not payload.startswith(b"%PDF-")
                or sha256(payload).hexdigest() != record.sha256):
            raise ValueError("Public filing bytes differ from the reviewed disclosure")
        self.session._check_inputs()
        self.store.check_cancelled()
        path.parent.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(dir=path.parent, delete=False) as temporary:
            temporary.write(payload)
            tmp = Path(temporary.name)
        try:
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)
        return {"source_url": record.source_url, "size_bytes": len(payload), "sha256": record.sha256,
                "retrieved_at": datetime.now(timezone.utc).isoformat()}

    def _confirm(self, entry, record, path, receipt, arguments, *, commit):
        if (receipt["source_url"] != record.source_url or receipt["size_bytes"] != record.size_bytes
                or receipt["sha256"] != record.sha256 or not path.is_file()
                or path.stat().st_size != record.size_bytes or file_sha256(path) != record.sha256):
            raise UnsafeResume("Public filing receipt or its immutable PDF is missing or damaged")
        actual = deepcopy(entry)
        actual["status"] = "READY"
        root = self.sources.inputs.root
        actual["manifest"]["local_path"] = path.relative_to(root).as_posix()
        actual["manifest"]["retrieved_at"] = receipt["retrieved_at"]
        expected = actual["snapshot"]
        pages = path.parent / "pages" / expected["snapshot_id"]
        expected.update(pages_path=(pages / "pages.jsonl").relative_to(root).as_posix(),
                        snapshot_manifest_path=(pages / "snapshot.json").relative_to(root).as_posix())
        confirmation_args = {**arguments, "download_sha256": stable_sha256(receipt)}

        def verify():
            snapshot = PDFPageIngestor(root, path.parent / "pages", snapshot_prefix="s3").import_document(actual["manifest"])
            if (snapshot.snapshot_id != expected["snapshot_id"]
                    or snapshot.pages_sha256 != expected["pages_sha256"]):
                raise UnsafeResume("Rebuilt public filing pages differ from the reviewed snapshot")
            return actual

        attachment = (self.store.call(CONFIRMATION, confirmation_args, verify)
                      if commit else self.store.completed_result(CONFIRMATION, confirmation_args))
        if attachment is not None:
            if attachment != actual:
                raise UnsafeResume("Public filing confirmation differs from the approved source")
            self.sources.mount_public_filing(attachment)

    def prepare(self, snapshot, *, fetch=False, after_receipt=None):
        if snapshot.run is None:
            return ()
        pending = []
        with task_lock(self.session.lock_path):
            spec = (self.sources.validate_session(self.session) if fetch else
                    self.sources.validate_stored_session(self.session))
            pending.extend(self._prepare_statements(snapshot, spec.scope.as_of.date(), fetch))
            for doc_id, uses in self.requests(snapshot).items():
                entry = self.sources.inputs.public_filing_entries[doc_id]
                record = reviewed_entry(entry)
                path = self._path(doc_id)
                arguments = self._arguments(snapshot, doc_id, uses)
                receipt = self.store.completed_result(ACTION, arguments)
                if not self._discovery(record, arguments, spec.scope.as_of.date(), fetch):
                    if receipt is not None:
                        raise UnsafeResume("Download receipt has no matching authorized discovery")
                    pending.extend(need["need_id"] for need in uses if need["mandatory"])
                    continue
                if receipt is None and fetch:
                    if not self._request_slot(arguments):
                        pending.extend(need["need_id"] for need in uses if need["mandatory"])
                        continue
                    try:
                        receipt = self.store.call(
                            ACTION, arguments, lambda: self._download(record, path), maximum_attempts=1,
                            after_commit=after_receipt)
                    except UnsafeResume:
                        raise
                    except (RuntimeError, ValueError, OSError):
                        pending.extend(need["need_id"] for need in uses if need["mandatory"])
                        continue
                if receipt is not None:
                    self._confirm(entry, record, path, receipt, arguments, commit=fetch)
        return tuple(pending)

    def status(self, snapshot):
        if snapshot.run is None:
            return []
        result = []
        with self.store.transaction() as conn:
            used = self._used(conn)
        remaining = used < self.policy.maximum_requests
        for field, uses in self._statement_requests(snapshot).items():
            args = {"requirements": snapshot.run.digest, "field": field.model_dump(mode="json"),
                    "uses_sha256": stable_sha256(uses)}
            key = self.store.action_key(STATEMENT, args)
            with self.store.transaction() as conn:
                row = conn.execute("SELECT status,attempts,failure_type FROM action WHERE key=?", (key,)).fetchone()
            receipt = self.store.completed_result(STATEMENT, args)
            decision = self.store.completed_result(STATEMENT_CONFIRMATION,
                {**args, "receipt_sha256": stable_sha256(receipt)}) if receipt else None
            result.append({"source": "STRUCTURED_API", "field": args["field"], "uses": uses,
                "local": "NO_MATCHING_OBSERVATION", "attempts": row[1] if row else 0,
                "state": row[0] if row else ("PLANNED" if remaining else "BUDGET_EXHAUSTED"),
                "verification": ("CONFIRMED" if decision["accepted"] else "REJECTED") if decision else "PENDING",
                "failure_type": (decision or {}).get("reason") or (row[2] if row else None),
                "response_sha256": receipt["sha256"] if receipt else None,
                "source_confirmed": field in self.sources.statement_records})
        for doc_id, uses in self.requests(snapshot).items():
            record = reviewed_entry(self.sources.inputs.public_filing_entries[doc_id])
            arguments = self._arguments(snapshot, doc_id, uses)
            receipt = self.store.completed_result(ACTION, arguments)
            key = self.store.action_key(ACTION, arguments)
            discovery_key = self.store.action_key(DISCOVERY, arguments)
            with self.store.transaction() as conn:
                row = conn.execute("SELECT status,attempts,failure_type FROM action WHERE key=?", (key,)).fetchone()
                discovery = conn.execute("SELECT status,attempts,failure_type FROM action WHERE key=?",
                                         (discovery_key,)).fetchone()
            result.append({"document_id": doc_id, "uses": uses, "local": "MISSING_FROM_TASK_CATALOG",
                           "reviewed_publication": {"published_on": record.published_on.isoformat(),
                                                    "date_status": record.date_status,
                                                    "date_evidence_ref": record.date_evidence_ref},
                           "attempts": row[1] if row else 0,
                           "state": row[0] if row else ("PLANNED" if remaining else "BUDGET_EXHAUSTED"),
                           "failure_type": row[2] if row else None, "receipt": receipt,
                           "source_confirmed": doc_id in self.sources.corpus.documents})
            if discovery:
                saved = self.store.completed_result(DISCOVERY, arguments)
                selection = None
                if saved:
                    cutoff = self.sources.validate_stored_session(self.session).scope.as_of.date()
                    selection = self._selection(saved, record, cutoff)
                result[-1]["discovery"] = {"state": discovery[0], "attempts": discovery[1],
                                           "failure_type": discovery[2],
                                           "selection": selection,
                                           "response_sha256": saved["sha256"] if saved else None}
                result[-1]["total_requests"] = discovery[1] + result[-1]["attempts"]
                if selection and selection["status"] != "FOUND" and not row:
                    result[-1]["state"] = "DISCOVERY_UNRESOLVED"
        return result

    def missing_reviewed_needs(self, snapshot):
        """Require actual registered references for every mandatory question-tree material."""
        found = {(binding["need"]["company_id"], binding["need"]["local_id"])
                 for item in self.store.material_acquisitions().values()
                 if item["result"]["status"] == "FOUND" and item["result"]["refs"]
                 for binding in item["bindings"]}
        missing = []
        for company in snapshot.companies:
            execution = company.execution
            reviewed = {trace.need_id for trace in execution.tree_review.needs if trace.evidence_id}
            for need in (*execution.base_needs, *execution.planned_needs):
                if need.local_id in reviewed and need.mandatory and (need.company_id, need.local_id) not in found:
                    missing.append(need.local_id)
        return tuple(missing)
