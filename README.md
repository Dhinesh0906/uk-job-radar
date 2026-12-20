# UK Job Radar

A local, self-hosted job-search engine for an international graduate who needs **visa sponsorship**. It finds
early-career software, data and AI roles across the UK, Europe, Canada, Singapore, Malaysia, Australia, New Zealand,
Japan, South Korea and Dubai. It checks each vacancy at the employer, filters out roles the candidate can't take,
prepares honest application material with a local LLM, and tracks every application. Everything runs on one Mac:
a FastAPI backend, a SQLite database, a React dashboard and local Gemma through Ollama.

> Built for one candidate's real search, so some defaults (target countries, salary floors, role clusters) reflect
> that search. Everything personal (CVs, the answer bank, application history, credentials) lives in `data/`,
> `secrets/` and `.env`, none of which is committed.

---

## What it does

| Area | What happens |
|---|---|
| **Scan** | Reads ~2,000 employer job boards (Greenhouse, Lever, Ashby, Workable, SmartRecruiters, Teamtailor, BambooHR, Personio, Recruitee, Pinpoint, Breezy, Rippling, Workday) plus public job feeds in every target country, in parallel. |
| **Discover** | Keeps growing the list of boards: probes company homepages and careers pages, guesses ATS slugs and verifies them, finds boards embedded in careers pages, and learns boards from job links. |
| **Sponsor registers** | Imports the official lists of employers that can sponsor visas: GOV.UK Register of Licensed Sponsors (UK), IND recognised sponsors (Netherlands), DETE employment permits by company (Ireland) and positive LMIA employers in tech occupations (Canada). Jobs at listed employers get a *licensed sponsor* signal. |
| **Filter** | Deterministic rules keep only target-region, early-career, technical roles. They drop senior, intern, agency, training-scheme and "no sponsorship / citizens only" postings, and record why every rejected job was dropped. |
| **Verify** | Replaces aggregator links with the employer's own vacancy, after confirming the posting is live and matches. Closed and overseas roles leave the active list. |
| **Prepare** | For each job: reads the live posting, checks eligibility, researches the company and writes a tailored cover letter PDF, all with **Gemma** (local, or cloud Gemma through the Gemini API). |
| **Apply** | An agent (Google Antigravity, using `tools/agy_apply.py`) fills and submits forms with the prepared material and reports each result back to the dashboard. |
| **Recruiter emails** | Collects HR and recruiter emails that small and mid-size employers *published themselves*, researches each company, and writes a Gmail **draft** (CV and cover letter attached) for the user to review and send. Capped at 5 a day. |
| **Website crawler** | Paste any site (a company, a careers page, a directory). It crawls several links deep, uses Gemma to pick links and read job pages, and sends what it finds through the normal scan pipeline. |
| **Track** | Imports application history from Gmail (IMAP) and keeps statuses, so the same job is never applied to twice. |

## Dashboard

Served at `http://127.0.0.1:8787`:

- **Other Portals / Workday**: matched live vacancies, with sponsor signal, fit score, assessment warnings and the recommended CV.
- **Auto Apply**: the ready-to-apply queue, attempts and step photos.
- **Website Crawler**: paste a link and watch the crawl (pages, boards found, job links, activity log).
- **Recruiter Emails**: HR people first, then team inboxes; preview the researched email, create Gmail drafts, track what was sent.
- **All Fetched Jobs**: every job any scan saw, including the reason each rejected one was filtered out.
- **My Applications**: application history synced from Gmail.
- **Companies**: the registry (UK Companies House tech firms, sponsors from all four registers, employers learned from feeds).
- **Gmail & Scheduler**: Gmail sync and the daily scan schedule.

The header shows sponsor counts per register (UK / NL / IE / CA), boards scanned, jobs added today and the last
scan's fetched → matched → new funnel.

---

## How a scan works

```
Scan + Discover
 ├─ employer boards (JSON ATS APIs + Workday)     ─┐
 ├─ public feeds (see below)                       │  all in parallel
 ├─ discovery                                      │
 │   ├─ official sponsor lists (weekly refresh)    │
 │   ├─ job-site employers → companies             │
 │   ├─ homepage → careers page → ATS detection    │
 │   ├─ slug probe on every ATS platform           │
 │   ├─ careers-path probe (/careers, /jobs, ...)  │
 │   ├─ embedded-board probe                       │
 │   ├─ boards harvested from job links            │
 │   └─ recruiter emails (job ads + company sites) │
 ├─ sponsor research and structured lead sources ─┘
 ↓
newly found boards are scanned in the same run
 ↓
deterministic filter → dedupe/merge twins → vacancy verification → SQLite
 ↓
dashboard + auto-apply queue
```

**Public feeds:** Adzuna (UK, DE, NL, FR, ES, IT, PL, BE, AT, CH, SG, CA, AU, NZ), Arbeitnow, Jooble, Reed (optional),
Gradcracker, Bright Network, GitHub new-grad lists, TokyoDev, Japan Dev, Relocate.me, Landing.jobs, MyCareersFuture
(Singapore), Job Bank (Canada), Berlin Startup Jobs, Y Combinator Work at a Startup, Wanted (South Korea), community
trackers, and public lead sources such as [Sponsor Scout](https://github.com/Advith023/sponsor-live-jobs),
[AI Expat Jobs](https://aiexpatjobs.com/) ([CC BY 4.0](https://creativecommons.org/licenses/by/4.0/)),
[Debut](https://debut.careers/graduate-jobs/), [BCU Computing Society](https://www.bcucompsoc.com/opportunities?type=GRADUATE)
and [Greenwich GradJobs](https://www.gregradjobs.co.uk/). Optional Brave Search and public Instagram reels add
indexed hiring leads; unresolved ones show up as *Hiring lead · needs a vacancy link*.

**Discovery queue order:** employers seen on job sites first (they are actively hiring in the target region), then
registered sponsors, then the rest. A single broken website can no longer stop a discovery batch.

**Daily schedule:** a scan runs automatically each morning (time set in `.env`). Research scans run between them
until the daily target of new matching vacancies is met.

---

## Application workflow

The repository contains two ways to apply.

1. **Built-in filler** (`backend/autoapply/`): a Playwright agent with form reading, an answer guard, account
   handling, email-code verification, recovery and step photos. It is **off by default** (`AUTO_APPLY_SCHEDULE=0`).
2. **Antigravity workflow** (currently used): Gemma prepares, the agent only fills forms.
   - `tools/agy_apply.py next`: hands out one prepared job (eligibility, research and cover letter already done).
     A pool keeps several jobs ready in parallel: one local Gemma worker and two cloud Gemma workers.
   - `answers`, `done`, `skip`, `needs-me`, `status`: every job ends in exactly one of these, and the dashboard
     updates straight away.
   - `ANTIGRAVITY-APPLY-PROMPT.template.md`: the full operating prompt for the agent (fill in your own details).
   - `tools/upload_approver.py`: a rule-based macOS Accessibility helper that approves the agent's "Allow upload"
     cards **only** for the application documents (CV, cover letter, transcript), and leaves anything else for the user.
   - `tools/colab_bundle.py` and `tools/colab_worker.py`: optionally move cover-letter preparation for the whole
     queue to a Google Colab GPU (same pipeline; gpt-oss-120b on an 80 GB GPU, Gemma 31B otherwise), then import
     the results into the ready pool.

### Honesty rules built into the pipeline

- Answers must agree with the answer bank (`backend/autoapply/guard.py`). The guard rejects invented experience,
  contacts, referees or grades.
- Questions on AI tool use are never answered falsely; those jobs are skipped.
- Language questions use only the languages in the answer bank.
- Salary answers use the job country's line in the answer bank and never go below that country's visa minimum.
- Recruiter emails go only to addresses the employer published, are researched first, name a role only if it is
  confirmed open, and are created as **drafts**. The user sends them.
- CAPTCHAs, passwords and verification codes are always left to the user.

---

## Setup

Requirements: macOS or Linux, Python 3.11+ (or [`uv`](https://github.com/astral-sh/uv)), Node 18+ (only to rebuild
the dashboard), Google Chrome, and [Ollama](https://ollama.com) with a Gemma model for the AI features.

```bash
git clone https://github.com/Dhinesh0906/uk-job-radar.git
cd uk-job-radar
cp .env.example .env              # then fill in what you use (see below)
(cd frontend && npm install && npm run build)
ollama pull gemma4:31b-it-qat     # or set LOCAL_OLLAMA_MODEL to another Gemma
./run.sh                          # creates .venv, installs requirements, starts the server
```

Open `http://127.0.0.1:8787`. To run it as a background service on macOS, use `scripts/install_launchd.sh`.

### Your own data (never committed)

| Path | Contents |
|---|---|
| `.env` | API keys (Adzuna, Jooble, Reed, Brave), Gmail address and app password, Ollama settings, schedule |
| `data/uk_jobs.db` | SQLite database: companies, jobs, applications, answer bank, recruiter contacts, scan history |
| `data/documents/` | CVs, transcript, cover-letter template (paths are set in the answer bank) |
| `data/secrets/` | e.g. `gemini_keys.txt` (one Gemini API key per line, used for cloud Gemma) |
| `data/uk_sponsors.csv`, Companies House CSV | inputs for the UK registry (`backend/registry_builder.py`) |
| `ANTIGRAVITY-APPLY-PROMPT.md` | your filled-in copy of the template prompt |

Fill in the **Answer Bank** page in the dashboard (personal details, education, visa, salary by country, writing
material, things the bot must never claim). Everything the bot writes is checked against it.

### Configuration (`.env`)

See `.env.example`. The main settings:
`OLLAMA_BASE_URL`, `LOCAL_OLLAMA_MODEL`, `UK_RADAR_PORT`, `DAILY_SCAN_HOUR_IST`, `ADZUNA_APP_ID` / `ADZUNA_APP_KEY`,
`JOOBLE_API_KEY`, `REED_API_KEY`, `GMAIL_ADDRESS` / `GMAIL_APP_PASSWORD` (a Google app password), `BRAVE_SEARCH_API_KEY`,
`AUTO_APPLY_SCHEDULE` (0 keeps the built-in filler paused).

---

## Project layout

```
backend/
  server.py              FastAPI app, scheduler, all API endpoints
  db.py                  SQLite schema, helpers, name normalisation
  filter_rules.py        deterministic role / seniority / location / sponsorship filter
  geo.py                 target-country detection
  registry_builder.py    UK Companies House + sponsor register import
  intl_sponsors.py       NL / IE / CA official sponsor lists
  recruiter_contacts.py  published HR/recruiter emails, company research, Gmail drafts
  answer_bank.py         the candidate's answers (catalogue + storage)
  gmail_sync.py          application history from Gmail
  llm_scorer.py          optional LLM fit scoring
  scrapers/              orchestrator, ATS fetchers, Workday, feeds, discovery, slug probe,
                         embedded boards, link resolution, vacancy identity, site crawler
  autoapply/             preparation (context, eligibility, research, cover letter),
                         LLM routing (local / cloud Gemma), markets & salaries, guard, filler agent
  tests/                 pytest suite
frontend/                React + Vite + Tailwind dashboard
tools/                   agy_apply.py, upload_approver.py, colab_bundle.py, colab_worker.py
scripts/                 maintenance and one-off jobs (launchd install, link resolution, sweeps)
```

## Tests

```bash
.venv/bin/python -m pytest -q backend/tests
```

## Limitations

- Many sponsor registers cover every sector, so discovery also checks non-tech employers; their jobs are then filtered out.
- JavaScript-only careers sites show little to the crawler, though any job board they link is still found.
- Free cloud LLM tiers have daily limits; local Gemma is the fallback.
- Australia and New Zealand publish no downloadable sponsor list, and most other target countries have no sponsor licence at all (any employer can hire), so those rely on job boards and discovery.
