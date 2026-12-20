"""Preparation only: Gemma for research, eligibility and cover letters.

Local Gemma (Ollama) by default. A thread can switch to cloud Gemma, the same open model served free by
Google's Gemini API with the project's keys, via use_cloud(), so several jobs can be prepared in parallel
(tools/agy_apply.py). A cloud call that keeps failing falls back to local Gemma."""

from __future__ import annotations

import json
import re
from typing import Any
from urllib.parse import urlsplit

import httpx

from backend.config import OLLAMA_BASE_URL, OLLAMA_MODEL


import random
import threading
import time

_THREAD = threading.local()
# 26B (mixture-of-experts) first: far more available on the free tier than 31B, and much faster.
CLOUD_MODELS = ("gemma-4-26b-a4b-it", "gemma-4-26b-a4b-it", "gemma-4-31b-it")


def use_cloud(on: bool = True) -> None:
    """Route this thread's Gemma calls to cloud Gemma (Gemini API free tier)."""
    _THREAD.cloud = on


def _cloud_chat(prompt: str, *, want_json: bool, max_tokens: int) -> str | None:
    """Same Gemma family in the cloud. Rotates keys and both models through 'high demand' errors;
    returns None after ~3 minutes of failures so the caller uses local Gemma instead."""
    from backend.autoapply.gemini import _keys

    keys = _keys()
    if not keys:
        return None
    text = prompt + ("\n\nRespond with valid JSON only." if want_json else "")
    deadline = time.monotonic() + getattr(_THREAD, "cloud_wait", 180)
    attempt = 0
    while time.monotonic() < deadline:
        key = random.choice(keys)
        model = CLOUD_MODELS[attempt % len(CLOUD_MODELS)]
        attempt += 1
        try:
            r = httpx.post(
                f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
                params={"key": key},
                json={"contents": [{"role": "user", "parts": [{"text": text}]}],
                      "generationConfig": {"temperature": 0.35, "maxOutputTokens": max_tokens + 2048}},
                timeout=150,
            )
        except httpx.HTTPError:
            time.sleep(2)
            continue
        if r.status_code == 200:
            parts = ((r.json().get("candidates") or [{}])[0].get("content") or {}).get("parts") or []
            out = "".join(p.get("text", "") for p in parts if not p.get("thought"))
            if out.strip():
                return out
        time.sleep(min(1 + attempt // 3, 5))  # 503 high demand / 429 quota: try another key/model
    return None


class PreparationUnavailable(RuntimeError):
    """Stop the batch when the configured local model is unavailable."""


def _extract_json(raw: str) -> Any:
    text = (raw or "").strip()
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text)
    try:
        return json.loads(text)
    except Exception:
        m = re.search(r"\{.*\}", text, re.DOTALL)
        if m:
            return json.loads(m.group(0))
        raise


def chat(prompt: str, *, want_json: bool = False, max_tokens: int = 1800, timeout: float = 300.0) -> str:
    if getattr(_THREAD, "cloud", False):
        out = _cloud_chat(prompt, want_json=want_json, max_tokens=max_tokens)
        if out:
            return out
    url = urlsplit(OLLAMA_BASE_URL)
    if (
        url.hostname not in {"localhost", "127.0.0.1", "::1"}
        or url.scheme not in {"http", "https"}
        or url.username
        or url.password
        or url.query
        or url.fragment
        or url.path.strip("/")
        or not re.fullmatch(r"(?:gemma|gpt-oss)[0-9a-z_.:-]*", OLLAMA_MODEL, re.I)  # gpt-oss only on Colab's big GPUs
        or "cloud" in OLLAMA_MODEL.lower()
    ):
        raise PreparationUnavailable("Application preparation requires local Gemma")
    r = httpx.post(
        f"{OLLAMA_BASE_URL.rstrip('/')}/api/chat",
        json={
            "model": OLLAMA_MODEL,
            "messages": [{"role": "user", "content": prompt}],
            "stream": False,
            # gpt-oss always reasons; "low" keeps it quick. Gemma answers directly.
            "think": "low" if OLLAMA_MODEL.lower().startswith("gpt-oss") else False,
            **({"format": "json"} if want_json else {}),
            "options": {"temperature": 0.35, "num_predict": max_tokens, "num_ctx": 16384},
        },
        timeout=timeout,
        trust_env=False,
    )
    r.raise_for_status()
    content = (r.json().get("message") or {}).get("content")
    if not content:
        raise ValueError("Empty Gemma response")
    return content


def chat_json(prompt: str, **kwargs: Any) -> Any:
    for attempt in range(3):
        try:
            response = _extract_json(chat(prompt, want_json=True, **kwargs))
            if isinstance(response, dict):
                return response
        except httpx.ConnectError as exc:
            from backend import ollama_lifecycle

            if attempt == 0 and ollama_lifecycle.ensure_running():
                continue
            raise PreparationUnavailable("Local Gemma is offline") from exc
        except httpx.HTTPError as exc:
            raise PreparationUnavailable("Local Gemma request failed") from exc
        except ValueError:
            continue
    raise PreparationUnavailable("Local Gemma returned invalid JSON")
