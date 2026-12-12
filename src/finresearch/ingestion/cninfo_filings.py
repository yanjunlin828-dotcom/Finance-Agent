"""CNINFO annual report discovery, bounded to a reviewed issuer and cutoff."""
from __future__ import annotations

import json
import re
from datetime import date, datetime, timedelta, timezone
from hashlib import sha256

import requests

SEARCH_URL = "https://www.cninfo.com.cn/new/hisAnnouncement/query"
CN_TIME = timezone(timedelta(hours=8))


def search_parameters(ts_code: str, org_id: str, year: int, as_of: date) -> dict:
    if not re.fullmatch(r"\d{6}\.(?:SH|SZ|BJ)", ts_code) or not re.fullmatch(r"[a-zA-Z0-9]{1,32}", org_id):
        raise ValueError("Invalid registered issuer identity")
    if as_of <= date(year, 12, 31):
        raise ValueError("Annual reporting period has not ended at the requested cutoff")
    return {"stock": f"{ts_code[:6]},{org_id}", "column": "szse", "tabName": "fulltext",
            "searchkey": f"{year}年年度报告", "seDate": f"{year + 1}-01-01~{as_of.isoformat()}",
            "pageNum": 1, "pageSize": 30, "isHLtitle": "false"}


def fetch_search(params: dict) -> bytes:
    with requests.Session() as client:
        client.trust_env = False
        with client.post(SEARCH_URL, data=params, allow_redirects=False, timeout=(8, 15),
                         stream=True) as response:
            if response.status_code != 200:
                raise OSError(f"CNINFO announcement search returned HTTP {response.status_code}")
            body = bytearray()
            for chunk in response.iter_content(64 * 1024):
                if len(body) + len(chunk) > 2 * 1024 * 1024:
                    raise ValueError("CNINFO announcement page exceeds the response limit")
                body.extend(chunk)
            return bytes(body)


def select_annual_filing(raw: bytes, ts_code: str, org_id: str, year: int, as_of: date) -> dict:
    """Retain query identity and exact bytes. Ambiguous versions require review."""
    params = search_parameters(ts_code, org_id, year, as_of)
    page = json.loads(raw)
    rows = page.get("announcements") or []
    if (not isinstance(rows, list) or page.get("hasMore") is not False
            or type(page.get("totalAnnouncement")) is not int or len(rows) != page["totalAnnouncement"]):
        raise ValueError("CNINFO result set is incomplete")
    matches = {}
    amendments = []
    for row in rows:
        if row["secCode"] != ts_code[:6] or row["orgId"] != org_id:
            continue
        published = datetime.fromtimestamp(row["announcementTime"] / 1000, CN_TIME).date()
        if not date(year, 12, 31) < published <= as_of:
            continue
        title = row["announcementTitle"].strip()
        if str(year) not in title or "年度报告" not in title or "摘要" in title:
            continue
        if any(tag in title for tag in ("修订", "更正", "更新", "补充", "取消", "撤回")):
            amendments.append(row["announcementId"])
            continue
        issuer_name = row.get("secName", "")
        full_titles = {f"{year}年年度报告", f"{year}年年度报告全文"}
        if title not in full_titles and not any(title == f"{issuer_name}：{t}" for t in full_titles):
            continue
        aid = str(row["announcementId"])
        if (not re.fullmatch(r"\d+", aid) or row["adjunctType"] != "PDF"
                or not re.fullmatch(rf"finalpage/\d{{4}}-\d{{2}}-\d{{2}}/{aid}\.PDF", row["adjunctUrl"])):
            raise ValueError("CNINFO announcement metadata has inconsistent PDF identity")
        candidate = {"ts_code": ts_code, "org_id": org_id, "reporting_year": year,
                     "announcement_id": aid, "title": title, "published_on": published.isoformat(),
                     "source_url": "https://static.cninfo.com.cn/" + row["adjunctUrl"]}
        if aid in matches and matches[aid] != candidate:
            raise ValueError("CNINFO returned conflicting metadata for one announcement")
        matches[aid] = candidate
    status = ("VERSION_REVIEW_REQUIRED" if amendments or len(matches) > 1 else
              "FOUND" if matches else "NO_MATCH")
    return {"status": status, "query_url": SEARCH_URL, "parameters": params,
            "response_sha256": sha256(raw).hexdigest(), "response": raw.decode("utf-8"),
            "candidates": list(matches.values()), "amendments": amendments,
            "selected": next(iter(matches.values())) if status == "FOUND" else None}

