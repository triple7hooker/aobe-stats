"""NHL public-feed adapter for the AOBE Live Sports pipe.

Dec 29, 2026 — the pipe's second catcher, built for the
NHL's own public feed (api-web.nhle.com), the same free
feed the NHL's own site and apps run on. No key, no vendor,
no resale: these rows power AOBE's own pages only, exactly
like the ESPN adapter's.

Why a second adapter instead of an espn_feed registry
entry: the feed is a different shape (a flat `games` list,
gameState vocabulary FUT/PRE/LIVE/CRIT/OFF, period +
clock objects) and a different source. espn_feed's doctrine
still holds here, unchanged:

* BROWSER USER-AGENT, ALWAYS — the transport is
  espn_feed.fetch_json itself, so the UA discipline and
  the ledger's reason vocabulary are shared, not copied.

* PARSERS ARE PROVEN AGAINST CAPTURED PAYLOADS. The parse
  functions below are pure (payload in, rows out) and are
  exercised against real payloads captured from the live
  feed on Dec 29, 2026. A payload shape this module does
  not recognize parses to an empty list — a named zero for
  the caller's ledger, never an exception and never
  invented rows.

* NAMES COME FROM THE FEED. The score payload prints only
  each team's nickname ("Blue Jackets"); the full name
  ("Columbus Blue Jackets") is the standings payload's
  teamName, joined here by abbreviation from the SAME
  official feed. When the standings pull has not landed,
  the nickname the score feed itself printed is the name —
  the feed's own word for the team, never a guess.

SCOPE (Dec 29, 2026, Randy's lean order): scores only.
This adapter knows the scoreboard and the standings name
index — no gamecenter, no player layer. pipe.py keeps NHL
out of the grid / bundle / live-landing machinery (those
layers key on espn_feed.LEAGUES, and their builders speak
football/basketball), so an NHL row's whole job today is
the score line: teams, status, score, period and clock.
"""

import time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import espn_feed

BASE = "https://api-web.nhle.com/v1"

# This adapter's league registry, shaped like espn_feed's
# (pipe.py merges the two for its league/sport maps and
# its scores-ingest cycle). `family` is the provider sport
# that owns the league — the same derivation pipe.py runs
# over espn_feed.LEAGUES.
LEAGUES = {
    "NHL": {"family": "hockey"},
}

# The feed's gameState vocabulary -> the pipe's status
# vocabulary (espn_feed's _STATE_MAP is the same three
# words). PRE is the dressed pregame state — the game has
# not started, so it is upcoming, exactly ESPN's "pre".
# CRIT is the feed's late-game critical state — still live.
# A state outside this map is a shape this adapter does
# not recognize: the game is skipped, never guessed at.
_STATE_MAP = {"FUT": "upcoming", "PRE": "upcoming",
              "LIVE": "live", "CRIT": "live", "OFF": "final"}

_DENVER = ZoneInfo("America/Denver")
_ORDINALS = {1: "1st", 2: "2nd", 3: "3rd"}

# The transport seam is espn_feed's: one opener, one
# browser UA, one reason vocabulary, and the check suites'
# set_opener swap drives this adapter too.
fetch_json = espn_feed.fetch_json


def scoreboard_url(league, day_iso):
    """The day's scoreboard for one league. `day_iso` is
    the Denver slate day (YYYY-MM-DD); the feed keys its
    score payload by the games' own date, which for every
    NHL venue is that same Denver day."""
    return f"{BASE}/score/{day_iso}"


def standings_url():
    """The current standings — read here ONLY for the team
    name index (parse_standings_names). No standings table
    is served from this layer today."""
    return f"{BASE}/standings/now"


def parse_standings_names(payload):
    """Standings payload -> {abbrev: full team name} from
    the feed's own teamName ("Columbus Blue Jackets").
    {} for a payload without the standings shape."""
    out = {}
    if not isinstance(payload, dict):
        return out
    for row in payload.get("standings") or []:
        if not isinstance(row, dict):
            continue
        abbr = (row.get("teamAbbrev") or {}).get("default")
        name = (row.get("teamName") or {}).get("default")
        if abbr and name:
            out[abbr] = name
    return out


# The name index: one standings pull per Denver day, cached
# in process (the pipe's own team lists run on the same
# once-a-day appetite — see pipe._team_index). A failed or
# empty pull is cached for a shorter spell so a down feed
# is retried within the hour instead of on every scores
# cycle, and the scores ingest meanwhile serves the
# nicknames the score feed printed.
_NAMES_CACHE = {"day": None, "names": {}, "at": 0.0}
_NAMES_RETRY_S = 1800.0


def team_names(day_iso, now=None):
    """{abbrev: full name} for the day, from the standings
    payload — or {} when the pull fails or answers empty
    (the caller then falls back to the score feed's own
    nicknames). Never raises."""
    now = time.time() if now is None else float(now)
    cached = _NAMES_CACHE
    if cached["day"] == day_iso and (
            cached["names"]
            or now - cached["at"] < _NAMES_RETRY_S):
        return cached["names"]
    payload, _err = fetch_json(standings_url())
    names = parse_standings_names(payload) \
        if payload is not None else {}
    _NAMES_CACHE.update({"day": day_iso, "names": names,
                         "at": now})
    return names


def _team_name(team, names):
    """One side's display name: the standings' full name
    when the index has the abbreviation, else the nickname
    the score feed itself printed. "" when the feed printed
    neither — the caller skips such a game, as every parser
    in this pipe does with a nameless side."""
    abbr = team.get("abbrev") or ""
    if names and abbr in names:
        return names[abbr]
    return (team.get("name") or {}).get("default") or ""


def _start_detail(start_ts, slate_day):
    """An upcoming game's detail in the site's house style
    (apisports.fmt_start_detail's words, re-derived here
    from the feed's own start stamp so this adapter keeps
    no second dependency): "Today 5:00 PM MT" on the slate
    day, "Tomorrow ..." the day after, else the weekday.
    slate_day is the payload's own currentDate — the day
    the caller asked the feed for."""
    if start_ts is None:
        return ""
    dt = datetime.fromtimestamp(start_ts, tz=_DENVER)
    text = dt.strftime("%-I:%M %p")
    try:
        asked = datetime.strptime(
            slate_day, "%Y-%m-%d").date()
    except (TypeError, ValueError):
        asked = None
    if asked is not None and dt.date() == asked:
        return f"Today {text} MT"
    if asked is not None and dt.date() == asked + timedelta(
            days=1):
        return f"Tomorrow {text} MT"
    return f"{dt.strftime('%a')} {text} MT"


def _live_detail(game):
    """A live game's detail from its period + clock
    objects, in the house style the mock slate established
    for hockey ("2nd Period · 8:44"). The clock the feed
    prints is time REMAINING in the period. An intermission
    says so; overtime and the shootout name themselves. A
    live game whose period/clock the feed has not printed
    yet reads plainly "Live" — the state is the feed's, the
    missing clock is not invented."""
    clock = game.get("clock") or {}
    if clock.get("inIntermission"):
        return "Intermission"
    desc = game.get("periodDescriptor") or {}
    ptype = desc.get("periodType") or ""
    remaining = clock.get("timeRemaining") or ""
    if ptype == "SO":
        return "Shootout"
    if ptype == "OT":
        return f"OT · {remaining}" if remaining else "OT"
    number = desc.get("number") or game.get("period")
    ordinal = _ORDINALS.get(number)
    if ordinal and remaining:
        return f"{ordinal} Period · {remaining}"
    return "Live"


def _final_detail(game):
    """A final's detail from the feed's own outcome stamp:
    regulation is a plain "Final"; an overtime or shootout
    finish says which, from gameOutcome.lastPeriodType."""
    last = (game.get("gameOutcome") or {}).get(
        "lastPeriodType") or ""
    if last == "OT":
        return "Final · OT"
    if last == "SO":
        return "Final · SO"
    return "Final"


def parse_scoreboard(payload, league, names=None):
    """Score payload -> pipe score rows, one per game:

        {vendor_game_id, home_name, away_name, home_abbr,
         away_abbr, home_score, away_score, status, detail,
         start_ts}

    — espn_feed.parse_scoreboard's exact row shape, so the
    store, the overlay and the fallback slate read NHL rows
    the way they read any league's. `names` is the optional
    standings name index (team_names()); without it the
    feed's printed nicknames are the names. A game missing
    either team's name or abbreviation, or carrying a
    gameState outside the known vocabulary, is skipped —
    it cannot be matched or honestly shown. Scores stay
    None until the feed prints them. Returns [] for a
    payload with no usable games — the caller logs the
    zero; this function never invents.
    """
    rows = []
    if not isinstance(payload, dict):
        return rows
    slate_day = payload.get("currentDate") or ""
    for g in payload.get("games") or []:
        if not isinstance(g, dict):
            continue
        mapped = _STATE_MAP.get(g.get("gameState") or "")
        if mapped is None:
            continue
        sides = {}
        for key, side in (("awayTeam", "away"),
                          ("homeTeam", "home")):
            team = g.get(key) or {}
            name = _team_name(team, names)
            abbr = team.get("abbrev") or ""
            if not name or not abbr:
                sides = None
                break
            sides[side] = {
                "name": name, "abbr": abbr,
                "score": espn_feed._score(team.get("score")),
            }
        if sides is None:
            continue
        start_ts = espn_feed._parse_ts(g.get("startTimeUTC"))
        if mapped == "live":
            detail = _live_detail(g)
        elif mapped == "final":
            detail = _final_detail(g)
        else:
            detail = _start_detail(start_ts, slate_day)
            schedule_state = g.get("gameScheduleState") or ""
            if schedule_state == "PPD":
                detail = "Postponed"
            elif schedule_state == "SUSP":
                detail = "Suspended"
        rows.append({
            "vendor_game_id": str(g.get("id") or ""),
            "home_name": sides["home"]["name"],
            "away_name": sides["away"]["name"],
            "home_abbr": sides["home"]["abbr"],
            "away_abbr": sides["away"]["abbr"],
            "home_score": sides["home"]["score"],
            "away_score": sides["away"]["score"],
            "status": mapped,
            "detail": detail,
            "start_ts": start_ts,
        })
    return [r for r in rows if r["vendor_game_id"]]
