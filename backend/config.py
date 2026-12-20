"""Central configuration, target role taxonomy, UK filters, and runtime paths."""

from __future__ import annotations

import os
from pathlib import Path
from dotenv import load_dotenv

ROOT_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT_DIR / "data"
load_dotenv(ROOT_DIR / ".env")
DB_PATH = ROOT_DIR / Path(os.getenv("UK_RADAR_DB") or "data/uk_jobs.db").expanduser()

OLLAMA_CLOUD_URL = os.getenv("OLLAMA_CLOUD_URL", "https://ollama.com").rstrip("/")
OLLAMA_CLOUD_MODEL = os.getenv("OLLAMA_CLOUD_MODEL", "gemma4:31b-cloud")
OLLAMA_KEYS_FILE = ROOT_DIR / Path(os.getenv("OLLAMA_KEYS_FILE") or "secrets/ollama.env").expanduser()
OLLAMA_BASE_URL = os.getenv("OLLAMA_BASE_URL", "http://127.0.0.1:11434").rstrip("/")
OLLAMA_MODEL = os.getenv("LOCAL_OLLAMA_MODEL", "gemma4:31b-it-qat")
# Model split: OLLAMA_MODEL writes (eligibility, cover letters, answers); VISION_MODEL reads pages and drives
# the browser (agent + visual check). Falls back to OLLAMA_MODEL if the vision model isn't installed.
VISION_MODEL = os.getenv("VISION_OLLAMA_MODEL", "qwen3-vl:30b-a3b-instruct")
OLLAMA_TIMEOUT_SEC = float(os.getenv("OLLAMA_TIMEOUT_SEC", "45"))

SERVER_HOST = os.getenv("UK_RADAR_HOST", "127.0.0.1")
SERVER_PORT = int(os.getenv("UK_RADAR_PORT", "8787"))
DAILY_SCAN_HOUR_IST = int(os.getenv("DAILY_SCAN_HOUR_IST", "8"))
DAILY_SCAN_MINUTE_IST = int(os.getenv("DAILY_SCAN_MINUTE_IST", "30"))
DAILY_JOB_TARGET = 50

# Companies House SIC Division 62 & 63 (Software, IT Consultancy, Data Processing, Web Portals)
UK_TECH_SIC_PREFIXES = ("62011", "62012", "62020", "62030", "62090", "63110", "63120")

# Exact role catalog supplied by user across 4 target clusters
TARGET_ROLE_CLUSTERS: dict[str, tuple[str, ...]] = {
    "software_backend": (
        "Graduate Software Engineer",
        "New Grad Software Engineer",
        "Junior Software Engineer",
        "Associate Software Engineer",
        "Software Engineer I",
        "Entry-Level Software Engineer",
        "Graduate Software Developer",
        "Junior Software Developer",
        "Graduate Backend Engineer",
        "Junior Backend Engineer",
        "Backend Software Engineer",
        "Python Developer",
        "Junior Python Engineer",
        "API Developer",
        "Application Developer",
    ),
    "ai_ml": (
        "Graduate AI Engineer",
        "Junior AI Engineer",
        "Applied AI Engineer",
        "Generative AI Engineer",
        "LLM Engineer",
        "AI Agent Engineer",
        "AI Software Engineer",
        "AI Automation Engineer",
        "Graduate Machine Learning Engineer",
        "Junior Machine Learning Engineer",
        "Applied Machine Learning Engineer",
        "AI Research Engineer",
        "AI Evaluation Engineer",
        "Computer Vision Engineer",
        "NLP Engineer",
        "Junior MLOps Engineer",
    ),
    "data_ds": (
        "Graduate Data Engineer",
        "Junior Data Engineer",
        "Associate Data Engineer",
        "Data Platform Engineer",
        "Data Infrastructure Engineer",
        "Data Software Engineer",
        "Graduate Data Scientist",
        "Junior Data Scientist",
        "Applied Data Scientist",
        "Analytics Engineer",
        "ETL Developer",
    ),
    "graduate_programmes": (
        "Technology Graduate Programme",
        "Software Engineering Graduate Programme",
        "IT Graduate Programme",
        "Digital Technology Graduate Programme",
        "Data and AI Graduate Programme",
        "Data Science Graduate Programme",
        "R&D Graduate Programme - Data Science and AI",
        "Engineering Graduate Programme - Software",
        "Digital Transformation Graduate Programme",
        "Technology Analyst Programme",
        "Graduate Technology Consultant",
        "Graduate AI Consultant",
        "Graduate Data Consultant",
        "Graduate Technology Associate",
    ),
}

EXCLUDE_SENIORITY_TERMS = (
    "senior",
    "sr.",
    "sr ",
    "staff ",
    "principal",
    "lead ",
    "tech lead",
    "team lead",
    "engineering manager",
    "manager",
    "director",
    "head of",
    "vp ",
    "vice president",
    "chief ",
    "architect",
    "distinguished",
    "fellow",
    "iii",
    " iv",
    "level 3",
    "level 4",
    "apprentice",
    "apprenticeship",
    "placement year",
    "industrial placement",
    "year in industry",
    "summer intern",
    "internship",
    "intern",
    "undergraduate",
    "co-op",
)

UK_LOCATION_TOKENS = (
    "united kingdom",
    "uk",
    "u.k.",
    "england",
    "scotland",
    "wales",
    "northern ireland",
    "london",
    "manchester",
    "birmingham",
    "edinburgh",
    "glasgow",
    "cambridge",
    "oxford",
    "bristol",
    "leeds",
    "reading",
    "belfast",
    "cardiff",
    "sheffield",
    "newcastle",
    "nottingham",
    "southampton",
    "bath",
    "brighton",
    "liverpool",
    "milton keynes",
    "guildford",
    "coventry",
    "warwick",
    "york",
    "exeter",
    "aberdeen",
    "swindon",
    "st albans",
    "watford",
    "slough",
    "bracknell",
    "maidenhead",
    "leatherhead",
    "reigate",
    "chester",
    "surrey",
    "berkshire",
    "cambridgeshire",
    "oxfordshire",
    "hertfordshire",
    "hatfield",
    "welwyn garden city",
    "teddington",
    "harlow",
    "wimborne",
    "dundee",
    "basildon",
    "stockport",
    "gbr",
)

HARD_NO_SPONSORSHIP_PATTERNS = (
    "no visa sponsorship",
    "cannot sponsor",
    "unable to provide sponsorship",
    "unable to sponsor",
    "does not sponsor",
    "do not sponsor",
    "not able to offer sponsorship",
    "not able to sponsor",
    "no sponsorship",
    "without sponsorship",
    "without visa sponsorship",
    "must already have the right to work in the uk",
    "must hold existing right to work in the uk",
    "unrestricted right to work in the uk",
    "unrestricted uk work rights",
    "uk work authorisation without sponsorship",
    "uk work authorization without sponsorship",
    "already have right to work in the uk",
    "security cleared",
    "sc cleared",
    "dv cleared",
    "5 years continuous uk residence",
    "five years uk residence",
    "five years continuous residency",
    "british citizen only",
    "uk nationals only",
    # citizenship requirements (text is matched after "u.k." -> "uk" normalisation)
    "only hire uk citizens",
    "only hire british citizens",
    "uk citizens only",
    "british citizens only",
    "must be a uk citizen",
    "must be a british citizen",
    "must hold uk citizenship",
    "must hold british citizenship",
    "british citizenship required",
    "uk citizenship required",
    "british citizenship is required",
    "uk citizenship is required",
    "sole uk nationality",
    "sole british nationality",
    "uk national only",
    "uk nationality required",
    "british nationality required",
    "are you a citizen of the united kingdom",
)

IN_PERSON_ASSESSMENT_PATTERNS = (
    "in-person assessment centre",
    "in person assessment centre",
    "in-person assessment center",
    "in person assessment center",
    "onsite assessment centre",
    "on-site assessment centre",
    "assessment day at",
    "in-person final",
    "onsite final",
    "attend an assessment centre",
    "attend our office for",
    "face-to-face assessment",
)

EXPLICIT_SPONSORSHIP_PATTERNS = (
    "visa sponsorship available",
    "visa sponsorship provided",
    "skilled worker sponsorship",
    "sponsorship can be provided",
    "we sponsor visas",
    "able to sponsor",
    "relocation and visa",
    "certificate of sponsorship",
    "sponsorship available",
    "support skilled worker",
)

CANDIDATE_PROFILE = {
    "name": "Dhinesh Kumar B",
    "graduation": "May 2027",
    "degree": "B.E. Computer Science and Engineering (Panimalar Engineering College, 7.81/10)",
    "location": "Chennai, India (requires UK Skilled Worker visa sponsorship)",
    "resumes": {
        "Applied AI": (
            "Python, FastAPI, SQLite, DuckDB, LLM Orchestration, Prompt Engineering, "
            "Semantic Retrieval (FastEmbed/USearch), Qwen3-VL evaluation, Computer Vision, TensorFlow Lite"
        ),
        "Backend": (
            "Python, Java, C, SQL, FastAPI, Flask, REST APIs, SQLAlchemy, SQLModel, "
            "DuckDB, SQLite, fault-tolerant data pipelines, deduplication, FFmpeg, OpenCV"
        ),
    },
    "achievements": "SIH 2025 Finalist (FishNet), IEEE YESIST12 2024 Finalist",
}

# Recruitment agencies & job-board resellers: they repost other employers' roles, so the real
# employer (and its sponsor licence) is hidden. Matched against the normalized company name.
RECRUITER_AGENCY_NAMES = (
    "robert half",
    "cps",
    "hays",
    "harnham",
    "michael page",
    "page personnel",
    "reed",
    "randstad",
    "adecco",
    "hudson",
    "computer futures",
    "progressive recruitment",
    "nigel frank",
    "jefferson frank",
    "mason frank",
    "tenth revolution",
    "explore",
    "la fosse",
    "opus recruitment",
    "intec select",
    "searchability",
    "oliver bernard",
    "burns sheehan",
    "salt",
    "venquis",
    "client server",
    "akkodis",
    "modis",
    "experis",
    "manpower",
    "huxley",
    "sthree",
    "spectrum it",
    "lorien",
    "networkers",
    "hamilton barnes",
    "x4",
    "trust in soda",
    "understanding recruitment",
    "noir",
    "templeton",
    "global enterprise partners",
    "jobs via efinancialcareers",
    "efinancialcareers",
    "jobseeker",
    "cv library",
    "totaljobs",
    "jooble",
    "talent",
)
RECRUITER_NAME_TOKENS = ("recruitment", "recruiting", "recruiters", "staffing", "resourcing", "headhunt", "search partners", "talent partners")

# Paid "train & place" schemes posing as junior roles (fees, bootcamps, guaranteed placement).
# Also graduate "train and place" staffing firms (they hire you to contract out to clients).
TRAINING_SCHEME_NAME_TOKENS = ("training", "bootcamp", "newto", "itol", "career switch", "skills centre",
                               "mthree", "fdm group", "sparta global", "wiley edge", "grads in tech")
TRAINING_SCHEME_TEXT_PATTERNS = (
    "no experience required",
    "no experience needed",
    "no prior experience",
    "full training provided",
    "we will train you",
    "training programme fee",
    "course fee",
    "training fee",
    "job guarantee",
    "guaranteed job",
    "guaranteed interview",
    "placement guarantee",
    "career change",
    "career changers",
    "kickstart your career in",
    "become a certified",
    "get certified",
)

# Higher number wins when the same role arrives from several sources (direct employer > aggregator).
SOURCE_PRIORITY = {
    "workday": 90,
    "greenhouse": 90,
    "lever": 90,
    "ashby": 90,
    "smartrecruiters": 90,
    "workable": 90,
    "teamtailor": 90,
    "bamboohr": 90,
    "pinpoint": 90,
    "recruitee": 90,
    "personio": 90,
    "breezy": 90,
    "rippling": 90,
    "company_site": 70,
    "gradcracker": 60,
    "brightnetwork": 60,
    "github_uk_2027": 55,
    "github_newgrad": 85,  # links straight to the employer's own form
    "kvanta_uk": 80,
    "github_job_lists": 60,
    "warwick_tracker": 60,
    "open_to_juniors": 82,
    "web_jobs": 80,
    "sponsor_research": 88,
    "sponsor_scout": 88,
    "ai_expat_jobs": 88,
    "debut_uk": 87,
    "bcu_graduate": 87,
    "oracle_careers": 90,
    "gre_gradjobs": 87,
    "reed_uk": 40,
    "adzuna_uk": 30,
    "jooble": 25,
    "arbeitnow": 20,
}
