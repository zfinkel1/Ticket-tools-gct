#!/usr/bin/env python3
"""
Day-before venue sales email.

Once a day, for the venues in alert_venues.py, emails every Ticketmaster sale
(each presale and the public onsale) that opens TOMORROW: what it is, when it
opens (Central), the show, and the link. Data comes from the Ticketmaster
Discovery API (each event's sales.presales[] and sales.public), one query per
venue ID.

What counts as a sale opening:
- every presale window, and the public onsale;
- EXCEPT windows in the presale list that open AFTER the public onsale and are
  not named a presale: those are promos on shows already on sale (holiday
  offers, flash sales, sponsor codes, "Day of Show"), not new sales.

Grouping: Ticketmaster lists every game/performance as its own event (a team
can put 25+ games on sale at once), so events are grouped by headliner (first
attraction: the artist or home team) + venue into one entry with a date count.
Parking, merch, upgrades, court/fan/lawn passes, hotel packages, waitlists and
venue tours are dropped.

Run:
  py venue_sales.py                       # dry run for tomorrow: prints + writes _venue-sales-preview.html
  py venue_sales.py --day 2026-12-18      # dry run for a specific day
  py venue_sales.py --find "salt shed"    # look up Ticketmaster venue IDs by name
  SEND=1 py venue_sales.py --day ...      # send to VENUE_ALERT_TO (worker.py always passes --day)

Env: TM_API_KEY, SENDGRID_API_KEY, VENUE_ALERT_TO (comma-separated; each
recipient gets their own copy), FROM_EMAIL (default noreply@sportscardnetwork.ai),
VENUE_ALERT_TEST=1 (adds "Test:" to the subject).

API budget: one call per venue ID per page (200 events a page, 5 pages max),
so ~25 venue IDs is ~30 calls a day against Ticketmaster's 5,000/day.

Exit codes (worker.py retries on anything but 0, every 20 min until midnight):
  0  sent (or dry run done)
  2  Ticketmaster unreachable / failed for every venue: nothing sent
  3  some venues could not be read even after a retry: held so the worker
     tries again; from PARTIAL_SEND_HOUR (10pm) on it sends anyway, naming
     the unchecked venues in the subject and a warning box
  1  anything else (missing env, SendGrid error): nothing sent
Time limits: each pass over the venues stops reading after its budget and marks
the rest as not checked, so one run ends in about 6 minutes at most.
"""
import argparse
import html
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from alert_venues import VENUES

CENTRAL = ZoneInfo("America/Chicago")
TM_EVENTS = "https://app.ticketmaster.com/discovery/v2/events.json"
TM_VENUES = "https://app.ticketmaster.com/discovery/v2/venues.json"
PAGE_SIZE = 200
MAX_PAGES = 5  # TM deep-paging cap: size * page must stay under 1000
HTTP_TIMEOUT = 20  # seconds per request
FIRST_PASS_BUDGET = 180  # seconds of TM reads for the first pass over all venues
RETRY_PAUSE = 30  # seconds before re-reading venues that failed
RETRY_BUDGET = 90  # seconds of TM reads for that retry
PARTIAL_SEND_HOUR = 22  # Central; from then on, send even if some venues are unchecked
HERE = os.path.dirname(os.path.abspath(__file__))
PREVIEW = os.path.join(HERE, "_venue-sales-preview.html")

FROM_EMAIL = os.environ.get("FROM_EMAIL", "noreply@sportscardnetwork.ai")
SENDGRID_API_KEY = os.environ.get("SENDGRID_API_KEY", "")
ALERT_TO = os.environ.get("VENUE_ALERT_TO", "")
IS_TEST = os.environ.get("VENUE_ALERT_TEST") == "1"
# Deliberately NOT read from the DAYS_AHEAD env var: presale_email.py owns that
# name and worker.py passes the same environment to both. Use --day instead.
DAYS_AHEAD = 1

# Not shows, even when Ticketmaster attaches the artist as the attraction.
NOISE = re.compile(r"\bparking\b|replica game ball|\bupgrade\b|court pass|fan pass|lawn pass"
                   r"|hotel package|waitlist", re.I)
# Venue tours ("Classic Stadium Tour") have no performer; only drop these when the
# event has no attractions, so "<Artist>: ... Stadium Tour" concerts still show.
TOUR_NOISE = re.compile(r"stadium tour|tour experience", re.I)

LINK = "#1C56CC"
MUTED = "#5f6368"

_deadline = None  # monotonic time after which reads stop retrying / venues are skipped


class TMDown(Exception):
    """Ticketmaster is not answering at all: stop early, send nothing."""


def _api_key():
    key = os.environ.get("TM_API_KEY")
    if key:
        return key
    try:
        from parsers.ticketmaster import _api_key as tm_key
        return tm_key()
    except Exception:
        return ""


def _past_deadline():
    return _deadline is not None and time.monotonic() > _deadline


def _get(url, tries=3):
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "GoldCoast/1.0"})
            with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as r:
                return json.loads(r.read().decode())
        except Exception as e:
            code = getattr(e, "code", None)
            if (i < tries - 1 and not _past_deadline()
                    and (code in (429, 500, 502, 503, 504) or code is None)):
                time.sleep(2 * (i + 1))
                continue
            raise
    return None


def _clean(s):
    """Ticketmaster text for the email: trimmed, en/em dashes as plain hyphens."""
    return (s or "").replace("\u2013", "-").replace("\u2014", "-").strip()


def _norm(s):
    return re.sub(r"[^a-z0-9]+", "", (s or "").lower())


def _utc_to_central(s):
    """TM sale times are UTC ('2026-12-16T16:00:00Z') -> Central datetime.
    Ticketmaster uses 1900-01-01 as a 'no date' placeholder, so anything
    before 2000 is treated as missing."""
    try:
        dt = (datetime.strptime(str(s)[:19], "%Y-%m-%dT%H:%M:%S")
              .replace(tzinfo=timezone.utc).astimezone(CENTRAL))
    except Exception:
        return None
    return dt if dt.year >= 2000 else None


def _clock(dt):
    return dt.strftime("%I:%M %p").lstrip("0")


def _day_label(d, year=False):
    s = f"{d.strftime('%a')}, {d.strftime('%b')} {d.day}"
    return f"{s}, {d.year}" if year else s


def fetch_venue_events(key, vid):
    out = []
    total_pages = 0
    for page in range(MAX_PAGES):
        if page and _past_deadline():
            raise RuntimeError("out of time before reading every page")
        qs = urllib.parse.urlencode({
            "apikey": key, "venueId": vid, "size": PAGE_SIZE, "page": page,
            "sort": "date,asc", "includeTBA": "yes", "includeTBD": "yes",
        })
        data = _get(f"{TM_EVENTS}?{qs}")
        if not isinstance(data, dict) or not isinstance(data.get("page"), dict):
            raise RuntimeError("Ticketmaster reply had no page info")
        out.extend((data.get("_embedded") or {}).get("events", []))
        total_pages = data["page"].get("totalPages", 0) or 0
        time.sleep(0.25)  # TM allows 5 calls/second
        if page >= total_pages - 1:
            break
    if total_pages > MAX_PAGES:
        print(f"[venue-sales] {vid}: {total_pages} pages, only the first {MAX_PAGES} read", flush=True)
    return out


def sale_windows(ev):
    """Every sale OPENING on an event: each presale + the public onsale (Central).
    A presale-list window that opens after the public onsale and is not named a
    presale is a promo on a show already on sale, so it is left out. Windows
    named presale stay even then, because some events keep a stale public date."""
    sales = ev.get("sales") or {}
    pub = sales.get("public") or {}
    pub_dt = None
    if not (pub.get("startTBD") or pub.get("startTBA")):
        pub_dt = _utc_to_central(pub.get("startDateTime"))
    out = []
    for p in sales.get("presales") or []:
        dt = _utc_to_central(p.get("startDateTime"))
        if not dt:
            continue
        name = _clean(p.get("name")) or "Presale"
        if pub_dt and dt > pub_dt and "presale" not in re.sub(r"[^a-z]", "", name.lower()):
            continue
        out.append({"opens": dt, "name": name, "public": False})
    if pub_dt:
        out.append({"opens": pub_dt, "name": "Public Onsale", "public": True})
    return out


def collect(target_day, venues=None, budget=FIRST_PASS_BUDGET, stop_early=True):
    """Groups (headliner + venue) with at least one sale opening on target_day.
    Returns (groups, failed_venue_names, venue_count, empty_venue_names).
    Raises TMDown (only when stop_early) if the first 3 venue IDs all get no
    response at all. The retry pass passes stop_early=False so its failures just
    stay failed and the first pass's good results are kept."""
    global _deadline
    venues = venues or VENUES
    key = _api_key()
    if not key:
        raise RuntimeError("TM_API_KEY is not set")
    _deadline = time.monotonic() + budget

    groups = {}
    seen_ids = set()
    failed = []
    empty = []
    attempts = 0
    no_response = 0
    for v in venues:
        venue_failed = False
        venue_total = 0
        for vid in v["venue_ids"]:
            if _past_deadline():
                venue_failed = True
                print(f"[venue-sales] out of time, skipped {v['name']} ({vid})", flush=True)
                continue
            attempts += 1
            try:
                evs = fetch_venue_events(key, vid)
            except Exception as e:
                venue_failed = True
                if getattr(e, "code", None) is None:
                    no_response += 1
                print(f"[venue-sales] {v['name']} ({vid}) failed: {e}", flush=True)
                if stop_early and attempts == 3 and no_response == 3:
                    raise TMDown("Ticketmaster did not answer for the first 3 venue IDs")
                continue
            venue_total += len(evs)
            for ev in evs:
                name = _clean(ev.get("name"))
                attrs = (ev.get("_embedded") or {}).get("attractions") or []
                if (ev.get("test") or NOISE.search(name)
                        or (not attrs and TOUR_NOISE.search(name))):
                    continue
                tm_id = ev.get("id") or ""
                if tm_id and tm_id in seen_ids:
                    continue
                if tm_id:
                    seen_ids.add(tm_id)

                windows = sale_windows(ev)
                todays = [w for w in windows if w["opens"].date() == target_day]
                if not todays:
                    continue

                headliner = _clean(attrs[0].get("name") if attrs else "")
                act = headliner or name
                gkey = (_norm(act) or act.lower() or tm_id, v["name"])
                g = groups.setdefault(gkey, {
                    "act": act, "act_url": (attrs[0].get("url") if attrs else "") or "",
                    "venue": v["name"], "names": [], "event_url": ev.get("url") or "",
                    "events": 0, "show_dates": set(), "tba": 0,
                    "sales": {}, "public_later": None,
                })
                g["events"] += 1
                if name and name not in g["names"]:
                    g["names"].append(name)
                start = (ev.get("dates") or {}).get("start") or {}
                if start.get("localDate"):
                    g["show_dates"].add(start["localDate"])
                else:
                    g["tba"] += 1
                for w in todays:
                    g["sales"][(w["opens"], w["name"])] = w
                for w in windows:
                    days_after = (w["opens"].date() - target_day).days
                    if w["public"] and 0 < days_after <= 400:
                        if g["public_later"] is None or w["opens"] < g["public_later"]:
                            g["public_later"] = w["opens"]
        if venue_failed:
            failed.append(v["name"])
        elif venue_total == 0:
            empty.append(v["name"])

    out = []
    for g in groups.values():
        g["sales"] = sorted(g["sales"].values(), key=lambda w: (w["opens"], w["public"], w["name"]))
        g["first_open"] = g["sales"][0]["opens"]
        if len(g["names"]) <= 1:
            g["title"] = g["names"][0] if g["names"] else g["act"]
            g["url"] = g["event_url"] or g["act_url"]
        else:
            g["title"], g["url"] = g["act"], g["act_url"] or g["event_url"]
        out.append(g)
    out.sort(key=lambda g: (g["first_open"], g["venue"], g["title"]))
    return out, failed, len(venues), empty


def _sort_groups(groups):
    return sorted(groups, key=lambda g: (g["first_open"], g["venue"], g["title"]))


def _show_line(g):
    dates = sorted(g["show_dates"])
    parts = [g["venue"]]
    if dates:
        first = datetime.strptime(dates[0], "%Y-%m-%d").date()
        if len(dates) == 1:
            when = _day_label(first, year=True)
        else:
            when = f"{len(dates)} dates, first {_day_label(first, year=True)}"
        if g["tba"]:
            when += f", plus {g['tba']} TBA"
        parts.append(when)
    elif g["tba"]:
        parts.append(f"{g['tba']} events, dates TBA" if g["tba"] > 1 else "Date TBA")
    return " &middot; ".join(html.escape(p) for p in parts)


def build_email(target_day, groups, failed, venue_count, venues=None, empty=None):
    venues = venues or VENUES
    empty = empty or []
    delta = (target_day - datetime.now(CENTRAL).date()).days
    short = _day_label(target_day)
    when = "tomorrow" if delta == 1 else ("today" if delta == 0 else f"on {short}")
    day = f"{target_day.strftime('%A')}, {target_day.strftime('%B')} {target_day.day}"
    heading = f"Tomorrow, {day}" if delta == 1 else day
    checked = venue_count - len(failed)
    n = len(groups)
    events_word = f"{n} event{'s' if n != 1 else ''}"
    if n:
        subject = f"Sales {when} ({short}): {events_word} at your venues"
        lead = f"Sales open {when} for {events_word} at your venues. Times are Central."
    elif failed:
        subject = f"Sales {when} ({short}): none found"
        lead = (f"No presales or public onsales found {when} at the {checked} "
                f"venue{'s' if checked != 1 else ''} that could be checked.")
    else:
        subject = f"Sales {when} ({short}): none at your venues"
        lead = f"No presales or public onsales open {when} at your {venue_count} venues."
    if failed:
        subject += f" ({len(failed)} venue{'s' if len(failed) != 1 else ''} not checked)"
    if IS_TEST:
        subject = f"Test: {subject}"

    rows = []
    for g in groups:
        title = html.escape(g["title"])
        if g["url"]:
            title = f'<a href="{html.escape(g["url"])}" style="color:{LINK};text-decoration:none">{title}</a>'
        names_html = ""
        if 1 < len(g["names"]) <= 3:
            names_html = "".join(
                f'<div style="font-size:14px;margin-top:2px">{html.escape(nm)}</div>'
                for nm in g["names"])
        sale_lines = "".join(
            f'<div style="font-size:15px;margin-top:4px"><b>{_clock(w["opens"])}</b>&nbsp; {html.escape(w["name"])}</div>'
            for w in g["sales"])
        later = ""
        if g["public_later"]:
            later = (f'<div style="font-size:13px;color:{MUTED};margin-top:4px">Public onsale: '
                     f'{_day_label(g["public_later"].date())}, {_clock(g["public_later"])}</div>')
        rows.append(
            f'<div style="border-top:1px solid #e3e3e3;padding:14px 0">'
            f'<div style="font-size:17px;font-weight:bold;line-height:1.3">{title}</div>'
            f'{names_html}'
            f'<div style="font-size:14px;color:{MUTED};margin-top:2px">{_show_line(g)}</div>'
            f'{sale_lines}{later}</div>')

    warn = ""
    if failed:
        warn = (f'<div style="background:#fff4e5;border:1px solid #f0c36d;padding:10px 12px;'
                f'font-size:14px;margin-bottom:12px">Could not check: {html.escape(", ".join(failed))}. '
                f'Ticketmaster did not answer for {"these venues" if len(failed) > 1 else "this venue"}, '
                f'so sales there may be missing below.</div>')

    note = ""
    if empty:
        note = (f'Ticketmaster lists no upcoming events for: {html.escape(", ".join(empty))}. '
                f'If that looks wrong, check the venue ID in alert_venues.py. ')
    venue_names = ", ".join(v["name"] for v in venues)
    body = (
        f'<div style="font-family:Arial,Helvetica,sans-serif;max-width:640px;margin:0 auto;color:#1a1a1a">'
        f'<div style="font-size:22px;font-weight:bold;margin-bottom:4px">{html.escape(heading)}</div>'
        f'<div style="font-size:15px;color:{MUTED};margin-bottom:14px">{lead}</div>'
        f'{warn}{"".join(rows)}'
        f'<div style="border-top:1px solid #e3e3e3;padding-top:12px;margin-top:4px;font-size:12px;color:{MUTED};line-height:1.5">'
        f'Watching {venue_count} venues: {html.escape(venue_names)}. '
        f'{note}Sale times from Ticketmaster.</div></div>')
    return subject, body


def send_email(subject, html_body):
    recipients = [e.strip() for e in ALERT_TO.split(",") if e.strip()]
    if not (SENDGRID_API_KEY and recipients):
        raise RuntimeError("SENDGRID_API_KEY and VENUE_ALERT_TO must be set to send.")
    payload = {
        # one personalization per person, so recipients don't see each other
        "personalizations": [{"to": [{"email": e}]} for e in recipients],
        "from": {"email": FROM_EMAIL, "name": "GoldCoast Venue Sales"},
        "subject": subject,
        "content": [{"type": "text/html", "value": html_body}],
        "categories": ["venue-sales"],
    }
    req = urllib.request.Request(
        "https://api.sendgrid.com/v3/mail/send",
        data=json.dumps(payload).encode(),
        headers={"Authorization": f"Bearer {SENDGRID_API_KEY}", "Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=30) as r:
        return r.status


def find_venue(query):
    key = _api_key()
    qs = urllib.parse.urlencode({"apikey": key, "keyword": query, "size": 20, "countryCode": "US"})
    data = _get(f"{TM_VENUES}?{qs}") or {}
    venues = (data.get("_embedded") or {}).get("venues", [])
    if not venues:
        print("no Ticketmaster venues found")
    for v in venues:
        city = (v.get("city") or {}).get("name", "")
        state = (v.get("state") or {}).get("stateCode", "")
        upcoming = (v.get("upcomingEvents") or {}).get("_total", 0)
        print(f'{v.get("id"):<16} {v.get("name")} | {city}, {state} | {upcoming} upcoming')


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--day", help="target day YYYY-MM-DD (default: tomorrow, Central)")
    ap.add_argument("--find", help="look up Ticketmaster venue IDs by name")
    args = ap.parse_args()

    if args.find:
        find_venue(args.find)
        return 0

    now = datetime.now(CENTRAL)
    target_day = (datetime.strptime(args.day, "%Y-%m-%d").date() if args.day
                  else (now + timedelta(days=DAYS_AHEAD)).date())
    sending = os.environ.get("SEND") == "1"
    print(f"[venue-sales] target day {target_day} (now {now:%Y-%m-%d %H:%M} Central)", flush=True)

    try:
        groups, failed, venue_count, empty = collect(target_day)
        if failed:
            # one in-process retry of just the venues that failed
            print(f"[venue-sales] retrying {len(failed)} venue(s) in {RETRY_PAUSE}s", flush=True)
            time.sleep(RETRY_PAUSE)
            retry_venues = [v for v in VENUES if v["name"] in failed]
            more, still_failed, _, more_empty = collect(target_day, venues=retry_venues,
                                                        budget=RETRY_BUDGET, stop_early=False)
            # a venue's groups from the first pass may be partial: replace them with the retry's
            groups = _sort_groups([g for g in groups if g["venue"] not in failed] + more)
            failed = still_failed
            empty = empty + more_empty
    except TMDown as e:
        print(f"[venue-sales] {e}; not sending", flush=True)
        return 2

    if failed and len(failed) == venue_count:
        print("[venue-sales] Ticketmaster failed for every venue; not sending", flush=True)
        return 2
    if failed:
        print(f"[venue-sales] could not check: {', '.join(failed)}", flush=True)
        late_now = datetime.now(CENTRAL)
        # Send anyway once it's late, or if this run already crossed into the target day.
        late = late_now.hour >= PARTIAL_SEND_HOUR or late_now.date() >= target_day
        if sending and not IS_TEST and not late:
            print("[venue-sales] holding the email so the worker retries later", flush=True)
            return 3
    if empty:
        print(f"[venue-sales] no upcoming events listed for: {', '.join(empty)}", flush=True)

    subject, body = build_email(target_day, groups, failed, venue_count, empty=empty)
    print(f"[venue-sales] {subject}", flush=True)
    for g in groups:
        sales = "; ".join(f'{_clock(w["opens"])} {w["name"]}' for w in g["sales"])
        print(f'  {g["title"]} @ {g["venue"]} ({g["events"]} events): {sales}', flush=True)

    if sending:
        status = send_email(subject, body)
        print(f"[venue-sales] sent (SendGrid {status})", flush=True)
    else:
        with open(PREVIEW, "w", encoding="utf-8") as f:
            f.write(body)
        print(f"[venue-sales] dry run, preview at {PREVIEW}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
