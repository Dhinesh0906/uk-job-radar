"""Ollama Cloud (gemma4:31b-cloud) 11-key exhaustion-rotating scorer + local Ollama fallback."""

from __future__ import annotations

import asyncio
from datetime import date
import json
import os
import re
import threading
import time
from pathlib import Path
from typing import Any

import httpx

from backend.config import (
    CANDIDATE_PROFILE,
    OLLAMA_BASE_URL,
    OLLAMA_CLOUD_MODEL,
    OLLAMA_CLOUD_URL,
    OLLAMA_KEYS_FILE,
    OLLAMA_MODEL,
    OLLAMA_TIMEOUT_SEC,
)


def load_ollama_cloud_keys(keys_file: Path | None = None) -> list[str]:
    """Load unique Ollama Cloud API keys from OLLAMA_API_KEYS env var or the 11-key ollama.env file."""
    keys: list[str] = []
    env_raw = os.getenv("OLLAMA_API_KEYS", "").strip()
    if env_raw:
        for tok in env_raw.replace("\n", ",").split(","):
            t = tok.strip()
            if len(t) > 20 and "." in t and t not in keys:
                keys.append(t)

    target = keys_file or OLLAMA_KEYS_FILE
    if target.exists():
        raw = target.read_text(encoding="utf-8", errors="replace")
        for tok in raw.replace("\n", ",").split(","):
            t = tok.strip()
            if "=" in t:
                t = t.split("=", 1)[1].strip()
            if len(t) > 20 and "." in t and t not in keys:
                keys.append(t)
    return keys


# 401 (revoked) / 402 (no credits) / 403 won't fix themselves within a scan, so such keys sit out
# for a cooldown instead of being retried on every job; 429/timeouts are normal rotation.
DEAD_KEY_STATUSES = frozenset({"http_401", "http_402", "http_403"})
DEAD_KEY_COOLDOWN_SEC = float(os.getenv("OLLAMA_DEAD_KEY_COOLDOWN_SEC", str(6 * 3600)))


class OllamaCloudKeyPool:
    """Thread-safe key pool: move to next key on exhaustion; reset ring when all exhausted.

    Keys that are dead (revoked / out of credit) are parked for ``DEAD_KEY_COOLDOWN_SEC`` and
    don't take part in the ring; when every key is dead the pool reports no key at all so the
    scorer goes straight to local Ollama.
    """

    def __init__(self, keys: list[str]):
        self.keys = list(keys)
        self.idx = 0
        self.exhausted: set[int] = set()
        self.dead_until: dict[int, float] = {}
        self.last_status_by_idx: dict[int, str] = {}
        self.cycles_completed = 0
        self.lock = threading.Lock()

    def _live_indices(self) -> list[int]:
        now = time.time()
        for i, until in list(self.dead_until.items()):
            if until <= now:
                del self.dead_until[i]
        return [i for i in range(len(self.keys)) if i not in self.dead_until]

    def has_live_keys(self) -> bool:
        with self.lock:
            return bool(self._live_indices())

    def next_key(self) -> tuple[int, str] | None:
        if not self.keys:
            return None
        with self.lock:
            live = self._live_indices()
            if not live:
                return None
            if all(i in self.exhausted for i in live):
                # Full ring exhausted -> reset all and start from index 0
                self.exhausted.clear()
                self.idx = 0
                self.cycles_completed += 1
            n = len(self.keys)
            for offset in range(n):
                candidate = (self.idx + offset) % n
                if candidate in live and candidate not in self.exhausted:
                    self.idx = (candidate + 1) % n
                    return candidate, self.keys[candidate]
            return None

    def mark_exhausted(self, key_index: int, reason: str) -> bool:
        """Mark a key exhausted; returns True if all keys were exhausted and ring was reset."""
        with self.lock:
            self.last_status_by_idx[key_index] = reason
            if reason in DEAD_KEY_STATUSES:
                self.dead_until[key_index] = time.time() + DEAD_KEY_COOLDOWN_SEC
                self.exhausted.discard(key_index)
            else:
                self.exhausted.add(key_index)
            live = self._live_indices()
            if live and all(i in self.exhausted for i in live):
                self.exhausted.clear()
                self.idx = 0
                self.cycles_completed += 1
                return True
            return False

    def mark_ok(self, key_index: int) -> None:
        with self.lock:
            self.last_status_by_idx[key_index] = "ok"

    def status(self) -> dict[str, Any]:
        with self.lock:
            live = self._live_indices()
            return {
                "total_keys": len(self.keys),
                "available_keys": len([i for i in live if i not in self.exhausted]),
                "exhausted_keys": len([i for i in live if i in self.exhausted]),
                "dead_keys": len(self.dead_until),
                "cycles_completed": self.cycles_completed,
                "key_states": {
                    f"key_{i+1}": (
                        f"{self.last_status_by_idx.get(i, 'dead')} (paused)" if i in self.dead_until
                        else self.last_status_by_idx.get(i, "ready")
                    )
                    for i in range(len(self.keys))
                },
            }


_POOL: OllamaCloudKeyPool | None = None
_POOL_LOCK = threading.Lock()
_LOCAL_OLLAMA_SEM = asyncio.Semaphore(1)


def get_cloud_key_pool() -> OllamaCloudKeyPool:
    global _POOL
    if _POOL is not None:
        return _POOL
    with _POOL_LOCK:
        if _POOL is None:
            _POOL = OllamaCloudKeyPool(load_ollama_cloud_keys())
        return _POOL


def check_ollama_health() -> dict[str, Any]:
    pool = get_cloud_key_pool()
    pool_info = pool.status()
    local_ok = False
    local_models: list[str] = []
    local_err = ""
    try:
        r = httpx.get(f"{OLLAMA_BASE_URL}/api/tags", timeout=1.5)
        if r.status_code == 200:
            local_ok = True
            local_models = [m.get("name", "") for m in r.json().get("models", [])]
    except Exception as exc:
        local_err = str(exc)

    return {
        "cloud_model": OLLAMA_CLOUD_MODEL,
        "cloud_pool": pool_info,
        "local_reachable": local_ok,
        "local_model": OLLAMA_MODEL,
        "local_models": local_models,
        "local_error": local_err,
        "reachable": bool(pool_info["available_keys"] > 0 or local_ok),
        "model": OLLAMA_CLOUD_MODEL if pool_info["available_keys"] > 0 else OLLAMA_MODEL,
        "models": local_models,
    }


def _extract_json(raw: str) -> dict[str, Any] | None:
    text = (raw or "").strip()
    if not text:
        return None
    try:
        return json.loads(text)
    except Exception:
        pass
    m = re.search(r"\{.*\}", text, re.DOTALL)
    if m:
        try:
            return json.loads(m.group(0))
        except Exception:
            return None
    return None


def _build_prompt(job: dict[str, Any]) -> str:
    desc = (job.get("description") or "")[:3200]
    return f"""You are a precise UK early-career technical recruiter evaluating job fit.
TODAY'S DATE: {date.today().isoformat()} (so May 2027 graduation is upcoming in ~5 months; 2027 / Summer 2027 / Autumn 2027 graduate cohorts fit directly).
CANDIDATE:
- Name: {CANDIDATE_PROFILE['name']}
- Degree: {CANDIDATE_PROFILE['degree']}, graduating {CANDIDATE_PROFILE['graduation']}
- Visa need: {CANDIDATE_PROFILE['location']}
- Resume 1 (Applied AI): {CANDIDATE_PROFILE['resumes']['Applied AI']}
- Resume 2 (Backend): {CANDIDATE_PROFILE['resumes']['Backend']}
- Recognition: {CANDIDATE_PROFILE['achievements']}

JOB POSTING:
- Company: {job.get('company_name')} (UK Licensed Sponsor in registry: {bool(job.get('is_uk_sponsor_company'))})
- Title: {job.get('title')}
- Location: {job.get('location')}
- Pre-check sponsorship signal: {job.get('sponsorship_signal')}
- Pre-check assessment warning: {job.get('assessment_warning_text') or 'None'}
- Description:
{desc or '(Description unavailable from board listing; infer carefully from title/location/company only.)'}

Return ONLY valid JSON with these exact keys:
{{
  "fit_score": <integer 0-100>,
  "sponsorship_verdict": "explicit_yes" | "licensed_sponsor" | "unknown" | "explicit_no",
  "grad_2027_fit": "yes" | "unclear" | "mismatch",
  "assessment_warning": <boolean>,
  "assessment_warning_text": "<short string or empty>",
  "recommended_resume": "Applied AI" | "Backend",
  "summary": "<1 concise sentence on why this fits or doesn't>",
  "watchouts": "<1 concise sentence on risks: sponsorship, graduation date, tech stack gap, or in-person test>"
}}"""


def _parse_verdict(content: str, *, scored_via: str) -> dict[str, Any] | None:
    data = _extract_json(content)
    if not isinstance(data, dict):
        return None
    score = max(0, min(100, int(data.get("fit_score", 50))))
    verdict = data.get("sponsorship_verdict", "unknown")
    if verdict not in ("explicit_yes", "licensed_sponsor", "unknown", "explicit_no"):
        verdict = "unknown"
    grad_fit = data.get("grad_2027_fit", "unclear")
    if grad_fit not in ("yes", "unclear", "mismatch"):
        grad_fit = "unclear"
    resume = data.get("recommended_resume", "Backend")
    if resume not in ("Applied AI", "Backend"):
        resume = "Backend"
    return {
        "fit_score": score,
        "sponsorship_signal": verdict,
        "grad_2027_fit": grad_fit,
        "assessment_warning": bool(data.get("assessment_warning", False)),
        "assessment_warning_text": str(data.get("assessment_warning_text", ""))[:220],
        "recommended_resume": resume,
        "llm_summary": str(data.get("summary", ""))[:300],
        "llm_watchouts": str(data.get("watchouts", ""))[:300],
        "scored_via": scored_via,
    }


async def _call_ollama_cloud_async(
    client: httpx.AsyncClient,
    prompt: str,
    pool: OllamaCloudKeyPool,
    *,
    model: str = OLLAMA_CLOUD_MODEL,
) -> dict[str, Any] | None:
    n = len(pool.keys)
    if n == 0:
        return None
    for _ in range(n):
        picked = pool.next_key()
        if picked is None:
            return None
        key_idx, api_key = picked
        try:
            resp = await client.post(
                f"{OLLAMA_CLOUD_URL}/api/chat",
                headers={"Authorization": f"Bearer {api_key}"},
                json={
                    "model": model,
                    "messages": [{"role": "user", "content": prompt}],
                    "stream": False,
                    "options": {"temperature": 0.1, "num_predict": 420},
                },
                timeout=OLLAMA_TIMEOUT_SEC,
            )
            if resp.status_code == 200:
                msg = resp.json().get("message") or {}
                content = msg.get("content") or msg.get("thinking") or ""
                parsed = _parse_verdict(content, scored_via=f"{model}#key_{key_idx+1}")
                if parsed:
                    pool.mark_ok(key_idx)
                    return parsed
                pool.mark_exhausted(key_idx, "invalid_json")
            elif resp.status_code in (401, 402, 403, 429):
                pool.mark_exhausted(key_idx, f"http_{resp.status_code}")
            else:
                pool.mark_exhausted(key_idx, f"http_{resp.status_code}")
        except Exception as exc:
            pool.mark_exhausted(key_idx, type(exc).__name__)
    return None


async def _call_local_ollama_async(
    client: httpx.AsyncClient,
    prompt: str,
    *,
    model: str = OLLAMA_MODEL,
) -> dict[str, Any] | None:
    try:
        async with _LOCAL_OLLAMA_SEM:
            resp = await client.post(
                f"{OLLAMA_BASE_URL}/api/chat",
                json={
                    "model": model,
                    "messages": [{"role": "user", "content": prompt}],
                    "stream": False,
                    "think": False,
                    "options": {"temperature": 0.1, "num_predict": 420},
                },
                timeout=OLLAMA_TIMEOUT_SEC,
            )
        if resp.status_code != 200:
            return None
        msg = resp.json().get("message") or {}
        content = msg.get("content") or msg.get("thinking") or ""
        return _parse_verdict(content, scored_via=f"local:{model}")
    except Exception:
        return None


async def score_job_async(
    client: httpx.AsyncClient,
    job: dict[str, Any],
    *,
    prefer_cloud: bool = True,
    allow_local_fallback: bool = True,
) -> dict[str, Any] | None:
    prompt = _build_prompt(job)
    pool = get_cloud_key_pool()
    if prefer_cloud and pool.has_live_keys():
        res = await _call_ollama_cloud_async(client, prompt, pool)
        if res:
            return res
    if allow_local_fallback:
        return await _call_local_ollama_async(client, prompt)
    return None


async def score_jobs_parallel(
    jobs: list[dict[str, Any]],
    *,
    concurrency: int = 4,
    prefer_cloud: bool = True,
    allow_local_fallback: bool = True,
    on_scored: Any = None,
) -> int:
    """Score multiple jobs concurrently without holding any SQLite lock open."""
    if not jobs:
        return 0
    pool = get_cloud_key_pool()
    eff_conc = concurrency if (prefer_cloud and pool.has_live_keys()) else 1
    sem = asyncio.Semaphore(eff_conc)
    scored_count = 0

    async with httpx.AsyncClient() as client:
        async def _worker(job: dict[str, Any]) -> None:
            nonlocal scored_count
            async with sem:
                v = await score_job_async(
                    client,
                    job,
                    prefer_cloud=prefer_cloud,
                    allow_local_fallback=allow_local_fallback,
                )
                if v:
                    scored_count += 1
                    if on_scored is not None:
                        on_scored(job, v)

        await asyncio.gather(*(_worker(j) for j in jobs))
    return scored_count


def score_job_with_local_ollama(job: dict[str, Any], *, model: str | None = None) -> dict[str, Any] | None:
    """Synchronous single-job scorer (tries Cloud 11-key pool first, falls back to local)."""
    async def _run():
        async with httpx.AsyncClient() as client:
            return await score_job_async(client, job, prefer_cloud=True, allow_local_fallback=True)
    return asyncio.run(_run())
