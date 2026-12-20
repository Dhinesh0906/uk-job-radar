"""Official lists of employers that can sponsor (or have sponsored) work visas outside the UK, like the GOV.UK
sponsor register:

  NL  IND public register of recognised sponsors (regular labour and highly skilled migrants)
  IE  DETE "employment permits issued to companies" (this year, else last year)
  CA  ESDC positive LMIA employers, tech occupations (NOC 2121x-2123x, 2222x), last four quarters

Every employer becomes a company (country in ``sponsor_country``) so discovery finds its job board, and jobs in that
country at a listed employer count as "licensed sponsor". Most other target countries have no sponsor licence at
all (any employer can hire), and Australia / New Zealand publish no downloadable list.
"""
from __future__ import annotations

import io
import re
from datetime import date
from typing import Any

import httpx
from bs4 import BeautifulSoup

from backend.db import db_session, get_meta, normalize_company_name, set_meta, utcnow_iso

_HEADERS = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 Chrome/131 Safari/537.36"}
_LEGAL = re.compile(r"[\s,]+(?:b\.?\s?v\.?|n\.?\s?v\.?|v\.?o\.?f\.?|c\.?v\.?|limited|ltd\.?|dac|plc|unlimited company|uc|"
                    r"inc\.?|incorporated|corp\.?|corporation|ulc|l\.?l\.?c\.?|llp|lp|gmbh|s\.?a\.?|co\.?)$", re.I)
_CA_TECH_NOC = ("2121", "2122", "2123", "2222")
CA_DATASET = "https://open.canada.ca/data/api/action/package_show?id=90fed587-1364-4f33-a9ee-208181dc0b97"


def clean_name(name: str) -> str:
    name = re.sub(r"\s+", " ", (name or "").replace('"', "")).strip()
    for _ in range(3):  # "Acme Holdings B.V." / "Acme Ireland Limited, DAC"
        stripped = _LEGAL.sub("", name).strip(" ,.")
        if stripped == name:
            break
        name = stripped
    return name


def norm(name: str) -> str:
    return normalize_company_name(clean_name(name))


def fetch_nl(client: httpx.Client) -> list[dict[str, Any]]:
    r = client.get("https://ind.nl/en/public-register-recognised-sponsors/public-register-work", timeout=60)
    r.raise_for_status()
    soup = BeautifulSoup(r.text, "lxml")
    out = []
    for tr in soup.select("tbody tr"):
        th, td = tr.find("th"), tr.find("td")
        if th:
            out.append({"name": th.get_text(" ", strip=True), "id": f"NL-KVK-{td.get_text(strip=True) if td else ''}",
                        "city": "", "note": "IND recognised sponsor"})
    return out


def fetch_ie(client: httpx.Client) -> list[dict[str, Any]]:
    import openpyxl

    for year in (date.today().year, date.today().year - 1):
        r = client.get(f"https://enterprise.gov.ie/en/publications/publication-files/employment-permits-issued-to-companies-{year}.xlsx",
                       timeout=90)
        if r.status_code != 200 or not r.content.startswith(b"PK"):
            continue
        ws = openpyxl.load_workbook(io.BytesIO(r.content), read_only=True).active
        out = []
        for row in ws.iter_rows(min_row=2, values_only=True):
            if row and row[0] and str(row[0]).strip().lower() not in ("employer name", "total", "grand total"):
                total = row[-1] if isinstance(row[-1], (int, float)) else 0
                out.append({"name": str(row[0]).strip(), "id": "", "city": "",
                            "note": f"Irish employment permits {year}: {int(total or 0)}"})
        return out
    return []


def fetch_ca(client: httpx.Client, quarters: int = 4) -> list[dict[str, Any]]:
    import openpyxl

    resources = client.get(CA_DATASET, timeout=60).json()["result"]["resources"]
    files = [x["url"] for x in resources if re.search(r"_pos_en\.xlsx$|positive.*_en\.(?:xlsx|csv)$", x["url"])]
    seen: dict[str, dict[str, Any]] = {}
    for url in files[-quarters:]:
        r = client.get(url, timeout=120)
        if r.status_code != 200 or not url.endswith(".xlsx"):
            continue
        rows = openpyxl.load_workbook(io.BytesIO(r.content), read_only=True).active.iter_rows(values_only=True)
        header = None
        for row in rows:
            cells = [str(c).strip() if c is not None else "" for c in row]
            if header is None:
                if "Employer" in cells and "Occupation" in cells:
                    header = {name: i for i, name in enumerate(cells)}
                continue
            occupation = cells[header["Occupation"]] if len(cells) > header["Occupation"] else ""
            employer = cells[header["Employer"]] if len(cells) > header["Employer"] else ""
            if not employer or not occupation.startswith(_CA_TECH_NOC):
                continue
            address = cells[header.get("Address", -1)] if header.get("Address") is not None else ""
            entry = seen.setdefault(norm(employer), {"name": employer, "id": "", "city": address.split(",")[0],
                                                     "note": "Canada LMIA (tech): "})
            role = occupation.split("-", 1)[-1][:40]
            if role not in entry["note"]:
                entry["note"] = (entry["note"] + role + "; ")[:200]
    return list(seen.values())


def import_all(force: bool = False) -> dict[str, Any]:
    """Download the lists (weekly at most unless forced) and merge them into companies."""
    with db_session() as conn:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(companies)")}
        if "sponsor_country" not in cols:
            conn.execute("ALTER TABLE companies ADD COLUMN sponsor_country TEXT NOT NULL DEFAULT ''")
        last = get_meta(conn, "intl_sponsors_at")
    if not force and last and (date.today() - date.fromisoformat(last[:10])).days < 7:
        return {"skipped": f"imported {last[:10]}"}
    stats: dict[str, Any] = {}
    with httpx.Client(headers=_HEADERS, follow_redirects=True) as client:
        for code, fetch in (("NL", fetch_nl), ("IE", fetch_ie), ("CA", fetch_ca)):
            try:
                rows = fetch(client)
            except Exception as exc:
                stats[code] = {"error": f"{type(exc).__name__}: {exc}"[:200]}
                continue
            stats[code] = _merge(code, rows)
    with db_session() as conn:
        set_meta(conn, "intl_sponsors_at", utcnow_iso())
        set_meta(conn, "intl_sponsors_stats", str(stats))
    return stats


def _merge(code: str, rows: list[dict[str, Any]]) -> dict[str, int]:
    added = matched = 0
    now = utcnow_iso()
    with db_session() as conn:
        by_norm = {r[1]: (r[0], r[2]) for r in conn.execute("SELECT id, name_norm, sponsor_country FROM companies")}
        for row in rows:
            n = norm(row["name"])
            if not n or len(n) < 2:
                continue
            if n in by_norm:
                cid, countries = by_norm[n]
                if code not in (countries or "").split(","):
                    countries = ",".join(x for x in ((countries or "").split(",") + [code]) if x)
                    conn.execute("UPDATE companies SET sponsor_country = ? WHERE id = ?", (countries, cid))
                    by_norm[n] = (cid, countries)
                matched += 1
                continue
            # company_number is set (unique per register), so these queue behind job-board employers in discovery.
            number = row["id"] or f"{code}-REG-{n.replace(' ', '_')[:80]}"
            cur = conn.execute(
                """INSERT OR IGNORE INTO companies (company_number, name, name_norm, city, is_uk_sponsor, sponsor_route,
                                                   sponsor_country, priority_tier, discover_status, created_at)
                   VALUES (?, ?, ?, ?, 0, ?, ?, ?, 'pending', ?)""",
                (number, clean_name(row["name"]), n, row.get("city", ""), row.get("note", ""), code,
                 1 if code == "CA" else 2, now))
            if cur.rowcount:
                by_norm[n] = (cur.lastrowid, code)
                added += 1
    return {"listed": len(rows), "added": added, "already_known": matched}


def sponsor_norms() -> dict[str, set[str]]:
    """name_norm -> countries whose official list includes it."""
    with db_session() as conn:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(companies)")}
        if "sponsor_country" not in cols:
            return {}
        return {r[0]: set(r[1].split(",")) for r in conn.execute(
            "SELECT name_norm, sponsor_country FROM companies WHERE sponsor_country != '' AND name_norm != ''")}
