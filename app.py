import html
import re
import secrets
import threading
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.parse import parse_qs

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.date import DateTrigger
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from fastapi.staticfiles import StaticFiles

import config
import db
from drive_client import get_drive, list_recent_files, read_text
from filters import WEEKDAY_NAMES, choose_file, search_since
from poster import post_reading
from textclean import clean_text

APP_NAME = "Unum Sint"
APP_SUBTITLE = "Reflection Uploader"

BASE_DIR = Path(__file__).parent
(BASE_DIR / "static").mkdir(exist_ok=True)


def _load_logo() -> str:
    """Inline the real logo so it can take the page's colours (light and dark mode)."""
    try:
        svg = (BASE_DIR / "static" / "logo.svg").read_text(encoding="utf-8")
    except OSError:
        return ""
    svg = re.sub(r'\s(width|height)="[^"]*"', "", svg, count=2)
    return svg.replace('fill="#260046"', 'fill="currentColor"')


LOGO = _load_logo()

scheduler = BackgroundScheduler(
    timezone=config.TZ,
    job_defaults={"misfire_grace_time": 3600, "coalesce": True},
)

# Only one Drive check runs at a time (a double click on "Run check now" can't start two).
_CHECK_LOCK = threading.Lock()


# --------------------------------------------------------------------------
# The daily job
#
# Two separate phases, so they can never confuse each other:
#   1. SEARCH  - look in Drive for the day's file. Retries hourly until one is found.
#   2. UPLOAD  - send the found text to the website. Retries a few times if the site fails.
# The moment a file is found, phase 1 is finished for that day and never runs again.
# --------------------------------------------------------------------------
def _title(target: date) -> str:
    return f"{WEEKDAY_NAMES[target.weekday()].title()} {target:%d %b %Y}"


def _reason(exc: Exception) -> str:
    """A plain-English reason for the dashboard (our own errors already read well)."""
    name = type(exc).__name__
    text = str(exc).strip() or name
    return text if name in ("SiteError", "FormatError") else f"{name}: {text}"


def _short(text: str, limit: int = 300) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "\u2026"


def _cancel_search_retries(target: date):
    prefix = f"retry-{target.isoformat()}-"
    for job in scheduler.get_jobs():
        if job.id.startswith(prefix):
            try:
                job.remove()
            except Exception:
                pass


def default_target(now=None) -> date:
    """Evening schedule: after the run hour we look for tomorrow's reflection. Morning schedule: always today's."""
    now = now or datetime.now(config.TZ)
    if config.DAYS_AHEAD and now.hour >= config.RUN_HOUR:
        return now.date() + timedelta(days=1)
    return now.date()


def nightly():
    """The scheduled job: look for the reflection (today's for a 1 a.m. run, tomorrow's for an evening run)."""
    run_check((datetime.now(config.TZ).date() + timedelta(days=config.DAYS_AHEAD)).isoformat(), 1)


def run_check(target_iso=None, attempt=1):
    """Looks in Drive for a day's reflection. Called by the 9 p.m. schedule, the hourly retries and the button."""
    if not _CHECK_LOCK.acquire(blocking=False):
        db.log("info", "A check is already running. Skipping this one.")
        return
    try:
        _search(target_iso, attempt)
    finally:
        _CHECK_LOCK.release()


def _search(target_iso, attempt):
    now = datetime.now(config.TZ)
    target = date.fromisoformat(target_iso) if target_iso else default_target(now)
    iso = target.isoformat()
    day_name = WEEKDAY_NAMES[target.weekday()].title()
    day_full = f"{day_name} {target.day} {target:%b}"

    if target.weekday() not in config.ACTIVE_WEEKDAYS:
        db.log("info", f"{day_name} is not an upload day. Skipping.")
        return

    if db.search_finished(iso):
        _cancel_search_retries(target)
        row = db.get_reading(iso)
        if row and row["status"] in ("failed", "found") and row.get("content"):
            db.log("info", f"The {day_full} file was found earlier but isn't uploaded. Trying the upload again.")
            _do_upload(target, 1)
        # otherwise: already found/uploaded, so searching is over. Nothing to log.
        return

    db.log("info", f"Looking in Drive for the {day_full} reflection (attempt {attempt} of {config.MAX_ATTEMPTS})")
    try:
        drive = get_drive()
        files = list_recent_files(drive, search_since(target))
        chosen, _notes = choose_file(files, target)  # ignored files are deliberately not logged
    except Exception as exc:  # network blips, expired Google sign-in, etc.
        _retry_or_give_up(target, attempt, f"Couldn't read Drive: {_short(_reason(exc), 160)}")
        return

    if chosen is None:
        _retry_or_give_up(target, attempt, f"No file with '{target.day} {target:%b}' in its name yet")
        return

    try:
        text = clean_text(read_text(drive, chosen))
    except Exception as exc:
        db.log("error", f"Couldn't read '{chosen['name']}': {_reason(exc)}")
        _retry_or_give_up(target, attempt, f"Couldn't read '{chosen['name']}'")
        return
    if not text:
        _retry_or_give_up(target, attempt, f"'{chosen['name']}' is empty")
        return

    # FOUND. From here on this day is never searched for again.
    _cancel_search_retries(target)
    db.save_reading(
        iso, day_name, chosen["name"], chosen["modifiedTime"],
        "uploading", attempt, "File found. Uploading to the website", content=text,
    )
    db.log("info", f"File found: '{chosen['name']}'")
    _do_upload(target, 1)


def _retry_or_give_up(target: date, attempt: int, reason: str):
    """Only for the SEARCH phase. Never touches a day whose file was already found."""
    iso = target.isoformat()
    if db.search_finished(iso):
        return
    day_name = WEEKDAY_NAMES[target.weekday()].title()
    if attempt < config.MAX_ATTEMPTS:
        when = datetime.now(config.TZ) + timedelta(minutes=config.RETRY_MINUTES)
        scheduler.add_job(
            run_check,
            DateTrigger(run_date=when),
            args=[iso, attempt + 1],
            id=f"retry-{iso}-{attempt + 1}",
            replace_existing=True,
        )
        db.save_reading(iso, day_name, "", "", "waiting", attempt, reason)
        db.log("warn", f"{reason}. Will look again at {when:%H:%M}.")
    else:
        db.save_reading(iso, day_name, "", "", "missing", attempt, reason)
        db.log("error", f"Gave up on {day_name} {target:%d %b} after {attempt} attempts. {reason}.")


def _do_upload(target: date, attempt: int = 1, overwrite: bool = False, retry: bool = True, replacing: bool = False):
    """UPLOAD phase: sends the stored text to the website and records exactly what happened."""
    iso = target.isoformat()
    day_name = WEEKDAY_NAMES[target.weekday()].title()
    row = db.get_reading(iso)
    if not row or not row.get("content"):
        db.log("error", f"Nothing to upload for {day_name} {target:%d %b}: no text is stored.")
        return False

    db.set_status(
        iso, "uploading",
        "Overwriting the reflection on the website" if replacing else "Uploading to the website", attempt,
    )
    where = f" (attempt {attempt} of {config.UPLOAD_ATTEMPTS})" if retry else ""
    if replacing:
        db.log("info", f"Overwriting the {day_name} {target.day} {target:%b} reflection on the website")
    else:
        db.log("info", f"Uploading the {'edited ' if overwrite else ''}{day_name} {target.day} {target:%b} reflection{where}")
    try:
        result = post_reading(target, row["content"], overwrite)
    except Exception as exc:
        reason = _reason(exc)
        verb = "Overwrite" if replacing else "Upload"
        db.log("error", f"{verb} failed: {reason}")
        if retry and attempt < config.UPLOAD_ATTEMPTS:
            when = datetime.now(config.TZ) + timedelta(minutes=config.UPLOAD_RETRY_MINUTES)
            scheduler.add_job(
                upload_job,
                DateTrigger(run_date=when),
                args=[iso, attempt + 1],
                id=f"upload-{iso}-{attempt + 1}",
                replace_existing=True,
            )
            db.set_status(iso, "failed", f"{verb} failed: {_short(reason, 220)}. Trying again at {when:%H:%M}.", attempt)
            db.log("warn", f"Will try the upload again at {when:%H:%M}.")
        else:
            db.set_status(iso, "failed", f"{verb} failed: {_short(reason)}", attempt)
        return False

    db.mark_uploaded(iso, result)
    if result == "posted":
        if replacing:
            db.set_status(iso, "posted", "Overwritten on the website", attempt)
            db.log("info", f"Overwritten: the {day_name} {target.day} {target:%b} reflection on the website has been replaced.")
        else:
            db.log("info", f"Uploaded: the {day_name} {target.day} {target:%b} reflection is on the website.")
    else:
        db.log("info", f"Test mode: the {day_name} {target.day} {target:%b} reflection was checked. Nothing was sent.")
    return True


def upload_job(iso: str, attempt: int = 1):
    """A scheduled retry of the upload only (never a new search)."""
    row = db.get_reading(iso)
    if not row or row["status"] == "posted" or not row.get("content"):
        return
    _do_upload(date.fromisoformat(iso), attempt)


def upload_edit(iso: str, replacing: bool = False):
    """Uploads text that was edited by hand on the dashboard. Replaces what the site already has."""
    target = date.fromisoformat(iso)
    _do_upload(target, 1, overwrite=True, retry=False, replacing=replacing)


def keep_alive():
    """Fetch the reflection uploader health page to keep its free Render instance awake."""
    import urllib.error
    import urllib.request

    try:
        with urllib.request.urlopen("https://reflection-uploader.onrender.com/health", timeout=20) as response:
            response.read()
    except urllib.error.URLError as exc:
        db.log("warning", f"Health check failed: {exc}")


def _catch_up():
    """Scheduled retries live in memory, so a restart would lose them. Pick up unfinished work for today and tomorrow."""
    now = datetime.now(config.TZ)
    today = now.date()
    for target in (today, today + timedelta(days=1)):
        iso = target.isoformat()
        row = db.get_reading(iso)
        if row and row["status"] in ("uploading", "failed", "found") and row.get("content"):
            scheduler.add_job(
                upload_job,
                DateTrigger(run_date=now + timedelta(seconds=10)),
                args=[iso, 1],
                id=f"catch-up-upload-{iso}",
                replace_existing=True,
            )
            db.log("info", f"Restarted while the {target.day} {target:%b} upload was unfinished. Uploading again.")
            return
    # Still inside the search window (from the run hour until the retries run out)?
    window_hours = config.MAX_ATTEMPTS - 1
    target = None
    if config.DAYS_AHEAD:
        if now.hour >= config.RUN_HOUR:
            target = today + timedelta(days=1)
        elif now.hour < (config.RUN_HOUR + window_hours) - 24:
            target = today
    elif config.RUN_HOUR <= now.hour <= config.RUN_HOUR + window_hours:
        target = today
    if target and target.weekday() in config.ACTIVE_WEEKDAYS and not db.search_finished(target.isoformat()):
        scheduler.add_job(
            run_check,
            DateTrigger(run_date=now + timedelta(seconds=10)),
            args=[target.isoformat(), 1],
            id="catch-up",
            replace_existing=True,
        )
        db.log("info", f"Restarted during the search window. Looking for the {target.day} {target:%b} reflection now.")


@asynccontextmanager
async def lifespan(app: FastAPI):
    if not config.DRY_RUN and not config.DASHBOARD_PASSWORD:
        raise RuntimeError("Set DASHBOARD_PASSWORD before turning DRY_RUN off: otherwise anyone with the link could post.")
    db.init_db()
    db.prune_logs()
    if not config.DRY_RUN:
        db.convert_test_rows()
    scheduler.add_job(
        nightly,
        CronTrigger(hour=config.RUN_HOUR, minute=0, timezone=config.TZ),
        id="daily",
        replace_existing=True,
    )
    scheduler.add_job(
        keep_alive,
        "interval",
        seconds=180,
        id="keep-alive",
        replace_existing=True,
        max_instances=1,
        next_run_time=datetime.now(config.TZ),
    )
    scheduler.start()
    db.log("info", f"Service started ({'test mode: nothing will be uploaded' if config.DRY_RUN else 'live'})")
    _catch_up()
    yield
    scheduler.shutdown(wait=False)


app = FastAPI(title=f"{APP_NAME} {APP_SUBTITLE}", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=BASE_DIR / "static"), name="static")
security = HTTPBasic(auto_error=False)


def require_login(credentials: HTTPBasicCredentials = Depends(security)):
    if not config.DASHBOARD_PASSWORD:
        return  # no password set: local testing only
    ok = (
        credentials is not None
        and secrets.compare_digest(credentials.username.encode(), config.DASHBOARD_USER.encode())
        and secrets.compare_digest(credentials.password.encode(), config.DASHBOARD_PASSWORD.encode())
    )
    if not ok:
        raise HTTPException(status_code=401, headers={"WWW-Authenticate": "Basic"})


# --------------------------------------------------------------------------
# Dashboard (styled after the Unum Sint admin dashboard)
# --------------------------------------------------------------------------
STATUS_LABELS = {
    "posted": "Uploaded",
    "dry-run": "Found (test mode)",
    "found": "Found, not uploaded",
    "uploading": "Uploading",
    "failed": "Upload failed",
    "waiting": "Waiting for file",
    "missing": "Not found",
}

NOTICES = {
    "saved": ("ok", "Changes saved."),
    "uploading": ("ok", "Changes saved. Uploading now. The result appears in the activity log and at the top of the page."),
    "empty": ("bad", "The reading can't be empty, so nothing was changed."),
}

_SVG = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">{}</svg>'
ICONS = {
    "grid": _SVG.format('<rect x="3" y="3" width="7" height="7" rx="1.5"/><rect x="14" y="3" width="7" height="7" rx="1.5"/><rect x="3" y="14" width="7" height="7" rx="1.5"/><rect x="14" y="14" width="7" height="7" rx="1.5"/>'),
    "book": _SVG.format('<path d="M2 4h6a4 4 0 0 1 4 4v13a3 3 0 0 0-3-3H2z"/><path d="M22 4h-6a4 4 0 0 0-4 4v13a3 3 0 0 1 3-3h7z"/>'),
    "edit": _SVG.format('<path d="M12 20h9"/><path d="M16.5 3.5a2.1 2.1 0 0 1 3 3L7 19l-4 1 1-4z"/>'),
    "list": _SVG.format('<path d="M8 6h13M8 12h13M8 18h13"/><circle cx="3.5" cy="6" r=".8"/><circle cx="3.5" cy="12" r=".8"/><circle cx="3.5" cy="18" r=".8"/>'),
    "clock": _SVG.format('<circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/>'),
    "pulse": _SVG.format('<path d="M3 12h4l3-8 4 16 3-8h4"/>'),
    "check": _SVG.format('<circle cx="12" cy="12" r="9"/><path d="m8 12.5 2.8 2.8L16 9.5"/>'),
    "shield": _SVG.format('<path d="M12 3 4 6v6c0 4.5 3.2 8 8 9 4.8-1 8-4.5 8-9V6z"/>'),
}

CSS = """
:root {
  --bg:#fafafa; --side:#f7f7f7; --card:#ffffff; --text:#111113; --muted:#6b6b76; --line:#eaeaec;
  --brand:#7834bb; --brand-ink:#260046; --brand-soft:#f1e8f9; --avatar:#e8e8ea;
  --green:#15803d; --green-bg:#e8f6ee; --violet:#6d28d9; --violet-bg:#efe8fb;
  --amber:#b45309; --amber-bg:#fdf1de; --red:#b91c1c; --red-bg:#fdeaea;
}
@media (prefers-color-scheme: dark) {
  :root {
    --bg:#0f0d13; --side:#141118; --card:#1a161f; --text:#f2eff6; --muted:#9d97aa; --line:#2a2433;
    --brand:#a566e6; --brand-ink:#e9dcfa; --brand-soft:#2a1d3b; --avatar:#2a2433;
    --green:#4ade80; --green-bg:#12301f; --violet:#c4a3f5; --violet-bg:#2a1d3b;
    --amber:#fbbf24; --amber-bg:#35270d; --red:#f87171; --red-bg:#3a1616;
  }
}
* { box-sizing:border-box; -webkit-tap-highlight-color:transparent; }
html { scroll-behavior:smooth; }
body { margin:0; background:var(--bg); color:var(--text); overflow-x:hidden; -webkit-text-size-adjust:100%;
       font:15px/1.5 Inter, system-ui, -apple-system, "Segoe UI", sans-serif; }
svg { display:block; }

.shell { display:grid; grid-template-columns:276px 1fr; min-height:100vh; }

/* Sidebar */
.side { background:var(--side); border-right:1px solid var(--line); padding:24px 28px;
        display:flex; flex-direction:column; position:sticky; top:0; height:100vh; }
.brand { display:flex; align-items:center; gap:10px; padding-bottom:22px; border-bottom:1px solid var(--line);
         font-weight:600; font-size:15px; color:var(--text); }
.brand .mark { width:22px; color:var(--brand); flex:none; }
.nav { display:flex; flex-direction:column; gap:6px; margin-top:24px; }
.nav a { display:flex; align-items:center; gap:12px; padding:12px; border-radius:10px;
         color:var(--muted); text-decoration:none; font-weight:500; font-size:14px; }
.nav a svg { width:18px; height:18px; flex:none; }
.nav a:hover { background:var(--brand-soft); color:var(--brand); }
.nav a.active { background:var(--brand); color:#fff; }
.side-foot { margin-top:auto; border-top:1px solid var(--line); padding-top:20px; }
.help { background:var(--card); border:1px solid var(--line); border-radius:14px; padding:14px; }
.help strong { display:block; font-size:14px; margin-bottom:2px; }
.help p { margin:0 0 12px; color:var(--muted); font-size:12.5px; line-height:1.45; }

button { width:100%; font:600 13.5px Inter, system-ui, sans-serif; padding:10px 14px; border-radius:10px;
         border:none; background:var(--brand); color:#fff; cursor:pointer; }
button:hover { filter:brightness(1.08); }
button:disabled { opacity:.6; cursor:default; }
button.secondary { background:var(--card); color:var(--text); border:1px solid var(--line); }

/* Main */
.main { min-width:0; }
.topbar { display:flex; align-items:center; justify-content:flex-end; padding:26px 32px 0; }
.avatar { width:42px; height:42px; border-radius:50%; background:var(--avatar); display:grid; place-items:center;
          color:var(--brand-ink); }
.avatar svg { width:16px; }
.content { padding:28px 32px 48px; max-width:1100px; }

.section-head { display:flex; align-items:baseline; justify-content:space-between; margin:34px 0 14px; gap:12px; }
.section-head h3 { margin:0; font-size:22px; font-weight:700; letter-spacing:-.01em; }
.section-head span { color:var(--muted); font-size:13px; }

.cards { display:grid; grid-template-columns:repeat(auto-fit,minmax(200px,1fr)); gap:16px; }
.card { background:var(--card); border:1px solid var(--line); border-radius:16px; padding:18px 20px;
        box-shadow:0 1px 2px rgba(20,10,40,.04); }
.card .top { display:flex; align-items:center; gap:10px; color:var(--muted); font-size:14px; }
.icon { width:32px; height:32px; border-radius:9px; background:var(--brand-soft); color:var(--brand);
        display:grid; place-items:center; flex:none; }
.icon svg { width:17px; height:17px; }
.card .value { font-size:22px; font-weight:700; margin-top:14px; letter-spacing:-.01em; }
.card .hint { color:var(--muted); font-size:12.5px; margin-top:2px; }

.panel { background:var(--card); border:1px solid var(--line); border-radius:16px; overflow:hidden; }
.tablewrap { overflow-x:auto; }
table { width:100%; border-collapse:collapse; min-width:720px; }
th, td { text-align:left; padding:14px 20px; border-bottom:1px solid var(--line); vertical-align:top; }
th { color:var(--muted); font-size:12px; font-weight:600; background:var(--side); }
tr:last-child td { border-bottom:none; }
.badge { display:inline-block; padding:3px 11px; border-radius:999px; font-size:12px; font-weight:600; white-space:nowrap; }
.posted { color:var(--green); background:var(--green-bg); }
.dry-run { color:var(--violet); background:var(--violet-bg); }
.uploading { color:var(--violet); background:var(--violet-bg); }
.found { color:var(--amber); background:var(--amber-bg); }
.waiting { color:var(--amber); background:var(--amber-bg); }
.missing, .failed { color:var(--red); background:var(--red-bg); }
.muted { color:var(--muted); font-size:13px; }
td .muted { margin-top:4px; }
a.link { color:var(--brand); font-weight:600; text-decoration:none; font-size:13.5px; }
a.link:hover { text-decoration:underline; }

.editor { padding:20px; }
.editor .pick { display:flex; flex-wrap:wrap; align-items:center; gap:12px; margin-bottom:6px; }
.editor select { font:500 14px Inter, system-ui, sans-serif; padding:9px 12px; border-radius:10px;
                 border:1px solid var(--line); background:var(--card); color:var(--text); min-width:260px; }
.editor .meta { display:flex; flex-wrap:wrap; align-items:center; gap:10px; margin:10px 0 14px; }
.editor textarea { width:100%; min-height:360px; resize:vertical; padding:16px 18px; border-radius:12px;
                   border:1px solid var(--line); background:var(--bg); color:var(--text);
                   font:15px/1.75 Inter, system-ui, -apple-system, "Segoe UI", sans-serif; }
.editor textarea:focus, .editor select:focus { outline:2px solid var(--brand); outline-offset:1px; }
.editor .actions { display:flex; flex-wrap:wrap; gap:10px; align-items:center; margin-top:14px; }
.editor .actions button { width:auto; padding:10px 20px; }
.editor .actions .hint { color:var(--muted); font-size:12.5px; margin-left:auto; }
.notice { padding:10px 14px; border-radius:10px; font-size:14px; margin-bottom:14px; font-weight:500; }
.notice.ok { color:var(--green); background:var(--green-bg); }
.notice.bad { color:var(--red); background:var(--red-bg); }

.log { padding:8px 6px; font:13.5px/1.6 Inter, system-ui, -apple-system, "Segoe UI", sans-serif; max-height:360px; overflow:auto; }
.log > div { padding:6px 14px; border-radius:8px; }
.log > div:hover { background:var(--side); }
.log .warn { color:var(--amber); } .log .error { color:var(--red); }
.log .t { color:var(--muted); margin-right:14px; font-variant-numeric:tabular-nums; font-size:12.5px; display:inline-block; min-width:118px; }
.section-head form { margin:0; }
.section-head button { width:auto; padding:6px 14px; font-size:12.5px; }

.hero { display:flex; align-items:center; gap:24px; flex-wrap:wrap; border-radius:22px; padding:30px 34px;
        background:var(--bg-k); border:1px solid var(--line-k); color:var(--text); }
.hero.ok   { --c:var(--green);  --bg-k:var(--green-bg);  --line-k:var(--green); }
.hero.test { --c:var(--violet); --bg-k:var(--violet-bg); --line-k:var(--violet); }
.hero.wait { --c:var(--amber);  --bg-k:var(--amber-bg);  --line-k:var(--amber); }
.hero.bad  { --c:var(--red);    --bg-k:var(--red-bg);    --line-k:var(--red); }
.hero.none { --c:var(--muted);  --bg-k:var(--card);      --line-k:var(--line); }
.hero-icon { width:68px; height:68px; border-radius:50%; background:var(--c); color:var(--card);
             display:grid; place-items:center; flex:none; }
.hero-icon svg { width:34px; height:34px; stroke-width:2.4; }
.hero-text { flex:1; min-width:240px; }
.hero-day { font-size:13px; font-weight:600; color:var(--c); text-transform:uppercase; letter-spacing:.05em; }
.hero h1 { margin:4px 0 4px; font-size:27px; font-weight:700; letter-spacing:-.01em; }
.hero p { margin:0; color:var(--muted); font-size:15px; }
.hero ul { margin:14px 0 0; padding-left:18px; color:var(--muted); font-size:13.5px; }
.hero ul li { margin:2px 0; }
.hero-link { color:var(--c); font-weight:600; font-size:14px; text-decoration:none; white-space:nowrap; }
.hero-link:hover { text-decoration:underline; }

@media (max-width: 880px) {
  html { scroll-padding-top:72px; }
  .shell { grid-template-columns:minmax(0,1fr); }
  .side { position:sticky; top:0; z-index:30; height:auto; flex-direction:row; align-items:center; gap:12px;
          padding:10px 16px; padding-top:calc(10px + env(safe-area-inset-top, 0px));
          border-right:none; border-bottom:1px solid var(--line); }
  .brand { border:none; padding:0; font-size:16px; }
  .side-foot { margin:0 0 0 auto; border:none; padding:0; }
  .side-foot .help p, .side-foot .help strong { display:none; }
  .help { padding:0; border:none; background:none; }
  button { width:auto; }
  .side-foot button { padding:9px 16px; min-height:40px; }

  /* Navigation becomes a tab bar fixed to the bottom of the screen */
  .nav { position:fixed; left:0; right:0; bottom:0; z-index:40; margin:0; flex-direction:row; gap:0;
         background:var(--side); border-top:1px solid var(--line);
         padding:6px 8px calc(6px + env(safe-area-inset-bottom, 0px)); }
  .nav a { flex:1; flex-direction:column; justify-content:center; gap:3px; padding:8px 2px;
           font-size:11px; text-align:center; border-radius:10px; }
  .nav a svg { width:20px; height:20px; }
  .nav a.active { background:var(--brand-soft); color:var(--brand); }
  .nav a:active { background:var(--brand-soft); color:var(--brand); }

  .topbar { display:none; }
  .content { padding:16px 16px calc(96px + env(safe-area-inset-bottom, 0px)); max-width:none; }
  .section-head { margin:26px 0 12px; }
  .section-head h3 { font-size:19px; }
  .section-head > span, .section-head form span { display:none; }

  /* Status box */
  .hero { flex-direction:column; align-items:flex-start; padding:20px 18px; gap:14px; border-radius:18px; }
  .hero-icon { width:52px; height:52px; }
  .hero-icon svg { width:26px; height:26px; }
  .hero-text { min-width:0; width:100%; }
  .hero h1 { font-size:21px; line-height:1.25; }
  .hero p, .hero li { overflow-wrap:anywhere; }
  .hero-link { align-self:stretch; text-align:center; padding:11px; border:1px solid var(--c); border-radius:10px; }

  /* Overview cards: two per row */
  .cards { grid-template-columns:1fr 1fr; gap:10px; }
  .card { padding:14px; border-radius:14px; }
  .card .top { font-size:12.5px; gap:8px; }
  .icon { width:28px; height:28px; }
  .card .value { font-size:17px; margin-top:10px; overflow-wrap:anywhere; }
  .cards .card:last-child:nth-child(odd) { grid-column:1 / -1; }

  /* Reflections table: each row becomes its own card */
  #live-table { background:none; border:none; overflow:visible; }
  table, tbody, tr, td { display:block; width:100%; min-width:0; }
  tbody > tr:first-child { display:none; }
  tr { background:var(--card); border:1px solid var(--line); border-radius:14px; padding:4px 14px; margin-bottom:12px; }
  td { display:flex; justify-content:space-between; align-items:flex-start; gap:14px; padding:10px 0;
       border-bottom:1px solid var(--line); text-align:right; overflow-wrap:anywhere; }
  td:last-child { border-bottom:none; }
  td::before { color:var(--muted); font-size:12px; font-weight:600; text-align:left; flex:none; }
  td:nth-child(1)::before { content:"Day"; }
  td:nth-child(2)::before { content:"File"; }
  td:nth-child(3)::before { content:"Modified"; }
  td:nth-child(4)::before { content:"Uploaded"; }
  td:nth-child(5)::before { content:"Status"; }
  td[colspan]::before { content:none; }
  td:nth-child(5) { flex-wrap:wrap; }
  td:nth-child(5) .muted { flex-basis:100%; text-align:left; margin-top:2px; }
  td:nth-child(6) { justify-content:center; }
  td:nth-child(6):empty { display:none; }
  td:nth-child(6) a.link { padding:6px 12px; }

  /* Editor */
  .editor { padding:14px; }
  .editor .pick { flex-direction:column; align-items:stretch; gap:6px; }
  .editor select { min-width:0; width:100%; font-size:16px; min-height:44px; }
  .editor .meta { flex-direction:column; align-items:flex-start; gap:6px; }
  .editor textarea { min-height:280px; font-size:16px; padding:14px; }
  .editor .actions { flex-direction:column; align-items:stretch; }
  .editor .actions button { width:100%; min-height:46px; }
  .editor .actions .hint { margin:0; order:3; }

  /* Activity log: time above the message */
  .log { max-height:320px; padding:4px 2px; font-size:13px; }
  .log > div { padding:8px 12px; border-bottom:1px solid var(--line); overflow-wrap:anywhere; }
  .log .t { display:block; min-width:0; margin:0 0 2px; font-size:11.5px; }

  /* Reflection cards: day as the title, status right under it, big Edit button at the bottom */
  tr { display:flex; flex-direction:column; padding:6px 16px 4px; }
  td:nth-child(1) { order:1; justify-content:flex-start; text-align:left; font-size:16px; padding:10px 0 4px; border-bottom:none; }
  td:nth-child(1)::before { content:none; }
  td:nth-child(5) { order:2; padding-top:2px; }
  td:nth-child(2) { order:3; }
  td:nth-child(3) { order:4; }
  td:nth-child(4) { order:5; }
  td:nth-child(6) { order:6; border-bottom:none; padding:10px 0 12px; }
  td:nth-child(6) a.link { display:block; width:100%; text-align:center; padding:12px; font-size:14px;
                           background:var(--brand-soft); border-radius:10px; }
  td:nth-child(5) { text-align:left; justify-content:flex-start; }
  td:nth-child(5)::before { display:none; }
  td:nth-child(5) .muted { text-align:left; }
  button:active { transform:scale(.98); }
}

@media (max-width: 380px) {
  .cards { grid-template-columns:1fr; }
  .hero h1 { font-size:19px; }
  .brand { font-size:15px; }
}
"""

# Updates the status box, cards, table and activity log in place every few seconds.
# The page itself never reloads, so nothing jumps, and the editor is never touched while you type.
LIVE_JS = """
(function () {
  var busy = false;
  var first = document.getElementById('live-log');
  if (first) { first.scrollTop = first.scrollHeight; }
  function swap(doc, id) {
    var fresh = doc.getElementById(id), old = document.getElementById(id);
    if (fresh && old) { old.innerHTML = fresh.innerHTML; }
  }
  function refresh() {
    if (busy || document.hidden) { return; }
    busy = true;
    fetch('/', { credentials: 'same-origin', cache: 'no-store' })
      .then(function (r) { return r.ok ? r.text() : Promise.reject(); })
      .then(function (text) {
        var doc = new DOMParser().parseFromString(text, 'text/html');
        var box = document.getElementById('live-log');
        var atEnd = !box || box.scrollHeight - box.scrollTop - box.clientHeight < 40;
        ['live-hero', 'live-cards', 'live-table', 'live-log'].forEach(function (id) { swap(doc, id); });
        if (box && atEnd) { box.scrollTop = box.scrollHeight; }
        if (!document.getElementById('editor-text') && doc.getElementById('editor-text')) { swap(doc, 'live-editor'); }
        /* Keep the editor's badge and button wording current (Save & upload becomes Overwrite once it is on the site) */
        var of = document.querySelector('.edit-form'), nf = doc.querySelector('.edit-form');
        var ob = document.querySelector('.edit-form button[value=upload]'), nb = doc.querySelector('.edit-form button[value=upload]');
        if (of && nf && ob && nb && !ob.disabled && of.getAttribute('data-day') === nf.getAttribute('data-day')) {
          ob.textContent = nb.textContent;
          ob.setAttribute('data-busy', nb.getAttribute('data-busy'));
          ob.setAttribute('data-replace', nb.getAttribute('data-replace'));
          if (nb.getAttribute('onclick')) { ob.setAttribute('onclick', nb.getAttribute('onclick')); } else { ob.removeAttribute('onclick'); }
          var om = document.querySelector('.editor .meta'), nm = doc.querySelector('.editor .meta');
          if (om && nm) { om.innerHTML = nm.innerHTML; }
        }
      })
      .catch(function () {})
      .then(function () { busy = false; });
  }
  setInterval(refresh, 4000);
  document.addEventListener('visibilitychange', refresh);

  function setBusy(form, btn, text) {
    form.querySelectorAll('button').forEach(function (b) { b.disabled = true; });
    btn.setAttribute('data-label', btn.textContent);
    btn.textContent = text;
  }
  function unbusy(form, btn) {
    form.querySelectorAll('button').forEach(function (b) { b.disabled = false; });
    var label = btn.getAttribute('data-label');
    if (label) { btn.textContent = label; }
  }
  function waitForUpload(day, started) {
    return new Promise(function (resolve) {
      (function poll() {
        fetch('/status/' + day, { credentials: 'same-origin', cache: 'no-store' })
          .then(function (r) { return r.json(); })
          .then(function (s) {
            if (s.status !== 'uploading') { resolve(s); }
            else if (Date.now() - started > 300000) { resolve({ status: 'timeout', note: '' }); }
            else { setTimeout(poll, 2000); }
          })
          .catch(function () { setTimeout(poll, 3000); });
      })();
    });
  }
  document.addEventListener('submit', function (e) {
    var f = e.target;
    if (!f.classList || !f.classList.contains('edit-form')) { return; }
    e.preventDefault();
    var btn = e.submitter || f.querySelector('button[value=save]');
    var action = btn.value;
    var replaced = btn.getAttribute('data-replace') === '1';
    var day = f.getAttribute('data-day');
    var body = new URLSearchParams();
    body.set('content', document.getElementById('editor-text').value);
    body.set('action', action);
    setBusy(f, btn, action === 'upload' ? (btn.getAttribute('data-busy') || 'Saving and uploading...') : 'Saving...');
    fetch('/reading/' + day, {
      method: 'POST', credentials: 'same-origin',
      headers: { 'Content-Type': 'application/x-www-form-urlencoded', 'X-Requested-With': 'fetch' },
      body: body.toString()
    })
      .then(function (r) { return r.json(); })
      .then(function (res) {
        if (!res.ok) { unbusy(f, btn); alert(res.message); return; }
        if (action !== 'upload') { unbusy(f, btn); refresh(); alert('Saved. Your changes are stored.'); return; }
        return waitForUpload(day, Date.now()).then(function (s) {
          unbusy(f, btn); refresh();
          if (s.status === 'posted') { alert(replaced ? 'Done. The reflection on the website has been overwritten.' : 'Done. The reflection has been uploaded.'); }
          else if (s.status === 'dry-run') { alert('Saved. Test mode is on, so nothing was sent to the website.'); }
          else if (s.status === 'timeout') { alert('Still uploading. Check the activity log for the result.'); }
          else { alert((replaced ? 'Overwrite' : 'Upload') + ' failed: ' + (s.note || 'see the activity log.').replace(/^(Upload|Overwrite) failed: /, '')); }
        });
      })
      .catch(function () { unbusy(f, btn); alert('Something went wrong. Please try again.'); });
  });

  /* Highlights the matching menu item as you scroll (the bottom bar on phones, the sidebar on desktop) */
  var navLinks = document.querySelectorAll('.nav a');
  var targets = { 'live-hero': 'top', 'reflections': 'reflections', 'editor': 'editor', 'activity': 'activity' };
  function markActive(id) {
    navLinks.forEach(function (a) { a.classList.toggle('active', a.getAttribute('href') === '#' + id); });
  }
  if ('IntersectionObserver' in window) {
    var obs = new IntersectionObserver(function (entries) {
      entries.forEach(function (en) { if (en.isIntersecting) { markActive(targets[en.target.id]); } });
    }, { rootMargin: '-20% 0px -65% 0px' });
    Object.keys(targets).forEach(function (id) { var el = document.getElementById(id); if (el) { obs.observe(el); } });
  }

  var form = document.getElementById('run-form');
  if (form) {
    form.addEventListener('submit', function (e) {
      e.preventDefault();
      var btn = form.querySelector('button');
      btn.disabled = true; btn.textContent = 'Checking...';
      fetch('/run', { method: 'POST', credentials: 'same-origin' })
        .catch(function () {})
        .then(function () {
          setTimeout(function () { btn.disabled = false; btn.textContent = 'Run check now'; refresh(); }, 1500);
        });
    });
  }
})();
"""


def _fmt(value, pattern="%a %d %b, %H:%M") -> str:
    if not value:
        return "\u2014"
    moment = value if isinstance(value, datetime) else datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    return moment.astimezone(config.TZ).strftime(pattern)


def _esc(value) -> str:
    return html.escape(str(value or ""))


def _day_label(iso: str) -> str:
    return date.fromisoformat(iso).strftime("%a %d %b %Y")


def _card(icon: str, label: str, value: str, hint: str = "") -> str:
    hint_html = f"<div class='hint'>{_esc(hint)}</div>" if hint else ""
    return (
        f"<div class='card'><div class='top'><span class='icon'>{ICONS[icon]}</span>{_esc(label)}</div>"
        f"<div class='value'>{_esc(value)}</div>{hint_html}</div>"
    )


def _editor_section(selected: str, current: dict, days: list, msg: str) -> str:
    notice = ""
    if msg in NOTICES:
        kind, text = NOTICES[msg]
        notice = f"<div class='notice {kind}'>{_esc(text)}</div>"

    if not current:
        body = (
            "<div class='muted'>Nothing to edit yet. A reflection appears here as soon as it has been "
            "found in Drive.</div>"
        )
        return f"<div class='panel editor'>{notice}{body}</div>"

    options = ""
    for entry in days:
        label = _day_label(entry["target_date"]) + (" \u00b7 edited" if entry["edited_at"] else "")
        chosen = " selected" if entry["target_date"] == selected else ""
        options += f"<option value='{_esc(entry['target_date'])}'{chosen}>{_esc(label)}</option>"

    status = current["status"]
    replacing = status == "posted"
    confirm = (
        " onclick=\"return confirm('This reflection is already on the website. Overwrite it with this text?')\""
        if replacing else ""
    )
    up_label = "Overwrite on website" if replacing else "Save &amp; upload"
    up_busy = "Saving and overwriting..." if replacing else "Saving and uploading..."
    return f"""<div class="panel editor">
  {notice}
  <div class="pick">
    <label for="day-pick" class="muted">Reflection for</label>
    <select id="day-pick" onchange="location.href='/?day=' + this.value + '#editor'">{options}</select>
  </div>
  <div class="meta">
    <span class="badge {_esc(status)}">{_esc(STATUS_LABELS.get(status, status))}</span>
    <span class="muted">{_esc(current['file_name'])} &middot; file modified {_fmt(current['file_modified'])}</span>
  </div>
  <form method="post" class="edit-form" data-day="{_esc(selected)}" action="/reading/{_esc(selected)}">
    <textarea id="editor-text" name="content" spellcheck="true">
{_esc(current['content'])}</textarea>
    <div class="actions">
      <button type="submit" name="action" value="save" class="secondary">Save changes</button>
      <button type="submit" name="action" value="upload" data-busy="{up_busy}" data-replace="{1 if replacing else 0}"{confirm}>{up_label}</button>
      <span class="hint">Emojis are removed and spacing is tidied when you save.</span>
    </div>
  </form>
</div>"""


def _hero(today: date, logs: list) -> str:
    """The first thing a visitor sees: has today's reflection been uploaded?"""
    now = datetime.now(config.TZ)
    iso = today.isoformat()
    row = db.get_reading(iso)
    W = "Tomorrow's" if today > now.date() else "Today's"   # after 9 p.m. the box is about tomorrow's reflection
    day = f"{WEEKDAY_NAMES[today.weekday()].title()} {today:%d %b %Y}"
    status = row["status"] if row else "none"
    note = (row or {}).get("note") or ""
    next_times = [
        j.next_run_time for j in scheduler.get_jobs()
        if (j.id.startswith(f"retry-{iso}") or j.id.startswith(f"upload-{iso}")) and j.next_run_time
    ]
    next_try = _fmt(min(next_times), "%H:%M") if next_times else ""

    check = _SVG.format('<path d="m5 12.5 4.5 4.5L19 7.5"/>')
    clock = _SVG.format('<circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/>')
    alert = _SVG.format('<path d="M12 4v9"/><path d="M12 18h.01"/>')

    if status == "posted":
        kind, icon = "ok", check
        if note.startswith("Overwritten"):
            title = f"{W} reflection has been overwritten"
            sub = f"Overwritten at {_fmt(row.get('posted_at'), '%H:%M')} \u00b7 {row.get('file_name') or ''}"
        else:
            title = f"{W} reflection has been uploaded"
            sub = f"Uploaded at {_fmt(row.get('posted_at'), '%H:%M')} \u00b7 {row.get('file_name') or ''}"
    elif status == "dry-run":
        kind, icon = "test", check
        title = f"{W} reflection was found"
        sub = "Test mode is on, so nothing has been posted yet."
    elif status == "found":
        kind, icon = "wait", clock
        title = f"{W} reflection was found, but isn't uploaded yet"
        sub = f"File: {row.get('file_name') or ''}"
    elif status == "uploading":
        kind, icon = "wait", clock
        if note.startswith("Overwriting"):
            title = f"Overwriting {W.lower()} reflection\u2026"
            sub = "Replacing what is on the website now."
        else:
            title = f"Uploading {W.lower()} reflection\u2026"
            sub = f"File found: {row.get('file_name') or ''}. Sending it to the website now."
    elif status == "failed":
        kind, icon = "bad", alert
        title = f"{W} reflection was found, but the upload failed"
        sub = f"File: {row.get('file_name') or ''}"
    elif status == "waiting":
        kind, icon = "wait", clock
        title = f"{W} reflection is not uploaded yet"
        sub = (f"Still looking for {W.lower()} file. Next check at {next_try}." if next_try
               else f"Still looking for {W.lower()} file. It will check again soon.")
    elif status == "missing":
        kind, icon = "bad", alert
        title = f"{W} reflection was not uploaded"
        sub = "No matching file turned up after all the checks."
    elif today.weekday() not in config.ACTIVE_WEEKDAYS:
        kind, icon = "none", clock
        title, sub = "No upload is scheduled today", ""
    elif today > now.date():
        kind, icon = "wait", clock
        title = f"{W} reflection is not uploaded yet"
        sub = (f"It is looked for from {config.RUN_HOUR:02d}:00 and uploaded as soon as the file is found."
               if config.DAYS_AHEAD else "")
    else:
        kind, icon = "none", clock
        title = "No reflection has been recorded for today"
        sub = (f"It is looked for at {config.RUN_HOUR:02d}:00 and uploaded as soon as the file is found."
               if not config.DAYS_AHEAD else f"Every night at {config.RUN_HOUR:02d}:00 it looks for tomorrow's reflection.")

    why = ""
    if kind in ("wait", "bad", "none") and status != "uploading":
        lines = [note] if note else []
        for entry in logs:
            stamp = entry["ts"]
            moment = stamp if isinstance(stamp, datetime) else datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
            if moment.astimezone(config.TZ).date() == now.date() and entry["message"] not in lines:
                lines.append(entry["message"])
            if len(lines) >= 4:
                break
        if lines:
            items = "".join(f"<li>{_esc(line)}</li>" for line in lines)
            why = f"<ul>{items}</ul>"

    return (
        f"<section class='hero {kind}'><div class='hero-icon'>{icon}</div>"
        f"<div class='hero-text'><div class='hero-day'>{_esc(day)}</div>"
        f"<h1>{_esc(title)}</h1><p>{_esc(sub)}</p>{why}</div>"
        f"<a class='hero-link' href='#reflections'>See all reflections</a></section>"
    )


@app.get("/health")
def health():
    return {"ok": True}


@app.get("/", response_class=HTMLResponse, dependencies=[Depends(require_login)])
def dashboard(day: str = "", msg: str = ""):
    readings = db.recent_readings(30)
    logs = db.recent_logs(100)
    daily = scheduler.get_job("daily")
    next_run = _fmt(daily.next_run_time) if daily and daily.next_run_time else "\u2014"
    last_activity = _fmt(logs[0]["ts"]) if logs else "\u2014"
    mode = "Test mode" if config.DRY_RUN else "Live"
    mode_hint = "Nothing is uploaded" if config.DRY_RUN else "Uploading automatically"

    done = sum(1 for r in readings if r["status"] == "posted")
    found = sum(1 for r in readings if r["status"] == "dry-run")
    in_progress = sum(1 for r in readings if r["status"] in ("waiting", "uploading"))
    problems = sum(1 for r in readings if r["status"] in ("missing", "failed"))

    reading_rows = ""
    for r in readings:
        label = STATUS_LABELS.get(r["status"], r["status"])
        file_cell = _esc(r["file_name"]) or "<span class='muted'>&mdash;</span>"
        edit_cell = (
            f"<a class='link' href='/?day={_esc(r['target_date'])}#editor'>Edit</a>" if r.get("content") else ""
        )
        reading_rows += (
            f"<tr><td><strong>{_esc(_day_label(r['target_date']))}</strong></td>"
            f"<td>{file_cell}</td>"
            f"<td>{_fmt(r['file_modified'])}</td>"
            f"<td>{_fmt(r['posted_at'])}</td>"
            f"<td><span class='badge {_esc(r['status'])}'>{_esc(label)}</span>"
            f"<div class='muted'>{_esc(r['note'])}</div></td>"
            f"<td>{edit_cell}</td></tr>"
        )
    if not reading_rows:
        reading_rows = (
            "<tr><td colspan='6' class='muted'>No reflections yet. "
            "The first check runs at the scheduled time.</td></tr>"
        )

    log_rows = "".join(
        f"<div class='{_esc(entry['level'])}'><span class='t'>{_fmt(entry['ts'], '%d %b %H:%M:%S')}</span>{_esc(entry['message'])}</div>"
        for entry in reversed(logs)
    ) or "<div class='muted'>No activity yet.</div>"

    cards = "".join([
        _card("clock", "Next scheduled check", next_run),
        _card("pulse", "Last activity", last_activity),
        _card("check", "Uploaded (last 30 days)", str(done + found), f"{in_progress} in progress \u00b7 {problems} need attention"),
        _card("shield", "Mode", mode, mode_hint),
    ])

    # Which reading is open in the editor: the one asked for, else today's, else the newest.
    days = db.readings_with_content()
    available = [d["target_date"] for d in days]
    today_iso = datetime.now(config.TZ).date().isoformat()
    if day in available:
        selected = day
    elif today_iso in available:
        selected = today_iso
    else:
        selected = available[0] if available else ""
    current = db.get_reading(selected) if selected else None
    editor = _editor_section(selected, current, days, msg)
    hero = _hero(default_target(), logs)

    return f"""<!doctype html>
<html lang="en"><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="theme-color" content="#7834bb">
<title>{_esc(APP_NAME)} &middot; {_esc(APP_SUBTITLE)}</title>
<link rel="icon" type="image/svg+xml" href="/static/logo.svg">
<style>{CSS}</style>
</head><body>
<div class="shell">

<aside class="side">
  <div class="brand"><span class="mark">{LOGO}</span>{_esc(APP_NAME)}</div>
  <nav class="nav">
    <a class="active" href="#top">{ICONS['grid']}Overview</a>
    <a href="#reflections">{ICONS['book']}Reflections</a>
    <a href="#editor">{ICONS['edit']}Edit reading</a>
    <a href="#activity">{ICONS['list']}Activity</a>
  </nav>
  <div class="side-foot">
    <form class="help" id="run-form" method="post" action="/run">
      <strong>Need it now?</strong>
      <p>Check Drive for today's reflection straight away.</p>
      <button type="submit">Run check now</button>
    </form>
  </div>
</aside>

<div class="main" id="top">
  <div class="topbar">
    <div class="avatar">{LOGO}</div>
  </div>
  <div class="content">

    <div id="live-hero">{hero}</div>

    <div class="section-head"><h3>Overview</h3><span>Updates live &middot; times in {_esc(str(config.TZ))}</span></div>
    <div class="cards" id="live-cards">{cards}</div>

    <div class="section-head" id="reflections"><h3>Reflections</h3></div>
    <div class="panel tablewrap" id="live-table"><table>
    <tr><th>For day</th><th>File</th><th>File modified</th><th>Uploaded at</th><th>Status</th><th></th></tr>
    {reading_rows}
    </table></div>

    <div class="section-head" id="editor"><h3>Edit reading</h3><span>Pick a day, change the text, save</span></div>
    <div id="live-editor">{editor}</div>

    <div class="section-head" id="activity"><h3>Activity</h3>
      <form method="post" action="/clear-log" onsubmit="return confirm('Clear the whole activity log?')">
        <span>Oldest at the top, newest at the bottom &nbsp;</span><button type="submit" class="secondary">Clear log</button>
      </form>
    </div>
    <div class="panel log" id="live-log">{log_rows}</div>

  </div>
</div>

</div>
<script>{LIVE_JS}</script>
</body></html>"""


@app.post("/reading/{day}", dependencies=[Depends(require_login)])
async def save_edit(day: str, request: Request):
    try:
        target = date.fromisoformat(day)
    except ValueError:
        raise HTTPException(status_code=404)
    existing = db.get_reading(day)
    if not existing:
        raise HTTPException(status_code=404)
    replacing = existing["status"] == "posted"   # already on the website: this upload is an overwrite

    form = parse_qs((await request.body()).decode("utf-8", errors="replace"), keep_blank_values=True)
    ajax = request.headers.get("x-requested-with") == "fetch"
    action = form.get("action", ["save"])[0]
    content = clean_text(form.get("content", [""])[0], reflow=False)
    if not content:
        if ajax:
            return JSONResponse({"ok": False, "message": "The reading can't be empty, so nothing was changed."})
        return RedirectResponse(f"/?day={day}&msg=empty#editor", status_code=303)

    db.update_content(day, content)
    db.log("info", f"Edited the {_title(target)} reflection by hand")
    msg = "saved"
    if action == "upload":
        # Runs in the background; the page polls /status/<day> and shows an alert when it finishes.
        db.set_status(day, "uploading", "Overwriting the reflection on the website" if replacing else "Uploading to the website")
        scheduler.add_job(upload_edit, args=[day, replacing])
        msg = "uploading"
    if ajax:
        return JSONResponse({"ok": True, "message": msg})
    return RedirectResponse(f"/?day={day}&msg={msg}#editor", status_code=303)


@app.get("/status/{day}", dependencies=[Depends(require_login)])
def reading_status(day: str):
    row = db.get_reading(day)
    if not row:
        raise HTTPException(status_code=404)
    return {"status": row["status"], "note": row.get("note") or ""}


@app.post("/run", dependencies=[Depends(require_login)])
def run_now():
    scheduler.add_job(run_check, args=[None, 1])
    return RedirectResponse("/", status_code=303)


@app.post("/clear-log", dependencies=[Depends(require_login)])
def clear_log():
    db.clear_logs()
    db.log("info", "Activity log cleared.")
    return RedirectResponse("/#activity", status_code=303)
