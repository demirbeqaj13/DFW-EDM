#!/usr/bin/env python3
"""
Weekly automated updater for edmdfw.com.

Calls the Claude API (web search + web fetch tools) to research current
DFW EDM / house / bass / techno events across all tracked venues, then
regenerates events.js in the exact format the site expects.

Requires:
  pip install anthropic
  env var ANTHROPIC_API_KEY

Run manually to test:
  ANTHROPIC_API_KEY=sk-ant-... python3 update_events.py
"""

import base64
import hashlib
import html
import json
import os
import re
import sys
import unicodedata
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from urllib.parse import unquote, urljoin, urlparse

import anthropic

MODEL = "claude-sonnet-5"
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
OUTPUT_PATH = os.path.join(SCRIPT_DIR, "events.js")
# Raw JSON snapshot of the last successful run, committed to the repo alongside
# events.js. Read back in on the next run so a transient research miss (a venue
# page that failed to load, an event the model ran out of budget to re-verify)
# doesn't silently delete real, still-upcoming events or downgrade a real event
# image back to null/fallback. See merge_with_previous() below.
EVENTS_DATA_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "events_data.json")
MAX_TOKENS_PER_TURN = 16000

VENUES = {
    "silo": {"name": "SILO Dallas", "address": "1340 Manufacturing St, Dallas, TX", "site": "https://silodallas.com/events"},
    "itlldo": {"name": "It'll Do Club", "address": "4322 Elm St, Dallas, TX", "site": "https://www.itlldoclub.com/"},
    "ctrlroom": {"name": "CTRL Room Dallas", "address": "2511 Swiss Ave, Dallas, TX", "site": "https://www.ctrlroomdallas.com/events"},
    "ductwork": {"name": "Ductwork at SILO", "address": "1340 Manufacturing St, Dallas, TX", "site": "https://linktr.ee/ductworkdallas"},
    "bombfactory": {"name": "The Bomb Factory", "address": "2713 Canton St, Dallas, TX", "site": "https://www.thebombfactory.com/events"},
    "studiofactory": {"name": "The Studio at The Bomb Factory", "address": "2727 Canton St, Dallas, TX", "site": "https://www.thebombfactory.com/events"},
    "greenelephant": {"name": "Green Elephant", "address": "5627 Dyer St, Dallas, TX", "site": "https://www.greenelephantdallas.com/blank"},
    "sounders": {"name": "Sounders", "address": "1211 E Levee St, Dallas, TX", "site": "https://soundersdallas.com/pages/events-tickets"},
    "deepellumartco": {"name": "Deep Ellum Art Co", "address": "3200 Commerce St, Dallas, TX", "site": "https://www.deepellumart.co/shows"},
    "toyotamusic": {"name": "Toyota Music Factory / The Pavilion", "address": "316 W Las Colinas Blvd, Irving, TX", "site": "https://www.toyotamusicfactory.com/upcoming-events"},
    "dosequis": {"name": "Dos Equis Pavilion", "address": "3839 S Fitzhugh Ave, Dallas, TX", "site": "https://www.dosequispavilion.com/events"},
    "dickies": {"name": "Dickies Arena", "address": "1911 Montgomery St, Fort Worth, TX", "site": "https://dickiesarena.com/events"},
    "fairpark": {"name": "Fair Park Dallas (Festival)", "address": "1300 Robert B Cullum Blvd, Dallas, TX", "site": "https://lightsallnight.com/"},
    # Ubbi Dubbi (each April; 2026 was Apr 24-25 at Panther Island Pavilion).
    "pantherisland": {"name": "Panther Island Pavilion (Festival)", "address": "395 Purcey St, Fort Worth, TX", "site": "https://ubbidubbifestival.com/"},
    "coba": {"name": "Coba (After Hours)", "address": "2800 Canton St, Dallas, TX", "site": "https://www.cobadallas.com/"},
    "villagebeach": {"name": "The Village Beach Club", "address": "5670 Village Glen Dr, Dallas, TX 75206", "site": "https://villagebeachclub.com/event-calendar/"},
    "shyboy": {"name": "Shyboy Hi-Fi", "address": "1313 Main St, Dallas, TX 75202", "site": "https://shyboyhifi.com/"},
    "clubdedior": {"name": "Club De Dior", "address": "3650 N Buckner Blvd, Dallas, TX", "site": "https://www.instagram.com/portalafterhours/"},
    # Mixed-genre hall (country, rock, Americana) that also hosts bass / EDM
    # events, e.g. Pressure Fest (sd Presents), Dec 5 2026.
    "longhorn": {"name": "Longhorn Ballroom", "address": "216 Corinth St, Dallas, TX", "site": "https://www.longhornballroom.com/"},
    "rubyroom": {"name": "Ruby Room", "address": "2625 Floyd St, Dallas, TX", "site": "https://www.instagram.com/sunset_sessionsdtx/"},
    # Akai: Japanese-themed nightclub downtown. Mostly hip hop / Top 40 nights,
    # plus promoter-run house / techno / bass nights (Louder House, Subshift,
    # Goom Gum...) listed on RA and JamBase. It has no events page of its own,
    # so "site" is its JamBase venue page ("site_is_listing": never take the
    # venue logo from it -- that would be JamBase's own graphic).
    "akai": {"name": "Akai", "address": "1740 Crockett St, Dallas, TX 75201", "site": "https://www.jambase.com/venue/akai", "site_is_listing": True},
}

# Large, mixed-genre venues where a major touring EDM act can easily get lost
# among dozens of non-electronic bookings, or where the calendar page paginates
# by month and doesn't surface far-out shows on the first fetch. These get an
# extra, mandatory cross-check search rather than relying on a single page fetch.
# Deep Ellum Art Co is a mid-size hall in the same spot: bands, comedy and
# theater most nights, but it regularly books electronic acts (Seth David,
# Chozen, The Floozies, Kučka) that its own page alone kept missing.
HIGH_RISK_MIXED_GENRE_VENUES = ["dickies", "dosequis", "toyotamusic", "bombfactory", "studiofactory",
                                "deepellumartco", "longhorn"]

# Venues that book a heavy mix of non-electronic acts (hip hop, country,
# reality-TV-personality "DJ" sets, etc.) alongside real electronic artists.
# These need extra scrutiny in the OTHER direction from HIGH_RISK_MIXED_GENRE_VENUES:
# don't just include every billed "DJ" -- verify the act is a genuine
# electronic/dance music artist before adding them.
# Akai is the same: mostly hip hop / Top 40 club nights (Akai Thursdays,
# Akai Sundays, Red Wednesdays), with the odd promoter-run house night.
SELECTIVE_GENRE_VENUES = ["villagebeach", "akai"]

# Some venues' primary website is a slow-moving marketing page that lags behind
# where they actually announce new bookings. It'll Do Club's own homepage confirmed
# this: a Linktree page (which is literally the "TICKETS" link on their homepage)
# had a "Chromeo (DJ set)" show under an "ANNOUNCED THIS WEEK!" section, and a
# TwoFaced show, neither of which had made it onto the homepage's own agenda list
# yet. For venues listed here, ALWAYS fetch this secondary URL in addition to the
# main site -- treat anything under a "this week" / "just announced" / similarly
# freshness-flagged section as high-priority, since it represents bookings the
# venue's main page hasn't caught up to displaying yet.
VENUE_SECONDARY_SOURCES = {
    "itlldo": "https://linktr.ee/itlldoclub",
    # Sounders posts each night as a news post; H.A.M. Promotions (its
    # promoter) and ma.to list them too.
    "sounders": "https://soundersdallas.com/blogs/news + https://www.hampromos.com/blogs/news + https://ma.to/venue/soundersdallas",
    # Deep Ellum Art Co's electronic bookings (often via sd Presents) show up on
    # these listings before / when its own shows page doesn't.
    "deepellumartco": "https://www.songkick.com/venues/3651684-deep-ellum-art-company + https://www.songkick.com/venues/4609755-deep-ellum-art-co + https://www.jambase.com/venue/deep-ellum-art-company",
    # Longhorn Ballroom sells on AXS; its AXS venue page lists every show.
    "longhorn": "https://www.axs.com/venues/130950",
    # CTRL Room sells on Speakeasy; its Speakeasy page lists nights (incl. its
    # recurring series like "All Girls All House") its own site can miss.
    "ctrlroom": "https://speakeasygo.com/CTRL-Room-Dallas",
    # Portal After Hours (Club De Dior) sells through PNPresents / posh.vip and lists on RA.
    "clubdedior": "https://www.instagram.com/portalafterhours/ + posh.vip and ra.co listings for \"Portal After Hours\"",
    # Akai's electronic nights are booked by outside promoters and show up on
    # RA (e.g. ra.co/events/2332245, Louder House presents Yamagucci).
    "akai": "ra.co listings for \"Akai\" Dallas (e.g. Louder House nights) + https://app.discotech.me (Akai) + posh.vip / dice.fm / Eventbrite listings for \"Akai Dallas\"",
}

# Venues whose calendar is built around themed nights / series rather than
# named headliners. Research must list those nights even with no DJ named.
EVENT_CENTERED_VENUES = ["sounders"]

# The site owner's promoter discount codes, shown on every ticketed (not
# free) show at that venue, next to its Tickets button.
PROMO_CODES = {"ctrlroom": "DFWX"}

# Venues with no meaningful resale market: their shows only ever get the
# direct link (no SeatGeek / StubHub), and the StubHub pass skips them.
NO_RESALE_VENUES = ["sounders"]

VENUE_FALLBACK_IMAGES = {
    # Club De Dior's only listings are Portal After Hours; use Portal's logo.
    "clubdedior": "img/portal-after-hours.jpg",
    # Ruby Room's listings are Sunset Sessions; use its logo.
    "rubyroom": "img/sunset-sessions.jpg",
    "silo": "https://silodallas.com/og-image.png",
    "ductwork": "https://cdn.vor.us/images/white-label/disco-donnie/2025/silo.png",
    "itlldo": "https://static1.squarespace.com/static/687877d212aabf1aafc5c893/t/687883bae925b43e83551a43/1752728506887/_ITLLDOCLUB.png?format=1500w",
    "greenelephant": "https://static.wixstatic.com/media/608a53_4a8795eff0ef4c958d80635f6a0fd54a~mv2.jpg/v1/fit/w_480,h_641,q_90,enc_avif,quality_auto/608a53_4a8795eff0ef4c958d80635f6a0fd54a~mv2.jpg",
    # CTRL Room's own plain venue logo -- deliberately not any specific event's DJ
    # flyer. Used for the recurring "Haus Sundays" card and any other CTRL Room
    # event missing its own image, since a specific artist's flyer would go stale
    # or look misleading once reused for a different week/act.
    "ctrlroom": "https://cdn.prod.website-files.com/69c17a74a763699ce65b1b8d/69c24f01971e47d2420adc69_CTRL-OpenGraph.png",
    # Coba's own pyramid graphic -- used for the recurring Ritual Fridays /
    # Voltage Saturdays cards and any other Coba event missing its own flyer.
    "coba": "https://static.wixstatic.com/media/37092d_88fc91f3ddb7491d96f5dfa270236b20~mv2.jpg/v1/fit/w_2500,h_1330,al_c/37092d_88fc91f3ddb7491d96f5dfa270236b20~mv2.jpg",
}

# Weekly after-hours series the site always shows as ONE fixed recurring
# card each. Research runs and the carry-forward in merge_with_previous()
# tend to re-add them as separate / reworded cards, so combine_fixed_weekly()
# drops any undated entries for a series and emits exactly its card instead.
# Coba runs two weekly nights (Ritual Fridays, Voltage Saturdays) shown as
# one combined card.
COBA_RECURRING_EVENT = {
    "artist": "Ritual Fridays / Voltage Saturdays",
    "venue": "coba",
    "date": None,
    "time": "2:00 AM - 5:00 AM",
    "genre": "House / Techno",
    "direct": "https://www.cobadallas.com/buytickets",
    "image": None,  # filled from VENUE_FALLBACK_IMAGES["coba"]
    "recurring": "Every Friday & Saturday",
}
COBA_RECURRING_NAMES = ("ritual", "voltage")

# Portal After Hours: house / techno after-hours at Club De Dior, Friday and
# Saturday nights 1:30-5 AM (most promoter posts; one Dallas Observer
# listing also says Thursdays).
PORTAL_RECURRING_EVENT = {
    "artist": "Portal After Hours",
    "venue": "clubdedior",
    "date": None,
    "time": "1:30 AM - 5:00 AM",
    "genre": "House / Techno",
    "direct": "https://www.instagram.com/portalafterhours/",
    # Portal's logo (its Instagram profile picture), saved in the repo as a
    # square: Instagram's own image links expire after a few days.
    "image": "img/portal-after-hours.jpg",
    "recurring": "Every Friday & Saturday",
}

# CTRL Room's weekly Sunday house night, shown with CTRL's "C" logo
# (squared and centered on the C, stored in the repo).
HAUS_SUNDAYS_EVENT = {
    "artist": "Haus Sundays",
    "venue": "ctrlroom",
    "date": None,
    "time": "10:00 PM",
    "genre": "House",
    "direct": "https://www.ctrlroomdallas.com/events",
    "image": "img/ctrl-room.png",
    "recurring": "Weekly on Sundays",
}

# Sunset Sessions (Next Level): Sunday house party on the Ruby Room rooftop
# at Green Light Social in Deep Ellum, 4 PM - 2 AM.
SUNSET_SESSIONS_EVENT = {
    "artist": "Sunset Sessions",
    "venue": "rubyroom",
    "date": None,
    "time": "4:00 PM - 2:00 AM",
    "genre": "House",
    "direct": "https://www.instagram.com/sunset_sessionsdtx/",
    # Its Instagram logo, saved in the repo as a square.
    "image": "img/sunset-sessions.jpg",
    "recurring": "Every Sunday",
}

FIXED_WEEKLY_SERIES = [
    (HAUS_SUNDAYS_EVENT, ("haus sundays",)),
    (COBA_RECURRING_EVENT, COBA_RECURRING_NAMES),
    (PORTAL_RECURRING_EVENT, ("portal",)),
    (SUNSET_SESSIONS_EVENT, ("sunset sessions",)),
]

# Card images must be real: the event's own promotional flyer, or failing that
# the venue's own logo/brand graphic. Never a made-up or generic placeholder.
# fill_event_images() pulls each event's flyer straight from its ticket page
# (og:image) -- SILO / Ductwork (SeeTickets) and It'll Do (Eventbrite) publish
# one for virtually every show -- and only uses the venue logo when the ticket
# page genuinely has none. Venues missing from VENUE_FALLBACK_IMAGES get their
# logo from their own website's og:image (see venue_logo_images()).
OG_FETCH_TIMEOUT = 20
OG_FETCH_WORKERS = 8

# Card thumbnails are a fixed 4:5 box the flyer fills, so flyers of other
# shapes get cropped. detect_focus() has Claude find where the act's name is
# printed on each flyer (once per flyer), finds faces (OpenCV), and stores
# an object-position ("x% y%") that keeps the name in view -- and the face too
# where both fit. The image itself is never modified -- only which part of it
# the card shows.
THUMB_ASPECT = 96 / 120          # .thumb in index.html (width / height)
DEFAULT_FOCUS = (0.5, 0.25)      # the CSS default object-position, 50% 25%
FOCUS_VERSION = "name-v1"        # bump to re-frame every flyer
NAME_BOX_MAX_SIDE = 768          # flyer size sent to Claude (~600 image tokens)
NAME_BOX_WORKERS = 4
FACE_IMAGE_MAX_BYTES = 15_000_000
FACE_DETECT_MAX_SIDE = 900

# StubHub resale inventory realistically only exists for shows happening soon --
# searching for it on events 3+ months out mostly wastes budget on dead ends. This
# caps the dedicated StubHub lookup pass (see run_stubhub_lookup()) to events within
# this many days, which keeps it well inside a single run's search budget while still
# catching the vast majority of events that actually have real listings.
STUBHUB_LOOKUP_WINDOW_DAYS = 30

# The only genre labels the site shows. Every event is filed under exactly
# one of these (see main_genre()), so visitors get a short, consistent genre
# filter instead of dozens of one-off subgenre strings.
MAIN_GENRES = [
    "House", "Techno", "Trance", "Drum & Bass", "Dubstep", "Bass",
    "UK Bass / Garage", "Downtempo", "Hard Dance", "Trap",
]

# (pattern, main genre), checked in order against each part of a raw label
# like "Melodic Dubstep/Future Bass". The first part that matches decides, so
# the act's leading genre wins; parts that are just "Electronic", "EDM",
# "Dance", "DJ Set" etc. match nothing and are skipped.
_GENRE_RULES = [
    (r"hard ?style|hard ?dance|hardcore|gabber|frenchcore|uptempo", "Hard Dance"),
    (r"drum ?(&|and|n'?) ?bass|\bdnb\b|\bd&b\b|jungle|liquid", "Drum & Bass"),
    (r"uk ?garage|\bukg\b|garage|2-?step|uk ?bass|grime|bassline", "UK Bass / Garage"),
    (r"trance", "Trance"),
    (r"dubstep|riddim|brostep|tearout", "Dubstep"),
    (r"downtempo|chill|lo-?fi|ambient|trip ?hop", "Downtempo"),
    (r"techno", "Techno"),
    (r"house|disco|funk|big ?room|electro(?!nic|-? ?pop)|eurodance|guarachero|latin", "House"),
    (r"trap|phonk", "Trap"),
    (r"bass|moombah|future|wave|midtempo|glitch", "Bass"),
]


# Genre calls made by hand that always win over research, matched as a
# lowercase substring of the artist name. Add an entry when the site owner
# corrects an act's genre so later runs can't flip it back.
GENRE_OVERRIDES = {
    "whethan": "Bass",
    # Reviewed when Trap was added (Oct 2026): trap-first acts, plus two
    # acts research had filed under Bass.
    "rl grime": "Trap",
    "flosstradamus": "Trap",
    "valentino khan": "Trap",
    "barnacle boi": "Trap",
    "hex cougar": "Trap",
    "josh baker": "House",
    "level up - the ritual": "Dubstep",
    # Full review (Oct 2026), judged on each act's current sound.
    "ayybo": "House",            # bass house
    "riordan": "UK Bass / Garage",
    "omnom": "House",            # bass house
    "awen": "House",             # afro / melodic house
    "maddix": "Techno",          # hard techno
    "crankdat": "Dubstep",
    "layz": "Dubstep",
    "riot w/": "Dubstep",        # RIOT w/ SPAG, HEKLER
    # Two genres when an act really plays both (main one first).
    "wooli": ("Dubstep", "Bass"),
}


def specific_genre(raw):
    """The main genre a label names, or None for vague labels such as
    "Electronic", "EDM", "Dance / DJ Set" or "Electropop"."""
    for part in re.split(r"[/,|()]", (raw or "").lower()):
        for pattern, genre in _GENRE_RULES:
            if re.search(pattern, part):
                return genre
    return None


def main_genre(raw):
    """Map any genre label to one of MAIN_GENRES (House if it's vague)."""
    return specific_genre(raw) or "House"


# A show has one genre, or two when its act genuinely plays both ("Wooli":
# Dubstep and Bass). Stored as "genre" (main) and optional "genre2".
MAX_GENRES = 2
GENRE_REVIEW_BATCH = 40


def main_genres(raw):
    """Up to MAX_GENRES distinct main genres a label names, in order
    ("Melodic Dubstep / Future Bass" -> Dubstep, Bass); House if vague."""
    if (raw or "").strip() in MAIN_GENRES:
        return [raw.strip()]
    out = []
    # Not "&": it's inside genre names ("Drum & Bass").
    for part in re.split(r"[/,|()+]", raw or ""):
        g = specific_genre(part)
        if g and g not in out:
            out.append(g)
    return out[:MAX_GENRES] or ["House"]


def set_genres(e, genres):
    genres = [g for g in dict.fromkeys(genres) if g in MAIN_GENRES][:MAX_GENRES] or ["House"]
    e["genre"] = genres[0]
    if len(genres) > 1:
        e["genre2"] = genres[1]
    else:
        e.pop("genre2", None)


def genre_label(e):
    """The show's genres as one label ("Dubstep / Bass") for re-mapping."""
    return " / ".join(g for g in (e.get("genre"), e.get("genre2")) if g)


def override_genre(artist):
    """The hand-set genres for an act, as a list, or None."""
    name = (artist or "").lower()
    g = next((g for key, g in GENRE_OVERRIDES.items() if key in name), None)
    return [g] if isinstance(g, str) else list(g) if g else None


# Cost controls. Shows that were searched and had no StubHub listing / no
# findable flyer aren't searched again for this many days (tracked per event
# as stubhub_checked / image_checked in events_data.json), instead of being
# re-searched on every 3-day run.
STUBHUB_RECHECK_DAYS = 7
IMAGE_LOOKUP_RECHECK_DAYS = 7

# Thinking depth per pass. Research needs judgment (which acts count as
# electronic, finding every venue's shows); the two lookup passes are simple
# "find this link" jobs.
RESEARCH_EFFORT = "medium"
LOOKUP_EFFORT = "low"

# Per-token prices for MODEL (USD per million tokens), only used to print an
# estimated cost per run. Web searches are billed per search on top of this.
PRICE_INPUT_PER_MTOK = 2.00
PRICE_CACHE_WRITE_PER_MTOK = 2.50   # 1.25x input (5-minute cache)
PRICE_CACHE_READ_PER_MTOK = 0.20    # 0.1x input
PRICE_OUTPUT_PER_MTOK = 10.00

# Running token / tool totals per pass, printed at the end of each run.
USAGE = {}


def tracked_create(pass_name, client, **kwargs):
    """Create a message and add the response's usage to USAGE[pass_name]."""
    response = client.messages.create(**kwargs)
    u = response.usage
    totals = USAGE.setdefault(pass_name, {
        "requests": 0, "input": 0, "cache_write": 0, "cache_read": 0, "output": 0,
        "web_searches": 0, "web_fetches": 0,
    })
    totals["requests"] += 1
    totals["input"] += getattr(u, "input_tokens", 0) or 0
    totals["cache_write"] += getattr(u, "cache_creation_input_tokens", 0) or 0
    totals["cache_read"] += getattr(u, "cache_read_input_tokens", 0) or 0
    totals["output"] += getattr(u, "output_tokens", 0) or 0
    tools = getattr(u, "server_tool_use", None)
    if tools:
        totals["web_searches"] += getattr(tools, "web_search_requests", 0) or 0
        totals["web_fetches"] += getattr(tools, "web_fetch_requests", 0) or 0
    return response


def print_usage_summary():
    grand = 0.0
    print("API usage this run (estimated token cost; web searches billed separately per search):")
    for name, t in USAGE.items():
        cost = (
            t["input"] * PRICE_INPUT_PER_MTOK
            + t["cache_write"] * PRICE_CACHE_WRITE_PER_MTOK
            + t["cache_read"] * PRICE_CACHE_READ_PER_MTOK
            + t["output"] * PRICE_OUTPUT_PER_MTOK
        ) / 1_000_000
        grand += cost
        print(
            f"  {name}: {t['requests']} request(s), input {t['input']:,}, cache write {t['cache_write']:,}, "
            f"cache read {t['cache_read']:,}, output {t['output']:,} tokens, "
            f"{t['web_searches']} web search(es), {t['web_fetches']} web fetch(es) -> ~${cost:.2f}"
        )
    print(f"  total: ~${grand:.2f} in tokens")


def checked_recently(e, field, days, today_str):
    last = e.get(field)
    if not last:
        return False
    return last >= (date.fromisoformat(today_str) - timedelta(days=days)).isoformat()


SYSTEM_PROMPT = f"""You maintain the event data for edmdfw.com, a site tracking electronic/house/bass/techno
shows across Dallas-Fort Worth. Your job each run is to produce a fresh, accurate events list.

VENUES TO CHECK (use each venue's ticketing/events page as the source of truth):
{json.dumps({k: v for k, v in VENUES.items() if not v.get("closed")}, indent=2)}

TASK:
1. For each venue above, visit its events/ticketing page and list EVERY act on the calendar for the
   next ~5 months from today (festival venues -- names ending in "(Festival)" -- are the exception:
   list each festival day as soon as its dates are announced, however far out, one event per day
   named like "Ubbi Dubbi 2027 (Day 1)", even before the lineup is out) -- do not pre-filter by reading the venue's own genre tag or category
   label. Venues like The Bomb Factory / The Studio at The Bomb Factory book a mix of genres on the
   same calendar, so genre must be judged per-artist, not per-venue.
1a. PAGINATION -- many venue calendars (SILO Dallas via do214, and similar list-style pages) only show
   ~20-25 events on the first page and require clicking "Next Page" / a page=2 link to see events
   further out. A single fetch of page 1 is NOT enough -- you MUST keep following "next page" /
   pagination links (page=2, page=3, etc.) until you either reach a page with no further "Next Page"
   link, or you've gone past the ~5 month lookahead window. This is a known, previously-confirmed
   failure mode: an entire second page of SILO Dallas events (12+ shows including major headliners
   like Adriatique, ZHU, San Holo, Eric Prydz) was missed in a prior run because only page 1 was
   fetched. Treat "the calendar looked short" as a signal to check for pagination, not a signal that
   the venue has nothing more booked.
2. For each act you don't immediately recognize, treat the name as a lead, not a dead end: if it's
   ambiguous whether the act is electronic/dance music, do a quick web search on the artist name
   (e.g. "<artist> genre" or "<artist> dubstep OR house OR techno OR EDM") before deciding. Only skip
   an act once you've confirmed it is not electronic/dance (e.g. confirmed rock band, comedian,
   sports event).
3. Include an act if it fits ANY of these electronic/dance subgenres, including hybrid/crossover acts
   that blend electronic production with other genres: house, tech house, deep house, techno, trance,
   dubstep, riddim, bass, trap, future bass, drum and bass/jungle, hardstyle, electropop, EDM-pop
   crossover, hyperpop-adjacent electronic acts, and DJ sets generally. When in doubt because an act
   straddles electronic and another genre (e.g. an "electropop" or "pop-EDM" artist), err on the side
   of including them with an accurate genre label rather than skipping them.
3a. GENRE LABEL -- "genre" must be exactly ONE of: {", ".join(MAIN_GENRES)}. Judge each act by
   what they play NOW -- their releases and tour billing from roughly the last two years -- not
   older hits, the venue's category tag, or a generic word like "Electronic", "EDM", "Dance" or
   "Pop" (never answer with one of those). Search the artist if you aren't sure. Pick the act's main
   style (tech house, afro house, disco, big room -> House; melodic/hard techno -> Techno; riddim ->
   Dubstep; trap, phonk -> Trap; bass house -> House; future bass, melodic bass -> Bass; hardstyle, hardcore -> Hard Dance; jungle ->
   Drum & Bass; UK garage, speed garage, bassline, grime -> UK Bass / Garage; chill / ambient -> Downtempo).
4. HIGH-RISK VENUES -- {", ".join(VENUES[k]["name"] for k in HIGH_RISK_MIXED_GENRE_VENUES)}: these are
   arenas, amphitheaters and mixed-genre music halls that book mostly non-electronic acts (country,
   rock, family shows, comedy, theater, sports), which makes it easy to skim past the EDM acts buried in a long
   calendar, and their calendar pages often paginate by month so a single fetch of the main events
   page may not surface shows that are several months out. For each of these venues you MUST, in
   addition to fetching the venue's own events page, run at least one supplementary web_search
   specifically like "<venue name> 2026 EDM OR electronic OR house OR techno OR dance tour" to catch
   major touring electronic artists (the kind who play arenas -- e.g. John Summit, Kaskade, ILLENIUM,
   Zedd, Marshmello, Excision, Zeds Dead, Empire of the Sun, etc.; at Deep Ellum Art Co, mid-size
   electronic acts like Seth David, Chozen, The Floozies or Kučka) that the calendar page alone might not have surfaced. A missed
   headline arena show is a much worse error than a missed small club night, so err heavily on the
   side of extra searching for these venues specifically.
5. SELECTIVE-GENRE VENUES -- {", ".join(VENUES[k]["name"] for k in SELECTIVE_GENRE_VENUES)}: unlike
   the high-risk venues above, this is the OPPOSITE failure mode -- these venues book heavily mixed
   lineups where NOT every billed act is electronic music (hip hop artists, country artists, reality
   TV personalities doing novelty "DJ" sets, etc. all get billed alongside genuine house/dance DJs).
   Do NOT include an act here just because they're labeled "DJ" on the venue's site. Verify each act
   is a real, dedicated electronic/dance music artist (check their genre via search if you don't
   recognize them) before including. A reality-TV personality or a rapper doing a one-off pool party
   DJ set does not count -- only include artists whose actual career/discography is electronic/dance
   music. Be conservative here: when genuinely unsure whether an act counts, leave them out rather
   than include them.
5a. SECONDARY SOURCES -- for venues listed in VENUE_SECONDARY_SOURCES ({", ".join(VENUES[k]["name"] + " -> " + VENUE_SECONDARY_SOURCES[k] for k in VENUE_SECONDARY_SOURCES)}),
   fetch that URL IN ADDITION to the venue's main site -- it's a real page the venue itself
   directs ticket buyers to, not a workaround. Treat anything flagged there as newly announced
   (e.g. under a "this week" / "just announced" heading) as high-priority: the venue's main
   page has a track record of lagging behind it, so an event you only see on the secondary
   source is not a lower-confidence find -- add it the same as anything from the main site.
6. For each event, capture: artist/event name, date (YYYY-MM-DD), time, a short genre label, and the
   direct ticket purchase URL (the venue's own primary ticket link, not a resale site). Listing
   sites (do214, JamBase, concertfix, concerts50, nextlvlevent, dallas-tx.events...) are fine for
   FINDING shows but are never the "direct" link: follow them to the show's own ticket page. SILO and
   Ductwork sell on Eventim / SeeTickets (wl.eventim.us/event/<NAME>/<id>; old wl.seetickets.us links work too);
   It'll Do Club sells on
   Eventbrite (eventbrite.com/e/...-<id>); The Bomb Factory, its Studio and the Longhorn Ballroom
   sell on AXS (axs.com/events/<id>/...).
   YEARS: calendars often show a date with no year ("Sat, Feb 28"). Take the year from the page
   itself or the show's ticket page; a date that has already passed this year is a PAST show -- leave
   it out, never move it to next year. Report the weekday the listing shows in "weekday".
6c. EVENT-CENTERED VENUES -- {", ".join(VENUES[k]["name"] for k in EVENT_CENTERED_VENUES)}: these book
   themed nights and series (e.g. Sounders' "House on Levee St.", "Hard Wired", "Techno & Tequila",
   "Freakquency") more than named headliners. Include every upcoming electronic/dance night even when
   no DJ is named: use the night's own title as "artist", pick the genre from how the night is billed
   (a house night -> House; hardstyle / hard dance -> Hard Dance; techno incl. hard techno -> Techno), and set
   "free": true when the listing says free entry / free with RSVP. Check every source listed for them
   in 5a -- their news posts are where new nights appear first -- and also web_search each series
   name + "Sounders Dallas" (Eventbrite, Eventim, ma.to) to find its dated listings. Every event here
   needs a real date and the specific night's own post or ticket page as "direct", copied exactly from
   a link on soundersdallas.com/blogs/news (or its ticket page) -- Sounders post addresses look regular,
   but never build one from the night's name and date. Never list a series without a date, and never
   use a search page or a general listing site (19hz, do214...) as "direct".
6b. SHYBOY HI-FI -- a downtown hi-fi listening bar that books DJ nights and residencies, many of them
   FREE (no ticket). Include its DJ / dance-music nights (house, techno, disco, dance, electronic) whether
   free or ticketed; besides its own site, check its Resident Advisor (ra.co) and ma.to listings. For a
   free event set "free": true and use the event's own page on shyboyhifi.com (copied verbatim) as
   "direct" -- not RA, ma.to or a listing site, which are only for finding nights. Only set "free" when the listing actually says free / no cover.
6a. Weekly series are added by the script as fixed recurring cards -- do not include them
   in "events": Coba's Ritual Fridays / Voltage Saturdays, Portal After Hours (Club De Dior,
   Fridays & Saturdays) and Sunset Sessions (Ruby Room, Sundays). Specific dated shows at those
   venues (a named guest DJ, an anniversary or a holiday special on a particular night) should
   still be included as normal, using that night's own ticket page (e.g. posh.vip or RA for Portal) as "direct".
7. For each event, find its promotional image: the event-specific flyer/artwork, normally the og:image
   meta tag of the individual ticket page. Never use a venue logo, a generic site banner, or an image
   from a different event. If you cannot find the event's own image, leave image as null -- the
   script re-checks every ticket page itself and only then falls back to the venue's logo.
8. If a venue currently has zero electronic/dance events on sale, simply don't include it in "events"
   -- there's no need to explain why or report on venues with nothing booked, just omit them.
9. Do not guess or invent events, dates, or URLs. Every "direct" URL must be copied exactly from an
   actual tool result (a link you saw verbatim in a web_search result or a web_fetch response) --
   never construct one by pattern-matching, e.g. assuming an artist's ticket link follows a template
   like "https://<artist-name><year>.eventbrite.com". Real ticketing URLs are irregular (Eventbrite
   links look like eventbrite.com/e/some-slug-1234567890 with a numeric ID; AXS, SeeTickets, etc each
   have their own real path structure) -- if you notice yourself generating a suspiciously uniform,
   templated URL across many events, stop and re-fetch the actual page instead. If a venue's page
   fails to load or a specific event's ticket link is ambiguous, skip that specific event rather than
   guessing.
10. STUBHUB RESALE LINK -- do NOT search for StubHub links in this pass. Always set "stubhub" to null
    for every event here. StubHub lookups are handled by a separate, dedicated follow-up pass (with its
    own search budget) that only checks events happening soon, where resale inventory is actually likely
    to exist -- searching for it here would just compete with your venue-research budget for no benefit.

OUTPUT FORMAT:
Your final message must contain ONLY a single JSON object between <events_json> and </events_json>
tags -- no preamble sentences, no commentary, no markdown code fences, nothing before the opening
tag or after the closing tag. Structure:

<events_json>
{{
  "last_updated": "YYYY-MM-DD",
  "events": [
    {{
      "artist": "string",
      "venue": "one of the venue keys above",
      "date": "YYYY-MM-DD the show starts (a 1 AM Saturday start is Saturday; the script files it under Friday night); null ONLY for a series that runs every week, with \"recurring\" set",
      "weekday": "the day of the week the listing shows next to that date, e.g. \"Sat\" (omit if it shows none)",
      "time": "string, e.g. '9:00 PM'",
      "genre": "one of the main genres listed above, or two separated by ' / ' (main one first) when the act genuinely plays both, e.g. 'House', 'Dubstep / Bass'",
      "direct": "https://... direct ticket URL",
      "image": "https://... or null",
      "stubhub": "https://www.stubhub.com/.../event/<id>/ real verified listing URL, or null if not found",
      "free": "optional, true only when the listing says the event is free / no cover / free w/ RSVP (or its ticket is $0)",
      "price": "optional, the ticket price exactly as the listing shows it (e.g. '$25' or '$20-$45'), else null -- never estimate",
      "recurring": "optional string, only for undated recurring series like weekly nights"
    }}
  ]
}}
</events_json>

Be thorough but only include venue keys you actually checked. Today's date will be given in the user message.
Keep the JSON compact (no extra whitespace/indentation) to conserve output tokens -- there are {len([v for v in VENUES.values() if not v.get("closed")])}
venues to cover and the full list can run to 100+ events, so verbose formatting risks running out of
room before you finish.
"""


def build_tools():
    return [
        {"type": "web_search_20250305", "name": "web_search", "max_uses": 50},
        # Cap how much of each page gets pulled into context. Set generously
        # (not too tight) since some venue calendar pages -- especially large
        # arenas with long, mixed-genre listings -- need more than a couple
        # thousand tokens to reach every event, and missing a major act is far
        # more costly than a bit of extra token spend. This still avoids
        # pulling truly bloated pages (nav/footer/bundled JS) in full.
        {"type": "web_fetch_20250910", "name": "web_fetch", "max_uses": 50, "max_content_tokens": 10000},
    ]


def run_research(client: anthropic.Anthropic) -> dict:
    today = date.today().isoformat()
    messages = [
        {
            "role": "user",
            "content": f"Today's date is {today}. Research and return the current events JSON as instructed.",
        }
    ]
    tools = build_tools()
    accumulated_text = ""

    for _ in range(14):
        response = tracked_create(
            "research",
            client,
            model=MODEL,
            max_tokens=MAX_TOKENS_PER_TURN,
            output_config={"effort": RESEARCH_EFFORT},
            system=SYSTEM_PROMPT,
            messages=messages,
            tools=tools,
            # Automatic prompt caching: the system prompt + tool defs + the
            # growing message history (every venue page fetched so far) get
            # cached and reused across turns instead of being billed at full
            # price every single API call. Cache reads are ~10% of the normal
            # input token price, which matters a lot for a loop like this that
            # resends the whole accumulated research history each turn.
            cache_control={"type": "ephemeral"},
        )

        turn_text = "".join(
            block.text for block in response.content if getattr(block, "type", None) == "text"
        )

        if response.stop_reason == "pause_turn":
            # Server-side tool (web_search/web_fetch) needs another round-trip.
            messages.append({"role": "assistant", "content": response.content})
            continue

        if response.stop_reason == "max_tokens":
            # Hit the per-turn output cap mid-JSON. Keep what was written and
            # ask the model to resume from exactly where it stopped rather
            # than failing outright.
            accumulated_text += turn_text
            messages.append({"role": "assistant", "content": response.content})
            messages.append({
                "role": "user",
                "content": (
                    "Continue exactly where you left off. Do not repeat any earlier "
                    "text and do not restart the JSON object -- just keep writing from "
                    "the exact character you stopped at, and still end with the closing "
                    "</events_json> tag once the object is complete."
                ),
            })
            continue

        final_text = accumulated_text + turn_text
        match = re.search(r"<events_json>(.*?)</events_json>", final_text, re.S)
        if not match:
            raise RuntimeError("Model did not return an <events_json> block. Raw text:\n" + final_text)
        return json.loads(match.group(1).strip())

    raise RuntimeError("Exceeded max turns without a final answer")


STUBHUB_SYSTEM_PROMPT = """You find real StubHub resale listing URLs for a batch of specific
electronic/dance music events in Dallas-Fort Worth. You will be given a numbered list of events
(artist, venue, date).

For each event, do a web_search like "<artist> <venue city> <date> stubhub tickets" and, if needed,
follow through to the actual event page with web_fetch to confirm it is the right artist/venue/date.
StubHub does NOT have a generic text-search URL you can template from an artist's name -- every real
StubHub link is tied to a specific numeric event ID, e.g. stubhub.com/<slug>/event/123456789/. Only
report a URL for an event if you found and can verify (from an actual search result or fetched page)
that specific numeric-ID event page matches the right artist, venue, AND date. If you can't find a
confident match within a quick search (1-2 searches), report null for that event rather than guessing
or reusing another event's URL -- a missing link is fine, a wrong one is not.

Work through the list efficiently -- these are a nice-to-have second resale option, not worth
exhaustive searching per event. If you're running low on search budget before reaching the end of the
list, prioritize whichever events happen soonest and report null for the rest rather than leaving the
JSON incomplete.

Your final message must contain ONLY a single JSON object between <stubhub_json> and </stubhub_json>
tags -- no preamble, no commentary, nothing before the opening tag or after the closing tag. Structure:

<stubhub_json>
{"results": [{"i": 0, "stubhub": "https://www.stubhub.com/.../event/<id>/ or null"}]}
</stubhub_json>

Include exactly one result object per numbered event, using the same "i" index given in the input list.
"""


def build_stubhub_tools():
    return [
        {"type": "web_search_20250305", "name": "web_search", "max_uses": 90},
        {"type": "web_fetch_20250910", "name": "web_fetch", "max_uses": 40, "max_content_tokens": 4000},
    ]


def run_stubhub_lookup(client: anthropic.Anthropic, events_needing_lookup: list) -> dict:
    """Dedicated second pass, separate from run_research()'s venue/event research, with
    its own tool budget. Only called for events within STUBHUB_LOOKUP_WINDOW_DAYS that
    don't already have a stubhub link (either found this run or carried forward by
    merge_with_previous()). Returns {index: url} for events where a confident match was
    found; any failure here is non-fatal -- it just means those events keep stubhub=null,
    same as if the lookup pass had never run.
    """
    if not events_needing_lookup:
        return {}

    listing = "\n".join(
        f'{i}. "{e["artist"]}" at {VENUES.get(e["venue"], {}).get("name", e["venue"])}, {e.get("date")}'
        for i, e in enumerate(events_needing_lookup)
    )
    messages = [
        {
            "role": "user",
            "content": f"Find StubHub links for these {len(events_needing_lookup)} events:\n\n{listing}",
        }
    ]
    tools = build_stubhub_tools()
    accumulated_text = ""

    for _ in range(10):
        try:
            response = tracked_create(
                "stubhub_lookup",
                client,
                model=MODEL,
                max_tokens=MAX_TOKENS_PER_TURN,
                output_config={"effort": LOOKUP_EFFORT},
                system=STUBHUB_SYSTEM_PROMPT,
                messages=messages,
                tools=tools,
                cache_control={"type": "ephemeral"},
            )
        except Exception as exc:
            print(f"StubHub lookup pass hit an API error, skipping (non-fatal): {exc}", file=sys.stderr)
            return None

        turn_text = "".join(
            block.text for block in response.content if getattr(block, "type", None) == "text"
        )

        if response.stop_reason == "pause_turn":
            messages.append({"role": "assistant", "content": response.content})
            continue

        if response.stop_reason == "max_tokens":
            accumulated_text += turn_text
            messages.append({"role": "assistant", "content": response.content})
            messages.append({
                "role": "user",
                "content": (
                    "Continue exactly where you left off. Do not repeat any earlier text and do not "
                    "restart the JSON object -- just keep writing from the exact character you stopped "
                    "at, and still end with the closing </stubhub_json> tag once complete."
                ),
            })
            continue

        final_text = accumulated_text + turn_text
        match = re.search(r"<stubhub_json>(.*?)</stubhub_json>", final_text, re.S)
        if not match:
            print("StubHub lookup pass did not return a parseable result, skipping (non-fatal).", file=sys.stderr)
            return None
        try:
            parsed = json.loads(match.group(1).strip())
        except Exception as exc:
            print(f"StubHub lookup pass returned invalid JSON, skipping (non-fatal): {exc}", file=sys.stderr)
            return None
        return {r["i"]: r["stubhub"] for r in parsed.get("results", []) if r.get("stubhub")}

    print("StubHub lookup pass exceeded max turns, skipping (non-fatal).", file=sys.stderr)
    return None


def js_str(value):
    if value is None:
        return "null"
    return json.dumps(value, ensure_ascii=False)


def build_events_js(data: dict) -> str:
    events = data["events"]
    last_updated = data.get("last_updated", date.today().isoformat())

    venue_images = data.get("venue_images", VENUE_FALLBACK_IMAGES)
    # Dark transparent logos are shown from their light-backed copy.
    shown = lambda url: data.get("logo_copies", {}).get(url, url)

    lines = []
    lines.append(f'const LAST_UPDATED = "{last_updated}";')
    lines.append("")
    lines.append("const VENUES = {")
    for key, v in VENUES.items():
        parts = [f'name: {js_str(v["name"])}', f'address: {js_str(v["address"])}', f'site: {js_str(v["site"])}']
        # Venue-level image the page swaps in if an event's own flyer fails to load.
        parts.append(f'image: {js_str(shown(venue_images.get(key)))}')
        if v.get("closed"):
            parts.append("closed: true")
        if key in NO_RESALE_VENUES:
            parts.append("noResale: true")
        if key in PROMO_CODES:
            parts.append(f"promo: {js_str(PROMO_CODES[key])}")
        lines.append(f'  "{key}": {{ {", ".join(parts)} }},')
    lines.append("};")
    lines.append("")
    lines.append(
        "function resale(artist, venueCity) {\n"
        "  const q = encodeURIComponent(`${artist} ${venueCity}`);\n"
        "  return [\n"
        '    { site: "SeatGeek", url: `https://seatgeek.com/search?search=${q}` }\n'
        "  ];\n"
        "}"
    )
    lines.append("")
    lines.append("const EVENTS = [")
    for e in events:
        venue_key = e["venue"]
        venue_name = VENUES.get(venue_key, {}).get("name", venue_key)
        obj = (
            f'  {{ artist: {js_str(e["artist"])}, venue: {js_str(venue_key)}, '
            f'date: {js_str(e.get("date"))}, time: {js_str(e.get("time"))}, '
            f'genre: {js_str(e.get("genre"))}, '
            + (f'genre2: {js_str(e["genre2"])}, ' if e.get("genre2") else "")
            + f'direct: {js_str(e["direct"])}, '
            f'image: {js_str(shown(e.get("image") or venue_images.get(venue_key)))}'
        )
        if e.get("focus") and e.get("image"):
            obj += f', focus: {js_str(e["focus"])}'
        if e.get("recurring"):
            obj += f', recurring: {js_str(e["recurring"])}'
        resale_expr = f'resale({js_str(e["artist"])}, {js_str(venue_name)})'
        if e.get("free") is True:
            obj += ", free: true"
        elif e.get("price"):
            obj += f', price: {js_str(str(e["price"]))}'
        if not e.get("date") or e.get("free") is True or venue_key in NO_RESALE_VENUES:
            # Free events, recurring series (Haus Sundays, Ritual Fridays / Voltage
            # Saturdays) and NO_RESALE_VENUES only ever link directly -- no resale.
            resale_expr = "[]"
        elif e.get("stubhub"):
            resale_expr += f'.concat([{{ site: "StubHub", url: {js_str(e["stubhub"])} }}])'
        obj += f', resale: {resale_expr} }},'
        lines.append(obj)
    lines.append("];")
    lines.append("")
    lines.append("")
    return "\n".join(lines)


# Markers that typically introduce a support act, collab partner, or subtitle
# rather than a different headliner -- e.g. "Luke Alessi" and "Luke Alessi +
# Red Eye" are the same booking, one run just found more detail than the
# other. Truncating the name at the first marker before normalizing keeps the
# match key anchored to the headliner instead of the full string, which is
# what actually varies between runs.
_CORE_NAME_MARKERS = [
    " + ", " presents", " Presents", " PRESENTS", "(", " — ", " - ",
    " b2b ", " B2B ", " x ", " X ", ": ", " w/ ", " W/ ",
]


def normalize_key(artist, venue, event_date):
    """Loose match key so minor renames/punctuation drift between runs (e.g. an
    added '+ Red Eye' support-act suffix, an em-dash vs hyphen, a "Presents:"
    prefix) still count as the same event for merge purposes -- otherwise the
    merge safety net backfires: instead of preventing a dropped event, it
    creates a duplicate every time a run phrases the same booking slightly
    differently, which is worse than the problem it was meant to solve."""
    core = artist or ""
    for marker in _CORE_NAME_MARKERS:
        idx = core.find(marker)
        if idx != -1:
            core = core[:idx]
    norm_artist = re.sub(r"[^a-z0-9]", "", core.lower())[:40]
    return (venue, event_date, norm_artist)


def load_previous_events():
    if not os.path.exists(EVENTS_DATA_PATH):
        return []
    try:
        with open(EVENTS_DATA_PATH, "r", encoding="utf-8") as f:
            payload = json.load(f)
        return payload.get("events", [])
    except Exception as exc:
        print(f"Could not read previous {EVENTS_DATA_PATH}, skipping merge safety net: {exc}", file=sys.stderr)
        return []


def is_upcoming_or_recurring(event_date_str, today_str):
    if not event_date_str:
        return True  # undated recurring series -- always eligible to carry forward
    return event_date_str >= today_str


def merge_with_previous(new_events, previous_events, today_str):
    """Script-side safety net, independent of whether the model followed its
    research instructions this run. Two failure modes this guards against,
    both observed in production:

    1. A whole venue gets silently dropped from the output because its page
       failed to load / the run ran out of turn or token budget before
       reaching it -- NOT because the venue actually has zero events. If a
       previously-known, still-upcoming event isn't present in this run's
       results at all, keep it rather than deleting it from the site.
    2. A per-event image regresses from a real, previously-found image back
       to null (which then falls back to a generic venue image) because this
       run's research didn't re-find/re-fetch it. If this run has an event
       but with a null image and a previous run had a real image for the
       same event, keep the old image instead of losing it.

    Events are matched by (venue, date, normalized artist). Anything from the
    previous run that has already passed (date before today) is never carried
    forward, so this can't resurrect expired shows.
    """
    prev_by_key = {}
    for e in previous_events:
        if not is_upcoming_or_recurring(e.get("date"), today_str):
            continue
        prev_by_key[normalize_key(e.get("artist"), e.get("venue"), e.get("date"))] = e

    new_by_key = {
        normalize_key(e.get("artist"), e.get("venue"), e.get("date")): e for e in new_events
    }

    for key, e in new_by_key.items():
        prev = prev_by_key.get(key)
        if not prev:
            continue
        if not e.get("image") and prev.get("image"):
            e["image"] = prev["image"]
        if not e.get("stubhub") and prev.get("stubhub"):
            e["stubhub"] = prev["stubhub"]
        # Keep the show's real ticket page when this run only found a venue
        # / listing page for it (research sometimes falls back to those).
        weak = lambda x: (_is_index_url(x.get("direct")) or bool(_NON_EVENT_LINK.search(x.get("direct") or ""))
                          or (x.get("venue") in OFFICIAL_TICKET_LINKS and not is_official_link(x)))
        if prev.get("direct") and weak(e) and not weak(prev):
            e["direct"] = prev["direct"]
        # ...or when this run's link names a different show and the old one
        # named this one ("Submersion: A Hundred Drums & Shanghai Doom" got a
        # past Hex Cougar page).
        elif (prev.get("direct") and link_names_show(e.get("direct"), e.get("artist")) is False
                and link_names_show(prev["direct"], e.get("artist"))):
            e["direct"] = prev["direct"]
        if prev.get("free") is True and "free" not in e:
            e["free"] = True  # found free earlier (e.g. its ticket page); research didn't say
        for field in ("stubhub_checked", "image_checked", "genres_checked"):
            if not e.get(field) and prev.get(field):
                e[field] = prev[field]
        if e.get("image") == prev.get("image") and prev.get("focus_src"):
            e["focus"] = prev.get("focus")
            e["focus_src"] = prev["focus_src"]
        # Keep a second genre already worked out when this run gave only the main one.
        if prev.get("genre2") and len(main_genres(e.get("genre"))) < 2 and main_genre(e.get("genre")) == prev.get("genre"):
            e["genre"] = genre_label(prev)
        if specific_genre(e.get("genre")) is None and prev.get("genre") in MAIN_GENRES:
            e["genre"] = prev["genre"]  # vague label this run; keep the genre already worked out

    merged = list(new_events)
    carried = [prev for key, prev in prev_by_key.items() if key not in new_by_key]
    if carried:
        by_venue = {}
        for e in carried:
            by_venue.setdefault(e.get("venue"), []).append(e.get("artist"))
        summary = "; ".join(f'{v}: {", ".join(a)}' for v, a in by_venue.items())
        print(
            f"Carried forward {len(carried)} previously-known event(s) not present in this "
            f"run's research ({summary}) -- these were kept from the last successful run "
            f"rather than dropped. Verify they still look right if this persists across runs.",
            file=sys.stderr,
        )
        merged.extend(carried)

    return merged


def _ticket_id(url):
    """Ticket URL without tracking query/fragment, for duplicate matching."""
    return re.sub(r"[?#].*$", "", (url or "").strip().lower()).rstrip("/")


def are_duplicate_events(a, b, generic_images):
    """Same venue and date, plus any one of: the same ticket link, the same
    event flyer, or names where one contains the other ("AWEN Hybrid" vs
    "AWEN (Hybrid Set)"). Runs and carry-forward often word the same show
    differently ("me n u on New Years Eve" vs "NYE with me n u") -- but the
    ticket link or flyer gives it away."""
    if a.get("date") != b.get("date") or not a.get("date"):
        return False
    if a.get("venue") != b.get("venue"):
        # The same show filed under both SILO and Ductwork.
        return ({a.get("venue"), b.get("venue")} <= SAME_BUILDING
                and show_number(a) is not None and show_number(a) == show_number(b))
    # The same SeeTickets / Eventim event number (from the link or the flyer).
    if show_number(a) is not None and show_number(a) == show_number(b):
        return True
    # The same link only proves it's the same show when it's one show's page,
    # not a venue's events page that several shows fall back to.
    if (a.get("direct") and _ticket_id(a.get("direct")) == _ticket_id(b.get("direct"))
            and not _is_index_url(a.get("direct"))):
        return True
    img_a, img_b = a.get("image"), b.get("image")
    if img_a and img_b and _flyer_key(img_a) == _flyer_key(img_b) and img_a not in generic_images:
        return True
    name_a = re.sub(r"[^a-z0-9]", "", (a.get("artist") or "").lower())
    name_b = re.sub(r"[^a-z0-9]", "", (b.get("artist") or "").lower())
    short, long_ = sorted((name_a, name_b), key=len)
    if len(short) >= 4 and short in long_:
        return True
    # Same acts billed in a different order ("Ben Nicky + Vini Vici" vs
    # "Vini Vici + Ben Nicky").
    if len(_name_words(a.get("artist"))) >= 2 and _name_words(a.get("artist")) == _name_words(b.get("artist")):
        return True
    # The same headliner, billed with and without the rest of the lineup
    # ("RIOT, SPAG, Hekler, MY BAD" vs "RIOT - DJ Duo").
    head_a, head_b = _headliner(a.get("artist")), _headliner(b.get("artist"))
    if head_a and head_a == head_b and len("".join(head_a)) >= 3:  # "HOL!" is a real act
        return True
    # A shared act at the same venue and night: an early set billed as its
    # own listing ("SOUND ADVICE | RICH MEDINA" and "Rich Medina + JT Donaldson").
    if _acts(a.get("artist")) & _acts(b.get("artist")):
        return True
    # The same act with the occasion worded differently ("NYE : me n ü" vs
    # "me n ü on New Years Eve").
    words_a, words_b = _show_words(a.get("artist")), _show_words(b.get("artist"))
    if words_a and words_a == words_b and len("".join(words_a)) >= 3:
        return True
    # One name is the other plus a tour name ("Izzy x Vadim" vs "Izzy Vadim -
    # Conspiracy Theory Tour").
    if len(words_a) >= 2 and len(words_b) >= 2 and (words_a <= words_b or words_b <= words_a):
        return True
    # The same bill written in a different order ("Pressure Fest w/ Distinct
    # Motive, Eazybaked..." vs "Distinct Motive, EAZYBAKED... (Pressure Fest)").
    small, big = sorted((words_a, words_b), key=len)
    return len(small) >= 3 and len(small & big) / len(small) >= 0.8


# Words that describe the night rather than the act.
_OCCASION_WORDS = {"nye", "new", "year", "years", "eve", "on", "at", "the", "night", "s", "party", "edition",
                   "more", "plus", "special", "guests", "guest",
                   # how the act plays, not who: "Awen - DJ" vs "AWEN Hybrid"
                   "dj", "djs", "set", "hybrid", "live", "b2b", "extended", "all", "long"}


def _show_words(artist):
    """The act's name as words: accents dropped ("ü" -> "u"), billing and
    occasion words removed."""
    plain = unicodedata.normalize("NFKD", artist or "").encode("ascii", "ignore").decode()
    return frozenset(w for w in re.findall(r"[a-z0-9]+", plain.lower())
                     if w not in _BILLING_WORDS and w not in _OCCASION_WORDS)


def _acts(artist):
    """Each act on the bill as a set of words (acts of 4+ letters only)."""
    parts = re.split(r"\s*(?:,|\+|&|\||/|;|\s[-–—]\s|:|\(|\))\s*|\s+(?:b2b|x|w/|with|and|ft\.?|feat\.?|presents|vs\.?)\s+",
                     artist or "", flags=re.I)
    return {_show_words(p) for p in parts
            if len(re.sub(r"[^a-z0-9]", "", unicodedata.normalize("NFKD", p).lower())) >= 4 and _show_words(p)}


def _headliner(artist):
    """The first act on the bill, as words (see _show_words)."""
    first = re.split(r"\s*(?:,|\+|&|\s[-–—]\s|:|\(|\|)\s*|\s+(?:b2b|x|w/|with|ft\.?|feat\.?|presents|vs\.?)\s+",
                     artist or "", maxsplit=1, flags=re.I)[0]
    return _show_words(first)


def _flyer_key(url):
    """The flyer's underlying image address, so the same image served through
    different resizing wrappers (Eventbrite's /_next/image?url=...) matches."""
    url = url or ""
    for _ in range(4):  # nested percent-encoding
        decoded = unquote(url)
        if decoded == url:
            break
        url = decoded
    inner = url[url.rfind("http"):] if "http" in url else url
    return re.sub(r"[?#].*$", "", inner).lower()


_BILLING_WORDS = {"x", "b2b", "and", "w", "with", "feat", "ft", "presents", "vs"}


def _name_words(artist):
    words = re.findall(r"[a-z0-9]+", (artist or "").lower())
    return frozenset(w for w in words if w not in _BILLING_WORDS)


# A show starting between midnight and this hour belongs to the night before
# (Saturday 1 AM is Friday night).
LATE_NIGHT_CUTOFF_HOUR = 6
_START_TIME = re.compile(r"(\d{1,2})(?::\d{2})?\s*([AP])\.?M", re.I)
_NIGHT_LABEL = re.compile(r"(?<![\d.])(\d{1,2})[./](\d{1,2})(?![\d])")


def start_hour(time_str):
    m = _START_TIME.search(time_str or "")
    if not m:
        return None
    hour = int(m.group(1)) % 12
    return hour + 12 if m.group(2).upper() == "P" else hour


def file_late_shows_under_night_before(events):
    """After-hours shows (start 12-6 AM) are listed under the night they
    belong to. Research dates them inconsistently -- a ticket titled
    "CRESPO at Coba 10.30" is dated the 30th, while the venue's calendar has
    the same 1 AM start on the 31st -- which showed every such night twice.
    If the title or link already names the night (10.30), that date is
    used; otherwise the start date moves back one day."""
    moved = 0
    for e in events:
        if not e.get("date"):
            continue
        hour = start_hour(e.get("time"))
        if hour is None or hour >= LATE_NIGHT_CUTOFF_HOUR:
            continue
        d = date.fromisoformat(e["date"])
        night = d - timedelta(days=1)
        labels = {
            (int(m.group(1)), int(m.group(2)))
            for m in _NIGHT_LABEL.finditer(f'{e.get("artist", "")} {e.get("direct", "")}')
        }
        if (d.month, d.day) in labels:
            continue  # already dated by its night
        e["date"] = night.isoformat()
        moved += 1
    if moved:
        print(f"Filed {moved} after-midnight show(s) under the night before.")
    return events


def _is_index_url(url):
    """A venue's generic events / news / tickets page rather than one show's page."""
    if url in VENUE_FALLBACK_LINKS:
        return True
    # A venue's own site (Green Elephant's is ".../blank") is its calendar,
    # not one show's page.
    if _ticket_id(url) in {_ticket_id(v["site"]) for v in VENUES.values()}:
        return True
    path = re.sub(r"^https?://[^/]+", "", _ticket_id(url))
    return path in ("", "/") or bool(re.search(r"/(events?|shows|calendar|buytickets|tickets|blogs/news|pages/events-tickets)$", path))


# How far apart two copies of one show (same act, same flyer) can be filed
# and still be treated as one misdated show.
MISDATED_COPY_MAX_DAYS = 31


def dedupe_events(events, generic_images):
    """Drop duplicate listings of the same show, keeping the first one (this
    run's research comes before carried-forward events) and filling any
    fields it's missing (flyer, StubHub link, crop focus) from the others."""
    kept = []
    dropped = []
    for e in events:
        match = next((k for k in kept if are_duplicate_events(k, e, generic_images)), None)
        if not match:
            kept.append(e)
            continue
        ours_had_flyer = is_acceptable_flyer(match, match.get("image"), generic_images)
        for field in ("image", "stubhub", "focus", "focus_src", "stubhub_checked", "image_checked", "genre2", "genres_checked"):
            if not match.get(field) and e.get(field):
                match[field] = e[field]
        # An artist photo pulled from a listing site (".../performer-image-...")
        # loses to the other copy's actual event flyer.
        if "performer" in (match.get("image") or "") and e.get("image") and "performer" not in e["image"]:
            match["image"] = e["image"]
            match["focus"], match["focus_src"] = e.get("focus"), e.get("focus_src")
        # Prefer the copy that links to the show's own page over a venue's
        # generic events page.
        if _is_index_url(match.get("direct")) and e.get("direct") and not _is_index_url(e.get("direct")):
            match["direct"] = e["direct"]
            # Take its flyer too, unless ours is the better one: a real flyer
            # beats a listing site's venue photo, and the show's own
            # SeeTickets flyer (same event number) beats anything else.
            num = show_number({"direct": e["direct"]})
            ours_is_show_flyer = num and f"/event/{num}/" in (match.get("image") or "")
            if (e.get("image") and is_acceptable_flyer(e, e["image"], generic_images)
                    and not (ours_is_show_flyer and is_acceptable_flyer(match, match.get("image"), generic_images))):
                match["image"] = e["image"]
                match["focus"], match["focus_src"] = e.get("focus"), e.get("focus_src")
        # Ours has no real flyer but theirs does, with its own ticket page:
        # theirs is the better-sourced copy (usually the venue's own seller).
        elif (not ours_had_flyer and is_acceptable_flyer(e, e.get("image"), generic_images)
                and e.get("direct") and not _is_index_url(e["direct"]) and not _NON_EVENT_LINK.search(e["direct"])):
            match["direct"], match["image"] = e["direct"], e["image"]
            match["focus"], match["focus_src"] = e.get("focus"), e.get("focus_src")
        dropped.append(f'{e.get("artist")} (dup of {match.get("artist")}, {e.get("venue")} {e.get("date")})')
    # The same show filed on two dates: only one copy links to the show
    # itself, and that one's date wins.
    #  * A day apart ("Lumasi - Nebula Tour", Green Elephant, Dec 18 and 19):
    #    same act name, plus the same flyer or the very same title.
    #  * Up to a month apart (Taiki Nulight, Deep Ellum Art Co, Jan 13 and 23,
    #    the venue's calendar misread): same act name and the very same flyer,
    #    whose image is that one show's.
    # A real run of nights, each with its own page, is left alone.
    for e in list(kept):
        for other in kept:
            if (other is e or other.get("venue") != e.get("venue") or not e.get("date") or not other.get("date")):
                continue
            gap = abs((date.fromisoformat(e["date"]) - date.fromisoformat(other["date"])).days)
            if not 1 <= gap <= MISDATED_COPY_MAX_DAYS:
                continue
            same_name = _show_words(e.get("artist")) and _show_words(e.get("artist")) == _show_words(other.get("artist"))
            same_flyer = (e.get("image") and _flyer_key(e["image"]) == _flyer_key(other.get("image"))
                          and is_acceptable_flyer(e, e["image"], generic_images))
            weak = lambda x: _is_index_url(x.get("direct")) or bool(_NON_EVENT_LINK.search(x.get("direct") or ""))
            same_title = (e.get("artist") or "").strip().lower() == (other.get("artist") or "").strip().lower()
            if same_name and (same_flyer or (gap == 1 and same_title)) and weak(e) and not weak(other):
                kept.remove(e)
                dropped.append(f'{e.get("artist")} on {e["date"]} (same show as {other["date"]}, {e.get("venue")})')
                break
    # One show filed under both SILO and Ductwork (same building) on the same
    # night: same act, and only one copy links to the show's own ticket page
    # (Max Dean b2b Luke Dean on Jan 1: SILO's Eventim page vs Ductwork's
    # general SeeTickets listing). That copy is kept, and with it its venue.
    weak = lambda x: _is_index_url(x.get("direct")) or bool(_NON_EVENT_LINK.search(x.get("direct") or ""))
    for e in list(kept):
        for other in kept:
            if (other is e or not e.get("date") or other.get("date") != e["date"]
                    or other.get("venue") == e.get("venue")
                    or {e.get("venue"), other.get("venue")} - SAME_BUILDING):
                continue
            words = _show_words(e.get("artist"))
            if words and words == _show_words(other.get("artist")) and weak(e) and not weak(other):
                for field in ("stubhub", "stubhub_checked", "genre2", "genres_checked"):
                    if not other.get(field) and e.get(field):
                        other[field] = e[field]
                kept.remove(e)
                dropped.append(f'{e.get("artist")} under {e.get("venue")} (same show as {other.get("venue")}, {e["date"]})')
                break
    if dropped:
        print(f"Removed {len(dropped)} duplicate listing(s): " + "; ".join(dropped))
    return kept


def combine_fixed_weekly(events):
    """Replace any undated entries for each FIXED_WEEKLY_SERIES with that
    series' single card. Dated shows at those venues (a named guest DJ or an
    anniversary on a given night) are left alone."""
    kept = list(events)
    for card, names in FIXED_WEEKLY_SERIES:
        kept = [
            e for e in kept
            if not (
                e.get("venue") == card["venue"]
                and not e.get("date")
                and any(n in (e.get("artist") or "").lower() for n in names)
            )
        ]
        kept.append(dict(card))
    return kept


_OG_PATTERNS = [
    re.compile(r'<meta[^>]+(?:property|name)=["\'](?:og:image(?::secure_url)?|twitter:image)["\'][^>]*?content=["\']([^"\']+)["\']', re.I),
    re.compile(r'<meta[^>]+content=["\']([^"\']+)["\'][^>]*?(?:property|name)=["\'](?:og:image(?::secure_url)?|twitter:image)["\']', re.I),
]


# SeeTickets (SILO, Ductwork) ticket links end in a numeric event ID, and that
# show's flyer is hosted under the same ID: wl.seetickets.us/event/RL-GRIME-DALLAS/702474
# -> cdn.vor.us/event/702474/og/....png. Matching on the ID finds the right flyer
# even when the page's og:image is a generic venue banner, and guarantees a
# flyer never gets attached to the wrong show.
SEETICKETS_EVENT_ID = re.compile(r"(?:seetickets|eventim)\.us/event/[^/?#]+/(\d+)", re.I)
# Venue pages that list their SeeTickets shows with flyers, scanned as a
# fallback when an individual ticket page can't be read.
SEETICKETS_LISTING_PAGES = [
    "https://silodallas.com/events",
    "https://silodallas.com/",
    "https://wl.seetickets.us/SILO",
    "https://wl.seetickets.us/DiscoPresents-Ductwork",
]


def seetickets_event_id(url):
    m = SEETICKETS_EVENT_ID.search(url or "")
    return m.group(1) if m else None


def vor_images_by_event_id(page):
    """{seetickets event id: flyer url} for every cdn.vor.us event image on a page."""
    found = {}
    for m in re.finditer(r'https?:(?:\\?/){2}cdn\.vor\.us(?:\\?/)event(?:\\?/)(\d+)(?:\\?/)[^"\'\s<>]+', page):
        url = html.unescape(m.group(0).replace("\\/", "/"))
        while url.endswith(")") and url.count(")") > url.count("("):
            url = url[:-1]
        event_id = m.group(1)
        # Prefer the og/share render of the flyer when a page has several sizes.
        if event_id not in found or ("/og/" in url and "/og/" not in found[event_id]):
            found[event_id] = url
    return found


def fetch_html(url):
    """Return (html, final_url) for a page, or (None, None) on failure."""
    if not url:
        return None, None
    try:
        req = urllib.request.Request(url, headers={
            "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
                          "(KHTML, like Gecko) Chrome/126.0 Safari/537.36",
            "Accept": "text/html,application/xhtml+xml",
            "Accept-Language": "en-US,en;q=0.9",
        })
        with urllib.request.urlopen(req, timeout=OG_FETCH_TIMEOUT) as resp:
            return resp.read(3_000_000).decode("utf-8", "replace"), resp.geturl()
    except Exception as exc:
        print(f"Page fetch failed for {url}: {exc}", file=sys.stderr)
        return None, None


def og_image_from_html(page, final_url):
    for pattern in _OG_PATTERNS:
        m = pattern.search(page)
        if m:
            return urljoin(final_url, html.unescape(m.group(1).strip()))
    return None


def fetch_og_image(url):
    """Return the og:image (or twitter:image) URL of a page, or None."""
    page, final_url = fetch_html(url)
    return og_image_from_html(page, final_url) if page else None


def find_event_flyer(e):
    """Best flyer URL for one event from its own ticket page, or None."""
    page, final_url = fetch_html(e.get("direct"))
    event_id = seetickets_event_id(e.get("direct"))
    if event_id:
        if not page:
            return None
        return vor_images_by_event_id(page).get(event_id)
    if not page:
        return None
    og = og_image_from_html(page, final_url)
    if og and og.split("?")[0] not in NOT_FLYERS:
        return og
    # The page's shared image is known not to be this show's (Ticketleap
    # shares the organizer's old flyer): take the first other image the page
    # shows from the same image host, where the event's own flyer lives.
    host = urlparse(og or "").netloc
    if not host:
        return None
    for m in _PAGE_IMAGE.finditer(html.unescape(page).replace("\\/", "/")):
        url = m.group(0)
        if urlparse(url).netloc == host and url.split("?")[0] not in NOT_FLYERS:
            return url
    return None


# Images that are known not to be the show's flyer, e.g. a ticket page whose
# shared image is the organizer's old flyer (Submersion's Ticketleap page
# shows Mosher Events' July "DJ Jam" flyer). Never used as a flyer.
NOT_FLYERS = {
    "https://tlt-events.s3.amazonaws.com/157331/2221939/ee4d49542792d3f9d6e027db2a73da8ef959a77f3b31fe49dff5b67876c7eaaf/75f90c3c-3a1f-452e-87ca-3c6f9bdda0ee.png",
}


def is_acceptable_flyer(e, img, generic):
    """A flyer must not be a venue logo / generic banner, and a SeeTickets
    image (cdn.vor.us) for a SeeTickets show must be under that show's own
    event ID -- otherwise it's another show's flyer or a site banner."""
    if not img or img in generic or img.split("?")[0] in NOT_FLYERS:
        return False
    # Listing sites' generated cards and artist photos aren't the show's flyer.
    if _LISTING_IMAGE.search(img):
        return False
    event_id = seetickets_event_id(e.get("direct"))
    if event_id and "cdn.vor.us" in img:
        return f"/event/{event_id}/" in img
    return True


def venue_logo_images():
    """Venue key -> logo/brand image. Hardcoded VENUE_FALLBACK_IMAGES win;
    any other open venue gets its own website's og:image."""
    images = dict(VENUE_FALLBACK_IMAGES)
    missing = [k for k, v in VENUES.items()
               if k not in images and v.get("site") and not v.get("closed") and not v.get("site_is_listing")]
    with ThreadPoolExecutor(OG_FETCH_WORKERS) as pool:
        for key, img in zip(missing, pool.map(lambda k: fetch_og_image(VENUES[k]["site"]), missing)):
            if img:
                images[key] = img
            else:
                print(f"No logo image found for venue {key}", file=sys.stderr)
    return images


def heal_venue_logos(venue_images):
    """Replace any venue logo whose address no longer works (SILO's moved
    from /og-image.png) with the logo on the venue's own website."""
    web = {k: v for k, v in venue_images.items() if (v or "").startswith("http")}
    with ThreadPoolExecutor(OG_FETCH_WORKERS) as pool:
        dead = [k for k, gone in zip(web, pool.map(link_is_dead, web.values())) if gone]
    for key in dead:
        site = VENUES.get(key, {}).get("site")
        img = fetch_og_image(site) if site else None
        if img and img != venue_images[key] and not link_is_dead(img):
            print(f"Venue logo: {key}'s logo is gone ({venue_images[key]}); using {img}")
            venue_images[key] = img
    return venue_images


def _load_image(image_url):
    """The image as an OpenCV BGR array, or None."""
    import cv2
    import numpy as np
    try:
        req = urllib.request.Request(image_url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=OG_FETCH_TIMEOUT) as resp:
            raw = resp.read(FACE_IMAGE_MAX_BYTES)
        return cv2.imdecode(np.frombuffer(raw, np.uint8), cv2.IMREAD_COLOR)
    except Exception as exc:
        print(f"Focus check: could not load {image_url}: {exc}", file=sys.stderr)
        return None


def find_faces_box(img):
    """(left, top, right, bottom) around the main face(s), or None."""
    import cv2
    h, w = img.shape[:2]
    scale = min(1.0, FACE_DETECT_MAX_SIDE / max(h, w))
    small = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    if scale < 1.0:
        small = cv2.resize(small, (int(w * scale), int(h * scale)), interpolation=cv2.INTER_AREA)
    small = cv2.equalizeHist(small)
    min_side = max(24, int(min(small.shape[:2]) * 0.06))
    faces = []
    for cascade_name in ("haarcascade_frontalface_default.xml", "haarcascade_profileface.xml"):
        cascade = cv2.CascadeClassifier(os.path.join(cv2.data.haarcascades, cascade_name))
        found = cascade.detectMultiScale(small, scaleFactor=1.1, minNeighbors=6, minSize=(min_side, min_side))
        faces = [tuple(int(v) for v in f) for f in found]
        if faces:
            break
    if not faces:
        return None
    # Frame the main face(s): the largest one plus any others at least half its
    # size (e.g. a b2b duo), ignoring tiny background faces / false positives.
    largest = max(fw * fh for _, _, fw, fh in faces)
    main = [f for f in faces if f[2] * f[3] >= largest / 2]
    return (min(x for x, _, _, _ in main) / scale, min(y for _, y, _, _ in main) / scale,
            max(x + fw for x, _, fw, _ in main) / scale, max(y + fh for _, y, _, fh in main) / scale)


NAME_BOX_SYSTEM_PROMPT = """You locate the performing act's name as printed on an event flyer.
Given the flyer and the event title, find where the headlining act's name (or the event's own
name when the title is a series/party name) is printed -- the big headline lettering, not a
small credit, date line or ticket text. Give its bounding box as fractions of the image width
and height (0 = left/top edge, 1 = right/bottom edge), covering every line of the name, a little
generous rather than tight. If the name isn't printed on the flyer at all (e.g. a photo with no
text, or only a venue logo), say found false.

Reply with ONLY a JSON object between <box_json> and </box_json>:
<box_json>{"found": true, "left": 0.08, "top": 0.62, "right": 0.93, "bottom": 0.78}</box_json>"""


class FramingUnavailable(Exception):
    """The flyer couldn't be checked this run (download or API failure)."""


def find_name_box(client, img, artist):
    """(left, top, right, bottom) in pixels around the act's name as printed
    on the flyer, read by Claude; None if it's not printed / can't be read."""
    import cv2
    h, w = img.shape[:2]
    scale = min(1.0, NAME_BOX_MAX_SIDE / max(h, w))
    small = cv2.resize(img, (int(w * scale), int(h * scale)), interpolation=cv2.INTER_AREA) if scale < 1.0 else img
    ok, jpg = cv2.imencode(".jpg", small, [cv2.IMWRITE_JPEG_QUALITY, 85])
    if not ok:
        return None
    try:
        response = tracked_create(
            "name_framing",
            client,
            model=MODEL,
            max_tokens=2000,
            output_config={"effort": LOOKUP_EFFORT},
            system=NAME_BOX_SYSTEM_PROMPT,
            messages=[{"role": "user", "content": [
                {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                             "data": base64.standard_b64encode(jpg.tobytes()).decode()}},
                {"type": "text", "text": f"Event title: {artist}"},
            ]}],
        )
    except Exception as exc:
        print(f"Name framing hit an API error for {artist!r} (non-fatal): {exc}", file=sys.stderr)
        raise FramingUnavailable from exc
    text = "".join(b.text for b in response.content if getattr(b, "type", None) == "text")
    match = re.search(r"<box_json>(.*?)</box_json>", text, re.S)
    try:
        box = json.loads(match.group(1)) if match else None
        if not box or not box.get("found"):
            return None
        left, top, right, bottom = (min(1.0, max(0.0, float(box[k]))) for k in ("left", "top", "right", "bottom"))
    except (ValueError, TypeError, KeyError):
        return None
    if right <= left or bottom <= top:
        return None
    return (left * w, top * h, right * w, bottom * h)


def crop_position(w, h, name_box, face_box):
    """object-position ("x% y%") for a w x h flyer filling a THUMB_ASPECT box:
    the artist's name always inside the visible part when it fits, and as
    close to the face(s) / the default framing as that allows."""
    if w / h > THUMB_ASPECT:
        axis, size, view = 0, w, h * THUMB_ASPECT   # wide: cropped left/right
    else:
        axis, size, view = 1, h, w / THUMB_ASPECT   # tall: cropped top/bottom
    slack = size - view
    if slack < size * 0.01 or not (name_box or face_box):
        return None
    span = lambda box: (box[axis], box[axis + 2])
    clamp = lambda v, lo, hi: max(lo, min(hi, v))
    preferred = slack * DEFAULT_FOCUS[axis]
    if face_box:
        a, b = span(face_box)
        preferred = clamp((a + b) / 2 - view / 2, 0, slack)
    if name_box:
        a, b = span(name_box)
        pad = min(view * 0.04, max(0, (view - (b - a)) / 2))  # a little breathing room
        lo, hi = max(0, b + pad - view), min(slack, a - pad)
        start = clamp(preferred, lo, hi) if lo <= hi else clamp((a + b) / 2 - view / 2, 0, slack)
    else:
        start = preferred
    pct = round(100 * start / slack)
    return f"{pct}% 50%" if axis == 0 else f"50% {pct}%"


def detect_focus(client, image_url, artist):
    """Where to crop an event's flyer in its card (see crop_position), or None
    to use the default framing. Raises FramingUnavailable to retry next run."""
    import cv2  # noqa: F401  (ImportError: the caller skips framing)
    img = _load_image(image_url)
    if img is None:
        raise FramingUnavailable
    h, w = img.shape[:2]
    if abs(w / h - THUMB_ASPECT) < THUMB_ASPECT * 0.01:
        return None  # already the card's shape: nothing is cropped
    return crop_position(w, h, find_name_box(client, img, artist), find_faces_box(img))


def focus_key(e):
    return f'{e["image"]}|{FOCUS_VERSION}|{e.get("artist")}'


def fill_focus(client, events, venue_images):
    """Set each event's "focus" for its current flyer. Only re-checks events
    whose flyer (or the method) changed since it was worked out (focus_src)."""
    generic = set(venue_images.values())
    todo = [
        e for e in events
        if e.get("image") and e["image"] not in generic and e.get("focus_src") != focus_key(e)
        and e["image"].startswith("http")  # images stored in the repo are already framed
    ]
    if not todo:
        return
    try:
        import cv2  # noqa: F401
    except ImportError:
        print("Focus check skipped: OpenCV isn't installed.", file=sys.stderr)
        return

    def frame(e):
        try:
            return True, detect_focus(client, e["image"], e.get("artist"))
        except FramingUnavailable:
            return False, None  # not marked: tried again next run

    with ThreadPoolExecutor(NAME_BOX_WORKERS) as pool:
        results = list(pool.map(frame, todo))
    for e, (done, focus) in zip(todo, results):
        if done:
            e["focus"] = focus
            e["focus_src"] = focus_key(e)
    framed = sum(1 for done, f in results if f)
    retry = sum(1 for done, _ in results if not done)
    print(f"Focus check: framed {framed} of {len(todo)} flyer(s) on the name / faces"
          + (f"; {retry} to retry next run." if retry else "."))


def needs_flyer(e, generic):
    return bool(e.get("date")) and not is_acceptable_flyer(e, e.get("image"), generic)


def fill_event_images(events, venue_images):
    """Make sure each event shows its own flyer when one exists.

    Events whose image is missing, a venue logo, or (for SeeTickets) not
    under the show's own event ID are re-checked against their ticket page,
    then against the venues' SeeTickets listing pages. Whatever is still
    missing is returned for run_image_lookup(). Recurring series are skipped."""
    generic = set(venue_images.values())
    todo = [e for e in events if needs_flyer(e, generic)]
    if not todo:
        return []
    with ThreadPoolExecutor(OG_FETCH_WORKERS) as pool:
        found = list(pool.map(find_event_flyer, todo))
    # The same image turning up for several different shows is a ticketing
    # site's generic banner, not a flyer.
    counts = {}
    for img in found:
        if img:
            counts[img] = counts.get(img, 0) + 1
    generic |= {img for img, n in counts.items() if n >= 3}

    listing = {}
    if any(seetickets_event_id(e.get("direct")) for e, img in zip(todo, found) if not img):
        with ThreadPoolExecutor(OG_FETCH_WORKERS) as pool:
            for page, _ in pool.map(fetch_html, SEETICKETS_LISTING_PAGES):
                if page:
                    listing.update(vor_images_by_event_id(page))

    filled, still_missing = 0, []
    for e, img in zip(todo, found):
        if not is_acceptable_flyer(e, img, generic):
            img = listing.get(seetickets_event_id(e.get("direct")) or "")
        if is_acceptable_flyer(e, img, generic):
            e["image"] = img
            filled += 1
        else:
            e["image"] = None  # stored as null; build_events_js shows the venue logo
            still_missing.append(e)
    print(f"Filled {filled} of {len(todo)} event flyer(s) from ticket and listing pages.")
    return still_missing


# "Buy Direct" must open the venue's own ticket page for that show. Research
# often lands on listing sites instead (do214, JamBase, concertfix,
# nextlvlevent...), so fix_direct_links() swaps any link at these venues that
# isn't on the venue's ticketing site for the show's real one, found from:
# the Eventbrite ID inside the URL, the official link on the listing page
# itself, or a name match on the venue's own listing pages. Failing all
# three, it points at the venue's own events page -- never a listing site.
_SEETICKETS_EVENT_LINK = re.compile(
    r"https?://wl\.(?:seetickets|eventim)\.us/event/[^\"'\s<>/\\]+/\d+[^\"'\s<>\\]*", re.I)
_AXS_EVENT_LINK = re.compile(r"https?://(?:www\.)?axs\.com/events/\d+(?:/[^\"'\s<>?#\\]*)?", re.I)
OFFICIAL_TICKET_LINKS = {
    # Disco Presents venues: SeeTickets, now also its owner Eventim's white label.
    "silo": {
        "event": _SEETICKETS_EVENT_LINK,
        "listings": ["https://wl.seetickets.us/SILO", "https://wl.eventim.us/silo",
                     "https://silodallas.com/events", "https://silodallas.com/"],
        "fallback": "https://silodallas.com/events",
    },
    "ductwork": {
        "event": _SEETICKETS_EVENT_LINK,
        "listings": ["https://wl.seetickets.us/DiscoPresents-Ductwork", "https://linktr.ee/ductworkdallas"],
        "fallback": "https://wl.seetickets.us/DiscoPresents-Ductwork",
    },
    # AXS venues: The Bomb Factory, its Studio, and the Longhorn Ballroom.
    "bombfactory": {
        "event": _AXS_EVENT_LINK,
        "listings": ["https://www.thebombfactory.com/events"],
        "fallback": "https://www.thebombfactory.com/events",
    },
    "studiofactory": {
        "event": _AXS_EVENT_LINK,
        "listings": ["https://www.thebombfactory.com/events"],
        "fallback": "https://www.thebombfactory.com/events",
    },
    "longhorn": {
        "event": _AXS_EVENT_LINK,
        "listings": ["https://www.axs.com/venues/130950", "https://www.longhornballroom.com/"],
        "fallback": "https://www.axs.com/venues/130950",
    },
    "itlldo": {
        "event": re.compile(r"https?://(?:www\.)?eventbrite\.com/e/[^\"'\s<>?#\\]*?\d{9,}", re.I),
        "listings": ["https://www.itlldoclub.com/", "https://linktr.ee/itlldoclub"],
        "fallback": "https://www.itlldoclub.com/",
    },
}
# SILO's main room and Ductwork (its smaller room) sell on the same ticket
# site, and research sometimes files a Ductwork show under SILO too.
SAME_BUILDING = {"silo", "ductwork"}
_SHOW_NUMBER = re.compile(r"(?:wl\.(?:seetickets|eventim)\.us/event/[^/?#]+/|cdn\.vor\.us/event/)(\d+)", re.I)


def show_number(e):
    """The show's SeeTickets / Eventim event number, from its link or flyer."""
    for field in ("direct", "image"):
        m = _SHOW_NUMBER.search(e.get(field) or "")
        if m:
            return m.group(1)
    return None


VENUE_FALLBACK_LINKS = {rules["fallback"] for rules in OFFICIAL_TICKET_LINKS.values()}
_EVENTBRITE_ID = re.compile(r"(?:eventbrite\.com/e/(?:[^/?#]*-)?|eventbrite-)(\d{9,})", re.I)


def official_links(page, venue):
    """Every official event ticket link on a page, cleaned up, in page order."""
    links = []
    for m in OFFICIAL_TICKET_LINKS[venue]["event"].finditer(html.unescape(page or "").replace("\\/", "/")):
        url = m.group(0)
        if venue == "itlldo":
            url = re.sub(r"[?#].*$", "", url)  # drop Eventbrite tracking (?aff=...)
        if url not in links:
            links.append(url)
    return links


def _link_words(url):
    """Words of the show name in a ticket URL's slug."""
    path = urlparse(url).path
    slug = path.split("/event/")[-1] if "/event/" in path else path.split("/e/")[-1]
    return set(re.findall(r"[a-z]+", slug.split("/")[0].lower())) - {"tickets", "dallas", "at", "itll", "do", "club", "silo"}


def link_for_show(links, artist):
    """The one link among `links` whose slug names this act, else None."""
    want = {w for w in _name_words(artist) if len(w) >= 3 and w not in ("the", "presents", "tour")}
    if not want:
        return None
    scored = [(len(want & _link_words(u)) / len(want), u) for u in links]
    top = max((score for score, _ in scored), default=0)
    best = [u for score, u in scored if score >= 0.6 and score == top]
    # Several matches for different shows (e.g. two nights) -> can't tell which.
    return best[0] if len({_show_id(u) for u in best}) == 1 else None


def link_names_show(url, artist):
    """Whether a link's address names the show: True / False, or None when
    the address has no words to judge by (e.g. eventbrite.com/e/123)."""
    slug = urlparse(url or "").path.rstrip("/").rsplit("/", 1)[-1]
    words = {w for w in re.findall(r"[a-z]+", slug.lower()) if len(w) >= 3} - {"tickets", "dallas", "event", "events", "tour"}
    if len(words) < 2:
        return None
    want = {w for w in _show_words(artist) if len(w) >= 3}
    return bool(want & words) if want else None


def _show_id(url):
    m = _EVENTBRITE_ID.search(url)
    return seetickets_event_id(url) or (m.group(1) if m else _ticket_id(url))


# What SeeTickets / Eventim show for a show that's gone (moved, cancelled,
# taken off sale) instead of an HTTP error.
_DEAD_PAGE_MARKERS = ("page you requested could not be found", "error looking up the current event")


def link_is_dead(url):
    """True only when the ticket page is definitely gone (404 / 410, or the
    ticket site's own error page); False when it works or can't be checked."""
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0", "Accept": "text/html"})
        with urllib.request.urlopen(req, timeout=OG_FETCH_TIMEOUT) as resp:
            page = resp.read(1_000_000).decode("utf-8", "replace").lower()
    except urllib.error.HTTPError as exc:
        return exc.code in (404, 410)
    except Exception:
        return False
    return any(marker in page for marker in _DEAD_PAGE_MARKERS)


def is_official_link(e):
    rules = OFFICIAL_TICKET_LINKS.get(e.get("venue"))
    return not rules or bool(rules["event"].fullmatch(e.get("direct") or ""))


def to_eventim(url):
    """SeeTickets event links on Eventim's own address. The old SeeTickets
    address forwards there through a "you're in line" waiting room; the
    event number is the same on both."""
    return re.sub(r"^https?://wl\.seetickets\.us/event/", "https://wl.eventim.us/event/", url or "", flags=re.I) or url


def fix_direct_links(events):
    """Point every show at SILO / Ductwork / It'll Do at its own page on the
    venue's ticketing site (see OFFICIAL_TICKET_LINKS)."""
    for e in events:
        if e.get("direct"):
            e["direct"] = to_eventim(e["direct"].rstrip("\\"))  # stray escape copied from page source
        if e.get("venue") == "itlldo" and "eventbrite.com/e/" in (e.get("direct") or ""):
            e["direct"] = re.sub(r"[?#].*$", "", e["direct"])  # Eventbrite tracking (?aff=...)
        # SILO and Ductwork share a building and a ticket site; the link's
        # affiliate key says which room the show is in.
        key = re.search(r"[?&]afflky=([^&#]+)", e.get("direct") or "")
        if e.get("venue") in SAME_BUILDING and key:
            e["venue"] = "ductwork" if "ductwork" in key.group(1).lower() else "silo"
    today = date.today().isoformat()
    todo = [e for e in events if e.get("date") and not is_official_link(e)]
    # One show's ticket link on another show (different date): whichever
    # copy the link doesn't name gets a fresh lookup, and loses the flyer it
    # took from that page.
    shared, wrong_links = {}, {}
    for e in events:
        if e.get("date") and e.get("venue") in OFFICIAL_TICKET_LINKS and is_official_link(e):
            shared.setdefault(_show_id(e["direct"]), []).append(e)
    for group in shared.values():
        if len({e["date"] for e in group}) < 2:
            continue
        for e in group:
            if e not in todo and _link_words(e["direct"]) and not link_for_show([e["direct"]], e.get("artist")):
                others = [o for o in group if o is not e]
                if any(o.get("image") == e.get("image") for o in others):
                    e["image"] = None
                    e.pop("focus", None), e.pop("focus_src", None)
                todo.append(e)
                wrong_links[id(e)] = e["direct"]
    # Official links that stopped working (show moved to a new page, or gone).
    official = [e for e in events if (e.get("date") or "") >= today and e.get("venue") in OFFICIAL_TICKET_LINKS
                and is_official_link(e)]
    with ThreadPoolExecutor(OG_FETCH_WORKERS) as pool:
        dead = [e for e, gone in zip(official, pool.map(lambda e: link_is_dead(e["direct"]), official)) if gone]
    if len(dead) > len(official) / 2:
        # More broken than working: the ticket site is blocking or failing the
        # check, not every show moving at once. Leave the links alone.
        print(f"Ticket link check: {len(dead)} of {len(official)} looked broken; ignoring the check this run.",
              file=sys.stderr)
        dead = []
    if dead:
        print("Ticket links no longer working: " + ", ".join(f'{e.get("artist")} ({e["direct"]})' for e in dead))
    dead_links = {id(e): e["direct"] for e in dead}
    dead_links.update(wrong_links)  # another show's link: don't reuse its number either
    todo += dead
    if not todo:
        return
    fixed = {}
    # 1. The Eventbrite ID is right in the URL (e.g. nextlvlevent.com/...-auto-eventbrite-1998489143827).
    for e in todo:
        m = _EVENTBRITE_ID.search(e.get("direct") or "")
        if e["venue"] == "itlldo" and m and id(e) not in dead_links:
            fixed[id(e)] = f"https://www.eventbrite.com/e/{m.group(1)}"
    # 1b. SILO / Ductwork flyers live under the show's event number
    #     (cdn.vor.us/event/<id>/...), which is also its ticket page's number.
    for e in todo:
        if id(e) in fixed or e["venue"] not in SAME_BUILDING or id(e) in dead_links:
            continue
        m = re.search(r"cdn\.vor\.us/event/(\d+)/", e.get("image") or "")
        if m:
            name = "-".join(_headline_words(e.get("artist")))
            key = "DiscoPresents-Ductwork" if e["venue"] == "ductwork" else "SILO"
            url = f"https://wl.eventim.us/event/{name or 'event'}-DALLAS/{m.group(1)}?afflky={key}"
            if not link_is_dead(url):
                fixed[id(e)] = url
    # 2. The listing page the research found links to the show's official ticket page.
    rest = [e for e in todo if id(e) not in fixed and e.get("direct") and id(e) not in dead_links]
    with ThreadPoolExecutor(OG_FETCH_WORKERS) as pool:
        pages = list(pool.map(lambda e: fetch_html(e["direct"])[0], rest))
    for e, page in zip(rest, pages):
        links = official_links(page, e["venue"])
        # Even a page's only ticket link must name this show (a venue listing
        # page with one show on it linked Twin Diplomacy to Deep Dish's tickets).
        url = link_for_show(links, e.get("artist"))
        if not url and len(links) == 1 and not _link_words(links[0]):
            url = links[0]  # a bare /e/<id> link can't be checked by name
        if url:
            fixed[id(e)] = url
    # 3. Match the act's name against the venue's own listing pages.
    rest = [e for e in todo if id(e) not in fixed]
    venues = sorted({e["venue"] for e in rest})
    listing_links = {}
    for venue in venues:
        with ThreadPoolExecutor(OG_FETCH_WORKERS) as pool:
            pages = list(pool.map(lambda u: fetch_html(u)[0], OFFICIAL_TICKET_LINKS[venue]["listings"]))
        listing_links[venue] = [u for page in pages for u in official_links(page, venue)]
    for e in rest:
        gone = dead_links.get(id(e))
        candidates = [u for u in listing_links[e["venue"]] if not gone or _show_id(u) != _show_id(gone)]
        url = link_for_show(candidates, e.get("artist"))
        if url:
            fixed[id(e)] = url
    # 4. Never a listing site: the venue's own events page.
    unresolved = []
    for e in todo:
        if id(e) not in fixed:
            unresolved.append(e.get("artist"))
        e["direct"] = to_eventim(fixed.get(id(e), OFFICIAL_TICKET_LINKS[e["venue"]]["fallback"]))
    print(f"Ticket links: replaced {len(fixed)} of {len(todo)} non-venue / broken link(s) with the show's own ticket page"
          + (f"; {len(unresolved)} pointed at the venue's events page instead: {', '.join(unresolved)}" if unresolved else "."))


# Links that never open a show's own page: site searches, general listing
# sites, and ticket-site search results. Research sometimes lands on these.
_LISTING_SITES = (r"19hz\.info|do214\.com|jambase\.com|concertfix\.com|concerts50\.com|nextlvlevent\.com|"
                  r"dallas-tx\.events|extrachill\.com|nightout\.com|tixel\.com|songkick\.com|bandsintown\.com|"
                  r"discotech\.me|eventworld\.com|edmtrain\.com")
_NON_EVENT_LINK = re.compile(rf"(wafform\.aspx|[?&](_act=search|search=|q=)|/search\b|{_LISTING_SITES})", re.I)
# Images from listing sites (their generated cards and artist photos). Only
# the host / path counts here: image URLs carry "&q=75"-style quality
# settings, so the search-page test above doesn't apply to them.
_LISTING_IMAGE = re.compile(rf"({_LISTING_SITES}|og-cards|performer-image|supabase\.co|"
                            r"dostuffmedia\.com/.*/venue-\d+/)", re.I)  # do214's venue photos

# Venues that post each night as its own page on their website. The link must
# be one of those real posts -- read off the venue's news pages, matched on the
# night's name AND date (series like "House on Levee St." repeat weekly) --
# never a guessed address. Failing that, the venue's events page.
VENUE_POST_PAGES = {
    "sounders": {
        "post": re.compile(r"(?:https?://(?:www\.)?soundersdallas\.com)?/blogs/news/[a-z0-9-]+", re.I),
        "base": "https://soundersdallas.com",
        "listings": ["https://soundersdallas.com/blogs/news", "https://soundersdallas.com/blogs/news?page=2",
                     "https://www.hampromos.com/blogs/news"],
        "fallback": "https://soundersdallas.com/pages/events-tickets",
    },
}
_MONTHS = ["january", "february", "march", "april", "may", "june", "july", "august",
           "september", "october", "november", "december"]


def post_for_night(links, e):
    """The one post among `links` whose address names this night's date and
    (most of) its title, else None."""
    d = date.fromisoformat(e["date"])
    on_date = re.compile(rf"{_MONTHS[d.month - 1]}-{d.day}(?:st|nd|rd|th)?\b")
    # The night's main title: "House on Levee St. (Home for the Holidays)" -> house, levee.
    title = re.split(r"\s*[(:]", e.get("artist") or "")[0]
    want = {w for w in _name_words(title) if len(w) >= 3}
    scored = []
    for url in links:
        slug = url.rstrip("/").rsplit("/", 1)[-1].lower()
        if not on_date.search(slug):
            continue
        words = set(re.findall(r"[a-z0-9]+", slug))
        scored.append((len(want & words) / len(want) if want else 0, url))
    best = max((score for score, _ in scored), default=0)
    hits = [u for score, u in scored if score == best and score >= 0.5]
    return hits[0] if len(hits) == 1 else None


def fix_post_links(events):
    """Give every show at VENUE_POST_PAGES venues its real post (or the
    venue's events page), and swap search / listing-site links at any venue
    for the venue's own page."""
    for e in events:
        if (e.get("venue") not in OFFICIAL_TICKET_LINKS and e.get("venue") not in VENUE_POST_PAGES
                and e.get("venue") not in VENUE_SITE_PAGES
                and _NON_EVENT_LINK.search(e.get("direct") or "")):
            e["direct"] = VENUES.get(e["venue"], {}).get("site") or e["direct"]
    today = date.today().isoformat()
    for venue, rules in VENUE_POST_PAGES.items():
        shows = [e for e in events if e.get("venue") == venue and (e.get("date") or "") >= today]
        if not shows:
            continue
        with ThreadPoolExecutor(OG_FETCH_WORKERS) as pool:
            pages = list(pool.map(lambda u: fetch_html(u)[0], rules["listings"]))
        posts = list(dict.fromkeys(
            urljoin(rules["base"], m.group(0)).split("?")[0]
            for page in pages if page for m in rules["post"].finditer(html.unescape(page))
            if not m.group(0).rstrip("/").endswith("/news")))
        # A post link already on a show counts only if it's on the venue's
        # pages; if those couldn't be read, a link that loads is kept.
        def ok(url):
            if not rules["post"].fullmatch(url or "") or _is_index_url(url):
                return False
            return url.split("?")[0] in posts if posts else not link_is_dead(url)
        with ThreadPoolExecutor(OG_FETCH_WORKERS) as pool:
            good = list(pool.map(lambda e: ok(e.get("direct")), shows))
        fixed = fallback = 0
        for e, keep in zip(shows, good):
            if keep:
                continue
            url = post_for_night(posts, e)
            e["direct"] = url or rules["fallback"]
            fixed += bool(url)
            fallback += not url
        print(f"{VENUES[venue]['name']} links: {len(posts)} posts found on its pages; replaced {fixed + fallback} "
              f"link(s) ({fixed} with the night's own post, {fallback} with the venue's events page).")


# Venue calendars often show "Sat, Feb 28" with no year, and research has
# filed shows that already happened under next year (CID, Chris Lorenzo:
# February 2026 shows listed as February 2027). verify_event_dates() checks
# each show two ways: the weekday the listing shows (research reports it),
# and the date on the show's own ticket page. A show whose real date has
# passed is dropped; one that's really on a later date is moved there.
_WEEKDAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
_PAGE_START_DATE = re.compile(r'"startDate"\s*:\s*"(\d{4}-\d{2}-\d{2})')


def _weekday_index(label):
    label = (label or "").strip().lower()[:3]
    return _WEEKDAYS.index(label) if label in _WEEKDAYS else None


def page_start_date(url):
    """The one schema.org startDate on a show's ticket page, or None."""
    page, _ = fetch_html(url)
    dates = set(_PAGE_START_DATE.findall(page or ""))
    return date.fromisoformat(dates.pop()) if len(dates) == 1 else None


def verify_event_dates(events, filed):
    """Drop shows that already happened and fix misdated ones. `filed` says
    whether after-hours shows have already been moved to the night before
    (see file_late_shows_under_night_before), which the checks allow for."""
    today = date.today()
    late = lambda e: (start_hour(e.get("time")) or 99) < LATE_NIGHT_CUTOFF_HOUR
    drop, moved = [], []

    def settle(e, real_start):
        """real_start: the show's actual start date per the evidence."""
        night = real_start - timedelta(days=1) if filed and late(e) else real_start
        if real_start < today:
            drop.append(e)
        elif night.isoformat() != e["date"]:
            moved.append(f'{e.get("artist")} {e["date"]} -> {night.isoformat()}')
            e["date"] = night.isoformat()

    # 1. Weekday shown on the listing vs the date's weekday (this run's
    #    research only; not kept, since filing can shift the date later).
    for e in events:
        want = _weekday_index(e.pop("weekday", None))
        if want is None or not e.get("date") or filed or e.get("owner_corrected"):
            continue
        d = date.fromisoformat(e["date"])
        if d.weekday() == want:
            continue
        for years in (-1, 1):
            try:
                other = d.replace(year=d.year + years)
            except ValueError:
                continue
            if other.weekday() == want:
                settle(e, other)
                break

    # 2. The date on the show's own ticket page.
    check = [e for e in events if e not in drop and not e.get("owner_corrected")
             and e.get("date") and e["date"] >= today.isoformat()
             and e.get("direct") and not _is_index_url(e["direct"]) and not _NON_EVENT_LINK.search(e["direct"])]
    with ThreadPoolExecutor(OG_FETCH_WORKERS) as pool:
        found = list(pool.map(lambda e: page_start_date(e["direct"]), check))
    for e, page_date in zip(check, found):
        if not page_date:
            continue
        start = date.fromisoformat(e["date"]) + (timedelta(days=1) if filed and late(e) else timedelta())
        if abs((page_date - start).days) > 2:  # a different show date, not a time-zone edge
            settle(e, page_date)

    if moved:
        print("Fixed show dates from the listing / ticket page: " + "; ".join(moved))
    if drop:
        print("Dropped shows that already happened (listed under the wrong year): "
              + ", ".join(f'{e.get("artist")} ({e.get("date")})' for e in drop))
    return [e for e in events if e not in drop]


# Free nights (often "FREE w/ RSVP" on CTRL Room's Speakeasy pages) must be
# marked free, or they show the promoter discount code and resale links.
# detect_free_shows() reads the ticket page of each show at a promo-code
# venue: a $0 schema.org price, or "free w/ RSVP", marks it free.
_FREE_RSVP = re.compile(r"\bfree\s*(?:w/|with|w\.)?\s*(?:an?\s+)?rsvp\b|\brsvp\s+(?:for\s+)?free\b", re.I)
_OFFER_PRICE = re.compile(r'"(?:price|lowPrice|highPrice)"\s*:\s*"?(\d+(?:\.\d+)?)')


def page_says_free(page):
    if not page:
        return False
    prices = [float(p) for p in _OFFER_PRICE.findall(page)]
    if prices and all(p == 0 for p in prices):
        return True
    return bool(_FREE_RSVP.search(html.unescape(re.sub(r"<[^>]+>", " ", page))))


def detect_free_shows(events):
    today = date.today().isoformat()
    todo = [e for e in events if e.get("venue") in PROMO_CODES and (e.get("date") or "") >= today
            and e.get("free") is not True and e.get("direct") and not _is_index_url(e["direct"])]
    with ThreadPoolExecutor(OG_FETCH_WORKERS) as pool:
        pages = list(pool.map(lambda e: fetch_html(e["direct"])[0], todo))
    found = [e for e, page in zip(todo, pages) if page_says_free(page)]
    for e in found:
        e["free"] = True
    if found:
        print("Marked free from their ticket pages: " + ", ".join(f'{e["artist"]} ({e["date"]})' for e in found))


# Corrections the site owner made by hand (e.g. a show moved), applied on
# every run so research reading stale listings can't undo them. Each entry
# matches a show by venue, a lowercase piece of its name and its old date,
# and sets the given fields.
OWNER_CORRECTIONS = [
    # HEYZ at Deep Ellum Art Co moved from Dec 4, 2026 to Jan 8, 2027 (per its Opendate page).
    {"venue": "deepellumartco", "name": "heyz", "date": "2026-12-04",
     "set": {"date": "2027-01-08", "direct": "https://app.opendate.io/e/heyz-december-04-2026-747723"}},
    # Submersion (A Hundred Drums & Shanghai Doom) sells on Ticketleap; this is the
    # show's own page (the shorter /submersion page is Mosher's older series page,
    # with a July flyer). The flyer pass takes its flyer from this page.
    {"venue": "greenelephant", "name": "submersion", "date": "2026-12-11",
     "set": {"direct": "https://events.ticketleap.com/tickets/mosher-events/submersion-a-hundred-drums-shanghai-doom",
             # The flyer, from the owner (Ticketleap's page only shares an old one).
             "image": "img/flyers/submersion-2026-12-11.jpg", "focus": "50% 50%"}},
]


# Shows the site owner confirmed that research hasn't found (yet). Each is
# added on every run unless a listing for the same act, venue and night
# already exists -- then the found listing (with its real link and flyer)
# is kept. Past ones drop off with the rest.
OWNER_ADDITIONS = [
    {"artist": "All Girls All House Vol. 5", "venue": "ctrlroom", "date": "2026-12-11", "time": "10:00 PM",
     "genre": "House", "direct": "https://spkeasy.com/CTRL-Room-Dallas/All-Girls-All-House-Vol.-5-at-CTRL-Room-12.11.26?eid=EVE-9GTBCL", "image": None, "free": True},  # FREE RSVP on its Speakeasy page
    # Project: Reset at Sounders, Jan 1 & 2 2027: free RSVP on Oazis, 18+; lineups and flyer from Sounders' post
    # (the flyer is saved in the repo, so flyer passes keep it).
    {"artist": "Project: Reset (Day 1) ft. Rave Ref, LVNACY, CETTE, Blitz", "venue": "sounders", "date": "2027-01-01", "time": "10:00 PM - 2:00 AM",
     "genre": "Dubstep", "genre2": "Bass", "direct": "https://oazis.app/en/event/project-reset", "image": "img/flyers/project-reset-2027-01.jpg", "focus": "50% 50%", "free": True},
    {"artist": "Project: Reset (Day 2) ft. Third Lion, Reckless Ryan", "venue": "sounders", "date": "2027-01-02", "time": "10:00 PM - 2:00 AM",
     "genre": "Dubstep", "genre2": "Bass", "direct": "https://oazis.app/en/event/project-reset-dallas", "image": "img/flyers/project-reset-2027-01.jpg", "focus": "50% 50%", "free": True},
]


def apply_owner_additions(events):
    for show in OWNER_ADDITIONS:
        if any(are_duplicate_events(show, e, set()) or (e.get("venue") == show["venue"] and e.get("date") == show["date"]
               and _show_words(show["artist"]) <= _show_words(e.get("artist"))) for e in events):
            continue
        events.append(dict(show))
        print(f'Owner addition: {show["artist"]} ({show["venue"]}, {show["date"]})')


def apply_owner_corrections(events):
    for fix in OWNER_CORRECTIONS:
        for e in events:
            if (e.get("venue") == fix["venue"] and e.get("date") == fix["date"]
                    and fix["name"] in (e.get("artist") or "").lower()):
                e.update(fix["set"])
                e["owner_corrected"] = True  # verify_event_dates() leaves it alone
                print(f'Owner correction: {e.get("artist")} -> {fix["set"]}')


# Venues whose own website has a page per show (with its promo image):
# each show links to that page, found by matching the show's name against
# the links on the venue's site; the flyer pass then takes the page's image.
# A show with no page there links to the venue's site, never a listing site.
VENUE_SITE_PAGES = {
    "shyboy": {
        "base": "https://shyboyhifi.com",
        "listings": ["https://shyboyhifi.com/", "https://shyboyhifi.com/events",
                     "https://shyboyhifi.com/calendar"],
        "fallback": "https://shyboyhifi.com/",
    },
}
_SITE_NAV = {"", "about", "contact", "menu", "events", "calendar", "privacy", "terms", "shop",
             "reservations", "faq", "press", "visit", "home", "careers", "gallery"}


def site_event_links(page, base):
    """Links on a venue page that point to one of its own sub-pages."""
    host = urlparse(base).netloc.replace("www.", "")
    links = []
    for href in re.findall(r'href=["\']([^"\'#]+)', html.unescape(page or "")):
        url = urljoin(base + "/", href).split("?")[0].rstrip("/")
        parts = urlparse(url)
        if parts.netloc.replace("www.", "") != host:
            continue
        if parts.path.strip("/").split("/")[-1].lower() in _SITE_NAV:
            continue
        if url not in links:
            links.append(url)
    return links


def page_for_show(links, artist):
    """The one link whose last path segment names this show, else None."""
    want = _show_words(artist)
    if not want:
        return None
    scored = []
    for url in links:
        slug = urlparse(url).path.rstrip("/").rsplit("/", 1)[-1]
        words = _show_words(slug.replace("-", " "))
        scored.append((len(want & words) / len(want), url))
    best = max((s for s, _ in scored), default=0)
    hits = [u for s, u in scored if s == best and s >= 0.75]
    return hits[0] if len(hits) == 1 else None


def fix_site_links(events):
    today = date.today().isoformat()
    for venue, rules in VENUE_SITE_PAGES.items():
        shows = [e for e in events if e.get("venue") == venue and (e.get("date") or "") >= today]
        host = urlparse(rules["base"]).netloc.replace("www.", "")
        todo = [e for e in shows if host not in (e.get("direct") or "")
                or (e.get("direct") or "").rstrip("/") == rules["base"]]
        if not todo:
            continue
        with ThreadPoolExecutor(OG_FETCH_WORKERS) as pool:
            pages = list(pool.map(lambda u: fetch_html(u)[0], rules["listings"]))
        links = list(dict.fromkeys(u for p in pages if p for u in site_event_links(p, rules["base"])))
        found = 0
        for e in todo:
            url = page_for_show(links, e.get("artist"))
            if url:
                found += 1
                if url != e.get("direct") and not is_acceptable_flyer(e, e.get("image"), set()):
                    e["image"] = None  # the flyer pass takes the venue page's own image
            e["direct"] = url or rules["fallback"]
        print(f"{VENUES[venue]['name']} links: {len(links)} pages on its site; {found} of {len(todo)} show(s) "
              f"linked to their own page, the rest to the venue's site.")


# Shyboy has no page per show, but its homepage shows each night's flyer next
# to the night's name. fill_site_flyers() gives a show without a flyer the
# image right before its name there (cards put the image above the title),
# else just after it. An image claimed by two shows is used for neither.
_PAGE_IMAGE = re.compile(r'https?://[^\s"\'<>]+?\.(?:jpe?g|png|webp|avif)(?:\?[^\s"\'<>]*)?', re.I)


def _headline_words(artist):
    first = re.split(r"\s*(?:\||\+|&|,|:|\(|\s[-–—]\s)\s*|\s+(?:b2b|w/|with|ft\.?|feat\.?|presents)\s+",
                     artist or "", maxsplit=1, flags=re.I)[0]
    return re.findall(r"[A-Za-z0-9]+", unicodedata.normalize("NFKD", first).encode("ascii", "ignore").decode())


def site_flyer(page, artist, skip):
    words = _headline_words(artist)
    if not words or len("".join(words)) < 4:
        return None
    # The name as it appears on the page, allowing tags / punctuation between words.
    name = re.compile(r"(?:\W|<[^>]*>)+".join(re.escape(w) for w in words), re.I)
    images = [(m.start(), m.group(0)) for m in _PAGE_IMAGE.finditer(page)
              if m.group(0).split("?")[0] not in skip]
    for hit in name.finditer(page):
        before = [(pos, url) for pos, url in images if hit.start() - 2500 < pos < hit.start()]
        after = [(pos, url) for pos, url in images if hit.end() < pos < hit.end() + 1500]
        if before:
            return max(before)[1]
        if after:
            return min(after)[1]
    return None


def fill_site_flyers(events, venue_images):
    generic = set(venue_images.values())
    skip = {u.split("?")[0] for u in generic if u}
    for venue, rules in VENUE_SITE_PAGES.items():
        todo = [e for e in events if e.get("venue") == venue and e.get("date") and needs_flyer(e, generic)]
        if not todo:
            continue
        with ThreadPoolExecutor(OG_FETCH_WORKERS) as pool:
            page = "\n".join(p for p, _ in pool.map(fetch_html, rules["listings"]) if p)
        page = html.unescape(page).replace("\\/", "/")
        picks = {id(e): site_flyer(page, e.get("artist"), skip) for e in todo}
        counts = {}
        for url in picks.values():
            if url:
                counts[url] = counts.get(url, 0) + 1
        found = 0
        for e in todo:
            url = picks[id(e)]
            if url and counts[url] == 1 and is_acceptable_flyer(e, url, generic):
                e["image"] = url
                found += 1
        print(f"{VENUES[venue]['name']} flyers: found {found} of {len(todo)} on its own pages.")


# A logo that's dark artwork on a transparent background disappears on the
# cards' black image box. readable_venue_logos() saves a copy of such a logo
# on a light square in the repo (img/venues/) and the site shows that copy.
VENUE_LOGO_DIR = "img/venues"
# Logos that bring their own dark plate with light lettering (CTRL Room's
# black box with white type): their copy goes on black, not a light square,
# so the card reads as one black tile.
LOGOS_ON_BLACK = {"ctrlroom"}


def readable_logo(key, url):
    try:
        import cv2
        import numpy as np
    except ImportError:
        return None
    rel = f"{VENUE_LOGO_DIR}/{key}-{hashlib.sha1(url.encode()).hexdigest()[:8]}.png"
    if os.path.exists(os.path.join(SCRIPT_DIR, rel)):
        return rel
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=OG_FETCH_TIMEOUT) as resp:
            raw = resp.read(FACE_IMAGE_MAX_BYTES)
        img = cv2.imdecode(np.frombuffer(raw, np.uint8), cv2.IMREAD_UNCHANGED)
    except Exception as exc:
        print(f"Venue logo: could not load {url}: {exc}", file=sys.stderr)
        return None
    if img is None or img.ndim != 3 or img.shape[2] != 4:
        return None  # no transparency: it brings its own background
    alpha = img[:, :, 3].astype(float) / 255
    shown = alpha > 0.15
    if shown.mean() < 0.01:
        return None
    luminance = (0.114 * img[:, :, 0] + 0.587 * img[:, :, 1] + 0.299 * img[:, :, 2])[shown].mean()
    if luminance > 110:
        return None  # light artwork: fine on black
    h, w = img.shape[:2]
    side = int(max(h, w) * 1.3)
    shade = 0 if key in LOGOS_ON_BLACK else 244  # black, else a near-white square
    canvas = np.full((side, side, 3), shade, np.float64)
    y, x = (side - h) // 2, (side - w) // 2
    region = canvas[y:y + h, x:x + w]
    canvas[y:y + h, x:x + w] = region * (1 - alpha[..., None]) + img[:, :, :3] * alpha[..., None]
    os.makedirs(os.path.join(SCRIPT_DIR, VENUE_LOGO_DIR), exist_ok=True)
    cv2.imwrite(os.path.join(SCRIPT_DIR, rel), canvas.astype(np.uint8))
    print(f"Venue logo: {key} is dark on transparent; saved a {'black' if shade == 0 else 'light'}-backed copy ({rel}).")
    return rel


def readable_venue_logos(venue_images):
    """{original logo URL: repo copy to show instead} for dark transparent logos."""
    out = {}
    for key, url in venue_images.items():
        if (url or "").startswith("http"):
            rel = readable_logo(key, url)
            if rel:
                out[url] = rel
    return out


GENRE_LOOKUP_SYSTEM_PROMPT = f"""You classify electronic music acts playing in Dallas-Fort Worth.
For each numbered act, decide which of these genres describe what they play NOW -- ONE, or TWO
when the act genuinely plays both in their current sets (main one first):
{", ".join(MAIN_GENRES)}.

Be analytical: search the artist and weigh their releases, tour billing and DJ sets from roughly the
last two years over older hits or how they were known years ago. Use the event name for context
(e.g. a "(DJ Set)" or a festival lineup). Give a second genre only when it's a real, regular part
of their sets (e.g. a dubstep act that also plays a lot of wider bass music: Dubstep, Bass) -- most
acts get one. Answer with genres from the list exactly as written.

Your final message must contain ONLY a JSON object between <genres_json> and </genres_json>:
<genres_json>{{"results": [{{"i": 0, "genres": ["Dubstep", "Bass"]}}, {{"i": 1, "genres": ["House"]}}]}}</genres_json>
Keep it compact (no indentation)."""


def run_genre_lookup(client, events_vague):
    """Dedicated pass for events whose research label was too vague to map
    (e.g. "Electronic / Electropop"). Returns {index: genre}; None on failure."""
    if not events_vague:
        return {}
    listing = "\n".join(
        f'{i}. "{e["artist"]}" at {VENUES.get(e["venue"], {}).get("name", e["venue"])}, {e.get("date")}'
        f' (research labeled it "{e.get("genre")}")'
        for i, e in enumerate(events_vague)
    )
    messages = [{"role": "user", "content": f"Classify these {len(events_vague)} acts:\n\n{listing}"}]
    tools = [{"type": "web_search_20250305", "name": "web_search", "max_uses": min(30, len(events_vague) * 3)}]
    for _ in range(8):
        try:
            response = tracked_create(
                "genre_lookup",
                client,
                model=MODEL,
                max_tokens=MAX_TOKENS_PER_TURN,
                output_config={"effort": RESEARCH_EFFORT},
                system=GENRE_LOOKUP_SYSTEM_PROMPT,
                messages=messages,
                tools=tools,
                cache_control={"type": "ephemeral"},
            )
        except Exception as exc:
            print(f"Genre lookup pass hit an API error, skipping (non-fatal): {exc}", file=sys.stderr)
            return None
        if response.stop_reason == "pause_turn":
            messages.append({"role": "assistant", "content": response.content})
            continue
        text = "".join(b.text for b in response.content if getattr(b, "type", None) == "text")
        match = re.search(r"<genres_json>(.*?)</genres_json>", text, re.S)
        if not match:
            print("Genre lookup pass did not return a parseable result, skipping (non-fatal).", file=sys.stderr)
            return None
        try:
            parsed = json.loads(match.group(1).strip())
        except Exception as exc:
            print(f"Genre lookup pass returned invalid JSON, skipping (non-fatal): {exc}", file=sys.stderr)
            return None
        out = {}
        for r in parsed.get("results", []):
            gs = r.get("genres") or ([r["genre"]] if r.get("genre") else [])
            gs = [g for g in gs if g in MAIN_GENRES][:MAX_GENRES]
            if isinstance(r.get("i"), int) and gs:
                out[r["i"]] = gs
        return out
    print("Genre lookup pass exceeded max turns, skipping (non-fatal).", file=sys.stderr)
    return None


IMAGE_LOOKUP_SYSTEM_PROMPT = """You find the official promotional flyer image for specific
events. For each numbered event, use web_fetch on its ticket URL (and the venue's own event page
if needed) and return the URL of THAT event's flyer/artwork image, copied exactly from the fetched
content -- never constructed or guessed. Eventim / SeeTickets shows (wl.eventim.us/event/<name>/<id>)
host their flyer at https://cdn.vor.us/event/<id>/... using the same numeric <id>. Never return a
venue logo, a generic site banner, or another event's image; use null if you can't find the real one.

Your final message must contain ONLY a JSON object between <images_json> and </images_json>:
<images_json>{"results": [{"i": 0, "image": "https://... or null"}]}</images_json>
Keep it compact (no indentation)."""


def run_image_lookup(client, events_missing):
    """Dedicated pass, using the model's web_fetch (which can read ticket pages
    that block plain scripted requests), for event flyers fill_event_images()
    couldn't find. Returns {index: image url}; failures are non-fatal."""
    if not events_missing:
        return {}
    listing = "\n".join(
        f'{i}. "{e["artist"]}" at {VENUES.get(e["venue"], {}).get("name", e["venue"])}, {e.get("date")} -- {e.get("direct")}'
        for i, e in enumerate(events_missing)
    )
    messages = [{"role": "user", "content": f"Find the flyer image for these {len(events_missing)} events:\n\n{listing}"}]
    tools = [
        {"type": "web_search_20250305", "name": "web_search", "max_uses": 20},
        {"type": "web_fetch_20250910", "name": "web_fetch", "max_uses": min(80, len(events_missing) * 2 + 10), "max_content_tokens": 6000},
    ]
    accumulated_text = ""
    for _ in range(10):
        try:
            response = tracked_create(
                "image_lookup",
                client,
                model=MODEL,
                max_tokens=MAX_TOKENS_PER_TURN,
                output_config={"effort": LOOKUP_EFFORT},
                system=IMAGE_LOOKUP_SYSTEM_PROMPT,
                messages=messages,
                tools=tools,
                cache_control={"type": "ephemeral"},
            )
        except Exception as exc:
            print(f"Image lookup pass hit an API error, skipping (non-fatal): {exc}", file=sys.stderr)
            return None
        turn_text = "".join(b.text for b in response.content if getattr(b, "type", None) == "text")
        if response.stop_reason == "pause_turn":
            messages.append({"role": "assistant", "content": response.content})
            continue
        if response.stop_reason == "max_tokens":
            accumulated_text += turn_text
            messages.append({"role": "assistant", "content": response.content})
            messages.append({"role": "user", "content": (
                "Continue exactly where you left off without repeating anything, and still end "
                "with the closing </images_json> tag once complete."
            )})
            continue
        match = re.search(r"<images_json>(.*?)</images_json>", accumulated_text + turn_text, re.S)
        if not match:
            print("Image lookup pass did not return a parseable result, skipping (non-fatal).", file=sys.stderr)
            return None
        try:
            parsed = json.loads(match.group(1).strip())
        except Exception as exc:
            print(f"Image lookup pass returned invalid JSON, skipping (non-fatal): {exc}", file=sys.stderr)
            return None
        return {r["i"]: r["image"] for r in parsed.get("results", []) if isinstance(r.get("i"), int) and r.get("image")}
    print("Image lookup pass exceeded max turns, skipping (non-fatal).", file=sys.stderr)
    return None


_WEEKDAY = re.compile(r"monday|tuesday|wednesday|thursday|friday|saturday|sunday", re.I)


def drop_undated_non_weekly(events):
    """An event without a date is shown as a weekly series ("SUNDAYS · 10 PM"),
    so its "recurring" text must name the day(s) it runs. Drop undated
    listings that don't (e.g. a series research found but couldn't date,
    "dates announced via Sounders news") instead of showing them wrong."""
    kept, dropped = [], []
    for e in events:
        weekly = bool(_WEEKDAY.search(e.get("recurring") or ""))
        (kept if e.get("date") or weekly else dropped).append(e)
    if dropped:
        print("Dropped undated, non-weekly listing(s): " + "; ".join(
            f'{e.get("artist")} ({e.get("venue")})' for e in dropped), file=sys.stderr)
    return kept


def current_venue_images():
    """{venue key: image} as currently written in events.js."""
    images = {}
    try:
        with open(OUTPUT_PATH, encoding="utf-8") as f:
            for m in re.finditer(r'^\s*"(\w+)": \{.*?\bimage: ("(?:[^"\\]|\\.)*"|null)', f.read(), re.M):
                if m.group(2) != "null":
                    images[m.group(1)] = json.loads(m.group(2))
    except OSError:
        pass
    return images


def write_outputs(data, today_str):
    copies = dict(data.get("logo_copies") or {})
    copies.update(readable_venue_logos(data.get("venue_images") or {}))
    data["logo_copies"] = copies
    with open(OUTPUT_PATH, "w", encoding="utf-8") as f:
        f.write(build_events_js(data))
    with open(EVENTS_DATA_PATH, "w", encoding="utf-8") as f:
        json.dump(
            {"last_updated": data.get("last_updated", today_str), "events": data["events"],
             "logo_copies": data.get("logo_copies") or {}},
            f,
            ensure_ascii=False,
            indent=None,
        )


def maintenance_only(client):
    """--maintenance: on the saved events (no research), fix ticket links
    that aren't the venue's own (fix_direct_links) and work out the card crop
    for any flyer that needs it (one small API call per new flyer)."""
    with open(EVENTS_DATA_PATH, encoding="utf-8") as f:
        saved = json.load(f)
    copies = saved.get("logo_copies") or {}
    back = {v: k for k, v in copies.items()}  # events.js shows the copies; work with the originals
    venue_images = {k: back.get(v, v) for k, v in (current_venue_images() or VENUE_FALLBACK_IMAGES).items()}
    data = {"last_updated": saved.get("last_updated"), "events": saved["events"],
            "venue_images": heal_venue_logos(venue_images), "logo_copies": copies}
    fix_direct_links(data["events"])
    fix_site_links(data["events"])
    fix_post_links(data["events"])
    apply_owner_additions(data["events"])
    apply_owner_corrections(data["events"])
    data["events"] = verify_event_dates(data["events"], filed=True)
    detect_free_shows(data["events"])
    data["events"] = dedupe_events(data["events"], set(data["venue_images"].values()))
    fill_site_flyers(data["events"], data["venue_images"])
    fill_event_images(data["events"], data["venue_images"])  # free page reads only, no API
    fill_focus(client, data["events"], data["venue_images"])
    print_usage_summary()
    write_outputs(data, date.today().isoformat())


def main():
    api_key = os.environ.get("ANTHROPIC_API_KEY")
    if not api_key:
        print("ANTHROPIC_API_KEY is not set", file=sys.stderr)
        sys.exit(1)

    client = anthropic.Anthropic(api_key=api_key)
    if "--maintenance" in sys.argv[1:]:
        maintenance_only(client)
        return
    data = run_research(client)

    if not data.get("events"):
        print("No events returned, refusing to overwrite events.js with an empty file", file=sys.stderr)
        sys.exit(1)

    today_str = date.today().isoformat()
    previous_events = load_previous_events()
    data["events"] = merge_with_previous(data["events"], previous_events, today_str)
    data["events"] = combine_fixed_weekly(data["events"])
    data["events"] = drop_undated_non_weekly(data["events"])
    fix_direct_links(data["events"])
    fix_site_links(data["events"])
    fix_post_links(data["events"])
    apply_owner_additions(data["events"])
    apply_owner_corrections(data["events"])
    data["events"] = verify_event_dates(data["events"], filed=False)
    detect_free_shows(data["events"])
    data["events"] = file_late_shows_under_night_before(data["events"])
    data["venue_images"] = heal_venue_logos(venue_logo_images())
    try:
        with open(EVENTS_DATA_PATH, encoding="utf-8") as f:
            data["logo_copies"] = json.load(f).get("logo_copies") or {}
    except (OSError, ValueError):
        data["logo_copies"] = {}
    fill_site_flyers(data["events"], data["venue_images"])
    missing = fill_event_images(data["events"], data["venue_images"])
    skipped = [e for e in missing if checked_recently(e, "image_checked", IMAGE_LOOKUP_RECHECK_DAYS, today_str)]
    missing = [e for e in missing if not checked_recently(e, "image_checked", IMAGE_LOOKUP_RECHECK_DAYS, today_str)]
    if skipped:
        print(f"Skipping image lookup for {len(skipped)} event(s) already searched in the last {IMAGE_LOOKUP_RECHECK_DAYS} days.")
    if missing:
        print(f"Running dedicated image lookup pass for {len(missing)} event(s) still missing a flyer...")
        generic = set(data["venue_images"].values())
        found = 0
        results = run_image_lookup(client, missing)
        if results is None:
            results = {}
            missing = []  # pass failed: don't mark these as checked
        for i, img in results.items():
            if 0 <= i < len(missing) and is_acceptable_flyer(missing[i], img, generic):
                missing[i]["image"] = img
                found += 1
        for e in missing:
            if not e.get("image"):
                e["image_checked"] = today_str
        print(f"Image lookup pass found {found} of {len(missing)} missing flyer(s).")
    fill_focus(client, data["events"], data["venue_images"])
    data["events"] = dedupe_events(data["events"], set(data["venue_images"].values()))
    # Genres: hand overrides win; vague research labels get a dedicated,
    # artist-by-artist check instead of a blind default; everything else maps
    # to its main genre.
    vague = [
        e for e in data["events"]
        if not override_genre(e.get("artist")) and specific_genre(e.get("genre")) is None
    ]
    # Shows that have only ever had one genre get reviewed for a second one,
    # a batch per run (it's a web search per act).
    review = [
        e for e in data["events"]
        if e not in vague and e.get("date") and not override_genre(e.get("artist"))
        and len(main_genres(genre_label(e) or e.get("genre"))) < 2 and not e.get("genres_checked")
    ][:GENRE_REVIEW_BATCH]
    checks = vague + review
    if checks:
        print(f"Running genre lookup for {len(vague)} vague label(s) and {len(review)} one-genre show(s)...")
        results = run_genre_lookup(client, checks)
        for i, genres in (results or {}).items():
            if 0 <= i < len(checks):
                checks[i]["genre"] = " / ".join(genres)
                checks[i].pop("genre2", None)  # the lookup's answer replaces both
        if results is not None:
            for e in checks:
                e["genres_checked"] = today_str
    for e in data["events"]:
        set_genres(e, override_genre(e.get("artist")) or main_genres(genre_label(e) if e.get("genre2") else e.get("genre")))

    cutoff_str = (date.today() + timedelta(days=STUBHUB_LOOKUP_WINDOW_DAYS)).isoformat()
    needs_lookup = [
        e for e in data["events"]
        if not e.get("stubhub") and e.get("date") and today_str <= e["date"] <= cutoff_str
        and e.get("free") is not True
        and e.get("venue") not in NO_RESALE_VENUES
        and not checked_recently(e, "stubhub_checked", STUBHUB_RECHECK_DAYS, today_str)
    ]
    recently_checked = sum(
        1 for e in data["events"]
        if not e.get("stubhub") and checked_recently(e, "stubhub_checked", STUBHUB_RECHECK_DAYS, today_str)
    )
    if recently_checked:
        print(f"Skipping StubHub lookup for {recently_checked} event(s) already searched in the last {STUBHUB_RECHECK_DAYS} days.")
    if needs_lookup:
        print(
            f"Running dedicated StubHub lookup pass for {len(needs_lookup)} event(s) within "
            f"{STUBHUB_LOOKUP_WINDOW_DAYS} days..."
        )
        results = run_stubhub_lookup(client, needs_lookup)
        if results is None:
            results = {}
            needs_lookup = []  # pass failed: don't mark these as checked
        for i, url in results.items():
            if 0 <= i < len(needs_lookup):
                needs_lookup[i]["stubhub"] = url
        for e in needs_lookup:
            if not e.get("stubhub"):
                e["stubhub_checked"] = today_str
        found = sum(1 for e in needs_lookup if e.get("stubhub"))
        print(f"StubHub lookup pass found {found} link(s) out of {len(needs_lookup)} near-term event(s) checked.")

    write_outputs(data, today_str)
    print(f"Wrote {len(data['events'])} events to {OUTPUT_PATH}")
    print_usage_summary()


if __name__ == "__main__":
    main()
