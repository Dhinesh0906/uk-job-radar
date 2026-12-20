"""Build the offline UK tech & sponsor company registry via DuckDB."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

import duckdb

from backend.config import DATA_DIR, UK_TECH_SIC_PREFIXES
from backend.db import normalize_company_name, set_meta, utcnow_iso

SPONSORS_CSV = DATA_DIR / "uk_sponsors.csv"
COMPANIES_HOUSE_CSV = DATA_DIR / "BasicCompanyDataAsOneFile-2026-12-13.csv"

# Curated seed of verified UK-hiring tech, AI, fintech, mid-market scaleups, consultancies & big tech
CURATED_UK_ATS_SEEDS: list[dict[str, Any]] = [
    # Greenhouse (Verified Live Mid-Market + Scaleups + Tech)
    {"name": "Auto Trader", "ats_type": "greenhouse", "ats_slug": "autotrader", "is_uk_sponsor": 1},
    {"name": "ComplyAdvantage", "ats_type": "greenhouse", "ats_slug": "complyadvantage", "is_uk_sponsor": 1},
    {"name": "Dataiku", "ats_type": "greenhouse", "ats_slug": "dataiku", "is_uk_sponsor": 1},
    {"name": "Deliveroo", "ats_type": "greenhouse", "ats_slug": "deliveroo", "is_uk_sponsor": 1},
    {"name": "Elastic", "ats_type": "greenhouse", "ats_slug": "elastic", "is_uk_sponsor": 1},
    {"name": "Equal Experts", "ats_type": "greenhouse", "ats_slug": "equalexperts", "is_uk_sponsor": 1},
    {"name": "Fastly", "ats_type": "greenhouse", "ats_slug": "fastly", "is_uk_sponsor": 1},
    {"name": "Form3", "ats_type": "greenhouse", "ats_slug": "form3", "is_uk_sponsor": 1},
    {"name": "GoCardless", "ats_type": "greenhouse", "ats_slug": "gocardless", "is_uk_sponsor": 1},
    {"name": "Grafana Labs", "ats_type": "greenhouse", "ats_slug": "grafanalabs", "is_uk_sponsor": 1},
    {"name": "Graphcore", "ats_type": "greenhouse", "ats_slug": "graphcore", "is_uk_sponsor": 1},
    {"name": "IRIS Software", "ats_type": "greenhouse", "ats_slug": "iris", "is_uk_sponsor": 1},
    {"name": "Lovable", "ats_type": "greenhouse", "ats_slug": "lovable", "is_uk_sponsor": 1},
    {"name": "Monzo", "ats_type": "greenhouse", "ats_slug": "monzo", "is_uk_sponsor": 1},
    {"name": "Neptune North", "ats_type": "greenhouse", "ats_slug": "neptunenorth", "is_uk_sponsor": 1},
    {"name": "OVO Energy", "ats_type": "greenhouse", "ats_slug": "ovoenergy", "is_uk_sponsor": 1},
    {"name": "Peak AI", "ats_type": "greenhouse", "ats_slug": "peak", "is_uk_sponsor": 1},
    {"name": "PolyAI", "ats_type": "greenhouse", "ats_slug": "polyai", "is_uk_sponsor": 1},
    {"name": "Prolific", "ats_type": "greenhouse", "ats_slug": "prolific", "is_uk_sponsor": 1},
    {"name": "Snyk", "ats_type": "greenhouse", "ats_slug": "snyk", "is_uk_sponsor": 1},
    {"name": "Stability AI", "ats_type": "greenhouse", "ats_slug": "stabilityai", "is_uk_sponsor": 1},
    {"name": "SumUp", "ats_type": "greenhouse", "ats_slug": "sumup", "is_uk_sponsor": 1},
    {"name": "TCS", "ats_type": "greenhouse", "ats_slug": "tcs", "is_uk_sponsor": 1},
    {"name": "THG", "ats_type": "greenhouse", "ats_slug": "thehutgroup", "is_uk_sponsor": 1},
    {"name": "Tide", "ats_type": "greenhouse", "ats_slug": "tide", "is_uk_sponsor": 1},
    {"name": "Canonical", "ats_type": "greenhouse", "ats_slug": "canonical", "is_uk_sponsor": 1},
    {"name": "Cloudflare", "ats_type": "greenhouse", "ats_slug": "cloudflare", "is_uk_sponsor": 1},
    {"name": "Datadog", "ats_type": "greenhouse", "ats_slug": "datadog", "is_uk_sponsor": 1},
    {"name": "Anthropic", "ats_type": "greenhouse", "ats_slug": "anthropic", "is_uk_sponsor": 1},
    {"name": "OpenAI", "ats_type": "greenhouse", "ats_slug": "openai", "is_uk_sponsor": 1},
    {"name": "Databricks", "ats_type": "greenhouse", "ats_slug": "databricks", "is_uk_sponsor": 1},
    {"name": "Stripe", "ats_type": "greenhouse", "ats_slug": "stripe", "is_uk_sponsor": 1},
    {"name": "Starling Bank", "ats_type": "greenhouse", "ats_slug": "starlingbank", "is_uk_sponsor": 1},
    {"name": "Isomorphic Labs", "ats_type": "greenhouse", "ats_slug": "isomorphiclabs", "is_uk_sponsor": 1},
    {"name": "Improbable", "ats_type": "greenhouse", "ats_slug": "improbable", "is_uk_sponsor": 1},
    {"name": "G-Research", "ats_type": "greenhouse", "ats_slug": "gresearch", "is_uk_sponsor": 1},
    {"name": "Blenheim Chalcot", "ats_type": "greenhouse", "ats_slug": "blenheimchalcot", "is_uk_sponsor": 0},
    {"name": "Marshall Wace", "ats_type": "greenhouse", "ats_slug": "mw-tech-grad", "is_uk_sponsor": 1},
    {"name": "Squarepoint Capital", "ats_type": "greenhouse", "ats_slug": "squarepointcapital", "is_uk_sponsor": 1},
    {"name": "IMC Trading", "ats_type": "greenhouse", "ats_slug": "imc", "is_uk_sponsor": 1},
    {"name": "InterSystems", "ats_type": "greenhouse", "ats_slug": "intersystems", "is_uk_sponsor": 1},
    {"name": "Affirm", "ats_type": "greenhouse", "ats_slug": "affirm", "is_uk_sponsor": 1},
    {"name": "Tripadvisor", "ats_type": "greenhouse", "ats_slug": "tripadvisor", "is_uk_sponsor": 1},
    {"name": "Ocado Technology", "ats_type": "greenhouse", "ats_slug": "ocadotechnology", "is_uk_sponsor": 1},
    {"name": "Octopus Energy", "ats_type": "greenhouse", "ats_slug": "octopusenergy", "is_uk_sponsor": 1},
    {"name": "Cleo", "ats_type": "greenhouse", "ats_slug": "cleo", "is_uk_sponsor": 1},
    {"name": "Darktrace", "ats_type": "greenhouse", "ats_slug": "darktrace", "is_uk_sponsor": 1},
    # Lever
    {"name": "Palantir", "ats_type": "lever", "ats_slug": "palantir", "is_uk_sponsor": 1},
    {"name": "Mistral AI", "ats_type": "lever", "ats_slug": "mistral", "is_uk_sponsor": 1},
    {"name": "Spotify", "ats_type": "lever", "ats_slug": "spotify", "is_uk_sponsor": 1},
    {"name": "Plaid", "ats_type": "lever", "ats_slug": "plaid", "is_uk_sponsor": 1},
    {"name": "Prima", "ats_type": "lever", "ats_slug": "prima", "is_uk_sponsor": 0},
    {"name": "LMAX Group", "ats_type": "workable", "ats_slug": "lmax", "is_uk_sponsor": 1},
    {"name": "Accenture", "ats_type": "pinpoint", "ats_slug": "accenture", "is_uk_sponsor": 1},
    # Ashby (Verified Live Mid-Market + AI/Fintech Scaleups)
    {"name": "Abound", "ats_type": "ashby", "ats_slug": "abound", "is_uk_sponsor": 1},
    {"name": "TransFICC", "ats_type": "ashby", "ats_slug": "transficc", "is_uk_sponsor": 0},
    {"name": "Beamery", "ats_type": "ashby", "ats_slug": "beamery", "is_uk_sponsor": 1},
    {"name": "Causaly", "ats_type": "ashby", "ats_slug": "causaly", "is_uk_sponsor": 1},
    {"name": "Checkout.com", "ats_type": "ashby", "ats_slug": "checkout.com", "is_uk_sponsor": 1},
    {"name": "Codat", "ats_type": "ashby", "ats_slug": "codat", "is_uk_sponsor": 1},
    {"name": "Cohere", "ats_type": "ashby", "ats_slug": "cohere", "is_uk_sponsor": 1},
    {"name": "ElevenLabs", "ats_type": "ashby", "ats_slug": "elevenlabs", "is_uk_sponsor": 1},
    {"name": "Faculty AI", "ats_type": "ashby", "ats_slug": "faculty", "is_uk_sponsor": 1},
    {"name": "Flagstone", "ats_type": "ashby", "ats_slug": "flagstone", "is_uk_sponsor": 1},
    {"name": "Freetrade", "ats_type": "ashby", "ats_slug": "freetrade", "is_uk_sponsor": 1},
    {"name": "Funding Circle", "ats_type": "ashby", "ats_slug": "fundingcircle", "is_uk_sponsor": 1},
    {"name": "Granola", "ats_type": "ashby", "ats_slug": "granola", "is_uk_sponsor": 1},
    {"name": "Harvey", "ats_type": "ashby", "ats_slug": "harvey", "is_uk_sponsor": 1},
    {"name": "incident.io", "ats_type": "ashby", "ats_slug": "incident", "is_uk_sponsor": 1},
    {"name": "Kaluza", "ats_type": "ashby", "ats_slug": "kaluza", "is_uk_sponsor": 1},
    {"name": "Kraken", "ats_type": "ashby", "ats_slug": "kraken", "is_uk_sponsor": 1},
    {"name": "Legora", "ats_type": "ashby", "ats_slug": "legora", "is_uk_sponsor": 1},
    {"name": "Marshmallow", "ats_type": "ashby", "ats_slug": "marshmallow", "is_uk_sponsor": 1},
    {"name": "Multiverse", "ats_type": "ashby", "ats_slug": "multiverse", "is_uk_sponsor": 1},
    {"name": "OakNorth", "ats_type": "ashby", "ats_slug": "oaknorth", "is_uk_sponsor": 1},
    {"name": "Oxa", "ats_type": "ashby", "ats_slug": "oxa", "is_uk_sponsor": 1},
    {"name": "Paddle", "ats_type": "ashby", "ats_slug": "paddle", "is_uk_sponsor": 1},
    {"name": "Pleo", "ats_type": "ashby", "ats_slug": "pleo", "is_uk_sponsor": 1},
    {"name": "Primer", "ats_type": "ashby", "ats_slug": "primer", "is_uk_sponsor": 1},
    {"name": "Quantexa", "ats_type": "ashby", "ats_slug": "quantexa", "is_uk_sponsor": 1},
    {"name": "Reach", "ats_type": "ashby", "ats_slug": "reach", "is_uk_sponsor": 1},
    {"name": "Sierra", "ats_type": "ashby", "ats_slug": "sierra", "is_uk_sponsor": 1},
    {"name": "Sift", "ats_type": "ashby", "ats_slug": "sift", "is_uk_sponsor": 1},
    {"name": "Sophos", "ats_type": "ashby", "ats_slug": "sophos", "is_uk_sponsor": 1},
    {"name": "Synthesia", "ats_type": "ashby", "ats_slug": "synthesia", "is_uk_sponsor": 1},
    {"name": "Tractable", "ats_type": "ashby", "ats_slug": "tractable", "is_uk_sponsor": 1},
    {"name": "Trading 212", "ats_type": "ashby", "ats_slug": "trading212", "is_uk_sponsor": 1},
    {"name": "Trainline", "ats_type": "ashby", "ats_slug": "trainline", "is_uk_sponsor": 1},
    {"name": "TrueLayer", "ats_type": "ashby", "ats_slug": "truelayer", "is_uk_sponsor": 1},
    {"name": "Wayve", "ats_type": "ashby", "ats_slug": "wayve", "is_uk_sponsor": 1},
    {"name": "what3words", "ats_type": "ashby", "ats_slug": "what3words", "is_uk_sponsor": 1},
    {"name": "Wordsmith AI", "ats_type": "ashby", "ats_slug": "wordsmith", "is_uk_sponsor": 1},
    {"name": "Xero", "ats_type": "ashby", "ats_slug": "xero", "is_uk_sponsor": 1},
    {"name": "Zego", "ats_type": "ashby", "ats_slug": "zego", "is_uk_sponsor": 1},
    # SmartRecruiters
    {"name": "ASOS", "ats_type": "smartrecruiters", "ats_slug": "asos", "is_uk_sponsor": 1},
    {"name": "Endava", "ats_type": "smartrecruiters", "ats_slug": "endava", "is_uk_sponsor": 1},
    {"name": "Shawbrook", "ats_type": "smartrecruiters", "ats_slug": "shawbrook", "is_uk_sponsor": 1},
    {"name": "Version 1", "ats_type": "smartrecruiters", "ats_slug": "version1", "is_uk_sponsor": 1},
    {"name": "Wise", "ats_type": "smartrecruiters", "ats_slug": "Wise", "is_uk_sponsor": 1},
    {"name": "TTP", "ats_type": "smartrecruiters", "ats_slug": "TTP1", "is_uk_sponsor": 1},
    {"name": "Softwire", "ats_type": "smartrecruiters", "ats_slug": "Softwire", "is_uk_sponsor": 1},
    {"name": "PA Consulting", "ats_type": "smartrecruiters", "ats_slug": "PAConsulting", "is_uk_sponsor": 1},
    {"name": "Visa", "ats_type": "smartrecruiters", "ats_slug": "Visa", "is_uk_sponsor": 1},
    {"name": "Bosch", "ats_type": "smartrecruiters", "ats_slug": "BoschGroup", "is_uk_sponsor": 1},
    # Workable
    {"name": "Yapily", "ats_type": "workable", "ats_slug": "yapily", "is_uk_sponsor": 1},
    {"name": "Zoopla", "ats_type": "workable", "ats_slug": "zoopla", "is_uk_sponsor": 1},
    # Workday CXS endpoints (verified public tenant patterns)
    {"name": "Arm", "ats_type": "workday", "workday_api_url": "https://arm.wd1.myworkdayjobs.com/wday/cxs/arm/Arm_Careers/jobs", "workday_site_url": "https://arm.wd1.myworkdayjobs.com/en-US/Arm_Careers", "is_uk_sponsor": 1},
    {"name": "NVIDIA", "ats_type": "workday", "workday_api_url": "https://nvidia.wd5.myworkdayjobs.com/wday/cxs/nvidia/NVIDIAExternalCareerSite/jobs", "workday_site_url": "https://nvidia.wd5.myworkdayjobs.com/en-US/NVIDIAExternalCareerSite", "is_uk_sponsor": 1},
    {"name": "Barclays", "ats_type": "workday", "workday_api_url": "https://barclays.wd3.myworkdayjobs.com/wday/cxs/barclays/External_Career_Site_Barclays/jobs", "workday_site_url": "https://barclays.wd3.myworkdayjobs.com/en-US/External_Career_Site_Barclays", "is_uk_sponsor": 1},
    {"name": "LSEG", "ats_type": "workday", "workday_api_url": "https://lseg.wd3.myworkdayjobs.com/wday/cxs/lseg/Graduate_Careers/jobs", "workday_site_url": "https://lseg.wd3.myworkdayjobs.com/en-US/Graduate_Careers", "is_uk_sponsor": 1},
    {"name": "AVEVA", "ats_type": "workday", "workday_api_url": "https://aveva.wd3.myworkdayjobs.com/wday/cxs/aveva/AVEVA_careers/jobs", "workday_site_url": "https://aveva.wd3.myworkdayjobs.com/en-US/AVEVA_careers", "is_uk_sponsor": 1},
    {"name": "NXP", "ats_type": "workday", "workday_api_url": "https://nxp.wd3.myworkdayjobs.com/wday/cxs/nxp/careers/jobs", "workday_site_url": "https://nxp.wd3.myworkdayjobs.com/en-US/careers", "is_uk_sponsor": 1},
    {"name": "NCR Voyix", "ats_type": "workday", "workday_api_url": "https://ncr.wd1.myworkdayjobs.com/wday/cxs/ncr/ext_non_us/jobs", "workday_site_url": "https://ncr.wd1.myworkdayjobs.com/en-US/ext_non_us", "is_uk_sponsor": 1},
    {"name": "BlackLine", "ats_type": "workday", "workday_api_url": "https://blackline.wd108.myworkdayjobs.com/wday/cxs/blackline/blacklinecareers/jobs", "workday_site_url": "https://blackline.wd108.myworkdayjobs.com/en-US/blacklinecareers", "is_uk_sponsor": 1},
    {"name": "Arch Capital", "ats_type": "workday", "workday_api_url": "https://archgroup.wd1.myworkdayjobs.com/wday/cxs/archgroup/Careers/jobs", "workday_site_url": "https://archgroup.wd1.myworkdayjobs.com/en-US/Careers", "is_uk_sponsor": 1},
    {"name": "Clearwater Analytics", "ats_type": "workday", "workday_api_url": "https://clearwateranalytics.wd1.myworkdayjobs.com/wday/cxs/clearwateranalytics/Clearwater_Analytics_Careers/jobs", "workday_site_url": "https://clearwateranalytics.wd1.myworkdayjobs.com/en-US/Clearwater_Analytics_Careers", "is_uk_sponsor": 1},
    {"name": "Salesforce", "ats_type": "workday", "workday_api_url": "https://salesforce.wd12.myworkdayjobs.com/wday/cxs/salesforce/External_Career_Site/jobs", "workday_site_url": "https://salesforce.wd12.myworkdayjobs.com/en-US/External_Career_Site", "is_uk_sponsor": 1},
    {"name": "Cisco", "ats_type": "workday", "workday_api_url": "https://jobs.cisco.com", "workday_site_url": "https://jobs.cisco.com", "ats_slug": "cisco", "is_uk_sponsor": 1},
    {"name": "Adobe", "ats_type": "workday", "workday_api_url": "https://adobe.wd5.myworkdayjobs.com/wday/cxs/adobe/external_experienced/jobs", "workday_site_url": "https://adobe.wd5.myworkdayjobs.com/en-US/external_experienced", "is_uk_sponsor": 1},
    {"name": "ServiceNow", "ats_type": "workday", "workday_api_url": "https://servicenow.wd1.myworkdayjobs.com/wday/cxs/servicenow/Careers/jobs", "workday_site_url": "https://servicenow.wd1.myworkdayjobs.com/en-US/Careers", "is_uk_sponsor": 1},
    {"name": "Intuit", "ats_type": "workday", "workday_api_url": "https://intuit.wd1.myworkdayjobs.com/wday/cxs/intuit/IntuitCareers/jobs", "workday_site_url": "https://intuit.wd1.myworkdayjobs.com/en-US/IntuitCareers", "is_uk_sponsor": 1},
    {"name": "Mastercard", "ats_type": "workday", "workday_api_url": "https://mastercard.wd1.myworkdayjobs.com/wday/cxs/mastercard/CorporateCareers/jobs", "workday_site_url": "https://mastercard.wd1.myworkdayjobs.com/en-US/CorporateCareers", "is_uk_sponsor": 1},
    {"name": "Experian", "ats_type": "workday", "workday_api_url": "https://experian.wd3.myworkdayjobs.com/wday/cxs/experian/Experian/jobs", "workday_site_url": "https://experian.wd3.myworkdayjobs.com/en-US/Experian", "is_uk_sponsor": 1},
    {"name": "AstraZeneca", "ats_type": "workday", "workday_api_url": "https://astrazeneca.wd3.myworkdayjobs.com/wday/cxs/astrazeneca/Careers/jobs", "workday_site_url": "https://astrazeneca.wd3.myworkdayjobs.com/en-US/Careers", "is_uk_sponsor": 1},
    {"name": "Lloyds Banking Group", "ats_type": "workday", "workday_api_url": "https://lbg.wd3.myworkdayjobs.com/wday/cxs/lbg/lbg_careers/jobs", "workday_site_url": "https://lbg.wd3.myworkdayjobs.com/en-US/lbg_careers", "is_uk_sponsor": 1},
    {"name": "Santander UK", "ats_type": "workday", "workday_api_url": "https://santander.wd3.myworkdayjobs.com/wday/cxs/santander/SantanderCareers/jobs", "workday_site_url": "https://santander.wd3.myworkdayjobs.com/en-US/SantanderCareers", "is_uk_sponsor": 1},
    {"name": "Rolls-Royce", "ats_type": "workday", "workday_api_url": "https://rollsroyce.wd3.myworkdayjobs.com/wday/cxs/rollsroyce/experienced/jobs", "workday_site_url": "https://rollsroyce.wd3.myworkdayjobs.com/en-US/experienced", "is_uk_sponsor": 1},
    {"name": "Airbus", "ats_type": "workday", "workday_api_url": "https://ag.wd3.myworkdayjobs.com/wday/cxs/ag/Airbus/jobs", "workday_site_url": "https://ag.wd3.myworkdayjobs.com/en-US/Airbus", "is_uk_sponsor": 1},
    {"name": "BAE Systems", "ats_type": "workday", "workday_api_url": "https://baesystems.wd3.myworkdayjobs.com/wday/cxs/baesystems/BAE_Careers/jobs", "workday_site_url": "https://baesystems.wd3.myworkdayjobs.com/en-US/BAE_Careers", "is_uk_sponsor": 1},
    {"name": "Sage", "ats_type": "workday", "workday_api_url": "https://sage.wd3.myworkdayjobs.com/wday/cxs/sage/Sage_Careers/jobs", "workday_site_url": "https://sage.wd3.myworkdayjobs.com/en-US/Sage_Careers", "is_uk_sponsor": 1},
    {"name": "Expedia Group", "ats_type": "workday", "workday_api_url": "https://expedia.wd108.myworkdayjobs.com/wday/cxs/expedia/search/jobs", "workday_site_url": "https://expedia.wd108.myworkdayjobs.com/en-US/search", "is_uk_sponsor": 1},
    {"name": "American Express", "ats_type": "workday", "workday_api_url": "https://aexp.wd1.myworkdayjobs.com/wday/cxs/aexp/AEXP/jobs", "workday_site_url": "https://aexp.wd1.myworkdayjobs.com/en-US/AEXP", "is_uk_sponsor": 1},
]


def build_uk_company_registry(
    conn: sqlite3.Connection,
    *,
    target_total_companies: int = 50_000,
) -> dict[str, int]:
    """Populate SQLite companies table with UK Tech Sponsors + up to 50k UK Tech firms + curated ATS seeds."""
    now = utcnow_iso()
    seeded_ats = 0
    for item in CURATED_UK_ATS_SEEDS:
        norm = normalize_company_name(item["name"])
        cnum = f"SEED_{item['ats_type'].upper()}_{item.get('ats_slug') or norm.replace(' ', '_')}"
        conn.execute(
            """
            INSERT INTO companies (
                company_number, name, name_norm, city, ats_type, ats_slug,
                workday_api_url, workday_site_url, is_uk_sponsor, sponsor_route,
                priority_tier, discover_status, created_at
            ) VALUES (?, ?, ?, 'London', ?, ?, ?, ?, ?, ?, 1, 'ats_found', ?)
            ON CONFLICT(company_number) DO UPDATE SET
                ats_type=excluded.ats_type,
                ats_slug=excluded.ats_slug,
                workday_api_url=excluded.workday_api_url,
                workday_site_url=excluded.workday_site_url,
                is_uk_sponsor=excluded.is_uk_sponsor,
                sponsor_route=excluded.sponsor_route,
                priority_tier=1,
                discover_status='ats_found'
            """,
            (
                cnum,
                item["name"],
                norm,
                item["ats_type"],
                item.get("ats_slug", ""),
                item.get("workday_api_url", ""),
                item.get("workday_site_url", ""),
                item.get("is_uk_sponsor", 1),
                "Skilled Worker" if item.get("is_uk_sponsor", 1) else "",
                now,
            ),
        )
        seeded_ats += 1

    ch_tech_sponsors = 0
    ch_tech_extra = 0
    if COMPANIES_HOUSE_CSV.exists() and SPONSORS_CSV.exists():
        dcon = duckdb.connect()
        dcon.execute(
            """
            CREATE TEMP TABLE sponsors AS
            SELECT DISTINCT
                "Organisation Name" AS org_name,
                trim(regexp_replace(
                    regexp_replace(
                        regexp_replace(lower(trim("Organisation Name")), '\\b(ltd|limited|plc|llp|inc|uk|group|holdings)\\b', '', 'g'),
                        '[^a-z0-9 ]', ' ', 'g'
                    ),
                    '\\s+', ' ', 'g'
                )) AS norm_name,
                MAX("Type & Rating") AS rating,
                MAX("Route") AS route
            FROM read_csv_auto(?, all_varchar=true, ignore_errors=true)
            WHERE "Route" LIKE '%Skilled Worker%'
            GROUP BY 1, 2
            """,
            [str(SPONSORS_CSV)],
        )

        sic_clauses = " OR ".join(
            f'"SICCode.SicText_{i}" LIKE \'{code}%\''
            for i in range(1, 5)
            for code in UK_TECH_SIC_PREFIXES
        )

        dcon.execute(
            f"""
            CREATE TEMP TABLE ch_tech AS
            SELECT
                CompanyNumber,
                CompanyName,
                "RegAddress.PostTown" AS city,
                "RegAddress.PostCode" AS postcode,
                concat_ws(' | ',
                    NULLIF("SICCode.SicText_1", ''),
                    NULLIF("SICCode.SicText_2", ''),
                    NULLIF("SICCode.SicText_3", ''),
                    NULLIF("SICCode.SicText_4", '')
                ) AS sic_codes,
                trim(regexp_replace(
                    regexp_replace(
                        regexp_replace(lower(trim(CompanyName)), '\\b(ltd|limited|plc|llp|inc|uk|group|holdings)\\b', '', 'g'),
                        '[^a-z0-9 ]', ' ', 'g'
                    ),
                    '\\s+', ' ', 'g'
                )) AS norm_name
            FROM read_csv_auto(?, all_varchar=true, ignore_errors=true)
            WHERE CompanyStatus = 'Active' AND ({sic_clauses})
            """,
            [str(COMPANIES_HOUSE_CSV)],
        )

        # Pull all matched UK tech sponsors FIRST, then top up to target_total_companies with active UK tech firms.
        rows = dcon.execute(
            """
            WITH joined AS (
                SELECT
                    ch.CompanyNumber,
                    ch.CompanyName,
                    ch.norm_name,
                    ch.sic_codes,
                    COALESCE(ch.city, '') AS city,
                    COALESCE(ch.postcode, '') AS postcode,
                    CASE WHEN sp.norm_name IS NOT NULL THEN 1 ELSE 0 END AS is_uk_sponsor,
                    COALESCE(MAX(sp.route), '') AS sponsor_route,
                    COALESCE(MAX(sp.rating), '') AS sponsor_rating
                FROM ch_tech ch
                LEFT JOIN sponsors sp ON ch.norm_name = sp.norm_name AND ch.norm_name != ''
                GROUP BY 1, 2, 3, 4, 5, 6, 7
            )
            SELECT * FROM joined
            ORDER BY is_uk_sponsor DESC,
                     CASE WHEN lower(city) IN ('london', 'cambridge', 'oxford', 'manchester', 'edinburgh', 'bristol', 'reading') THEN 0 ELSE 1 END,
                     CompanyNumber
            LIMIT ?
            """,
            [target_total_companies],
        ).fetchall()

        batch = []
        for cnum, name, norm_name, sics, city, postcode, is_sp, sroute, srating in rows:
            tier = 1 if is_sp else 2
            if is_sp:
                ch_tech_sponsors += 1
            else:
                ch_tech_extra += 1
            batch.append((cnum, name, norm_name, sics, city, postcode, is_sp, sroute, srating, tier, now))

        conn.executemany(
            """
            INSERT OR IGNORE INTO companies (
                company_number, name, name_norm, sic_codes, city, postcode,
                is_uk_sponsor, sponsor_route, sponsor_rating, priority_tier, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            batch,
        )
        dcon.close()

    total_companies = conn.execute("SELECT COUNT(*) FROM companies").fetchone()[0]
    total_sponsors = conn.execute("SELECT COUNT(*) FROM companies WHERE is_uk_sponsor = 1").fetchone()[0]
    set_meta(conn, "registry_built_at", now)
    set_meta(conn, "total_companies_indexed", str(total_companies))
    return {
        "seeded_ats": seeded_ats,
        "ch_tech_sponsors": ch_tech_sponsors,
        "ch_tech_non_sponsors": ch_tech_extra,
        "total_companies": total_companies,
        "total_uk_sponsors": total_sponsors,
    }
