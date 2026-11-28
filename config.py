import os
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

load_dotenv()

# --- Google Drive ---------------------------------------------------------
FOLDER_ID = os.getenv("FOLDER_ID", "1BDwwtfqmeXeAiGxfCisstm-ytABx2h7V")

# --- Schedule (all times are in TIMEZONE) ---------------------------------
TZ = ZoneInfo(os.getenv("TIMEZONE", "Africa/Lagos"))
RUN_HOUR = int(os.getenv("RUN_HOUR", "1"))                    # daily check at 1 a.m., for TODAY's reflection
# 0 = the check looks for today's reflection (a morning run). 1 = it looks for tomorrow's (an evening run).
DAYS_AHEAD = 1 if RUN_HOUR >= 12 else 0
WINDOW_START_HOUR = int(os.getenv("WINDOW_START_HOUR", "17"))  # file must be modified after 5 p.m. the day before
RETRY_MINUTES = int(os.getenv("RETRY_MINUTES", "60"))          # wait this long between checks
MAX_ATTEMPTS = int(os.getenv("MAX_ATTEMPTS", "12"))            # 1 a.m. + 11 hourly retries = until about noon
UPLOAD_ATTEMPTS = int(os.getenv("UPLOAD_ATTEMPTS", "3"))      # if the upload itself fails, try this many times in total
UPLOAD_RETRY_MINUTES = int(os.getenv("UPLOAD_RETRY_MINUTES", "10"))

_DAY_KEYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
ACTIVE_WEEKDAYS = {
    _DAY_KEYS.index(d.strip()[:3].lower())
    for d in os.getenv("ACTIVE_WEEKDAYS", "mon,tue,wed,thu,fri,sat,sun").split(",")
    if d.strip()
}

# --- Posting --------------------------------------------------------------
# While True, the script finds and reads the file but does NOT post anything.
DRY_RUN = os.getenv("DRY_RUN", "true").lower() in ("1", "true", "yes")

# --- Website the reflections are posted to --------------------------------
SITE_BASE_URL = os.getenv("SITE_BASE_URL", "https://unumsint.com").rstrip("/")
SITE_EMAIL = os.getenv("SITE_EMAIL", "")
SITE_PASSWORD = os.getenv("SITE_PASSWORD", "")
# true = the browser runs hidden (needed on a server). false = you can watch it work.
SITE_HEADLESS = os.getenv("SITE_HEADLESS", "true").lower() in ("1", "true", "yes")

# --- Dashboard ------------------------------------------------------------
DASHBOARD_USER = os.getenv("DASHBOARD_USER", "admin")
DASHBOARD_PASSWORD = os.getenv("DASHBOARD_PASSWORD", "")  # empty = no login (local testing only)

# --- Storage --------------------------------------------------------------
DB_PATH = os.getenv("DB_PATH", "data/app.db")
