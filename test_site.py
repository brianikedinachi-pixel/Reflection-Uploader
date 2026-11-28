"""Checks the website side without posting anything.

    py test_site.py              signs in, opens today's reading page, reports what it found
    py test_site.py 2026-11-29   same, for another day
    py test_site.py --watch      shows the browser window so you can see it work

It never types into the Title or Reflection boxes and never clicks Save.
"""
import sys
from datetime import date, datetime

import config
import site_browser


def main():
    args = sys.argv[1:]
    watch = "--watch" in args
    days = [a for a in args if not a.startswith("--")]
    target = date.fromisoformat(days[0]) if days else datetime.now(config.TZ).date()

    print(f"Opening {config.SITE_BASE_URL}/dashboard/readings/{target.isoformat()} ...")
    try:
        report = site_browser.check_site(target, headless=not watch)
    except Exception as exc:
        print(f"\nFAILED: {exc}")
        print(f"Look in {site_browser.DEBUG_DIR} for a screenshot and a list of the fields on the page, and send me the .txt.")
        return
    print("\nSign-in worked and the Daily Reflection fields were found.")
    print(f"  Page:                {report['url']}")
    print(f"  Title box now holds: {report['title_now']!r}")
    print(f"  Reflection box:      {report['reflection_chars_now']} characters already there")
    print(f"  Save button:         {report['save_button']!r}")
    print(f"  Screenshot:          {site_browser.DEBUG_DIR / 'check-site.png'}")


if __name__ == "__main__":
    main()
