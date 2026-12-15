"""Period-specific consolidated annual revenue from Eastmoney's public income statement."""
from __future__ import annotations

from datetime import date
from decimal import Decimal
from hashlib import sha256
import json
import re

import requests

from finresearch.contracts.metrics import stable_sha256

ENDPOINT = "https://emweb.securities.eastmoney.com/PC_HSF10/NewFinanceAnalysis/lrbAjaxNew"
COMPANY_TYPES = {"002371.SZ": ("4", "通用"), "688072.SH": ("4", "通用"),
                 "688082.SH": ("4", "通用"), "000001.SZ": ("3", "银行")}


def parameters(company, year):
    code, market = company.split(".")
    return {"companyType": COMPANY_TYPES[company][0], "reportDateType": "0", "reportType": "1",
            "dates": date(year, 12, 31).isoformat(), "code": market + code}


def fetch_statement(params):
    with requests.Session() as client:
        client.trust_env = False
        with client.get(ENDPOINT, params=params, stream=True, allow_redirects=False,
                        timeout=(8, 15)) as response:
            if response.status_code != 200:
                raise OSError(f"Eastmoney income statement returned HTTP {response.status_code}")
            body = bytearray()
            for chunk in response.iter_content(64 * 1024):
                if len(body) + len(chunk) > 1024 * 1024:
                    raise ValueError("Annual statement exceeds response limit")
                body.extend(chunk)
            return bytes(body)


def _day(value):
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}( 00:00:00)?", value):
        raise ValueError("Expected explicit statement version date")
    return date.fromisoformat(value[:10])


class EmptyStatement(ValueError):
    """A successful query with no matching filing."""


class IncomparableStatement(ValueError):
    """The issuer matches but the period, scope or currency does not."""


def verify_annual_revenue(raw, company, year, as_of):
    params = parameters(company, year)
    response = json.loads(raw, parse_float=Decimal)
    if not isinstance(response, dict):
        raise ValueError("Expected an income statement response object")
    rows = response.get("data")
    if rows == [] and response.get('count', 0) == 0 and response.get('success', True) is True:
        raise EmptyStatement("Expected one period-filtered income statement")
    if (not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict)
            or any(response[k] != 1 for k in ("pages", "count") if k in response)):
        raise ValueError("Expected one period-filtered income statement")
    row = rows[0]
    period = date(year, 12, 31)
    mismatch = "Income statement issuer, period, scope or currency disagrees"
    report_date = _day(row.get("REPORT_DATE"))
    if (row.get("SECUCODE"), row.get("SECURITY_CODE")) != (company, company[:6]):
        raise ValueError(mismatch)
    if (row.get("ORG_TYPE"), row.get("REPORT_TYPE"), row.get("REPORT_DATE_NAME"),
        row.get("CURRENCY"), report_date) != (COMPANY_TYPES[company][1], "年报", f"{year}年报", "CNY", period):
        raise IncomparableStatement(mismatch)
    notice, version = _day(row.get("NOTICE_DATE")), _day(row.get("UPDATE_DATE"))
    if not period < notice <= version <= as_of:
        raise ValueError("Income statement version unavailable at the requested cutoff")
    value = row.get("OPERATE_INCOME")
    if isinstance(value, bool) or not isinstance(value, (int, Decimal)) or not Decimal(value).is_finite():
        raise ValueError("Revenue field needs a finite reported amount")
    amount = format(Decimal(value), "f")
    return {"provider": "EASTMONEY", "endpoint": ENDPOINT, "parameters": params,
            "response_sha256": sha256(raw).hexdigest(), "json_pointer": "/data/0/OPERATE_INCOME",
            "company_id": company, "fiscal_year": year, "metric_id": "revenue",
            "statement_scope": "CONSOLIDATED", "period_start": date(year, 1, 1).isoformat(),
            "period_end": period.isoformat(), "notice_date": notice.isoformat(),
            "version_date": version.isoformat(), "value": amount, "unit": "CNY_YUAN"}


def material_records(proof, definition):
    """Bind an observation to the API field, without assigning synthetic PDF coordinates."""
    from finresearch.contracts.research_v2 import SourceExcerpt, ObservationRecord, ObservationV2
    if (definition.metric_id, definition.metric_kind, definition.canonical_unit, definition.statement_scope,
        definition.currency) != ("revenue", "FLOW", "CNY_YUAN", "CONSOLIDATED", "CNY"):
        raise ValueError("Structured field disagrees with the frozen financial dictionary")
    digest = stable_sha256(proof)
    doc_id = "eastmoney-income-" + digest[:32]
    evidence_id = "api-evidence-" + digest[:32]
    obs_id = "api-observation-" + digest[:32]
    ref = {"record_id": evidence_id, "version": 1, "kind": "EVIDENCE"}
    evidence = SourceExcerpt(company_id=proof["company_id"], fiscal_year=proof["fiscal_year"],
                             attribution="PROGRAM_EXTRACTED", locators=(), statement=proof)
    obs = ObservationV2(metric_id="revenue", company_id=proof["company_id"], fiscal_year=proof["fiscal_year"],
        period_kind="FLOW", period_start=proof["period_start"], period_end=proof["period_end"],
        observed_at=None, raw_value_text=proof["value"], raw_value=proof["value"], raw_unit="CNY_YUAN",
        currency="CNY", statement_scope="CONSOLIDATED", measurement_basis=definition.measurement_basis,
        value_status="OBSERVED", document_id=doc_id, document_sha256=proof["response_sha256"],
        document_published_on=proof["version_date"], evidence_refs=[{"evidence_id": evidence_id,
            "json_pointer": proof["json_pointer"], "source_label": "合并利润表营业收入"}],
        extraction_method="STRUCTURED_API", review_status="SOURCE_CHECKED", review_note="按冻结的请求与响应行重验",
        observation_version=1, supersedes_observation_id=None, observation_id=obs_id,
        standard_value=proof["value"], standard_unit="CNY_YUAN", content_sha256=digest)
    record = ObservationRecord(observation=obs, dependencies=(ref,))
    return [{"record_id": evidence_id, "payload": evidence.model_dump(mode="json")},
            {"record_id": obs_id, "payload": record.model_dump(mode="json")}]

