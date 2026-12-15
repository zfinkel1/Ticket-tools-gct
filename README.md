# Ticket Tools (GCT)

Multi-site ticket watcher for Gold Coast Tickets. Runs on GitHub Actions — no server.
Every 15 minutes it checks configured sites for new events and emails you when any appear.

## Currently watching

Edit `sites.py` to add or remove. Current config:

- FrontGate Tickets (Webflow CMS) — festival ticketing, nationwide
- Metro Chicago (RHP CMS) — individual venue
- Rivers Casino Des Plaines (Scrapfly) — bot-protected venue
- TAO Nightclub Chicago
- Radius Chicago (RSS)

Ticketmaster venues were removed on 2026-12-15: their presales and onsales now
come in the day-before sales email (`venue_sales.py`, venues in `alert_venues.py`).
Tixr was removed the same day (too many alerts); its parser is still in `parsers/tixr.py` if it is ever wanted back.

## Add a new site

1. Open `sites.py`.
2. Add an entry:
   ```python
   {
       "name": "Your Venue",
       "parser": "rhp",   # or "frontgate" / "playwright"
       "url": "https://yourvenue.com/events",
   },
   ```
3. Commit and push. The next run picks it up automatically (first run on a new site
   baselines silently — you won't get spammed with 200 "new" events).

## Parser types

| Parser | Use when | Speed |
|---|---|---|
| `frontgate` | FrontGate Tickets | fast |
| `rhp` | Rockhouse Partners CMS (Metro Chicago, many indie venues) | fast |
| `playwright` | Bot-protected sites (casinos, big arenas) | slow |

For `playwright` entries, you can optionally tighten matching with extra config:

```python
{
  "name": "...", "parser": "playwright", "url": "...",
  "event_selector": "a.event-card",          # CSS selector for event blocks
  "name_selector":  "h3",                     # inside each block
  "date_selector":  ".date",                  # inside each block
  "wait_for":       "a.event-card",           # wait for selector before parsing
}
```

If omitted, Playwright falls back to "any anchor whose href contains `/event/` or `/show/`"
which works for most venue sites.

## Setup

Repo secrets (Settings → Secrets and variables → Actions):

- `SENDGRID_API_KEY`
- `ALERT_EMAIL`
- `FROM_EMAIL`

## Local testing

```bash
pip install playwright
playwright install chromium
export SENDGRID_API_KEY=... ALERT_EMAIL=... FROM_EMAIL=...
python watcher.py
```

## State

Each site has its own `state/{slug}.json` file that tracks known events.
Committed back to the repo on change → free audit log of when each event first appeared.

## SeatGeek hidden-listing alert

`seatgeek_listings.py` pulls Gold Coast's listings from SeatGeek's Seller API (`GET /listings`, read-only) and emails when SeatGeek is hiding a listing from buyers. SeatGeek gives the reason on each listing, most often `no_event_match` (the event name, venue or date didn't match a SeatGeek event).

**How it runs now: GitHub Actions, not Railway.** `.github/workflows/seatgeek-daily.yml` sends one email every morning at about 9am Central (stateless: everything wrong right now, no NEW marks, nothing saved or committed). The "Run workflow" button on the Actions tab sends one immediately. Repo secrets it needs: `SEATGEEK_SELLER_TOKEN`, `SG_ALERT_EMAIL_TO` (comma-separated), `SEATGEEK_CLIENT_ID`, plus the existing `SENDGRID_API_KEY` and `FROM_EMAIL`. This repo is public, so the job logs nothing about listings, counts or addresses.

- Seat-map check (needs `SEATGEEK_CLIENT_ID`, a free SeatGeek Platform client id from seatgeek.com/account/develop): visible listings whose section or row doesn't match SeatGeek's seat map for the event get their own heading in the email, with the closest names on the map. Matching is loose on purpose (ORCH-L, MNFL4L, C243, WL18, 305 vs 305-club, BMO HARRIS CLUB vs harris-club all count as on the map), so only names that match nothing are flagged (e.g. "FLOOR 3" when the map's floor sections are named "GA Floor Kiss" and so on).
- Every email attaches a CSV of everything in it.
- If SeatGeek can't be reached, it retries once after 5 minutes, then sends a "can't reach SeatGeek" email and the run fails (GitHub also emails the repo owner).
- The older Railway path still works: `worker.py` runs a check every hour with state (30-minute grace, NEW marks, failure email after 4 misses in a row). Railway env: `SG_LISTING_ALERTS_ENABLED=1`, `SEATGEEK_SELLER_TOKEN`, `SG_ALERT_EMAIL_TO`; optional `SEATGEEK_CLIENT_ID`, `SG_DIGEST_HOUR`, `SG_GRACE_MIN`, `SG_CHECK_MIN`. Don't run both, or the email comes twice.
- Test locally: `py seatgeek_listings.py` is a dry run (writes `_sg-listing-alert-preview.html` + `.csv`, sends nothing, saves no state).
