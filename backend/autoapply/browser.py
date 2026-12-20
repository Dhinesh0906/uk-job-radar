"""One long-lived Chrome window for the apply bot.

Chrome runs as its own process (dedicated profile, remote-debugging port) instead of being owned
by a bot run, so tabs the bot leaves open for the user ("needs you") survive after the bot moves
on or finishes. Each job connects, opens a NEW tab, and closes only that tab if it succeeded.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import time

import httpx

from backend.config import DATA_DIR

DEBUG_PORT = 9333
PROFILE_DIR = DATA_DIR / "chrome-apply-profile"
CDP_URL = f"http://127.0.0.1:{DEBUG_PORT}"


def chrome_running() -> bool:
    try:
        return httpx.get(f"{CDP_URL}/json/version", timeout=1.5).status_code == 200
    except Exception:
        return False


def ensure_chrome(wait_sec: float = 20.0) -> str:
    """Start the bot's Chrome window if it isn't open; returns the CDP endpoint."""
    if chrome_running():
        return CDP_URL
    chrome = os.getenv("UK_RADAR_CHROME")
    if not chrome:
        if sys.platform == "darwin":
            chrome = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
        elif sys.platform == "win32":
            chrome = os.path.join(
                os.getenv("PROGRAMFILES", r"C:\Program Files"),
                "Google",
                "Chrome",
                "Application",
                "chrome.exe",
            )
        else:
            chrome = shutil.which("google-chrome") or shutil.which("chromium")
    if not chrome:
        raise RuntimeError("Chrome was not found. Set UK_RADAR_CHROME to the browser executable.")
    PROFILE_DIR.mkdir(parents=True, exist_ok=True)
    flags = [
        f"--remote-debugging-port={DEBUG_PORT}",
        f"--user-data-dir={PROFILE_DIR}",
        "--no-first-run",
        "--no-default-browser-check",
        # Keep working at full speed while the window is behind the user's apps.
        "--disable-backgrounding-occluded-windows",
        "--disable-renderer-backgrounding",
        "--disable-background-timer-throttling",
        "http://127.0.0.1:8787/",
    ]
    if sys.platform == "darwin":
        # -g: launch without bringing Chrome to the front; -n: a separate instance from the user's Chrome.
        subprocess.Popen(
            ["open", "-g", "-n", "-a", chrome.split(".app")[0] + ".app", "--args", *flags],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    else:
        subprocess.Popen(
            [chrome, *flags], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True
        )
    deadline = time.monotonic() + wait_sec
    while time.monotonic() < deadline:
        if chrome_running():
            return CDP_URL
        time.sleep(0.4)
    raise RuntimeError("the bot's Chrome window did not start")


def restart_chrome() -> str:
    """Kill the bot's Chrome (e.g. stuck after a Chrome self-update refuses CDP attach) and start fresh."""
    import signal

    out = subprocess.run(
        ["pgrep", "-f", f"remote-debugging-port={DEBUG_PORT}"], capture_output=True, text=True
    ).stdout
    for pid in out.split():
        try:
            os.kill(int(pid), signal.SIGTERM)
        except Exception:
            pass
    for _ in range(30):
        if not chrome_running():
            break
        time.sleep(0.3)
    return ensure_chrome()


def open_job_tab(url: str) -> None:
    """Show the job's page in its own tab as soon as work on it starts, so the window never looks
    idle while eligibility, research and the cover letter run. The apply step reuses this tab."""
    from playwright.sync_api import sync_playwright

    try:
        with sync_playwright() as p:
            browser = p.chromium.connect_over_cdp(ensure_chrome())
            ctx = browser.contexts[0] if browser.contexts else browser.new_context()
            page = ctx.new_page()
            page.goto(url, wait_until="domcontentloaded", timeout=30000)
    except Exception:
        pass  # purely cosmetic; the apply step opens its own tab if this failed


def prune_tabs(keep: int = 10) -> int:
    """Close the oldest job tabs so the bot's window doesn't fill up over days of unattended runs.
    The dashboard tab and the newest `keep` tabs (usually ones left for the user) stay open."""
    if not chrome_running():
        return 0
    from playwright.sync_api import sync_playwright

    closed = 0
    try:
        with sync_playwright() as p:
            browser = p.chromium.connect_over_cdp(CDP_URL)
            ctx = browser.contexts[0] if browser.contexts else None
            if ctx is None:
                return 0
            tabs = [
                pg for pg in ctx.pages if "127.0.0.1:8787" not in pg.url and "localhost:8787" not in pg.url
            ]
            for pg in tabs[: max(0, len(tabs) - keep)]:
                try:
                    if pg.evaluate(
                        "()=>window.__ukRadarHumanHandoff?.valid && window.__ukRadarHumanHandoff.until>Date.now()"
                    ):
                        continue
                    pg.close()
                    closed += 1
                except Exception:
                    pass
    except Exception:
        return closed
    return closed
