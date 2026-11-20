"""U2b canonical source and registered-calculation adapters.

Reuse financial extraction/calculation implementations. New dates are Timestamp;
the .date() conversion is confined to the explicit v1 adapter below.
"""
from __future__ import annotations
from typing import TYPE_CHECKING
if TYPE_CHECKING:
    from finresearch.workflow.orchestration.unified_inputs import UnifiedSources

from finresearch.contracts.metrics import MetricObservation, CalculationResult, stable_sha256
from finresearch.contracts.research_v2 import (SourceExcerpt, SourceLocator, ObservationV2, ObservationRecord,
    CalculationV2, CalculationRecord, VersionRef)
from finresearch.finance.research_tables import extract_annual_observations, page_evidence
from finresearch.finance.calculations import (calculate_growth, calculate_flow_ratio, calculate_stock_to_flow, calculate_growth_gap)
from finresearch.storage.research_store_v2 import references, ResearchStoreV2
from finresearch.contracts.research_v2 import TaskSpecV2


def excerpt(sources, spec, document_id, page_number, start=1, end=None):
    """Read exact full lines, preserving table headers, qualifiers and negatives."""
    record = sources.corpus.documents.get(document_id)
    page = sources.by_page.get((document_id, page_number))
    if record is None or page is None or record.ts_code not in spec.scope.companies or record.published_on is None:
        raise ValueError("原文文档/页/公司未登记")
    if record.published_on > spec.scope.as_of.date() or int(record.reporting_period) not in spec.scope.fiscal_years:
        raise ValueError("原文披露日期/财年超出任务")
    lines = page.normalized_text.splitlines()
    end = len(lines) if end is None else end
    if not 1 <= start <= end <= len(lines):
        raise ValueError("原文行窗口越界")
    locator = SourceLocator(snapshot_id=sources.corpus.snapshot_id, document_id=document_id, document_sha256=record.sha256,
        document_published_on=record.published_on, pdf_page=page_number, line_start=start, line_end=end,
        text="\n".join(lines[start - 1:end]))
    payload = SourceExcerpt(company_id=record.ts_code, fiscal_year=int(record.reporting_period),
        attribution="COMPANY_DISCLOSURE", locators=(locator,))
    # Full-page retrieval and financial extraction share the same evidence ID.
    identifier = page_evidence(page).evidence_id if start == 1 and end == len(lines) else "excerpt-" + stable_sha256(payload.model_dump(mode="json"))[:32]
    return {"record_id": identifier, "payload": payload.model_dump(mode="json")}


def verify_excerpt(sources, spec, payload):
    payload = SourceExcerpt.model_validate(payload)
    for loc in payload.locators:
        expected = SourceExcerpt.model_validate(excerpt(sources, spec, loc.document_id, loc.pdf_page, loc.line_start, loc.line_end)["payload"])
        if expected.company_id != payload.company_id or expected.fiscal_year != payload.fiscal_year or expected.locators[0] != loc:
            raise ValueError("原文文本/哈希/公司/披露日/定位与锁定来源不一致")
    return payload


def metric_records(sources, spec, company, metric):
    """Extract just the reviewed row; unrelated broken rows do not suppress it."""
    documents = [d | {"rows": [r for r in d["rows"] if r["metric_id"] == metric]} for d in sources.mapping["documents"] if d["company_id"] == company]
    documents = [d for d in documents if d["rows"]]
    if not documents:
        return [], [], "UNAVAILABLE"
    mapping = sources.mapping | {"documents": documents}
    # Explicit legacy adapter: existing S2 functions keep datetime.date contracts.
    observations, evidence, _ = extract_annual_observations(sources.corpus, mapping, sources.dictionary, spec.scope.as_of.date())
    if not observations:
        return [], [], "UNAVAILABLE"
    sources_out = [excerpt(sources, spec, e.document_id, e.pdf_page) for e in evidence]
    values = []
    for observation in observations:
        refs = tuple(VersionRef(record_id=r.evidence_id, version=1, kind="EVIDENCE") for r in observation.evidence_refs)
        payload = ObservationRecord(observation=ObservationV2.model_validate(observation.model_dump(mode="json")), dependencies=refs)
        values.append({"record_id": observation.observation_id, "payload": payload.model_dump(mode="json")})
    return sources_out, values, "FOUND"


def legacy_observation(value: ObservationV2):
    data = value.model_dump(mode="json")
    for key in ("period_start", "period_end", "observed_at", "document_published_on"):
        actual = getattr(value, key)
        if actual is not None:
            data[key] = actual.date()
    return MetricObservation.model_validate(data)


def calculation_record(slot, inputs):
    """Run original formula against current registered dependencies, no new math."""
    arguments = [legacy_observation(r.payload.observation) if r.payload.kind == "OBSERVATION" else
                 CalculationResult.model_validate(r.payload.calculation.model_dump(mode="json")) for r in inputs]
    function = calculate_growth if slot in {"revenue_growth", "operating_cash_flow_net_growth", "accounts_receivable_growth"} else (
        calculate_flow_ratio if slot.startswith("ocf_revenue_ratio") else calculate_stock_to_flow if slot.startswith("ar_revenue_ratio") else calculate_growth_gap)
    value = function(*arguments)
    payload = CalculationRecord(calculation=CalculationV2.model_validate(value.model_dump(mode="json")), slot=slot,
                                dependencies=tuple(r.ref for r in inputs))
    return {"record_id": value.calculation_id, "payload": payload.model_dump(mode="json")}


def verify_numeric(sources, spec, item, store):
    """Independently bind cached numeric records to locked rows/current dependencies."""
    kind = item["payload"]["kind"]
    if kind == "OBSERVATION":
        value = ObservationRecord.model_validate(item["payload"])
        obs = value.observation
        _, canonical, _ = metric_records(sources, spec, obs.company_id, obs.metric_id)
        expected = next((x for x in canonical if x["record_id"] == item["record_id"]), None)
        if expected is None or expected["payload"] != value.model_dump(mode="json"):
            raise ValueError("观察数值/单位/期间/范围与登记表行不一致")
        if obs.currency != "CNY" or obs.standard_value is None or obs.standard_unit != "CNY_YUAN" or obs.review_status != "SOURCE_CHECKED":
            raise ValueError("财务观察未通过来源和单位核验")
        return value
    value = CalculationRecord.model_validate(item["payload"])
    dependencies = [store.current(r.record_id) for r in value.dependencies]
    if any(x.ref != ref or x.lifecycle != "CURRENT" for x, ref in zip(dependencies, value.dependencies)):
        raise ValueError("计算依赖已失效")
    if calculation_record(value.slot, dependencies) != item:
        raise ValueError("计算不等于登记算法对实际依赖的结果")
    return value


def verify_material_group(sources: UnifiedSources, spec: TaskSpecV2, items: list[dict],
                          store: ResearchStoreV2) -> tuple[dict, ...]:
    """Verify an entire read group without business writes.

    Locked sources/formulas and shared U1 graph/version rules are unchanged.
    Dependencies inside this group are checked in topological order; the
    tentative view is never returned as accepted task records.
    """
    items = list(items)
    view = store.preview_verified_inputs(items, expected_revision=store.revision)

    class ReadOnlyView:
        def current(self, record_id):
            if record_id not in view:
                raise ValueError("工具结果组缺少依赖")
            return view[record_id]

    pending = {item["record_id"]: item for item in items}
    checked = []
    while pending:
        ready = [item for item in pending.values() if not any(
            ref.record_id in pending for ref in references(item["payload"]))]
        if not ready:
            raise ValueError("工具结果组依赖循环")
        for item in ready:
            payload = (verify_excerpt(sources, spec, item["payload"]) if item["payload"]["kind"] == "EVIDENCE"
                       else verify_numeric(sources, spec, item, ReadOnlyView()))
            checked.append({"record_id": item["record_id"], "payload": payload.model_dump(mode="json")})
            pending.pop(item["record_id"])
    return tuple(checked)
