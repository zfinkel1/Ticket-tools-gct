#!/usr/bin/env python3
"""
SeatGeek hidden-listing alert for Gold Coast Tickets.

Pulls every GCT listing from SeatGeek's Seller API (GET /listings) and emails
when a listing is HIDDEN from buyers. SeatGeek returns an `errors` list on each
listing: "reasons the listing is hidden from the marketplace; empty when the
listing is visible". The common one is no_event_match: the event title, venue
or date didn't match a SeatGeek event, i.e. the tickets were listed wrong.

READ-ONLY. The seller token can also edit, delete and PURGE listings. This
script only ever sends GET /listings (enforced in _sg_get) and never writes.

Emails (SG_ALERT_MODE):
  - daily (default): one email a day at SG_DIGEST_HOUR (9) Central listing EVERY
    hidden listing, new ones since the last email marked NEW, or an all-clear.
    Checks in between only track how long each listing has been hidden.
  - instant: email new problems on the check that finds them, each one once
    (again only if it gets fixed and then breaks again, or the reason changes)
  - either way a listing has to stay hidden SG_GRACE_MIN (30) minutes first, so
    brand-new listings SeatGeek hasn't matched yet don't cause noise
  - every email attaches a CSV of ALL listings hidden right now
  - if SeatGeek can't be reached for SG_FAIL_ALERT_AFTER checks in a row, one
    "alert is down" email goes out so a silent failure can't look like "all good"

Run:
  py seatgeek_listings.py                    dry run: prints + writes _sg-listing-alert-preview.html,
                                             sends nothing, saves no state, ignores the grace period
  SEND=1 py seatgeek_listings.py             real run (this is what worker.py runs)
  MOCK=pages.json py seatgeek_listings.py    use saved GET /listings responses (a JSON list of pages)

Env:
  SEATGEEK_SELLER_TOKEN   seller API token (required unless MOCK)
  SG_ALERT_EMAIL_TO       comma-separated recipients (required to send)
  SENDGRID_API_KEY, FROM_EMAIL
  SG_GRACE_MIN            minutes a listing must stay hidden before it alerts (default 30)
  SG_FAIL_ALERT_AFTER     failed checks in a row before the "alert is down" email (default 4)
  SEATGEEK_CLIENT_ID      optional SeatGeek Platform client id: adds "what SeatGeek calls this
                          event" suggestions to unmatched listings
"""
import os, re, sys, json, csv, io, html, time, base64, urllib.request, urllib.error
from urllib.parse import urlencode, quote
from datetime import datetime, timedelta, timezone

try:
    from zoneinfo import ZoneInfo
    CENTRAL = ZoneInfo("America/Chicago")
except Exception:
    CENTRAL = timezone(timedelta(hours=-6))

HERE = os.path.dirname(os.path.abspath(__file__))
SG_BASE = "https://sellerdirect-api.seatgeek.com"
PLATFORM_BASE = "https://api.seatgeek.com/2"
TOKEN = os.environ.get("SEATGEEK_SELLER_TOKEN", "").strip()
CLIENT_ID = os.environ.get("SEATGEEK_CLIENT_ID", "").strip()
SENDGRID_API_KEY = os.environ.get("SENDGRID_API_KEY", "")
FROM_EMAIL = os.environ.get("FROM_EMAIL", "noreply@sportscardnetwork.ai")
EMAIL_TO = os.environ.get("SG_ALERT_EMAIL_TO", "")
GRACE_MIN = int(os.environ.get("SG_GRACE_MIN", "30"))
# daily: one email a day at SG_DIGEST_HOUR Central with EVERY hidden listing (new ones
# marked), or an all-clear. Checks between emails only track how long each listing
# has been hidden. instant: email new problems on the check that finds them.
ALERT_MODE = os.environ.get("SG_ALERT_MODE", "daily").strip().lower()
DIGEST_HOUR = int(os.environ.get("SG_DIGEST_HOUR", "9"))
FAIL_ALERT_AFTER = int(os.environ.get("SG_FAIL_ALERT_AFTER", "4"))
STATE_DIR = os.environ.get("RAILWAY_VOLUME_MOUNT_PATH") or os.path.join(HERE, "state")
STATE_FILE = os.path.join(STATE_DIR, "seatgeek_listing_alert_state.json")
PREVIEW_FILE = os.path.join(HERE, "_sg-listing-alert-preview.html")

PER_PAGE = 2000          # the API maximum
MAX_PAGES = 500          # 1M listings; a runaway cursor stops here
MAX_ROWS_IN_EMAIL = 150  # the rest are in the CSV
MAX_SUGGEST_LOOKUPS = 40 # Platform API lookups per run

# Plain-English fix hints for SeatGeek's reason codes. Anything not listed shows
# SeatGeek's own reason text.
HINTS = {
    "no_event_match": "SeatGeek couldn't match the event name, venue or date to one of its "
                      "events. Check all three against the event on seatgeek.com.",
    "no_barcodes": "This event's venue ticketing is integrated with SeatGeek, so it needs "
                   "barcodes. It stays hidden until barcodes are added.",
    # Seen live 12/11 (5 of 38): SeatGeek checked the barcodes with the venue.
    "barcode_errors": "SeatGeek checked these barcodes with the venue and they failed. "
                      "NOT FOUND usually means a wrong or old barcode (re-pull it). NOT ELIGIBLE or "
                      "RESALE_INELIGIBLE means the venue or team isn't allowing these seats to be resold.",
    "unmatched": "Not matched to a SeatGeek event.",
}


# ── SeatGeek Seller API (read-only) ──────────────────────────────────────────

def _sg_get(path, params, cursor=None):
    """GET from the Seller API. Only /listings is allowed: this tool never writes."""
    if path != "/listings":
        raise ValueError(f"read-only tool: refusing {path}")
    if not TOKEN:
        raise RuntimeError("SEATGEEK_SELLER_TOKEN is not set")
    url = f"{SG_BASE}{path}?{urlencode(params)}"
    if cursor:
        # Cursors come back already URL-encoded (e.g. 3Ei%3A22081555201): keep
        # existing %-escapes, encode anything else.
        url += "&page_cursor=" + quote(cursor, safe="%")
    req = urllib.request.Request(url, method="GET", headers={
        "Authorization": f"Bearer {TOKEN}",
        "Accept": "application/json",
        "User-Agent": "gct-listing-alert/1.0",
    })
    last = None
    for attempt in range(5):
        try:
            with urllib.request.urlopen(req, timeout=90) as r:
                return json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            body = e.read()[:300].decode("utf-8", "replace")
            last = f"HTTP {e.code}: {body}"
            if e.code == 429 or e.code >= 500:
                wait = e.headers.get("Retry-After") or e.headers.get("RateLimit-Reset")
                try:
                    wait = max(1, min(120, int(float(wait))))
                except (TypeError, ValueError):
                    wait = min(60, 5 * 2 ** attempt)
                time.sleep(wait)
                continue
            raise RuntimeError(f"SeatGeek GET /listings failed: {last}")
        except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
            last = str(e)
            time.sleep(min(60, 5 * 2 ** attempt))
    raise RuntimeError(f"SeatGeek GET /listings failed after retries: {last}")


def _mock_getter(path):
    with open(path, encoding="utf-8") as f:
        pages = json.load(f)
    if isinstance(pages, dict):
        pages = [pages]
    state = {"i": 0}

    def get(p, params, cursor=None):
        if p != "/listings":
            raise ValueError(f"read-only tool: refusing {p}")
        page = pages[min(state["i"], len(pages) - 1)]
        state["i"] += 1
        return page
    return get


def fetch_all_listings(getter=None):
    """Every listing on the account, following page cursors."""
    get = getter or _sg_get
    out, seen_ids, seen_cursors, cursor, total = [], set(), set(), None, None
    for _ in range(MAX_PAGES):
        data = get("/listings", {"per_page": PER_PAGE}, cursor)
        rows = data.get("listings") or []
        meta = data.get("meta") or {}
        total = meta.get("total", total)
        new = 0
        for l in rows:
            lid = str(l.get("seller_listing_id") or l.get("ticket_id") or l.get("sg_listing_id"))
            if lid not in seen_ids:
                seen_ids.add(lid)
                out.append(l)
                new += 1
        nxt = meta.get("next_page")
        if not nxt or nxt in seen_cursors or (rows and new == 0):
            break
        seen_cursors.add(nxt)
        cursor = nxt
    else:
        raise RuntimeError(f"stopped after {MAX_PAGES} pages; page cursor may be looping")
    if isinstance(total, int) and total != len(out):
        print(f"[sg-alert] note: API total {total}, pulled {len(out)}", flush=True)
    return out


# ── Platform API suggestions (optional) ──────────────────────────────────────

_suggest_cache = {}
_suggest_lookups = 0


def _platform_events(params):
    global _suggest_lookups
    key = json.dumps(params, sort_keys=True)
    if key in _suggest_cache:
        return _suggest_cache[key]
    if _suggest_lookups >= MAX_SUGGEST_LOOKUPS:
        return []
    _suggest_lookups += 1
    url = f"{PLATFORM_BASE}/events?{urlencode({**params, 'client_id': CLIENT_ID, 'per_page': 5})}"
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "gct-listing-alert/1.0"}), timeout=20) as r:
            evs = json.loads(r.read().decode("utf-8")).get("events") or []
    except Exception as e:
        print(f"[sg-alert] suggestion lookup failed: {e}", flush=True)
        evs = []
    _suggest_cache[key] = evs
    return evs


def suggest(listing):
    """SeatGeek events that this unmatched listing was probably meant to be."""
    if not CLIENT_ID:
        return []
    d = listing.get("event_date")
    if not d:
        return []
    try:
        day = datetime.strptime(d[:10], "%Y-%m-%d").date()
    except ValueError:
        return []
    # 1) What SeatGeek has at this venue that day (catches a wrong event name).
    evs = []
    if listing.get("venue"):
        evs = _platform_events({"q": listing["venue"],
                                "datetime_local.gte": f"{day}T00:00:00",
                                "datetime_local.lte": f"{day}T23:59:59"})
    # 2) Same event name within a week (catches a wrong date or venue name).
    if not evs and listing.get("event"):
        evs = _platform_events({"q": listing["event"],
                                "datetime_local.gte": f"{day - timedelta(days=7)}T00:00:00",
                                "datetime_local.lte": f"{day + timedelta(days=7)}T23:59:59"})
    out = []
    for e in evs[:3]:
        out.append({
            "title": e.get("title") or "",
            "venue": (e.get("venue") or {}).get("name") or "",
            "when": e.get("datetime_local") or "",
            "url": e.get("url") or "",
        })
    return out


# ── Classifying listings ─────────────────────────────────────────────────────

def listing_id(l):
    return str(l.get("seller_listing_id") or l.get("ticket_id") or l.get("sg_listing_id"))


def problem_of(l):
    """(signature, [(type, reason)]) if the listing is hidden, else None."""
    errs = [e for e in (l.get("errors") or []) if isinstance(e, dict)]
    if errs:
        pairs = sorted({(str(e.get("type") or "unknown"), str(e.get("reason") or "")) for e in errs})
        return ",".join(t for t, _ in pairs), pairs
    if l.get("event_id") in (None, "", 0):
        return "unmatched", [("unmatched", "")]
    return None


def is_past(l, today):
    d = (l.get("event_date") or "")[:10]
    try:
        return datetime.strptime(d, "%Y-%m-%d").date() < today
    except ValueError:
        return False  # no/odd date: keep it, a bad date is itself a listing problem


def fmt_time(t):
    if not t or str(t).startswith("00:00"):
        return "TBA"
    try:
        dt = datetime.strptime(str(t)[:5], "%H:%M")
        return dt.strftime("%I:%M%p").lstrip("0").lower()
    except ValueError:
        return str(t)


def fmt_date(d):
    try:
        return datetime.strptime((d or "")[:10], "%Y-%m-%d").strftime("%a %b %d, %Y").replace(" 0", " ")
    except ValueError:
        return d or "(no date)"


def fmt_money(v):
    try:
        return f"${float(v):,.2f}"
    except (TypeError, ValueError):
        return ""


def seats(l):
    a, b = l.get("seat_from"), l.get("seat_thru")
    if a in (None, "") and b in (None, ""):
        return ""
    return f"{a}-{b}" if a != b else f"{a}"


# ── State ────────────────────────────────────────────────────────────────────

def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            s = json.load(f)
    except Exception:
        s = {}
    s.setdefault("hidden", {})
    s.setdefault("fail_count", 0)
    s.setdefault("fail_alerted", False)
    return s


def save_state(s):
    os.makedirs(STATE_DIR, exist_ok=True)
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(s, f)
    os.replace(tmp, STATE_FILE)


# ── Email ────────────────────────────────────────────────────────────────────

def recipients():
    return [e.strip() for e in EMAIL_TO.split(",") if e.strip()]


def send_email(subject, html_body, csv_text=None, csv_name=None):
    to = recipients()
    if not (SENDGRID_API_KEY and to):
        raise RuntimeError("SENDGRID_API_KEY and SG_ALERT_EMAIL_TO must be set to send.")
    payload = {
        "personalizations": [{"to": [{"email": e} for e in to]}],
        "from": {"email": FROM_EMAIL, "name": "GoldCoast SeatGeek Alert"},
        "subject": subject,
        "content": [{"type": "text/html", "value": html_body}],
        "categories": ["seatgeek-listing-alert"],
    }
    if csv_text:
        payload["attachments"] = [{
            "content": base64.b64encode(csv_text.encode("utf-8")).decode("ascii"),
            "filename": csv_name or "seatgeek-hidden-listings.csv",
            "type": "text/csv",
            "disposition": "attachment",
        }]
    req = urllib.request.Request(
        "https://api.sendgrid.com/v3/mail/send",
        data=json.dumps(payload).encode(),
        headers={"Authorization": f"Bearer {SENDGRID_API_KEY}", "Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=30) as r:
        return r.status


def build_csv(rows):
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["event", "event_date", "event_time", "venue", "section", "row", "seats",
                "quantity", "price", "seller_listing_id", "sg_listing_id", "sg_event_id",
                "reason_code", "reason", "hidden_since_central"])
    for r in rows:
        l = r["listing"]
        w.writerow([l.get("event") or "", (l.get("event_date") or "")[:10], fmt_time(l.get("event_time")),
                    l.get("venue") or "", l.get("section") or "", l.get("row") or "", seats(l),
                    l.get("quantity") or "", l.get("cost") if l.get("cost") is not None else "",
                    r["id"], l.get("sg_listing_id") or "", l.get("event_id") or "",
                    "; ".join(t for t, _ in r["pairs"]),
                    "; ".join(reason for _, reason in r["pairs"] if reason),
                    r["since_central"]])
    return buf.getvalue()


def _why_html(pairs):
    parts = []
    for t, reason in pairs:
        hint = HINTS.get(t)
        text = hint or reason or t
        if hint and reason and reason.strip().lower() not in hint.lower():
            text = f"{hint} SeatGeek says: {reason}"
        parts.append(f"<b>{html.escape(t)}</b>: {html.escape(text)}")
    return "<br>".join(parts)


def _clean_reason(reason):
    """SeatGeek's reason text without its docs links (a long URL is what made
    the old table shrink in Gmail)."""
    s = re.sub(r"\s*See https?://\S+", "", reason or "")
    s = re.sub(r"https?://\S+", "", s)
    return re.sub(r"\s{2,}", " ", s).strip()


# Reason types whose SeatGeek text is specific to the listing (which barcodes
# failed, and how), so it's shown on that listing under the shared hint.
DETAIL_TYPES = {"barcode_errors"}


def _why_text(pairs):
    """Plain-English why, as HTML. The hint when we have one, else SeatGeek's
    own words (links removed)."""
    parts = []
    for t, reason in pairs:
        text = HINTS.get(t) or _clean_reason(reason) or t
        if text not in parts:
            parts.append(text)
    return "<br>".join(html.escape(p) for p in parts)


def _detail_text(pairs):
    parts = []
    for t, reason in pairs:
        if t in DETAIL_TYPES and reason:
            d = _clean_reason(reason)
            d = re.sub(r"^One or more verification errors were found:\s*", "", d)
            # "***1904: 'NOT FOUND'" -> "barcode ending 1904: NOT FOUND"
            d = re.sub(r"\*+(\w+):\s*'([^']+)'", r"barcode ending \1: \2", d)
            if d:
                parts.append(d)
    return html.escape("; ".join(parts))


def _suggest_html(sugs):
    if not sugs:
        return ""
    items = []
    for s in sugs:
        when = s["when"].replace("T", " ")[:16]
        label = html.escape(f"{s['title']} at {s['venue']}, {when}")
        items.append(f'<a href="{html.escape(s["url"])}">{label}</a>' if s["url"] else label)
    return ('<div style="margin-top:4px;color:#555">SeatGeek has: ' + "; ".join(items) + "</div>")


def build_email(new_rows, still_hidden, total_listings, daily=False):
    n = len(new_rows)
    n_new = sum(1 for r in new_rows if r.get("new"))
    shown = new_rows[:MAX_ROWS_IN_EMAIL]
    by_event = {}
    for r in shown:
        l = r["listing"]
        key = (l.get("event_date") or "", l.get("event") or "", l.get("venue") or "", l.get("event_time") or "")
        by_event.setdefault(key, []).append(r)

    # Linear layout (founder 12/11): no tables. A wide table shrank to unreadable
    # in Gmail when a reason carried SeatGeek's long docs link. Per event: a
    # header, the reason ONCE when every listing shares it, then one stacked block
    # per listing so the team can check them off one by one.
    blocks = []
    for (d, name, venue, t), rows in sorted(by_event.items()):
        whys = [_why_text(r["pairs"]) for r in rows]
        shared = whys[0] if len(set(whys)) == 1 else None
        sug = next((r.get("suggest") for r in rows if r.get("suggest")), None)
        head = (
            f'<div style="margin:26px 0 8px;padding-top:14px;border-top:2px solid #ddd">'
            f'<div style="font-size:17px;font-weight:bold">{html.escape(name or "(no event name)")}</div>'
            f'<div style="font-size:14px;color:#666;margin-top:2px">{html.escape(venue or "(no venue)")} &middot; '
            f'{html.escape(fmt_date(d))} &middot; {html.escape(fmt_time(t))} &middot; '
            f'{len(rows)} listing{"s" if len(rows) != 1 else ""}</div>')
        if shared:
            head += f'<div style="font-size:14px;margin-top:8px;line-height:1.5"><b>Why it\'s hidden:</b> {shared}</div>'
        head += (_suggest_html(sug) if sug else "") + "</div>"
        items = []
        for r, why in zip(rows, whys):
            l = r["listing"]
            where = f"Sec {l.get('section') or '?'}, Row {l.get('row') or '?'}"
            if seats(l):
                where += f", Seats {seats(l)}"
            new = '<b style="color:#c0392b">NEW</b> ' if daily and r.get("new") else ""
            qty = l.get("quantity")
            facts = " &middot; ".join(x for x in [
                f"{html.escape(str(qty))} ticket{'s' if str(qty) != '1' else ''}" if qty not in (None, "") else "",
                fmt_money(l.get("cost")) if l.get("cost") is not None else "",
                f"Listing ID {html.escape(r['id'])}"] if x)
            item = (f'<div style="margin:0 0 10px;padding:10px 12px;border:1px solid #e3e3e3;border-radius:6px">'
                    f'<div style="font-size:15px">{new}<b>{html.escape(where)}</b></div>'
                    f'<div style="font-size:14px;color:#555;margin-top:2px">{facts}</div>')
            if not shared:
                item += f'<div style="font-size:14px;margin-top:6px;line-height:1.5"><b>Why:</b> {why}</div>'
            detail = _detail_text(r["pairs"])
            if detail:
                item += f'<div style="font-size:13px;color:#555;margin-top:4px">SeatGeek says: {detail}</div>'
            items.append(item + "</div>")
        blocks.append(head + "".join(items))

    more = ""
    if n > len(shown):
        more = f'<p style="color:#555">And {n - len(shown)} more in the attached CSV.</p>'
    still = ""
    if still_hidden and not daily:
        still = (f'<p style="color:#555">{still_hidden} listing{"s" if still_hidden != 1 else ""} from earlier '
                 f'alerts {"are" if still_hidden != 1 else "is"} still hidden. The attached CSV has every hidden listing.</p>')
    if daily:
        intro = (f"{n} listing{'s' if n != 1 else ''} {'are' if n != 1 else 'is'} on SeatGeek but hidden from buyers "
                 f"right now ({n_new} new since the last email). The reason comes from SeatGeek. "
                 f"Fix each one in Automatiq. Once SeatGeek gets the change and accepts it, the listing is "
                 f"live for buyers and drops off this email.")
        footer = (f"Checked {total_listings:,} SeatGeek listings. Listings hidden for less than "
                  f"{GRACE_MIN} minutes wait for the next email.")
    else:
        intro = (f"{n} listing{'s' if n != 1 else ''} {'are' if n != 1 else 'is'} on SeatGeek but hidden from buyers. "
                 f"The reason comes from SeatGeek. Fix each one in Automatiq. Once SeatGeek gets the change "
                 f"and accepts it, the listing is live for buyers.")
        footer = (f"Checked {total_listings:,} SeatGeek listings. "
                  f"Only listings hidden for {GRACE_MIN}+ minutes are sent, and each one is sent once.")
    body = (f'<html><body style="font-family:Arial,Helvetica,sans-serif;color:#222;max-width:700px">'
            f'<p style="font-size:15px;line-height:1.5">{html.escape(intro)}</p>{"".join(blocks)}{more}{still}'
            f'<p style="font-size:11px;color:#999;margin-top:24px">{html.escape(footer)}</p>'
            f"</body></html>")

    if daily:
        if n == 1:
            l = new_rows[0]["listing"]
            subject = (f"SeatGeek daily: 1 listing not showing ({l.get('event') or 'unknown event'}, "
                       f"{fmt_date(l.get('event_date'))})")
        else:
            subject = f"SeatGeek daily: {n} listings not showing ({n_new} new)"
        return subject, body
    if n == 1:
        l = new_rows[0]["listing"]
        subject = f"SeatGeek: 1 listing not showing ({l.get('event') or 'unknown event'}, {fmt_date(l.get('event_date'))})"
    else:
        events = {(r['listing'].get('event'), r['listing'].get('event_date')) for r in new_rows}
        subject = f"SeatGeek: {n} listings not showing across {len(events)} event{'s' if len(events) != 1 else ''}"
    return subject, body


def all_clear_email(total_listings):
    subject = f"SeatGeek daily: all {total_listings:,} listings showing"
    body = ('<html><body style="font-family:Arial,Helvetica,sans-serif;color:#222">'
            f"<p>All {total_listings:,} Gold Coast listings on SeatGeek are visible to buyers. "
            "Nothing to fix today.</p></body></html>")
    return subject, body


def failure_email(err, count):
    subject = "SeatGeek listing alert can't reach SeatGeek"
    body = ('<html><body style="font-family:Arial,Helvetica,sans-serif;color:#222">'
            f"<p>The hidden-listing check has failed {count} times in a row, so it can't tell you about "
            f"hidden listings right now.</p><p>Last error: <code>{html.escape(str(err)[:500])}</code></p>"
            "<p>If this says 401 or 403, the SeatGeek seller token was changed or revoked and needs to be "
            "replaced on Railway (SEATGEEK_SELLER_TOKEN). You'll get this email once per outage.</p>"
            "</body></html>")
    return subject, body


# ── Main ─────────────────────────────────────────────────────────────────────

def run(send=False, now=None, getter=None, sender=None, state=None, persist=True):
    """One check. Returns a summary dict. `send=False` is a dry run."""
    now = now or datetime.now(timezone.utc)
    sender = sender or send_email
    today = now.astimezone(CENTRAL).date()
    st = state if state is not None else (load_state() if send else {"hidden": {}, "fail_count": 0, "fail_alerted": False})

    try:
        listings = fetch_all_listings(getter)
    except Exception as e:
        print(f"[sg-alert] check failed: {e}", flush=True)
        if send:
            st["fail_count"] = int(st.get("fail_count") or 0) + 1
            if st["fail_count"] >= FAIL_ALERT_AFTER and not st.get("fail_alerted"):
                try:
                    sender(*failure_email(e, st["fail_count"]))
                    st["fail_alerted"] = True
                except Exception as se:
                    print(f"[sg-alert] could not send the failure email: {se}", flush=True)
            if persist:
                save_state(st)
        return {"ok": False, "error": str(e), "fail_count": st.get("fail_count", 0)}

    st["fail_count"] = 0
    st["fail_alerted"] = False

    current = {}
    for l in listings:
        p = problem_of(l)
        if p and not is_past(l, today):
            current[listing_id(l)] = (l, p[0], p[1])

    hidden = st["hidden"]
    now_iso = now.isoformat()
    for lid, (l, sig, pairs) in current.items():
        prev = hidden.get(lid)
        if not prev or prev.get("sig") != sig:
            hidden[lid] = {"since": now_iso, "sig": sig, "alerted": None}
    # A pull far smaller than the last one may be a partial page set. Dropping
    # state on it would re-alert those listings later, so skip cleanup this once.
    last_count = int(st.get("last_count") or 0)
    partial = last_count >= 200 and len(listings) < last_count * 0.5
    st["last_count"] = len(listings)
    if partial:
        print(f"[sg-alert] pulled {len(listings)} vs {last_count} last time; keeping state this check", flush=True)
    else:
        for lid in list(hidden):
            if lid not in current:  # fixed, sold, deleted or event passed
                del hidden[lid]

    grace = timedelta(minutes=GRACE_MIN)
    rows_all, rows_new = [], []
    for lid, (l, sig, pairs) in current.items():
        h = hidden[lid]
        since = datetime.fromisoformat(h["since"])
        due = (now - since) >= grace if send else True  # dry run previews everything hidden now
        row = {"id": lid, "listing": l, "pairs": pairs, "aged": due,
               "since_central": since.astimezone(CENTRAL).strftime("%Y-%m-%d %H:%M")}
        rows_all.append(row)
        if not h.get("alerted") and due:
            rows_new.append(row)

    sort_key = lambda r: ((r["listing"].get("event_date") or ""), r["listing"].get("event") or "",
                          str(r["listing"].get("section") or ""), str(r["listing"].get("row") or ""))
    rows_all.sort(key=sort_key)
    rows_new.sort(key=sort_key)
    still_hidden = sum(1 for r in rows_all if hidden[r["id"]].get("alerted"))

    summary = {"ok": True, "listings": len(listings), "hidden_now": len(current),
               "new_alerts": len(rows_new), "still_hidden": still_hidden, "sent": False}
    print(f"[sg-alert] {len(listings)} listings, {len(current)} hidden (future events), "
          f"{len(rows_new)} new to alert, {still_hidden} already alerted", flush=True)

    daily = ALERT_MODE != "instant"
    local = now.astimezone(CENTRAL)
    today_str = local.strftime("%Y-%m-%d")
    if daily:
        email_due = (not send) or (local.hour >= DIGEST_HOUR and st.get("last_digest") != today_str)
        to_email = [r for r in rows_all if r["aged"]] if email_due else []
        if email_due and send and not to_email and rows_all:
            email_due = False  # hidden listings still inside the grace window: never send an all-clear
        for r in to_email:
            r["new"] = not hidden[r["id"]].get("alerted")
    else:
        email_due = bool(rows_new)
        to_email = rows_new
    summary["emailed_rows"] = 0

    if email_due:
        for r in to_email:
            if any(t in ("no_event_match", "unmatched") for t, _ in r["pairs"]):
                r["suggest"] = suggest(r["listing"])
        if to_email:
            subject, body = build_email(to_email, still_hidden, len(listings), daily=daily)
        else:
            subject, body = all_clear_email(len(listings))
        csv_text = build_csv(rows_all) if rows_all else None
        if send:
            try:
                sender(subject, body, csv_text, f"seatgeek-hidden-listings-{today}.csv")
                for r in to_email:
                    hidden[r["id"]]["alerted"] = now_iso
                if daily:
                    st["last_digest"] = today_str  # latch only after a successful send
                summary["sent"] = True
                summary["emailed_rows"] = len(to_email)
                print(f"[sg-alert] emailed {len(to_email)} hidden listing(s) to {', '.join(recipients())}", flush=True)
            except Exception as e:
                print(f"[sg-alert] email failed, will retry next check: {e}", flush=True)
        else:
            with open(PREVIEW_FILE, "w", encoding="utf-8") as f:
                f.write(f"<!-- Subject: {html.escape(subject)} -->\n{body}")
            if csv_text:
                with open(PREVIEW_FILE.replace(".html", ".csv"), "w", encoding="utf-8", newline="") as f:
                    f.write(csv_text)
            summary["emailed_rows"] = len(to_email)
            print(f"[sg-alert] DRY RUN, nothing sent. Subject: {subject}", flush=True)
            print(f"[sg-alert] preview: {PREVIEW_FILE}", flush=True)
        summary["subject"] = subject

    if send and persist:
        save_state(st)
    return summary


def main():
    send = os.environ.get("SEND") == "1"
    mock = os.environ.get("MOCK")
    getter = _mock_getter(mock) if mock else None
    res = run(send=send, getter=getter)
    sys.exit(0 if res.get("ok") else 1)


if __name__ == "__main__":
    main()
