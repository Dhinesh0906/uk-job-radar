"""Gemini (Google AI Studio free tier) for the browser agent and the visual pre-submit check.

Every request is counted in data/logs/gemini_usage.jsonl (per job), so we can see how many applications
one key covers. A per-minute limit (429) is waited out; when the key's DAILY quota is used up,
QuotaExhausted is raised and the run stops instead of burning jobs (no local-model fallback, by request).
"""

from __future__ import annotations

import base64
import json
import os
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

import httpx

from backend.config import DATA_DIR

# Fastest first; a busy (503) model falls through to the next one. All Gemini — no local fallback.
# Fast Lite models for ordinary steps (~2-5s); the smarter, slower Flash/Hydrogen models only when the
# agent is stuck. A busy model (503) answers instantly, so falling through the list is cheap.
MODELS = [
    m.strip()
    for m in os.getenv(
        "GEMINI_AGENT_MODELS",
        "gemini-3.5-flash-lite,gemini-3.1-flash-lite,gemini-flash-lite-latest,gemini-3.5-flash",
    ).split(",")
    if m.strip()
]
SMART_MODELS = [
    m.strip()
    for m in os.getenv(
        "GEMINI_SMART_MODELS", "gemini-3.5-flash,gemini-3.7-flash,gemini-4-hydrogen,gemini-3.5-flash-lite"
    ).split(",")
    if m.strip()
]


def _gemini_name(name: str) -> bool:
    return bool(re.fullmatch(r"gemini-[a-z0-9.-]+", name))


MODELS[:] = list(dict.fromkeys(m for m in MODELS if _gemini_name(m)))
SMART_MODELS[:] = list(dict.fromkeys(m for m in SMART_MODELS if _gemini_name(m)))
MODEL = MODELS[0] if MODELS else ""
_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
USAGE_LOG = DATA_DIR / "logs" / "gemini_usage.jsonl"
KEYS_FILE = DATA_DIR / "secrets" / "gemini_keys.txt"
STATE_FILE = DATA_DIR / "secrets" / "gemini_key_state.json"
CURRENT_JOB: dict[str, Any] = {"job_id": None}


class Unavailable(BaseException):
    """Stop the batch if the configured Gemini service cannot respond."""


class QuotaExhausted(Unavailable):  # not Exception: the many "keep going" handlers must not swallow it
    pass


# ---- key pool with the exhaustion method --------------------------------------------------------
# Use keys in order. A key that is rate limited / out of quota / invalid is marked exhausted and the
# next one is used. When EVERY key is exhausted, all marks are reset and it starts again from key 1;
# if a whole fresh pass still fails on quota, the run stops (QuotaExhausted).


def _keys() -> list[str]:
    keys: list[str] = []
    if KEYS_FILE.exists():
        keys = [k.strip() for k in KEYS_FILE.read_text().split() if k.strip()]
    env = os.getenv("GEMINI_API_KEY", "").strip()
    if env and env not in keys:
        keys.insert(0, env)
    return keys


def _load_state() -> dict:
    try:
        return json.loads(STATE_FILE.read_text())
    except Exception:
        return {"index": 0, "exhausted": {}}


def _save_state(state: dict) -> None:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(json.dumps(state))
    os.chmod(STATE_FILE, 0o600)


def _key_id(key: str) -> str:
    return key[:6] + "…" + key[-4:]


def enabled() -> bool:
    return bool(_keys())


def _record(status: int, usage: dict, seconds: float, model: str, key: str) -> None:
    USAGE_LOG.parent.mkdir(parents=True, exist_ok=True)
    with USAGE_LOG.open("a") as f:
        f.write(
            json.dumps(
                {
                    "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                    "job_id": CURRENT_JOB["job_id"],
                    "model": model,
                    "key": _key_id(key),
                    "status": status,
                    "in": usage.get("promptTokenCount"),
                    "out": usage.get("candidatesTokenCount"),
                    "sec": round(seconds, 1),
                }
            )
            + "\n"
        )


def _parse(data: dict) -> dict[str, Any]:
    parts = ((data.get("candidates") or [{}])[0].get("content") or {}).get("parts") or []
    text = "".join(p.get("text", "") for p in parts if not p.get("thought"))
    try:
        return json.loads(text)
    except Exception:
        m = re.search(r"\{.*\}", text, re.S)
        return json.loads(m.group(0)) if m else {}


def text_json(prompt: str, *, smart: bool = True) -> dict[str, Any]:
    """Text-only JSON call through the same key pool (used by the pre-submit auditor)."""
    return vision_json(prompt, None, smart=smart, max_wait_sec=90)


def _retry_delay(err: dict) -> float:
    for d in err.get("details", []) or []:
        if "retryDelay" in d:
            m = re.match(r"([\d.]+)s", str(d["retryDelay"]))
            if m:
                return float(m.group(1))
    return 60.0


_DEAD_MODELS: set[str] = set()  # 404 for this API version: retired/unknown — skipped for this process
_PT = ZoneInfo("America/Los_Angeles")


def _until_daily_reset() -> str:
    """Google's free-tier daily quota resets at midnight Pacific time."""
    now_pt = datetime.now(_PT)
    nxt = (now_pt + timedelta(days=1)).replace(hour=0, minute=1, second=0, microsecond=0)
    return nxt.astimezone(timezone.utc).isoformat(timespec="seconds")


def _in(seconds: float) -> str:
    return (datetime.now(timezone.utc) + timedelta(seconds=seconds)).isoformat(timespec="seconds")


def _is_resting(state: dict, key: str) -> bool:
    until = state.get("exhausted", {}).get(_key_id(key))
    if not until:
        return False
    try:
        return datetime.fromisoformat(until) > datetime.now(timezone.utc)
    except Exception:
        return False


def keys_available() -> bool:
    """Is at least one key usable right now (not resting after a rate/quota limit)?"""
    state = _load_state()
    return any(not _is_resting(state, k) for k in _keys())


def _discover_models(key: str) -> None:
    """If Google retired the configured models, switch to whatever Flash/Flash-Lite models exist now."""
    try:
        r = httpx.get(
            "https://generativelanguage.googleapis.com/v1beta/models",
            params={"pageSize": 200},
            headers={"x-goog-api-key": key},
            timeout=20,
        )
        names = [
            m["name"].split("/", 1)[1]
            for m in r.json().get("models", [])
            if "generateContent" in m.get("supportedGenerationMethods", [])
        ]
    except Exception:
        return
    usable = [
        n
        for n in names
        if _gemini_name(n) and "flash" in n and not re.search(r"tts|image|omni|audio|live|embed|banana", n)
    ]
    usable.sort(key=lambda n: [int(x) if x.isdigit() else 0 for x in re.findall(r"\d+", n)], reverse=True)
    lite = [n for n in usable if "lite" in n and n not in _DEAD_MODELS]
    full = [n for n in usable if "lite" not in n and n not in _DEAD_MODELS]
    if lite or full:
        MODELS[:] = (lite[:3] + full[:1]) or full[:3]
        SMART_MODELS[:] = (full[:3] + lite[:1]) or lite[:3]


def vision_json(
    prompt: str,
    image_png: bytes | None,
    *,
    max_wait_sec: float = 900,
    smart: bool = False,
    tool_names: tuple[str, ...] = (),
) -> dict[str, Any]:
    keys = _keys()
    if not keys:
        raise QuotaExhausted("no Gemini keys configured")
    parts: list[dict[str, Any]] = [{"text": prompt}]
    if image_png:
        parts.append(
            {
                "inline_data": {
                    "mime_type": "image/jpeg" if image_png[:2] == b"\xff\xd8" else "image/png",
                    "data": base64.b64encode(image_png).decode(),
                }
            }
        )
    body = {
        "contents": [{"parts": parts}],
        "generationConfig": {"responseMimeType": "application/json", "temperature": 0.1},
    }
    if tool_names:
        if any(not re.fullmatch(r"p\d+t\d+", name) for name in tool_names):
            raise ValueError("Invalid ephemeral tool name")
        body["generationConfig"]["responseSchema"] = {
            "type": "OBJECT",
            "properties": {"tool": {"type": "STRING", "enum": list(tool_names)}},
            "required": ["tool"],
        }
    state = _load_state()
    state.setdefault("exhausted", {})
    deadline = time.monotonic() + max_wait_sec
    while time.monotonic() < deadline:
        live = [i for i in range(len(keys)) if not _is_resting(state, keys[i])]
        if not live:
            # Every key is resting. Per-minute limits clear quickly: wait for the soonest key. Daily
            # quotas don't: stop the run (the scheduler tries again after the reset).
            soonest = min(datetime.fromisoformat(state["exhausted"][_key_id(k)]) for k in keys)
            wait = (soonest - datetime.now(timezone.utc)).total_seconds()
            if wait <= 120 and time.monotonic() + wait + 1 < deadline:
                time.sleep(max(1.0, wait + 1))
                continue
            _save_state(state)
            raise QuotaExhausted(
                f"all {len(keys)} Gemini keys are out of quota until {soonest.isoformat(timespec='minutes')}"
            )
        idx = state.get("index", 0) if state.get("index", 0) in live else live[0]
        key = keys[idx]
        models = [m for m in (SMART_MODELS if smart else MODELS) if m not in _DEAD_MODELS]
        if not models:
            _discover_models(key)
            models = [m for m in (SMART_MODELS if smart else MODELS) if m not in _DEAD_MODELS]
            if not models:
                raise RuntimeError("Gemini: none of the configured models exist any more")
        busy_models = 0
        moved_key = False
        for model in models:
            t0 = time.monotonic()
            if t0 >= deadline:
                break
            try:
                r = httpx.post(
                    _URL.format(model=model),
                    headers={"x-goog-api-key": key},
                    json=body,
                    timeout=max(1, min(20, deadline - t0)),
                )
            except httpx.TimeoutException:
                _record(0, {}, time.monotonic() - t0, model, key)
                busy_models += 1
                continue
            except httpx.HTTPError:
                _record(-1, {}, time.monotonic() - t0, model, key)
                busy_models += 1  # network blip: treat like a busy model
                continue
            try:
                data = r.json() if r.content else {}
            except ValueError:
                data = {}
            _record(r.status_code, data.get("usageMetadata") or {}, time.monotonic() - t0, model, key)
            if r.status_code == 200:
                state["index"] = idx
                _save_state(state)
                return _parse(data)
            err = data.get("error") or {}
            msg = json.dumps(err).lower()
            if r.status_code in (500, 502, 503, 504):
                busy_models += 1  # this model is overloaded: try the next model on the same key
                continue
            if r.status_code == 404:
                _DEAD_MODELS.add(model)  # retired / unknown model
                continue
            if r.status_code == 429:
                daily = "perday" in msg or "per_day" in msg or "per day" in msg or "daily" in msg
                state["exhausted"][_key_id(key)] = (
                    _until_daily_reset() if daily else _in(_retry_delay(err) + 2)
                )
            elif r.status_code in (401, 403) or (
                r.status_code == 400 and ("api key" in msg or "api_key" in msg)
            ):
                state["exhausted"][_key_id(key)] = _in(24 * 3600)  # invalid / disabled key
            else:
                raise RuntimeError(f"Gemini HTTP {r.status_code}: {err.get('message', '')[:200]}")
            state["index"] = (idx + 1) % len(keys)
            _save_state(state)
            moved_key = True
            break
        if not moved_key and busy_models:
            time.sleep(
                max(0, min(6, deadline - time.monotonic()))
            )  # every model busy on this key: brief pause, then retry
    raise RuntimeError("Gemini: no answer within the time limit (models busy)")


def usage_summary() -> dict[str, Any]:
    """Requests per job and per day from the usage log."""
    per_job: dict[str, int] = {}
    per_day: dict[str, int] = {}
    if USAGE_LOG.exists():
        for line in USAGE_LOG.read_text().splitlines():
            try:
                row = json.loads(line)
            except Exception:
                continue
            per_job[str(row.get("job_id"))] = per_job.get(str(row.get("job_id")), 0) + 1
            per_day[row["at"][:10]] = per_day.get(row["at"][:10], 0) + 1
    return {"per_job": per_job, "per_day": per_day}
