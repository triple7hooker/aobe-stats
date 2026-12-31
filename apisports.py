"""
AOBE Stats — API-Sports real-data layer.

HTTP client, TTL cache, daily-budget guard, line snapshots, and the
response-mapping functions that turn API-Sports payloads into the
normalized game/player dicts documented at the top of provider.py.
provider.py owns the providers and the mock fallback; this module owns
everything that knows what an API-Sports response looks like.

CONFIRMED against the vendor's own documentation (read Dec 10, 2026,
api-sports.io/documentation/...):
- Every API answers with the same envelope:
  {"get": ..., "parameters": ..., "errors": [...], "results": n,
   "response": [...]} — and many failures arrive INSIDE an HTTP 200,
  so a non-empty "errors" must be treated as a failed call.
- Auth is the "x-apisports-key" header; one key works on every host.
- API-American-Football (branded "API-NFL", host
  v1.american-football.api-sports.io): identity is wrapped under
  "game", season is an integer year, scores carry quarters, game
  status shorts are NS / Q1-Q4 / OT / HT / FT, and /games accepts a
  "timezone" parameter. League ids: NFL = 1, NCAA = 2. Team box scores
  carry first downs, 3rd/4th downs, plays & yards, passing/rushing,
  red-zone trips, penalties, turnovers, time of possession; player box
  scores are grouped passing / rushing / receiving / fumbles /
  interceptions / defense / returns / kicking / punting. Injuries are
  listed per team with a status (e.g. Questionable, Out) and a report.
  Odds bet types include Home/Away, Asian Handicap, Over/Under.
- API-American-Football player box scores: GET
  /games/statistics/players takes the game parameter "id" (docs
  mirror checked Dec 10, 2026; the odds endpoint's "game" spelling
  is kept as a one-shot fallback in the provider) and updates every
  30 seconds. Its response is one entry per TEAM:
  {"team": {...}, "groups": [{"name": "passing", "players":
  [{"player": {...}, "statistics": [{"name", "value"}, ...]}]}]},
  with groups passing / rushing / receiving / defensive / fumbles /
  interceptions / kick_returns / kicking / punt_returns / punting,
  and every statistic value a STRING (or null). The grouped shape
  was confirmed against a real-data integration that matched it to
  ESPN's live leaders. af_game_player_entries() normalizes it to
  the flat per-player shape af_player_statline() consumes; stat
  names inside a group are matched by synonym, so an unrecognized
  name degrades to a missing stat, never a crash.
- API-Basketball v1 (host v1.basketball.api-sports.io): season is a
  span string ("2025-2026"). /games/statistics/players entries are
  {game:{id}, team:{id}, player:{id,name}, type, minutes,
   field_goals{total,attempts,percentage},
   threepoint_goals{...}, freethrows_goals{...}, rebounds{total},
   assists, points} — read verbatim from the docs example. The
  endpoint's game parameter is "id" (the vendor's own sample
  request sends {"id": "391053"}); "game" is the ODDS endpoint's
  parameter — the same wrong-param disease the football host had.
  The docs for this endpoint also state it can return all
  statistics for a player "id" + "season". /games/statistics/teams
  likewise takes the game "id" (vendor sample request).

UNVERIFIED ASSUMPTIONS (could not be confirmed from the docs without a
live key; each is also flagged at its call site):
- Exact field names inside API-American-Football TEAM statistics
  groups (e.g. passing "yards") and whether /players/statistics
  returns per-game entries or season aggregates (and under which
  parameter name). The parsers below accept several spellings/shapes
  and degrade to "no data" rather than guess. The GAME player
  box-score shape is confirmed — see the bullet above.
- Whether the "status" object on AF/BB games carries a "timer".
- API-Basketball league ids: NBA = 12 (confirmed Dec 10, 2026 from
  the vendor's own /leagues example — id 12, name "NBA", logo
  basketball/leagues/12.png, coverage including team/player game
  statistics and odds — and from API-Sports connector docs) and
  NCAA = 116 (confirmed live Dec 10, 2026). Whether v1 basketball's
  per-player /players/statistics endpoint answers is still
  unverified.
- The standalone API-NBA v2 product (host v2.nba.api-sports.io) is
  NOT used: it sits on a free plan that refuses the current season
  and served frozen scores. NBA data comes from API-Basketball v1
  league 12 instead (rewired Dec 10, 2026). The v2 mapping helpers
  below are retained only because the offline test suite exercises
  them; no provider constructs a v2 client or calls that host.
- Odds value label formats ("Home -3.5", "Over 47.5", player markets
  like "Patrick Mahomes Over 274.5"). The odds parsers are regex-based
  and return None/{} when the labels do not match.
"""

import collections
import json
import os
import re
import socket
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

DENVER = ZoneInfo("America/Denver")
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE_DIR, "data")
SNAPSHOT_PATH = os.path.join(DATA_DIR, "line_snapshots.json")

# Cache TTLs (seconds). Live slates refresh fast; everything else is
# minutes-scale so the paid plans' 7,500 requests/day per API survive.
TTL_LIVE = 15          # games list / a slate containing live games:
                       # the fastest live cadence (one live league in
                       # the API). See live_slate_ttl for the budget
                       # guardrail that scales the cadence back as
                       # more leagues go live at once, and
                       # provider._league_ttl for the rule that only
                       # leagues with a game in progress earn it.
TTL_SLATE = 300        # a slate with nothing live (5 min)
TTL_GAME_STATS = 120   # team statistics for one live game (Dec 22,
                       # 2026 rate-limit fix: doubled from 60 — a
                       # live game's counting stats move on the
                       # scale of possessions, not seconds, and at
                       # 60s the slate-wide stats calls alone could
                       # keep the vendor's per-minute bucket full
                       # enough to draw 429s, trip the breaker, and
                       # hold every grid empty; see also
                       # TTL_GAME_STATS_FINAL below and the
                       # negative caching in provider._fetch_stats)
TTL_GAME_STATS_FINAL = 3600  # team statistics for a FINAL game:
                       # the numbers can never change again, so a
                       # fetched copy serves for an hour instead
                       # of being re-bought on every cache cycle
                       # for the rest of the day (Dec 22, 2026)
TTL_LIVE_PLAYERS = 60  # one game's player box score while it is live
TTL_ODDS = 300         # odds for one game (5 min) — the snapshot cadence
TTL_ODDS_LIVE = 60     # odds for a LIVE game (1 min): lines move fast
                       # in play, so live odds poll on the same 60s
                       # cadence as live team stats and box scores.
                       # Bounded cost: odds fetches are demand-driven
                       # (only when a game page renders) and cached
                       # per game, so one live game costs at most ~60
                       # odds requests/hour however many people watch.
TTL_INJURIES = 900     # injuries (15 min)
TTL_PLAYERS = 900      # player logs / season stats (15 min)
TTL_PLAYER_FAIL = 300  # negative-cache window for a FAILED player-
                       # history/season-log ask (Dec 20, 2026): the
                       # spelling loops in provider.py pass this as
                       # get(neg_ttl=...), so one refusal is not
                       # re-bought on every rebuild for 5 minutes.
                       # Successes keep the TTL_PLAYERS cadence —
                       # player stats may run 5 stale minutes behind
                       # a vendor outage; scores never see this.

DAILY_BUDGET = 7000    # Pro plan allows 7,500/day per API; keep a margin
BASKETBALL_DAILY_BUDGET = 70000  # API-Basketball moved to the Ultra
                       # plan Dec 16, 2026 (75,000/day at the vendor);
                       # same margin logic as DAILY_BUDGET. Football
                       # and MMA stay on Pro and keep DAILY_BUDGET.
HTTP_TIMEOUT = 6       # seconds

# Outbound pacing (Dec 16, 2026): the vendor also enforces a
# PER-MINUTE rate limit, and the daily budgets above say nothing
# about bursts. The warmer's parallel chains (a 12-thread fetch
# pool, per-player history crawls fanned out 10 at a time) fired
# hundreds of requests inside a minute, the vendor answered with
# rate-limit failures, and the failed builds came back empty —
# boards starved while the day's budget sat mostly unspent.
# Every client therefore paces its request STARTS through a
# rolling-window limiter with the vendor's own semantics: at
# most PACE_RATE_PER_MIN starts inside any PACE_WINDOW_S-second
# window. A single page build or slate crawl (tens of calls)
# still fires at full parallel speed; only a sustained crawl
# feels the cap. Both knobs are env-tunable for the day a plan's
# documented per-minute limit is known exactly.
PACE_RATE_PER_MIN = 100
PACE_WINDOW_S = 60.0

# Failure circuit breaker (Dec 20, 2026): get() has never cached a
# failure, so when the vendor starts refusing an endpoint (429s,
# error envelopes), every caller re-pays full price for the same
# refusal on every rebuild — and the player-statistics spelling
# loops plus the warmer's 150-second empty-build retry turned one
# throttled endpoint into a ~1,000-request/hour burn (the count
# ran 4,052 -> 4,528 in 29 minutes while the answers were almost
# all refusals). The breaker is per client + path: after
# BREAKER_THRESHOLD consecutive failures on one path, the path
# opens for BREAKER_OPEN_S seconds — get() serves the stale cache
# entry or None WITHOUT a network call and WITHOUT spending the
# daily budget, and the trip is logged LOUD. Any success on the
# path resets its streak. Scores/fixtures paths are untouched in
# their success cadence; their breakers can only trip on calls
# that were already failing, and while open they serve stale —
# the site's standing contract — instead of hammering a vendor
# that is already refusing. Both knobs are env-tunable.
BREAKER_THRESHOLD = 3
BREAKER_OPEN_S = 300.0

# Dec 22, 2026 (spiral fix): the team-statistics path gets its
# own, much shorter breaker window. All day the stats spiral ran
# on the general 300s window: three failures — drawn in the burst
# that lands the moment the window closes — bought five blind
# minutes in which NO statistics call was attempted at all, then
# the accumulated demand re-tripped it on the first minute back.
# path_last_ok kept advancing (the vendor answers the path
# intermittently) while landings stayed at zero for entire
# evenings. A 60s window plus the half-open single probe below
# turns that into: one quiet minute, one trial call, and the
# moment the vendor answers, the path is back — degraded in the
# bad minutes, not empty for whole quarters. Env-tunable like
# the general window (AOBE_STATS_BREAKER_OPEN_S).
STATS_PATH = "/games/statistics/teams"
STATS_BREAKER_OPEN_S = 60.0


def _pace_env(name, default):
    try:
        return float(os.environ.get(name) or default)
    except (TypeError, ValueError):
        return float(default)


def live_slate_ttl(live_leagues):
    """Adaptive live-slate cadence (seconds) for one API: TTL_LIVE
    when a single league is live, scaled back linearly as more of
    the API's leagues are live at once (2 live leagues -> 30s each,
    3 -> 45s), so the total slate-call rate per API holds near one
    call per TTL_LIVE however many leagues are in play. The math
    that forces this: a flat 15s for two live basketball leagues
    (NBA + NCAAB) across a 14-hour Saturday is ~6,700 /games calls
    — the whole day's budget on slates alone, before a single
    stats/odds/player call. Under this rule a full live day costs
    ~3,400-3,900 slate calls per API, leaving headroom for the
    per-game enrichment calls under the 7,000 cap. Only leagues
    with a game actually in progress are ever fetched at this
    cadence; the rest ride TTL_SLATE (provider._league_ttl)."""
    return TTL_LIVE * max(1, int(live_leagues))

_LOCK = threading.Lock()

# Dec 18, 2026 (dial-in item 2): file writes for the snapshot and
# verdict stores serialize on their OWN locks, never on _LOCK —
# concurrent writers can't lose each other's updates, and the
# fetch path (which takes _LOCK) never queues behind file IO.
_SNAP_WRITE_LOCK = threading.Lock()
_VERDICT_WRITE_LOCK = threading.Lock()


# ---------------------------------------------------------------------------
# Small shared helpers
# ---------------------------------------------------------------------------

def _num(value):
    """Best-effort float from an API value ("47.6", -3.5, 21, None)."""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    try:
        return float(str(value).strip().rstrip("%"))
    except (TypeError, ValueError):
        return None


def _int(value):
    n = _num(value)
    return int(n) if n is not None else None


def fmt_avg(values):
    """One-decimal average string, trailing .0 stripped (mock format)."""
    avg = sum(values) / len(values)
    s = f"{avg:.1f}"
    return s[:-2] if s.endswith(".0") else s


def vendor_calls_enabled():
    """THE CUTOVER SWITCH (Dec 25, 2026). False unless the
    environment explicitly re-opens the vendor transports
    (AOBE_VENDOR_CALLS=1). While False, ApiSportsClient.get
    refuses every call and statpad.py's entry points report
    disabled — AOBE Stats serves from its own ESPN-fed pipe
    only, and no code path in the running app can spend a
    vendor call. The vendor code stays in place, inert, so
    rollback is this one env flip (plus a redeploy/restart),
    never a code restore. Read at call time so tests and a
    Render env change both take effect without edits."""
    return os.environ.get("AOBE_VENDOR_CALLS") == "1"


def slugify(name):
    return re.sub(r"[^a-z0-9]+", "-", str(name).lower()).strip("-")


def denver_today():
    return datetime.now(DENVER).date()


def current_season_year(today=None):
    """Season-start year for the US fall leagues (NFL/NCAAF/NBA/NCAAB):
    Aug-Dec -> this year, Jan-Jul -> last year."""
    today = today or denver_today()
    return today.year if today.month >= 8 else today.year - 1


def bb_season_span(year=None):
    """API-Basketball v1 season format: "2025-2026"."""
    year = year if year is not None else current_season_year()
    return f"{year}-{year + 1}"


def fmt_start_detail(dt, today=None):
    """Upcoming-game detail text in the mock style: "Sun 2:25 PM MT",
    "Today 8:30 PM MT", "Tomorrow 1:00 PM MT"."""
    today = today or denver_today()
    t = dt.strftime("%-I:%M %p")
    if dt.date() == today:
        return f"Today {t} MT"
    if dt.date() == today + timedelta(days=1):
        return f"Tomorrow {t} MT"
    return f"{dt.strftime('%a')} {t} MT"


def build_prop_view(market, stat, line, values, featured=False):
    """One prop dict, computed exactly the way the mock layer computes
    it: hits = last-10 games that went over the line."""
    return {
        "market": market, "stat": stat, "line": line,
        "l10_avg": fmt_avg(values),
        "hits": sum(1 for v in values if v > line),
        "of": len(values), "featured": featured,
    }


# ---------------------------------------------------------------------------
# HTTP client: TTL cache + daily budget + request log
# ---------------------------------------------------------------------------

def _undelivered(exc):
    """True when the exception proves the request never reached
    the vendor: a DNS failure (the name never resolved — nothing
    was sent) or a refused connection (nothing was listening —
    nothing was received). An HTTP error is the vendor ANSWERING
    (it saw the request, and its own counter bills it), and a
    timeout or a reset can follow a delivered request, so both
    of those keep their count — the refund in get() is only for
    requests that provably never left."""
    if isinstance(exc, urllib.error.HTTPError):
        return False
    if not isinstance(exc, urllib.error.URLError):
        return False
    return isinstance(exc.reason,
                      (socket.gaierror, ConnectionRefusedError))


def _http_error_envelope(exc):
    """The vendor's errors envelope from an HTTP error response's
    body, or None. API-Sports delivers many refusals as a non-200
    status WITH the same JSON envelope the 200 path carries
    ({"errors": {"rateLimit": ...}} for the per-minute cap,
    {"errors": {"requests": ...}} for the daily one). get()'s
    generic failure path used to discard that body unread, so
    the log showed only "HTTPError" and the vendor's own reason
    never reached it — the Dec 22 diagnoses repeatedly had to
    guess at refusals this helper now quotes. Best-effort by
    design: an unreadable or envelope-less body is simply None,
    and the caller falls back to the old failure line."""
    if not isinstance(exc, urllib.error.HTTPError):
        return None
    try:
        payload = json.loads(exc.read().decode("utf-8"))
    except Exception:
        return None
    if isinstance(payload, dict):
        errors = payload.get("errors")
        if errors:
            return errors
    return None


# Param names that always carry one of the vendor's numeric ids.
_ID_PARAMS = ("id", "game", "player", "team")


def _bad_id_param(params):
    """(name, value) for the first id-shaped param whose value is
    not a numeric id, else None. Every id these APIs issue is an
    integer (the mappers in this module coerce with int()), so a
    value that is neither an int nor a digit string — a slug, a
    season string, a name — can only draw the vendor's validation
    refusal ("The id field must be a number"), spend a request,
    and feed the circuit breaker; get() refuses it before any of
    that (Dec 22, 2026: a burst of ~12 such calls inside ~4
    seconds on the football client, request numbers #8172-#8194).
    Digit strings pass: their URL encoding IS the id."""
    for name in _ID_PARAMS:
        if name not in params:
            continue
        v = params[name]
        if isinstance(v, bool):
            return name, v
        if isinstance(v, int):
            continue
        if isinstance(v, str) and v.strip().isdigit():
            continue
        return name, v
    return None


def _errors_ratelimit(errors):
    """True when a vendor errors envelope is the per-minute rate
    limit speaking: its key or its message names the limit (the
    basketball refusal reads {'rateLimit': 'Too many requests.
    You have exceeded the limit of requests per minute of your
    subscription.'})."""
    try:
        blob = str(errors).lower()
    except Exception:
        return False
    return "ratelimit" in blob.replace(" ", "") \
        or "too many requests" in blob


class ApiSportsClient:
    """Thin GET client for one API-Sports host.

    get() returns the envelope's "response" list, or None on ANY
    failure: no key, budget exhausted (with no stale cache to serve),
    HTTP error, timeout, malformed JSON, or a non-empty "errors" in
    the envelope. Callers treat None as "fall back / leave unchanged".
    """

    def __init__(self, name, base, api_key, daily_budget=DAILY_BUDGET,
                 warm_ceiling=None):
        self.name = name
        self.base = base.rstrip("/")
        self.api_key = api_key
        self.daily_budget = daily_budget
        # The provider warmer's per-client spending ceiling for the
        # vendor day (see RealProviderMixin.WARM_BUDGET_CEILING in
        # provider.py); None means the provider's default applies.
        self.warm_ceiling = warm_ceiling
        self._cache = {}   # (path, params-key) -> (expires_epoch, response)
        # "YYYY-MM-DD" (UTC) -> requests made. The vendor's daily
        # quota resets at 00:00 UTC, so the guard counts the
        # VENDOR's day, not Denver's — a Denver-keyed count granted
        # a fresh allowance at Denver midnight while the vendor
        # was still counting the same day. The counts are also
        # mirrored into the durable guard store (see _budget_load /
        # _budget_save below): before Dec 16, 2026 they lived only
        # in process memory, so every deploy/restart zeroed the
        # guard while the vendor kept counting — three deploys in
        # one evening let the warmer re-crawl a 100+-game college
        # slate from cold three times, the day's real quota died,
        # and the next morning every slate stood empty.
        self._counts = {}
        self._budget_loaded = False  # durable count read this process
        self._budget_saved = 0       # count last written to the store
        self._budget_save_at = 0.0   # epoch of the last store write
        self._refund_log_at = 0.0    # epoch of the last refund log
                                     # (see _refund_undelivered)
        self._key_locks = {}  # cache key -> Lock serializing twin fetches
        # Rolling-window pacing state (see PACE_RATE_PER_MIN
        # above): the monotonic start times of this client's
        # recent fetches, pruned to the window on every take.
        # A limit of 0 disables pacing.
        self._pace_limit = _pace_env(
            "AOBE_API_RATE_PER_MIN", PACE_RATE_PER_MIN)
        self._pace_window = _pace_env("AOBE_API_WINDOW_S",
                                      PACE_WINDOW_S)
        self._pace_starts = collections.deque()
        self._pace_lock = threading.Lock()
        # Circuit-breaker state (see BREAKER_THRESHOLD above):
        # path -> {"streak": consecutive failures,
        #          "open_until": epoch the path reopens,
        #          "logged_at": epoch of the last refusal log}.
        self._breaker = {}
        self._breaker_lock = threading.Lock()
        # Negative cache for failed fetches, opt-in per call via
        # get(neg_ttl=...): cache key -> epoch the failure may be
        # re-asked. Kept apart from _cache so a failure entry can
        # never pose as a (stale) success anywhere.
        self._neg_cache = {}
        # Throttle stamps for the non-numeric-id refusal log (see
        # _bad_id_param / _log_bad_id): (path, param) -> epoch.
        self._bad_id_log_at = {}
        # Safeguard layer (Dec 22, 2026): last-good bookkeeping.
        # _last_ok maps a path to the epoch of its most recent
        # SUCCESSFUL vendor fetch — the health endpoint's "age of
        # the last good data behind this surface" starts here.
        # _stored_at maps a cache key to the epoch its response
        # was stored, so entry_state() can say how old the entry
        # a caller was just served really is (the cache itself
        # stores only the expiry). Successes only: a failure never
        # moves either stamp, so neither can be fooled into
        # calling old data fresh.
        self._last_ok = {}
        self._stored_at = {}
        # _last_empty maps a path to the epoch of its most
        # recent EMPTY answer (a parsed 200 whose response list
        # was empty) from a caller that opted into empty-answer
        # handling (see get()'s empty_neg_ttl). Kept apart from
        # _last_ok on purpose: an empty answer is the vendor
        # answering with NO data, and letting it stamp the
        # last-success clock made the health read claim the
        # statistics path was healthy while no grid ever landed
        # (Dec 22, 2026, landing diagnosis).
        self._last_empty = {}

    def _key_lock(self, key):
        with _LOCK:
            lock = self._key_locks.get(key)
            if lock is None:
                lock = self._key_locks[key] = threading.Lock()
            return lock

    @staticmethod
    def _budget_day():
        """The vendor's quota day: the UTC date."""
        return datetime.now(timezone.utc).date().isoformat()

    def _budget_load(self):
        """Read this client's persisted request count for the
        vendor day out of the durable guard store, once per
        process, and fold it into the in-memory count (the max —
        another incarnation may have spent more). Best-effort:
        no store configured, or any store failure, leaves the
        in-memory count exactly as it was."""
        if self._budget_loaded:
            return
        self._budget_loaded = True
        if not _guard_store_configured():
            return
        conn = None
        try:
            conn = _guard_connect()
            if conn is None:
                return
            conn.execute(_GUARD_TABLE_DDL)
            row = conn.execute(
                "SELECT payload FROM guard_state "
                "WHERE api = '__budget__' AND game_id = ?",
                (self.name,)).fetchone()
            if not row:
                return
            data = json.loads(row[0])
            if data.get("day") != self._budget_day():
                return
            stored = int(data.get("count") or 0)
            if stored > self.daily_budget:
                # Dec 22, 2026 (diagnosis 2): a stored count
                # ABOVE this client's daily budget is one our
                # own spends can never produce — get() hard-
                # stops AT the budget — so the row is corrupt
                # or foreign (an older build's accounting, a
                # stray writer on the shared table). Adopting
                # it would brick the client for the whole
                # vendor day on a number the vendor's own
                # counter contradicts (Dec 22: the vendor
                # showed 4,767 basketball requests while the
                # app-side count stood in the tens of
                # thousands and the props board sat empty).
                # oddsapi's counters carry this exact
                # hardening from the morning fix; adopt the
                # same pattern here: say so LOUD, restart the
                # count at zero, and run this process under
                # halved caps, so a bad row can cost at most
                # half a day — never the whole board. The next
                # budget save overwrites the row with the real
                # count, so the store heals behind us.
                print(f"[aobe-stats] PROPS SUPPLY SILENT RISK: "
                      f"durable budget count for {self.name} "
                      f"is corrupt ({stored} > daily budget "
                      f"{self.daily_budget}); resetting to 0 "
                      f"under halved caps for this process",
                      flush=True)
                self.daily_budget = max(1, self.daily_budget // 2)
                if self.warm_ceiling is not None:
                    self.warm_ceiling = max(
                        1, self.warm_ceiling // 2)
                stored = 0
            elif stored:
                # The fold is the one production fact the Dec
                # 22 diagnoses had to take on faith (the
                # guard-store row could not be read from the
                # build environment). Put it in the log by
                # default — this load runs once per process,
                # so the line costs nothing and the next
                # incident starts from evidence.
                print(f"[aobe-stats] api-sports {self.name}: "
                      f"durable budget count folded: {stored} "
                      f"for {self._budget_day()} (daily budget "
                      f"{self.daily_budget})", flush=True)
            with _LOCK:
                today = self._budget_day()
                if stored > self._counts.get(today, 0):
                    self._counts[today] = stored
                if stored > self._budget_saved:
                    self._budget_saved = stored
        except Exception:
            pass
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass

    def _budget_save(self, count):
        """Write this client's request count for the vendor day
        into the durable guard store, so a restart resumes the
        count instead of granting a fresh allowance. Best-effort:
        any failure leaves the in-memory guard in charge."""
        if not _guard_store_configured():
            self._budget_saved = count
            self._budget_save_at = time.time()
            return
        conn = None
        try:
            conn = _guard_connect()
            if conn is None:
                return
            conn.execute(_GUARD_TABLE_DDL)
            conn.execute(
                "INSERT INTO guard_state (api, game_id, payload, "
                "updated_at) VALUES ('__budget__', ?, ?, ?) "
                "ON CONFLICT(api, game_id) DO UPDATE SET "
                "payload = excluded.payload, "
                "updated_at = excluded.updated_at",
                (self.name,
                 json.dumps({"day": self._budget_day(),
                             "count": count}),
                 time.time()))
            conn.commit()
            self._budget_saved = count
            self._budget_save_at = time.time()
        except Exception:
            pass
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass

    def requests_today(self):
        return self._counts.get(self._budget_day(), 0)

    def _refund_undelivered(self):
        """Give back one daily-budget count for a request that
        provably never reached the vendor (see _undelivered).

        Dec 22, 2026 (diagnosis 2): get() has always counted a
        request BEFORE the fetch, and the count is mirrored
        into the durable store — so a stretch of DNS/connection
        failures (a host or egress outage) burned the vendor
        day's budget on requests the vendor never saw, and the
        durable fold then kept the warm gate — and eventually
        the budget itself — closed for the rest of the day
        while the vendor's own counter sat nearly idle (Dec
        22: vendor 4,767 basketball requests against an
        app-side count in the tens of thousands, the props
        board empty all day). The refund reconciles the app's
        accounting to the vendor's: our count can no longer
        outrun what the vendor can have seen by more than the
        requests in flight. The failure still feeds the
        circuit breaker (_note_failure runs exactly as before)
        — a dead path must stop being re-bought; only the
        budget is made whole."""
        with _LOCK:
            today = self._budget_day()
            current = self._counts.get(today, 0)
            if current > 0:
                self._counts[today] = current - 1
        # The durable mirror now overstates the day; force the
        # next get() to re-save promptly instead of waiting out
        # the throttle, so a restart cannot fold the phantom
        # back in.
        self._budget_save_at = 0.0
        now = time.time()
        if now - self._refund_log_at >= 300:
            self._refund_log_at = now
            print(f"[aobe-stats] api-sports {self.name}: "
                  f"undelivered request refunded — the daily "
                  f"count tracks requests the vendor saw, "
                  f"not attempts that never left", flush=True)

    def _pace_wait(self):
        """Take a start slot in this client's rolling window,
        sleeping until one frees. The window mirrors the vendor's
        per-minute rule (see PACE_RATE_PER_MIN): under the limit
        the take is instant, so a page's parallel build never
        feels it; a sustained crawl queues at the window's edge
        instead of tripping the vendor's limiter — the failure
        pattern behind Dec 16, 2026's empty boards. Cache hits
        never call this; only real fetches take a slot.

        Dec 22, 2026 (spiral fix): starts are also SPACED, not
        just counted. The window count alone let a whole window's
        worth of starts fire in the same second — a boot storm or
        a warm pass released up to the per-minute cap instantly,
        and the vendor's limiter, which watches the same minute
        from the other side, answered the burst with 429s even
        though the minute's total was legal. Starts now reserve
        slots at least window/limit apart (0.6s at the 100/min
        default): the sustained rate is unchanged, the burst
        shape that drew the refusals is gone, and the first call
        after an idle stretch is still instant."""
        if self._pace_limit <= 0:
            return
        interval = self._pace_window / self._pace_limit
        while True:
            with self._pace_lock:
                now = time.monotonic()
                cutoff = now - self._pace_window
                while self._pace_starts \
                        and self._pace_starts[0] <= cutoff:
                    self._pace_starts.popleft()
                earliest = now
                if self._pace_starts:
                    earliest = max(
                        earliest,
                        self._pace_starts[-1] + interval)
                    if len(self._pace_starts) >= self._pace_limit:
                        earliest = max(
                            earliest,
                            self._pace_starts[0]
                            + self._pace_window)
                if earliest <= now:
                    self._pace_starts.append(now)
                    return
                wait = earliest - now
            if wait > 0:
                time.sleep(min(wait, 1.0))

    # -- failure circuit breaker (Dec 20, 2026) --------------------
    # Dec 22, 2026 (spiral fix): breakers are keyed by
    # (path, lane). A lane is a caller class on the same path:
    # the game-page team-stats fetches ride lane "page", the
    # basketball season aggregation — which fans out up to 20
    # statistics calls per upcoming game — rides lane
    # "aggregate", and everything else rides the default lane.
    # Before lanes, one breaker per path meant the aggregation's
    # failure bursts tripped the breaker the page path reads,
    # and the page path sat blind behind a window it did nothing
    # to earn. Lanes keep a burst in the class that caused it.
    @staticmethod
    def _breaker_new_state():
        return {"streak": 0, "open_until": 0.0, "logged_at": 0.0,
                "fail_kind": None, "fail_at": 0.0, "probing": False}

    def _breaker_left(self, path, lane=""):
        """Seconds left on this path+lane's open breaker, or 0.0."""
        with self._breaker_lock:
            st = self._breaker.get((path, lane))
            if st and st["open_until"] > time.time():
                return st["open_until"] - time.time()
        return 0.0

    def _breaker_gate(self, path, lane=""):
        """Decide whether a fetch on this path+lane may proceed:
        ("go", 0.0) normally; ("probe", 0.0) when the breaker has
        tripped before, its window has expired, and this call is
        elected the single half-open trial; ("blocked", seconds)
        while the window runs or another probe is in flight.

        Dec 22, 2026 (spiral fix): the old shape had no half-open
        state — the moment a 300s window expired, EVERY queued
        caller fired at once, the burst drew fresh refusals, and
        three strikes re-tripped the breaker before a single
        landing could reset it. Now exactly one trial call tests
        the water; its success clears the breaker outright (see
        _note_success), its failure re-opens for one window, and
        everyone else keeps serving the fallback meanwhile."""
        now = time.time()
        with self._breaker_lock:
            st = self._breaker.get((path, lane))
            if not st:
                return "go", 0.0
            if st["open_until"] > now:
                return "blocked", st["open_until"] - now
            threshold = int(_pace_env("AOBE_BREAKER_THRESHOLD",
                                      BREAKER_THRESHOLD))
            if st["streak"] < threshold:
                return "go", 0.0
            if st.get("probing"):
                return "blocked", 1.0
            st["probing"] = True
            return "probe", 0.0

    def _breaker_probe_done(self, path, lane=""):
        """Release the half-open probe slot without a verdict —
        for exits that neither succeeded nor failed at the vendor
        (our own daily-budget refusal): the next caller becomes
        the probe instead of the lane wedging shut forever."""
        with self._breaker_lock:
            st = self._breaker.get((path, lane))
            if st:
                st["probing"] = False

    def _breaker_refused(self, path, left, lane=""):
        """Serve a breaker refusal: log it (throttled to one line
        per minute per path+lane — the trip itself logs loud in
        _note_failure) and let the caller fall back."""
        now = time.time()
        with self._breaker_lock:
            st = self._breaker.setdefault(
                (path, lane), self._breaker_new_state())
            quiet = now - st["logged_at"] < 60.0
            if not quiet:
                st["logged_at"] = now
        if not quiet:
            print(f"[aobe-stats] api-sports {self.name}: CIRCUIT "
                  f"BREAKER open for {path}"
                  f"{f' [{lane}]' if lane else ''} "
                  f"({left:.0f}s left) — "
                  f"serving stale/fallback, no request spent",
                  flush=True)

    def _note_failure(self, path, key=None, neg_ttl=0, kind="errors",
                      lane=""):
        """Record one failed fetch: remember the failure against
        the key when the caller opted into negative caching, and
        advance the path+lane's breaker streak — tripping it LOUD
        at the threshold. Our own budget refusal never lands here:
        it is not the vendor failing. kind names WHY the fetch
        failed ("ratelimit", "http", "transport", "errors") and
        is kept with its timestamp for _ratelimited_recently."""
        if neg_ttl and key is not None:
            with _LOCK:
                self._neg_cache[key] = time.time() + neg_ttl
        threshold = int(_pace_env("AOBE_BREAKER_THRESHOLD",
                                  BREAKER_THRESHOLD))
        if path == STATS_PATH:
            open_s = _pace_env("AOBE_STATS_BREAKER_OPEN_S",
                               STATS_BREAKER_OPEN_S)
        else:
            open_s = _pace_env("AOBE_BREAKER_OPEN_S", BREAKER_OPEN_S)
        with self._breaker_lock:
            st = self._breaker.setdefault(
                (path, lane), self._breaker_new_state())
            st["streak"] += 1
            st["fail_kind"] = kind
            st["fail_at"] = time.time()
            st["probing"] = False
            trip = st["streak"] >= threshold \
                and st["open_until"] <= time.time()
            if trip:
                st["open_until"] = time.time() + open_s
        if trip:
            print(f"[aobe-stats] api-sports {self.name}: CIRCUIT "
                  f"BREAKER TRIPPED for {path}"
                  f"{f' [{lane}]' if lane else ''} after "
                  f"{threshold} consecutive failures — path "
                  f"paused {open_s:.0f}s; player-stats callers "
                  f"fall back instead of re-paying for refusals",
                  flush=True)

    def _note_success(self, path, key=None, lane=""):
        """A success on the path+lane resets its breaker streak
        and clears any negative-cache entry for the key."""
        self._last_ok[path] = time.time()
        with self._breaker_lock:
            self._breaker.pop((path, lane), None)
        if key is not None:
            with _LOCK:
                self._neg_cache.pop(key, None)

    def _ratelimited_recently(self, path, within_s=120.0, lane=""):
        """True when this path's most recent failure, inside the
        window, was the vendor's per-minute rate limit (an HTTP
        429 or a rateLimit errors envelope). The param-spelling
        fallbacks in provider.py consult this before firing
        their twin call: the twin exists to survive a wrong
        param guess on a HEALTHY vendor (its refusal is a
        validation error, never a rate limit, so the twin still
        fires then), but under a rate-limit refusal the twin
        can only buy a second refusal and a second breaker
        strike — on Dec 22, 2026 that doubling is part of how
        the statistics breaker kept re-tripping inside a
        single 429 window."""
        with self._breaker_lock:
            st = self._breaker.get((path, lane))
            if not st:
                return False
            return st.get("fail_kind") == "ratelimit" \
                and time.time() - st.get("fail_at", 0.0) < within_s

    # -- safeguard read-outs (Dec 22, 2026) -----------------------
    # Read-only views over the state above, for the /admin/health
    # endpoint. None of them spends a request, takes a lock for
    # longer than a dict read, or mutates anything: health must
    # never become a load on the thing it watches.

    def last_ok_age(self, path, now=None):
        """Seconds since this path's last SUCCESSFUL vendor
        fetch, or None when this process has never landed one."""
        at = self._last_ok.get(path)
        if at is None:
            return None
        return (time.time() if now is None else now) - at

    def last_empty_age(self, path, now=None):
        """Seconds since this path's last EMPTY answer (a parsed
        200 with an empty response list) from a caller using
        empty-answer handling, or None when no caller has drawn
        one this process. The split from last_ok_age is the
        point: a path can be answering promptly and still be
        landing nothing."""
        at = self._last_empty.get(path)
        if at is None:
            return None
        return (time.time() if now is None else now) - at

    def breaker_state(self, path, now=None, lane=""):
        """The path+lane's circuit-breaker state as plain data:
        whether it is open (and for how much longer), the
        current failure streak, and the last failure's kind and
        age. A path with no recorded failures reads as closed
        with a zero streak."""
        now = time.time() if now is None else now
        with self._breaker_lock:
            st = self._breaker.get((path, lane))
            if not st:
                return {"open": False, "seconds_left": 0.0,
                        "streak": 0, "fail_kind": None,
                        "fail_age_s": None}
            left = max(0.0, st.get("open_until", 0.0) - now)
            fail_at = st.get("fail_at") or 0.0
            return {"open": left > 0, "seconds_left": left,
                    "streak": st.get("streak", 0),
                    "fail_kind": st.get("fail_kind"),
                    "fail_age_s": (now - fail_at) if fail_at
                    else None}

    def entry_state(self, path, params=None):
        """The cache entry behind one exact ask, as plain data:
        {"stale": bool, "age_s": float} — stale when the entry's
        freshness window has passed (it is last-good data being
        served under the degraded-mode rule), age_s the seconds
        since the vendor answer was stored. None when this ask
        has no entry at all. Lets a caller that just received
        data say honestly how old it is."""
        params = {k: v for k, v in (params or {}).items()
                  if v is not None}
        key = (path, tuple(sorted(params.items())))
        with _LOCK:
            hit = self._cache.get(key)
            stored = self._stored_at.get(key)
        if hit is None or stored is None:
            return None
        now = time.time()
        return {"stale": hit[0] <= now, "age_s": now - stored}

    def _log_bad_id(self, path, name, value):
        """Loud, throttled refusal of a non-numeric id param
        (see _bad_id_param): one line per (path, param) per 5
        minutes, naming the offending value so the caller can
        be found from the log alone. No request is spent and
        the breaker never hears about it — the vendor did not
        fail; the caller did."""
        now = time.time()
        key = (path, name)
        if now - self._bad_id_log_at.get(key, 0.0) < 300:
            return
        self._bad_id_log_at[key] = now
        print(f"[aobe-stats] api-sports {self.name}: REFUSED "
              f"{path} with non-numeric {name}={value!r} — no "
              f"request spent; the caller passed an id this "
              f"API never issues", flush=True)

    def get(self, path, params=None, ttl=TTL_SLATE, neg_ttl=0,
            lane="", empty_neg_ttl=0):
        if not vendor_calls_enabled():
            # THE CUTOVER (Dec 25, 2026): AOBE Stats runs on
            # the ESPN-fed pipe only. Every vendor transport
            # refuses here, at the single door all API-Sports
            # calls pass through, so no caller — page path,
            # warmer, props build — can reach the vendor while
            # the cut is on. Callers already treat None as
            # "vendor silent" (the pipe fallback serves).
            # Rollback is one env flip: AOBE_VENDOR_CALLS=1
            # re-opens this door and the dual-run resumes.
            return None
        if not self.api_key:
            return None
        self._budget_load()
        params = {k: v for k, v in (params or {}).items() if v is not None}
        bad = _bad_id_param(params)
        if bad is not None:
            # A non-numeric id can only draw the vendor's
            # validation refusal; refuse it here, before the
            # cache, the budget, the pacing and the breaker
            # ever hear about it (see _bad_id_param).
            self._log_bad_id(path, bad[0], bad[1])
            return None
        key = (path, tuple(sorted(params.items())))
        now = time.time()
        with _LOCK:
            hit = self._cache.get(key)
            if hit and hit[0] > now:
                return hit[1]
        # Serialize twin requests for the same key: parallel game-page
        # builds ask for the same box scores at the same moment, and
        # only the first should pay for the call — the rest read the
        # cache entry it stores. Different keys still fetch in
        # parallel; the budget count and cache stay under _LOCK.
        with self._key_lock(key):
            now = time.time()
            with _LOCK:
                hit = self._cache.get(key)
                if hit and hit[0] > now:
                    return hit[1]
                neg_left = self._neg_cache.get(key, 0.0) - now \
                    if neg_ttl else 0.0
            if neg_left > 0:
                # This exact ask already failed inside the
                # caller's negative-cache window: re-asking would
                # re-pay for the same refusal (Dec 20, 2026).
                return hit[1] if hit else None
            gate, left = self._breaker_gate(path, lane)
            if gate == "blocked":
                self._breaker_refused(path, left, lane)
                return hit[1] if hit else None
            probing = gate == "probe"
            with _LOCK:
                today = self._budget_day()
                count = self._counts.get(today, 0)
                if count >= self.daily_budget:
                    print(f"[aobe-stats] api-sports {self.name}: daily budget "
                          f"reached ({count}/{self.daily_budget}); serving "
                          f"stale cache or fallback for {path}", flush=True)
                    if probing:
                        # Our own refusal is no verdict on the
                        # vendor: hand the trial slot back.
                        self._breaker_probe_done(path, lane)
                    return hit[1] if hit else None
                self._counts[today] = count + 1
                count += 1
            # Mirror the count into the durable store (throttled:
            # every 20 requests or 30 seconds) so a restart picks
            # the count up instead of starting the day over.
            if count - self._budget_saved >= 20 \
                    or now - self._budget_save_at >= 30:
                self._budget_save(count)
            # Pace the start of the actual fetch (see _pace_wait):
            # the daily budget guards the day; this guards the
            # minute, which is where the vendor was refusing us.
            self._pace_wait()
            url = self.base + path
            if params:
                url += "?" + urllib.parse.urlencode(params)
            req = urllib.request.Request(
                url, headers={"x-apisports-key": self.api_key,
                              "Accept": "application/json"})
            try:
                with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
                    payload = json.loads(resp.read().decode("utf-8"))
            except Exception as exc:  # HTTP error, timeout, bad JSON, no net
                envelope = _http_error_envelope(exc)
                if envelope is not None:
                    # The vendor answered with a non-200 status
                    # AND its errors envelope (Dec 22, 2026,
                    # diagnosis 3): quote the envelope exactly as
                    # the 200-with-errors path below does, so a
                    # refusal's reason is in the log in the
                    # vendor's own words either way.
                    print(f"[aobe-stats] api-sports {self.name}: "
                          f"GET {path} returned errors "
                          f"{envelope!r} (HTTP {exc.code}) — "
                          f"request #{count} today", flush=True)
                    kind = "ratelimit" if exc.code == 429 \
                        or _errors_ratelimit(envelope) else "http"
                else:
                    print(f"[aobe-stats] api-sports {self.name}: "
                          f"GET {path} failed "
                          f"({exc.__class__.__name__}) — request "
                          f"#{count} today", flush=True)
                    kind = "transport"
                if _undelivered(exc):
                    # The vendor never saw this one; do not let
                    # it spend the day (see _refund_undelivered).
                    self._refund_undelivered()
                self._note_failure(path, key, neg_ttl, kind, lane)
                # Degraded mode (Dec 22, 2026 safeguards): a
                # failed fetch serves the last-good entry when
                # one exists — the same stale answer the breaker
                # and budget refusals above already give. The
                # entry's age stays readable via entry_state(),
                # so callers can label it honestly.
                return hit[1] if hit else None
            errors = payload.get("errors") if isinstance(payload, dict) else None
            if errors:
                print(f"[aobe-stats] api-sports {self.name}: GET {path} "
                      f"returned errors {errors!r} — request #{count} today",
                      flush=True)
                # Dec 22, 2026 (landing fix): the lane MUST be
                # passed here. This call dropped it, so every
                # 200-with-errors refusal — the evening's dominant
                # refusal shape — was charged to the DEFAULT lane:
                # the page lane's breaker never tripped (health
                # read breaker_open=false over bare grids for
                # hours), _ratelimited_recently looked in the
                # page lane and found nothing, so the param-
                # spelling twins kept firing into rate limits,
                # and a page-lane probe's verdict never cleared
                # its probing flag.
                self._note_failure(
                    path, key, neg_ttl,
                    "ratelimit" if _errors_ratelimit(errors)
                    else "errors", lane)
                return hit[1] if hit else None  # stale, see above
            response = payload.get("response") if isinstance(payload, dict) else None
            if not isinstance(response, list):
                print(f"[aobe-stats] api-sports {self.name}: GET {path} "
                      f"malformed envelope — request #{count} today",
                      flush=True)
                self._note_failure(path, key, neg_ttl, "errors", lane)
                return hit[1] if hit else None  # stale, see above
            if not response and empty_neg_ttl:
                # Dec 22, 2026 (landing fix): the vendor answered
                # with NO rows. For a caller that opted in (the
                # team-statistics fetches for live/final games),
                # an empty answer is not a success: do not stamp
                # the last-ok clock with it, do not cache it for
                # the caller's full TTL (a final's first empty
                # answer used to freeze its grid for the whole
                # 3600s finals TTL), and do not feed the breaker
                # (a just-tipped game honestly has no statistics
                # yet). Negative-cache the ask for empty_neg_ttl
                # so the retry cadence, not the cache, decides
                # when to ask again, and stamp the empty clock
                # so health can name the condition.
                self._last_empty[path] = time.time()
                with _LOCK:
                    self._neg_cache[key] = \
                        time.time() + empty_neg_ttl
                print(f"[aobe-stats] api-sports {self.name}: GET {path} "
                      f"{params or ''} answered EMPTY — request "
                      f"#{count} today", flush=True)
                return hit[1] if hit else None  # stale, see above
            print(f"[aobe-stats] api-sports {self.name}: GET {path} "
                  f"{params or ''} — request #{count} today", flush=True)
            self._note_success(path, key, lane)
            with _LOCK:
                self._cache[key] = (now + ttl, response)
                self._stored_at[key] = time.time()
            return response


# ---------------------------------------------------------------------------
# Line snapshots: our own opening-vs-current history, one JSON file.
# Every odds fetch that yields a spread/total appends a point (when the
# line changed); the series is the file's list, open = first point,
# now = last point. Falls back cleanly when the file does not exist.
# ---------------------------------------------------------------------------

# The snapshot store is cached in memory, keyed by the file's
# (path, mtime, size): this process is the file's only writer, so
# the cache is authoritative between its own writes, and the
# signature check keeps a swapped SNAPSHOT_PATH (tests) or an
# externally replaced file honest. Before Dec 16, 2026 every
# _apply_snapshots on every game-page render re-read the whole
# JSON file, and every odds poll rewrote it in full under the
# global lock — on a 66-game slate with live odds polling every
# minute, renders and the warmer spent the evening queuing on
# file IO that almost never changed anything.
_SNAP_CACHE = {"path": None, "sig": None, "data": None}


def _snap_sig(path):
    try:
        st = os.stat(path)
        return (st.st_mtime_ns, st.st_size)
    except OSError:
        return None


def _load_snapshots_locked():
    """_load_snapshots with _LOCK already held (record_line_snapshot
    works inside the lock). The file read itself happens under the
    lock: it is rare now (first load, or the file changed on disk),
    and keeping it inside keeps the cache swap atomic."""
    sig = _snap_sig(SNAPSHOT_PATH)
    if _SNAP_CACHE["data"] is not None \
            and _SNAP_CACHE["path"] == SNAPSHOT_PATH \
            and _SNAP_CACHE["sig"] == sig:
        return _SNAP_CACHE["data"]
    try:
        with open(SNAPSHOT_PATH, encoding="utf-8") as fh:
            data = json.load(fh)
        if not isinstance(data, dict):
            data = {}
    except Exception:
        data = {}
    _SNAP_CACHE.update(path=SNAPSHOT_PATH, sig=sig, data=data)
    return data


def _load_snapshots():
    """The snapshot store dict. Callers must not mutate the
    returned dict except through record_line_snapshot."""
    with _LOCK:
        return _load_snapshots_locked()


_PRUNE_EPOCH = {"at": 0.0}
_PRUNE_EVERY_S = 3600.0


def record_line_snapshot(game_id, league, spread, total):
    """Serialized wrapper: concurrent snapshot writes hold
    _SNAP_WRITE_LOCK end to end (build + file write), so no
    writer can overwrite another's update — while _LOCK itself
    is only ever held for the in-memory build."""
    with _SNAP_WRITE_LOCK:
        return _record_line_snapshot_inner(game_id, league, spread, total)


def _record_line_snapshot_inner(game_id, league, spread, total):
    """Append {ts, spread, total} for a game when it is new or changed.
    Returns the game's full snapshot list. A poll whose line is
    unchanged (and prunes nothing) writes nothing.

    Dec 18, 2026 (dial-in pass, item 2): the file WRITE no longer
    happens under the module-global _LOCK. The new store is built
    under the lock, the lock is released, and only then is the
    file written — a slow disk can no longer queue every fetch
    (ApiSportsClient.get takes the same _LOCK) behind file IO.
    The week-old prune likewise runs at most once an hour instead
    of on every call."""
    payload = None
    with _LOCK:
        store = _load_snapshots_locked()
        entry = store.setdefault(str(game_id), {"league": league, "snapshots": []})
        snaps = entry["snapshots"]
        changed = False
        if not snaps or snaps[-1]["spread"] != spread or snaps[-1]["total"] != total:
            snaps.append({
                "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "spread": spread, "total": total,
            })
            entry["snapshots"] = snaps[-200:]
            changed = True
        now_mono = time.monotonic()
        if now_mono - _PRUNE_EPOCH["at"] >= _PRUNE_EVERY_S:
            _PRUNE_EPOCH["at"] = now_mono
            cutoff = (datetime.now(timezone.utc) - timedelta(days=7)).isoformat()
            pruned = {gid: e for gid, e in store.items()
                      if e["snapshots"] and e["snapshots"][-1]["ts"] >= cutoff}
            if len(pruned) != len(store):
                store = pruned
                _SNAP_CACHE.update(path=SNAPSHOT_PATH,
                                   sig=_SNAP_CACHE.get("sig"), data=store)
                changed = True
        result = list(store.get(str(game_id), entry)["snapshots"])
        if changed:
            payload = (store, json.dumps(store))
    if payload is not None:
        store, text = payload
        try:
            os.makedirs(os.path.dirname(SNAPSHOT_PATH) or DATA_DIR,
                        exist_ok=True)
            tmp = SNAPSHOT_PATH + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                fh.write(text)
            os.replace(tmp, SNAPSHOT_PATH)
            with _LOCK:
                _SNAP_CACHE.update(path=SNAPSHOT_PATH,
                                   sig=_snap_sig(SNAPSHOT_PATH),
                                   data=store)
        except Exception as exc:
            print(f"[aobe-stats] snapshot write failed: {exc}", flush=True)
    return result


# ---------------------------------------------------------------------------
# Proven box-score verdicts: the merged-record filter in provider.py
# decides whether a final on a team's record is really that team's
# game by probing the game's player box score. A final's box score
# never changes, so a verdict proven once is proven for good — but
# the proof is a live fetch, and a build that lands in a burst of
# failed fetches (a deploy's warm-up frenzy against a daily quota
# the app cannot see) must not be allowed to un-prove it. Proven
# verdicts are therefore written through to disk, beside the line
# snapshots, and read back by every later build and process. Only
# definitive answers are stored: a fetch that failed proves
# nothing and is never recorded.
# ---------------------------------------------------------------------------

AF_VERDICTS_PATH = os.path.join(DATA_DIR, "af_box_verdicts.json")


def load_af_verdicts():
    try:
        with open(AF_VERDICTS_PATH, encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def record_af_verdict(key, rec):
    """Write through one proven verdict (see the note above).
    Entries are pruned by age on write; the key already pins the
    exact fixture row the verdict was proven on, so a stale entry
    can never be mistaken for a different game.

    Dec 18, 2026 (dial-in item 2): the whole-file rewrite happens
    AFTER _LOCK is released, same as record_line_snapshot. The
    load-merge-write sequence serializes on _VERDICT_WRITE_LOCK
    instead, so concurrent writers never lose each other's
    verdicts while the fetch path stays unblocked."""
    with _VERDICT_WRITE_LOCK, _LOCK:
        store = load_af_verdicts()
        rec = dict(rec)
        rec["ts"] = datetime.now(timezone.utc).isoformat(
            timespec="seconds")
        store[key] = rec
        cutoff = (datetime.now(timezone.utc)
                  - timedelta(days=150)).isoformat()
        store = {k: v for k, v in store.items()
                 if (v or {}).get("ts", "") >= cutoff}
        text = json.dumps(store)
        try:
            os.makedirs(os.path.dirname(AF_VERDICTS_PATH) or DATA_DIR,
                        exist_ok=True)
            tmp = AF_VERDICTS_PATH + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                fh.write(text)
            os.replace(tmp, AF_VERDICTS_PATH)
        except Exception as exc:
            print(f"[aobe-stats] verdict write failed: {exc}",
                  flush=True)
    return store


def line_open_now(game_id):
    """(spread_open, total_open, spread_now, total_now, history) built
    from snapshots, or None when no snapshot exists for the game."""
    snaps = _load_snapshots().get(str(game_id), {}).get("snapshots") or []
    if not snaps:
        return None
    first, last = snaps[0], snaps[-1]
    return (first["spread"], first["total"], last["spread"], last["total"],
            list(snaps))


# ---------------------------------------------------------------------------
# Team abbreviations. The payloads are checked for a "code" first; these
# tables cover the common case where a games payload omits it.
# ---------------------------------------------------------------------------

NFL_CODES = {
    "Arizona Cardinals": "ARI", "Atlanta Falcons": "ATL",
    "Baltimore Ravens": "BAL", "Buffalo Bills": "BUF",
    "Carolina Panthers": "CAR", "Chicago Bears": "CHI",
    "Cincinnati Bengals": "CIN", "Cleveland Browns": "CLE",
    "Dallas Cowboys": "DAL", "Denver Broncos": "DEN",
    "Detroit Lions": "DET", "Green Bay Packers": "GB",
    "Houston Texans": "HOU", "Indianapolis Colts": "IND",
    "Jacksonville Jaguars": "JAX", "Kansas City Chiefs": "KC",
    "Las Vegas Raiders": "LV", "Los Angeles Chargers": "LAC",
    "Los Angeles Rams": "LAR", "Miami Dolphins": "MIA",
    "Minnesota Vikings": "MIN", "New England Patriots": "NE",
    "New Orleans Saints": "NO", "New York Giants": "NYG",
    "New York Jets": "NYJ", "Philadelphia Eagles": "PHI",
    "Pittsburgh Steelers": "PIT", "San Francisco 49ers": "SF",
    "Seattle Seahawks": "SEA", "Tampa Bay Buccaneers": "TB",
    "Tennessee Titans": "TEN", "Washington Commanders": "WAS",
}

NBA_CODES = {
    "Atlanta Hawks": "ATL", "Boston Celtics": "BOS",
    "Brooklyn Nets": "BKN", "Charlotte Hornets": "CHA",
    "Chicago Bulls": "CHI", "Cleveland Cavaliers": "CLE",
    "Dallas Mavericks": "DAL", "Denver Nuggets": "DEN",
    "Detroit Pistons": "DET", "Golden State Warriors": "GSW",
    "Houston Rockets": "HOU", "Indiana Pacers": "IND",
    "Los Angeles Clippers": "LAC", "Los Angeles Lakers": "LAL",
    "Memphis Grizzlies": "MEM", "Miami Heat": "MIA",
    "Milwaukee Bucks": "MIL", "Minnesota Timberwolves": "MIN",
    "New Orleans Pelicans": "NOP", "New York Knicks": "NYK",
    "Oklahoma City Thunder": "OKC", "Orlando Magic": "ORL",
    "Philadelphia 76ers": "PHI", "Phoenix Suns": "PHX",
    "Portland Trail Blazers": "POR", "Sacramento Kings": "SAC",
    "San Antonio Spurs": "SAS", "Toronto Raptors": "TOR",
    "Utah Jazz": "UTA", "Washington Wizards": "WAS",
}


def team_abbr(team, table=None):
    """Abbreviation for an API team object: its own "code" when the
    payload carries one, else the lookup table, else initials."""
    code = (team or {}).get("code")
    if code:
        return str(code).upper()
    name = (team or {}).get("name", "")
    if table and name in table:
        return table[name]
    words = [w for w in re.split(r"[^A-Za-z]+", name) if w]
    return "".join(w[0] for w in words)[:4].upper() or "?"


# ---------------------------------------------------------------------------
# Odds parsing (soccer-framework shape, shared by the AF and basketball
# v1 hosts). A response is a list of
# per-game entries, each with "bookmakers": [{name, bets: [{name,
# values: [{value, odd}]}]}]. UNVERIFIED: exact value label formats.
# ---------------------------------------------------------------------------

_SPREAD_BETS = ("asian handicap", "handicap", "point spread", "spread")
_TOTAL_BETS = ("over/under", "goals over/under", "points over/under",
               "total points", "total")
_SPREAD_RE = re.compile(r"(home|away)?\s*([+-]?\d+(?:\.\d+)?)", re.I)
_TOTAL_RE = re.compile(r"over\s+(\d+(?:\.\d+)?)", re.I)
_PROP_VALUE_RE = re.compile(r"^(.+?)\s+(?:over|under)\s+(\d+(?:\.\d+)?)", re.I)

# Bet-name keyword -> (market label, normalized stat label). The market
# labels and stat labels match the mock props layer exactly.
_PROP_MARKETS = (
    ("passing", "Passing Yards", "Pass Yds"),
    ("rushing", "Rushing Yards", "Rush Yds"),
    ("receiving", "Receiving Yards", "Rec Yds"),
    ("receptions", "Receptions", "Rec"),
    ("points", "Points", "Pts"),
    ("rebounds", "Rebounds", "Reb"),
    ("assists", "Assists", "Ast"),
    ("three", "Threes", "3PT"),
    ("3pt", "Threes", "3PT"),
    ("threes", "Threes", "3PT"),
)


def _iter_bets(response):
    for entry in response or []:
        if not isinstance(entry, dict):
            continue
        for book in entry.get("bookmakers") or []:
            for bet in (book or {}).get("bets") or []:
                yield bet


def parse_soccer_style_lines(response):
    """(spread, total) from the first bookmaker that offers them.
    Spread is home-perspective (-3.5 = home favored), matching the
    normalized dict. Either element may be None; (None, None) when the
    payload carries nothing usable."""
    spread = total = None
    for bet in _iter_bets(response):
        name = str(bet.get("name", "")).lower()
        values = bet.get("values") or []
        if spread is None and any(k in name for k in _SPREAD_BETS):
            for v in values:
                m = _SPREAD_RE.match(str(v.get("value", "")).strip())
                if not m:
                    continue
                side, num = (m.group(1) or "home").lower(), float(m.group(2))
                spread = num if side == "home" else -num
                break
        if total is None and any(k in name for k in _TOTAL_BETS):
            for v in values:
                m = _TOTAL_RE.search(str(v.get("value", "")))
                if m:
                    total = float(m.group(1))
                    break
        if spread is not None and total is not None:
            break
    return spread, total


def parse_player_prop_lines(response):
    """Player prop lines from odds player markets, where a book offers
    them: {player-slug: [(market, stat, line)]}. UNVERIFIED label
    format ("Patrick Mahomes Over 274.5" inside a "Player Passing
    Yards"-style bet); returns {} when nothing parses."""
    out = {}
    for bet in _iter_bets(response):
        name = str(bet.get("name", "")).lower()
        match = next((mk for mk in _PROP_MARKETS if mk[0] in name), None)
        if match is None:
            continue
        _, market, stat = match
        for v in bet.get("values") or []:
            m = _PROP_VALUE_RE.match(str(v.get("value", "")).strip())
            if not m:
                continue
            slug = slugify(m.group(1))
            line = float(m.group(2))
            props = out.setdefault(slug, [])
            if (market, stat, line) not in props:
                props.append((market, stat, line))
    return out


# ---------------------------------------------------------------------------
# Generic statistics flattening. The statistics payloads differ per host
# and some field names are UNVERIFIED, so the mappers flatten whatever
# arrives into {normalized-key: scalar} and pick stats out by keyword.
# ---------------------------------------------------------------------------

def _flatten_stats(node, prefix="", out=None):
    if out is None:
        out = {}
    if isinstance(node, dict):
        # {"label"/"type": name, "value": x} pair: store the value at the
        # pair's key, and also flatten inside it when it is a group dict
        # (e.g. value {"total": 30, "attempts": 65} -> key_total, ...).
        label = node.get("label") or node.get("type")
        if label is not None and "value" in node:
            key = re.sub(r"[^a-z0-9]+", "_", str(label).lower()).strip("_")
            full = (prefix + key).strip("_")
            out[full] = node["value"]
            if isinstance(node["value"], dict):
                _flatten_stats(node["value"], full + "_", out)
            return out
        for k, v in node.items():
            key = re.sub(r"[^a-z0-9]+", "_", str(k).lower()).strip("_")
            _flatten_stats(v, prefix + key + "_", out)
    elif isinstance(node, list):
        for item in node:
            _flatten_stats(item, prefix, out)
    else:
        if prefix:
            out[prefix.rstrip("_")] = node
    return out


def _situational_rate(flat, needle):
    """A made/attempts rate ("3rd Down", "Red Zone") from flattened
    stats in whatever shape it arrived: a combined "5/8" string, a
    group dict, separate made + attempts keys, or a bare percentage."""
    for key, value in flat.items():
        if needle in key and isinstance(value, str) and "/" in value:
            return _rate_label(value)
    for key, value in flat.items():
        if needle in key and isinstance(value, dict):
            label = _rate_label(value)
            if label:
                return label
    made = att = None
    for key, value in flat.items():
        if needle not in key:
            continue
        if "attempt" in key:
            att = _num(value)
        elif any(w in key for w in ("conversion", "made", "success", "score")):
            made = _num(value)
    if made is not None and att:
        return f"{made:g}/{att:g} · {round(100.0 * made / att)}%"
    for key, value in flat.items():
        if needle in key and "percent" in key:
            pct = _num(value)
            if pct is not None:
                return f"{pct:g}%"
    return None


def _pick(flat, *needles):
    """First flattened value whose key contains all the needles."""
    for key, value in flat.items():
        if all(n in key for n in needles):
            return value
    return None


def _made_attempts(value):
    """(made, attempts) from "5/8", {"made"/"conversions", "attempts"},
    a percentage-only value, or a bare number (attempts unknown)."""
    if value is None:
        return None, None
    if isinstance(value, dict):
        flat = _flatten_stats(value)
        made = _num(_pick(flat, "made")) or _num(_pick(flat, "conversion")) \
            or _num(_pick(flat, "success")) or _num(flat.get("value"))
        att = _num(_pick(flat, "attempt"))
        return made, att
    if isinstance(value, str) and "/" in value:
        parts = value.split("/")
        if len(parts) == 2:
            return _num(parts[0]), _num(parts[1])
    return _num(value), None


def _rate_label(value):
    """Format a situational rate the mock way: "3/3 · 100%", "54%",
    or None when there is nothing to show."""
    made, att = _made_attempts(value)
    if made is None:
        return None
    if att:
        pct = round(100.0 * made / att)
        return f"{made:g}/{att:g} · {pct}%"
    if 0 <= made <= 100:
        return f"{made:g}%"
    return f"{made:g}"


# ---------------------------------------------------------------------------
# Stale-live guard (shared by the AF and BB game mappers)
# ---------------------------------------------------------------------------
# A feed game can get stuck claiming "live" long after it ended —
# seen live Dec 11, 2026: PHX @ DEN frozen at "Q4 · 3:41" the next
# morning, byte-identical across polls, when Denver had actually
# played (and finished) the night before. The mappers demote such a
# game to "final" — same scores, detail "Final", no live badge or
# clock — when it cannot plausibly still be playing:
#   primary:  the game's start time is older than the longest
#             plausible game for the sport. Basketball: 4h from
#             tipoff (a real game, OT included, runs ~3h10m max).
#             Football: 5h from kickoff (covers weather delays).
#             Start times are the feed's UTC epoch timestamps,
#             compared in UTC epoch seconds.
#   fallback: no usable start time — the (home score, away score,
#             detail/clock) snapshot has not changed across
#             observations spanning 15+ minutes while the feed
#             still says live.
#   clock:    the (period, clock) pair has not changed for 45+
#             minutes (football) / 35+ minutes (basketball) while
#             the feed still says live — even if the score or other
#             fields kept changing. Seen live Dec 11, 2026: Mercer
#             @ Montana State sat at "Halftime" for ~an hour while
#             the feed dribbled odds/score changes that kept
#             resetting the snapshot fallback. A real halftime is
#             ~20 minutes, so a clock frozen well past that means
#             the feed lost the game. The rule only arms for a game
#             the feed has shown a clock for at least once: a feed
#             that never reports a clock is governed by the other
#             two rules alone (a changing score there stays live).
#   noclock:  a game the feed has NEVER shown a clock for: its
#             period label has not changed for 60+ minutes
#             (basketball) / 75+ (football) — closing periods
#             (Q4 / OT) exempt — or it has been live with no clock
#             for 3h30m / 4h30m in total. Seen live Dec 12, 2026:
#             George Washington vs Boston College and Georgia Tech
#             vs Florida sat at "Q2" with no clock for an hour+
#             while the feed kept dribbling score changes — the
#             clock rule never arms without a clock, and every
#             dribble reset the snapshot fallback, so neither older
#             rule could fire. Details at _noclock_stale below.
#   fast:     a prong of the noclock rule: a never-clocked game
#             whose SCORE has not changed for 10 minutes while in
#             a playing period demotes at 10 minutes, not 60+.
#             Seen live Dec 12, 2026: the feed parked a run of
#             college games at "Q2", no clock, score frozen
#             (Norfolk State, Youngstown State, Yale) and never
#             advanced them again — under the period prong alone
#             each sat fake-live for up to an hour. Halftime
#             ("HT") is exempt: a real halftime runs 15-20
#             minutes with a legitimately frozen score and no
#             clock. Details at _noclock_stale below.
# A feed that later reports the game finished maps to the identical
# "final" rendering, so a demotion is invisible downstream: the
# board badge, the game page, live-player tracking and My Ticket
# leg verdicts all key off the normalized status alone.
# All three trackers are mirrored into the app's durable store so
# their timers survive host restarts — see "Guard-state
# persistence" below, right after the snapshot tracker.
STALE_LIVE_MAX_AGE = {"basketball": 4 * 3600, "football": 5 * 3600}
STALE_LIVE_FROZEN_SPAN = 15 * 60  # seconds of identical snapshots

_live_seen = {}  # (api, game id) -> [snapshot, first_seen_epoch]


# ---------------------------------------------------------------------------
# Guard-state persistence. The three stale-guard trackers
# (_live_seen, _clock_seen / _clock_ever, _noclock_seen) live in
# module memory, and the host (Render free tier) restarts/sleeps
# the service often enough that a restart mid-game used to reset
# every timer — a clock-less zombie spanning a restart escaped
# the 60-minute no-clock window again and again (Dec 12, 2026:
# Boston University vs Maine flagged at 12:47, St. Bonaventure
# vs Temple still "live" an hour later, with a 55-second page
# load in between pointing at a service restart). The trackers
# are therefore mirrored into the app's durable store: the same
# Turso (libSQL) database app.py keeps accounts in when
# TURSO_DATABASE_URL is set — reached through app.py's guarded
# connection factory since Dec 30, 2026 (FW1; see _guard_connect)
# — or a SQLite file named by AOBE_GUARD_STATE_DB (tests / local
# runs). With neither configured there is no durable store to
# write to (app.py's own local fallback file is wiped by the
# same restart), and the guards behave exactly as before:
# in-memory only.
#
# One row per tracked game in guard_state; payload is JSON of
# the key's combined tracker state:
#   {"live": [snapshot, first_seen] | null,
#    "clock": [[period, clock], last_change, armed] | null,
#    "noclock": [first_live, period, period_since,
#                score, score_since] | null,
#    "frozen": [period, score, since] | null,
#    "ever": bool}
# (Rows persisted before the fast prong existed carry only the
# first three noclock fields; decode pads score/score_since with
# None and the next poll re-observes the score.)
# Writes happen only when a tracked value actually changes
# (first sighting, a snapshot/pair/period change, a clock first
# seen, a forget) — a steady poll writes nothing. Rows are
# deleted when a game leaves the live slate (_forget_live),
# when a key's combined state empties, and at load time when a
# row is over a day old (a game the feed dropped without ever
# reporting it final), so the table stays roughly the size of
# the live slate. Any store failure drops silently to in-memory
# behavior and is retried only after a cooldown — persistence
# must never break game mapping.
# ---------------------------------------------------------------------------

_GUARD_TABLE_DDL = (
    "CREATE TABLE IF NOT EXISTS guard_state ("
    "api TEXT NOT NULL, game_id TEXT NOT NULL, "
    "payload TEXT NOT NULL, updated_at REAL NOT NULL, "
    "PRIMARY KEY (api, game_id))")
_GUARD_PRUNE_AGE = 24 * 3600   # rows untouched this long are dropped
_GUARD_RETRY_SPAN = 300        # seconds before retrying a failed store

_guard_loaded = False          # persisted state hydrated this process
_guard_dirty = set()           # keys whose row needs an upsert/delete
_guard_forgotten = set()       # keys whose row needs a delete
_guard_retry_at = 0.0          # wall-clock: no store attempts before


def _guard_store_configured():
    return bool(os.environ.get("TURSO_DATABASE_URL", "").strip()
                or os.environ.get("AOBE_GUARD_STATE_DB", "").strip())


def _guard_connect():
    """A fresh connection to the durable store with the sqlite3
    surface (execute/commit/close), or None when no store is
    configured. Raises on a configured-but-broken store; callers
    treat that as "fall back to memory".

    FW1 (Dec 30, 2026): the Turso leg NEVER opens a raw
    libsql connection here any more. This store used to read
    TURSO_DATABASE_URL itself and connect unguarded — a
    second, invisible door into the same database, and the
    door that wedged page builds during the Dec 30 outage
    investigation (the app's own _db() guard had already
    fallen back to local while this path kept dialing the
    hanging sqld). The guard store now borrows the app's
    connection factory, which serves the remote only behind
    its proof-of-life guard and local SQLite otherwise —
    one door, one guard. The app's local fallback file is
    an acceptable home for guard rows during an outage
    (they are restart-insurance, re-observed on the next
    poll), and with the app module not loaded (tooling and
    tests import apisports standalone) there is no guarded
    door to borrow, so the store reports unconfigured —
    in-memory behavior, exactly the documented fallback —
    rather than opening an unguarded connection."""
    url = os.environ.get("TURSO_DATABASE_URL", "").strip()
    if url:
        _app = sys.modules.get("app")
        if _app is not None and hasattr(_app, "_db"):
            return _app._db()
        return None
    path = os.environ.get("AOBE_GUARD_STATE_DB", "").strip()
    if path:
        import sqlite3
        os.makedirs(os.path.dirname(os.path.abspath(path)),
                    exist_ok=True)
        return sqlite3.connect(path)
    return None


def _guard_state_of(key):
    """The combined persistable state for one key, or None when
    the key is tracked nowhere (its row should not exist)."""
    live = _live_seen.get(key)
    clock = _clock_seen.get(key)
    noclock = _noclock_seen.get(key)
    frozen = _frozen_seen.get(key)
    ever = key in _clock_ever
    if live is None and clock is None and noclock is None \
            and frozen is None and not ever:
        return None
    return {"live": live, "clock": clock, "noclock": noclock,
            "frozen": frozen, "ever": ever}


def _guard_decode(payload):
    """JSON payload -> tracker state with tuples restored: the
    snapshot and clock-pair comparisons are tuple equality, and a
    JSON round trip would otherwise hand back lists that never
    compare equal to the tuples the mappers build."""
    state = json.loads(payload)
    live = state.get("live")
    if live is not None:
        live = [tuple(live[0]), live[1]]
    clock = state.get("clock")
    if clock is not None:
        clock = [tuple(clock[0]), clock[1], bool(clock[2])]
    noclock = state.get("noclock")
    if noclock is not None:
        score = noclock[3] if len(noclock) > 3 else None
        if score is not None:
            score = tuple(score)
        score_since = noclock[4] if len(noclock) > 4 else None
        noclock = [noclock[0], noclock[1], noclock[2], score,
                   score_since]
    frozen = state.get("frozen")
    if frozen is not None:
        fscore = frozen[1]
        if fscore is not None:
            fscore = tuple(fscore)
        frozen = [frozen[0], fscore, frozen[2]]
    return live, clock, noclock, frozen, bool(state.get("ever"))


def _guard_id_back(text):
    """Persisted game ids are TEXT; the trackers key on the raw
    id the payload carried (an int for both APIs)."""
    try:
        return int(text)
    except (TypeError, ValueError):
        return text


def _guard_hydrate():
    """Load persisted tracker state once per process, on first
    guard use. Rows older than a day are pruned instead of
    loaded (their games are long gone). Any failure leaves the
    in-memory trackers as they are and starts the retry
    cooldown."""
    global _guard_loaded, _guard_retry_at
    if _guard_loaded:
        return
    _guard_loaded = True
    if not _guard_store_configured() or time.time() < _guard_retry_at:
        return
    conn = None
    try:
        conn = _guard_connect()
        if conn is None:
            return
        conn.execute(_GUARD_TABLE_DDL)
        rows = conn.execute(
            "SELECT api, game_id, payload, updated_at "
            "FROM guard_state").fetchall()
        cutoff = time.time() - _GUARD_PRUNE_AGE
        pruned = False
        for api, game_id, payload, updated_at in rows:
            if updated_at is not None and updated_at < cutoff:
                conn.execute(
                    "DELETE FROM guard_state WHERE api = ? "
                    "AND game_id = ?", (api, game_id))
                pruned = True
                continue
            try:
                live, clock, noclock, frozen, ever = \
                    _guard_decode(payload)
            except Exception:
                continue
            key = (api, _guard_id_back(game_id))
            with _LOCK:
                if live is not None:
                    _live_seen.setdefault(key, live)
                if clock is not None:
                    _clock_seen.setdefault(key, clock)
                if noclock is not None:
                    _noclock_seen.setdefault(key, noclock)
                if frozen is not None:
                    _frozen_seen.setdefault(key, frozen)
                if ever:
                    _clock_ever.add(key)
        if pruned:
            conn.commit()
    except Exception as exc:
        _guard_retry_at = time.time() + _GUARD_RETRY_SPAN
        print(f"[aobe-stats] guard state load failed "
              f"({exc.__class__.__name__}); continuing in-memory",
              flush=True)
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def _guard_flush():
    """Write through every tracker change since the last flush.
    State is snapshotted under the lock; the DB I/O itself
    happens outside it. A key whose combined state has emptied
    loses its row. Failures are silent (in-memory behavior
    continues) and start the retry cooldown."""
    global _guard_retry_at
    if not _guard_dirty and not _guard_forgotten:
        return
    with _LOCK:
        forgotten = list(_guard_forgotten)
        pending = {key: _guard_state_of(key) for key in _guard_dirty}
        _guard_dirty.clear()
        _guard_forgotten.clear()
    if not _guard_store_configured() or time.time() < _guard_retry_at:
        return
    conn = None
    try:
        conn = _guard_connect()
        if conn is None:
            return
        conn.execute(_GUARD_TABLE_DDL)
        now = time.time()
        for api, game_id in forgotten:
            conn.execute(
                "DELETE FROM guard_state WHERE api = ? "
                "AND game_id = ?", (api, str(game_id)))
        for (api, game_id), state in pending.items():
            if state is None:
                conn.execute(
                    "DELETE FROM guard_state WHERE api = ? "
                    "AND game_id = ?", (api, str(game_id)))
            else:
                conn.execute(
                    "INSERT OR REPLACE INTO guard_state "
                    "(api, game_id, payload, updated_at) "
                    "VALUES (?, ?, ?, ?)",
                    (api, str(game_id), json.dumps(state), now))
        conn.commit()
    except Exception as exc:
        _guard_retry_at = time.time() + _GUARD_RETRY_SPAN
        print(f"[aobe-stats] guard state save failed "
              f"({exc.__class__.__name__}); continuing in-memory",
              flush=True)
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def _guard_mark(key):
    _guard_dirty.add(key)


# ---------------------------------------------------------------------------
# Durable upcoming-fixtures store (Dec 16, 2026 — the Tonight board).
#
# The slate itself lives in process memory: a restart, a deploy, or
# a day whose fetch budget is already spent leaves the home board
# with nothing at all, even when tonight's games are real and were
# fetched hours earlier. Upcoming fixtures therefore also persist
# in the SAME durable store as the guard state (guard_state table,
# api = "__fixtures__", one row per sport family), written by the
# background warmer while the budget is healthy. A restart or an
# exhausted budget can then never blank the board: the home page's
# Tonight fallback renders matchups + start times from these rows,
# with season numbers only where the corrected pipeline has
# already cached them. Rows carry the normalized game dict and its
# slate meta (so a fixture's game page can be served too); payloads
# are plain JSON of feed-derived values — never invented data.
# Store failures are silent, exactly like the guard store: the
# in-memory copy keeps serving and the next refresh retries.
# ---------------------------------------------------------------------------

FIXTURES_API = "__fixtures__"


def save_fixtures(key, rows):
    """Persist one sport family's upcoming fixtures (a list of
    {"game": ..., "meta": ...} dicts) under `key`. Returns True
    when the row landed in the durable store."""
    if not _guard_store_configured():
        return False
    conn = None
    try:
        conn = _guard_connect()
        if conn is None:
            return False
        conn.execute(_GUARD_TABLE_DDL)
        conn.execute(
            "INSERT OR REPLACE INTO guard_state "
            "(api, game_id, payload, updated_at) VALUES (?, ?, ?, ?)",
            (FIXTURES_API, str(key), json.dumps(rows or []),
             time.time()))
        conn.commit()
        return True
    except Exception as exc:
        print(f"[aobe-stats] fixtures save failed "
              f"({exc.__class__.__name__}); continuing in-memory",
              flush=True)
        return False
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def load_fixtures(key):
    """One sport family's persisted upcoming fixtures, or [] when
    the store is unconfigured, the row is absent, or it cannot be
    read (the caller then simply has no fallback board)."""
    if not _guard_store_configured():
        return []
    conn = None
    try:
        conn = _guard_connect()
        if conn is None:
            return []
        conn.execute(_GUARD_TABLE_DDL)
        row = conn.execute(
            "SELECT payload FROM guard_state "
            "WHERE api = ? AND game_id = ?",
            (FIXTURES_API, str(key))).fetchone()
        if not row:
            return []
        rows = json.loads(row[0])
        return rows if isinstance(rows, list) else []
    except Exception as exc:
        print(f"[aobe-stats] fixtures load failed "
              f"({exc.__class__.__name__}); continuing in-memory",
              flush=True)
        return []
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def _reset_guard_state():
    """Drop every in-memory tracker (persisted rows are kept),
    so the next guard call rehydrates from the store. This is
    exactly what a host restart does to the process; the test
    suite uses it to prove the timers survive one."""
    global _guard_loaded
    with _LOCK:
        _live_seen.clear()
        _clock_seen.clear()
        _noclock_seen.clear()
        _frozen_seen.clear()
        _clock_ever.clear()
        _guard_dirty.clear()
        _guard_forgotten.clear()
    _guard_loaded = False


def _stale_live(api, game_id, sport, start_ts, snapshot, now=None):
    """True when a feed-live game should be demoted to final.
    `now` is epoch seconds (injectable for tests)."""
    _guard_hydrate()
    now = time.time() if now is None else now
    start = None
    if start_ts is not None:
        try:
            start = float(start_ts)
        except (TypeError, ValueError):
            start = None
    key = (api, game_id)
    if start is not None:
        if _live_seen.pop(key, None) is not None:
            _guard_mark(key)
            _guard_flush()
        max_age = STALE_LIVE_MAX_AGE.get(sport)
        return max_age is not None and (now - start) > max_age
    changed = False
    with _LOCK:
        seen = _live_seen.get(key)
        if seen is None or seen[0] != snapshot:
            _live_seen[key] = [snapshot, now]
            changed = True
            result = False
        else:
            result = (now - seen[1]) >= STALE_LIVE_FROZEN_SPAN
    if changed:
        _guard_mark(key)
        _guard_flush()
    return result


def _forget_live(api, game_id):
    """Drop frozen-snapshot tracking for a game the feed no longer
    reports as live (finished or not started): nothing to guard.
    The persisted row goes with it, so the table cannot grow."""
    _guard_hydrate()
    key = (api, game_id)
    had = (key in _live_seen or key in _clock_seen
           or key in _noclock_seen or key in _frozen_seen
           or key in _clock_ever)
    _live_seen.pop(key, None)
    _clock_seen.pop(key, None)
    _noclock_seen.pop(key, None)
    _frozen_seen.pop(key, None)
    _clock_ever.discard(key)
    if had:
        _guard_dirty.discard(key)
        _guard_forgotten.add(key)
        _guard_flush()


# Clock-keyed demotion: how long a (period, clock) pair may stay
# frozen while the feed still claims live before the game is
# demoted. Safely past a real halftime in each sport.
STALE_CLOCK_FROZEN_SPAN = {"football": 45 * 60, "basketball": 35 * 60}

_clock_seen = {}  # (api, game id) -> [pair, last_change_epoch, armed]


def _clock_pair(status_obj):
    """(period, clock) from a raw status object. Period is the short
    status code ("Q3", "HT"); clock is the timer as a string, or
    None when the feed reports no timer (missing/empty)."""
    status = status_obj or {}
    period = str(status.get("short") or "").upper() or None
    timer = status.get("timer")
    if timer is None or (isinstance(timer, str) and not timer.strip()):
        clock = None
    else:
        clock = str(timer)
    return period, clock


def _clock_stale(api, game_id, sport, period, clock, now=None):
    """True when a feed-live game's (period, clock) pair has been
    frozen past the sport's span — regardless of score or any other
    field changing meanwhile. Any change to period OR clock resets
    the timer. A game the feed has never shown a clock for is never
    demoted by this rule (armed stays False); once any poll shows a
    clock the rule stays armed, so a pair like ("HT", None) — the
    feed blanks the timer at halftime — still demotes when frozen.
    `now` is epoch seconds (injectable for tests)."""
    _guard_hydrate()
    now = time.time() if now is None else now
    pair = (period, clock)
    key = (api, game_id)
    changed = False
    with _LOCK:
        seen = _clock_seen.get(key)
        armed = (seen[2] if seen else False) or clock is not None
        if seen is None or seen[0] != pair:
            _clock_seen[key] = [pair, now, armed]
            changed = True
            result = False
        elif not armed:
            result = False
        else:
            span = STALE_CLOCK_FROZEN_SPAN.get(sport)
            result = span is not None and (now - seen[1]) >= span
    if changed:
        _guard_mark(key)
        _guard_flush()
    return result


# No-clock demotion, for a game the feed has NEVER shown a clock
# for. The clock rule above can never arm there, and the snapshot
# fallback resets on every dribbled score change, so a clock-less
# zombie could sit "live" until the start-age rule finally fired
# hours later (Dec 12, 2026: two college basketball games stuck at
# "Q2", no clock, for an hour+ while their scores kept twitching).
# Two prongs, both measured across OUR polls:
#   period: the period label has not changed for the sport's span.
#           No real non-closing period lasts that long — a
#           basketball quarter runs ~30 minutes of wall time and
#           halftime ~20 (span 60); a football quarter ~50 at the
#           extreme (span 75). The closing periods (Q4 / OT) are
#           exempt: on a clock-less feed a long fourth quarter
#           with a moving score is indistinguishable from a real
#           one, and the cap below still bounds it.
#   cap:    the game has been continuously live with no clock
#           since we first saw it for the sport's total cap —
#           past the longest real game in each sport (basketball:
#           ~2h30m regulation plus three overtimes ≈ 3h10m, cap
#           3h30m; football: ~3h30m plus overtime ≈ 3h45m, cap
#           4h30m), so a real game can never reach it no matter
#           when we first saw it. (Games with a usable start time
#           are usually caught sooner by the start-age rule; this
#           cap is the backstop, and the only bound for a game
#           whose start time is missing.)
# A period change restarts the period timer (the score changing
# does NOT — that is the whole point). A clock appearing at any
# poll retires this rule for the game for good: the clock rule
# owns it from then on, frozen blank-timer pairs included.
#
# Fast prong (added Dec 12, 2026, after a second wave of zombies
# the period prong cleared too slowly): the feed parked college
# games at "Q2", no clock, score FROZEN — Norfolk State vs
# Hampton, Youngstown State, Yale vs UC Santa Barbara — and never
# advanced them; each sat fake-live up to an hour until the
# period prong fired. So a third prong: while the game sits in a
# playing period, a score that has not changed for 10 minutes
# demotes it. The zombie signature is BOTH stuck — period and
# score — so a period change restarts the score timer too (the
# feed demonstrably advanced the game; a real halftime's frozen
# score must not carry into the next period either), and any
# score change restarts it as well. Halftime is exempt: both
# feeds mark it with the distinct short code "HT", a real
# halftime runs 15-20 minutes, and its score is legitimately
# frozen with the timer blank — demoting at 10 minutes would
# kill every real halftime on a clock-less feed. (The basketball
# feed's "BT" break-time status is NOT exempt: a between-quarters
# break runs ~2 minutes, so 10 frozen minutes at "BT" is itself
# the zombie signature, and the period prong remains its backstop
# either way.) Closing periods are NOT exempt from this prong —
# a real fourth quarter does not go 10 minutes without either
# team scoring; the cap below still bounds everything.
STALE_NOCLOCK_PERIOD_SPAN = {"basketball": 60 * 60,
                             "football": 75 * 60}
STALE_NOCLOCK_MAX_LIVE = {"basketball": 3 * 3600 + 30 * 60,
                          "football": 4 * 3600 + 30 * 60}
STALE_NOCLOCK_FROZEN_SCORE_SPAN = {"basketball": 10 * 60,
                                   "football": 10 * 60}
CLOSING_PERIODS = {"Q4", "OT"}
HALFTIME_PERIODS = {"HT"}

_noclock_seen = {}  # (api, game id) -> [first_live, period, period_since,
                    #                     score, score_since]
_clock_ever = set()  # (api, game id) shown a clock while live
_frozen_seen = {}  # (api, game id) -> [period, score, since]
                   # for _frozen_stale below


def _noclock_stale(api, game_id, sport, period, clock, now=None,
                   score=None):
    """True when a feed-live game that has NEVER shown a clock
    should be demoted to final: its score has been frozen for the
    fast span (10 minutes) in a playing period (halftime exempt),
    its period label has been frozen past the sport's span
    (closing periods exempt), or it has been live with no clock
    past the sport's total cap. A clock at any poll retires the
    rule for the game; a period change restarts both the period
    timer and the score timer, and a score change restarts the
    score timer. `score` is the (home, away) totals tuple when
    the caller has one; without it the fast prong cannot arm.
    `now` is epoch seconds (injectable for tests)."""
    _guard_hydrate()
    now = time.time() if now is None else now
    key = (api, game_id)
    changed = False
    with _LOCK:
        if clock is not None:
            if key not in _clock_ever or key in _noclock_seen:
                changed = True
            _clock_ever.add(key)
            _noclock_seen.pop(key, None)
            result = False
        elif key in _clock_ever:
            result = False
        else:
            seen = _noclock_seen.get(key)
            if seen is None:
                _noclock_seen[key] = [now, period, now, score, now]
                changed = True
                result = False
            else:
                while len(seen) < 5:  # rows from before the fast prong
                    seen.append(None)
                if period != seen[1]:
                    seen[1] = period
                    seen[2] = now
                    seen[4] = now  # score stretch restarts too (above)
                    changed = True
                if score is not None and seen[3] != score:
                    seen[3] = score
                    seen[4] = now
                    changed = True
                cap = STALE_NOCLOCK_MAX_LIVE.get(sport)
                fast = STALE_NOCLOCK_FROZEN_SCORE_SPAN.get(sport)
                if cap is not None and (now - seen[0]) >= cap:
                    result = True
                elif (fast is not None and score is not None
                        and period is not None
                        and period not in HALFTIME_PERIODS
                        and seen[3] is not None
                        and seen[4] is not None
                        and (now - seen[4]) >= fast):
                    result = True
                elif period in CLOSING_PERIODS:
                    result = False
                else:
                    span = STALE_NOCLOCK_PERIOD_SPAN.get(sport)
                    result = (span is not None
                              and (now - seen[2]) >= span)
    if changed:
        _guard_mark(key)
        _guard_flush()
    return result


# Frozen-everything demotion (added Dec 13, 2026, build 1-5 item 3).
# The guards above each leave one gap: the noclock fast prong only
# arms for a game that has NEVER shown a clock, and the clock rule
# waits 35 minutes on a frozen (period, blank-timer) pair. A feed
# that showed a clock early, then dropped the timer AND froze the
# score in a playing period, sat in that gap. This prong closes it
# with the joint zombie signature, measured across OUR polls:
# the period label unchanged, NO clock shown, and the SCORE
# unchanged — all three frozen together for the span (basketball
# 20 minutes). Any one of the three moving restarts the stretch,
# and a clock appearing at any poll clears it (the clock rule
# owns clocked games).
#
# Why all three must be frozen — the conservative choice, from
# the Dec 13 watchdog evidence: the two games that tripped the
# "same period, no clock" wire that day (Lipscomb vs Eastern
# Kentucky, Texas State vs North Texas) were REAL games still
# being played — their scores kept moving and both later advanced
# periods and finished. On this feed a college "Quarter" label
# can sit unchanged across a whole half, so period + no-clock
# alone must never demote; period + no-clock + a score that has
# not moved in 20 minutes is a dead feed, not a slow game.
# Halftime ("HT") is exempt, exactly as in the fast prong: a real
# halftime is 15-20 minutes of legitimately frozen score with the
# timer blank. "BT" is NOT exempt (the ruling the fast prong
# already carries): a between-quarters break runs ~2 minutes, so
# 20 frozen minutes at "BT" is itself the zombie signature.
# Closing periods are NOT exempt either — the joint signature
# still has to hold, and a real fourth quarter does not go 20
# minutes without a score, a period change, or a clock.
STALE_FROZEN_SPAN = {"basketball": 20 * 60}


def _frozen_stale(api, game_id, sport, period, clock, now=None,
                  score=None):
    """True when a feed-live game shows the joint frozen
    signature — same period, no clock, same score — across polls
    spanning the sport's frozen span. `score` is the (home, away)
    totals tuple; without a usable score the prong cannot arm.
    `now` is epoch seconds (injectable for tests)."""
    _guard_hydrate()
    now = time.time() if now is None else now
    key = (api, game_id)
    span = STALE_FROZEN_SPAN.get(sport)
    usable = (span is not None and clock is None
              and period is not None
              and period not in HALFTIME_PERIODS
              and score is not None
              and score[0] is not None and score[1] is not None)
    changed = False
    with _LOCK:
        if not usable:
            if _frozen_seen.pop(key, None) is not None:
                changed = True
            result = False
        else:
            seen = _frozen_seen.get(key)
            if seen is None or seen[0] != period or seen[1] != score:
                _frozen_seen[key] = [period, score, now]
                changed = True
                result = False
            else:
                result = (now - seen[2]) >= span
    if changed:
        _guard_mark(key)
        _guard_flush()
    return result


# ---------------------------------------------------------------------------
# API-American-Football (host v1.american-football.api-sports.io)
# Games: identity wrapped under "game"; scores carry quarters.
# ---------------------------------------------------------------------------

AF_LIVE = {"Q1", "Q2", "Q3", "Q4", "OT", "HT"}
AF_FINAL = {"FT", "AOT"}


def _af_status(game_obj):
    """(status, detail) from an AF game object. The "timer" field is an
    UNVERIFIED assumption; without it the long status name is used."""
    status = game_obj.get("status") or {}
    short = str(status.get("short") or "").upper()
    long = str(status.get("long") or "")
    timer = status.get("timer")
    if short in AF_LIVE:
        return "live", (f"{short} · {timer}" if timer else long or short)
    if short in AF_FINAL:
        return "final", "Final"
    if short == "NS" or not short:
        ts = (game_obj.get("date") or {}).get("timestamp")
        if ts:
            dt = datetime.fromtimestamp(ts, tz=timezone.utc).astimezone(DENVER)
            return "upcoming", fmt_start_detail(dt)
        return "upcoming", long or "Upcoming"
    return "upcoming", long or short


def map_af_game(raw, league_name, now=None):
    """One /games entry -> (normalized game dict, meta) or None.
    `now` (epoch seconds) is injectable for the stale-live guard's
    tests; production callers leave it None (wall clock)."""
    if not isinstance(raw, dict) or "game" not in raw:
        return None
    gobj = raw.get("game") or {}
    teams = raw.get("teams") or {}
    scores = raw.get("scores") or {}
    home_t, away_t = teams.get("home") or {}, teams.get("away") or {}
    if not gobj.get("id") or not home_t.get("name") or not away_t.get("name"):
        return None
    status, detail = _af_status(gobj)
    if status == "live":
        snap = (_int((scores.get("home") or {}).get("total")),
                _int((scores.get("away") or {}).get("total")), detail)
        period, clock = _clock_pair(gobj.get("status"))
        if _stale_live("af", gobj.get("id"), "football",
                       (gobj.get("date") or {}).get("timestamp"),
                       snap, now=now) or _clock_stale(
                           "af", gobj.get("id"), "football",
                           period, clock, now=now) or _noclock_stale(
                               "af", gobj.get("id"), "football",
                               period, clock, now=now,
                               score=(snap[0], snap[1])):
            status, detail = "final", "Final"
    else:
        _forget_live("af", gobj.get("id"))
    league = raw.get("league") or {}
    game = {
        "id": int(gobj["id"]),
        "league": league_name,
        "sport": "football",
        "away": away_t["name"], "away_abbr": team_abbr(away_t, NFL_CODES),
        "home": home_t["name"], "home_abbr": team_abbr(home_t, NFL_CODES),
        "status": status, "detail": detail,
        "away_score": _int((scores.get("away") or {}).get("total")),
        "home_score": _int((scores.get("home") or {}).get("total")),
        "spread_open": 0.0, "spread_now": 0.0,
        "total_open": 0.0, "total_now": 0.0,
        "stats": {"away": {}, "home": {}},
        "injuries": [],
        # Kickoff epoch from the feed, for the game page's
        # SportsEvent structured data; None when the feed omits it
        # (the schema block then omits startDate — never invented).
        "start_ts": (gobj.get("date") or {}).get("timestamp"),
    }
    if status == "upcoming":
        game["away_score"] = game["home_score"] = None
    meta = {
        "api": "af",
        "league_id": league.get("id"),
        "season": league.get("season") or current_season_year(),
        "home_id": home_t.get("id"), "away_id": away_t.get("id"),
        "status_short": str((gobj.get("status") or {}).get("short") or "").upper(),
        "timer": (gobj.get("status") or {}).get("timer"),
        "timestamp": (gobj.get("date") or {}).get("timestamp"),
    }
    return game, meta


def norm_team_name(name):
    """A team name reduced to comparable words: lowercase, punctuation
    collapsed to single spaces. Used to join feed payloads on the name
    the feed itself prints when its ids disagree with each other."""
    return re.sub(r"[^a-z0-9]+", " ", str(name or "").lower()).strip()


def _assign_stat_sides(response, home_id, away_id,
                       home_name=None, away_name=None):
    """{"home": flat, "away": flat} (either may be missing) from a
    /games/statistics/teams response. Entries join by team id first.
    An entry whose id matches NEITHER side can still claim a side by
    its printed team name — the feed does not always key its
    statistics payloads by the same team id its schedule uses (the
    Dec 15, 2026 Buffalo case: the schedule's team had form and
    scores, while its statistics entries answered under a different
    id), and a name the feed itself prints, matched exactly after
    normalization against a side not already claimed by id, is the
    feed's own join key — never a guess."""
    sides, unmatched = {}, []
    for entry in response or []:
        if not isinstance(entry, dict):
            continue
        team = entry.get("team") or {}
        tid = team.get("id")
        flat = _flatten_stats(entry.get("statistics"))
        if tid == home_id:
            sides["home"] = flat
        elif tid == away_id:
            sides["away"] = flat
        else:
            unmatched.append((team.get("name"), flat))
    wanted = {}
    if home_name and "home" not in sides:
        wanted[norm_team_name(home_name)] = "home"
    if away_name and "away" not in sides:
        wanted[norm_team_name(away_name)] = "away"
    for name, flat in unmatched:
        side = wanted.pop(norm_team_name(name), None)
        if side:
            sides[side] = flat
    return sides


def af_team_labels(flat, minutes_elapsed=None, games=None):
    """The football glance labels from one team's flattened
    statistics. Game mode (games=None): the numbers are the game's
    own. Season mode (games=N): the numbers are season totals and
    the counting labels are shown as per-game rates — the same
    "season rates" the game page heading promises — while ratio
    labels (Yds / Play, 3rd Down, Red Zone) are computed from the
    totals directly. Pace needs a game clock, so season mode omits
    it rather than invent one."""
    out = {}
    total_yds = _num(_pick(flat, "total", "yard"))
    if total_yds is None:
        for k, v in flat.items():
            if k == "yards" or (k.endswith("yards") and not any(
                    w in k for w in ("passing", "rushing", "receiving"))):
                total_yds = _num(v)
                break
    plays = _num(_pick(flat, "total", "play")) or _num(_pick(flat, "plays"))
    if total_yds is not None:
        out["Total Yds"] = (fmt_avg([total_yds / games]) if games
                            else f"{total_yds:g}")
    ypp = _num(_pick(flat, "yards", "per", "play"))
    if ypp is None and total_yds is not None and plays:
        ypp = total_yds / plays
    if ypp is not None:
        out["Yds / Play"] = f"{ypp:.1f}"
    third = _situational_rate(flat, "third")
    if third:
        out["3rd Down"] = third
    rz = _situational_rate(flat, "red_zone") or _situational_rate(flat, "redzone")
    if rz:
        out["Red Zone"] = rz
    to = _num(_pick(flat, "turnover"))
    if to is None:
        fum = _num(_pick(flat, "fumble", "lost")) or 0.0
        intc = _num(_pick(flat, "interception", "thrown"))
        if intc is None:
            intc = _num(_pick(flat, "passing", "interception"))
        if fum or intc:
            to = fum + (intc or 0.0)
    if to is not None:
        out["Turnovers"] = (fmt_avg([to / games]) if games
                            else f"{to:g}")
    if plays and minutes_elapsed:
        out["Pace"] = f"{plays / minutes_elapsed:.2f} plays/min"
    return out


def map_af_team_stats(response, home_id, away_id, minutes_elapsed=None,
                      home_name=None, away_name=None):
    """ /games/statistics/teams -> {"away": {...}, "home": {...}} with
    the mock's football labels, or None. Only labels derivable for BOTH
    teams are kept (the template indexes both sides by the same keys).
    Field names inside the statistics payload are UNVERIFIED; the
    keyword extraction accepts the documented stat categories
    (plays & yards, 3rd downs, red zone, turnovers) in several shapes.
    Entries join by team id, falling back to the feed's printed team
    name (see _assign_stat_sides)."""
    sides = _assign_stat_sides(response, home_id, away_id,
                               home_name, away_name)
    if len(sides) != 2:
        return None
    away = af_team_labels(sides["away"], minutes_elapsed)
    home = af_team_labels(sides["home"], minutes_elapsed)
    common = [k for k in away if k in home]
    if not common:
        return None
    return {"away": {k: away[k] for k in common},
            "home": {k: home[k] for k in common}}


def map_af_season_team_stats(response, team_id=None, team_name=None):
    """One team's labels from a /teams/statistics (season) response,
    as per-game rates, or None. The entry is picked by team id when
    the entries carry one, else by printed name, else — when the
    response holds exactly one entry — that entry (the endpoint was
    asked for this team by id). A games-played count must be present
    in the payload: without it a season total cannot honestly be
    shown as a per-game rate, and the labels stay absent."""
    entries = response if isinstance(response, list) else (
        [response] if isinstance(response, dict) else [])
    entries = [e for e in entries if isinstance(e, dict)]
    picked = None
    for e in entries:
        if team_id is not None and (e.get("team") or {}).get("id") == team_id:
            picked = e
            break
    if picked is None and team_name:
        for e in entries:
            if norm_team_name((e.get("team") or {}).get("name")) \
                    == norm_team_name(team_name):
                picked = e
                break
    if picked is None and len(entries) == 1:
        picked = entries[0]
    if picked is None:
        return None
    body = {k: v for k, v in picked.items() if k not in ("team", "league")}
    flat = _flatten_stats(body.get("statistics") or body)
    games = _num(_pick(flat, "games", "played"))
    if games is None:
        games = _num(_pick(flat, "played"))
    if games is None and isinstance(flat.get("games"), (int, float)):
        games = float(flat["games"])
    if not games:
        return None
    labels = af_team_labels(flat, games=int(games))
    return labels or None


def af_minutes_elapsed(meta):
    """Approximate game-clock minutes from quarter + timer, for Pace.
    Timer counts down within the quarter (UNVERIFIED direction); on
    anything unexpected, returns None and Pace is simply omitted."""
    short = (meta or {}).get("status_short", "")
    timer = (meta or {}).get("timer")
    if short == "HT":
        return 30.0
    m = re.match(r"Q([1-4])", short or "")
    if not m or not timer:
        return None
    parts = str(timer).split(":")
    try:
        remaining = int(parts[0]) + (int(parts[1]) / 60.0 if len(parts) > 1 else 0)
    except ValueError:
        return None
    return (int(m.group(1)) - 1) * 15 + max(0.0, 15.0 - remaining)


# AF player stat labels, in display order (same labels as the mock).
AF_STAT_LABELS = ("Pass Yds", "Rush Yds", "Rec Yds", "Rec")


def af_player_statline(entry):
    """One AF player-statistics entry -> {label: number} for the labels
    the props layer uses. Group field names ("yards" etc.) are
    UNVERIFIED; several spellings are accepted per group."""
    if not isinstance(entry, dict):
        return {}
    out = {}

    def group(name):
        g = entry.get(name)
        return g if isinstance(g, dict) else {}

    def val(g, *keys):
        for k in keys:
            if g.get(k) is not None:
                return _num(g[k])
        return None

    passing, rushing, receiving = group("passing"), group("rushing"), group("receiving")
    yds = val(passing, "yards", "passing_yards", "yds")
    if yds is not None:
        out["Pass Yds"] = yds
    yds = val(rushing, "yards", "rushing_yards", "yds")
    if yds is not None:
        out["Rush Yds"] = yds
    yds = val(receiving, "yards", "receiving_yards", "yds")
    if yds is not None:
        out["Rec Yds"] = yds
    rec = val(receiving, "receptions", "rec", "catches")
    if rec is not None:
        out["Rec"] = rec
    # Volume + scoring detail, shown under the yardage numbers on the
    # game page's Live Player Stats table (and harmless elsewhere:
    # log columns stay filtered to AF_STAT_LABELS).
    td = val(passing, "touchdowns", "touchdown", "tds", "td")
    if td is not None:
        out["Pass TD"] = td
    cmp_ = val(passing, "completions", "comps", "comp", "completed")
    if cmp_ is not None:
        out["Cmp"] = cmp_
    att = val(passing, "attempts", "att")
    if att is not None:
        out["Pass Att"] = att
    td = val(rushing, "touchdowns", "touchdown", "tds", "td")
    if td is not None:
        out["Rush TD"] = td
    car = val(rushing, "carries", "attempts", "att", "rushes")
    if car is not None:
        out["Carries"] = car
    td = val(receiving, "touchdowns", "touchdown", "tds", "td")
    if td is not None:
        out["Rec TD"] = td
    tgt = val(receiving, "targets", "target", "tgt")
    if tgt is not None:
        out["Targets"] = tgt
    return out


# Statistic names inside the grouped box-score shape, normalized
# (lowercase, alphanumerics only) -> canonical key, per group. The
# group context disambiguates: "attempts" is pass attempts in the
# passing group and carries in the rushing group.
_AF_GROUP_STATS = {
    "passing": {
        "yards": "yards", "yds": "yards", "passingyards": "yards",
        "touchdowns": "touchdowns", "touchdown": "touchdowns",
        "tds": "touchdowns", "td": "touchdowns",
        "passingtd": "touchdowns", "passingtds": "touchdowns",
        "completions": "completions", "completion": "completions",
        "comps": "completions", "comp": "completions",
        "attempts": "attempts", "att": "attempts",
        "passingatt": "attempts", "passingattempts": "attempts",
        "interceptions": "interceptions", "interception": "interceptions",
        "ints": "interceptions", "int": "interceptions",
    },
    "rushing": {
        "yards": "yards", "yds": "yards", "rushingyards": "yards",
        "touchdowns": "touchdowns", "touchdown": "touchdowns",
        "tds": "touchdowns", "td": "touchdowns",
        "rushingtd": "touchdowns", "rushingtds": "touchdowns",
        "attempts": "carries", "carries": "carries", "att": "carries",
        "rushes": "carries", "rushingattempts": "carries",
    },
    "receiving": {
        "yards": "yards", "yds": "yards", "receivingyards": "yards",
        "touchdowns": "touchdowns", "touchdown": "touchdowns",
        "tds": "touchdowns", "td": "touchdowns",
        "receivingtd": "touchdowns", "receivingtds": "touchdowns",
        "receptions": "receptions", "reception": "receptions",
        "rec": "receptions", "catches": "receptions",
        "targets": "targets", "target": "targets", "tgt": "targets",
    },
}


def _norm_stat_name(name):
    return re.sub(r"[^a-z0-9]+", "", str(name).lower())


def af_game_player_entries(response):
    """Normalize a /games/statistics/players response into flat
    per-player entries — the shape af_player_statline() consumes:
    {"player": {...}, "team": {...}, "passing": {...}, ...}.

    The endpoint's real shape (CONFIRMED — see the module docstring)
    is one entry per TEAM carrying "groups", each group holding
    "players" whose "statistics" are {name, value} pairs with string
    (or null) values; a player appearing in several groups (a QB who
    also runs) is merged into one entry. Entries already in the flat
    shape (the /players/statistics form) pass through unchanged.
    Anything unrecognized is skipped; this never raises.
    """
    out = []
    for entry in response or []:
        if not isinstance(entry, dict):
            continue
        groups = entry.get("groups")
        if not isinstance(groups, list):
            if isinstance(entry.get("player"), dict):
                out.append(entry)  # already flat
            continue
        team = entry.get("team") or {}
        merged, order = {}, []
        for grp in groups:
            if not isinstance(grp, dict):
                continue
            gname = str(grp.get("name") or "").strip().lower()
            canon = _AF_GROUP_STATS.get(gname)
            if canon is None:
                continue  # defensive / kicking / ... — not this layer
            for p in grp.get("players") or []:
                if not isinstance(p, dict):
                    continue
                player = p.get("player") or {}
                pid = player.get("id")
                if pid is None or not player.get("name"):
                    continue
                if pid not in merged:
                    merged[pid] = {"player": player, "team": team}
                    order.append(pid)
                stats = {}
                for s in p.get("statistics") or []:
                    if not isinstance(s, dict):
                        continue
                    key = canon.get(_norm_stat_name(s.get("name")))
                    if key is None:
                        continue
                    v = _num(s.get("value"))
                    if v is not None:
                        stats[key] = v
                if stats:
                    merged[pid].setdefault(gname, {}).update(stats)
        for pid in order:
            e = merged[pid]
            if any(k in e for k in _AF_GROUP_STATS):
                out.append(e)
    return out


def af_player_position(statline, entry):
    """Cosmetic position guess for display (the box score carries no
    position): a passer is the QB, a pure receiver a WR, else RB."""
    if "Pass Yds" in statline:
        return "QB"
    if "Rec" in statline or "Rec Yds" in statline:
        return "WR"
    if "Rush Yds" in statline:
        return "RB"
    return ""


def map_af_injuries(response, team_abbr):
    """/injuries entries -> normalized injury dicts. Field names are
    UNVERIFIED; the documented content (player, status such as
    Questionable/Out, and a description/report) is picked defensively."""
    out = []
    for entry in response or []:
        if not isinstance(entry, dict):
            continue
        player = entry.get("player") or {}
        name = player.get("name") or entry.get("name")
        if not name:
            continue
        status = entry.get("status") or player.get("status") or "Questionable"
        note = entry.get("description") or entry.get("injury") \
            or entry.get("type") or entry.get("comment") or ""
        date = entry.get("date")
        if date and note:
            note = f"{note} (reported {date})"
        elif date:
            note = f"Reported {date}"
        out.append({"team": team_abbr, "player": name,
                    "status": str(status).title(), "note": str(note)})
    return out


# ---------------------------------------------------------------------------
# API-NBA v2 (host v2.nba.api-sports.io) — LEGACY, NOT CALLED.
# Games are flat objects: teams.visitors / teams.home with "code",
# scores.*.points, status.short 1/2/3, status.clock, periods.current.
# (Schema from the widely mirrored v2 shape; see module docstring.)
# No provider uses these helpers or the v2 host since the Dec 10,
# 2026 rewire (NBA comes from API-Basketball v1 league 12); they
# remain only because tests/check_mapping.py exercises them.
# ---------------------------------------------------------------------------

def _nba_status(raw):
    status = raw.get("status") or {}
    short = status.get("short")
    clock = status.get("clock")
    periods = raw.get("periods") or {}
    current = periods.get("current")
    if short == 2:
        if status.get("halftime"):
            return "live", "Halftime"
        detail = f"Q{current} · {clock}" if current and clock else "Live"
        return "live", detail
    if short == 3:
        return "final", "Final"
    start = (raw.get("date") or {}).get("start")
    if start:
        try:
            dt = datetime.fromisoformat(str(start).replace("Z", "+00:00"))
            return "upcoming", fmt_start_detail(dt.astimezone(DENVER))
        except ValueError:
            pass
    return "upcoming", "Upcoming"


def map_nba_game(raw):
    """One /games entry -> (normalized game dict, meta) or None."""
    if not isinstance(raw, dict) or not raw.get("id"):
        return None
    teams = raw.get("teams") or {}
    scores = raw.get("scores") or {}
    vis, home_t = teams.get("visitors") or {}, teams.get("home") or {}
    if not vis.get("name") or not home_t.get("name"):
        return None
    status, detail = _nba_status(raw)
    game = {
        "id": int(raw["id"]),
        "league": "NBA",
        "sport": "basketball",
        "away": vis["name"], "away_abbr": team_abbr(vis, NBA_CODES),
        "home": home_t["name"], "home_abbr": team_abbr(home_t, NBA_CODES),
        "status": status, "detail": detail,
        "away_score": _int((scores.get("visitors") or {}).get("points")),
        "home_score": _int((scores.get("home") or {}).get("points")),
        "spread_open": 0.0, "spread_now": 0.0,
        "total_open": 0.0, "total_now": 0.0,
        "stats": {"away": {}, "home": {}},
        "injuries": [],
    }
    if status == "upcoming":
        game["away_score"] = game["home_score"] = None
    start = (raw.get("date") or {}).get("start")
    denver_date = None
    if start:
        try:
            denver_date = datetime.fromisoformat(
                str(start).replace("Z", "+00:00")).astimezone(DENVER).date().isoformat()
        except ValueError:
            pass
    meta = {
        "api": "nba",
        "season": raw.get("season") or current_season_year(),
        "home_id": home_t.get("id"), "away_id": vis.get("id"),
        "home_code": game["home_abbr"], "away_code": game["away_abbr"],
        "denver_date": denver_date,
        "periods": raw.get("periods") or {},
        "clock": (raw.get("status") or {}).get("clock"),
        "status_short": (raw.get("status") or {}).get("short"),
    }
    return game, meta


def nba_minutes_elapsed(meta):
    """Minutes played from period + clock (clock counts down)."""
    periods = (meta or {}).get("periods") or {}
    current = periods.get("current")
    clock = (meta or {}).get("clock")
    if not current:
        return None
    if (meta or {}).get("status_short") == 3:
        total = periods.get("total") or 4
        return float(total * 12 + max(0, current - total) * 5)
    if not clock:
        return None
    parts = str(clock).split(":")
    try:
        remaining = int(parts[0]) + (int(parts[1]) / 60.0 if len(parts) > 1 else 0)
    except ValueError:
        return None
    return (current - 1) * 12 + max(0.0, 12.0 - remaining)


def map_nba_team_stats(response, home_code, away_code,
                       home_points, away_points, minutes_elapsed=None):
    """/games/statistics -> the mock's basketball labels, derived the
    standard way (possessions ≈ FGA − OREB + TOV + 0.44·FTA; ratings
    are points per 100 possessions; eFG% = (FGM + 0.5·3PM)/FGA).
    Returns None when the counting stats needed are not present."""
    sides = {}
    for entry in response or []:
        if not isinstance(entry, dict):
            continue
        code = (entry.get("team") or {}).get("code")
        stats = entry.get("statistics")
        if isinstance(stats, list):
            stats = stats[0] if stats else {}
        if not isinstance(stats, dict):
            continue
        if code == home_code:
            sides["home"] = stats
        elif code == away_code:
            sides["away"] = stats
    if len(sides) != 2:
        return None

    def poss(s):
        fga, oreb = _num(s.get("fga")), _num(s.get("offReb"))
        tov, fta = _num(s.get("turnovers")), _num(s.get("fta"))
        if None in (fga, oreb, tov, fta):
            return None
        return fga - oreb + tov + 0.44 * fta

    ph, pa = poss(sides["home"]), poss(sides["away"])
    if not ph or not pa:
        return None
    minutes = minutes_elapsed or 48.0

    def build(s, pts, own_poss, opp, opp_poss):
        out = {"Pace": f"{own_poss * 48.0 / minutes:.1f}"}
        if pts is not None:
            out["Off Rating"] = f"{100.0 * pts / own_poss:.1f}"
        fgm, fga, tpm = _num(s.get("fgm")), _num(s.get("fga")), _num(s.get("tpm"))
        if fgm is not None and fga:
            out["eFG%"] = f"{100.0 * (fgm + 0.5 * (tpm or 0)) / fga:.1f}%"
        tov = _num(s.get("turnovers"))
        if tov is not None:
            out["Turnover %"] = f"{100.0 * tov / own_poss:.1f}%"
        oreb, opp_dreb = _num(s.get("offReb")), _num(opp.get("defReb"))
        if oreb is not None and opp_dreb is not None and (oreb + opp_dreb) > 0:
            out["Off Reb %"] = f"{100.0 * oreb / (oreb + opp_dreb):.1f}%"
        return out

    home = build(sides["home"], home_points, ph, sides["away"], pa)
    away = build(sides["away"], away_points, pa, sides["home"], ph)
    if home_points is not None:
        away["Def Rating"] = f"{100.0 * home_points / ph:.1f}"
    if away_points is not None:
        home["Def Rating"] = f"{100.0 * away_points / pa:.1f}"
    common = [k for k in ("Pace", "Off Rating", "Def Rating", "eFG%",
                          "Turnover %", "Off Reb %") if k in home and k in away]
    if not common:
        return None
    return {"away": {k: away[k] for k in common},
            "home": {k: home[k] for k in common}}


def nba_player_statline(entry):
    """One API-NBA v2 player-statistics entry -> {label: number}."""
    if not isinstance(entry, dict):
        return {}
    out = {}
    for label, key in (("Pts", "points"), ("Reb", "totReb"),
                       ("Ast", "assists"), ("3PT", "tpm")):
        v = _num(entry.get(key))
        if v is not None:
            out[label] = v
    return out


# ---------------------------------------------------------------------------
# API-Basketball v1 (host v1.basketball.api-sports.io) — NBA + NCAAB.
# Soccer-framework shapes: identity flat on the object, scores carry
# quarters, season is a span string. Player game statistics shape is
# CONFIRMED (see module docstring); team statistics and any per-player
# season endpoint are UNVERIFIED and parsed defensively.
# ---------------------------------------------------------------------------

BB_LIVE = {"Q1", "Q2", "Q3", "Q4", "OT", "HT", "BT"}
BB_FINAL = {"FT", "AOT"}


def _bb_status(raw):
    status = raw.get("status") or {}
    short = str(status.get("short") or "").upper()
    long = str(status.get("long") or "")
    timer = status.get("timer")  # UNVERIFIED that v1 carries a timer
    if short in BB_LIVE:
        return "live", (f"{short} · {timer}" if timer else long or short)
    if short in BB_FINAL:
        return "final", "Final"
    ts = raw.get("timestamp")
    if ts:
        dt = datetime.fromtimestamp(ts, tz=timezone.utc).astimezone(DENVER)
        return "upcoming", fmt_start_detail(dt)
    return "upcoming", long or "Upcoming"


def map_bb_game(raw, league_name, code_table=None, now=None):
    """One /games entry -> (normalized game dict, meta) or None.
    code_table is an optional {team name: abbreviation} fallback for
    leagues whose payloads omit a team "code" (the NBA table, for the
    NBA); NCAAB passes None and behaves exactly as before. `now`
    (epoch seconds) is injectable for the stale-live guard's tests;
    production callers leave it None (wall clock)."""
    if not isinstance(raw, dict) or not raw.get("id"):
        return None
    teams = raw.get("teams") or {}
    scores = raw.get("scores") or {}
    home_t, away_t = teams.get("home") or {}, teams.get("away") or {}
    if not home_t.get("name") or not away_t.get("name"):
        return None
    status, detail = _bb_status(raw)
    if status == "live":
        snap = (_int((scores.get("home") or {}).get("total")),
                _int((scores.get("away") or {}).get("total")), detail)
        period, clock = _clock_pair(raw.get("status"))
        if _stale_live("bb", raw.get("id"), "basketball",
                       raw.get("timestamp"), snap, now=now) or \
                _clock_stale("bb", raw.get("id"), "basketball",
                             period, clock, now=now) or \
                _noclock_stale("bb", raw.get("id"), "basketball",
                               period, clock, now=now,
                               score=(snap[0], snap[1])) or \
                _frozen_stale("bb", raw.get("id"), "basketball",
                              period, clock, now=now,
                              score=(snap[0], snap[1])):
            status, detail = "final", "Final"
    else:
        _forget_live("bb", raw.get("id"))
    game = {
        "id": int(raw["id"]),
        "league": league_name,
        "sport": "basketball",
        "away": away_t["name"], "away_abbr": team_abbr(away_t, code_table),
        "home": home_t["name"], "home_abbr": team_abbr(home_t, code_table),
        "status": status, "detail": detail,
        "away_score": _int((scores.get("away") or {}).get("total")),
        "home_score": _int((scores.get("home") or {}).get("total")),
        "spread_open": 0.0, "spread_now": 0.0,
        "total_open": 0.0, "total_now": 0.0,
        "stats": {"away": {}, "home": {}},
        "injuries": [],
        # Tip-off epoch from the feed, for the game page's
        # SportsEvent structured data; omitted there when absent.
        "start_ts": raw.get("timestamp"),
    }
    if status == "upcoming":
        game["away_score"] = game["home_score"] = None
    meta = {
        "api": "bb",
        "league_id": (raw.get("league") or {}).get("id"),
        "season": (raw.get("league") or {}).get("season") or bb_season_span(),
        "home_id": home_t.get("id"), "away_id": away_t.get("id"),
    }
    return game, meta


def _bb_stat_inputs(flat):
    """The counting stats the basketball ratings derive from, pulled
    from one flattened statistics payload, or None when any required
    input is missing."""
    fgm = _num(_pick(flat, "field_goals", "total")) or _num(_pick(flat, "field", "goals", "made"))
    fga = _num(_pick(flat, "field_goals", "attempts")) or _num(_pick(flat, "field", "attempt"))
    fta = _num(_pick(flat, "freethrows", "attempts")) or _num(_pick(flat, "free", "attempt"))
    tov = _num(_pick(flat, "turnover"))
    oreb = _num(_pick(flat, "rebounds", "offensive")) or _num(_pick(flat, "offensive", "rebound"))
    dreb = _num(_pick(flat, "rebounds", "defensive")) or _num(_pick(flat, "defensive", "rebound"))
    tpm = _num(_pick(flat, "threepoint", "total")) or _num(_pick(flat, "three", "made"))
    pts = _num(_pick(flat, "points"))
    if None in (fgm, fga, fta, tov, oreb, dreb):
        return None
    return {"fgm": fgm, "fga": fga, "fta": fta, "tov": tov,
            "oreb": oreb, "dreb": dreb, "tpm": tpm or 0.0, "pts": pts}


def bb_labels_pair(home_in, away_in, home_games=1, away_games=1):
    """{"away": labels, "home": labels} from both teams' counting
    inputs. Game mode passes the game's own inputs (games=1);
    season mode passes summed season totals with each team's games
    played — ratings, percentages and rebound shares are ratios and
    hold at either scale, and Pace divides possessions by games so
    it stays a per-game number. Possessions/ratings are derived
    exactly as for the NBA."""
    if home_in is None or away_in is None:
        return None
    ph = home_in["fga"] - home_in["oreb"] + home_in["tov"] + 0.44 * home_in["fta"]
    pa = away_in["fga"] - away_in["oreb"] + away_in["tov"] + 0.44 * away_in["fta"]
    if not ph or not pa:
        return None

    def build(s, opp, own_poss, games):
        out = {"Pace": f"{own_poss / games:.1f}"}  # poss per game ≈ pace
        if s["pts"] is not None:
            out["Off Rating"] = f"{100.0 * s['pts'] / own_poss:.1f}"
        out["eFG%"] = f"{100.0 * (s['fgm'] + 0.5 * s['tpm']) / s['fga']:.1f}%"
        out["Turnover %"] = f"{100.0 * s['tov'] / own_poss:.1f}%"
        denom = s["oreb"] + opp["dreb"]
        if denom:
            out["Off Reb %"] = f"{100.0 * s['oreb'] / denom:.1f}%"
        return out

    home = build(home_in, away_in, ph, home_games)
    away = build(away_in, home_in, pa, away_games)
    if away_in["pts"] is not None:
        home["Def Rating"] = f"{100.0 * away_in['pts'] / pa:.1f}"
    if home_in["pts"] is not None:
        away["Def Rating"] = f"{100.0 * home_in['pts'] / ph:.1f}"
    common = [k for k in ("Pace", "Off Rating", "Def Rating", "eFG%",
                          "Turnover %", "Off Reb %") if k in home and k in away]
    if not common:
        return None
    return {"away": {k: away[k] for k in common},
            "home": {k: home[k] for k in common}}


def map_bb_team_stats(response, home_id, away_id,
                      home_name=None, away_name=None):
    """/games/statistics/teams -> basketball labels when the counting
    stats can be found in the (UNVERIFIED) payload shape, else None.
    Entries join by team id, falling back to the feed's printed team
    name (see _assign_stat_sides)."""
    sides = _assign_stat_sides(response, home_id, away_id,
                               home_name, away_name)
    if len(sides) != 2:
        return None
    return bb_labels_pair(_bb_stat_inputs(sides["home"]),
                          _bb_stat_inputs(sides["away"]))


def bb_team_flat(response, team_id, team_name=None):
    """One team's flattened counting stats from a
    /games/statistics/teams response — by team id, else by the
    feed's printed name — or None. Used to aggregate a team's own
    recent games into season rates."""
    for entry in response or []:
        if isinstance(entry, dict) \
                and (entry.get("team") or {}).get("id") == team_id:
            return _flatten_stats(entry.get("statistics"))
    if team_name:
        want = norm_team_name(team_name)
        for entry in response or []:
            if isinstance(entry, dict) and norm_team_name(
                    (entry.get("team") or {}).get("name")) == want:
                return _flatten_stats(entry.get("statistics"))
    return None


def bb_player_statline(entry):
    """One /games/statistics/players entry (CONFIRMED shape) ->
    {label: number}."""
    if not isinstance(entry, dict):
        return {}
    out = {}
    pts = _num(entry.get("points"))
    if pts is not None:
        out["Pts"] = pts
    reb = entry.get("rebounds")
    if isinstance(reb, dict):
        reb = _num(reb.get("total"))
    else:
        reb = _num(reb)
    if reb is not None:
        out["Reb"] = reb
    ast = _num(entry.get("assists"))
    if ast is not None:
        out["Ast"] = ast
    tp = entry.get("threepoint_goals")
    if isinstance(tp, dict):
        tp = _num(tp.get("total"))
    else:
        tp = _num(tp)
    if tp is not None:
        out["3PT"] = tp
    return out


def bb_player_minutes(entry):
    """Minutes played from a box-score entry, as a float, or None.
    The CONFIRMED v1 shape carries minutes as an "MM:SS" string
    ("27:35"); a bare number (whole minutes) is also accepted."""
    if not isinstance(entry, dict):
        return None
    raw = entry.get("minutes")
    if raw is None:
        return None
    if isinstance(raw, (int, float)):
        return float(raw)
    text = str(raw).strip()
    if ":" in text:
        mm, _, ss = text.partition(":")
        try:
            return int(mm) + int(ss) / 60.0
        except ValueError:
            return None
    return _num(text)


def bb_field_goals(entry):
    """(made, attempts) from a box-score entry's field_goals group,
    or (None, None) when the group is absent or malformed.

    Defensive about the group's inner shape: the documented keys are
    total/attempts, but "made" is accepted for the makes, and a
    combined "11/19" string in any of the make slots is split into
    the pair. (Production served a shape this parse did not match
    and every live row rendered a bogus "FG 0/0" — the caller now
    also refuses to print a 0/0 pair at all; see provider.py.)"""
    if not isinstance(entry, dict):
        return None, None
    fg = entry.get("field_goals")
    if not isinstance(fg, dict):
        return None, None
    made = fg.get("total")
    if made is None:
        made = fg.get("made")
    attempts = fg.get("attempts")
    if attempts is None:
        attempts = fg.get("attempted")
    if isinstance(made, str) and "/" in made:
        left, _, right = made.partition("/")
        return _num(left), _num(attempts if attempts is not None else right)
    return _num(made), _num(attempts)


def _bb_flat_from_pairs(pairs):
    """Build the flat stat fields bb_player_statline() consumes from
    a grouped entry's {normalized-name: value} pairs, or None when
    none of the counting stats is present. Names are matched by
    synonym; values may be numbers or (for minutes) an "MM:SS"
    string."""
    def first(*names):
        for n in names:
            if n in pairs:
                return pairs[n]
        return None

    out = {}
    pts = first("points", "pts")
    if pts is not None:
        out["points"] = pts
    ast = first("assists", "ast")
    if ast is not None:
        out["assists"] = ast
    reb = first("totalrebounds", "rebounds", "reboundstotal", "reb")
    if reb is not None:
        out["rebounds"] = {"total": reb}
    minutes = first("minutes", "min", "minutesplayed")
    if minutes is not None:
        out["minutes"] = minutes
    fgm = first("fieldgoalsmade", "fieldgoalstotal", "fgm")
    fga = first("fieldgoalsattempted", "fieldgoalsattempts", "fga")
    if fgm is None and fga is None:
        combined = first("fieldgoals", "fg")
        if isinstance(combined, str) and "/" in combined:
            left, _, right = combined.partition("/")
            fgm, fga = _num(left), _num(right)
    if fgm is not None or fga is not None:
        out["field_goals"] = {"total": fgm, "attempts": fga}
    tpm = first("threepointersmade", "threepointgoalstotal",
                "threepointsmade", "3pt")
    tpa = first("threepointersattempted", "threepointgoalsattempts",
                "threepointsattempted")
    if tpm is not None or tpa is not None:
        out["threepoint_goals"] = {"total": tpm, "attempts": tpa}
    ftm = first("freethrowsmade", "freethrowsgoalstotal", "ftm")
    fta = first("freethrowsattempted", "freethrowsgoalsattempts", "fta")
    if ftm is not None or fta is not None:
        out["freethrows_goals"] = {"total": ftm, "attempts": fta}
    return out or None


def bb_game_player_entries(response):
    """Normalize a /games/statistics/players response into flat
    per-player entries — the shape bb_player_statline() consumes.

    The documented v1 shape is already flat (one entry per player:
    {game, team, player, type, minutes, field_goals{...}, ...}) and
    passes through unchanged. The per-team GROUPED shape the
    American-Football endpoint turned out to have in production —
    one entry per team carrying "groups", each group holding
    "players" whose "statistics" are {name, value} pairs — is
    flattened defensively, merging a player's groups into one
    entry, so a shape surprise on this host can never blank the
    section the way it did for football. Anything unrecognized is
    skipped; this never raises.
    """
    out = []
    for entry in response or []:
        if not isinstance(entry, dict):
            continue
        groups = entry.get("groups")
        if not isinstance(groups, list):
            if isinstance(entry.get("player"), dict):
                out.append(entry)  # already flat (documented shape)
            continue
        team = entry.get("team") or {}
        game = entry.get("game") or {}
        merged, order = {}, []
        for grp in groups:
            if not isinstance(grp, dict):
                continue
            for p in grp.get("players") or []:
                if not isinstance(p, dict):
                    continue
                player = p.get("player") or {}
                pid = player.get("id")
                if pid is None or not player.get("name"):
                    continue
                slot = merged.get(pid)
                if slot is None:
                    slot = merged[pid] = {"player": player, "pairs": {}}
                    order.append(pid)
                if p.get("type") and "type" not in slot:
                    slot["type"] = p["type"]
                for s in p.get("statistics") or []:
                    if not isinstance(s, dict):
                        continue
                    key = _norm_stat_name(s.get("name"))
                    v = _num(s.get("value"))
                    if v is not None:
                        slot["pairs"][key] = v
                    elif key in ("minutes", "min", "minutesplayed") \
                            and isinstance(s.get("value"), str) \
                            and ":" in s["value"]:
                        slot["pairs"][key] = s["value"]
                    elif key in ("fieldgoals", "fg") \
                            and isinstance(s.get("value"), str) \
                            and "/" in s["value"]:
                        # A combined "11/19" shooting string: kept
                        # raw for _bb_flat_from_pairs to split.
                        slot["pairs"][key] = s["value"]
        for pid in order:
            slot = merged[pid]
            flat = _bb_flat_from_pairs(slot["pairs"])
            if flat is None:
                continue
            flat.update({"game": game, "team": team,
                         "player": slot["player"]})
            if slot.get("type"):
                flat["type"] = slot["type"]
            out.append(flat)
    return out


# ---------------------------------------------------------------------------
# API-MMA mapping (added Dec 12, 2026 for UFC 335).
#
# Documented fight shape (API-MMA reference mirrors read Dec 12):
#   {id, date, time, timestamp, timezone, event, category, main_card,
#    status: {long, short},
#    fighters: {first: {id, name, photo, winner},
#               second: {id, name, photo, winner}}}
# Results rows carry {fight_id, won_type, round, minute, ko_type,
# sub_type, scores}; fighter-stat rows carry {fight_id, fighter_id,
# strikes{total{head,body,legs}, power{...}}, takedowns{landed,
# attempts}, submissions, control_time, knockdowns}.
#
# These mappers are deliberately strict: a row that does not carry the
# documented identity fields maps to None and is dropped by the caller.
# The UFC page overlays feed data only on a confident fighter-pair
# match against its verified card (see mma_pair_tier), so an
# unexpected shape can never invent a bout, a winner, or a statistic.
# ---------------------------------------------------------------------------

def mma_name_key(name):
    """Accent/case/punctuation-insensitive fighter-name key."""
    import unicodedata
    text = unicodedata.normalize("NFKD", str(name or ""))
    text = "".join(c for c in text if not unicodedata.combining(c))
    return re.sub(r"[^a-z0-9]+", " ", text.lower()).strip()


# Name variants the poster and the feed disagree on. The card is
# verified from the event poster; a feed fighter record can carry an
# older name for the same man. Keys are mma_name_key outputs; the
# value is the canonical key both sides fold to.
#   Bobby Green -> King Green: he fought most of his career as Bobby
#   Green and later legally changed his name to King Green — the
#   name on the UFC 335 card. A feed record that still says Bobby
#   Green is the same fighter, and on Dec 12, 2026 the exact-pair
#   overlay discarded his finished bout for exactly this reason.
MMA_NAME_ALIASES = {
    "bobby green": "king green",
}


def mma_match_key(name):
    """Canonical matching key: the name key folded through aliases."""
    key = mma_name_key(name)
    return MMA_NAME_ALIASES.get(key, key)


def _mma_surname_compatible(key_a, key_b):
    """Same surname (last token) AND compatible first names.

    Compatible means equal, or one a prefix of the other with at
    least 3 letters (chris / christopher). Different first names
    that merely share a surname — justin tafa vs junior tafa,
    brothers — are NOT compatible.
    """
    a, b = key_a.split(), key_b.split()
    if not a or not b or a[-1] != b[-1]:
        return False
    fa, fb = a[0], b[0]
    if fa == fb:
        return True
    short, long_ = (fa, fb) if len(fa) <= len(fb) else (fb, fa)
    return len(short) >= 3 and long_.startswith(short)


def mma_pair_tier(bout_a, bout_b, feed_first, feed_second):
    """How surely a feed fight is a card bout: 2, 1, or 0.

    Tier 2 — both fighters match by canonical key (exact name or a
    known alias), in either corner order.
    Tier 1 — one fighter matches by canonical key AND the other
    matches by surname with a compatible first name. A surname-only
    match on BOTH sides is never a match (tier 0): two shared
    surnames prove nothing about which fight this is.
    """
    bout = (mma_match_key(bout_a), mma_match_key(bout_b))
    feed = (mma_match_key(feed_first), mma_match_key(feed_second))
    for order in ((0, 1), (1, 0)):
        if bout[0] == feed[order[0]] and bout[1] == feed[order[1]]:
            return 2
        if (bout[0] == feed[order[0]]
                and _mma_surname_compatible(bout[1], feed[order[1]])):
            return 1
    return 0


def mma_fight_view(raw):
    """One documented API-MMA fight row -> normalized dict, or None."""
    if not isinstance(raw, dict):
        return None
    fighters = raw.get("fighters") or {}
    first = fighters.get("first") or {}
    second = fighters.get("second") or {}
    if not first.get("name") or not second.get("name"):
        return None
    status = raw.get("status") or {}
    return {
        "id": raw.get("id"),
        "event": str(raw.get("event") or ""),
        "category": str(raw.get("category") or ""),
        "date": str(raw.get("date") or ""),
        "time": str(raw.get("time") or ""),
        "timestamp": raw.get("timestamp"),
        "main_card": bool(raw.get("main_card")),
        "status_short": str(status.get("short") or "").upper(),
        "status_long": str(status.get("long") or ""),
        "first": {"id": first.get("id"), "name": str(first["name"]),
                  "winner": first.get("winner")},
        "second": {"id": second.get("id"), "name": str(second["name"]),
                   "winner": second.get("winner")},
    }


def mma_result_text(raw):
    """Documented result row -> plain result line, or '' if unusable.

    Only fields the feed actually sent are named; an unrecognized
    won_type is shown verbatim rather than translated by guesswork.
    """
    if not isinstance(raw, dict):
        return ""
    won = str(raw.get("won_type") or "").strip()
    if not won:
        return ""
    method = {"KO": "KO", "TKO": "TKO", "SUB": "Submission",
              "POINTS": "Decision", "DEC": "Decision"}.get(
                  won.upper(), won)
    detail = raw.get("sub_type") or raw.get("ko_type")
    if detail:
        method = f"{method} ({detail})"
    parts = [method]
    rnd = _int(raw.get("round"))
    minute = str(raw.get("minute") or "").strip()
    if rnd is not None:
        parts.append(f"Round {rnd}" + (f", {minute}" if minute else ""))
    scores = raw.get("scores")
    if isinstance(scores, list) and scores:
        clean = [str(s) for s in scores if str(s).strip()]
        if clean:
            parts.append(", ".join(clean))
    return " · ".join(parts)


def mma_stat_line(raw):
    """Documented fighter-stat row -> glanceable stat line, or ''."""
    if not isinstance(raw, dict):
        return ""
    parts = []
    strikes = raw.get("strikes") or {}
    total = strikes.get("total") or {}
    landed = [_int(total.get(k)) for k in ("head", "body", "legs")]
    if all(v is not None for v in landed):
        parts.append(f"Strikes {sum(landed)} "
                     f"(head {landed[0]} · body {landed[1]} · "
                     f"legs {landed[2]})")
    takedowns = raw.get("takedowns") or {}
    td_landed, td_att = _int(takedowns.get("landed")), _int(
        takedowns.get("attempts"))
    if td_landed is not None and td_att is not None:
        parts.append(f"Takedowns {td_landed}/{td_att}")
    subs = _int(raw.get("submissions"))
    if subs is not None:
        parts.append(f"Sub attempts {subs}")
    knockdowns = _int(raw.get("knockdowns"))
    if knockdowns is not None:
        parts.append(f"Knockdowns {knockdowns}")
    control = str(raw.get("control_time") or "").strip()
    if control:
        parts.append(f"Control {control}")
    return " · ".join(parts)
