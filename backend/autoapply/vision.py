"""Private per-action observations shared by Gemini and the local Auto Apply viewer."""

from __future__ import annotations

import hashlib
import json
import os
import re
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from backend.autoapply.form import visible_frames

_PERSONAL = (
    "first_name",
    "last_name",
    "preferred_name",
    "email",
    "phone",
    "postcode",
    "address",
    "linkedin",
    "github",
    "portfolio",
)
_SECRET = re.compile(
    r"[\w.+%-]+@(?:[\w-]+\.)+[\w-]+|\+?\d(?:[\s().-]*\d){8,}|(?:https?|file)://[^\s\"<>]+|/(?:Users|home)/[^\s\"<>]+|(?<=code )\d{4,8}\b",
    re.I,
)
_MASK = r"""secrets => {
 const roots=[document], clean=x=>(x||'').toLowerCase().trim()
 const pii=/[\w.+%-]+@(?:[\w-]+\.)+[\w-]+|\+?\d(?:[\s().-]*\d){8,}|(?:^|\D)\d{4,8}(?:$|\D)|\.(?:pdf|docx?)\b|\/(?:Users|home)\/|(?:verification|security|access|one[ -]time) code|password|otp\b/i
 const match=t=>pii.test(t)||secrets.some(s=>clean(t).includes(s))
 for(const root of roots) for(const el of root.querySelectorAll('*')) if(el.shadowRoot) roots.push(el.shadowRoot)
 for(const root of roots){
   for (const el of root.querySelectorAll('[data-radar-mask]')) el.removeAttribute('data-radar-mask')
   for (const el of root.querySelectorAll(root===document?'body *':'*')){
     if(/^(SCRIPT|STYLE|TEMPLATE|NOSCRIPT|META|LINK|OPTION)$/.test(el.tagName))continue
     let sensitive=Array.from(el.childNodes).some(x=>x.nodeType===3 && match(x.textContent))
     if(!sensitive && el.matches('span,b,strong,div,p,td,a,label,dd,li,pre,small')) {
        const text=el.textContent||''
        sensitive=text.length<150 && match(text) && !el.querySelector('input,select,textarea')
     }
     if(sensitive && el.getBoundingClientRect().height) el.setAttribute('data-radar-mask','1')
   }
 }
}"""
_FIELDS = (
    "input:not([type=hidden]):not([type=button]):not([type=submit]):not([type=radio]):not([type=checkbox]),"
    "textarea,select,[contenteditable=true],[role=textbox],[role=combobox],"
    "[data-radar-mask],object,embed,canvas,video,[data-private],"
    "iframe[title*=captcha i],iframe[src*=captcha i],iframe[src*=challenge i],"
    "img[alt*=avatar i],img[alt*=profile i],img[alt*='QR code' i]"
)


class Redact:
    def __init__(self, ctx):
        a = ctx.answers
        self.private = {str(a[k]).strip(): k for k in _PERSONAL if a.get(k) and len(str(a[k]).strip()) > 1}
        for key in ("cv_path", "cover_letter_path"):
            path = getattr(ctx, key, "")
            if path:
                self.private[str(path)] = key
                self.private[Path(path).name] = key
        self.secrets = [s.casefold() for s in self.private if len(s) >= 3]
        self.pattern = re.compile(
            "|".join(re.escape(s) for s in sorted(self.private, key=len, reverse=True)) or r"(?!)", re.I
        )
        self.names = {s.casefold(): key for s, key in self.private.items()}

    def __call__(self, text):
        s = self.pattern.sub(
            lambda m: "[" + self.names.get(m[0].casefold(), "private") + "]", str(text or "")
        )
        return _SECRET.sub("[private]", s)

    def clean(self, value):
        if isinstance(value, str):
            return self(value)
        if isinstance(value, dict):
            return {k: self.clean(v) for k, v in value.items()}
        if isinstance(value, (list, tuple)):
            return [self.clean(v) for v in value]
        return value


@dataclass(frozen=True)
class Photo:
    step: int
    image: bytes
    digest: str


class Camera:
    """A failed mask or capture fails the step. Raw screenshots are never written."""

    def __init__(self, directory, ctx):
        self.directory = Path(directory)
        self.redact = Redact(ctx)
        self.step = max(
            (int(p.stem[-4:]) for p in self.directory.glob("vision-[0-9][0-9][0-9][0-9].jpg")), default=0
        )

    def capture(self, page):
        mask = []
        frames = list(visible_frames(page))
        if not frames:
            raise ValueError("No live page for a screenshot")
        for _, frame in frames:
            frame.evaluate(_MASK, self.redact.secrets)
            mask.append(frame.locator(_FIELDS))
        # Embedded viewers and unsupported origins are opaque, including third-party challenge frames.
        for frame in page.frames:
            if (
                frame != page.main_frame
                and not any(f == frame for _, f in frames)
                and not frame.is_detached()
            ):
                host = frame.frame_element()
                host.evaluate("e=>e.setAttribute('data-radar-mask','1')")
        image = page.screenshot(
            type="jpeg", quality=74, mask=mask, mask_color="#435465", caret="hide", timeout=6500
        )
        if not image.startswith(b"\xff\xd8") or len(image) < 100:
            raise ValueError("No usable screenshot")
        self.step += 1
        path = self.directory / f"vision-{self.step:04d}.jpg"
        with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as f:
            f.write(image)
        photo = Photo(self.step, image, hashlib.sha256(image).hexdigest())
        self.record(photo, page, "observed")
        return photo

    def record(self, photo, page, state, *, action="", target="", count=0, verified=0):
        entry = {
            "step": photo.step,
            "sha256": photo.digest,
            "state": state,
            "site": urlsplit(page.url).hostname or "local",
            "action": action,
            "id": target if re.fullmatch(r"(?:f\d+)?[bq]\d+", str(target)) else "",
            "fields": count,
            "verified": verified,
        }
        with os.fdopen(
            os.open(self.directory / "vision.jsonl", os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600), "a"
        ) as stream:
            stream.write(json.dumps(entry) + "\n")
