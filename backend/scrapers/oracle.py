"""Read public Oracle Candidate Experience career-site data."""

from __future__ import annotations

import httpx


CAREER_SITES = {
    ("eoff.fa.em1.ukg.oraclecloud.com", "CX_3001"): "Bank of England",
    ("ebet.fa.em3.oraclecloud.com", "MK"): "Compare the Market",
    ("ebet.fa.em3.oraclecloud.com", "CX_1"): "Compare the Market",
}
# Compare the Market identifies BGL Group Limited as its employing group entity.
# https://www.comparethemarket.com/inside-ctm/csr/modern-slavery-and-human-trafficking-statement/
EMPLOYING_ENTITY = {"Compare the Market": "BGL Group Limited"}


def application_url(host: str, site: str, ident: str = "") -> str:
    if host == "ebet.fa.em3.oraclecloud.com":
        base = f"https://jobs.comparethemarketcareers.com/en/sites/{site}"
    else:
        base = f"https://{host}/hcmUI/CandidateExperience/en/sites/{site}"
    return f"{base}/job/{ident}" if ident else base


async def request_oracle(client: httpx.AsyncClient, host: str, resource: str,
                         finder: str, expand: str) -> httpx.Response:
    return await client.get(
        f"https://{host}/hcmRestApi/resources/latest/{resource}",
        params={"finder": finder, "onlyData": "true", "expand": expand},
        headers={"Accept": "application/json", "REST-Framework-Version": "4"},
        timeout=12, follow_redirects=False,
    )
