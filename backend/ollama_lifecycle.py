"""Tie the local Ollama model to the main server's lifetime.

Startup: make sure `ollama serve` is reachable (start it if not) so scoring, Gmail sync and the
apply bot can use the local model. Shutdown: unload every loaded model, which ends Ollama's
`llama-server` runner and frees its ~20 GB of RAM. `ollama serve` itself (≈50 MB) stays up.
"""

from __future__ import annotations

import logging
import shutil
import subprocess
import time

import httpx

from backend.config import OLLAMA_BASE_URL

log = logging.getLogger("uk_radar.ollama")


def is_reachable(timeout: float = 2.0) -> bool:
    try:
        return httpx.get(f"{OLLAMA_BASE_URL}/api/tags", timeout=timeout).status_code == 200
    except Exception:
        return False


def ensure_running(wait_sec: float = 15.0) -> bool:
    if is_reachable():
        return True
    binary = shutil.which("ollama")
    if not binary:
        log.warning("Ollama is not installed; local model features will be unavailable")
        return False
    subprocess.Popen([binary, "serve"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    deadline = time.monotonic() + wait_sec
    while time.monotonic() < deadline:
        if is_reachable():
            log.info("Started ollama serve")
            return True
        time.sleep(0.5)
    log.warning("ollama serve did not come up within %.0fs", wait_sec)
    return False


def unload_all_models() -> list[str]:
    """Unload every model Ollama has in memory (stops llama-server); returns their names."""
    try:
        loaded = httpx.get(f"{OLLAMA_BASE_URL}/api/ps", timeout=3.0).json().get("models", [])
    except Exception:
        return []
    names = []
    for m in loaded:
        name = m.get("name") or m.get("model")
        try:
            httpx.post(f"{OLLAMA_BASE_URL}/api/generate", json={"model": name, "keep_alive": 0}, timeout=15.0)
            names.append(name)
        except Exception:
            log.warning("Could not unload %s", name)
    return names
