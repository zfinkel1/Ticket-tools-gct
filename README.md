# Ticket Tools (GCT)

Multi-site ticket watcher for Gold Coast Tickets. Runs on GitHub Actions — no server.
Every 15 minutes it checks configured sites for new events and emails you when any appear.

## Currently watching

Edit `sites.py` to add or remove. Current config:

- FrontGate Tickets (Webflow CMS) — festival ticketing, nationwide
- Metro Chicago (RHP CMS) — individual venue
- Rivers Casino Des Plaines (Playwright) — bot-protected venue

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

`seatgeek_listings.py` pulls Gold Coast's listings from SeatGeek's Seller API (`GET /listings`, read-only) and emails when SeatGeek is hiding a listing from buyers. SeatGeek gives the reason on each listing, most often `no_event_match` (the event name, venue or date didn't match a SeatGeek event). `worker.py` runs a check every hour.

- One email a day at 9am Central listing every hidden listing (new ones marked NEW), or an all-clear. A listing must stay hidden 30 minutes before it's included, so brand-new listings aren't flagged before SeatGeek matches them. Every email attaches a CSV of all hidden listings. `SG_ALERT_MODE=instant` emails new problems as they're found instead.
- If SeatGeek can't be reached 4 checks in a row, one "alert is down" email goes out.
- Railway env: `SG_LISTING_ALERTS_ENABLED=1`, `SEATGEEK_SELLER_TOKEN`, `SG_ALERT_EMAIL_TO` (comma-separated). Optional: `SEATGEEK_CLIENT_ID` (adds SeatGeek's name for the event to unmatched listings), `SG_DIGEST_HOUR`, `SG_GRACE_MIN`, `SG_CHECK_MIN`.
- Test locally: `py seatgeek_listings.py` is a dry run (writes `_sg-listing-alert-preview.html` + `.csv`, sends nothing, saves no state).
