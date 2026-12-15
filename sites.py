"""
Sites to watch. Each entry specifies a parser type and whatever config
that parser needs. Add or remove entries freely — no other code changes.

Parser types:
  - frontgate  : FrontGate Tickets (Webflow CMS)
  - rhp        : Rockhouse Partners venue CMS (Metro Chicago, many indie venues)
  - playwright : Headless browser for bot-protected sites (Rivers Casino, etc.)
"""

SITES = [
    {
        "name": "FrontGate Tickets",
        "parser": "frontgate",
        "url": "https://www.frontgatetickets.com/events",
    },
    {
        "name": "Metro Chicago",
        "parser": "rhp",
        "url": "https://metrochicago.com/events",
    },
    {
        "name": "Rivers Casino Des Plaines",
        "parser": "rivers",
        "url": "https://www.riverscasino.com/desplaines/entertainment/event-center",
        # Cloudflare anti-bot — routed through ScraperAPI (10 credits/call
        # premium+render). Hourly cadence keeps the budget at ~7,200/mo
        # vs. ~28,800 at the default 15-min interval.
        "min_interval_hours": 1,
    },
    {
        "name": "Tixr — Chicago",
        "parser": "tixr",
        "city": "chicago",
        "state": "IL",   # Tixr's city=chicago is fuzzy and pulls some non-IL venues
        "page_size": 50,
        # ScraperAPI Hobby plan: 100k credits/month. Tixr uses premium=true
        # (10 credits/call). At 1h interval = 24 calls/day × 10 = 7,200/month.
        # Catches flash announcements in <1h instead of up to 6h.
        "min_interval_hours": 1,
    },
    {
        "name": "TAO Nightclub Chicago",
        "parser": "taogroup",
        "venue_id": 131,
        # TAO drops add-ons close to event time, so it gets a faster 15-min
        # cadence while everything else defaults to hourly. priority=fast keeps
        # it on the frequent cron so the 15-min throttle can actually fire.
        "priority": "fast",
        "min_interval_hours": 0.25,
    },
    {
        # Radius runs on Carbonhouse CMS and exposes a clean events RSS feed.
        # That picks up new shows faster than the Ticketmaster mirror and
        # doesn't depend on the TM venue records staying in sync.
        "name": "Radius Chicago",
        "parser": "carbonhouse",
        "url": "https://www.radius-chicago.com/events/rss",
    },
]
