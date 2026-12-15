"""
Venues for the day-before sales email (venue_sales.py). Add or remove freely.

Each entry: the name shown in the email + one or more Ticketmaster venue IDs
(some venues have a second TM record for the same room). Find IDs with:
  py venue_sales.py --find "venue name"

Picked 2026-12-15. "onsale only" = Ticketmaster lists only the public onsale
time for that venue, so its presales can't show up in the email.
"""

VENUES = [
    # Arenas, stadiums, amphitheaters
    {"name": "United Center", "venue_ids": ["KovZpa2M7e"]},
    {"name": "Allstate Arena", "venue_ids": ["KovZpa2MCe"]},
    {"name": "Soldier Field", "venue_ids": ["KovZpZAF6tIA"]},
    {"name": "Wintrust Arena", "venue_ids": ["KovZ917A2S0"]},
    {"name": "NOW Arena", "venue_ids": ["KovZpZAan6JA"]},
    {"name": "Credit Union 1 Arena", "venue_ids": ["KovZpa2Bpe"]},
    {"name": "Credit Union 1 Amphitheatre", "venue_ids": ["KovZpZAEktFA"]},
    {"name": "Huntington Bank Pavilion", "venue_ids": ["KovZpZAEA7IA", "KovZ917AtdC"]},
    {"name": "Wrigley Field", "venue_ids": ["KovZpZAFlktA"]},  # onsale only
    {"name": "Welsh-Ryan Arena", "venue_ids": ["KovZpaozFe"]},  # onsale only
    # Theaters and halls
    {"name": "The Chicago Theatre", "venue_ids": ["KovZpZA6AJ6A"]},
    {"name": "The Auditorium", "venue_ids": ["KovZpa2H7e"]},
    {"name": "Aragon Ballroom", "venue_ids": ["KovZpZAFdJnA"]},
    {"name": "Salt Shed Indoors", "venue_ids": ["KovZ917AI5F"]},
    {"name": "Salt Shed Outdoors", "venue_ids": ["KovZ917Amf0"]},
    {"name": "Rosemont Theatre", "venue_ids": ["KovZpa2BOe"]},
    {"name": "Arie Crown Theater", "venue_ids": ["KovZpZAJ61JA"]},
    {"name": "Riviera Theatre", "venue_ids": ["KovZpZAan6kA", "rZ7HnEZ17uMF4"]},  # onsale only
    {"name": "The Vic", "venue_ids": ["KovZpZA17AEA"]},  # onsale only
    # NW Indiana
    {"name": "Hard Rock Live Northern Indiana", "venue_ids": ["KovZ917AJlp"]},
    {"name": "The Venue at Horseshoe Hammond", "venue_ids": ["KovZpZAEAlvA", "rZ7HnEZ17qs_f"]},
]
