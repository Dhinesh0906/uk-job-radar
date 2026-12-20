# UK Job Radar Auto Apply

## Operating mode

Open [the local dashboard](http://127.0.0.1:8787) and select **Auto Apply**. The indicator shows whether automatic runs are enabled. The delivery controls can send real applications even when the scheduler is paused.

- `AUTO_APPLY_SCHEDULE=0` pauses the application scheduler. Scans and discovery are independent.
- With the scheduler enabled, launchd runs the service when the Mac is awake and logged in. The scheduler respects the daily cap, cooldown, queue and model availability.
- The dashboard's review option pauses before advancing a form, submitting it or sending a draft. Create an empty `APPROVE` or `ABORT` file in the current run folder. Each approval is consumed once. Review mode may already have entered details and uploaded documents.
- To disable application emails separately, set `AUTO_APPLY_EMAIL_APPLICATIONS=0`. The daily summary uses `AUTO_APPLY_EMAIL_REPORT`.
- Settings live in `.env`. Before restarting the server, check that no scan, discovery or application run is active. Use `launchctl kickstart -k gui/$(id -u)/com.ukjobradar.server` only when idle.

## How a run works

1. The filler checks the application history, imported tracker, country, job eligibility and saved salary rules. Local Gemma handles eligibility, selects company research from search results and prepares the cover letter. Missing search results leave the job description and applicant materials as evidence.
2. Gemini chooses the application link and each subsequent browser action. It receives masked screenshots, field descriptions, selected candidate information and relevant background. Playwright executes checked instructions. Masking reduces exposure and does not guarantee anonymity. The filler stops the batch when a required model is unavailable.
3. Every decision is checked against the current page. A change triggers another observation. Form values are read back. The filler checks newly visible fields and uses a separate Gemini review before delivery. It can stop for missing facts, employer-specific declarations, CAPTCHA or an unverified destination.
4. Email delivery requires a verified employer route, a reviewed draft, the CV and the cover letter. Gmail acceptance confirms dispatch only. A web submission requires positive receipt text and Gemini verification. If delivery has started and receipt is uncertain, check the employer portal and email before any further action.

## Applicant information

The shared Answer Bank remains the source for contact details, documents and country pay ranges. `data/filler_profile.json` holds personal corrections for this applicant only. Keep it private when moving the project. Do not reuse these settings for another applicant. Current work permission, sponsorship needs, home country and residence status are separate. Employer-specific approvals are restricted to a single application. A missing numeric pay floor cannot be invented. The current Malaysia entry needs confirmation before applying.

## Recovery during a live run

The filler sends Gemini a fresh masked screenshot, the failed action and a short diagnosis. Each available repair belongs to the current screenshot. Gemini can inspect a field, bring it into view, type an approved value using keystrokes, search a list, select a verified location or decline optional cookies. The browser checks the current form again before each action. A rerender invalidates old action IDs.

A typed search is incomplete until the selected option can be read back. Where a site stores a separate location record, both values must agree. Gemini can leave an optional profile detail blank after two failed writes only if it is still empty and has never been required. An unverified prefill or attachment still blocks delivery.

The bot stops after six consecutive rejected decisions or ten unsuccessful recovery decisions. A CAPTCHA, missing mandatory fact, unapproved declaration or uncertain send may require review. A pending send is never repeated. The scheduler stays independent from a one-time web batch.

The local run API includes `repair_decisions` and `verified_repairs` for each attempt with a progress record. Check `steps.json` and the masked screenshots for the action and its outcome. A repair is separate from a confirmed application.

## Evidence and troubleshooting

- In **Run history**, open **View Gemini photos** for masked images. Images are restricted to the local dashboard. Older step images expire after 21 days. Web receipt images and submission logs are retained.
- Each `data/apply_runs/<job>-<timestamp>/` contains private logs, verification counts, review information and any delivery journal. A pending `submission.json` blocks a blind retry. Preserve it even if the browser closed.
- The local service exposes [schedule](http://127.0.0.1:8787/api/auto-apply/schedule), [recent runs](http://127.0.0.1:8787/api/auto-apply/runs) and [missing facts](http://127.0.0.1:8787/api/auto-apply/missing-facts). Reports are under `data/reports/`. Protect the database, browser profile and `data/secrets/` with the project.
- Run the regression suite with `.venv/bin/python -m pytest -q` in an isolated project copy. Verify changes on real public forms without entering personal data or submitting. A full live delivery requires specific authorisation and a duplicate check.
