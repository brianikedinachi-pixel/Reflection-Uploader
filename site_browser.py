"""The browser half of posting. It runs as its own small process (see poster.py), so a crash or a
slow page can never take the dashboard down, and Chromium's memory is freed after every run.

Flow: open /dashboard/readings -> sign in if asked -> open /dashboard/readings/<date>
      -> under "Daily Reflection (optional)" fill Title and Reflection -> save -> reload and
      check the text is really there.
Your password is only ever read from SITE_EMAIL / SITE_PASSWORD (.env or Render settings).

Run by hand for a check that changes nothing:   py test_site.py
"""
import json
import re
import sys
from contextlib import contextmanager
from datetime import date, datetime
from pathlib import Path
from urllib.parse import urlparse

import config

_DATA_DIR = Path(config.DB_PATH).resolve().parent
SESSION_PATH = _DATA_DIR / "site_session.json"   # remembers the sign-in between runs
DEBUG_DIR = _DATA_DIR / "debug"                  # screenshots and page notes when something fails


# A normal desktop Chrome identity; the default headless one is sometimes refused by login pages.
_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"


class SiteError(Exception):
    """Something on the website didn't behave as expected."""


class SessionLost(SiteError):
    """The site sent us back to the sign-in page in the middle of the job."""


_TRAIL = []   # the last few steps, shown in error messages so a failure explains itself
_STATE = {"started": False}   # True once this run has loaded a page and is signed in


def _note(page, text: str):
    try:
        _TRAIL.append(f"{text} @ {urlparse(page.url).path[:40]}")
    except Exception:
        _TRAIL.append(text)


def _trail() -> str:
    return " > ".join(_TRAIL[-8:]) or "none"


# --------------------------------------------------------------------------
# Browser helpers
# --------------------------------------------------------------------------
def _settle(page, ms: int = 8000):
    try:
        page.wait_for_load_state("load", timeout=15000)
    except Exception:
        pass
    try:
        page.wait_for_load_state("networkidle", timeout=ms)
    except Exception:
        pass


def _is_login_page(page) -> bool:
    url = page.url.lower()
    if "/auth/login" in url or "auth0.com" in url or "/u/login" in url:
        return True
    try:
        return page.locator('input[type="password"]:visible').count() > 0
    except Exception:
        return False


def _wait_for_email_box(page, selector: str, ms: int) -> bool:
    try:
        page.wait_for_selector(selector, state="visible", timeout=ms)
        return True
    except Exception:
        return False


def _describe_page(page) -> str:
    """A short list of what is visible on the page, so a failure explains itself in the dashboard log."""
    try:
        items = page.evaluate(
            """() => Array.from(document.querySelectorAll('input,button,a[href],iframe'))
                 .filter(e => e.offsetParent !== null)
                 .slice(0, 14)
                 .map(e => [e.tagName.toLowerCase(), e.type || '', e.name || e.id || '',
                            (e.innerText || e.placeholder || e.getAttribute('aria-label') || '').trim().slice(0, 30)]
                            .filter(Boolean).join(':'))"""
        )
        return f"URL {page.url[:120]} | title '{page.title()[:60]}' | visible: {', '.join(items) or 'nothing'}"
    except Exception:
        return f"URL {page.url[:120]}"


# Any visible box a person could type an email into (never the password, checkboxes or buttons).
_FORM_FIELD = (
    'input:visible:not([type="password"]):not([type="hidden"]):not([type="checkbox"])'
    ':not([type="radio"]):not([type="submit"]):not([type="button"])'
)


def _email_box(page, selector: str):
    """The email box: a known name or type first, else the first text box in the same form as the password box."""
    known = page.locator(selector)
    for i in range(min(known.count(), 4)):
        if known.nth(i).is_visible():
            return known.nth(i)
    password = page.locator('input[type="password"]:visible')
    if password.count():
        near = password.first.locator("xpath=ancestor::form[1]").locator(_FORM_FIELD)
        if near.count():
            return near.first
        anywhere = page.locator(_FORM_FIELD)
        if anywhere.count():
            return anywhere.first
    return None


def _describe_content(page) -> str:
    """Headings, buttons and the page address, so a failure explains itself in the dashboard log."""
    try:
        seen = page.evaluate(
            """() => {
              const vis = e => e.offsetParent !== null;
              const text = e => (e.innerText || '').trim().slice(0, 32);
              const pick = sel => Array.from(document.querySelectorAll(sel)).filter(vis).map(text).filter(Boolean).slice(0, 10);
              return [pick('h1,h2,h3,h4'), pick('button')];
            }"""
        )
        return f"URL {page.url[:100]} | headings: {seen[0]} | buttons: {seen[1]}"
    except Exception:
        return f"URL {page.url[:100]}"


def _sign_in(page):
    if not (config.SITE_EMAIL and config.SITE_PASSWORD):
        raise SiteError("SITE_EMAIL and SITE_PASSWORD are not set (.env or Render's Environment settings).")
    email_sel = (
        'input[type="email"], input[name="username"], input[name="email"], input[name="email_or_phone"], '
        'input[autocomplete="username"], input#username, input[placeholder*="@"]'
    )
    if not _wait_for_email_box(page, email_sel, 10000) and page.locator('input[type="password"]:visible').count() == 0:
        # Some sites show a landing page with a 'Log in' button before the real form. Click it (never a Google button).
        for pattern in (r"^\s*(log\s?in|sign\s?in)\b", r"continue|get started|email"):
            for role in ("button", "link"):
                found = page.get_by_role(role, name=re.compile(pattern, re.I))
                clicked = False
                for i in range(min(found.count(), 4)):
                    try:
                        if re.search("google|apple|facebook|microsoft", found.nth(i).inner_text(), re.I):
                            continue
                        found.nth(i).click()
                        clicked = True
                        break
                    except Exception:
                        continue
                if clicked:
                    _settle(page, 5000)
                    if _wait_for_email_box(page, email_sel, 15000):
                        break
            if _wait_for_email_box(page, email_sel, 1500):
                break
    email = _email_box(page, email_sel)
    if email is None:
        raise SiteError(
            "Couldn't find the email box on the sign-in page. It may still be loading, or the site may be "
            "blocking the automated browser (a captcha). What the page showed: " + _describe_page(page)
        )
    email.fill(config.SITE_EMAIL)
    password = page.locator('input[type="password"]:visible')
    if password.count() == 0:            # two-step sign-in: email first, then password
        email.press("Enter")
        try:
            password.first.wait_for(state="visible", timeout=20000)
        except Exception:
            raise SiteError("The password box never appeared after entering the email.")
    password.first.fill(config.SITE_PASSWORD)
    submit = password.first.locator("xpath=ancestor::form[1]").locator('button[type="submit"], input[type="submit"]')
    if submit.count():
        submit.first.click()
    else:
        password.first.press("Enter")
    try:
        page.wait_for_url(
            lambda url: "auth0.com" not in url and "/auth/" not in url and "/u/" not in url,
            timeout=60000,
        )
    except Exception:
        raise SiteError(
            "Signing in didn't finish (wrong email or password, a captcha, or a code sent to the email). "
            "What the page showed: " + _describe_page(page)
        )
    # Some sites bounce through a callback page before landing on the dashboard. Let that finish first.
    try:
        page.wait_for_url(lambda url: "/dashboard" in url, timeout=15000)
    except Exception:
        pass
    _settle(page)


def _open_in_app(page, url: str) -> bool:
    """Gets to `url` the way a person does: by clicking its link in the page we are on (no fresh page load)."""
    path = urlparse(url).path.rstrip("/")
    link = page.locator(f'a[href="{path}"], a[href="{path}/"]')
    for i in range(min(link.count(), 3)):
        try:
            link.nth(i).click(timeout=5000)
            page.wait_for_url(lambda u: urlparse(u).path.rstrip("/") == path, timeout=15000)
            _settle(page)
            return True
        except Exception:
            continue
    return False


def _store_note(page) -> str:
    """What the browser holds right after sign-in (names only, never values). Shown in the trail for diagnosis."""
    try:
        cookies = sorted({c["name"] for c in page.context.cookies()})
        keys = page.evaluate("() => [Object.keys(localStorage).length, Object.keys(sessionStorage).length]")
        return f"cookies={cookies} localStorage={keys[0]} sessionStorage={keys[1]}"
    except Exception:
        return "storage unreadable"


def _start(page):
    """The ONE fresh page load of a run. Signs in if asked. After this, pages are opened by clicking links only,
    because a fresh load of a dashboard address sent this browser back to the sign-in page every time."""
    list_url = f"{config.SITE_BASE_URL}/dashboard/readings"
    page.goto(list_url, wait_until="domcontentloaded")
    _settle(page)
    page.wait_for_timeout(2500)  # a late redirect to the login page shows up here
    if not _is_login_page(page):
        _note(page, "opened")
        _STATE["started"] = True
        return
    _note(page, "sign-in needed")
    _sign_in(page)
    page.wait_for_timeout(2500)
    _settle(page)
    _note(page, "signed in; " + _store_note(page))
    try:
        _DATA_DIR.mkdir(parents=True, exist_ok=True)
        page.context.storage_state(path=str(SESSION_PATH))
    except Exception:
        pass
    if _is_login_page(page):
        raise SiteError(
            "Still on the sign-in page right after signing in. Steps: " + _trail()
            + ". What the page showed: " + _describe_page(page)
        )
    _STATE["started"] = True


def _to_list(page):
    """Gets to the readings list by clicking the menu link (no fresh load)."""
    list_url = f"{config.SITE_BASE_URL}/dashboard/readings"
    if urlparse(page.url).path.rstrip("/") == "/dashboard/readings":
        return
    if _open_in_app(page, list_url):
        _note(page, "readings list opened by menu click")
        return
    # Last resort: a fresh load. If the site refuses it, say so plainly.
    page.goto(list_url, wait_until="domcontentloaded")
    _settle(page)
    page.wait_for_timeout(2500)
    if _is_login_page(page):
        raise SessionLost(
            "Couldn't find a 'Readings' link to click, and opening the list directly sends the browser to "
            "the sign-in page. Steps: " + _trail() + ". What the page showed: " + _describe_content(page)
        )
    _note(page, "readings list opened by address")


def _dump(page, why: str) -> str:
    """Saves a screenshot and a list of the page's fields so a failure can be diagnosed. No typed values are saved."""
    try:
        DEBUG_DIR.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(config.TZ).strftime("%Y%m%d-%H%M%S")
        shot = DEBUG_DIR / f"{stamp}.png"
        page.screenshot(path=str(shot), full_page=True)
        info = page.evaluate(
            """() => Array.from(document.querySelectorAll('input,textarea,button,label,select,h1,h2,h3,h4'))
                 .slice(0, 150).map(e => [e.tagName.toLowerCase(), e.type || '', e.name || '',
                 e.placeholder || '', e.getAttribute('aria-label') || '',
                 (e.innerText || '').trim().slice(0, 60)].join(' | '))"""
        )
        (DEBUG_DIR / f"{stamp}.txt").write_text(
            f"{why}\nURL: {page.url}\nTitle: {page.title()}\n\n" + "\n".join(info), encoding="utf-8"
        )
        return str(shot)
    except Exception:
        return ""


@contextmanager
def _browser(headless: bool):
    from playwright.sync_api import sync_playwright

    _DATA_DIR.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=headless, args=["--disable-dev-shm-usage", "--disable-gpu"])
        context = None
        if SESSION_PATH.exists():
            try:
                context = browser.new_context(storage_state=str(SESSION_PATH), viewport={"width": 1280, "height": 1500}, user_agent=_UA)
            except Exception:
                SESSION_PATH.unlink(missing_ok=True)
        if context is None:
            context = browser.new_context(viewport={"width": 1280, "height": 1500}, user_agent=_UA)
        context.set_default_timeout(30000)
        page = context.new_page()
        try:
            yield page
        finally:
            context.close()
            browser.close()


# --------------------------------------------------------------------------
# Finding the fields on the reading page
# --------------------------------------------------------------------------
def _value(box) -> str:
    try:
        return box.input_value()
    except Exception:
        return box.inner_text()


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", text or "").strip()


def _find_fields(page):
    """Returns (title_box, reflection_box, scope) from the 'Daily Reflection' section."""
    scope = None
    marker = page.get_by_text(re.compile(r"daily\s+reflection", re.I))
    for _ in range(30):  # the page may still be loading, or only draw lower sections once scrolled to
        if marker.count() > 0:
            break
        if _is_login_page(page):
            raise SessionLost("The site sent us back to the sign-in page. Steps: " + _trail())
        try:
            page.evaluate(
                """() => { window.scrollTo(0, document.body.scrollHeight);
                           document.querySelectorAll('*').forEach(e => {
                             if (e.scrollHeight > e.clientHeight + 40 && /(auto|scroll)/.test(getComputedStyle(e).overflowY)) {
                               e.scrollTop = e.scrollHeight; } }); }"""
            )
        except Exception:
            pass
        page.wait_for_timeout(1000)
    if marker.count() == 0:
        raise SiteError(
            "This day's page has no 'Daily Reflection' section. The reading may not exist on the site yet, "
            "or the page didn't finish loading. Steps: " + _trail() + ". What the page showed: " + _describe_content(page)
        )
    for i in range(min(marker.count(), 6)):
        candidate = marker.nth(i).locator(
            "xpath=ancestor::*[.//textarea or .//*[@contenteditable='true']]"
            "[.//input[not(@type) or @type='text']][1]"
        )
        if candidate.count() == 1:
            scope = candidate
            break
    if scope is None:
        raise SiteError("Found the 'Daily Reflection' words but not a Title box and Reflection box next to them.")

    scope.scroll_into_view_if_needed()
    reflection = scope.locator("textarea, [contenteditable='true']").first
    title = scope.get_by_label(re.compile(r"^\s*title", re.I))
    if title.count() == 0:
        title = scope.locator("input[type='text'], input:not([type])")
    return title.first, reflection, scope


def _find_save_button(page, scope):
    # The site's button is "Save readings", in the footer below the cards (outside the Daily Reflection box).
    exact = page.get_by_role("button", name=re.compile("save readings?", re.I))
    if exact.count() >= 1:
        return exact.last
    pattern = re.compile(r"save|update|publish|submit|post", re.I)
    inside = scope.get_by_role("button", name=pattern)
    if inside.count() >= 1:
        return inside.first
    named = page.get_by_role("button", name=re.compile(r"reflection", re.I))
    if named.count() == 1:
        return named.first
    anywhere = page.get_by_role("button", name=pattern)
    if anywhere.count() == 1:
        return anywhere.first
    names = [_norm(anywhere.nth(i).inner_text()) for i in range(min(anywhere.count(), 8))]
    raise SiteError(f"Couldn't tell which button saves the reflection. Buttons seen: {names}")


def _date_spellings(target: date) -> list:
    return [target.isoformat(), f"{target:%b} {target.day}", f"{target.day} {target:%b}",
            f"{target:%B} {target.day}", f"{target.day} {target:%B}",
            f"{target:%d/%m/%Y}", f"{target:%m/%d/%Y}", f"{target:%d-%m-%Y}"]


def _click_and_wait(page, item, iso: str) -> bool:
    try:
        item.scroll_into_view_if_needed(timeout=3000)
        item.click(timeout=5000)
        page.wait_for_url(lambda url: iso in url, timeout=15000)
        return True
    except Exception:
        return False


def _try_click_edit(page, target: date) -> bool:
    """On the readings list, clicks the Edit button of the row for `target`. False if there isn't one (yet)."""
    iso = target.isoformat()
    link = page.locator(f'a[href*="/dashboard/readings/{iso}"]')
    for i in range(min(link.count(), 3)):
        if _click_and_wait(page, link.nth(i), iso):
            return True
    edit_name = re.compile("(^|[^a-z])edit([^a-z]|$)", re.I)
    for spelling in _date_spellings(target):
        hits = page.get_by_text(re.compile("(?<![0-9])" + re.escape(spelling) + "(?![0-9])", re.I))
        for i in range(min(hits.count(), 4)):
            for level in range(1, 6):  # walk up from the date until we reach the row that has exactly one Edit control
                row = hits.nth(i).locator(f"xpath=ancestor::*[{level}]")
                edits = row.get_by_role("button", name=edit_name).or_(row.get_by_role("link", name=edit_name))
                if edits.count() == 1:
                    if _click_and_wait(page, edits.first, iso):
                        return True
                    break
                if edits.count() > 1:
                    break
    return False


def _click_edit_for(page, target: date, wait_seconds: int = 20) -> bool:
    """The list is usually drawn a moment after the page loads, so keep looking for the day's Edit button for a while."""
    for _ in range(wait_seconds):
        if _try_click_edit(page, target):
            return True
        page.wait_for_timeout(1000)
    return False


def _open_and_find(page, target: date):
    """Opens the day's page and finds the boxes. If the site signs us out part-way, starts over once."""
    try:
        _open_reading(page, target)
        return _find_fields(page)
    except SessionLost:
        _note(page, "session lost, starting over")
        SESSION_PATH.unlink(missing_ok=True)
        _STATE["started"] = False
        _open_reading(page, target)
        return _find_fields(page)


def _list_report(page) -> str:
    """What the readings list shows, so a missing Edit button explains itself (nothing typed is included)."""
    try:
        data = page.evaluate(
            r"""() => {
              const vis = e => e.offsetParent !== null;
              const main = document.querySelector('main') || document.body;
              const text = (main.innerText || '').replace(/\s+/g, ' ').trim().slice(0, 450);
              const items = Array.from(document.querySelectorAll('button,a[href]')).filter(vis)
                .map(e => (e.innerText || e.getAttribute('aria-label') || '').trim().slice(0, 18)).filter(Boolean);
              const hrefs = Array.from(document.querySelectorAll('a[href*="/dashboard/readings/"]'))
                .map(a => a.getAttribute('href')).slice(0, 10);
              return {text, items: items.slice(0, 24), hrefs};
            }"""
        )
        return f"URL {page.url[:90]} | text: '{data['text']}' | reading links: {data['hrefs']} | buttons/links: {data['items']}"
    except Exception:
        return f"URL {page.url[:90]}"


def _show_more(page) -> bool:
    """Clicks a 'Next' / 'Load more' control on the list, if there is one."""
    for pattern in (r"^\s*(next|load more|show more|view more|more)\b", r"^\s*[>\u203a\u00bb]\s*$"):
        for role in ("button", "link"):
            found = page.get_by_role(role, name=re.compile(pattern, re.I))
            for i in range(min(found.count(), 3)):
                try:
                    if found.nth(i).is_enabled():
                        found.nth(i).click(timeout=3000)
                        page.wait_for_timeout(1500)
                        return True
                except Exception:
                    continue
    return False


def _open_reading(page, target: date):
    """Opens the readings list and clicks Edit on the day's row. Only clicks: a fresh page load signs the browser out."""
    if not _STATE["started"]:
        _start(page)
    _to_list(page)
    if _click_edit_for(page, target):
        _settle(page)
        return
    for _ in range(6):                      # the day may be on another page of the list
        if not _show_more(page):
            break
        if _try_click_edit(page, target):
            _settle(page)
            return
    if _is_login_page(page):
        raise SessionLost("The site sent us back to the sign-in page while looking for the day. Steps: " + _trail())
    raise SiteError(
        f"The readings list has no Edit button for {target:%d %b %Y} (the date may not be on the list yet, "
        "or it is written in a way the script doesn't recognise). Steps: " + _trail()
        + ". What the list showed: " + _list_report(page)
    )


# --------------------------------------------------------------------------
# The two jobs
# --------------------------------------------------------------------------
def check_site(target: date, headless: bool = True) -> dict:
    """Signs in, opens the day's page and reports what it found. Changes nothing on the site."""
    with _browser(headless) as page:
        try:
            title_box, reflection_box, scope = _open_and_find(page, target)
            report = {
                "url": page.url,
                "title_now": _value(title_box),
                "reflection_chars_now": len(_value(reflection_box)),
                "save_button": _norm(_find_save_button(page, scope).inner_text()),
            }
            DEBUG_DIR.mkdir(parents=True, exist_ok=True)
            page.screenshot(path=str(DEBUG_DIR / "check-site.png"), full_page=True)
            return report
        except Exception as exc:
            shot = _dump(page, f"check_site failed: {exc}")
            raise SiteError(f"{exc} (screenshot: {shot})" if shot else str(exc)) from exc


def post(target: date, title: str, body: str, overwrite: bool, headless: bool) -> dict:
    """Returns {'outcome': ..., 'logs': [[level, message], ...]}. Raises SiteError on failure."""
    logs = []
    url = f"{config.SITE_BASE_URL}/dashboard/readings/{target.isoformat()}"
    with _browser(headless) as page:
        try:
            title_box, reflection_box, scope = _open_and_find(page, target)
            old_title, old_body = _value(title_box), _value(reflection_box)

            if _norm(old_title) or _norm(old_body):
                if _norm(old_title) == _norm(title) and _norm(old_body) == _norm(body):
                    logs.append(["info", f"The site already shows this reflection for {target:%d %b}. Nothing to change."])
                    return {"outcome": "posted", "logs": logs}
                if not overwrite:
                    logs.append(["warn", f"The site already has a different reflection for {target:%d %b}. Left it untouched."])
                    return {"outcome": "posted", "logs": logs}

            title_box.fill(title)
            reflection_box.fill(body)
            _find_save_button(page, scope).click()
            page.wait_for_timeout(3000)
            _settle(page)

            title_box, reflection_box, _ = _open_and_find(page, target)
            if _norm(_value(title_box)) != _norm(title) or _norm(_value(reflection_box)) != _norm(body):
                raise SiteError("The save was clicked, but after opening the day's page again the new text isn't there.")
            try:
                page.context.storage_state(path=str(SESSION_PATH))
            except Exception:
                pass
            logs.append(["info", f"Posted '{title}' to {url}"])
            return {"outcome": "posted", "logs": logs}
        except Exception as exc:
            shot = _dump(page, f"post failed: {exc}")
            extra = f" (screenshot: {shot})" if shot else ""
            raise SiteError(f"{exc}{extra}") from exc


# --------------------------------------------------------------------------
# Entry point used by poster.py:  python -m site_browser   (job as JSON on stdin)
# --------------------------------------------------------------------------
def _main():
    job = json.loads(sys.stdin.read())
    try:
        target = date.fromisoformat(job["date"])
        result = post(target, job["title"], job["body"], bool(job.get("overwrite")), bool(job.get("headless", True)))
        out = {"outcome": result["outcome"], "logs": result["logs"]}
    except SiteError as exc:
        out = {"error": str(exc), "logs": []}
    except Exception as exc:
        text = f"{type(exc).__name__}: {exc}"
        if "Executable doesn't exist" in text:
            text += " -- run:  py -m playwright install chromium"
        if isinstance(exc, ImportError):
            text += " -- run:  py -m pip install playwright"
        out = {"error": text, "logs": []}
    print("RESULT:" + json.dumps(out), flush=True)
    sys.exit(1 if "error" in out else 0)


if __name__ == "__main__":
    _main()
