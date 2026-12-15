#!/usr/bin/env python3
"""
Always-on Railway worker for the venue watcher.

GitHub Actions silently throttled/stopped the cron (the same failure that killed
the SeatGeek tool's cron), so we run the watcher in a tight loop on a real
always-on host instead.

Each tick runs watcher.py for ALL sites. The PER-SITE throttle does the real
cadence work — default 1h (hourly), TAO 0.25h (15 min) — so a tick only actually
fetches the sites that are due. The loop just has to tick often enough to honor
the shortest interval (15 min), so we tick every 5 min. Running the watcher as a
subprocess keeps each run isolated: a single parser crash (or a SendGrid hiccup)
ends that one run, and the loop keeps going.
"""
import os
import sys
import time
import subprocess
from datetime import datetime, timedelta
try:
    from zoneinfo import ZoneInfo
    CENTRAL = ZoneInfo("America/Chicago")
except Exception:
    CENTRAL = None

LOOP_SECONDS = int(os.environ.get("LOOP_SECONDS", "300"))  # 5 min
HERE = os.path.dirname(os.path.abspath(__file__))
WATCHER = os.path.join(HERE, "watcher.py")

# ── Daily presale-email digest ────────────────────────────────────────────────
# Sends the GoldCoast presale digest once a day at PRESALE_HOUR Central (2pm).
# Gated behind PRESALE_EMAIL_ENABLED=1. PRESALE_SEND_NOW=1 fires one test send on
# boot (per process — survives until the next redeploy) regardless of time/gate.
PRESALE_EMAIL = os.path.join(HERE, "presale_email.py")
PRESALE_HOUR = int(os.environ.get("PRESALE_HOUR", "14"))
STATE_DIR = os.environ.get("RAILWAY_VOLUME_MOUNT_PATH") or os.path.join(HERE, "state")
PRESALE_LASTSENT = os.path.join(STATE_DIR, "presale_email_lastsent.txt")
PRESALE_RETRY_MIN = int(os.environ.get("PRESALE_RETRY_MIN", "20"))  # minutes between retries
_presale_last_attempt = 0.0  # epoch of the last send attempt this process


def _presale_last_sent():
    try:
        with open(PRESALE_LASTSENT) as f:
            return f.read().strip()
    except Exception:
        return ""


def _mark_presale_sent(daystr):
    try:
        os.makedirs(STATE_DIR, exist_ok=True)
        with open(PRESALE_LASTSENT, "w") as f:
            f.write(daystr)
    except Exception as e:
        print(f"[presale] could not write state: {e}", flush=True)


def _run_presale_email(reason):
    print(f"[presale] sending digest ({reason})…", flush=True)
    r = subprocess.run([sys.executable, PRESALE_EMAIL], cwd=HERE,
                       env={**os.environ, "SEND": "1"}, check=False)
    ok = r.returncode == 0
    if not ok:
        print(f"[presale] send exited {r.returncode} — will retry in ~{PRESALE_RETRY_MIN} min", flush=True)
    return ok


def maybe_run_presale_email():
    global _presale_last_attempt
    now = datetime.now(CENTRAL) if CENTRAL else datetime.now()
    daystr = now.strftime("%Y-%m-%d")

    # HARD GUARANTEE: AT MOST ONE *delivered* digest per calendar day. The persistent
    # dated latch is written ONLY after a successful send, so a failed send (Flare
    # 429, SendGrid hiccup, a transient error) does NOT burn the day — a later tick
    # retries until it goes through (notably, after Flare's daily limit resets in the
    # evening). Once delivered, the latch blocks any re-send for the rest of the day.
    if _presale_last_sent() == daystr:
        return

    send_now = os.environ.get("PRESALE_SEND_NOW") == "1"
    daily_due = os.environ.get("PRESALE_EMAIL_ENABLED") == "1" and now.hour >= PRESALE_HOUR
    if not (send_now or daily_due):
        return

    # Throttle retries so a rate-limited/failed send recovers later in the day
    # without hammering the Flare API on every 5-min tick.
    if (time.time() - _presale_last_attempt) < PRESALE_RETRY_MIN * 60:
        return
    _presale_last_attempt = time.time()

    reason = "PRESALE_SEND_NOW test" if send_now else f"daily {PRESALE_HOUR}:00 Central"
    if _run_presale_email(reason):
        _mark_presale_sent(daystr)  # latch ONLY on success


# ── SeatGeek hidden-listing alert ─────────────────────────────────────────────
# Every SG_CHECK_MIN minutes, pulls GCT's SeatGeek listings (read-only) to track
# which are hidden from buyers; once a day (SG_DIGEST_HOUR Central) it emails
# SG_ALERT_EMAIL_TO the list. Gated behind SG_LISTING_ALERTS_ENABLED=1 and
# SEATGEEK_SELLER_TOKEN. See seatgeek_listings.py.
SG_ALERT = os.path.join(HERE, "seatgeek_listings.py")
SG_CHECK_MIN = int(os.environ.get("SG_CHECK_MIN", "60"))
_sg_last_run = 0.0


def maybe_run_seatgeek_check():
    global _sg_last_run
    if os.environ.get("SG_LISTING_ALERTS_ENABLED") != "1" or not os.environ.get("SEATGEEK_SELLER_TOKEN"):
        return
    if (time.time() - _sg_last_run) < SG_CHECK_MIN * 60:
        return
    _sg_last_run = time.time()
    try:
        subprocess.run([sys.executable, SG_ALERT], cwd=HERE,
                       env={**os.environ, "SEND": "1"}, check=False, timeout=900)
    except subprocess.TimeoutExpired:
        print("[sg-alert] check timed out after 15 min, will try again next cycle", flush=True)


# ── Day-before venue sales email ──────────────────────────────────────────────
# Once a day at VENUE_ALERT_HOUR Central (default 6pm), venue_sales.py emails every
# presale + public onsale opening TOMORROW at the venues in alert_venues.py, to
# VENUE_ALERT_TO. Gated behind VENUE_ALERT_ENABLED=1 (off by default).
# VENUE_ALERT_SEND_NOW=1 sends ONE test per Railway deployment (so leaving it on
# can't repeat on restarts), marked "Test:" in the subject. The test never touches
# the daily latch, so it can't block that day's real send.
# The worker computes the latch day and the target day from the same clock read
# and passes --day, so the email can never cover the wrong day.


def _env_int(name, default, lo=None, hi=None):
    """A typo in an optional knob must not crash-loop the whole watcher."""
    raw = (os.environ.get(name) or "").strip()
    try:
        v = int(raw) if raw else default
    except ValueError:
        print(f"[worker] ignoring bad {name}={raw!r}, using {default}", flush=True)
        v = default
    if lo is not None and v < lo:
        v = lo
    if hi is not None and v > hi:
        v = hi
    return v


VENUE_SALES = os.path.join(HERE, "venue_sales.py")
VENUE_ALERT_HOUR = _env_int("VENUE_ALERT_HOUR", 18, 0, 23)
VENUE_LASTSENT = os.path.join(STATE_DIR, "venue_sales_lastsent.txt")
VENUE_TESTSENT = os.path.join(STATE_DIR, "venue_sales_testsent.txt")
VENUE_RETRY_MIN = _env_int("VENUE_RETRY_MIN", 20, 5)  # minutes between retries, from the END of a run
# venue_sales.py budgets its own reads (about 6 min worst case); this is the backstop.
VENUE_RUN_TIMEOUT = 480
_venue_last_attempt = 0.0  # epoch when the last daily attempt ENDED, this process
_venue_test_done = False   # the SEND_NOW test is considered at most once per process
_venue_sent_day = ""       # in-memory latch: holds even if the state-file write fails


def _read_state(path):
    try:
        with open(path) as f:
            return f.read().strip()
    except Exception:
        return ""


def _write_state(path, value):
    tmp = path + ".tmp"
    try:
        os.makedirs(STATE_DIR, exist_ok=True)
        with open(tmp, "w") as f:
            f.write(value)
        os.replace(tmp, path)  # a failed write can't leave an empty latch behind
    except Exception as e:
        print(f"[venue-sales] could not write state: {e}", flush=True)


def _run_venue_sales(reason, day, test=False):
    print(f"[venue-sales] sending for {day} ({reason})...", flush=True)
    env = {**os.environ, "SEND": "1"}
    env.pop("DAYS_AHEAD", None)  # belongs to presale_email.py
    if test:
        env["VENUE_ALERT_TEST"] = "1"
    try:
        r = subprocess.run([sys.executable, VENUE_SALES, "--day", day], cwd=HERE, env=env,
                           check=False, timeout=VENUE_RUN_TIMEOUT)
    except subprocess.TimeoutExpired:
        print(f"[venue-sales] run timed out after {VENUE_RUN_TIMEOUT}s", flush=True)
        return False
    ok = r.returncode == 0
    if not ok:
        print(f"[venue-sales] not sent, exit {r.returncode}; will retry", flush=True)
    return ok


def maybe_run_venue_sales():
    global _venue_last_attempt, _venue_test_done, _venue_sent_day
    now = datetime.now(CENTRAL) if CENTRAL else datetime.now()
    daystr = now.strftime("%Y-%m-%d")
    target = (now + timedelta(days=1)).strftime("%Y-%m-%d")

    if os.environ.get("VENUE_ALERT_SEND_NOW") == "1" and not _venue_test_done:
        _venue_test_done = True  # one try per process, success or not
        deploy = os.environ.get("RAILWAY_DEPLOYMENT_ID") or daystr
        if _read_state(VENUE_TESTSENT) != deploy:  # one test per deployment
            if _run_venue_sales("VENUE_ALERT_SEND_NOW test", target, test=True):
                _write_state(VENUE_TESTSENT, deploy)
        return

    if os.environ.get("VENUE_ALERT_ENABLED") != "1":
        return
    if now.hour < VENUE_ALERT_HOUR:
        return
    # AT MOST ONE delivered email per calendar day: the dated latch is written ONLY
    # after a successful send, and blocks any re-send for the rest of the day.
    if _venue_sent_day == daystr or _read_state(VENUE_LASTSENT) == daystr:
        return
    # Failed sends retry, throttled from the END of the last run, until midnight Central.
    if (time.time() - _venue_last_attempt) < VENUE_RETRY_MIN * 60:
        return
    _venue_last_attempt = time.time()
    try:
        ok = _run_venue_sales(f"daily {VENUE_ALERT_HOUR}:00 Central", target)
    finally:
        _venue_last_attempt = time.time()
    if ok:
        _venue_sent_day = daystr       # set FIRST, before touching disk
        _write_state(VENUE_LASTSENT, daystr)  # latch ONLY on success


print(f"[worker] starting — running the watcher every {LOOP_SECONDS}s "
      f"(per-site throttle governs actual fetch cadence)", flush=True)
while True:
    try:
        subprocess.run([sys.executable, WATCHER, "--priority", "all"], cwd=HERE, check=False)
    except Exception as e:
        print(f"[worker] run failed: {e}", flush=True)
    try:
        maybe_run_presale_email()
    except Exception as e:
        print(f"[presale] trigger failed: {e}", flush=True)
    try:
        maybe_run_seatgeek_check()
    except Exception as e:
        print(f"[sg-alert] trigger failed: {e}", flush=True)
    try:
        maybe_run_venue_sales()
    except Exception as e:
        print(f"[venue-sales] trigger failed: {e}", flush=True)
    time.sleep(LOOP_SECONDS)
