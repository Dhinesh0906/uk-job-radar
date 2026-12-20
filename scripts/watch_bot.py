"""Look into the apply bot's Chrome window without disturbing it.

    .venv/bin/python -m scripts.watch_bot <out_dir>

Connects to the bot's Chrome over its debugging port, screenshots every open tab (viewport, i.e.
what the user sees) and prints each tab's URL plus any visible error text and empty required fields.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

from playwright.sync_api import sync_playwright

from backend.autoapply.browser import CDP_URL, chrome_running

_ISSUES_JS = r"""
() => {
  const clean = t => (t || '').replace(/\s+/g, ' ').trim();
  const errors = [...document.querySelectorAll('[class*=error], [aria-invalid=true], [role=alert]')]
     .map(e => clean(e.innerText || e.getAttribute('aria-label') || e.name)).filter(Boolean).slice(0, 8);
  const empty = [];
  for (const el of document.querySelectorAll('input, textarea, select')) {
    const t = (el.type || '').toLowerCase();
    if (['hidden', 'submit', 'button', 'file', 'checkbox', 'radio'].includes(t)) continue;
    const req = el.required || el.getAttribute('aria-required') === 'true';
    if (!req || el.value) continue;
    const l = el.id && document.querySelector(`label[for="${CSS.escape(el.id)}"]`);
    empty.push(clean(l ? l.innerText : (el.getAttribute('aria-label') || el.name)).slice(0, 70));
  }
  return { errors, empty: empty.slice(0, 12), title: document.title };
}
"""


def main(out_dir: str) -> None:
    if not chrome_running():
        print("bot Chrome is not running")
        return
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as p:
        browser = p.chromium.connect_over_cdp(CDP_URL)
        for ci, ctx in enumerate(browser.contexts):
            for pi, page in enumerate(ctx.pages):
                if page.url in ("about:blank", "chrome://newtab/"):
                    continue
                name = re.sub(r"[^a-z0-9]+", "-", page.url.lower())[-60:]
                shot = out / f"tab{pi}-{name}.png"
                try:
                    page.screenshot(path=str(shot))
                    info = page.evaluate(_ISSUES_JS)
                except Exception as exc:
                    print(f"[tab {pi}] {page.url} — could not inspect: {exc}")
                    continue
                print(f"[tab {pi}] {page.url}\n   title: {info['title']}\n   screenshot: {shot}")
                if info["errors"]:
                    print(f"   errors: {info['errors']}")
                if info["empty"]:
                    print(f"   empty required: {info['empty']}")
        # Disconnect only — never close the bot's tabs.


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "data/watch")
