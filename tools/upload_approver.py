"""Auto-approve Antigravity's "Allow upload <file> to <site>?" card, only for the application documents.

Rule-based (no AI, no screen positions): reads Antigravity's accessibility tree, finds the approval card by
its text, checks the file is one of the CV / cover letter / transcript files, picks "Yes, allow this time"
and presses the card's own Submit button. Works at any window size. Anything inside a web page (the job
site in Antigravity's browser) is ignored, so a website can't fake a card. Any other file is left for you.

Runs in the background (launchd: com.ukjobradar.upload-approver) and idles while Antigravity is closed.
Log: data/logs/upload_approver.log
"""

from __future__ import annotations

import re
import subprocess
import time
from datetime import datetime
from pathlib import Path

from ApplicationServices import (
    AXIsProcessTrusted,
    AXUIElementCopyAttributeValue,
    AXUIElementCreateApplication,
    AXUIElementPerformAction,
    AXUIElementSetAttributeValue,
)

ROOT = Path(__file__).resolve().parents[1]
LOG = ROOT / "data" / "logs" / "upload_approver.log"
ALLOWED_FILES = {
    "Dhinesh-Kumar-B-Resume.pdf",
    "Dhinesh-Kumar-B-Resume-2.pdf",
    "Cover Letter.pdf",
    "Sem.pdf",
}
# Copies Antigravity makes per worker, e.g. "Cover_Letter_7964.pdf" or "Dhinesh-Kumar-B-Resume_3.pdf" (PDF only).
_ALLOWED_COPY = re.compile(r"^(?:Cover[ _]Letter|Dhinesh-Kumar-B-Resume(?:-2)?|Sem)(?:[ _-]\d{1,12})?\.pdf$")
_CARD = re.compile(r'^Allow upload "([^"/\\]+)" to (https?://[^\s"]+)\?$')


def log(msg: str) -> None:
    LOG.parent.mkdir(parents=True, exist_ok=True)
    with LOG.open("a") as f:
        f.write(f"{datetime.now():%Y-%m-%d %H:%M:%S} {msg}\n")


def attr(el, name):
    err, value = AXUIElementCopyAttributeValue(el, name, None)
    return value if err == 0 else None


def text(el) -> str:
    return " ".join(str(v) for v in (attr(el, "AXTitle"), attr(el, "AXValue"), attr(el, "AXDescription")) if v).strip()


def is_web_page(el) -> bool:
    """A job website shown in Antigravity's browser (never trusted)."""
    if attr(el, "AXRole") != "AXWebArea":
        return False
    url = str(attr(el, "AXURL") or "")
    title = str(attr(el, "AXTitle") or "")
    # Antigravity's own UI is served from this Mac and titled "... - Antigravity"; everything else is untrusted.
    own_ui = re.match(r"^http://(?:127\.0\.0\.1|localhost):\d+/", url) and title.endswith("- Antigravity")
    return not own_ui


def walk(el, out: list, parents: tuple = (), depth: int = 0) -> None:
    if depth > 90 or len(out) > 40000 or is_web_page(el):
        return
    out.append((el, parents))
    for child in attr(el, "AXChildren") or []:
        walk(child, out, parents + (el,), depth + 1)


def descendants(el, limit: int = 400) -> list:
    found, stack = [], [el]
    while stack and len(found) < limit:
        node = stack.pop()
        found.append(node)
        stack.extend(reversed(attr(node, "AXChildren") or []))
    return found


def handle_cards(app) -> int:
    nodes: list = []
    for window in attr(app, "AXWindows") or []:
        walk(window, nodes)
    if len(nodes) < 60:
        return len(nodes)  # UI not exposed (window reloaded / still loading): caller re-enables accessibility
    for el, parents in nodes:
        m = _CARD.match(text(el))
        if not m:
            continue
        filename, site = m.group(1), m.group(2)
        # The card = the nearest ancestor holding both the "allow this time" option and an exact "Submit" button.
        for container in reversed(parents):
            inner = descendants(container)
            option = next((n for n in inner if "Yes, allow this time" == text(n)), None)
            submit = next((n for n in inner if attr(n, "AXRole") == "AXButton" and text(n).startswith("Submit")
                           and "application" not in text(n).lower()), None)
            if option is not None and submit is not None:
                break
        else:
            continue
        if filename not in ALLOWED_FILES and not _ALLOWED_COPY.match(filename):
            key = f"{filename}->{site}"
            if key not in _warned:
                _warned.add(key)
                log(f"LEFT FOR YOU (not an application document): {filename} -> {site}")
            continue
        # Select "Yes, allow this time" (the row itself or its pressable ancestor), then Submit.
        target = option
        for _ in range(4):
            if AXUIElementPerformAction(target, "AXPress") == 0:
                break
            target = attr(target, "AXParent") or target
        time.sleep(0.3)
        rc = AXUIElementPerformAction(submit, "AXPress")
        log(f"APPROVED {filename} -> {site} (submit rc={rc})")
        time.sleep(1.5)
    return len(nodes)


_warned: set = set()


def main() -> None:
    trusted = AXIsProcessTrusted()
    log(f"started (accessibility trusted: {trusted})")
    if not trusted:
        # Ask macOS to list this app under Privacy & Security > Accessibility (shows the system prompt).
        from ApplicationServices import AXIsProcessTrustedWithOptions, kAXTrustedCheckOptionPrompt

        AXIsProcessTrustedWithOptions({kAXTrustedCheckOptionPrompt: True})
    last_enable = 0.0
    while True:
        out = subprocess.run(["pgrep", "-x", "Antigravity"], capture_output=True, text=True).stdout.split()
        if not out:
            time.sleep(5)
            continue
        app = AXUIElementCreateApplication(int(out[0]))
        try:
            seen = handle_cards(app)
        except Exception as exc:  # the window changed mid-walk; try again next tick
            log(f"tick error: {type(exc).__name__}: {exc}")
            seen = 0
        # Electron exposes its UI to accessibility only while this flag is on; a window reload or app
        # restart clears it, so switch it back on whenever the UI isn't visible (at most every 5 s).
        if seen < 60 and time.monotonic() - last_enable > 5:
            AXUIElementSetAttributeValue(app, "AXManualAccessibility", True)
            last_enable = time.monotonic()
        time.sleep(1.5)

if __name__ == "__main__":
    main()
