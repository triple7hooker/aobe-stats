"""Statpad co-source for game-page team stats.

Dec 22, 2026 — the dual-run transition. Randy's order: "Make
the transition, switch to Statpad. Maintain what we have —
can they both run together?" They can, and this module is
the second runner. API-Sports stays fully wired (paid
through Jan 11, 2027); Statpad stands beside it in the
GAP-FILLER seat: when the primary's team-statistics answer
for a game comes back empty — the failure that left the
grids bare for six hours on Dec 22 — the providers ask
Statpad for the same game instead, map its box score into
the SAME glance-grid payload the API-Sports mappers produce
(same label functions, same formats), and the landing flows
through the exact path any landing takes: page render,
landing clocks, and the durable store's write-through
(stats_store.py, with the source recorded).

A later flip needs no code change: STATS_PRIMARY=statpad
makes the providers ask Statpad FIRST for live/final team
stats, with API-Sports as the fallback. The default (unset,
or anything else) is the gap-filler arrangement above.

KEY DISCIPLINE: the key is read from the STATPAD_API_KEY
environment variable at call time — never hardcoded, never
logged. With no key set, enabled() is False, every entry
point answers None without a network touch, and the site
behaves exactly as it did before this module existed.

BUDGET DISCIPLINE (the free tier is 2,500 requests a month
at 1 request/second): REST only, no stream. Calls happen
only for games the primary came back empty on. The day's
games list is cached per league, so a whole slate's matching
costs one list call; box scores cache per game; the client
paces itself to one call per MIN_INTERVAL_S across the
whole process. The providers add a per-game negative cache
on top, so a game Statpad cannot describe is not re-asked
every enrich cycle.

MATCHING DOCTRINE: a Statpad game fills an API-Sports game
only when BOTH teams match (name/market, with the alias as
corroboration) and, when both feeds print a score, the
scores agree under the match's orientation. Anything less
— one side, two candidate games, a score that disagrees —
answers None. Honest empty beats somebody else's numbers;
that is the site's standing law, and a second feed does not
bend it.

FAILURE DOCTRINE: like stats_store, this module never
raises into a caller. Any transport error, bad JSON, or
shape surprise answers None — the pre-Statpad behavior.

DEC 23, 2026 — THE EMPTY TEAMS LIST. The first real test
(the morning after this module deployed) found the grids
still bare with Statpad wired in. Cause, verified against
Statpad's own published sample bodies — the untrimmed real
API responses they offer for download (NBA, NCAAB, NFL,
NCAAF): the box score's `teams` list, the team-totals list
this module was built to read, ships EMPTY (`"teams": []`,
`"period_scores": []` too) while `players` is fully
populated. The docs describe the totals list; the API does
not currently fill it. So fetch_team_stats now derives a
team's totals from its player lines whenever the totals
list does not describe the team — the same counting stats,
summed. On the vendor's own NCAAB sample the player sums
reproduce the final exactly (Wagner 41, UConn 83). The
official totals, when Statpad starts filling them, still
win: the teams list is read first, player sums second.
And because the silent-None doctrine made this failure
invisible for hours, the module now records the reason
for its most recent miss (last_miss()) for diagnostics.

DEC 23, 2026 — ROUND 2 (the live-gate refinement). The
player-sums fix deployed (commit 84991bd) and the grids
STILL stayed bare on a live game (NJIT @ Wagner). Tracing
the remaining links: every production attempt dies at or
before the match — and for a LIVE game the likeliest
executioner is the score-agreement gate itself. Two live
feeds print the score on independent cadences (ours was
observed frozen at 18-24 for twenty minutes, then jumping
to 22-27); demanding EXACT agreement at the fetch instant
means the gate measures feed latency, not identity, and
the 300s negative cache spaces the retries so the feeds
rarely sync. Identity for a same-day, same-league game is
already established by BOTH team names matching; a wrong
game would need the same two teams playing again within
hours. So: for a game that is NOT final, a unique
both-teams match whose scheduled start is within three
hours of ours is accepted even when the printed scores
disagree (recorded as last_match() "teams-only-live").
FINALS KEEP THE VETO — their scores are frozen, agreement
costs nothing, and their rows are written to the durable
store forever. A stale entry for a previous meeting of
the same teams (a next-day tournament rematch) is kept
out by the three-hour window. Two smaller hardening
items ride along: the env key is stripped of surrounding
whitespace (a hand-pasted key with a trailing newline
fails auth silently, and _get maps every failure to the
same None), and last_match() records how the most recent
successful match was made, so /admin/health can finally
show the co-source's own account of itself.

DEC 24, 2026 — ROUND 2 (the player-logs crawl). The props
fallback's history crawl (fetch_player_logs, added this
morning) built ZERO players in production while its
fixture suite built five: the crawl asked the games list
for a single from/to range 200 days wide, and the vendor's
range cap is 31 days ("Lists, pagination and dates"), so
every history ask was refused into the same silent None.
The crawl now walks 30-day windows newest-first at the
maximum page size, the roster read follows its pages and
reads full_name, a per-player rescue covers a roster that
names nobody, and every crawl prints what it saw (PROPS
LOGS) — the full account is at _team_player_logs.

DEC 25, 2026 — THE RESERVE GUARD (statpad_guard.py).
Statpad's 80% email landed this morning: 2,001 of the
free period's 2,500 requests used, reset Jan 23, 2027 —
499 left, and the cutover rollback (AOBE_VENDOR_CALLS=1)
put the vendors back in the serving path the same day.
Randy's order: guard the reserve, fallback only. So,
while this layer stands:

- primary_mode() answers False whatever STATS_PRIMARY
  says — Statpad never sits in the primary seat, and the
  providers ask it only where they already did: after
  the API-Sports answer for a game came back empty or
  unusable, or after the API-Sports props build produced
  nobody for a due, lined game.
- EVERY outbound request passes statpad_guard.authorize()
  in _get, under the reason its entry point declares
  ("fallback-empty" from fetch_team_stats, "props-due"
  from fetch_player_logs): the persistent budget (350 on
  first boot — the 499 reported, minus a safety margin)
  decrements before the request goes out, and the spend
  is ledgered with its endpoint and reason. At zero the
  guard makes this module inert: enabled() answers
  False, the entry points answer their disabled shapes,
  and blocked attempts are ledgered as "blocked-budget"
  — no silent spend, in either direction.
- The props crawl additionally carries a per-crawl call
  cap (PROPS_CRAWL_CALL_CAP): one fetch_player_logs may
  spend at most that many requests, however the windows
  and rosters paginate — the Dec 24 crawl's appetite is
  bounded per build, not just per period.
"""

import json
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from zoneinfo import ZoneInfo

import apisports
import statpad_guard

BASE = "https://api.statpad.dev"
TIMEOUT_S = 8.0
# Free tier: 1 request/second. The client paces every call
# process-wide; tests may lower this, production must not
# raise it above the tier's rate.
MIN_INTERVAL_S = 1.05
_GAMES_TTL_S = 120.0        # a league-day's list, per process
_BOX_TTL_S = 90.0           # a live game's box score
_BOX_FINAL_TTL_S = 3600.0   # a finished game's box score
_MAX_PAGES = 3              # games-list pages followed per day
_DENVER = ZoneInfo("America/Denver")

_lock = threading.Lock()
_last_call = {"at": 0.0}
_calls = {"n": 0}
_last_miss = {"reason": None, "at": 0.0}
_last_match = {"how": None, "at": 0.0}
_games_cache = {}   # (league, key) -> (fetched_at, games, teams)
_box_cache = {}     # (league, game_id) -> (fetched_at, box)
_roster_cache = {}  # (league, game_id) -> (fetched_at, {pid: info})


# -- configuration -------------------------------------------------

def api_key():
    """The Statpad key from the environment, or None. Read at
    call time so a key set (or rotated) in Render takes effect
    without a code change — and so tests can toggle it.
    Surrounding whitespace is stripped (Dec 23, 2026, round
    2): a hand-pasted value carrying a trailing newline or
    space is not the key Statpad issued, and the Bearer
    header built from it fails auth — silently, like every
    _get failure."""
    return (os.environ.get("STATPAD_API_KEY") or "").strip() \
        or None


def enabled():
    # THE CUTOVER (Dec 25, 2026): with the vendor transports
    # closed (apisports.vendor_calls_enabled() False — the
    # default), Statpad reports disabled no matter what key
    # or mode the environment carries, so every provider
    # branch that asks enabled()/primary_mode() takes the
    # pipe path. AOBE_VENDOR_CALLS=1 restores the dual-run.
    if not apisports.vendor_calls_enabled():
        return False
    if not api_key():
        return False
    # THE RESERVE GUARD (Dec 25, 2026): an exhausted
    # reserve presents exactly this disabled shape — the
    # providers skip the seat, the entry points answer
    # None, and nothing reaches the transport.
    if statpad_guard.exhausted():
        return False
    return True


# THE RESERVE GUARD (Dec 25, 2026): while this layer
# stands, the guard's fallback-only law overrides the
# STATS_PRIMARY arrangement below — see primary_mode().
_GUARD_FALLBACK_ONLY = True


def primary_mode():
    """True when STATS_PRIMARY names Statpad: the providers
    then ask Statpad first and API-Sports second. Anything
    else — unset included — is the gap-filler arrangement.
    Always False while the cutover's vendor cut is on.
    Also always False while the RESERVE GUARD stands
    (Dec 25, 2026): the guard's whole law is that Statpad
    answers only after API-Sports comes back empty, so
    the primary seat stays empty whatever STATS_PRIMARY
    says, until the guard layer is retired."""
    if not apisports.vendor_calls_enabled():
        return False
    if _GUARD_FALLBACK_ONLY:
        return False
    return (os.environ.get("STATS_PRIMARY") or "") \
        .strip().lower() == "statpad"


def call_count():
    """Process-wide Statpad calls made (tests and burn
    accounting read this; nothing in production depends on
    it)."""
    return _calls["n"]


def _note_miss(reason):
    """Record why the most recent gap-fill attempt missed
    (Dec 23, 2026 — diagnostics only; behavior is unchanged:
    a miss is still a silent None to the caller)."""
    _last_miss["reason"] = reason
    _last_miss["at"] = time.time()


def last_miss():
    """A copy of the most recent miss record:
    {"reason": str|None, "at": epoch}. Reasons:
    "no-key", "league-unsupported", "games-list-unreachable",
    "no-matching-game", "scores-disagree", "ambiguous-match",
    "boxscore-unreachable", "box-has-no-team-stats"."""
    return dict(_last_miss)


def note_miss(reason):
    """Public seam for the providers (Dec 23, 2026, round
    3): when a gap-fill attempt dies OUTSIDE this module —
    an exception escaping fetch_team_stats into the
    provider's hands — the provider records the miss here,
    so the attempt still names itself in last_miss()
    instead of vanishing. Same record _note_miss keeps."""
    _note_miss(reason)


def _note_match(how):
    """Record how the most recent successful match was made
    (Dec 23, 2026, round 2 — diagnostics only): "exact"
    (teams matched, printed scores agreed) or
    "teams-only-live" (a live game accepted on both team
    names + start-time proximity despite a score
    disagreement between the two live feeds)."""
    _last_match["how"] = how
    _last_match["at"] = time.time()


def last_match():
    """A copy of the most recent successful-match record:
    {"how": str|None, "at": epoch}."""
    return dict(_last_match)


def reset_for_tests():
    with _lock:
        _games_cache.clear()
        _box_cache.clear()
        _roster_cache.clear()
        _calls["n"] = 0
        _last_call["at"] = 0.0
        _last_miss["reason"] = None
        _last_miss["at"] = 0.0
        _last_match["how"] = None
        _last_match["at"] = 0.0
        _logs_gate_at.clear()
        statpad_guard.reset_for_tests()


# -- the reserve guard's call context (Dec 25, 2026) --------
#
# _get is the module's only transport door, but it does not
# know WHY a call is being made — the entry points do.
# They declare it on this thread-local for the duration of
# the fetch: fetch_team_stats runs under "fallback-empty",
# fetch_player_logs under "props-due" with the per-crawl
# cap below. _get reads it to authorize (and ledger) every
# request with the guard, and to stop a props crawl at its
# cap. Calls made outside any entry point — none exist in
# the module today — would default to "fallback-empty".

_ctx = threading.local()

# One props crawl's maximum outbound requests (Dec 25,
# 2026). A cold two-team crawl's honest appetite is ~30
# (find + window lists, which the caches share across
# teams, + up to 10 finals' boxes per team + a roster or
# two per team); the cap sits just above that, so a normal
# crawl never feels it, while the pathological shapes —
# deep window walks, page-chasing lists, the 24-lookup
# roster rescue on both teams — cannot turn one build
# into a hundred requests against the reserve.
PROPS_CRAWL_CALL_CAP = 40


class _call_context:
    """Declare the guard context for one entry point's
    fetch (see above). Restores the previous context on
    exit, so a nested or repeated fetch starts clean."""

    def __init__(self, reason, crawl_cap=None):
        self._reason = reason
        self._crawl_cap = crawl_cap
        self._saved = None

    def __enter__(self):
        self._saved = (getattr(_ctx, "reason", None),
                       getattr(_ctx, "crawl_cap", None),
                       getattr(_ctx, "crawl_used", 0))
        _ctx.reason = self._reason
        _ctx.crawl_cap = self._crawl_cap
        _ctx.crawl_used = 0
        return self

    def __exit__(self, *exc):
        (_ctx.reason, _ctx.crawl_cap,
         _ctx.crawl_used) = self._saved
        return False


def _note_budget_block(endpoint):
    """Ledger a blocked attempt for an entry point that
    found the reserve exhausted before reaching the
    transport (its enabled() gate answered False on the
    guard's account — not for a missing key or the vendor
    cut, which keep their pre-guard silence)."""
    if apisports.vendor_calls_enabled() and api_key() \
            and statpad_guard.exhausted():
        statpad_guard.note_blocked(endpoint)


# -- transport -----------------------------------------------------

def _get(path, params=None):
    """One paced, keyed GET against the Statpad API. Parsed
    JSON on success; None on ANY failure — no key, transport
    error, non-200, bad JSON. Never raises. While the
    cutover's vendor cut is on (the default), this transport
    refuses before the key is even read: belt and suspenders
    behind enabled()/primary_mode(), so no present or future
    caller can reach the Statpad API from the running app."""
    if not apisports.vendor_calls_enabled():
        return None
    key = api_key()
    if not key:
        return None
    # THE RESERVE GUARD (Dec 25, 2026): every request that
    # reaches this door is authorized against the budget
    # BEFORE it goes out, under the entry point's declared
    # reason, and a props crawl stops at its per-crawl
    # cap. A refusal answers None — the exact shape this
    # transport already answers for every other failure —
    # and the guard ledgers the spend or the block; there
    # is no silent path past this point.
    reason = getattr(_ctx, "reason", None) or "fallback-empty"
    crawl_cap = getattr(_ctx, "crawl_cap", None)
    if crawl_cap is not None \
            and getattr(_ctx, "crawl_used", 0) >= crawl_cap:
        _note_miss("props-cap")
        return None
    if not statpad_guard.authorize(path, reason):
        _note_miss("budget-exhausted")
        return None
    if crawl_cap is not None:
        _ctx.crawl_used = getattr(_ctx, "crawl_used", 0) + 1
    url = BASE + path
    if params:
        url += "?" + urllib.parse.urlencode(params)
    with _lock:
        wait = MIN_INTERVAL_S - (time.monotonic() - _last_call["at"])
        if wait > 0:
            time.sleep(wait)
        _last_call["at"] = time.monotonic()
        _calls["n"] += 1
    req = urllib.request.Request(url, headers={
        "Authorization": "Bearer " + key,
        "Accept": "application/json",
        "User-Agent": "aobe-stats/1.0 (statpad co-source)",
    })
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT_S) as resp:
            if getattr(resp, "status", 200) != 200:
                return None
            body = resp.read()
    except Exception:
        return None
    try:
        return json.loads(body.decode("utf-8"))
    except Exception:
        return None


def _cursor_of(payload):
    """The next-page cursor from a list payload, in whatever
    shape it arrived (a bare string, or an object carrying
    one), or None when the list is complete."""
    cur = (payload or {}).get("next_cursor")
    if isinstance(cur, str):
        return cur or None
    if isinstance(cur, dict):
        for k in ("cursor", "next", "after", "id"):
            v = cur.get(k)
            if isinstance(v, str) and v:
                return v
    return None


def _games_list(league, params, cache_key):
    """The games for one league query (a schedule day, or a
    from/to window), following up to _MAX_PAGES pages.
    Returns (games, teams_by_id) or None on failure. Cached
    per query: a slate's worth of gap-fills costs one list
    call, not one per game."""
    now = time.monotonic()
    hit = _games_cache.get((league, cache_key))
    if hit is not None and now - hit[0] < _GAMES_TTL_S:
        return hit[1], hit[2]
    games, teams = [], {}
    page_params = dict(params)
    for _ in range(_MAX_PAGES):
        payload = _get(f"/v1/{league}/games", page_params)
        if not isinstance(payload, dict):
            if not games:
                return None
            break
        for g in payload.get("data") or []:
            if isinstance(g, dict):
                games.append(g)
        for t in payload.get("teams") or []:
            if isinstance(t, dict) and t.get("id"):
                teams[t["id"]] = t
        cursor = _cursor_of(payload)
        if not cursor:
            break
        page_params = dict(params, cursor=cursor)
    _games_cache[(league, cache_key)] = (now, games, teams)
    return games, teams


def _boxscore(league, game_id, is_final):
    """One game's box score, cached per game (long for
    finals — their numbers cannot change; the durable store
    is the permanent cover, this cache only spares repeat
    asks inside one process)."""
    now = time.monotonic()
    hit = _box_cache.get((league, game_id))
    if hit is not None:
        ttl = _BOX_FINAL_TTL_S if is_final else _BOX_TTL_S
        if now - hit[0] < ttl:
            return hit[1]
    payload = _get(f"/v1/{league}/games/{game_id}/boxscore")
    if not isinstance(payload, dict):
        return None
    _box_cache[(league, game_id)] = (now, payload)
    return payload


# -- matching --------------------------------------------------------

def _norm(text):
    return apisports.norm_team_name(text or "")


def _side_match(our_name, our_abbr, market, name, alias):
    """Does one of Statpad's teams describe OUR team? Strong
    on names: our full name equals their market (the school /
    city half) or their market+name combined, or one contains
    the other with a sane length. The alias (abbreviation)
    corroborates: alias + a market that appears in our name
    also matches. Anything weaker is not a match — see the
    module's matching doctrine."""
    ours = _norm(our_name)
    mkt = _norm(market)
    combined = _norm(f"{market or ''} {name or ''}")
    if ours and mkt and (ours == mkt or ours == combined
                         or combined.startswith(ours)
                         or (len(ours) >= 4 and ours in combined)):
        return True
    if our_abbr and alias \
            and str(our_abbr).upper() == str(alias).upper() \
            and mkt and (mkt in ours or ours in combined):
        return True
    return False


def _game_side_idents(game, side):
    """(market, name, alias) Statpad prints for one side of
    one of its games."""
    return (game.get(f"{side}_team_market"),
            game.get(f"{side}_team_name"),
            game.get(f"{side}_team_alias"))


def _scores_agree(game, sp_game, swapped):
    """When both feeds print a score, the match must agree
    with it under its orientation. A feed that has not
    printed one yet (None) cannot disagree."""
    ours = (game.get("away_score"), game.get("home_score"))
    if not all(isinstance(v, int) for v in ours):
        return True
    if swapped:
        theirs = (sp_game.get("home_score"), sp_game.get("away_score"))
    else:
        theirs = (sp_game.get("away_score"), sp_game.get("home_score"))
    if not all(isinstance(v, int) for v in theirs):
        return True
    return ours == theirs


def _scheduled_close(sp_game, start_ts):
    """Is Statpad's game scheduled within three hours of
    ours? The corroboration for the live teams-only tier
    (Dec 23, 2026, round 2): it keeps a previous meeting
    of the same two teams — yesterday's game, or a stale
    list entry — from standing in for today's, while any
    honest listing of the same game sits minutes away.
    Unparseable on either side answers False: no time
    corroboration, no live acceptance."""
    if not start_ts:
        return False
    raw = sp_game.get("scheduled_at")
    if not isinstance(raw, str) or not raw:
        return False
    try:
        ts = datetime.fromisoformat(
            raw.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return False
    return abs(ts - start_ts) <= 3 * 3600


def _find_game(league, game):
    """Statpad's game for OUR game dict, or None. Tries the
    game's Denver schedule day first, then one from/to
    window around its start (a late game can sit on either
    side of a date line depending on the feed's day). Both
    teams must match and exactly one candidate may survive.
    Printed scores must agree — EXCEPT on a game that is
    not final, where a unique both-teams match scheduled
    within three hours of ours is accepted despite a score
    disagreement (Dec 23, 2026, round 2: two live feeds
    print on independent cadences, so on a live game the
    exact-agreement gate measures latency, not identity;
    finals keep the veto, their scores being frozen)."""
    start_ts = game.get("start_ts")
    queries = []
    if start_ts:
        day = datetime.fromtimestamp(start_ts, _DENVER) \
            .strftime("%Y-%m-%d")
        queries.append(({"date": day, "tz": "America/Denver"},
                        f"date:{day}"))
        frm = datetime.utcfromtimestamp(start_ts - 20 * 3600) \
            .strftime("%Y-%m-%dT%H:%M:%SZ")
        to = datetime.utcfromtimestamp(start_ts + 8 * 3600) \
            .strftime("%Y-%m-%dT%H:%M:%SZ")
        queries.append(({"from": frm, "to": to},
                        f"win:{int(start_ts // 3600)}"))
    else:
        day = datetime.now(_DENVER).strftime("%Y-%m-%d")
        queries.append(({"date": day, "tz": "America/Denver"},
                        f"date:{day}"))
    saw_list = False
    saw_disagree = False
    disagree_sp = None
    for params, cache_key in queries:
        listed = _games_list(league, params, cache_key)
        if not listed:
            continue
        saw_list = True
        games, _teams = listed
        exact = []
        close = []
        for sp in games:
            if not isinstance(sp, dict) or not sp.get("id"):
                continue
            hm = _game_side_idents(sp, "home")
            am = _game_side_idents(sp, "away")
            direct = (
                _side_match(game.get("away"), game.get("away_abbr"),
                            *am)
                and _side_match(game.get("home"),
                                game.get("home_abbr"), *hm))
            swapped = (
                _side_match(game.get("away"), game.get("away_abbr"),
                            *hm)
                and _side_match(game.get("home"),
                                game.get("home_abbr"), *am))
            if direct and _scores_agree(game, sp, False):
                exact.append((sp, False))
            elif swapped and _scores_agree(game, sp, True):
                exact.append((sp, True))
            elif direct or swapped:
                # The teams matched; only the printed scores
                # kept this candidate out (Dec 23, 2026 —
                # recorded so a live-feed timing skew is
                # distinguishable from a missing game).
                saw_disagree = True
                disagree_sp = sp
                if _scheduled_close(sp, start_ts):
                    close.append((sp, not direct))
        if len(exact) == 1:
            _note_match("exact")
            return exact[0]
        if len(exact) > 1 or len(close) > 1:
            _note_miss("ambiguous-match")
            return None  # ambiguous: honest empty (doctrine)
        if len(close) == 1 \
                and game.get("status") != "final":
            # Live (Dec 23, 2026, round 2): identity is the
            # two team names plus a start time minutes from
            # ours; the score disagreement is the two feeds'
            # latency, and the box score fetched next is
            # this game's own either way. Finals never take
            # this tier — see the docstring.
            _note_match("teams-only-live")
            return close[0]
    if not saw_list:
        _note_miss("games-list-unreachable")
    elif saw_disagree:
        _note_miss("scores-disagree")
        if game.get("status") == "final" and disagree_sp is not None:
            # Dec 23, 2026 (round 5): a finals scores-disagree
            # veto fired all evening (last_miss at 17:53 and
            # 18:02) with no way to judge it — the miss record
            # names the veto but not the scores. Log both
            # sides' printed scores, ours and Statpad's, so
            # the next read can tell a stale slate score (our
            # bug) from a wrong Statpad score (the veto doing
            # its job). The veto itself is unchanged.
            print(f"[aobe-stats] statpad: finals scores-disagree "
                  f"for {game.get('away')} @ {game.get('home')}: "
                  f"ours away={game.get('away_score')} "
                  f"home={game.get('home_score')}; statpad "
                  f"away={disagree_sp.get('away_score')} "
                  f"home={disagree_sp.get('home_score')}",
                  flush=True)
    else:
        _note_miss("no-matching-game")
    return None


# -- mapping ---------------------------------------------------------

def _num(value):
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value)
        except ValueError:
            return None
    return None


def _fb_flat(stats):
    """One team's Statpad football totals, curated into the
    flat vocabulary apisports.af_team_labels already reads —
    so a Statpad landing formats EXACTLY like an API-Sports
    one (same labels, same rate strings). Codes per Statpad's
    football docs (teams list): offense carries first_downs,
    yards, turnovers and (NFL) plays / yards_per_play /
    red_zone_*; the recorded-sample efficiency spelling
    (third_down_att / third_down_conv) is accepted too.
    A code Statpad does not fill stays absent, and the label
    layer simply omits that label — never an invented one."""
    stats = stats or {}
    off = stats.get("offense") or {}
    pas = stats.get("passing") or {}
    fum = stats.get("fumbles") or {}
    eff = stats.get("efficiency") or {}
    flat = {}
    yards = _num(off.get("yards"))
    if yards is not None:
        flat["total_yards"] = yards
    plays = _num(off.get("plays"))
    if plays is not None:
        flat["total_plays"] = plays
    ypp = _num(off.get("yards_per_play"))
    if ypp is not None:
        flat["yards_per_play"] = ypp
    conv = _num(off.get("third_down_conversions"))
    if conv is None:
        conv = _num(eff.get("third_down_conv"))
    att = _num(off.get("third_down_attempts"))
    if att is None:
        att = _num(eff.get("third_down_att"))
    if conv is not None:
        flat["third_down_conversions"] = conv
    if att is not None:
        flat["third_down_attempts"] = att
    rzm = _num(off.get("red_zone_made"))
    rza = _num(off.get("red_zone_attempts"))
    if rzm is not None:
        flat["red_zone_made"] = rzm
    if rza is not None:
        flat["red_zone_attempts"] = rza
    to = _num(off.get("turnovers"))
    if to is None:
        parts = [_num(fum.get("lost")), _num(pas.get("interceptions"))]
        if any(p is not None for p in parts):
            to = sum(p or 0.0 for p in parts)
    if to is not None:
        flat["turnovers"] = to
    return flat


def _bb_inputs(stats, pts):
    """One team's Statpad basketball totals as the counting
    inputs apisports.bb_labels_pair derives from — the same
    contract _bb_stat_inputs fills on the API-Sports side, so
    the ratings math and formats are identical. Codes per
    Statpad's basketball docs (teams list, one `basketball`
    category). pts comes from the game's score (the totals
    list carries no points code)."""
    bb = (stats or {}).get("basketball") or {}
    fgm = _num(bb.get("field_goals_made"))
    fga = _num(bb.get("field_goals_att"))
    fta = _num(bb.get("free_throws_att"))
    tov = _num(bb.get("total_turnovers"))
    if tov is None:
        tov = _num(bb.get("turnovers"))
    oreb = _num(bb.get("offensive_rebounds"))
    dreb = _num(bb.get("defensive_rebounds"))
    tpm = _num(bb.get("three_points_made"))
    if None in (fgm, fga, fta, tov, oreb, dreb):
        return None
    return {"fgm": fgm, "fga": fga, "fta": fta, "tov": tov,
            "oreb": oreb, "dreb": dreb, "tpm": tpm or 0.0,
            "pts": pts}


def _player_lines(box, team_id):
    """The stat dicts of one team's player lines in a box
    score — the part of the box Statpad actually fills
    (Dec 23, 2026; see the module header)."""
    for entry in box.get("players") or []:
        if isinstance(entry, dict) \
                and entry.get("team_id") == team_id:
            yield entry.get("stats") or {}


def _bb_inputs_from_players(box, team_id, pts):
    """One team's basketball counting inputs summed from its
    player lines — the fallback when the box score's teams
    list does not describe the team (today: always, the list
    ships empty). Same return contract as _bb_inputs. The
    turnover input is the sum of PLAYER turnovers: team
    turnovers (shot-clock violations and the like, which the
    totals list carries as the gap between `turnovers` and
    `total_turnovers`) have no player to hang on, so the
    input runs a little light rather than inventing them.
    A core code no line carries at all answers None — a sum
    over nothing is not a statistic."""
    keys = ("field_goals_made", "field_goals_att",
            "free_throws_att", "offensive_rebounds",
            "defensive_rebounds", "three_points_made")
    sums = dict.fromkeys(keys, 0.0)
    present = set()
    tov = 0.0
    tov_seen = False
    for stats in _player_lines(box, team_id):
        bb = stats.get("basketball") or {}
        for k in keys:
            v = _num(bb.get(k))
            if v is not None:
                sums[k] += v
                present.add(k)
        v = _num(bb.get("turnovers"))
        if v is not None:
            tov += v
            tov_seen = True
    if len(present) < len(keys) or not tov_seen:
        return None
    return {"fgm": sums["field_goals_made"],
            "fga": sums["field_goals_att"],
            "fta": sums["free_throws_att"], "tov": tov,
            "oreb": sums["offensive_rebounds"],
            "dreb": sums["defensive_rebounds"],
            "tpm": sums["three_points_made"], "pts": pts}


def _fb_flat_from_players(box, team_id):
    """One team's football totals derivable from its player
    lines: total yards (passing + rushing, the feed's own
    lines — sack yardage rides wherever the feed puts it,
    exactly as the official box score books it) and
    turnovers (fumbles lost + interceptions thrown). Third
    downs, red zone and plays are situational, not player
    sums, so they stay absent and the label layer omits
    them — the honest-thin rule the NCAAF note in STAGE.md
    already states for this source."""
    yards = 0.0
    seen_yards = False
    to = 0.0
    seen_to = False
    for stats in _player_lines(box, team_id):
        pas = stats.get("passing") or {}
        rus = stats.get("rushing") or {}
        fum = stats.get("fumbles") or {}
        py = _num(pas.get("net_yards"))
        if py is None:
            py = _num(pas.get("yards"))
        ry = _num(rus.get("yards"))
        for v in (py, ry):
            if v is not None:
                yards += v
                seen_yards = True
        parts = [_num(fum.get("lost")),
                 _num(pas.get("interceptions"))]
        if any(p is not None for p in parts):
            to += sum(p or 0.0 for p in parts)
            seen_to = True
    flat = {}
    if seen_yards:
        flat["total_yards"] = yards
    if seen_to:
        flat["turnovers"] = to
    return flat


def _team_points(box, sp_game, team_id, is_home):
    """A team's points for the ratings derivation: the game's
    printed score first, else the sum of its players' points
    (Dec 23, 2026), else the sum of its period scores in the
    box score (also shipped empty in the vendor's samples —
    kept last, for the day it fills)."""
    score = sp_game.get("home_score" if is_home else "away_score")
    if isinstance(score, int):
        return float(score)
    total = 0
    seen = False
    for stats in _player_lines(box, team_id):
        pts = _num((stats.get("basketball") or {}).get("points"))
        if pts is not None:
            total += pts
            seen = True
    if seen:
        return float(total)
    total = 0
    for ps in box.get("period_scores") or []:
        if isinstance(ps, dict) and ps.get("team_id") == team_id:
            pts = _num(ps.get("points"))
            if pts is not None:
                total += pts
                seen = True
    return float(total) if seen else None


def _fetch_team_stats_inner(sport, game, minutes=None):
    """The glance-grid payload for one game from Statpad —
    {"away": {label: value}, "home": {...}} in the exact
    shape (and formats) the API-Sports mappers return — or
    None: no key, no matching game, an unusable box score,
    any failure. `sport` is the provider's ("football" /
    "basketball"); the league comes from the game itself.
    `minutes` is the football pace input the API-Sports path
    computes the same way (elapsed minutes live, 60 final).
    """
    if not enabled():
        _note_miss("no-key")
        _note_budget_block("fetch_team_stats")
        return None
    league = str(game.get("league") or "").lower()
    if league not in ("nfl", "ncaaf", "nba", "ncaab"):
        _note_miss("league-unsupported")
        return None
    found = _find_game(league, game)
    if not found:
        return None  # _find_game recorded the reason
    sp_game, swapped = found
    is_final = game.get("status") == "final"
    box = _boxscore(league, sp_game["id"], is_final)
    if not box:
        _note_miss("boxscore-unreachable")
        return None
    by_team = {}
    for entry in box.get("teams") or []:
        if isinstance(entry, dict) and entry.get("team_id"):
            by_team[entry["team_id"]] = entry.get("stats") or {}
    home_id = sp_game.get("home_team_id")
    away_id = sp_game.get("away_team_id")
    if not home_id or not away_id:
        _note_miss("box-has-no-team-stats")
        return None
    # OUR home side is Statpad's home side unless the match
    # came in swapped; the payload is keyed by OUR sides.
    our_home_id, our_away_id = (away_id, home_id) if swapped \
        else (home_id, away_id)
    if sport == "football":
        # The official totals list first; the player-line
        # sums when it does not describe the team (Dec 23,
        # 2026 — today the list ships empty; see header).
        def flat_for(team_id):
            flat = _fb_flat(by_team.get(team_id))
            return flat or _fb_flat_from_players(box, team_id)
        away = apisports.af_team_labels(
            flat_for(our_away_id), minutes)
        home = apisports.af_team_labels(
            flat_for(our_home_id), minutes)
        common = [k for k in away if k in home]
        if not common:
            _note_miss("box-has-no-team-stats")
            return None
        return {"away": {k: away[k] for k in common},
                "home": {k: home[k] for k in common}}
    if sport == "basketball":
        home_pts = _team_points(box, sp_game, our_home_id,
                                is_home=not swapped)
        away_pts = _team_points(box, sp_game, our_away_id,
                                is_home=swapped)
        home_in = _bb_inputs(by_team.get(our_home_id), home_pts)
        if home_in is None:
            home_in = _bb_inputs_from_players(
                box, our_home_id, home_pts)
        away_in = _bb_inputs(by_team.get(our_away_id), away_pts)
        if away_in is None:
            away_in = _bb_inputs_from_players(
                box, our_away_id, away_pts)
        payload = apisports.bb_labels_pair(home_in, away_in)
        if payload is None:
            _note_miss("box-has-no-team-stats")
        return payload
    _note_miss("unsupported-sport")
    return None


def fetch_team_stats(sport, game, minutes=None):
    """The glance-grid payload for one game from Statpad, or
    None (see _fetch_team_stats_inner for the contract).

    DEC 23, 2026 — ROUND 3 (no silent path survives). The
    inner function's every deliberate exit already records
    its miss reason — but an EXCEPTION on the post-match
    path (a shape surprise in the real box body: the sums,
    the points walk, the label derivation) escaped the
    module entirely, and the caller's bounded collect read
    the dead future as "landed nothing": the attempt left
    a recorded MATCH, no recorded MISS, and no landing —
    indistinguishable from a slow fetch, invisible for
    hours. This wrapper is the net: any exception on the
    way through is recorded as a miss naming its class
    ("exception:<ClassName>") and answered None, exactly
    the module's failure doctrine — never raise into a
    caller, and now never vanish either. The RESERVE
    GUARD (Dec 25, 2026) adds its context here: the whole
    fetch runs under the "fallback-empty" reason, so every
    request it makes is authorized and ledgered as what
    it is — the fallback answering an API-Sports empty."""
    with _call_context("fallback-empty"):
        try:
            return _fetch_team_stats_inner(sport, game, minutes)
        except Exception as exc:
            _note_miss("exception:" + exc.__class__.__name__)
            return None


# -- player history (Dec 24, 2026 — the props fallback) ------------
#
# Why this section exists: the props board's pregame build takes
# each lined player's recent-game history from API-Sports (team
# form logs + per-player history). On Dec 24, 2026 the
# API-Sports american-football client hit its daily warm-request
# ceiling (7000/7000) hours before the day's only NFL game, every
# build yielded zero players, and the board stood empty all day
# while PropLine's lines sat cached and Statpad — already the
# game-stats co-source — held the same players' real game logs.
# This section is Statpad's half of the pickup: per-player logs
# for both teams of an upcoming game, assembled from the teams'
# recent finals on this feed (games list -> box scores -> game
# rosters for the names), in the SAME slot shape provider.py's
# _af_team_form / _bb_team_form return, so the props build can
# consume either source without knowing which one answered.
#
# IDENTITY DOCTRINE: a Statpad box score names nobody — its
# player lines carry only a player_id. Names come from the
# game's roster (GET /v1/{league}/games/{id}/roster), the join
# Statpad's own docs prescribe ("Build a scoreboard joins the
# lines to player names"). A line whose player no roster names
# is dropped, never guessed: a wrong name on a prop card is
# worse than a missing one, the same law as everywhere else
# here. Stats convert to the board's vocabulary at this seam
# (football via apisports.af_player_statline — Statpad's group
# spellings are the ones that function already accepts;
# basketball via _bb_log_statline below), so the provider's
# build sees exactly the labels it sees from API-Sports.
#
# BUDGET: one window list call per team (cached per team-day),
# one box score per recent final (cached, finals TTL), and
# roster calls newest-first only until every seen player is
# named — in practice one or two per team. The client paces
# every call at the tier's rate, as always.
#
# DEC 24, 2026 — ROUND 2 (the 31-day wall). Round 1's crawl
# asked the games list for ONE range 200 days wide. Statpad's
# own docs ("Lists, pagination and dates") cap a from/to
# range at 31 days apart; the oversized ask drew the refusal
# _get maps to None, the crawl answered {} for both teams,
# and production built ZERO players for game 21737 while the
# fixture suite — whose stub ignored the range entirely —
# built five. The hunt now walks newest-first in 30-day
# windows (under the cap with margin), at the list's maximum
# page size, until the team's recent finals are gathered or
# the windows run out. And because the zero was silent for a
# full day, every fetch_player_logs call now leaves ONE
# throttled PROPS LOGS line naming what each side's crawl
# saw (listed / finals / boxes / entries / named / slots)
# and, on an empty answer, the gate that zeroed it. A zero
# must never be silent again.

_ROSTER_TTL_S = 3600.0      # a final's roster cannot change
_HIST_WINDOW_DAYS = 30       # one from/to window, under the
                            # vendor's 31-day range cap
_HIST_WINDOWS = 4           # newest-first walk depth (120
                            # days: any in-season team's last
                            # 10 finals, and Statpad's whole
                            # archive — it begins Nov 2026)
_HIST_LIST_LIMIT = 500      # the games list's maximum page:
                            # a 30-day NCAAF window holds
                            # hundreds of games, and every
                            # page costs a request
_ROSTER_PAGES = 3           # roster pages followed (a game's
                            # roster can run past one
                            # 100-entry page)
_ROSTER_RESCUE_MAX = 24     # per-player name lookups when a
                            # game's roster names NOBODY
_FINAL_STATUSES = {"complete", "final", "finished", "closed", "ft"}

_logs_gate_at = {}


def _log_logs_gate(key, line):
    """One PROPS LOGS line per (game, outcome), throttled
    1800s like the provider's build log: the crawl's own
    account of itself, printed next to the PROPS BUILD line
    it feeds, so the two together name every gate a zero
    could hide behind."""
    now = time.time()
    if now - _logs_gate_at.get(key, 0.0) < 1800.0:
        return
    _logs_gate_at[key] = now
    print(line, flush=True)


def _player_name(player):
    """A display name from a Statpad player object: a ready
    "name", else "full_name", else first + last. None when
    the object carries none of them — the caller drops the
    player (see the identity doctrine above). ("full_name"
    is the field the vendor's recorded player objects and
    its own sample code actually use — round 2, Dec 24,
    2026: a name source that reads only some of the fields
    the vendor prints is a silent-drop machine.)"""
    if not isinstance(player, dict):
        return None
    for field in ("name", "full_name"):
        name = player.get(field)
        if isinstance(name, str) and name.strip():
            return name.strip()
    parts = [player.get("first_name"), player.get("last_name")]
    parts = [str(p).strip() for p in parts
             if isinstance(p, str) and p.strip()]
    return " ".join(parts) or None


def _player_lookup(league, pid):
    """One player's name from GET /v1/{league}/players/{id}
    — the RESCUE path, used only when a game's roster named
    nobody at all (the roster join's total-failure case).
    The answer may be the player object itself or wrapped;
    both read. None on any failure. Callers bound how many
    of these they make (see _ROSTER_RESCUE_MAX): this is a
    ladder for a broken roster, not a naming strategy."""
    payload = _get(f"/v1/{league}/players/{pid}")
    if not isinstance(payload, dict):
        return None
    obj = payload.get("player")
    if not isinstance(obj, dict):
        obj = payload
    return _player_name(obj)


def _roster_merge(payload, out):
    """Merge ONE roster page into `out` ({player_id:
    {"name", "team_id"}}). Parses defensively, the way this
    module parses everything: the documented list shape
    (entries in `data`, the players they refer to in
    `players` — each page's `players` covers only that
    page's entries, per the vendor's pagination docs) and
    the flat shape (the entries ARE the players) both read.
    An entry's own id is trusted as a player id only when
    the entry itself names a player."""
    if not isinstance(payload, dict):
        return
    players = {}
    for p in payload.get("players") or []:
        if isinstance(p, dict) and p.get("id"):
            nm = _player_name(p)
            if nm:
                players[p["id"]] = nm
    rows = payload.get("data")
    if not isinstance(rows, list):
        rows = payload.get("roster")
    if not isinstance(rows, list):
        rows = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        nested = row.get("player")
        pid = row.get("player_id")
        if pid is None and isinstance(nested, dict):
            pid = nested.get("id")
        if pid is None and _player_name(row):
            pid = row.get("id")  # the entry IS the player
        if pid is None:
            continue
        nm = _player_name(nested) or players.get(pid) \
            or _player_name(row)
        if not nm:
            continue
        out[pid] = {"name": nm, "team_id": row.get("team_id")}
    for pid, nm in players.items():
        out.setdefault(pid, {"name": nm, "team_id": None})


def _roster(league, game_id):
    """One game's roster as {player_id: {"name", "team_id"}},
    cached per game (long TTL — a played game's roster is
    history). The roster is a LIST endpoint and pages like
    one (Dec 24, 2026, round 2): a game's roster runs past
    one 100-entry page whenever both teams dress deep —
    college football routinely — and a player whose entry
    sits on page two is a player the join drops. Up to
    _ROSTER_PAGES pages are followed. Any failure answers
    {} — no names, no logs."""
    now = time.monotonic()
    hit = _roster_cache.get((league, game_id))
    if hit is not None and now - hit[0] < _ROSTER_TTL_S:
        return hit[1]
    out = {}
    params = None
    for _ in range(_ROSTER_PAGES):
        payload = _get(f"/v1/{league}/games/{game_id}/roster",
                       params)
        if not isinstance(payload, dict):
            break
        _roster_merge(payload, out)
        cursor = _cursor_of(payload)
        if not cursor:
            break
        params = {"cursor": cursor}
    _roster_cache[(league, game_id)] = (now, out)
    return out


def _bb_log_statline(stats):
    """One Statpad basketball line -> the board's basketball
    vocabulary {Pts, Reb, Ast, 3PT} — the same labels
    apisports.bb_player_statline produces from the API-Sports
    shape. Rebounds prefer the feed's total; the offensive +
    defensive split sums to it when no total is printed."""
    bb = (stats or {}).get("basketball") or {}
    out = {}
    pts = _num(bb.get("points"))
    if pts is not None:
        out["Pts"] = pts
    reb = _num(bb.get("rebounds"))
    if reb is None:
        parts = [_num(bb.get("offensive_rebounds")),
                 _num(bb.get("defensive_rebounds"))]
        if all(p is not None for p in parts):
            reb = parts[0] + parts[1]
    if reb is not None:
        out["Reb"] = reb
    ast = _num(bb.get("assists"))
    if ast is not None:
        out["Ast"] = ast
    tp = _num(bb.get("three_points_made"))
    if tp is not None:
        out["3PT"] = tp
    return out


def _af_with_td(statline):
    """provider._with_td's twin (kept here so this module does
    not import its caller): a combined "TD" added when the
    line carries at least one TD component."""
    tds = [statline[k] for k in ("Pass TD", "Rush TD", "Rec TD")
           if k in statline]
    if not tds:
        return statline
    out = dict(statline)
    out["TD"] = sum(tds)
    return out


def _log_date(ts):
    """'Dec 6'-style Denver date for a log entry, or ""."""
    try:
        return datetime.fromtimestamp(ts, _DENVER) \
            .strftime("%b %-d")
    except (ValueError, OverflowError, OSError):
        return ""


def _team_player_logs(league, sport, team_id, before_ts,
                      max_games):
    """One team's player logs from its recent finals on this
    feed: ({player_id: slot}, info). The slots are in
    _af_team_form's shape — {"pid", "name", "entries",
    "entry0", "line0"}, entries newest first, each {"date",
    "opp", "stats"} with stats already in the board's
    vocabulary. Only finals scheduled strictly before
    `before_ts` count: the upcoming game's own box (it has
    none yet) and any later game are not history. Players
    no roster names are dropped (identity doctrine).

    `info` counts what the crawl saw — {"listed", "finals",
    "boxes", "entries", "named"} — so the caller can name
    the gate when the logs come back empty (round 2: the
    gates are list-unreachable / no-finals / boxscore-empty
    / roster-join-dropped-all, told apart by which counter
    stopped moving).

    The finals hunt walks newest-first in _HIST_WINDOW_DAYS
    windows: the games list refuses a from/to range wider
    than 31 days (the vendor's own cap — round 1 asked for
    200 and got silence), so no single ask may span more,
    and the walk stops as soon as max_games finals are in
    hand or the windows run out."""
    info = {"listed": 0, "finals": 0, "boxes": 0,
            "entries": 0, "named": 0}
    if not before_ts:
        return {}, info
    finals = []
    seen_ids = set()
    for w in range(_HIST_WINDOWS):
        to_ts = before_ts - w * _HIST_WINDOW_DAYS * 86400
        frm = datetime.utcfromtimestamp(
            to_ts - _HIST_WINDOW_DAYS * 86400) \
            .strftime("%Y-%m-%dT%H:%M:%SZ")
        to = datetime.utcfromtimestamp(to_ts) \
            .strftime("%Y-%m-%dT%H:%M:%SZ")
        listed = _games_list(
            league,
            {"from": frm, "to": to, "limit": _HIST_LIST_LIMIT},
            f"hist:{int(to_ts // 86400)}")
        if not listed:
            continue  # a refused window is a gap, not a wall:
                      # older windows may still answer
        games, _teams = listed
        for sp in games:
            if not isinstance(sp, dict) or not sp.get("id"):
                continue
            info["listed"] += 1
            if sp["id"] in seen_ids:
                continue
            if team_id not in (sp.get("home_team_id"),
                               sp.get("away_team_id")):
                continue
            if str(sp.get("status") or "").lower() \
                    not in _FINAL_STATUSES:
                continue
            raw = sp.get("scheduled_at")
            try:
                ts = datetime.fromisoformat(
                    str(raw).replace("Z", "+00:00")).timestamp()
            except (TypeError, ValueError):
                continue
            if ts >= before_ts:
                continue
            seen_ids.add(sp["id"])
            finals.append((ts, sp))
        if len(finals) >= max_games:
            break
    finals.sort(key=lambda t: t[0], reverse=True)
    finals = finals[:max_games]
    info["finals"] = len(finals)
    if not finals:
        return {}, info
    # Boxes first — they decide who needs naming — then
    # rosters newest-first until every seen player is named
    # (usually the newest game's roster covers the team).
    raw_logs = {}   # pid -> [(ts, sp_game, stats)] newest first
    for ts, sp in finals:
        box = _boxscore(league, sp["id"], True)
        if not box:
            continue
        info["boxes"] += 1
        for entry in box.get("players") or []:
            if not isinstance(entry, dict) \
                    or entry.get("team_id") != team_id:
                continue
            pid = entry.get("player_id")
            stats = entry.get("stats") or {}
            if not pid or not stats:
                continue
            raw_logs.setdefault(pid, []).append((ts, sp, stats))
    info["entries"] = sum(len(rows) for rows in raw_logs.values())
    if not raw_logs:
        return {}, info
    names = {}
    for _ts, sp in finals:
        if all(pid in names for pid in raw_logs):
            break
        for pid, rinfo in _roster(league, sp["id"]).items():
            if rinfo.get("team_id") in (None, team_id):
                names.setdefault(pid, rinfo["name"])
    if not names:
        # The rosters named NOBODY — the join's total-failure
        # case. Rescue: ask for the players one by one (the
        # documented per-player read), newest box first,
        # hard-capped. A roster endpoint having a bad day
        # must not zero a board the box scores can fill.
        for pid in list(raw_logs)[:_ROSTER_RESCUE_MAX]:
            nm = _player_lookup(league, pid)
            if nm:
                names[pid] = nm
    info["named"] = sum(1 for pid in raw_logs if pid in names)
    logs = {}
    for pid, rows in raw_logs.items():
        name = names.get(pid)
        if not name:
            continue  # unnamed: can never join a book line
        entries = []
        entry0 = line0 = None
        for ts, sp, stats in rows:
            if sport == "football":
                flat = {"player": {"id": pid, "name": name}}
                for grp in ("passing", "rushing", "receiving",
                            "fumbles"):
                    if isinstance(stats.get(grp), dict):
                        flat[grp] = stats[grp]
                st = apisports.af_player_statline(flat)
                if not st:
                    continue
                st = _af_with_td(st)
                if entry0 is None:
                    entry0, line0 = flat, st
            else:
                st = _bb_log_statline(stats)
                if not st:
                    continue
                if entry0 is None:
                    entry0 = {"player": {"id": pid, "name": name}}
                    line0 = st
            side = "home" if sp.get("home_team_id") == team_id \
                else "away"
            opp = _game_side_idents(
                sp, "away" if side == "home" else "home")
            opp_name = " ".join(
                p for p in opp[:2] if p) or ""
            entries.append({
                "date": _log_date(ts),
                "opp": (f"vs {opp_name}" if side == "home"
                        else f"@ {opp_name}"),
                "stats": st})
        if entries:
            logs[pid] = {"pid": pid, "name": name,
                         "entries": entries, "entry0": entry0,
                         "line0": line0}
    return logs, info


def _side_gate(info):
    """The gate that zeroed one side's crawl, read off its
    counters: the first stage that saw nothing. None when
    the crawl produced slots (or produced entries and names
    but no usable line — a thinner answer than a gate)."""
    if info["listed"] == 0:
        return "list-unreachable"
    if info["finals"] == 0:
        return "no-finals"
    if info["entries"] == 0:
        return "boxscore-empty"
    if info["named"] == 0:
        return "roster-join-dropped-all"
    return "no-usable-lines"


def _fetch_player_logs_inner(sport, game, max_games=10):
    """Both teams' player logs for OUR game, from Statpad —
    {"away": logs, "home": logs} keyed by OUR sides (a swapped
    match is un-swapped here, exactly as fetch_team_stats
    un-swaps its payload), each logs in the slot shape
    described at _team_player_logs. None when the feed cannot
    describe the game at all: no key, unsupported league, no
    matching game, or neither team has a nameable history.
    One side may legitimately come back {} (a team Statpad
    has no finals for); the other side's logs still stand.
    The props build treats this exactly like the API-Sports
    form crawl: candidates and history from the same logs,
    and a player with too little history is left off — the
    honesty rules do not bend for the fallback source.

    Every call leaves one throttled PROPS LOGS line (round
    2): per side, what the crawl saw — listed / finals /
    boxes / entries / named / slots — and, when the answer
    is None, the gate that zeroed it (game-not-found with
    _find_game's own reason, list-unreachable, no-finals,
    boxscore-empty, roster-join-dropped-all)."""
    gid = game.get("id")
    who = (f"game {gid} ({game.get('league')} "
           f"{game.get('away')} @ {game.get('home')})")

    def gate_line(gate):
        _log_logs_gate((gid, gate),
                       f"[aobe-stats] PROPS LOGS {who} via "
                       f"statpad: -> None gate={gate}")

    if not enabled():
        _note_miss("no-key")
        _note_budget_block("fetch_player_logs")
        gate_line("no-key")
        return None
    league = str(game.get("league") or "").lower()
    if league not in ("nfl", "ncaaf", "nba", "ncaab"):
        _note_miss("league-unsupported")
        gate_line("league-unsupported")
        return None
    found = _find_game(league, game)
    if not found:
        # _find_game recorded the reason in last_miss()
        gate_line(f"game-not-found:{last_miss()['reason']}")
        return None
    sp_game, swapped = found
    home_id = sp_game.get("home_team_id")
    away_id = sp_game.get("away_team_id")
    if not home_id or not away_id:
        _note_miss("box-has-no-team-stats")
        gate_line("game-has-no-team-ids")
        return None
    our_home_id, our_away_id = (away_id, home_id) if swapped \
        else (home_id, away_id)
    start_ts = game.get("start_ts") or 0
    away_logs, away_info = _team_player_logs(
        league, sport, our_away_id, start_ts, max_games)
    home_logs, home_info = _team_player_logs(
        league, sport, our_home_id, start_ts, max_games)
    out = {"away": away_logs, "home": home_logs}

    def side_text(info, logs):
        return (f"listed={info['listed']} "
                f"finals={info['finals']} "
                f"boxes={info['boxes']} "
                f"entries={info['entries']} "
                f"named={info['named']} slots={len(logs)}")

    if not out["away"] and not out["home"]:
        _note_miss("logs-no-history")
        _log_logs_gate(
            (gid, "empty"),
            f"[aobe-stats] PROPS LOGS {who} via statpad: "
            f"away[{side_text(away_info, away_logs)}] "
            f"home[{side_text(home_info, home_logs)}] "
            f"-> None gates: away={_side_gate(away_info)} "
            f"home={_side_gate(home_info)}")
        return None
    _log_logs_gate(
        (gid, "ok"),
        f"[aobe-stats] PROPS LOGS {who} via statpad: "
        f"away[{side_text(away_info, away_logs)}] "
        f"home[{side_text(home_info, home_logs)}] -> ok")
    return out


def fetch_player_logs(sport, game, max_games=10):
    """The public door (the contract is documented at
    _fetch_player_logs_inner). The RESERVE GUARD
    (Dec 25, 2026) wraps it here: the whole crawl runs
    under the "props-due" reason — every request it makes
    is authorized and ledgered as props spend — and under
    the per-crawl cap PROPS_CRAWL_CALL_CAP, so one build
    for one game can never eat the reserve by pagination.
    The providers engage this door only for a game that is
    due in the current props window (upcoming, with real
    odds lines cached) whose API-Sports build produced
    nobody — the guard's cap is the second lock on the
    same door, not a new engagement rule."""
    with _call_context("props-due", crawl_cap=PROPS_CRAWL_CALL_CAP):
        return _fetch_player_logs_inner(sport, game, max_games)
