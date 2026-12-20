"""Hand cover-letter preparation to Google Colab's GPU, then load the results back.

    .venv/bin/python tools/colab_bundle.py export [--limit N]   # job queue + pipeline -> Drive (or data/colab/)
    .venv/bin/python tools/colab_bundle.py import [PATH]        # Colab results -> Antigravity ready pool

export writes UKJobRadar/bundle.zip and UKJobRadar/UKJobRadar_cover_letters.ipynb into Google Drive when
Google Drive for desktop is installed, otherwise into data/colab/ for uploading by hand. The bundle holds the
pipeline code, the CVs/transcript, the Answer Bank and the queued jobs - never .env, API keys, passwords or
site accounts.

import reads UKJobRadar/results from Drive (or a folder / downloaded .zip given as PATH). Every finished job
becomes data/antigravity_ready/<id>.json, so `agy_apply.py next` hands it out at once; jobs Gemma found
ineligible or closed are marked skipped on the dashboard, exactly like the local prep pool does.
"""
from __future__ import annotations

import json
import shutil
import sqlite3
import sys
import tempfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tools.agy_apply import READY, OUT, _taken, cmd_skip  # noqa: E402

LOCAL_DIR = ROOT / "data" / "colab"
_NOTEBOOK_NAME = "UKJobRadar_cover_letters.ipynb"


def _drive_dir() -> Path | None:
    for base in sorted(Path.home().glob("Library/CloudStorage/GoogleDrive-*")):
        for my in ("My Drive", "Mon Drive", "Meine Ablage"):
            if (base / my).is_dir():
                return base / my / "UKJobRadar"
    return None


def _slim_db(dest: Path, job_ids: list[int]) -> None:
    src = sqlite3.connect(ROOT / "data" / "uk_jobs.db")
    src.execute("VACUUM INTO ?", (str(dest),))
    src.close()
    db = sqlite3.connect(dest)
    db.execute("CREATE TEMP TABLE keep(id INTEGER PRIMARY KEY)")
    db.executemany("INSERT INTO keep VALUES (?)", [(i,) for i in job_ids])
    db.execute("DELETE FROM jobs WHERE id NOT IN (SELECT id FROM keep)")
    db.execute("DELETE FROM companies WHERE id NOT IN (SELECT company_id FROM jobs WHERE company_id IS NOT NULL)")
    for table in ("raw_jobs", "site_accounts", "meta_state", "scrape_runs", "structured_vacancy_checks",
                  "vacancy_research", "apply_runs", "apply_attempts"):
        try:
            db.execute(f"DELETE FROM {table}")
        except sqlite3.OperationalError:
            pass
    db.commit()
    db.execute("VACUUM")
    db.close()


def cmd_export(limit: int = 0) -> None:
    from backend.autoapply.service import select_queue

    taken = _taken()
    jobs = [j for j in select_queue(5000) if str(j["id"]) not in taken]
    if limit:
        jobs = jobs[:limit]
    if not jobs:
        print("Nothing to export: every queued job is already prepared or handled.")
        return
    target = _drive_dir() or LOCAL_DIR
    target.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        db_copy = Path(tmp) / "uk_jobs.db"
        _slim_db(db_copy, [j["id"] for j in jobs])
        slim = [{"id": j["id"], "company_name": j["company_name"], "title": j["title"]} for j in jobs]
        zpath = target / "bundle.zip.tmp"
        with zipfile.ZipFile(zpath, "w", zipfile.ZIP_DEFLATED) as z:
            for f in sorted((ROOT / "backend").rglob("*")):
                if f.is_file() and "tests" not in f.parts and "__pycache__" not in f.parts and f.suffix != ".pyc":
                    z.write(f, f.relative_to(ROOT))
            for name in ("tools/agy_apply.py", "tools/colab_worker.py", "requirements.txt"):
                z.write(ROOT / name, name)
            z.write(ROOT / "data" / "filler_profile.json", "data/filler_profile.json")
            for f in (ROOT / "data" / "documents").glob("*.pdf"):
                z.write(f, f.relative_to(ROOT))
            z.write(db_copy, "data/uk_jobs.db")
            z.writestr("data/colab_jobs.json", json.dumps(slim))
        zpath.rename(target / "bundle.zip")
    (target / _NOTEBOOK_NAME).write_text(json.dumps(_notebook(), indent=1))
    size = (target / "bundle.zip").stat().st_size / 1e6
    print(f"Exported {len(jobs)} jobs ({size:.1f} MB) to {target}")
    if target == LOCAL_DIR:
        print("Google Drive for desktop isn't installed, so upload BOTH files to a Drive folder named "
              f"'UKJobRadar' (in My Drive):\n  {target / 'bundle.zip'}\n  {target / _NOTEBOOK_NAME}")
    print(f"Then open {_NOTEBOOK_NAME} from Drive in Colab and press Runtime > Run all.")


def cmd_import(path: str = "") -> None:
    from backend.db import db_session

    src = Path(path).expanduser() if path else ((_drive_dir() or LOCAL_DIR) / "results")
    tmp = None
    if src.suffix == ".zip":
        tmp = tempfile.TemporaryDirectory()
        with zipfile.ZipFile(src) as z:
            z.extractall(tmp.name)
        found = next(Path(tmp.name).rglob("result.json"), None)
        src = found.parent.parent if found else Path(tmp.name)
    if not src.is_dir():
        print(f"No results found at {src}. Pass the results folder or the downloaded .zip.")
        return
    READY.mkdir(parents=True, exist_ok=True)
    taken = _taken()
    with db_session() as conn:
        open_ids = {str(r[0]) for r in conn.execute("SELECT id FROM jobs WHERE status IN ('new', 'saved')")}
    counts = {"ready": 0, "skipped": 0, "already handled": 0, "failed (left for local Gemma)": 0}
    for result_file in sorted(src.glob("*/result.json")):
        jid = result_file.parent.name
        if jid in taken or jid not in open_ids:
            counts["already handled"] += 1
            continue
        result = json.loads(result_file.read_text())
        if result.get("failed"):
            counts["failed (left for local Gemma)"] += 1
            continue
        if "skip" in result:
            cmd_skip(jid, "auto (Colab Gemma): " + result["skip"])
            counts["skipped"] += 1
            continue
        out = OUT / f"{jid}-colab"
        out.mkdir(parents=True, exist_ok=True)
        pdf = result_file.parent / result["cover_letter_pdf"]
        shutil.copy2(pdf, out / pdf.name)
        if (result_file.parent / "cover_letter.json").exists():
            shutil.copy2(result_file.parent / "cover_letter.json", out / "cover_letter.json")
        result["cover_letter_pdf"] = str(out / pdf.name)
        for key in ("cv_to_upload", "transcript_if_asked"):
            value = result.get(key) or ""
            if "data/documents/" in value:  # Colab's copy of the CV/transcript -> this Mac's copy
                result[key] = str(ROOT / "data" / "documents" / Path(value).name)
        tmp_file = READY / f"{jid}.tmp"
        tmp_file.write_text(json.dumps(result, indent=1, ensure_ascii=False))
        tmp_file.rename(READY / f"{jid}.json")
        counts["ready"] += 1
    if tmp:
        tmp.cleanup()
    print("Imported from Colab: " + ", ".join(f"{v} {k}" for k, v in counts.items()))
    print(f"Antigravity's `next` now hands these out instantly ({len(list(READY.glob('*.json')))} ready).")


def _notebook() -> dict:
    def md(text: str) -> dict:
        return {"cell_type": "markdown", "metadata": {}, "source": text}

    def code(text: str) -> dict:
        return {"cell_type": "code", "metadata": {}, "execution_count": None, "outputs": [], "source": text}

    return {
        "nbformat": 4, "nbformat_minor": 5,
        "metadata": {"accelerator": "GPU", "colab": {"gpuType": "A100", "provenance": []},
                     "kernelspec": {"name": "python3", "display_name": "Python 3"}},
        "cells": [
            md("# UK Job Radar - cover letters on Colab GPU\n"
               "Prepares every exported job with the bot's own pipeline (job page, eligibility, company research, "
               "cover letter PDF) using Gemma on this GPU, and saves results to `My Drive/UKJobRadar/results`.\n\n"
               "1. **Runtime > Change runtime type > H100** if offered (runs the stronger gpt-oss-120b), else **A100** "
               "(Gemma 31B). T4 is too small.\n"
               "2. **Runtime > Run all.** If the session disconnects, just Run all again - finished jobs are kept.\n"
               "3. On the Mac: `.venv/bin/python tools/colab_bundle.py import`"),
            code('DRIVE_DIR = "/content/drive/MyDrive/UKJobRadar"\n'
                 'MODEL = "auto"   # auto: gpt-oss:120b on an 80 GB GPU (H100 / A100-80GB), else gemma4:31b-it-qat\n'
                 'WORKERS = 4                   # parallel jobs; Ollama serves them together on one GPU\n'
                 'LIMIT = 0                     # 0 = all exported jobs'),
            code("from google.colab import drive\n"
                 "drive.mount('/content/drive')\n"
                 "!nvidia-smi --query-gpu=name,memory.total --format=csv"),
            code("import os, subprocess, time\n"
                 "!rm -rf /content/radar && mkdir -p /content/radar\n"
                 "!unzip -q -o \"$DRIVE_DIR/bundle.zip\" -d /content/radar\n"
                 "!pip install -q -r /content/radar/requirements.txt\n"
                 "!python -m playwright install --with-deps chromium > /dev/null 2>&1 && echo playwright ready"),
            code("!apt-get -qq install -y zstd > /dev/null 2>&1; curl -fsSL https://ollama.com/install.sh | sh > /dev/null 2>&1\n"
                 "env = dict(os.environ, OLLAMA_NUM_PARALLEL=str(WORKERS), OLLAMA_KEEP_ALIVE='-1',\n"
                 "           OLLAMA_CONTEXT_LENGTH='16384', OLLAMA_FLASH_ATTENTION='1')\n"
                 "subprocess.Popen(['ollama', 'serve'], env=env, stdout=open('/content/ollama.log', 'w'), "
                 "stderr=subprocess.STDOUT)\n"
                 "time.sleep(5)\n"
                 "import httpx\n"
                 "vram = int(subprocess.check_output(['nvidia-smi', '--query-gpu=memory.total', '--format=csv,noheader,nounits']).split()[0])\n"
                 "candidates = [MODEL] if MODEL != 'auto' else (['gpt-oss:120b'] if vram >= 75000 else []) + ['gemma4:31b-it-qat']\n"
                 "for MODEL in candidates:\n"
                 "    print('pulling', MODEL, f'(GPU {vram // 1024} GB)')\n"
                 "    subprocess.run(['ollama', 'pull', MODEL], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
                 "    think = 'low' if MODEL.startswith('gpt-oss') else False\n"
                 "    try:  # one real JSON call proves the model works with the pipeline before the batch starts\n"
                 "        r = httpx.post('http://127.0.0.1:11434/api/chat', timeout=900, json={'model': MODEL, 'stream': False,\n"
                 "            'think': think, 'format': 'json', 'messages': [{'role': 'user', 'content': 'Reply with JSON {\"ok\": true}'}]})\n"
                 "        if r.status_code == 200 and 'ok' in r.json()['message']['content']:\n"
                 "            print('using', MODEL); break\n"
                 "    except Exception as exc:\n"
                 "        print(MODEL, 'failed:', exc)\n"
                 "    print(MODEL, 'did not pass the test, trying the next model')"),
            code("%cd /content/radar\n"
                 "os.environ['LOCAL_OLLAMA_MODEL'] = MODEL\n"
                 "os.environ['OLLAMA_BASE_URL'] = 'http://127.0.0.1:11434'\n"
                 "!python tools/colab_worker.py --out \"$DRIVE_DIR/results\" --workers $WORKERS --limit $LIMIT"),
            md("Done. On the Mac run `.venv/bin/python tools/colab_bundle.py import` "
               "(or download the `results` folder from Drive as a zip and pass its path)."),
        ],
    }


if __name__ == "__main__":
    args = sys.argv[1:]
    if not args or args[0] not in ("export", "import"):
        print(__doc__)
    elif args[0] == "export":
        cmd_export(int(args[args.index("--limit") + 1]) if "--limit" in args else 0)
    else:
        cmd_import(args[1] if len(args) > 1 else "")
