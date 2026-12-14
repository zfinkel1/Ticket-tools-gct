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

Seat-map check (daily email only, needs SEATGEEK_CLIENT_ID): a listing can be
visible and still not match SeatGeek's seat map for the event (e.g. "FLOOR 3"
when the map's floor sections are "GA Floor Kiss" etc). The daily email lists
those too, under their own heading, with the closest names on the map.

Stateless mode (SG_STATELESS=1, what the GitHub Actions workflow uses): one
email per run with everything wrong right now, no state file, no grace period,
no NEW marks. A failed SeatGeek pull is retried once after 5 minutes, then the
"can't reach SeatGeek" email goes out and the run exits 1.
SG_QUIET=1 (automatic on GitHub Actions) keeps listing details, counts and
email addresses out of the log, because a public repo's Actions logs are public.

Run:
  py seatgeek_listings.py                    dry run: prints + writes _sg-listing-alert-preview.html,
                                             sends nothing, saves no state, ignores the grace period
  SEND=1 py seatgeek_listings.py             real run (this is what worker.py runs)
  SEND=1 SG_STATELESS=1 py seatgeek_listings.py   one-shot daily email (GitHub Actions)
  MOCK=pages.json py seatgeek_listings.py    use saved GET /listings responses (a JSON list of pages)

Env:
  SEATGEEK_SELLER_TOKEN   seller API token (required unless MOCK)
  SG_ALERT_EMAIL_TO       comma-separated recipients (required to send)
  SENDGRID_API_KEY, FROM_EMAIL
  SG_GRACE_MIN            minutes a listing must stay hidden before it alerts (default 30)
  SG_FAIL_ALERT_AFTER     failed checks in a row before the "alert is down" email (default 4)
  SEATGEEK_CLIENT_ID      SeatGeek Platform client id (free, seatgeek.com/account/develop):
                          turns on the seat-map check and adds "what SeatGeek calls this
                          event" suggestions to unmatched listings. Without it both are skipped.
  SG_STATELESS, SG_QUIET  see above
  SG_SAMPLE               1 = test email: "[SAMPLE]" subject, never sent to a goldcoasttickets.com
                          address (the workflow sets it on a push to a sample/ branch)

Daily email order (founder 12/14): 1. event mapping, 2. sections not on the seat
map, 3. barcodes (its own part), 4. any other hidden reason (only when there is one).
"""
import os, re, sys, json, csv, io, html, time, base64, difflib, itertools, urllib.request, urllib.error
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
# `or`, not a get() default: GitHub passes an unset secret as an empty string.
FROM_EMAIL = os.environ.get("FROM_EMAIL") or "noreply@sportscardnetwork.ai"
EMAIL_TO = os.environ.get("SG_ALERT_EMAIL_TO", "")
STATELESS = os.environ.get("SG_STATELESS") == "1"
# Sample run: the subject says [SAMPLE] and no team address gets it (see recipients()).
SAMPLE = os.environ.get("SG_SAMPLE") == "1"
SAMPLE_TO = os.environ.get("SG_SAMPLE_TO", "")
TEAM_DOMAINS = ("goldcoasttickets.com", "lftcorp.com")
# Which company's SeatGeek account this run checks (one run per company; the
# workflow runs Gold Coast, then LFT). Gold Coast keeps its original names.
DEFAULT_COMPANY = "Gold Coast"
COMPANY = (os.environ.get("SG_COMPANY") or DEFAULT_COMPANY).strip()
SENDER_NAME = "GoldCoast SeatGeek Alert" if COMPANY == DEFAULT_COMPANY else f"{COMPANY} SeatGeek Alert"
TOKEN_SECRET = os.environ.get("SG_TOKEN_SECRET") or "SEATGEEK_SELLER_TOKEN"
QUIET = os.environ.get("SG_QUIET") == "1" or os.environ.get("GITHUB_ACTIONS") == "true"
RETRY_WAIT_SEC = 300     # stateless mode: one retry of a failed pull after this long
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
MAP_MAX_EVENTS = int(os.environ.get("SG_MAP_MAX_EVENTS", "1500"))  # seat maps fetched per run
MAP_PAUSE_SEC = 0.2      # between seat-map lookups, to be polite to the free API

# Plain-English fix hints for SeatGeek's reason codes. Anything not listed shows
# SeatGeek's own reason text. not_on_map / row_not_on_map are ours (seat-map check).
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
    "not_on_map": "The section name doesn't match any section on SeatGeek's seat map for this "
                  "event, so SeatGeek may not be able to show it on the map. Change the section in "
                  "Automatiq to the name SeatGeek's map uses.",
    "row_not_on_map": "The row isn't on SeatGeek's seat map for that section, so SeatGeek may not be "
                      "able to show it on the map. Check the row in Automatiq.",
}


def log(msg, private=False):
    """Print a log line. private lines (counts, subjects, addresses) are dropped
    in quiet mode, because a public repo's GitHub Actions logs are public."""
    if private and QUIET:
        return
    print(f"[sg-alert] {msg}", flush=True)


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
        log(f"note: API total {total}, pulled {len(out)}", private=True)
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
        log(f"suggestion lookup failed: {e}", private=True)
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


# ── Seat-map check (needs SEATGEEK_CLIENT_ID) ────────────────────────────────
# SeatGeek's free Platform API returns every section on an event's seat map and
# its rows: GET /2/events/section_info/{event_id} -> {"sections": {"108": ["1",..]}}.
# Map names are slugs ("orchestra-left", "305-club", "ring-of-honor-402") and
# SeatGeek maps broker names onto them itself, so matching here is deliberately
# LOOSE: abbreviations (ORCH-L, MEZZLC, LOMEZZ), numbered sections with extra
# words on the map (305 -> 305-club, 405L -> 405-left), sponsor words (BMO HARRIS
# CLUB -> harris-club), broker shorthand (MNFL4L -> Main Floor 4 L, C243 -> Club 243)
# and small typos all count as on the map. Only names that match nothing are
# flagged: things like "FLOOR 3" when the map's floor is "GA Floor Kiss" etc, or
# row 18 on a section the map shows with 17 rows. Tuned 12/11 against live data:
# about 1% of visible listings flag, and each flag checked by hand was real.

SECTION_ABBR = {
    "orch": ["orchestra"], "orc": ["orchestra"], "mezz": ["mezzanine"], "mez": ["mezzanine"],
    "balc": ["balcony"], "bal": ["balcony"], "lo": ["lower"], "low": ["lower"], "lwr": ["lower"],
    "up": ["upper"], "upr": ["upper"], "upp": ["upper"], "l": ["left"], "lft": ["left"],
    "r": ["right"], "rt": ["right"], "rgt": ["right"], "c": ["center"], "ctr": ["center"],
    "cntr": ["center"], "centre": ["center"], "lc": ["left", "center"], "rc": ["right", "center"],
    "cl": ["center", "left"], "cr": ["center", "right"], "flr": ["floor"], "fl": ["floor"],
    "dc": ["dress", "circle"], "ctsds": ["courtside"], "cts": ["courtside"], "csd": ["courtside"],
    "ste": ["suite"], "suites": ["suite"], "bx": ["box"], "boxes": ["box"], "fr": ["front"],
    "frt": ["front"], "rr": ["rear"], "terr": ["terrace"], "pav": ["pavilion"], "res": ["reserved"],
    "lg": ["loge"], "gen": ["general"], "adm": ["admission"],
    # "field" and "floor" are the same seats at stadium concerts (map: Floor G, ours: FIELD G)
    "field": ["floor"], "fld": ["floor"],
    "first": ["1"], "second": ["2"], "third": ["3"], "fourth": ["4"], "fifth": ["5"],
}
SIDE_ABBR = {"l", "r", "c", "lc", "rc", "cl", "cr"}
SECTION_NOISE = {"section", "sect", "sec", "the", "of", "and", "at"}
_SPLIT_WORDS = set(SECTION_ABBR) | {"ga", "pit", "floor", "box", "club", "suite", "vip"}


def _split_compound(t):
    """'mezzlc' -> ['mezz', 'lc'], 'lomezz' -> ['lo', 'mezz'], 'pitga' -> ['pit', 'ga'];
    only when both halves are known words, so real words ('banner') stay whole."""
    if t in SECTION_ABBR or t.isdigit():
        return [t]
    for i in range(1, len(t)):
        if t[:i] in _SPLIT_WORDS and t[i:] in _SPLIT_WORDS:
            return [t[:i], t[i:]]
    return [t]


def _is_subseq(short, long):
    it = iter(long)
    return all(ch in it for ch in short)


_SIDE_SUFFIX = [("lc", {"left", "center"}), ("rc", {"right", "center"}), ("lt", {"left"}),
                ("rt", {"right"}), ("l", {"left"}), ("r", {"right"}), ("c", {"center"})]
_SIDES = {"left", "right", "center"}


def _abbrev_match(code, digits, map_tokens):
    """Broker shorthand: MNFL4L -> Main Floor 4 L, WL18 -> West Loge 18,
    C243 -> Club 243, PREM -> Premium, ORCHGA -> GA Orchestra. The code's letters
    must appear in order in the map name (any word order), starting on the same
    letter, and its numbers must be exactly the map name's numbers. A trailing
    L/R/C has to agree with the map's left/right/center (CORCHR is not
    'orchestra left center')."""
    if [t for t in map_tokens if t.isdigit()] != digits and \
            sorted(t for t in map_tokens if t.isdigit()) != sorted(digits):
        return False
    map_sides = _SIDES & set(map_tokens)
    if map_sides:
        for suf, need in _SIDE_SUFFIX:
            if code.endswith(suf) and len(code) > len(suf):
                if not need <= map_sides:
                    return False
                code = code[:-len(suf)]
                break
    words = map_tokens[:4]
    for perm in (itertools.permutations(words) if len(words) > 1 else [words]):
        name = "".join(perm)
        if name and name[0] == code[0] and _is_subseq(code, name):
            return True
    return False


def section_tokens(s):
    """A section name as comparable words: 'ORCH-L' -> ['orchestra', 'left'],
    '405L' -> ['405', 'left'], 'UDGA02' -> ['udga', '2']."""
    s = re.sub(r"[^a-z0-9]+", " ", str(s or "").lower())
    s = re.sub(r"(?<=[a-z])(?=\d)|(?<=\d)(?=[a-z])", " ", s)
    parts = []
    for t in s.split():
        if t not in SECTION_NOISE:
            parts += _split_compound(t)
    multi = len(parts) > 1
    out = []
    for t in parts:
        if t.isdigit():
            out.append(str(int(t)))
        elif t in SECTION_ABBR and (multi or t not in SIDE_ABBR):
            out += SECTION_ABBR[t]  # a lone "C" is section C, not "center"
        else:
            out.append(t)
    return " ".join(out).replace("general admission", "ga").split()


def _required(toks):
    return {t for t in toks if not (len(t) == 1 and t.isalpha())}  # lone letters are optional


def _strong_words(toks):
    return {t for t in toks if not t.isdigit() and (len(t) >= 3 or t == "ga")
            and t not in ("left", "right", "center")}


def section_match(section, map_sections):
    """map_sections: [(slug, tokens)]. Returns ('exact', slug), ('loose', slug),
    or (None, [up to 3 closest slugs]) when nothing on the map matches."""
    st = section_tokens(section)
    if not st or not map_sections:
        return "loose", None
    vocab = {t for _, mt in map_sections for t in mt}
    st = [t if (t in vocab or len(t) < 5 or t.isdigit())
          else (difflib.get_close_matches(t, vocab, 1, 0.85) or [t])[0] for t in st]  # MEZZANINI
    S = set(st)
    for slug, mt in map_sections:
        if "".join(st) == "".join(mt) or S == set(mt):
            return "exact", slug
    if len(st) == 1 and len(st[0]) == 1 and st[0].isalpha():
        for slug, mt in map_sections:  # floor letters: A -> floor-a, SEC C -> floor-c-1
            parts = str(slug).lower().split("-")  # raw slug: in tokens 'floor-c' reads 'floor center'
            if len(parts) >= 2 and parts[0] in ("floor", "field", "pit", "ga") and parts[1] == st[0]:
                return "loose", slug
    req = _required(st)
    for slug, mt in map_sections:      # ours is inside a map name: 305 -> 305-club
        if req and req <= set(mt):
            return "loose", slug
    for slug, mt in map_sections:      # a map name is inside ours: BMO HARRIS CLUB -> harris-club, 10-L -> 10
        M = _required(mt)
        if M and (_strong_words(M) or any(t.isdigit() for t in M)) and M <= S:
            return "loose", slug
    # Broker shorthand (MNFL4L, WL18, C243, PREM, ORCHGA). Built from the raw name,
    # so 'MNFL4L' is 'mnfl4l', not the tokens above.
    raw = re.sub(r"[^a-z0-9]", "", str(section or "").lower())
    raw = re.sub(r"^(section|sect|sec)", "", raw)
    letters = re.sub(r"\d", "", raw)
    digits = [str(int(d)) for d in re.findall(r"\d+", raw)]
    if len(raw) >= 3 and letters and (len(letters) >= 2 or digits):  # C243 yes, lone "A" no
        code = re.sub(r"(?<=\D)0+(?=\d)|^0+(?=\d)", "", raw)
        for slug, mt in map_sections:
            if _abbrev_match(code, digits, mt):
                return "loose", slug
    names = {"".join(mt): slug for slug, mt in map_sections}
    return None, [names[n] for n in difflib.get_close_matches("".join(st), list(names), 3, 0.5)]


def _norm_row(r):
    r = str(r or "").strip().lower()
    return str(int(r)) if r.isdigit() else r


def _row_range(rows):
    digits = sorted(int(r) for r in rows if r.isdigit())
    if len(digits) > len(rows) / 2:
        return f"{digits[0]} to {digits[-1]}"
    letters = sorted((r for r in rows if not r.isdigit()), key=lambda r: (len(r), r))
    return f"{letters[0].upper()} to {letters[-1].upper()}"


def map_name(slug):
    """'ga-floor-kiss' -> 'GA Floor Kiss', 'level-i-suite-12' -> 'Level I Suite 12'."""
    up = {"ga", "ada", "sro", "wc", "vip", "i", "ii", "iii", "iv"}
    return " ".join(w.upper() if w in up else w.capitalize() for w in str(slug).split("-") if w)


_map_cache = {}


def _section_info(event_id):
    """{section: [rows]} for the event's seat map, or None (no map / lookup failed)."""
    if event_id in _map_cache:
        return _map_cache[event_id]
    url = f"{PLATFORM_BASE}/events/section_info/{int(event_id)}?{urlencode({'client_id': CLIENT_ID})}"
    req = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": "gct-listing-alert/1.0"})
    secs = None
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                secs = json.loads(r.read().decode("utf-8")).get("sections") or None
            break
        except urllib.error.HTTPError as e:
            if e.code == 429 or e.code >= 500:
                time.sleep(5 * 2 ** attempt)
                continue
            break  # 404 = SeatGeek has no map for this event; 401/403 = bad client id
        except (urllib.error.URLError, TimeoutError, ConnectionError, ValueError):
            time.sleep(5 * 2 ** attempt)
    _map_cache[event_id] = secs
    time.sleep(MAP_PAUSE_SEC)
    return secs


def _map_row(l, kind, note):
    return {"id": listing_id(l), "listing": l, "pairs": [(kind, "")], "aged": True,
            "since_central": "", "map_note": note}


def map_check(listings, today):
    """Visible listings whose section (or row) isn't on SeatGeek's seat map.
    Returns (rows, stats). Skipped without SEATGEEK_CLIENT_ID."""
    stats = {"skipped": not CLIENT_ID, "events": 0, "mapped": 0, "no_map": 0, "flagged": 0}
    if not CLIENT_ID:
        return [], stats
    by_event = {}
    for l in listings:
        if problem_of(l) or is_past(l, today) or not str(l.get("section") or "").strip():
            continue
        if "parking" in (str(l.get("event") or "") + " " + str(l.get("venue") or "")).lower():
            continue  # parking passes have lots, not a seat map
        by_event.setdefault(l.get("event_id"), []).append(l)
    rows = []
    for eid in sorted(by_event, key=str)[:MAP_MAX_EVENTS]:
        stats["events"] += 1
        secs = _section_info(eid)
        if not secs:
            stats["no_map"] += 1
            continue
        stats["mapped"] += 1
        mp = [(k, section_tokens(k)) for k in secs]
        for l in by_event[eid]:
            kind, x = section_match(l.get("section"), mp)
            if kind is None:
                note = ("Closest on SeatGeek's map: " + ", ".join(map_name(s) for s in x)) if x \
                    else "Nothing on SeatGeek's map for this event looks close."
                rows.append(_map_row(l, "not_on_map", note))
            elif kind == "exact":
                mrows = [_norm_row(r) for r in (secs.get(x) or []) if str(r).strip()]
                r = _norm_row(l.get("row"))
                if mrows and r and r not in set(mrows):
                    digit_map = sum(1 for z in mrows if z.isdigit()) > len(mrows) / 2
                    if r.isdigit() == digit_map:  # "A" vs a numbered map is a naming style, skip it
                        rows.append(_map_row(l, "row_not_on_map",
                                             f"Row {l.get('row')} isn't on SeatGeek's map for section "
                                             f"{l.get('section')} (the map shows rows {_row_range(mrows)})."))
    if len(by_event) > MAP_MAX_EVENTS:
        log(f"seat-map check stopped at {MAP_MAX_EVENTS} events", private=True)
    stats["flagged"] = len(rows)
    log(f"seat maps: {stats['mapped']} of {stats['events']} events, {len(rows)} listing(s) off the map",
        private=True)
    return rows, stats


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

def _is_team(address):
    a = address.lower()
    return any(a.endswith("@" + d) for d in TEAM_DOMAINS)


def recipients():
    """SG_ALERT_EMAIL_TO, split. A sample run (SG_SAMPLE=1, a push to a sample/
    branch) goes to ONE address only: the first non-team address of
    SG_SAMPLE_TO (the workflow passes the Gold Coast list, which starts with the
    founder's own inbox), else of SG_ALERT_EMAIL_TO. Team addresses
    (goldcoasttickets.com, lftcorp.com) never get a sample."""
    if SAMPLE:
        pool = [e.strip() for e in (SAMPLE_TO or EMAIL_TO).split(",") if e.strip()]
        personal = [e for e in pool if not _is_team(e)]
        return personal[:1]
    return [e.strip() for e in EMAIL_TO.split(",") if e.strip()]


def send_email(subject, html_body, csv_text=None, csv_name=None):
    to = recipients()
    if not (SENDGRID_API_KEY and to):
        raise RuntimeError("SENDGRID_API_KEY and SG_ALERT_EMAIL_TO must be set to send"
                           + (" (a sample run skips team addresses)." if SAMPLE else "."))
    if COMPANY != DEFAULT_COMPANY:
        subject = f"{COMPANY} {subject}"
    if SAMPLE:
        subject = "[SAMPLE] " + subject
    payload = {
        "personalizations": [{"to": [{"email": e} for e in to]}],
        "from": {"email": FROM_EMAIL, "name": SENDER_NAME},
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
                    "; ".join(reason for _, reason in r["pairs"] if reason) or r.get("map_note") or "",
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


# One color per part of the daily email (founder 12/11: make "not on the map" way
# clearer; 12/14: event mapping first, then sections, then barcodes on their own).
HIDDEN_COLOR, HIDDEN_TINT = "#c0392b", "#fdecea"   # red: event mapping, buyers can't see it at all
MAP_COLOR, MAP_TINT = "#1a5fb4", "#e8f0fb"         # blue: for sale, but off the seat map
BARCODE_COLOR, BARCODE_TINT = "#a14d00", "#fdf0e3" # orange: hidden until the barcodes are fixed
OTHER_COLOR, OTHER_TINT = "#555555", "#f1f1f1"     # gray: any other reason SeatGeek sends
OK_COLOR, OK_TINT = "#1e7e34", "#e9f6ec"

# no_event_key_hash: seen live 12/14 on LFT, "Listing has not been matched to an event yet".
EVENT_TYPES = {"no_event_match", "unmatched", "no_event_key_hash"}
BARCODE_TYPES = {"no_barcodes", "barcode_errors"}


def hidden_part(row):
    """Which part of the daily email a hidden listing goes in. Event mapping wins
    (it has to be fixed before anything else can be checked); the listing's other
    reasons still show on it."""
    types = {t for t, _ in row["pairs"]}
    if types & EVENT_TYPES:
        return "event"
    if types & BARCODE_TYPES:
        return "barcode"
    return "other"


def _event_blocks(rows_in, mark_new, why_label, accent="#999999"):
    """Linear layout (founder 12/11): no tables. A wide table shrank to unreadable
    in Gmail when a reason carried SeatGeek's long docs link. Per event: a
    header, the reason ONCE when every listing shares it, then one stacked block
    per listing so the team can check them off one by one. `accent` colors the
    event rule and each listing's left edge, so you can tell which section
    you're in while scrolling."""
    by_event = {}
    for r in rows_in:
        l = r["listing"]
        key = (l.get("event_date") or "", l.get("event") or "", l.get("venue") or "", l.get("event_time") or "")
        by_event.setdefault(key, []).append(r)
    blocks = []
    for (d, name, venue, t), rows in sorted(by_event.items()):
        whys = [_why_text(r["pairs"]) for r in rows]
        shared = whys[0] if len(set(whys)) == 1 else None
        sug = next((r.get("suggest") for r in rows if r.get("suggest")), None)
        head = (
            f'<div style="margin:26px 0 8px;padding-top:14px;border-top:3px solid {accent}">'
            f'<div style="font-size:17px;font-weight:bold">{html.escape(name or "(no event name)")}</div>'
            f'<div style="font-size:14px;color:#666;margin-top:2px">{html.escape(venue or "(no venue)")} &middot; '
            f'{html.escape(fmt_date(d))} &middot; {html.escape(fmt_time(t))} &middot; '
            f'{len(rows)} listing{"s" if len(rows) != 1 else ""}</div>')
        if shared:
            head += f'<div style="font-size:14px;margin-top:8px;line-height:1.5"><b>{why_label}:</b> {shared}</div>'
        head += (_suggest_html(sug) if sug else "") + "</div>"
        items = []
        for r, why in zip(rows, whys):
            l = r["listing"]
            where = f"Sec {l.get('section') or '?'}, Row {l.get('row') or '?'}"
            if seats(l):
                where += f", Seats {seats(l)}"
            new = '<b style="color:#c0392b">NEW</b> ' if mark_new and r.get("new") else ""
            qty = l.get("quantity")
            facts = " &middot; ".join(x for x in [
                f"{html.escape(str(qty))} ticket{'s' if str(qty) != '1' else ''}" if qty not in (None, "") else "",
                fmt_money(l.get("cost")) if l.get("cost") is not None else "",
                f"Listing ID {html.escape(r['id'])}"] if x)
            item = (f'<div style="margin:0 0 10px;padding:10px 12px;border:1px solid #e3e3e3;'
                    f'border-left:5px solid {accent};border-radius:6px">'
                    f'<div style="font-size:15px">{new}<b>{html.escape(where)}</b></div>'
                    f'<div style="font-size:14px;color:#555;margin-top:2px">{facts}</div>')
            if not shared:
                item += f'<div style="font-size:14px;margin-top:6px;line-height:1.5"><b>Why:</b> {why}</div>'
            detail = _detail_text(r["pairs"])
            if detail:
                item += f'<div style="font-size:13px;color:#555;margin-top:4px">SeatGeek says: {detail}</div>'
            if r.get("map_note"):
                item += f'<div style="font-size:13px;color:#555;margin-top:4px">{html.escape(r["map_note"])}</div>'
            items.append(item + "</div>")
        blocks.append(head + "".join(items))
    return blocks


def _banner(title, sub, color):
    """Full-width colored bar that splits the email into its sections."""
    return (f'<div style="background:{color};background-color:{color};color:#ffffff;border-radius:8px;'
            f'padding:14px 18px;margin:34px 0 14px">'
            f'<div style="font-size:21px;font-weight:bold;color:#ffffff">{html.escape(title)}</div>'
            f'<div style="font-size:14px;margin-top:4px;color:#ffffff">{html.escape(sub)}</div></div>')


def _note_row(text, color, tint):
    return (f'<div style="border-left:6px solid {color};background:{tint};background-color:{tint};'
            f'border-radius:4px;padding:10px 14px;margin:0 0 8px;font-size:16px;line-height:1.4;color:{color}">'
            f'<b>{html.escape(text)}</b></div>')


def _summary_row(count, label, color, tint):
    return (f'<div style="border-left:6px solid {color};background:{tint};background-color:{tint};'
            f'border-radius:4px;padding:10px 14px;margin:0 0 8px;font-size:16px;line-height:1.4">'
            f'<b style="color:{color};font-size:22px">{html.escape(str(count))}</b>&nbsp; {html.escape(label)}</div>')


def map_failed(map_stats):
    """The seat-map check was on but got no maps at all (client id blocked, API down)."""
    s = map_stats or {}
    return bool(not s.get("skipped") and s.get("events") and not s.get("mapped"))


MAP_FAILED_HTML = ('<p style="font-size:14px;color:#c0392b;line-height:1.5">The seat map check didn\'t run today: '
                   "SeatGeek's seat map service didn't answer. If this keeps happening, the SeatGeek client ID "
                   "needs replacing.</p>")


def _intro(text):
    return f'<p style="font-size:15px;line-height:1.5">{html.escape(text)}</p>'


def _more(total, shown):
    return (f'<p style="color:#555">And {total - shown} more in the attached CSV.</p>'
            if total > shown else "")


def _daily_email(hidden_rows, total_listings, map_rows, track_new, map_stats):
    """The daily email (founder 12/14): a summary up top, then one part per kind
    of problem in the order the team fixes them: 1. event mapping, 2. sections
    not on the seat map, 3. barcodes, on its own, and 4. anything else SeatGeek
    sends (only when there is some). Each part keeps the per-event layout."""
    parts = {"event": [], "barcode": [], "other": []}
    for r in hidden_rows:
        parts[hidden_part(r)].append(r)
    ev, bc, ot = parts["event"], parts["barcode"], parts["other"]
    m = len(map_rows)
    stats = map_stats or {}
    mapped = stats.get("mapped") or 0
    map_ran = bool(mapped)
    mark_new = bool(track_new)

    def count_label(n, one, many):
        return f"{n} {one if n == 1 else many}"

    # Summary up top: one row per part, in the same order as the parts below.
    top = _summary_row(len(ev), "event mapping. Hidden from buyers: SeatGeek can't match the event. Fix these first.",
                       HIDDEN_COLOR, HIDDEN_TINT)
    if map_ran:
        top += _summary_row(m, "sections not on the seat map. Live, but buyers using the map may miss them.",
                            MAP_COLOR, MAP_TINT)
    else:
        top += _note_row("Sections: the seat map check didn't run today.", MAP_COLOR, MAP_TINT)
    top += _summary_row(len(bc), "barcodes. Hidden from buyers until the barcodes are fixed.",
                        BARCODE_COLOR, BARCODE_TINT)
    if ot:
        top += _summary_row(len(ot), "hidden for another reason.", OTHER_COLOR, OTHER_TINT)

    # 1. Event mapping.
    out = _banner(f"1. Event mapping ({len(ev)})", "Hidden from buyers: SeatGeek can't match the event name, "
                  "venue or date. Fix these first.", HIDDEN_COLOR)
    if ev:
        shown = ev[:MAX_ROWS_IN_EMAIL]
        out += (_intro("Fix the event name, venue or date in Automatiq. Once SeatGeek gets the change and "
                       "accepts it, the listing is live for buyers and drops off this email.") +
                "".join(_event_blocks(shown, mark_new, "Why it's hidden", HIDDEN_COLOR)) +
                _more(len(ev), len(shown)))
    else:
        out += _note_row("No event mapping problems today.", OK_COLOR, OK_TINT)

    # 2. Sections (visible listings whose section or row isn't on SeatGeek's seat map).
    out += _banner(f"2. Sections not on the seat map ({m if map_ran else 'not checked'})",
                   "Live on SeatGeek, but the section or row doesn't match SeatGeek's seat map.", MAP_COLOR)
    if m:
        shown = map_rows[:MAX_ROWS_IN_EMAIL]
        out += (_intro(f"Buyers browsing the map may not see {'these' if m != 1 else 'this one'}. Change the "
                       f"section or row in Automatiq to the name on SeatGeek's map. Each listing shows the "
                       f"closest names on the map.") +
                "".join(_event_blocks(shown, False, "Why it's flagged", MAP_COLOR)) +
                _more(m, len(shown)))
    elif map_ran:
        out += _note_row("No section problems today.", OK_COLOR, OK_TINT)
    if map_failed(map_stats):
        out += MAP_FAILED_HTML
    elif not map_ran:
        out += _intro("The seat map check didn't run, so section problems aren't listed today.")

    # 3. Barcodes, on their own.
    out += _banner(f"3. Barcodes ({len(bc)})", "Hidden from buyers until the barcodes are added or fixed.",
                   BARCODE_COLOR)
    if bc:
        shown = bc[:MAX_ROWS_IN_EMAIL]
        out += (_intro("These need barcodes added, or the venue rejected the barcodes. Each listing says which. "
                       "Once SeatGeek accepts the barcodes, the listing is live for buyers and drops off "
                       "this email.") +
                "".join(_event_blocks(shown, mark_new, "Why it's hidden", BARCODE_COLOR)) +
                _more(len(bc), len(shown)))
    else:
        out += _note_row("No barcode problems today.", OK_COLOR, OK_TINT)

    # 4. Anything else SeatGeek sends (rare), so nothing is dropped.
    if ot:
        shown = ot[:MAX_ROWS_IN_EMAIL]
        out += (_banner(f"4. Other hidden listings ({len(ot)})",
                        "Hidden from buyers for a reason that isn't one of the above.", OTHER_COLOR) +
                _intro("The reason comes from SeatGeek. Fix each one in Automatiq.") +
                "".join(_event_blocks(shown, mark_new, "Why it's hidden", OTHER_COLOR)) +
                _more(len(ot), len(shown)))

    map_part = f" and the seat maps for {mapped:,} events" if mapped else ""
    footer = f"Checked {total_listings:,} SeatGeek listings{map_part}."
    if track_new:
        footer += f" Listings hidden for less than {GRACE_MIN} minutes wait for the next email."
    body = (f'<html><body style="font-family:Arial,Helvetica,sans-serif;color:#222;max-width:700px">'
            f'{top}{out}<p style="font-size:11px;color:#999;margin-top:24px">{html.escape(footer)}</p>'
            f"</body></html>")

    bits = [count_label(len(ev), "event mapping", "event mapping"),
            count_label(m, "section", "sections") if map_ran else "sections not checked",
            count_label(len(bc), "barcode", "barcodes")]
    if ot:
        bits.append(f"{len(ot)} other")
    subject = "SeatGeek daily: " + ", ".join(bits)
    return subject, body


def build_email(new_rows, still_hidden, total_listings, daily=False, map_rows=None, track_new=True,
                map_stats=None):
    if daily:
        return _daily_email(new_rows, total_listings, map_rows or [], track_new, map_stats)
    map_rows = map_rows or []
    n, m = len(new_rows), len(map_rows)
    n_new = sum(1 for r in new_rows if r.get("new"))
    shown = new_rows[:MAX_ROWS_IN_EMAIL]
    mshown = map_rows[:MAX_ROWS_IN_EMAIL]
    blocks = _event_blocks(shown, daily and track_new, "Why it's hidden", HIDDEN_COLOR)

    more = ""
    if n > len(shown):
        more = f'<p style="color:#555">And {n - len(shown)} more in the attached CSV.</p>'
    still = ""
    if still_hidden and not daily:
        still = (f'<p style="color:#555">{still_hidden} listing{"s" if still_hidden != 1 else ""} from earlier '
                 f'alerts {"are" if still_hidden != 1 else "is"} still hidden. The attached CSV has every hidden listing.</p>')
    mapped = (map_stats or {}).get("mapped") or 0
    map_part = f" and the seat maps for {mapped:,} events" if mapped else ""
    if daily:
        if n:
            since = f" ({n_new} new since the last email)" if track_new else ""
            intro = (f"{n} listing{'s' if n != 1 else ''} {'are' if n != 1 else 'is'} on SeatGeek but hidden from "
                     f"buyers right now{since}. The reason comes from SeatGeek. "
                     f"Fix each one in Automatiq. Once SeatGeek gets the change and accepts it, the listing is "
                     f"live for buyers and drops off this email.")
        else:
            intro = "Nothing is hidden from buyers today."
        if track_new:
            footer = (f"Checked {total_listings:,} SeatGeek listings{map_part}. Listings hidden for less than "
                      f"{GRACE_MIN} minutes wait for the next email.")
        else:
            footer = f"Checked {total_listings:,} SeatGeek listings{map_part}."
    else:
        intro = (f"{n} listing{'s' if n != 1 else ''} {'are' if n != 1 else 'is'} on SeatGeek but hidden from buyers. "
                 f"The reason comes from SeatGeek. Fix each one in Automatiq. Once SeatGeek gets the change "
                 f"and accepts it, the listing is live for buyers.")
        footer = (f"Checked {total_listings:,} SeatGeek listings. "
                  f"Only listings hidden for {GRACE_MIN}+ minutes are sent, and each one is sent once.")

    main = f'<p style="font-size:15px;line-height:1.5">{html.escape(intro)}</p>{"".join(blocks)}{more}{still}'
    if daily and n:
        main = _banner(f"Hidden from buyers ({n})", "Not showing on SeatGeek at all. Fix these first.",
                       HIDDEN_COLOR) + main
    elif daily and m:
        main = _note_row("Nothing is hidden from buyers today.", OK_COLOR, OK_TINT)
    if m:
        # Two kinds of problem in one email: a summary up top, then a colored bar per section.
        if n:
            main = (_summary_row(n, "hidden from buyers. Not on SeatGeek at all, fix these first.",
                                 HIDDEN_COLOR, HIDDEN_TINT) +
                    _summary_row(m, "for sale, but not on the seat map. Buyers using the map may miss them.",
                                 MAP_COLOR, MAP_TINT) + main)
        mmore = (f'<p style="color:#555">And {m - len(mshown)} more in the attached CSV.</p>'
                 if m > len(mshown) else "")
        main += (_banner(f"Live, but not on the seat map ({m})",
                         "For sale on SeatGeek, but the section or row doesn't match SeatGeek's seat map.",
                         MAP_COLOR) +
                 '<p style="font-size:15px;line-height:1.5">' + html.escape(
                     f"Buyers browsing the map may not see {'these' if m != 1 else 'this one'}. Change the section "
                     f"or row in Automatiq to the name on SeatGeek's map. Each listing shows the closest names "
                     f"on the map.") + "</p>" +
                 "".join(_event_blocks(mshown, False, "Why it's flagged", MAP_COLOR)) + mmore)
    if map_failed(map_stats):
        main += MAP_FAILED_HTML
    body = (f'<html><body style="font-family:Arial,Helvetica,sans-serif;color:#222;max-width:700px">'
            f'{main}<p style="font-size:11px;color:#999;margin-top:24px">{html.escape(footer)}</p>'
            f"</body></html>")

    if daily:
        if n and m:
            subject = f"SeatGeek daily: {n} hidden, {m} not on the seat map"
        elif m:
            subject = f"SeatGeek daily: {m} listing{'s' if m != 1 else ''} not on the seat map"
        elif n == 1:
            l = new_rows[0]["listing"]
            subject = (f"SeatGeek daily: 1 listing not showing ({l.get('event') or 'unknown event'}, "
                       f"{fmt_date(l.get('event_date'))})")
        elif track_new:
            subject = f"SeatGeek daily: {n} listings not showing ({n_new} new)"
        else:
            subject = f"SeatGeek daily: {n} listings not showing"
        return subject, body
    if n == 1:
        l = new_rows[0]["listing"]
        subject = f"SeatGeek: 1 listing not showing ({l.get('event') or 'unknown event'}, {fmt_date(l.get('event_date'))})"
    else:
        events = {(r['listing'].get('event'), r['listing'].get('event_date')) for r in new_rows}
        subject = f"SeatGeek: {n} listings not showing across {len(events)} event{'s' if len(events) != 1 else ''}"
    return subject, body


def all_clear_email(total_listings, map_checked=False, map_stats=None):
    subject = f"SeatGeek daily: all {total_listings:,} listings showing"
    maps = " and match SeatGeek's seat maps" if map_checked else ""
    body = ('<html><body style="font-family:Arial,Helvetica,sans-serif;color:#222">'
            f"<p>All {total_listings:,} {html.escape(COMPANY)} listings on SeatGeek are visible to buyers{maps}. "
            "Nothing to fix today.</p>" + (MAP_FAILED_HTML if map_failed(map_stats) else "") +
            "</body></html>")
    return subject, body


def failure_email(err, count):
    subject = "SeatGeek listing alert can't reach SeatGeek"
    times = f"has failed {count} times in a row" if count > 1 else "failed today"
    once = (" You'll get this email once per outage." if count > 1
            else " It tries again with tomorrow's check.")
    body = ('<html><body style="font-family:Arial,Helvetica,sans-serif;color:#222">'
            f"<p>The SeatGeek listing check {times}, so it can't tell you about "
            f"hidden listings right now.</p><p>Last error: <code>{html.escape(str(err)[:500])}</code></p>"
            "<p>If this says 401 or 403, the SeatGeek seller token was changed or revoked and needs to be "
            f"replaced (the {TOKEN_SECRET} secret on GitHub, or on Railway if the worker runs it)."
            f"{once}</p></body></html>")
    return subject, body


# ── Main ─────────────────────────────────────────────────────────────────────

def run(send=False, now=None, getter=None, sender=None, state=None, persist=True, stateless=None,
        final_attempt=True):
    """One check. Returns a summary dict. `send=False` is a dry run.
    stateless (default SG_STATELESS): no state, no grace, the email goes every run;
    a failed pull sends the "can't reach SeatGeek" email only on the final attempt."""
    stateless = STATELESS if stateless is None else stateless
    now = now or datetime.now(timezone.utc)
    sender = sender or send_email
    today = now.astimezone(CENTRAL).date()
    fresh = {"hidden": {}, "fail_count": 0, "fail_alerted": False}
    st = state if state is not None else (load_state() if send and not stateless else fresh)
    if stateless:
        persist = False

    try:
        listings = fetch_all_listings(getter)
    except Exception as e:
        log(f"check failed: {e}")
        if send and stateless:
            if final_attempt:
                try:
                    sender(*failure_email(e, 1))
                except Exception as se:
                    log(f"could not send the failure email: {se}")
        elif send:
            st["fail_count"] = int(st.get("fail_count") or 0) + 1
            if st["fail_count"] >= FAIL_ALERT_AFTER and not st.get("fail_alerted"):
                try:
                    sender(*failure_email(e, st["fail_count"]))
                    st["fail_alerted"] = True
                except Exception as se:
                    log(f"could not send the failure email: {se}")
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
        log(f"pulled {len(listings)} vs {last_count} last time; keeping state this check", private=True)
    else:
        for lid in list(hidden):
            if lid not in current:  # fixed, sold, deleted or event passed
                del hidden[lid]

    grace = timedelta(0) if stateless else timedelta(minutes=GRACE_MIN)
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
    log(f"{len(listings)} listings, {len(current)} hidden (future events), "
        f"{len(rows_new)} new to alert, {still_hidden} already alerted", private=True)

    daily = ALERT_MODE != "instant"
    local = now.astimezone(CENTRAL)
    today_str = local.strftime("%Y-%m-%d")
    if daily:
        email_due = (not send) or stateless or (local.hour >= DIGEST_HOUR and st.get("last_digest") != today_str)
        to_email = [r for r in rows_all if r["aged"]] if email_due else []
        if email_due and send and not to_email and rows_all:
            email_due = False  # hidden listings still inside the grace window: never send an all-clear
        for r in to_email:
            r["new"] = (not stateless) and not hidden[r["id"]].get("alerted")
    else:
        email_due = bool(rows_new)
        to_email = rows_new
    summary["emailed_rows"] = 0

    if email_due:
        for r in to_email:
            if any(t in ("no_event_match", "unmatched") for t, _ in r["pairs"]):
                r["suggest"] = suggest(r["listing"])
        # Seat-map check: daily email only (it's one lookup per event).
        map_rows, map_stats = map_check(listings, today) if daily else ([], None)
        map_rows.sort(key=sort_key)
        summary["map_flagged"] = len(map_rows)
        summary["map_events_checked"] = (map_stats or {}).get("mapped", 0)
        if to_email or map_rows:
            subject, body = build_email(to_email, still_hidden, len(listings), daily=daily, map_rows=map_rows,
                                        track_new=not stateless, map_stats=map_stats)
        else:
            subject, body = all_clear_email(len(listings), map_checked=bool((map_stats or {}).get("mapped")),
                                            map_stats=map_stats)
        csv_rows = rows_all + map_rows
        csv_text = build_csv(csv_rows) if csv_rows else None
        if send:
            try:
                sender(subject, body, csv_text, f"seatgeek-listings-to-fix-{today}.csv")
                for r in to_email:
                    hidden[r["id"]]["alerted"] = now_iso
                if daily:
                    st["last_digest"] = today_str  # latch only after a successful send
                summary["sent"] = True
                summary["emailed_rows"] = len(to_email)
                log(f"emailed {len(to_email)} hidden + {len(map_rows)} off-map listing(s) to "
                    f"{', '.join(recipients())}", private=True)
            except Exception as e:
                log(f"email failed{'' if stateless else ', will retry next check'}: {e}")
                if stateless:
                    summary["ok"] = False  # nothing retries later: fail the run so it shows
                    summary["error"] = f"email failed: {e}"
        else:
            with open(PREVIEW_FILE, "w", encoding="utf-8") as f:
                f.write(f"<!-- Subject: {html.escape(subject)} -->\n{body}")
            if csv_text:
                with open(PREVIEW_FILE.replace(".html", ".csv"), "w", encoding="utf-8", newline="") as f:
                    f.write(csv_text)
            summary["emailed_rows"] = len(to_email)
            log(f"DRY RUN, nothing sent. Subject: {subject}", private=True)
            log(f"preview: {PREVIEW_FILE}", private=True)
        summary["subject"] = subject

    if send and persist:
        save_state(st)
    return summary


def main():
    send = os.environ.get("SEND") == "1"
    mock = os.environ.get("MOCK")
    getter = _mock_getter(mock) if mock else None
    if STATELESS:
        res = run(send=send, getter=getter, stateless=True, final_attempt=False)
        if not res.get("ok"):
            log(f"retrying once in {RETRY_WAIT_SEC // 60} minutes")
            time.sleep(RETRY_WAIT_SEC)
            res = run(send=send, getter=getter, stateless=True, final_attempt=True)
    else:
        res = run(send=send, getter=getter)
    log("done: " + ("email sent" if res.get("sent") else "no email sent") + ("" if res.get("ok") else " (FAILED)"))
    sys.exit(0 if res.get("ok") else 1)


if __name__ == "__main__":
    main()
