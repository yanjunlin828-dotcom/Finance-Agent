"""Opt-in retrieval of an already reviewed public filing for a local catalog gap."""
from __future__ import annotations

import json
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
from finresearch.contracts.planning_tree import CalculationNeed, FilingSearchTarget, MetricNeed, ReportedAmountNeed, TextEvidenceNeed
from finresearch.contracts.research_v2 import Identifier, V2Model
from finresearch.ingestion.pdf_pages import PDFPageIngestor
from finresearch.ingestion import cninfo_filings
from finresearch.finance import eastmoney_statements
from finresearch.finance.observations import build_definition_index
from finresearch.contracts.planning_tree import AnnualMetricTarget, StatementField
from finresearch.retrieval.corpus import file_sha256
from finresearch.storage.session_store import UnsafeResume, task_lock
from .input_check_scope import release_static_inputs

ACTION = "PUBLIC_FILING_DOWNLOAD"
CACHE = "PUBLIC_FILING_CACHE"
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
    allow_reviewed_revenue_fallback: bool = Field(default=False, strict=True, exclude_if=lambda value: not value)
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
    from .planning_tree import _need, matching_cells

    bindings = {row.evidence_id: row for row in compiled.bindings}
    waiting = set()
    for evidence in proposal.evidence_needs:
        if not isinstance(evidence, MetricNeed) or bindings[evidence.id].status != "UNMAPPED":
            continue
        if matching_cells(evidence, catalog.metric_locations):
            continue  # ambiguous local versions cannot be resolved by a different channel
        row = bindings[evidence.id]
        choices = matching_cells(evidence, approved.metric_locations)
        if (isinstance(evidence.source_target, AnnualMetricTarget)
                and evidence.company_id in policy.statement_companies and evidence.metric_id == "revenue"
                and evidence.unit == "CNY_YUAN" and evidence.statement_scope == "CONSOLIDATED"):
            reason = "本地缺少对应观察，按截止日核验公开合并利润表字段"
            detail = {"statement": StatementField(company_id=evidence.company_id, fiscal_year=evidence.fiscal_year),
                      "status": "PENDING_SEARCH"}
            approved_locator = policy.annual_revenue_fallbacks.get(evidence.id)
            if not approved_locator and policy.allow_reviewed_revenue_fallback:
                # The provider does not know the tree's evidence IDs at authorization time.
                # Bind once, before retrieval, only for an unambiguous approved cell.
                matches = [loc for loc in choices if loc.document_id in policy.document_ids]
                if len(matches) == 1:
                    approved_locator = matches[0].locator_id
            if approved_locator:
                fallback = next((loc for loc in approved.metric_locations if loc.locator_id == approved_locator
                                 and loc.document_id in policy.document_ids
                                 and (loc.company_id, loc.fiscal_year, loc.metric_id, loc.statement_scope, loc.unit)
                                 == (evidence.company_id, evidence.fiscal_year, evidence.metric_id,
                                     evidence.statement_scope, evidence.unit)), None)
                if fallback is None:
                    raise ValueError("Authorized annual revenue fallback does not match the reviewed need")
                reason += "；接口超时、无记录或版本晚于截止日时仅可取本项已审阅的年报行列"
                detail["fallback_metric"] = fallback
        elif len(choices) == 1:
            reason = "等待核验已登记年报的对应行列"
            detail = {"metric_location": choices[0], "status": "PENDING_SEARCH"}
        else:
            continue
        bindings[evidence.id] = row.model_copy(update={**detail, "reason": reason,
            "need": _need(evidence, row.uses, reason, kind="METRIC", metric_id=evidence.metric_id,
                          fiscal_year=evidence.fiscal_year)})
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
        self.disclosures = {}

    def prepare_disclosures(self, *, fetch=False):
        """Make approved text sources available before freezing the page ranges."""
        tree = self.store.planning_tree()
        if not tree or not tree.allow_local_item_limits or not self.store.planning().accepted:
            return
        scope = tree.proposal.scope
        local = {(d.company_id, d.reporting_year) for d in tree.catalog.documents}
        approved = self.sources.inputs.public_filing_catalog(scope).documents
        uses = {}
        for need in tree.proposal.evidence_needs:
            if not (need.mandatory and isinstance(need, (TextEvidenceNeed, ReportedAmountNeed))
                    and isinstance(need.source_target, FilingSearchTarget)):
                continue
            key = (need.company_id, need.source_target.reporting_year)
            candidates = [d.document_id for d in approved if (d.company_id, d.reporting_year) == key]
            if key in local or len(candidates) != 1:
                continue
            uses.setdefault(candidates[0], []).append({"need_id": need.id, "evidence_id": need.id, "mandatory": True})
        if not uses:
            return
        with task_lock(self.session.lock_path):
            spec = self.sources.validate_session(self.session) if fetch else self.sources.validate_stored_session(self.session)
            for doc_id, rows in uses.items():
                args = {"planning": tree.digest, "document_id": doc_id, "uses_sha256": stable_sha256(rows)}
                self.disclosures[doc_id] = (args, rows)
                self._acquire(doc_id, args, spec.scope.as_of.date(), fetch)
            # Only the early, approved disclosures are visible to the range compiler.
            base = self.sources.requirement_sources
            base.corpus, base.by_page = self.sources.corpus, self.sources.by_page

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
                    allowed = self.policy.annual_revenue_fallbacks.get(traces[need.local_id].evidence_id)
                    if not allowed and self.policy.allow_reviewed_revenue_fallback and (
                            metric.company_id == need.company_id and metric.fiscal_year == need.fiscal_year
                            and metric.metric_id == need.metric_id == 'revenue'
                            and metric.unit == 'CNY_YUAN' and metric.statement_scope == 'CONSOLIDATED'):
                        allowed = metric.locator_id
                    if allowed != metric.locator_id:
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
        if doc_id in self.disclosures:
            return self.disclosures[doc_id][0]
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
                release_static_inputs()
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
            fallback = False
            if receipt is None:
                key = self.store.action_key(STATEMENT, args)
                with self.store.transaction() as conn:
                    row = conn.execute("SELECT status,failure_type FROM action WHERE key=?", (key,)).fetchone()
                fallback = row and row[0] == "FAILED" and row[1] in {
                    "TimeoutError", "ReadTimeout", "ConnectTimeout", "Timeout", "ConnectionError", "OSError"}
            else:
                raw = receipt["response"].encode("utf-8")
                if sha256(raw).hexdigest() != receipt["sha256"]:
                    raise UnsafeResume("Structured response digest changed")
                confirm_args = {**args, "receipt_sha256": stable_sha256(receipt)}
                def verify(previous=None):
                    try:
                        proof = eastmoney_statements.verify_annual_revenue(raw, field.company_id,
                                                                          field.fiscal_year, cutoff)
                    except (KeyError, TypeError, ValueError) as error:
                        # Original receipts stored the literal error. Preserve only an identical rejection.
                        rejected = {"accepted": False, "reason": str(error)}
                        if previous == rejected:
                            return rejected
                        if isinstance(error, eastmoney_statements.EmptyStatement):
                            return {"accepted": False, "reason": "NO_HIT"}
                        if isinstance(error, eastmoney_statements.IncomparableStatement):
                            return {"accepted": False, "reason": "INCOMPARABLE"}
                        return rejected
                    return {"accepted": True, "proof": proof}
                decision = self.store.completed_result(STATEMENT_CONFIRMATION, confirm_args)
                if decision is None and fetch:
                    decision = self.store.call(STATEMENT_CONFIRMATION, confirm_args, verify)
                elif decision is not None and decision != verify(decision):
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
                    try:
                        response = json.loads(raw)
                    except ValueError:
                        response = None
                    fallback = (isinstance(response, dict) and response.get("data") == []
                                and response.get("count", 0) == 0 and response.get("success", True) is True
                                or candidate and date.fromisoformat(candidate["version_date"]) > cutoff)
            if fallback:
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
            release_static_inputs()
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

    def _cached_pdf(self, record):
        root = (self.sources.inputs.root / "storage/public_filings").resolve()
        path = (self.sources.inputs.root / record.local_path).resolve()
        if not path.is_relative_to(root) or not path.is_file() or path.stat().st_size != record.size_bytes:
            return None
        payload = path.read_bytes()
        if payload.startswith(b"%PDF-") and sha256(payload).hexdigest() == record.sha256:
            return payload

    def _download(self, record, path, payload=None):
        self.session._check_inputs()
        self.session.research_control.check_time()
        if path.exists():
            raise UnsafeResume("Public filing artifact has no completed acquisition receipt")
        if payload is None:
            release_static_inputs()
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

    def _seed_pages(self, snapshot, record, pages):
        """A broken optional index is a cache miss. Rebuild only from the task's verified PDF."""
        root = self.sources.inputs.root
        cache = (root / "storage/public_filings").resolve()
        src, meta = [(root / snapshot[k]).resolve() for k in ("pages_path", "snapshot_manifest_path")]
        if pages.exists() or not all(p.is_relative_to(cache) and p.is_file() for p in (src, meta)):
            return
        try:
            raw = meta.read_bytes()
            saved = json.loads(raw)
            if (not isinstance(saved, dict) or saved.get("document_sha256") != record.sha256
                    or any(saved.get(k) != snapshot[k] for k in ("snapshot_id", "document_id", "pages_sha256", "page_count"))
                    or not snapshot["snapshot_id"].endswith("-pdfplumber-" + str(saved.get("parser_version")))):
                return
            data = src.read_bytes()
        except (OSError, ValueError):
            return
        if sha256(data).hexdigest() == snapshot["pages_sha256"]:
            pages.mkdir(parents=True)
            (pages / "pages.jsonl").write_bytes(data)
            (pages / "snapshot.json").write_bytes(raw)

    def _cache_verified(self, snapshot, record, pdf, pages):
        """Install immutable, independent copies after the task verified both hashes."""
        root = self.sources.inputs.root
        cache = (root / "storage/public_filings").resolve()
        for source, relative in ((pdf, record.local_path), (pages / "pages.jsonl", snapshot["pages_path"]),
                                 (pages / "snapshot.json", snapshot["snapshot_manifest_path"])):
            dest = (root / relative).resolve()
            if not dest.is_relative_to(cache) or dest.exists():
                continue
            try:
                dest.parent.mkdir(parents=True, exist_ok=True)
                with NamedTemporaryFile(dir=dest.parent, delete=False) as temp:
                    pending = Path(temp.name)
                    temp.write(source.read_bytes())
                try:
                    if os.name == "nt":
                        os.rename(pending, dest)  # Windows refuses an existing destination.
                    else:
                        os.link(pending, dest)
                finally:
                    pending.unlink(missing_ok=True)
            except OSError:
                # The task already owns the verified originals. Cache is optional.
                continue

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
            if self.store.completed_result(CACHE, arguments):
                self._seed_pages(entry["snapshot"], record, pages)
            snapshot = PDFPageIngestor(root, path.parent / "pages", snapshot_prefix="s3").import_document(actual["manifest"])
            if (snapshot.snapshot_id != expected["snapshot_id"]
                    or snapshot.pages_sha256 != expected["pages_sha256"]):
                raise UnsafeResume("Rebuilt public filing pages differ from the reviewed snapshot")
            self._cache_verified(entry["snapshot"], record, path, pages)
            return actual

        attachment = (self.store.call(CONFIRMATION, confirmation_args, verify)
                      if commit else self.store.completed_result(CONFIRMATION, confirmation_args))
        if attachment is not None:
            if attachment != actual:
                raise UnsafeResume("Public filing confirmation differs from the approved source")
            self.sources.mount_public_filing(attachment)

    def _acquire(self, doc_id, arguments, cutoff, fetch, after_receipt=None):
        entry = self.sources.inputs.public_filing_entries[doc_id]
        record = reviewed_entry(entry)
        path = self._path(doc_id)
        receipt = self.store.completed_result(CACHE, arguments) or self.store.completed_result(ACTION, arguments)
        if not self._discovery(record, arguments, cutoff, fetch):
            if receipt is not None:
                raise UnsafeResume("Download receipt has no matching authorized discovery")
            return False
        if receipt is None and fetch:
            if self.store.action_state(ACTION, arguments) is not None:
                self._request_slot(arguments)  # Preserve unknown outcomes without trying another channel.
                return False
            payload = self._cached_pdf(record)
            if payload is None and not self._request_slot(arguments):
                return False
            try:
                receipt = self.store.call(
                    CACHE if payload is not None else ACTION, arguments,
                    lambda: self._download(record, path, payload), maximum_attempts=1, after_commit=after_receipt)
            except UnsafeResume:
                raise
            except (RuntimeError, ValueError, OSError):
                return False
        if receipt is not None:
            self._confirm(entry, record, path, receipt, arguments, commit=fetch)
        return doc_id in self.sources.corpus.documents

    def prepare(self, snapshot, *, fetch=False, after_receipt=None):
        if snapshot.run is None:
            return ()
        with task_lock(self.session.lock_path):
            spec = (self.sources.validate_session(self.session) if fetch else
                    self.sources.validate_stored_session(self.session))
            cutoff = spec.scope.as_of.date()
            pending = self._prepare_statements(snapshot, cutoff, fetch)
            for doc_id, uses in self.requests(snapshot).items():
                if doc_id in self.disclosures and doc_id in self.sources.corpus.documents:
                    continue
                if not self._acquire(doc_id, self._arguments(snapshot, doc_id, uses), cutoff, fetch, after_receipt):
                    pending.extend(need["need_id"] for need in uses if need["mandatory"])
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
        requests_by_doc = self.requests(snapshot)
        for doc_id, (_, rows) in self.disclosures.items():
            requests_by_doc.setdefault(doc_id, []).extend(rows)
        for doc_id, uses in requests_by_doc.items():
            record = reviewed_entry(self.sources.inputs.public_filing_entries[doc_id])
            arguments = self._arguments(snapshot, doc_id, uses)
            cached = self.store.completed_result(CACHE, arguments)
            receipt = cached or self.store.completed_result(ACTION, arguments)
            key = self.store.action_key(CACHE if cached else ACTION, arguments)
            discovery_key = self.store.action_key(DISCOVERY, arguments)
            with self.store.transaction() as conn:
                row = conn.execute("SELECT status,attempts,failure_type FROM action WHERE key=?", (key,)).fetchone()
                discovery = conn.execute("SELECT status,attempts,failure_type FROM action WHERE key=?",
                                         (discovery_key,)).fetchone()
            result.append({"document_id": doc_id, "uses": uses, "local": "VERIFIED_CACHE" if cached else "MISSING_FROM_TASK_CATALOG",
                           "reviewed_publication": {"published_on": record.published_on.isoformat(),
                                                    "date_status": record.date_status,
                                                    "date_evidence_ref": record.date_evidence_ref},
                           "attempts": row[1] if row and not cached else 0,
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

    def missing_reviewed_needs(self, snapshot, *, allow_partial=False):
        """Return blocking gaps. Only an actual reviewed read can support partial delivery."""
        found = {(binding["need"]["company_id"], binding["need"]["local_id"])
                 for item in self.store.material_acquisitions().values()
                 if item["result"]["status"] == "FOUND" and item["result"]["refs"]
                 for binding in item["bindings"]}
        missing = []
        supported = False
        for company in snapshot.companies:
            execution = company.execution
            reviewed = {trace.need_id for trace in execution.tree_review.needs if trace.evidence_id}
            for need in (*execution.base_needs, *execution.planned_needs):
                if need.local_id in reviewed and need.mandatory:
                    if (need.company_id, need.local_id) in found:
                        supported = True
                    else:
                        missing.append(need.local_id)
        return () if allow_partial and supported else tuple(missing)
