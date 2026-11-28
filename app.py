import html
import re
import secrets
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.parse import parse_qs

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.date import DateTrigger
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from fastapi.staticfiles import StaticFiles

import config
import db
from drive_client import get_drive, list_recent_files, read_text
from filters import WEEKDAY_NAMES, choose_file, window_start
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


# --------------------------------------------------------------------------
# The daily job
# --------------------------------------------------------------------------
def _title(target: date) -> str:
    return f"{WEEKDAY_NAMES[target.weekday()].title()} {target:%d %b %Y}"


def _fetch_and_upload(drive, files, target: date, attempt: int, start: datetime):
    """
    Finds `target`'s file among `files`, cleans its text, stores it and uploads it.
    Returns None on success, or a short reason when the reflection isn't ready.
    """
    day_name = WEEKDAY_NAMES[target.weekday()].title()
    chosen, notes = choose_file(files, target, start=start)
    for note in notes[-5:]:
        db.log("info", note)
    if chosen is None:
        return f"No {day_name} reflection found yet"

    text = clean_text(read_text(drive, chosen))
    if not text:
        return f"'{chosen['name']}' is empty"

    # Keep the text first, so it appears on the dashboard (and survives) even if the upload fails.
    db.save_reading(
        target.isoformat(), day_name, chosen["name"], chosen["modifiedTime"],
        "waiting", attempt, "Fetched, uploading", content=text,
    )
    result = post_reading(target, text)
    db.save_reading(target.isoformat(), day_name, chosen["name"], chosen["modifiedTime"], result, attempt)
    verb = "Uploaded" if result == "posted" else "Found"
    db.log("info", f"{verb} '{chosen['name']}' for {day_name} {target:%d %b}")
    return None


def run_check(target_iso=None, attempt=1):
    """Looks for today's reflection. If it isn't in Drive yet, tries again later."""
    now = datetime.now(config.TZ)
    base = date.fromisoformat(target_iso) if target_iso else now.date()
    day_name = WEEKDAY_NAMES[base.weekday()].title()

    main_due = True
    if base.weekday() not in config.ACTIVE_WEEKDAYS:
        db.log("info", f"{day_name} is not an upload day. Skipping.")
        main_due = False
    elif db.should_skip(base.isoformat()):
        db.log("info", f"{day_name} {base:%d %b}: already uploaded. Nothing to do.")
        main_due = False

    if not main_due:
        return

    if main_due:
        db.log("info", f"Checking for the {day_name} reflection (attempt {attempt} of {config.MAX_ATTEMPTS})")
    start = window_start(base)  # 5 p.m. the day before
    try:
        drive = get_drive()
        files = list_recent_files(drive, start)
    except Exception as exc:  # network blips, expired sign-in, etc.
        db.log("error", f"{type(exc).__name__}: {exc}")
        if main_due:
            _retry_or_give_up(base, attempt, f"Error: {type(exc).__name__}")
        return

    if main_due:
        try:
            reason = _fetch_and_upload(drive, files, base, attempt, start)
            if reason:
                _retry_or_give_up(base, attempt, reason)
        except Exception as exc:
            db.log("error", f"{type(exc).__name__}: {exc}")
            _retry_or_give_up(base, attempt, f"Error: {type(exc).__name__}")


def _retry_or_give_up(target: date, attempt: int, reason: str):
    day_name = WEEKDAY_NAMES[target.weekday()].title()
    if attempt < config.MAX_ATTEMPTS:
        when = datetime.now(config.TZ) + timedelta(minutes=config.RETRY_MINUTES)
        scheduler.add_job(
            run_check,
            DateTrigger(run_date=when),
            args=[target.isoformat(), attempt + 1],
            id=f"retry-{target}-{attempt + 1}",
            replace_existing=True,
        )
        db.save_reading(target.isoformat(), day_name, "", "", "waiting", attempt, reason)
        db.log("warn", f"{reason}. Will check again at {when:%H:%M}.")
    else:
        db.save_reading(target.isoformat(), day_name, "", "", "missing", attempt, reason)
        db.log("error", f"Gave up on {day_name} {target:%d %b} after {attempt} attempts. {reason}.")


def keep_alive():
    """Fetches this app's own public /health page so a free Render instance doesn't fall asleep."""
    import os
    import urllib.request

    base = os.getenv("KEEP_ALIVE_URL") or os.getenv("RENDER_EXTERNAL_URL") or "https://reflection-uploader.onrender.com"
    if not base:
        return
    try:
        urllib.request.urlopen(base.rstrip("/") + "/health", timeout=20).read()
    except Exception:
        pass  # nothing to do; the next ping tries again


def _catch_up():
    """Retry jobs live in memory, so a restart would lose them. Pick the day back up."""
    now = datetime.now(config.TZ)
    today = now.date()
    in_window = config.RUN_HOUR <= now.hour < config.RUN_HOUR + config.MAX_ATTEMPTS
    if in_window and today.weekday() in config.ACTIVE_WEEKDAYS and not db.already_posted(today.isoformat()):
        scheduler.add_job(
            run_check,
            DateTrigger(run_date=now + timedelta(seconds=10)),
            args=[None, 1],
            id="catch-up",
            replace_existing=True,
        )
        db.log("info", "Service restarted during the checking window. Running a check now.")


@asynccontextmanager
async def lifespan(app: FastAPI):
    if not config.DRY_RUN and not config.DASHBOARD_PASSWORD:
        raise RuntimeError("Set DASHBOARD_PASSWORD before turning DRY_RUN off: otherwise anyone with the link could post.")
    db.init_db()
    scheduler.add_job(
        run_check,
        CronTrigger(hour=config.RUN_HOUR, minute=0, timezone=config.TZ),
        id="daily",
        replace_existing=True,
    )
    scheduler.add_job(keep_alive, "interval", seconds=30, id="keep-alive", replace_existing=True, max_instances=1)
    scheduler.start()
    db.log("info", f"{APP_NAME} {APP_SUBTITLE} started ({'TEST MODE' if config.DRY_RUN else 'LIVE'})")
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
    "waiting": "Waiting for file",
    "missing": "Not found",
}

NOTICES = {
    "saved": ("ok", "Changes saved."),
    "uploaded": ("ok", "Changes saved and uploaded."),
    "tested": ("ok", "Changes saved. Test mode is on, so nothing was actually sent."),
    "failed": ("bad", "Changes saved, but the upload failed. See the activity log below."),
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
* { box-sizing:border-box; }
html { scroll-behavior:smooth; }
body { margin:0; background:var(--bg); color:var(--text);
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
button.secondary { background:var(--card); color:var(--text); border:1px solid var(--line); }

/* Main */
.main { min-width:0; }
.topbar { display:flex; align-items:center; justify-content:flex-end; padding:26px 32px 0; }
.avatar { width:42px; height:42px; border-radius:50%; background:var(--avatar); display:grid; place-items:center;
          color:var(--brand-ink); }
.avatar svg { width:16px; }
.content { padding:28px 32px 48px; max-width:1100px; }

.banner { position:relative; overflow:hidden; border-radius:22px; padding:36px 48px; color:#fff;
          background:linear-gradient(100deg, #7834bb 0%, #7834bb 62%, #6a2aa8 100%); }
.banner h1 { margin:0; font-size:25px; font-weight:600; letter-spacing:-.01em; }
.banner p { margin:6px 0 0; font-size:15px; opacity:.92; max-width:520px; }
.banner-art { position:absolute; right:0; top:0; height:100%; width:46%; pointer-events:none; }

.section-head { display:flex; align-items:baseline; justify-content:space-between; margin:34px 0 14px; gap:12px; }
.section-head h3 { margin:0; font-size:22px; font-weight:700; letter-spacing:-.01em; }
.section-head span { color:var(--muted); font-size:13px; }

.cards { display:grid; grid-template-columns:repeat(auto-fit,minmax(200px,1fr)); gap:16px; }
.card { background:var(--card); border:1px solid var(--line); border-radius:16px; padding:18px 20px; }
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
.waiting { color:var(--amber); background:var(--amber-bg); }
.missing { color:var(--red); background:var(--red-bg); }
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

.log { padding:10px 20px; font:12.5px/1.75 ui-monospace, Consolas, monospace; max-height:340px; overflow:auto; }
.log .warn { color:var(--amber); } .log .error { color:var(--red); }
.log .t { color:var(--muted); margin-right:10px; }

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

@media (max-width: 520px) {
  .hero { padding:22px 20px; gap:16px; }
  .hero-icon { width:52px; height:52px; } .hero-icon svg { width:26px; height:26px; }
  .hero h1 { font-size:21px; }
  .section-head h3 { font-size:19px; }
  .editor select { min-width:0; width:100%; }
}

@media (max-width: 880px) {
  .shell { grid-template-columns:1fr; }
  .side { position:static; height:auto; flex-direction:row; align-items:center; gap:14px; padding:14px 18px;
          border-right:none; border-bottom:1px solid var(--line); }
  .brand { border:none; padding:0; }
  .nav, .side-foot .help p, .help strong { display:none; }
  .side-foot { margin:0 0 0 auto; border:none; padding:0; }
  .help { padding:0; border:none; background:none; }
  button { width:auto; }
  .topbar { padding:20px 18px 0; } .content { padding:20px 18px 40px; }
  .banner { padding:26px 24px; } .banner-art { opacity:.5; }
  .editor { padding:14px; } .editor .actions .hint { margin-left:0; width:100%; }
}
"""

BANNER_ART = (
    '<svg class="banner-art" viewBox="0 0 400 130" preserveAspectRatio="xMaxYMid slice" aria-hidden="true">'
    '<defs><linearGradient id="g1" x1="0" y1="0" x2="1" y2="1"><stop offset="0" stop-color="#8a45cf"/>'
    '<stop offset="1" stop-color="#5a2391"/></linearGradient>'
    '<linearGradient id="g2" x1="0" y1="0" x2="1" y2="1"><stop offset="0" stop-color="#5b2594"/>'
    '<stop offset="1" stop-color="#401c63"/></linearGradient></defs>'
    '<polygon points="120,0 400,0 400,130 270,130" fill="url(#g1)" opacity=".75"/>'
    '<polygon points="250,0 400,0 400,100 360,130 330,130" fill="url(#g2)"/>'
    '</svg>'
)

# Refreshes the page every 30 seconds, but never while someone is typing in the editor.
REFRESH_JS = """
(function () {
  var box = document.getElementById('editor-text'), dirty = false;
  if (box) {
    box.addEventListener('input', function () { dirty = true; });
    box.form.addEventListener('submit', function () { dirty = false; });
  }
  setInterval(function () {
    var typing = document.activeElement && document.activeElement.tagName === 'TEXTAREA';
    if (!dirty && !typing) { location.reload(); }
  }, 30000);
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
    confirm = (
        " onclick=\"return confirm('This reflection was already uploaded. Upload it again?')\""
        if status == "posted" else ""
    )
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
  <form method="post" action="/reading/{_esc(selected)}">
    <textarea id="editor-text" name="content" spellcheck="true">
{_esc(current['content'])}</textarea>
    <div class="actions">
      <button type="submit" name="action" value="save" class="secondary">Save changes</button>
      <button type="submit" name="action" value="upload"{confirm}>Save &amp; upload</button>
      <span class="hint">Emojis are removed and spacing is tidied when you save.</span>
    </div>
  </form>
</div>"""


def _hero(today: date, logs: list) -> str:
    """The first thing a visitor sees: has today's reflection been uploaded?"""
    now = datetime.now(config.TZ)
    iso = today.isoformat()
    row = db.get_reading(iso)
    row = dict(row) if row else None
    day = f"{WEEKDAY_NAMES[today.weekday()].title()} {today:%d %b %Y}"
    status = row["status"] if row else "none"
    note = (row or {}).get("note") or ""
    retry_times = [
        j.next_run_time for j in scheduler.get_jobs()
        if j.id.startswith(f"retry-{iso}") and j.next_run_time
    ]
    next_try = _fmt(min(retry_times), "%H:%M") if retry_times else ""

    check = _SVG.format('<path d="m5 12.5 4.5 4.5L19 7.5"/>')
    clock = _SVG.format('<circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/>')
    alert = _SVG.format('<path d="M12 4v9"/><path d="M12 18h.01"/>')

    if status == "posted":
        kind, icon = "ok", check
        title = "Today's reflection is uploaded"
        sub = f"Uploaded at {_fmt(row.get('posted_at'), '%H:%M')} \u00b7 {row.get('file_name') or ''}"
    elif status == "dry-run":
        kind, icon = "test", check
        title = "Today's reflection was found"
        sub = "Test mode is on, so nothing has been posted yet."
    elif status == "waiting":
        kind, icon = "wait", clock
        title = "Today's reflection is not uploaded yet"
        sub = (f"Still looking for today's file. Next check at {next_try}." if next_try
               else "Still looking for today's file. It will check again soon.")
    elif status == "missing":
        kind, icon = "bad", alert
        title = "Today's reflection was not uploaded"
        sub = "No matching file turned up after all the checks."
    elif today.weekday() not in config.ACTIVE_WEEKDAYS:
        kind, icon = "none", clock
        title, sub = "No upload is scheduled today", ""
    elif now.hour < config.RUN_HOUR:
        kind, icon = "none", clock
        title = "Today's check hasn't run yet"
        sub = f"The first check runs at {config.RUN_HOUR:02d}:00."
    else:
        kind, icon = "none", clock
        title = "No result for today yet"
        sub = "The check may be running right now. Refresh in a minute."

    why = ""
    if kind in ("wait", "bad", "none") and (note or logs):
        lines = [note] if note else []
        for entry in logs:
            stamp = entry["ts"]
            moment = stamp if isinstance(stamp, datetime) else datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
            if moment.astimezone(config.TZ).date() == today and entry["message"] not in lines:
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
    logs = db.recent_logs(60)
    daily = scheduler.get_job("daily")
    next_run = _fmt(daily.next_run_time) if daily and daily.next_run_time else "\u2014"
    last_activity = _fmt(logs[0]["ts"]) if logs else "\u2014"
    mode = "Test mode" if config.DRY_RUN else "Live"
    mode_hint = "Nothing is uploaded" if config.DRY_RUN else "Uploading automatically"

    done = sum(1 for r in readings if r["status"] == "posted")
    found = sum(1 for r in readings if r["status"] == "dry-run")
    waiting = sum(1 for r in readings if r["status"] == "waiting")
    missing = sum(1 for r in readings if r["status"] == "missing")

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
        f"<div class='{_esc(entry['level'])}'><span class='t'>{_fmt(entry['ts'], '%d %b %H:%M')}</span>{_esc(entry['message'])}</div>"
        for entry in logs
    ) or "<div class='muted'>No activity yet.</div>"

    cards = "".join([
        _card("clock", "Next scheduled check", next_run),
        _card("pulse", "Last activity", last_activity),
        _card("check", "Uploaded (last 30 days)", str(done + found), f"{waiting} waiting \u00b7 {missing} not found"),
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
    hero = _hero(datetime.now(config.TZ).date(), logs)

    return f"""<!doctype html>
<html lang="en"><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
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
    <form class="help" method="post" action="/run">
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

    {hero}

    <div class="section-head"><h3>Overview</h3><span>Refreshes every 30 seconds &middot; times in {_esc(str(config.TZ))}</span></div>
    <div class="cards">{cards}</div>

    <div class="section-head" id="reflections"><h3>Reflections</h3></div>
    <div class="panel tablewrap"><table>
    <tr><th>For day</th><th>File</th><th>File modified</th><th>Uploaded at</th><th>Status</th><th></th></tr>
    {reading_rows}
    </table></div>

    <div class="section-head" id="editor"><h3>Edit reading</h3><span>Pick a day, change the text, save</span></div>
    {editor}

    <div class="section-head" id="activity"><h3>Activity</h3></div>
    <div class="panel log">{log_rows}</div>

  </div>
</div>

</div>
<script>{REFRESH_JS}</script>
</body></html>"""


@app.post("/reading/{day}", dependencies=[Depends(require_login)])
async def save_edit(day: str, request: Request):
    try:
        target = date.fromisoformat(day)
    except ValueError:
        raise HTTPException(status_code=404)
    if not db.get_reading(day):
        raise HTTPException(status_code=404)

    form = parse_qs((await request.body()).decode("utf-8", errors="replace"), keep_blank_values=True)
    action = form.get("action", ["save"])[0]
    content = clean_text(form.get("content", [""])[0], reflow=False)
    if not content:
        return RedirectResponse(f"/?day={day}&msg=empty#editor", status_code=303)

    db.update_content(day, content)
    db.log("info", f"Edited the {_title(target)} reflection by hand")
    msg = "saved"
    if action == "upload":
        try:
            result = await run_in_threadpool(post_reading, target, content, True)
            db.mark_uploaded(day, result)
            msg = "uploaded" if result == "posted" else "tested"
            db.log("info", f"{'Uploaded' if result == 'posted' else 'Test-uploaded'} the edited {_title(target)} reflection")
        except Exception as exc:
            db.log("error", f"Upload of the edited {_title(target)} reflection failed: {type(exc).__name__}: {exc}")
            msg = "failed"
    return RedirectResponse(f"/?day={day}&msg={msg}#editor", status_code=303)


@app.post("/run", dependencies=[Depends(require_login)])
def run_now():
    scheduler.add_job(run_check, args=[None, 1])
    return RedirectResponse("/", status_code=303)
