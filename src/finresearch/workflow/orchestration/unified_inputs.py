"""U2 input locks and metadata-only planning descriptor.

No old G3 identity is rewritten. UNIFIED_V2 independently accepts the same
READY corpus, checked PDFs/pages and visually reviewed financial mappings.
Source files are pinned before planning; edits require a new derived task.
"""
from __future__ import annotations

import hashlib
import json
from copy import copy
from functools import lru_cache
from pathlib import Path
from finresearch.contracts.metrics import stable_sha256
from finresearch.contracts.planning_tree import (
    QUESTION_TREE_V1, CatalogDocument, MappedMetricLocation, PlanningCatalog,
)
from finresearch.contracts.research_v2 import CoverageItem, FinancialScope, calendar_date
from finresearch.retrieval.corpus import file_sha256, ResearchCorpus, chunk_pages, filing_versions
from finresearch.retrieval.multi_document import MultiDocumentRetriever
from finresearch.storage.local_paths import io_path
from finresearch.workflow.orchestration.session_executor import validate_input_lock
from finresearch.workflow.orchestration.input_check_scope import input_check_scope
from finresearch.workflow.orchestration.context_profiles import DEFAULT_CONTEXT_PROFILE, REVIEWED_CONTEXT_PROFILE, PROFILE_PROTOCOLS

REGISTRY = "storage/s3/corpora/s3-semiconductor-equipment-ar-v1/ready.json"
REMOTE_REGISTRY = "configs/s4/public_annual_filings.json"
ADDITIONAL_FILINGS = {"cninfo-000001-2024-ar-1222806505": "configs/s4/pingan_2024_public_filing.json"}
TREE_PLANNING_EXAMPLE = "examples/context_pipeline/最终示例输出/北方华创双问规划与取材验收样例.json"
CONFIGS = {"protocol": "protocols/revenue_quality_v2.json", "mapping": "configs/s4/financial_source_map.json",
    "dictionary": "configs/s2/metric_dictionary.json", "ranking": "configs/s3/ranking_v2.json",
    "keywords": "configs/s1/retrieval_terms.json", "runtime": "configs/unified_v2/runtime.json",
    "material_limits": "configs/unified_v2/material_limits.json"}

@lru_cache(maxsize=24)
def _checked_cache(root, serialized, file_versions):
    entry = json.loads(serialized)
    ResearchCorpus(root, dict(status="READY", corpus_snapshot_id="verified-public-cache",
                              documents=[entry]), retain_verified_pages=True)


def cached_filing(root, entry, *, rebuild=False):
    return verified_filing(root, entry, public_cache=True, rebuild=rebuild)


def verified_filing(root, entry, *, public_cache=False, rebuild=False):
    """Use the same content gate for local and cached filings. Listing never writes."""
    from finresearch.ingestion.pdf_pages import PDFPageIngestor
    if entry.get('status') != 'READY' and not (public_cache and entry.get('status') == 'REVIEWED_REMOTE'):
        return None
    root = root.resolve()
    base = (root / 'storage/public_filings').resolve() if public_cache else root
    snapshot, manifest = entry['snapshot'], entry['manifest']
    paths = [manifest['local_path'], snapshot['pages_path'], snapshot['snapshot_manifest_path']]
    pdf = (root / manifest['local_path']).resolve()
    if not base.is_relative_to(root) or not all((root / p).resolve().is_relative_to(base) for p in paths):
        return None
    if not pdf.is_file() or snapshot['document_id'] != manifest['document_id']:
        return None
    folder = (base / ('verified-index' if public_cache else 'storage/verified-index')).resolve()
    path = (folder / snapshot['snapshot_id']).resolve()
    if not folder.is_relative_to(base) or not path.is_relative_to(folder):
        return None
    rebuilt = dict(snapshot, pages_path=(path/'pages.jsonl').relative_to(root).as_posix(),
                   snapshot_manifest_path=(path/'snapshot.json').relative_to(root).as_posix())

    def check(candidate):
        ready = dict(entry, snapshot=candidate, status='READY')
        try:
            _checked_cache(root, json.dumps(ready, sort_keys=True), filing_versions(root, ready))
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            return None
        return ready

    if ready := check(snapshot) or check(rebuilt):
        return ready
    if not rebuild or path.exists():
        return None
    # Leave the registered files untouched. Never repair a changed original or
    # promote newly parsed text with a different digest to a reviewed source.
    try:
        if pdf.stat().st_size != manifest['size_bytes'] or file_sha256(pdf) != manifest['sha256']:
            return None
        result = PDFPageIngestor(root, folder, snapshot_prefix='s3').import_document(manifest)
        if result.snapshot_id != snapshot['snapshot_id'] or result.pages_sha256 != snapshot['pages_sha256']:
            return None
    except (OSError, ValueError, RuntimeError):
        return None
    return check(rebuilt)


class UnifiedInputs:
    """Trusted application descriptor; models cannot supply root or file paths."""
    def __init__(self, root: Path, *, context_profile=DEFAULT_CONTEXT_PROFILE, planning_ingress=None,
                 public_filing_policy=None, local_companies=None):
        if context_profile not in PROFILE_PROTOCOLS:
            raise ValueError('Unknown context input profile; protocol paths are application-owned')
        if planning_ingress is not None and (planning_ingress != QUESTION_TREE_V1
                or context_profile != REVIEWED_CONTEXT_PROFILE):
            raise ValueError('The requested planning format requires its reviewed context profile')
        self.root = io_path(root)
        self.context_profile = context_profile
        self.planning_ingress = planning_ingress
        self.config_paths = {**CONFIGS, 'protocol': PROFILE_PROTOCOLS[context_profile]}
        registry_path = REGISTRY
        if planning_ingress == QUESTION_TREE_V1 and not (self.root / REGISTRY).is_file():
            registry_path = REMOTE_REGISTRY
        registry_bytes = self.path(registry_path).read_bytes()
        self.registry = json.loads(registry_bytes)
        requested = set()
        if public_filing_policy is not None:
            from .public_filings import PublicFilingPolicy, reviewed_entry
            policy = PublicFilingPolicy.model_validate(public_filing_policy)
            requested.update(policy.local_document_ids or ())
        if local_companies or requested:
            self.registry['documents'] = [
                ready for entry in self.registry['documents']
                if (entry['manifest']['document_id'] in requested or
                    local_companies and entry['manifest']['ts_code'] in local_companies)
                and (ready := verified_filing(self.root, entry))]
            present = {d["manifest"]["document_id"] for d in self.registry["documents"]}
            if (self.root / REMOTE_REGISTRY).is_file():
                for entry in self.read(REMOTE_REGISTRY)["reviewed_remote"]:
                    doc = entry["manifest"]
                    if doc["document_id"] in present or not (doc["document_id"] in requested or
                            local_companies and doc["ts_code"] in local_companies):
                        continue
                    if ready := cached_filing(self.root, entry):
                        self.config_paths["remote_registry"] = REMOTE_REGISTRY
                        self.registry["documents"].append(ready)
        self.retain_verified_pages = local_companies is not None
        if self.retain_verified_pages:
            local_companies = frozenset(local_companies)
            if not local_companies or public_filing_policy is not None or planning_ingress != QUESTION_TREE_V1:
                raise ValueError("Scoped evidence requires an explicit local question-tree task")
            self.registry = {**self.registry, "documents": [
                item for item in self.registry["documents"]
                if item["manifest"]["ts_code"] in local_companies]}
        self.public_filing_policy = public_filing_policy
        self.public_filing_entries = {}
        extensions = []
        self.local_filing_ids = frozenset(entry["manifest"]["document_id"] for entry in self.registry["documents"])
        if public_filing_policy is not None:
            if planning_ingress != QUESTION_TREE_V1:
                raise ValueError("Public filings require the reviewed question-tree entry")
            entries = {entry["manifest"]["document_id"]: entry for entry in self.registry["documents"]}
            approved = set(policy.document_ids)
            if approved - entries.keys() - ADDITIONAL_FILINGS.keys():
                self.config_paths["remote_registry"] = REMOTE_REGISTRY
                for entry in self.read(REMOTE_REGISTRY)["reviewed_remote"]:
                    doc_id = entry["manifest"]["document_id"]
                    if doc_id in approved:
                        entries.setdefault(doc_id, entry)
            for doc_id in sorted(approved & ADDITIONAL_FILINGS.keys()):
                path = ADDITIONAL_FILINGS[doc_id]
                self.config_paths[doc_id] = path
                extension = self.read(path)
                issuer = extension["issuer"]
                if (extension["entry"]["manifest"]["document_id"] != doc_id or
                        extension["mapping"]["company_id"] != issuer["ts_code"] or
                        policy.discovery_issuers.get(issuer["ts_code"]) != issuer["org_id"]):
                    raise ValueError("New filing requires its reviewed issuer and official announcement search")
                entries.setdefault(doc_id, extension["entry"])
                extensions.append(extension)
            local = set(policy.local_document_ids) if policy.local_document_ids is not None else self.local_filing_ids
            if (len(approved) != len(policy.document_ids)
                    or policy.local_document_ids is not None and len(local) != len(policy.local_document_ids)
                    or not approved <= entries.keys() or not local <= self.local_filing_ids):
                raise ValueError("Public and local filing catalogs require unique registered document IDs")
            self.public_filing_policy = policy
            self.public_filing_entries = {doc_id: entries[doc_id] for doc_id in policy.document_ids}
            if not set(policy.discovery_issuers) <= {entry["manifest"]["ts_code"] for entry in self.public_filing_entries.values()}:
                raise ValueError("Announcement discovery must belong to a permitted filing issuer")
            for entry in self.public_filing_entries.values():
                reviewed_entry(entry)
            self.local_filing_ids = frozenset(local)
            self.registry = {**self.registry, "documents": [
                entry for entry in self.registry["documents"] if entry["manifest"]["document_id"] in local]}
        self.configs = {key: self.read(path) for key, path in self.config_paths.items()}
        self.protocol = self.configs["protocol"]
        self.additional_companies = tuple(ext["issuer"]["ts_code"] for ext in extensions)
        self.registered_companies = (*self.protocol["companies"], *self.additional_companies)
        for extension in extensions:
            issuer = extension["issuer"]
            self.configs["ranking"]["aliases"][issuer["ts_code"]] = issuer["aliases"]
            self.configs["mapping"]["documents"].append(extension["mapping"])
            revenue = next(d for d in self.configs["dictionary"]["definitions"] if d["metric_id"] == "revenue")
            revenue["allowed_raw_units"]["CNY_MILLION_YUAN"] = "1000000"
        if context_profile == REVIEWED_CONTEXT_PROFILE and (
                self.protocol.get('context_profile') != context_profile
                or self.protocol.get('version') != '2.1.0'
                or self.protocol.get('context_requirement_policy') != 'REVIEWED_PARENT_TEMPLATES_1'):
            raise ValueError('Reviewed context input profile requires its explicit protocol policy')
        from finresearch.contracts.materials_v2 import MaterialLimits
        self.material_limits = MaterialLimits.model_validate(self.configs["material_limits"])
        if self.registry["status"] != "READY" or self.configs["mapping"]["review_status"] != "SOURCE_TEXT_AND_VISUAL_CHECKED":
            raise ValueError("来源登记或财务映射未验收")
        # The registered original/page digests bind scoped evidence versions.
        # The corpus reader verifies those bytes before retaining frozen pages.
        self.lock = {registry_path: hashlib.sha256(registry_bytes).hexdigest()}
        paths = [*self.config_paths.values(), "environment/requirements.lock.txt"]
        # The full prompt example is optional in source-only distributions.
        if planning_ingress == QUESTION_TREE_V1 and (self.root / TREE_PLANNING_EXAMPLE).is_file():
            paths.append(TREE_PLANNING_EXAMPLE)
        if not self.retain_verified_pages:
            for entry in self.registry["documents"]:
                paths.extend([entry["manifest"]["local_path"], entry["snapshot"]["pages_path"], entry["snapshot"]["snapshot_manifest_path"]])
        paths.extend(p.relative_to(self.root).as_posix() for p in (self.root / "src").rglob("*.py") if "__pycache__" not in p.parts)
        scope = input_check_scope()
        pinned = scope.digests if scope and scope.root == self.root else {}
        for path in sorted(set(paths)):
            self.lock[path] = pinned.get(path) or file_sha256(self.path(path))
        self.snapshot_id = self.registry["corpus_snapshot_id"]
        self.snapshot_sha256 = self.lock[registry_path]
        self.protocol_sha256 = self.lock[self.config_paths["protocol"]]
        self.capabilities = tuple(self.protocol["tools"])
        self.mapping_sha256 = self.lock[CONFIGS["mapping"]]
        if extensions:
            self.mapping_sha256 = stable_sha256({"base": self.mapping_sha256, "reviewed_filings": {
                doc_id: self.lock[path] for doc_id, path in ADDITIONAL_FILINGS.items() if doc_id in self.config_paths}})
        self.capabilities_sha256 = stable_sha256({"protocol": self.protocol_sha256, "mapping": self.mapping_sha256,
            "dictionary": self.lock[CONFIGS["dictionary"]], "ranking": self.lock[CONFIGS["ranking"]], "tools": self.capabilities})
        self.coverage = tuple(CoverageItem(requirement_id="source-" + company.replace(".", "-"),
            state="ACQUIRED_NOT_DELIVERED" if any(e["manifest"]["ts_code"] == company for e in self.registry["documents"]) else "MISSING",
            reason="READY登记存在；规划阶段只读取元数据，原文/表头/数值由U2b再次核验"
            if company not in self.additional_companies else "该发行人的正式年报需要按任务授权核验") for company in self.registered_companies)

    def path(self, relative):
        path = (self.root / relative).resolve()
        if not path.is_relative_to(self.root) or not path.is_file():
            raise ValueError("锁定文件不存在或路径超出项目")
        return path

    def read(self, relative):
        return json.loads(self.path(relative).read_text(encoding="utf-8"))

    def validate(self):
        validate_input_lock(self.root, self.lock)

    def planning_catalog(self, scope):
        """Describe eligible locked sources without opening PDFs or reading amounts."""
        if self.planning_ingress != QUESTION_TREE_V1:
            raise ValueError("Planning catalog requires the question-tree planning format")
        return self._catalog(scope, self.registry["documents"])

    def public_filing_catalog(self, scope):
        return self._catalog(scope, self.public_filing_entries.values())

    def _catalog(self, scope, entries):
        scope = FinancialScope.model_validate(scope)
        documents = {}
        for entry in entries:
            manifest, snapshot = entry["manifest"], entry["snapshot"]
            year = int(manifest["reporting_period"])
            if (entry["status"] not in ("READY", "REVIEWED_REMOTE") or manifest["document_type"] != "ANNUAL_REPORT_FULL"
                    or manifest["ts_code"] not in scope.companies or year not in scope.fiscal_years
                    or not manifest["published_on"] or calendar_date(manifest["published_on"]) > scope.as_of):
                continue
            document = CatalogDocument(document_id=manifest["document_id"], company_id=manifest["ts_code"],
                title=manifest["title"], document_type=manifest["document_type"], reporting_year=year,
                published_on=manifest["published_on"], document_sha256=manifest["sha256"],
                page_snapshot_id=snapshot["snapshot_id"], pages_sha256=snapshot["pages_sha256"])
            if document.document_id in documents or document.document_id != snapshot["document_id"]:
                raise ValueError("Planning catalog has inconsistent registered document identity")
            documents[document.document_id] = document
        mapping_digest = self.mapping_sha256
        locations = {}
        for mapped in self.configs["mapping"]["documents"]:
            document = documents.get(mapped["document_id"])
            if document is None:
                continue
            if (mapped["company_id"], mapped["reporting_year"]) != (document.company_id, document.reporting_year):
                raise ValueError("Planning catalog metric mapping does not match the registered disclosure")
            for row in mapped["rows"]:
                table = next((heading for heading in row["header_excerpts"] if heading.startswith("合并")), None)
                if table is None:
                    raise ValueError("Mapped metric location has no reviewed consolidated statement header")
                for column in (0, 1):
                    year = document.reporting_year - column
                    if year not in scope.fiscal_years:
                        continue
                    binding = dict(document_id=document.document_id, company_id=document.company_id,
                        reporting_year=document.reporting_year, fiscal_year=year, metric_id=row["metric_id"],
                        statement_scope="CONSOLIDATED", unit="CNY_YUAN", table=table, pdf_page=row["pdf_page"],
                        header_page=row["header_page"], header_excerpts=row["header_excerpts"],
                        row_prefix=row["row_prefix"], row_line_count=row["row_line_count"], column_index=column)
                    if "raw_unit" in row:
                        binding["raw_unit"] = row["raw_unit"]
                    locator_id = "metric." + stable_sha256({"location": binding, "mapping": mapping_digest,
                        "document": document.document_sha256, "pages": document.pages_sha256})
                    if locator_id in locations:
                        raise ValueError("Planning catalog has a duplicate registered metric location")
                    locations[locator_id] = MappedMetricLocation(locator_id=locator_id, **binding)
        return PlanningCatalog(scope=scope, corpus_snapshot_id=self.snapshot_id, registry_sha256=self.snapshot_sha256,
            company_aliases={code: self.configs["ranking"]["aliases"].get(code, ()) for code in scope.companies}
                           if len(scope.companies) > 1 else {},
            mapping_sha256=mapping_digest, protocol_sha256=self.protocol_sha256,
            documents=tuple(documents[key] for key in sorted(documents)),
            metric_locations=tuple(locations[key] for key in sorted(locations)),
            calculation_slots=dict(sorted(self.protocol["calculation_slots_per_company"].items())),
            capabilities=tuple(sorted(self.capabilities)))


class UnifiedSources:
    """Actual source assembly is U2b only, after the plan freezes."""
    def __init__(self, inputs: UnifiedInputs):
        inputs.validate()
        self.inputs = inputs
        self.dictionary = inputs.configs["dictionary"]
        self._public_filings = {}
        self.statement_records = {}
        self._load_corpus(inputs.registry)
        self.acceptance = {"workflow": "UNIFIED_V2", "mode": "OFFLINE_SOURCE_ACCEPTANCE", "source_lock_sha256": stable_sha256(inputs.lock),
            "checks": {"pdf_hashes": True, "page_snapshot_hashes": True, "canonical_content_excerpts": True,
                       "disclosure_manifest_identity": True, "reviewed_mapping_declared": True, "financial_rows_checked_per_read": True},
            "document_count": len(self.corpus.documents), "page_count": len(self.corpus.pages),
            "semantic_certification": False, "old_g3_modified": False}
        self.acceptance_sha256 = stable_sha256(self.acceptance)
        self.requirement_sources = self
        if inputs.public_filing_policy is not None:
            base = copy(self)
            base.statement_records = {}
            base.requirement_sources = base
            self.requirement_sources = base

    def _load_corpus(self, registry):
        inputs = self.inputs
        corpus = ResearchCorpus(inputs.root, registry, retain_verified_pages=inputs.retain_verified_pages)
        self._retriever = None
        mapping = inputs.configs["mapping"]
        if inputs.public_filing_policy is not None:
            mapping = {**mapping, "documents": [item for item in mapping["documents"]
                                                if item["document_id"] in corpus.documents]}
        self.corpus, self.mapping = corpus, mapping
        self.by_page = {(page.document_id, page.pdf_page): page for page in corpus.pages.values()}

    @property
    def retriever(self):
        if self._retriever is None:
            ranking = self.inputs.configs["ranking"]
            self._retriever = MultiDocumentRetriever(self.corpus, chunk_pages(self.corpus, ranking),
                                                      ranking, self.inputs.configs["keywords"])
        return self._retriever

    def mount_public_filing(self, entry):
        doc_id = entry["manifest"]["document_id"]
        old = self._public_filings.get(doc_id)
        if old == entry:
            return
        if (old is not None or doc_id in self.inputs.local_filing_ids
                or doc_id not in self.inputs.public_filing_entries):
            raise ValueError("Public filing mount is outside the task's approved missing sources")
        supplemental = {**self._public_filings, doc_id: entry}
        registry = self.inputs.registry
        self._load_corpus({**registry, "documents": [*registry["documents"], *supplemental.values()]})
        self._public_filings = supplemental

    def material_catalog(self, scope):
        return self.inputs._catalog(scope, self.corpus.registry["documents"])

    def validate_session(self, session):
        session._check_inputs()
        return self._session_identity(session)

    def validate_published_session(self, session):
        """Read-only source identity, never a terminal execution permission."""
        from finresearch.storage.session_store import UnsafeResume
        task = session.store.task()
        if (task['status'] not in {'COMPLETED', 'PARTIAL'}
                or session.store.stages()['publication'] != 'PUBLISHED'):
            raise UnsafeResume('Published source review requires the original finalized offline q1 task')
        session.store.check_cancelled()
        return self.validate_stored_session(session)

    def validate_stored_session(self, session):
        """Frozen-input review including cancelled/draft tasks; no execution."""
        from finresearch.storage.session_store import UnsafeResume
        manifest = session.store.task()['manifest']
        if (session.runtime.live_enabled or session.codec.revision != 'unified_quality_1'
                or manifest['execution_contract_revision'] != session.codec.revision
                or manifest['runtime_sha256'] != stable_sha256(session.runtime.model_dump(mode='json'))
                or session.source_root != self.inputs.root or manifest['input_lock'] != self.inputs.lock):
            raise UnsafeResume('Stored source review requires the original offline q1 identity')
        validate_input_lock(session.source_root, manifest['input_lock'])
        return self._session_identity(session) if manifest['spec'] is not None else None

    def _session_identity(self, session):
        if session.source_root != self.inputs.root or session.store.task()["manifest"]["input_lock"] != self.inputs.lock:
            raise ValueError("来源装配与任务锁不一致")
        from finresearch.contracts.research_v2 import TaskSpecV2
        spec = session.codec.spec.model_validate(session.store.task()["manifest"]["spec"])
        if (spec.protocol_sha256, spec.source_snapshot_id, spec.source_snapshot_sha256, spec.capabilities_sha256) != (
                self.inputs.protocol_sha256, self.inputs.snapshot_id, self.inputs.snapshot_sha256, self.inputs.capabilities_sha256):
            raise ValueError("来源/协议/能力身份与任务不一致")
        return spec
