"""
AOBE Stats — The Odds API player-prop source (Dec 17, 2026).

Why this module exists: the API-Sports odds products the site
already pays for carry NO basketball player lines at all and only
mislabeled football fragments (proven by the live /admin/odds-
markets probe, Dec 17, 2026 — NBA/NCAAB payloads are team markets
only; the NFL payload's "rushing" market is rushing ATTEMPTS, which
the old parser would have served as rushing YARDS). The Odds API
(the-odds-api.com) is the dedicated prop source: real US-book
player lines (DraftKings / FanDuel / BetMGM) for the NBA and NFL.

What it does, and only that:

- Feeds the EXISTING props board. Lines come out in exactly the
  shape apisports.parse_player_prop_lines produces —
  {player-slug: [(market, stat, line)]} with the same market/stat
  labels and the same slugify — so board assembly and the Hawk
  math in provider.py never change. provider.py merges these
  lines over the vendor's (see merge_props) and the warmer asks
  for refreshes (see maybe_refresh); page views never call out.
- NBA (basketball_nba): player_points, player_rebounds,
  player_assists, player_threes.
- NFL (americanfootball_nfl): player_pass_yds, player_rush_yds,
  player_reception_yds, player_receptions. The Odds API also
  lists player_pass_tds / player_rush_tds, but the board has no
  stat label or history series for touchdown counts, so those
  markets are never requested (they would cost credits for
  lines no card could ever use).
- NCAAF (americanfootball_ncaaf): the same four markets as the
  NFL — added Dec 24, 2026, when a live probe proved PropLine
  carries full bowl-game player props (see LEAGUES below).
  The books name college teams school-only, which is what the
  Dec 24 additions to _teams_match are for.
- Line choice: per game + market, ONE bookmaker — draftkings,
  then fanduel, then betmgm, then the first book in the payload
  that offers the market. Within that book, the main line only:
  alternate points for the same player (when a book lists them
  in the same market) lose to the point whose Over/Under prices
  sit closest to the standard -110/-110.

FREE-TIER CREDIT DISCIPLINE (the free plan is 500 credits a
month, and this module treats them like they're Randy's money):

- One event-odds call costs len(markets) x len(regions) credits
  = 4 credits here (4 markets, regions=us). The events-list call
  is free at the vendor and is still cached for an hour.
- A durable monthly counter (guard_state store, api
  "__oddsapi__", one row per UTC month — the same store and
  pattern as the API-Sports budget mirror) stops ALL calls at
  MONTHLY_CREDIT_CAP = 450 for the month. The count is written
  through on every spend, before the request is even parsed:
  a call we made counts against us whether or not it answered.
- Cadence per game: only games starting within 24 hours, a
  refresh at most every REFRESH_S (2 hours) pregame, and no
  calls at all once the game is 15 minutes past its start.
  Fetched lines live in the durable store (api "oddsapi", one
  row per OUR game id) with their fetch timestamp, so a restart
  resumes both the lines and the cadence instead of re-buying
  them. A failed or empty fetch never overwrites good cached
  lines: the lines and their timestamp stay, only the cadence
  stamp moves.

DORMANCY: with THE_ODDS_API_KEY absent or empty the module is
fully dormant — no calls, no errors, merge_props returns the
vendor lines untouched and the board behaves exactly as it did
before this module existed.

PROPLINE BRIDGE (Dec 19, 2026): the Odds API free tier ran dry
mid-December (448/450 credits) with the reset not due until
Jan 1, so this module also speaks to PropLine
(api.prop-line.com), a free, Odds-API-shaped prop feed. When
PROPLINE_API_KEY is set in the environment, PropLine is the
ACTIVE provider — same endpoints, same payload shape, same
parser — and The Odds API path stays in place untouched as the
fallback for when the PropLine key is absent. Two differences
are handled explicitly:

- PropLine shards each market into many market objects per
  book (one per player, tagged main / alternate / milestone)
  where The Odds API sends one object per market.
  parse_event_props merges every same-key shard before line
  selection; _main_lines' Over/Under + real-point filter drops
  the milestone outcomes exactly as it drops alternates.
- PropLine's free tier is 1,000 REQUESTS per DAY, not credits
  per month. On the bridge, every HTTP call this module makes
  (the events list and each event-odds call) spends 1 from a
  durable daily counter (guard_state api "__propline__") with
  a hard stop at PROPLINE_DAILY_REQUEST_CAP = 1000. The Odds
  API path keeps its own monthly credit counter and 450 cap,
  unchanged.

SUPPLY PERMANENT FIX (Dec 22, 2026): twice (Dec 20, Dec 22)
the prop supply went silent for hours in a fresh process while
the vendor was healthy — every seam in this layer failed
quietly: store reads/writes swallowed their exceptions,
counter loads latched onto failed or corrupt reads for the
life of the process, a malformed durable row raised into a
caller that swallowed it, and no refusal logged anything. The
rules now: store failures are logged (PROPS SUPPLY SILENT
RISK) and latch a cooldown that leaves the in-memory mirrors
in charge; counter loads retry after a failed read and reset
loudly to a conservative count under a halved cap when the
stored count is corrupt; refresh refusals on the failure paths
log (throttled); and app.py's keeper carries a supply
watchdog that forces a refresh — inside the same budget caps
— when the board stays empty past its snapshot window while
fetches are due.

Nothing here ever derives a line from a player's averages or
invents one: a line exists only because a bookmaker published
it in a payload we fetched.
"""

import json
import os
import threading
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone

import apisports

BASE = "https://api.the-odds-api.com/v4"
PROPLINE_BASE = "https://api.prop-line.com/v1"
REGIONS = "us"
HTTP_TIMEOUT = 15

# Free-tier guardrails (see module docstring).
MONTHLY_CREDIT_CAP = 450     # of the free plan's 500 credits/month
PROPLINE_DAILY_REQUEST_CAP = 1000  # PropLine free tier: requests/day
REFRESH_S = 2 * 3600         # per-game refresh cadence, pregame (inside 6h of tip)
REFRESH_FAR_S = 8 * 3600     # Dec 19, 2026: cadence for games 6-24h out
REFRESH_NEAR_S = 6 * 3600    # inside this horizon the 2h cadence applies
WINDOW_S = 24 * 3600         # only games starting within a day
AFTER_START_S = 15 * 60      # no calls once a game is this far in
EVENTS_TTL_S = 3600          # events-list cache (the call is free)
MATCH_TOLERANCE_S = 3 * 3600  # commence time vs our start_ts
ATTEMPT_RETRY_S = 1800       # failed/no-match attempt throttle

# Odds API market key -> (market label, stat label). The labels
# are the board's existing vocabulary (apisports._PROP_MARKETS):
# a line only becomes a card when the player's history series
# carries the stat label, so any market without one is excluded.
NBA_MARKETS = {
    "player_points": ("Points", "Pts"),
    "player_rebounds": ("Rebounds", "Reb"),
    "player_assists": ("Assists", "Ast"),
    "player_threes": ("Threes", "3PT"),
}
NFL_MARKETS = {
    "player_pass_yds": ("Passing Yards", "Pass Yds"),
    "player_rush_yds": ("Rushing Yards", "Rush Yds"),
    "player_reception_yds": ("Receiving Yards", "Rec Yds"),
    "player_receptions": ("Receptions", "Rec"),
}

# Our league name -> (Odds API sport key, market map). NBA and
# NFL, and — Dec 24, 2026 — NCAAF: the old note under this map
# ("NCAAB/NCAAF player props barely exist at US books") is
# wrong for the PropLine bridge, whatever its truth for The
# Odds API. Verified live Dec 24, 2026 against PropLine
# itself: americanfootball_ncaaf carries 35 events, and both
# of the day's bowl games (Wyoming @ Tulane, San Diego State
# @ UNLV) carry full player-prop markets from 22-23 books,
# DraftKings and FanDuel included — the deployed
# parse_event_props reads 19 and 17 lines for 10 players per
# game out of those payloads. The market keys are the NFL
# four. On The Odds API leg (no PropLine key) an NCAAF event
# simply parses to no lines and the cache stays empty —
# harmless. NCAAB stays out: not probed, not claimed.
LEAGUES = {
    "NBA": ("basketball_nba", NBA_MARKETS),
    "NFL": ("americanfootball_nfl", NFL_MARKETS),
    "NCAAF": ("americanfootball_ncaaf", NFL_MARKETS),
}

BOOK_PREFERENCE = ("draftkings", "fanduel", "betmgm")

_PROPS_API = "oddsapi"        # guard_state api: per-game prop rows
_CREDITS_API = "__oddsapi__"  # guard_state api: monthly credit row
_PROPLINE_API = "__propline__"  # guard_state api: daily request row

_LOCK = threading.Lock()
_events_cache = {}  # sport key -> (expires epoch, [event, ...])
_props_mem = {}     # our game id -> durable row dict (mirror)
_attempts = {}      # our game id -> epoch of last failed attempt
_credits_mem = {"month": None, "credits": 0, "loaded": False,
                "retry_at": 0.0, "cap_override": None}
_pl_mem = {"day": None, "requests": 0, "loaded": False,
           "retry_at": 0.0, "cap_override": None}

# Dec 22, 2026 (props supply permanent fix): the durable store
# used to fail in TOTAL silence — _store_read / _store_write
# swallowed every exception and returned None / False, so a
# broken libsql store was indistinguishable from an empty one,
# and a counter load that latched onto a failed or corrupt read
# could zero the supply for the life of a process with nothing
# in the log (the Dec 20 second outage, and Dec 22: /props empty
# from 02:43 onward after the deploy restart, vendor healthy).
# Now a store failure is LOUD (throttled to one line per
# cooldown) and latches a cooldown during which the store is not
# touched at all and the in-memory mirrors are in charge: the
# supply fails OPEN toward fetching inside the vendor's real
# caps instead of failing shut.
STORE_RETRY_S = 300        # store-failure cooldown (cf. apisports)
_store_health = {"down_until": 0.0, "logged_at": 0.0, "fails": 0}
_supply_log_at = {}        # game id -> epoch of last supply log


def _store_down(now=None):
    now = time.time() if now is None else now
    return now < _store_health["down_until"]


def _store_failed(where, exc, now=None):
    """Record a durable-store failure: latch the cooldown and
    say so in the log (throttled). Never raises."""
    now = time.time() if now is None else now
    _store_health["fails"] += 1
    _store_health["down_until"] = now + STORE_RETRY_S
    if now - _store_health["logged_at"] >= STORE_RETRY_S:
        _store_health["logged_at"] = now
        print(f"[aobe-stats] PROPS SUPPLY SILENT RISK: durable "
              f"store {where} failed ({exc.__class__.__name__}: "
              f"{exc}); in-memory state is in charge for the "
              f"next {STORE_RETRY_S}s", flush=True)


def _store_ok():
    _store_health["fails"] = 0
    _store_health["down_until"] = 0.0


def _supply_log(game_id, msg, now=None):
    """A loud supply-path log line, throttled per game so a
    persistent failure stays on the record without flooding it."""
    now = time.time() if now is None else now
    if now - _supply_log_at.get(game_id, 0) < ATTEMPT_RETRY_S:
        return
    _supply_log_at[game_id] = now
    print(f"[aobe-stats] PROPS SUPPLY SILENT RISK: {msg}",
          flush=True)


def _odds_api_key():
    return os.environ.get("THE_ODDS_API_KEY", "").strip()


def _propline_key():
    return os.environ.get("PROPLINE_API_KEY", "").strip()


def propline_active():
    """True when the PropLine bridge is configured. PropLine is
    PREFERRED when its key is set (see the module docstring);
    with no PropLine key the module behaves exactly as it
    always has on The Odds API."""
    return bool(_propline_key())


def _api_key():
    """The ACTIVE provider's key: PropLine's when the bridge is
    configured, otherwise The Odds API's."""
    return _propline_key() or _odds_api_key()


def _base():
    """The ACTIVE provider's base URL."""
    return PROPLINE_BASE if propline_active() else BASE


def enabled():
    """True only when a key is configured. Everything public in
    this module checks this first and goes quiet without one."""
    return bool(_api_key())


# ---------------------------------------------------------------------------
# Durable store helpers — the guard_state table, written and read
# directly exactly like apisports' fixtures store and budget
# mirror. Best-effort: any store failure leaves the in-memory
# mirrors in charge and never raises into the caller.
# ---------------------------------------------------------------------------

def _store_read(api, game_id):
    if not apisports._guard_store_configured():
        return None
    if _store_down():
        return None  # cooldown: memory is in charge (see above)
    conn = None
    try:
        conn = apisports._guard_connect()
        if conn is None:
            return None
        conn.execute(apisports._GUARD_TABLE_DDL)
        row = conn.execute(
            "SELECT payload FROM guard_state "
            "WHERE api = ? AND game_id = ?",
            (api, str(game_id))).fetchone()
        _store_ok()
        if not row:
            return None
        data = json.loads(row[0])
        return data if isinstance(data, dict) else None
    except Exception as exc:
        _store_failed("read", exc)
        return None
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def _store_write(api, game_id, payload):
    if not apisports._guard_store_configured():
        return False
    if _store_down():
        return False  # cooldown: memory is in charge (see above)
    conn = None
    try:
        conn = apisports._guard_connect()
        if conn is None:
            return False
        conn.execute(apisports._GUARD_TABLE_DDL)
        conn.execute(
            "INSERT OR REPLACE INTO guard_state "
            "(api, game_id, payload, updated_at) VALUES (?, ?, ?, ?)",
            (api, str(game_id), json.dumps(payload), time.time()))
        conn.commit()
        _store_ok()
        return True
    except Exception as exc:
        _store_failed("write", exc)
        return False
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


# ---------------------------------------------------------------------------
# Monthly credit counter — durable, written through on every
# spend, keyed to the UTC month. The cap is a hard stop: when it
# is reached, maybe_refresh makes no calls at all.
# ---------------------------------------------------------------------------

def _month_key(now=None):
    now = time.time() if now is None else now
    return datetime.fromtimestamp(now, timezone.utc).strftime("%Y-%m")


def _credits_load(now=None):
    """Fold the durable monthly count into memory, once per
    process (the max — another incarnation may have spent more).
    A stored row for the current month is rewritten untouched,
    which refreshes its updated_at so the guard store's 24-hour
    prune never eats the counter mid-month.

    Dec 22, 2026: the load no longer latches on a FAILED read —
    it used to mark itself loaded before reading, so one
    transient store failure at process start froze the counter
    for the life of the process. A failed read now leaves the
    in-memory count in charge and retries after the store
    cooldown. And a stored count that cannot be a real count
    (unparseable, negative, or above the cap our own spends can
    never cross) is corruption: it is logged loudly and reset
    to a conservative in-memory count under a halved cap for
    the rest of the process, instead of reading as "budget
    spent" and zeroing the supply all month."""
    if _credits_mem["loaded"]:
        return
    now = time.time() if now is None else now
    if now < _credits_mem["retry_at"]:
        return
    month = _month_key(now)
    _credits_mem["month"] = month
    stored = _store_read(_CREDITS_API, "credits-" + month)
    if stored is None:
        if _store_down(now):
            _credits_mem["retry_at"] = _store_health["down_until"]
            return  # read failed (logged); memory is in charge
        _credits_mem["loaded"] = True  # genuinely no row yet
        return
    _credits_mem["loaded"] = True
    raw = stored.get("credits")
    try:
        count = int(raw or 0)
        sane = 0 <= count <= MONTHLY_CREDIT_CAP
    except (TypeError, ValueError):
        count, sane = 0, False
    if not sane:
        print(f"[aobe-stats] PROPS SUPPLY SILENT RISK: durable "
              f"monthly credit counter for {month} is corrupt "
              f"(credits={raw!r}); resetting to a conservative "
              f"in-memory count under a halved cap for this "
              f"process", flush=True)
        _credits_mem["credits"] = 0
        _credits_mem["cap_override"] = MONTHLY_CREDIT_CAP // 2
        return
    if count > _credits_mem["credits"]:
        _credits_mem["credits"] = count
    _store_write(_CREDITS_API, "credits-" + month,
                 {"month": month, "credits": _credits_mem["credits"]})


def credits_used(now=None):
    """Credits counted against the current UTC month."""
    _credits_load(now)
    if _credits_mem["month"] != _month_key(now):
        return 0
    return _credits_mem["credits"]


def _credits_spend(cost, now=None):
    """Count `cost` credits against the month, durably, BEFORE
    the call they pay for is parsed — a call we issued counts
    whether or not it answered. Returns False (and spends
    nothing) when the spend would cross MONTHLY_CREDIT_CAP."""
    month = _month_key(now)
    cap = _credits_mem["cap_override"] or MONTHLY_CREDIT_CAP
    with _LOCK:
        _credits_load(now)
        if _credits_mem["month"] != month:
            _credits_mem["month"] = month
            _credits_mem["credits"] = 0
            _credits_mem["cap_override"] = None
            cap = MONTHLY_CREDIT_CAP
        if _credits_mem["credits"] + cost > cap:
            print(f"[aobe-stats] odds-api: monthly credit cap "
                  f"reached ({_credits_mem['credits']}/"
                  f"{cap}); no calls until next "
                  f"month", flush=True)
            return False
        _credits_mem["credits"] += cost
        total = _credits_mem["credits"]
    _store_write(_CREDITS_API, "credits-" + month,
                 {"month": month, "credits": total})
    return True


# ---------------------------------------------------------------------------
# PropLine daily request counter — the same durable pattern as
# the monthly credit counter above, keyed to the UTC day.
# PropLine's free tier is 1,000 REQUESTS a day (not credits a
# month), and every HTTP call this module makes counts as one
# request: the events list and each event-odds call alike. The
# cap is a hard stop, exactly like the monthly one.
# ---------------------------------------------------------------------------

def _day_key(now=None):
    now = time.time() if now is None else now
    return datetime.fromtimestamp(now, timezone.utc).strftime("%Y-%m-%d")


def _pl_load(now=None):
    """Fold the durable daily count into memory, once per
    process (the max — another incarnation may have spent
    more). Mirrors _credits_load, including the untouched
    rewrite that keeps the guard store's prune from eating
    the counter mid-day — and its Dec 22, 2026 hardening: no
    latching on a failed read, and a corrupt stored count
    (unparseable, negative, or above the cap our own spends
    can never cross) resets loudly to a conservative
    in-memory count under a halved cap instead of reading
    as a spent day."""
    if _pl_mem["loaded"]:
        return
    now = time.time() if now is None else now
    if now < _pl_mem["retry_at"]:
        return
    day = _day_key(now)
    _pl_mem["day"] = day
    stored = _store_read(_PROPLINE_API, "requests-" + day)
    if stored is None:
        if _store_down(now):
            _pl_mem["retry_at"] = _store_health["down_until"]
            return  # read failed (logged); memory is in charge
        _pl_mem["loaded"] = True  # genuinely no row yet today
        return
    _pl_mem["loaded"] = True
    raw = stored.get("requests")
    try:
        count = int(raw or 0)
        sane = 0 <= count <= PROPLINE_DAILY_REQUEST_CAP
    except (TypeError, ValueError):
        count, sane = 0, False
    if not sane:
        print(f"[aobe-stats] PROPS SUPPLY SILENT RISK: durable "
              f"daily counter for {day} is corrupt (requests="
              f"{raw!r}); resetting to a conservative in-memory "
              f"count under a halved cap for this process",
              flush=True)
        _pl_mem["requests"] = 0
        _pl_mem["cap_override"] = PROPLINE_DAILY_REQUEST_CAP // 2
        return
    if count > _pl_mem["requests"]:
        _pl_mem["requests"] = count
    _store_write(_PROPLINE_API, "requests-" + day,
                 {"day": day, "requests": _pl_mem["requests"]})


def propline_requests_used(now=None):
    """PropLine requests counted against the current UTC day."""
    _pl_load(now)
    if _pl_mem["day"] != _day_key(now):
        return 0
    return _pl_mem["requests"]


def _pl_spend(cost=1, now=None):
    """Count `cost` requests against the day, durably, BEFORE
    the call they pay for is parsed — a call we issued counts
    whether or not it answered. Returns False (and spends
    nothing) when the spend would cross
    PROPLINE_DAILY_REQUEST_CAP."""
    day = _day_key(now)
    cap = _pl_mem["cap_override"] or PROPLINE_DAILY_REQUEST_CAP
    with _LOCK:
        _pl_load(now)
        if _pl_mem["day"] != day:
            _pl_mem["day"] = day
            _pl_mem["requests"] = 0
            _pl_mem["cap_override"] = None
            cap = PROPLINE_DAILY_REQUEST_CAP
        if _pl_mem["requests"] + cost > cap:
            print(f"[aobe-stats] propline: daily request cap "
                  f"reached ({_pl_mem['requests']}/"
                  f"{cap}); no calls "
                  f"until tomorrow", flush=True)
            return False
        _pl_mem["requests"] += cost
        total = _pl_mem["requests"]
    _store_write(_PROPLINE_API, "requests-" + day,
                 {"day": day, "requests": total})
    return True


# ---------------------------------------------------------------------------
# HTTP — one small GET helper. Returns the parsed JSON body, or
# None on ANY failure (HTTP error, timeout, bad JSON). The
# vendor's own usage headers are logged when present so the
# live key's real allowance can be compared with our counter.
# ---------------------------------------------------------------------------

def _fetch_json(url):
    req = urllib.request.Request(url, headers={
        "Accept": "application/json",
        "User-Agent": "aobe-stats/1.0 (oddsapi props)"})
    try:
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
            headers = getattr(resp, "headers", None)
            if headers is not None:
                try:
                    used = headers.get("x-requests-used")
                    left = headers.get("x-requests-remaining")
                    if used is not None or left is not None:
                        print(f"[aobe-stats] odds-api: vendor usage "
                              f"used={used} remaining={left}",
                              flush=True)
                except Exception:
                    pass
            return json.loads(resp.read().decode("utf-8"))
    except Exception as exc:
        print(f"[aobe-stats] odds-api: GET failed "
              f"({exc.__class__.__name__})", flush=True)
        return None


def _events(sport_key, now):
    """The sport's event list, cached EVENTS_TTL_S. The Odds
    API charges nothing for this call; PropLine counts it as a
    request, so on the bridge each actual fetch spends 1 from
    the daily counter (cache hits are free). None on failure
    (and failures are not cached)."""
    with _LOCK:
        hit = _events_cache.get(sport_key)
        if hit and hit[0] > now:
            return hit[1]
    if propline_active() and not _pl_spend(1, now):
        return None  # the daily request cap is a hard stop
    url = (f"{_base()}/sports/{sport_key}/events?"
           + urllib.parse.urlencode({"apiKey": _api_key()}))
    data = _fetch_json(url)
    if not isinstance(data, list):
        return None
    with _LOCK:
        _events_cache[sport_key] = (now + EVENTS_TTL_S, data)
    return data


# ---------------------------------------------------------------------------
# Event matching — our game dict (API-Sports team names + start
# epoch) to an Odds API event (their team names + commence_time).
# Conservative on purpose: BOTH teams must match (in either
# orientation — neutral-site games flip home/away between feeds)
# and the start must agree within MATCH_TOLERANCE_S. Anything
# short of exactly one matching event is a skip: never guess.
# ---------------------------------------------------------------------------

_TOKEN_EXPANSIONS = {
    "la": ("los", "angeles"),
    "ny": ("new", "york"),
}


def _team_parts(name):
    """(city token set, mascot token) for a team name, with the
    common city abbreviations expanded. ("Los Angeles Lakers"
    and "LA Lakers" both -> ({los, angeles}, lakers).)"""
    toks = [t for t in apisports.slugify(name or "").split("-") if t]
    expanded = []
    for tok in toks:
        expanded.extend(_TOKEN_EXPANSIONS.get(tok, (tok,)))
    if not expanded:
        return frozenset(), ""
    return frozenset(expanded[:-1]), expanded[-1]


def _teams_match(ours, theirs):
    our_city, our_mascot = _team_parts(ours)
    their_city, their_mascot = _team_parts(theirs)
    if our_mascot and our_mascot == their_mascot \
            and our_city and their_city \
            and (our_city & their_city):
        return True
    # Dec 24, 2026 (NCAAF): the books' college listings name
    # the SCHOOL only ("Wyoming", "San Diego State", "UNLV")
    # where our slate may carry school + mascot ("Wyoming
    # Cowboys", "Tulane Green Wave") — and a one-token name
    # has no city/mascot split at all, so the rule above could
    # never match any of them (proven against PropLine's real
    # Dec 24 bowl payloads: every pairing returned None). Two
    # conservative additions, both exact token equalities —
    # no partial overlaps, no fuzzy containment:
    #   * the two names are the same token sequence (the
    #     school-only form on both sides), or
    #   * one name is a strict PREFIX of the other (the
    #     school-only form vs school + mascot, whose mascot
    #     may itself be two tokens — "Green Wave").
    # match_event's guards still arbitrate every pairing:
    # BOTH teams must match, the start must agree within
    # tolerance, and two candidate events fail the match
    # outright — a wrong pairing stays out of reach.
    if _name_tokens(ours) and _name_tokens(ours) \
            == _name_tokens(theirs):
        return True
    return _school_prefix_match(ours, theirs) \
        or _school_prefix_match(theirs, ours)


def _name_tokens(name):
    """A team name's expanded token sequence, in order (the
    same expansion _team_parts applies)."""
    toks = [t for t in apisports.slugify(name or "").split("-")
            if t]
    out = []
    for tok in toks:
        out.extend(_TOKEN_EXPANSIONS.get(tok, (tok,)))
    return out


def _school_prefix_match(short, long_):
    """True when `short`'s tokens are exactly the leading
    tokens of `long_`'s — the school-only name against the
    school + mascot name. Strict: the short name must be
    shorter, and every one of its tokens must agree in
    order."""
    st, lt = _name_tokens(short), _name_tokens(long_)
    return 0 < len(st) < len(lt) and lt[:len(st)] == st


def _commence_ts(value):
    """An Odds API commence_time ("2026-12-17T00:00:00Z") as an
    epoch, or None when it does not parse."""
    if not value:
        return None
    try:
        text = str(value).strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        return datetime.fromisoformat(text).timestamp()
    except (TypeError, ValueError):
        return None


def match_event(events, game):
    """The one Odds API event for our game, or None — including
    when two events match (ambiguous) or none does."""
    start = game.get("start_ts")
    if not start:
        return None
    matches = []
    for event in events or []:
        if not isinstance(event, dict):
            continue
        commence = _commence_ts(event.get("commence_time"))
        if commence is None or abs(commence - float(start)) \
                > MATCH_TOLERANCE_S:
            continue
        home_ok = _teams_match(game.get("home"),
                               event.get("home_team")) \
            and _teams_match(game.get("away"),
                             event.get("away_team"))
        swapped_ok = _teams_match(game.get("home"),
                                  event.get("away_team")) \
            and _teams_match(game.get("away"),
                             event.get("home_team"))
        if home_ok or swapped_ok:
            matches.append(event)
    return matches[0] if len(matches) == 1 else None


# ---------------------------------------------------------------------------
# Payload parsing — an event-odds response into the board's
# shape. Pure function of the payload (unit-testable), no I/O.
# ---------------------------------------------------------------------------

def _book_rank(book, index):
    key = (book or {}).get("key") or ""
    if key in BOOK_PREFERENCE:
        return (BOOK_PREFERENCE.index(key), index)
    return (len(BOOK_PREFERENCE), index)


def _main_lines(outcomes):
    """{player-slug: main line} from one book's market outcomes.

    Outcomes group by player (description) and point; a point is
    a candidate only when the book offers its Over. The main
    line is the candidate whose prices sit closest to -110 on
    both sides — alternates are priced away from the main line,
    which is exactly what makes them alternates. A one-sided
    point (Over with no Under at the same point) scores as an
    alternate by nature and only wins when nothing else exists.
    """
    by_player = {}
    for outcome in outcomes or []:
        if not isinstance(outcome, dict):
            continue
        player = str(outcome.get("description") or "").strip()
        side = str(outcome.get("name") or "").strip().lower()
        point = outcome.get("point")
        if not player or side not in ("over", "under") \
                or point is None:
            continue
        try:
            point = float(point)
        except (TypeError, ValueError):
            continue
        price = outcome.get("price")
        by_player.setdefault(player, {}).setdefault(point, {})[side] \
            = price
    out = {}
    for player, points in by_player.items():
        best = None
        for point, sides in points.items():
            if "over" not in sides:
                continue
            over = sides.get("over")
            score = abs((over if isinstance(over, (int, float))
                         else -110) + 110)
            under = sides.get("under")
            if isinstance(under, (int, float)):
                score += abs(under + 110)
            else:
                score += 1000  # one-sided: an alternate by nature
            candidate = (score, point)
            if best is None or candidate < best:
                best = candidate
        if best is not None:
            out[apisports.slugify(player)] = best[1]
    return out


def parse_event_props(payload, market_map):
    """{player-slug: [(market, stat, line)]} from one event-odds
    payload. Per market, the highest-preference bookmaker that
    offers it supplies every line — a (market, player) line
    always comes from exactly one book."""
    out = {}
    books = [b for b in (payload or {}).get("bookmakers") or []
             if isinstance(b, dict)]
    ordered = [book for _rank, book in sorted(
        enumerate(books), key=lambda t: _book_rank(t[1], t[0]))]
    for market_key, (market, stat) in market_map.items():
        for book in ordered:
            markets = [m for m in book.get("markets") or []
                       if isinstance(m, dict)]
            # PropLine shards one market into many market
            # objects per book (one per player, tagged main /
            # alternate / milestone) where The Odds API sends
            # a single object per market. Merge every same-key
            # shard before line selection — a no-op for the
            # single-object Odds API shape, and _main_lines'
            # Over/Under + real-point filter drops the
            # milestone outcomes exactly as it drops
            # alternates.
            shards = [m for m in markets
                      if m.get("key") == market_key]
            if not shards:
                continue
            outcomes = []
            for shard in shards:
                outcomes.extend(shard.get("outcomes") or [])
            lines = _main_lines(outcomes)
            if not lines:
                continue
            for slug, line in lines.items():
                props = out.setdefault(slug, [])
                if (market, stat, line) not in props:
                    props.append((market, stat, line))
            break  # one book per market
    return out


# ---------------------------------------------------------------------------
# Per-game prop rows — the durable cache the board reads. A row:
# {"fetched_at": epoch of the last successful event-odds fetch,
#  "lines_at": epoch the current lines were fetched,
#  "lines": {slug: [[market, stat, line], ...]},
#  "event_id": ..., "sport": ...}
# fetched_at drives the cadence; lines_at is the honesty stamp
# the board could show. A successful fetch that yields no lines
# moves fetched_at only — the prior lines stay untouched.
# ---------------------------------------------------------------------------

def _props_load(game_id):
    if game_id in _props_mem:
        return _props_mem[game_id]
    row = _store_read(_PROPS_API, game_id)
    if row is not None:
        _props_mem[game_id] = row
    return row


def _props_store(game_id, row):
    _props_mem[game_id] = row
    _store_write(_PROPS_API, game_id, row)


def cached_props(game_id):
    """({player-slug: [(market, stat, line)]}, lines_at) from the
    durable cache — read-only, never fetches, never raises.
    ({}, None) when nothing is cached."""
    if game_id is None:
        return {}, None
    try:
        row = _props_load(game_id)
    except Exception:
        return {}, None
    if not row:
        return {}, None
    lines = {}
    for slug, entries in (row.get("lines") or {}).items():
        converted = []
        for entry in entries or []:
            try:
                market, stat, line = entry
                converted.append((market, stat, float(line)))
            except (TypeError, ValueError):
                continue
        if converted:
            lines[slug] = converted
    # Dec 23, 2026 (props round 5): cross-vendor name-order aliases.
    # The books (The Odds API / PropLine) publish player names in
    # natural order ("Desmond Bane" -> slug "desmond-bane"), but
    # API-Basketball's player entries carry the name surname-first
    # ("Bane Desmond" -> slug "bane-desmond"), and provider.py joins
    # cached lines to built players by exact slug — so every NBA
    # line this module fetched was silently discarded at the join,
    # and the board could only ever fill from football's vendor
    # fragments. (Proven live Dec 23: a game page built the players
    # with full last-10 history and zero prop cards, while a local
    # maybe_refresh against PropLine returned 51 lines from 14
    # players for a current game.) Index each player's lines ALSO
    # under the token-reversed slug, so the provider's lookup hits
    # whichever order the player vendor uses. Conservative, like
    # match_event: an alias is skipped when it would collide with
    # a genuine slug in the same game's lines, or when two players'
    # aliases would collide with each other — a wrong-player line
    # is worse than a missing one. Aliases never create players:
    # board entries still come only from provider-built players.
    aliases = {}
    for slug, entries in lines.items():
        parts = slug.split("-")
        if len(parts) < 2:
            continue
        alias = "-".join(reversed(parts))
        if alias == slug or alias in lines or alias in aliases:
            continue
        aliases[alias] = entries
    lines.update(aliases)
    return lines, row.get("lines_at")


def merge_props(prop_lines, game):
    """Overlay this game's cached Odds API lines onto the vendor
    lines (the exact integration point provider.py calls after
    apisports.parse_player_prop_lines). Odds API wins per
    (player, stat): a vendor entry for a stat we now have from a
    real book is dropped — the vendor's football fragments are
    mislabeled often enough that the two must never coexist on
    one card. Vendor stats the Odds API does not cover survive.
    Dormant (no key) or uncached: the vendor dict, unchanged."""
    if not enabled() or not game:
        return prop_lines
    cached, _lines_at = cached_props(game.get("id"))
    if not cached:
        return prop_lines
    merged = {slug: list(entries)
              for slug, entries in (prop_lines or {}).items()}
    for slug, entries in cached.items():
        stats = {stat for _market, stat, _line in entries}
        kept = [e for e in merged.get(slug, []) if e[1] not in stats]
        for entry in entries:
            if entry not in kept:
                kept.append(entry)
        merged[slug] = kept
    return merged


# ---------------------------------------------------------------------------
# Refresh — called ONLY by the provider warmer, never by a page
# view. Every gate is cheap and local until the event-odds call
# itself: dormancy, league, start window, cadence, credit cap.
# ---------------------------------------------------------------------------

def maybe_refresh(game, now=None, force=False):
    """Fetch (or don't) fresh prop lines for one of our games.
    Returns True when an event-odds call was made and parsed.
    All the reasons to NOT call return False.

    Dec 22, 2026: the failure reasons are no longer quiet — a
    failed events fetch, a missing match and a failed odds
    fetch each leave a throttled PROPS SUPPLY line in the log
    (their silence is what let the Dec 20/22 outages run for
    hours unnoticed). force=True (the app.py supply watchdog)
    skips the cadence and attempt throttles that can latch a
    stall; it NEVER skips dormancy, the league/window gates,
    or the vendor budget caps."""
    if not enabled() or not game:
        return False
    spec = LEAGUES.get(game.get("league") or "")
    if spec is None:
        return False
    sport_key, market_map = spec
    start = game.get("start_ts")
    if not start:
        return False
    now = time.time() if now is None else now
    start = float(start)
    if start - now > WINDOW_S:
        return False  # not within a day of the start
    if now > start + AFTER_START_S:
        return False  # the game is underway/past: lines are dead
    game_id = game.get("id")
    row = _props_load(game_id)
    # Dec 19, 2026 (props fix): tiered cadence — REFRESH_S (2h)
    # only inside 6h of tip; games 6-24h out refresh at most
    # every REFRESH_FAR_S (8h). Worst-case burn ~16-20
    # credits/game instead of ~48.
    cadence = REFRESH_S if start - now <= REFRESH_NEAR_S else REFRESH_FAR_S
    fetched_at = None
    if row and row.get("fetched_at") is not None:
        try:
            fetched_at = float(row["fetched_at"])
        except (TypeError, ValueError):
            # Dec 22, 2026: a malformed durable row used to
            # raise ValueError right here; the warmer swallowed
            # it and the game never refreshed again. Treat the
            # row as never fetched and say so.
            _supply_log(game_id,
                        f"malformed durable props row for game "
                        f"{game_id} (fetched_at="
                        f"{row.get('fetched_at')!r}); treating "
                        f"it as never fetched", now)
    if not force and fetched_at \
            and now - fetched_at < cadence:
        return False  # refreshed inside the cadence window
    with _LOCK:
        last_try = _attempts.get(game_id, 0)
    if not force and now - last_try < ATTEMPT_RETRY_S:
        return False  # a recent attempt failed or found no match
    events = _events(sport_key, now)
    if events is None:
        _supply_log(game_id,
                    f"events fetch failed for {sport_key}; "
                    f"game {game_id} refresh skipped", now)
        _stamp_attempt(game_id, now)
        return False
    event = match_event(events, game)
    if event is None:
        _supply_log(game_id,
                    f"no matching event for game {game_id} "
                    f"({game.get('league')} "
                    f"{game.get('away', '?')} @ "
                    f"{game.get('home', '?')}); refresh skipped",
                    now)
        _stamp_attempt(game_id, now)
        return False
    if propline_active():
        # PropLine bills requests, not credits: one call = 1.
        cost = 1
        if not _pl_spend(cost, now):
            return False  # the daily cap is a hard stop
    else:
        cost = len(market_map) * len(REGIONS.split(","))
        if not _credits_spend(cost, now):
            return False  # the monthly cap is a hard stop
    url = (f"{_base()}/sports/{sport_key}/events/"
           f"{urllib.parse.quote(str(event.get('id')), safe='')}"
           f"/odds?" + urllib.parse.urlencode({
               "apiKey": _api_key(),
               "regions": REGIONS,
               "markets": ",".join(market_map.keys()),
               "oddsFormat": "american",
           }))
    payload = _fetch_json(url)
    if not isinstance(payload, dict):
        # The credits are spent (the call was issued); the prior
        # cached lines, if any, stay exactly as they were.
        _supply_log(game_id,
                    f"event-odds fetch failed for game "
                    f"{game_id}; keeping prior lines", now)
        _stamp_attempt(game_id, now)
        return False
    lines = parse_event_props(payload, market_map)
    row = dict(row or {})
    if lines:
        row["lines"] = {slug: [[market, stat, line]
                                for market, stat, line in entries]
                        for slug, entries in lines.items()}
        row["lines_at"] = now
    row["fetched_at"] = now
    row["event_id"] = event.get("id")
    row["sport"] = sport_key
    _props_store(game_id, row)
    if propline_active():
        vendor = "propline"
        budget = (f"{cost} request, "
                  f"{propline_requests_used(now)}/"
                  f"{_pl_mem['cap_override'] or PROPLINE_DAILY_REQUEST_CAP} today")
    else:
        vendor = "odds-api"
        budget = (f"{cost} credits, "
                  f"{credits_used(now)}/{MONTHLY_CREDIT_CAP} "
                  f"this month")
    print(f"[aobe-stats] {vendor}: {sport_key} game {game_id}: "
          f"{sum(len(v) for v in lines.values())} prop lines from "
          f"{len(lines)} players ({budget})",
          flush=True)
    return True


def _stamp_attempt(game_id, now):
    with _LOCK:
        _attempts[game_id] = now


def _reset_memory():
    """Drop every in-memory mirror (durable rows are kept), so
    the next call re-reads the store. This is exactly what a
    host restart does to the process; the test suite uses it to
    prove the counter, the lines and the cadence survive one."""
    with _LOCK:
        _events_cache.clear()
        _props_mem.clear()
        _attempts.clear()
        _credits_mem.update({"month": None, "credits": 0,
                             "loaded": False, "retry_at": 0.0,
                             "cap_override": None})
        _pl_mem.update({"day": None, "requests": 0,
                        "loaded": False, "retry_at": 0.0,
                        "cap_override": None})
        _store_health.update({"down_until": 0.0, "logged_at": 0.0,
                              "fails": 0})
        _supply_log_at.clear()
