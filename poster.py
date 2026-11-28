"""Posts a reflection to the Unum Sint admin site.

The browser work happens in a separate helper process (site_browser.py). That keeps the dashboard safe
if a page hangs, frees Chromium's memory after every run, and avoids a Windows problem where
`uvicorn --reload` breaks Playwright when it runs inside the server process itself.
"""
import json
import subprocess
import sys
import threading
from datetime import date
from pathlib import Path

import config
import db
from reading_format import format_for_site

BASE_DIR = Path(__file__).resolve().parent
JOB_TIMEOUT_SECONDS = 300
_LOCK = threading.Lock()  # one browser at a time


class SiteError(Exception):
    """Something on the website didn't behave as expected."""


def _run_helper(job: dict) -> dict:
    try:
        proc = subprocess.run(
            [sys.executable, "-m", "site_browser"],
            input=json.dumps(job),
            capture_output=True,
            text=True,
            timeout=JOB_TIMEOUT_SECONDS,
            cwd=str(BASE_DIR),
        )
    except subprocess.TimeoutExpired:
        raise SiteError(f"The browser helper took longer than {JOB_TIMEOUT_SECONDS} seconds and was stopped.")

    result = None
    for line in reversed((proc.stdout or "").splitlines()):
        if line.startswith("RESULT:"):
            result = json.loads(line[len("RESULT:"):])
            break
    if result is None:
        tail = (proc.stderr or proc.stdout or "").strip()[-400:]
        raise SiteError(f"The browser helper crashed before finishing. {tail}")
    for level, message in result.get("logs", []):
        db.log(level, message)
    if result.get("error"):
        raise SiteError(result["error"])
    return result


def post_reading(target: date, text: str, overwrite: bool = False) -> str:
    """
    Posts the reading for `target`. Returns 'posted' or 'dry-run'.
    overwrite=False: if the site already has a different reflection for that day, it is left alone.
    """
    title, body, notes = format_for_site(text)
    for note in notes:
        db.log("info", note)
    url = f"{config.SITE_BASE_URL}/dashboard/readings/{target.isoformat()}"

    if config.DRY_RUN:
        db.log("info", f"TEST MODE: would post to {url} | Title: '{title}' | Reflection: {len(body)} characters. Nothing was sent.")
        return "dry-run"

    with _LOCK:
        result = _run_helper({
            "date": target.isoformat(),
            "title": title,
            "body": body,
            "overwrite": overwrite,
            "headless": config.SITE_HEADLESS,
        })
    return result["outcome"]
