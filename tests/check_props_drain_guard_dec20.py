#!/usr/bin/env python3
"""
AOBE Stats — Dec 20, 2026 /props outage fix check.

The board stood empty 95+ minutes (12:28 PM onward) while the
home board and Hawk's Edge stayed healthy. Two mechanisms are
pinned here:

1. THE DRAIN GUARD (provider._register_players): /props reads
   only the in-memory player caches, and every rebuild used to
   overwrite a game's cache entry unconditionally — so when the
   prop-line supply failed, prop-less rebuilds erased the last
   prop-carrying builds one TTL at a time and the board drained
   to bare. Now a prop-less (or empty) build never replaces a
   build that carries real prop lines; the kept entry keeps its
   old stamp so rebuilds keep being attempted and the board
   heals when lines flow again.

2. THE VENDOR BUDGET (oddsapi): the monthly 450-credit hard cap
   is The Odds API free plan's meter. A daily-metered vendor
   (the PropLine bridge: 1,000 requests/day) must spend from a
   DAILY counter instead — the December monthly counter, spent
   against the Odds API before the bridge existed, otherwise
   refuses every bridged call for the rest of the month. With
   the bridge active: refresh succeeds, the monthly counter is
   untouched, the daily counter counts the events call and the
   event-odds call, and a spent day refuses.

   Dec 22, 2026: this section now drives the LIVE module's
   bridge API (PROPLINE_API_KEY env + propline_requests_used +
   PROPLINE_DAILY_REQUEST_CAP). The Dec 20 section flipped the
   module's BASE global and read a requests_used_today counter
   that only ever existed in the pre-bridge local build — the
   shipped module selects the bridge by key, so the check does
   the same. The drain-guard section above is unchanged.

Run: python3 tests/check_props_drain_guard_dec20.py
"""

import io
import json
import os
import sys
import tempfile
import urllib.request
from datetime import datetime

_TMP = tempfile.mkdtemp(prefix="aobe-propsfix-")
os.environ.pop("TURSO_DATABASE_URL", None)
os.environ.pop("TURSO_AUTH_TOKEN", None)
os.environ["AOBE_GUARD_STATE_DB"] = os.path.join(_TMP, "guard.db")
os.environ.pop("AOBE_ALLOW_MOCK", None)
os.environ["THE_ODDS_API_KEY"] = "test-key"

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import oddsapi  # noqa: E402
import provider  # noqa: E402

FAILURES = []


def check(name, cond):
    print(("PASS " if cond else "FAIL ") + name)
    if not cond:
        FAILURES.append(name)


def _player(slug, with_prop):
    return {"slug": slug, "name": slug.replace("-", " ").title(),
            "team": "Los Angeles Lakers", "team_abbr": "LAL",
            "league": "NBA", "sport": "basketball", "game_id": 101,
            "matchup": "Denver @ Los Angeles",
            "props": ([{"market": "Points", "stat": "Pts",
                        "line": 24.5, "l10_avg": 25.1, "hits": 7,
                        "of": 10}] if with_prop else [])}


# --- 1. The drain guard -----------------------------------------------------
bp = provider.BasketballProvider([], api_key="<redacted>")
good = [_player("a-player", True)]
bare = [_player("a-player", False)]

bp._register_players(101, good)
check("guard: prop-carrying build registers",
      bp._player_cache[101][1] == good)
stamp = bp._player_cache[101][0]
bp._register_players(101, bare)
check("guard: prop-less rebuild does NOT erase the good build",
      bp._player_cache[101][1] == good)
check("guard: kept entry keeps its old stamp (rebuilds continue)",
      bp._player_cache[101][0] == stamp)
bp._register_players(101, [])
check("guard: empty rebuild does NOT erase the good build",
      bp._player_cache[101][1] == good)
bp._register_players(102, bare)
check("guard: prop-less build still registers when nothing better",
      bp._player_cache[102][1] == bare)
better = [_player("a-player", True), _player("b-player", True)]
bp._register_players(102, better)
check("guard: a prop-carrying build replaces a prop-less one",
      bp._player_cache[102][1] == better)
check("guard: board reads the kept builds' props",
      len(bp.props_board(40)) >= 1)

# --- 2. The vendor budget ---------------------------------------------------


def _load(name):
    with open(os.path.join(os.path.dirname(__file__), name)) as fh:
        return json.load(fh)


NBA_EVENTS = _load("fixture_oddsapi_events_nba.json")
NBA_EVENT = _load("fixture_oddsapi_nba_event.json")
CALLS = []


class FakeResp:
    def __init__(self, data, headers=None):
        self._buf = io.BytesIO(json.dumps(data).encode())
        self.headers = headers or {}

    def read(self):
        return self._buf.read()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def fake_urlopen(req, timeout=None):
    url = req.full_url
    CALLS.append(url)
    if "/events?" in url and "basketball_nba" in url:
        return FakeResp(NBA_EVENTS)
    if "/odds?" in url and "basketball_nba" in url:
        return FakeResp(NBA_EVENT)
    raise AssertionError("unexpected URL: " + url)


urllib.request.urlopen = fake_urlopen


def ts(text):
    return datetime.fromisoformat(
        text.replace("Z", "+00:00")).timestamp()


LAL = {"id": 9001, "league": "NBA", "home": "Los Angeles Lakers",
       "away": "Denver Nuggets", "start_ts": ts("2026-12-17T03:00:00Z"),
       "status": "upcoming"}
T0 = LAL["start_ts"] - 3 * 3600

oddsapi._reset_memory()
check("vendor: bridge inactive without a PropLine key",
      not oddsapi.propline_active())
check("vendor: default base is the Odds API",
      oddsapi._base() == oddsapi.BASE)
os.environ["PROPLINE_API_KEY"] = "test-pl-key"
try:
    check("vendor: PropLine key activates the bridge",
          oddsapi.propline_active())
    check("vendor: bridge base is PropLine",
          oddsapi._base() == oddsapi.PROPLINE_BASE)
    check("daily: refresh succeeds over the bridge",
          oddsapi.maybe_refresh(LAL, now=T0) is True)
    check("daily: lines landed in the cache",
          bool(oddsapi.cached_props(9001)[0]))
    check("daily: monthly credit counter untouched",
          oddsapi.credits_used(now=T0) == 0)
    check("daily: counter counted events + event-odds calls",
          oddsapi.propline_requests_used(now=T0) == 2)
    spent = oddsapi.propline_requests_used(now=T0)
    oddsapi.PROPLINE_DAILY_REQUEST_CAP = spent
    LAL2 = dict(LAL, id=9002)
    calls_before = len([u for u in CALLS if "/odds?" in u])
    check("daily: a spent day refuses the next refresh",
          oddsapi.maybe_refresh(LAL2, now=T0) is False)
    check("daily: the refusal made no event-odds call",
          len([u for u in CALLS if "/odds?" in u]) == calls_before)
finally:
    os.environ.pop("PROPLINE_API_KEY", None)
    oddsapi.PROPLINE_DAILY_REQUEST_CAP = 1000

print()
if FAILURES:
    print(f"{len(FAILURES)} FAILURE(S): " + "; ".join(FAILURES))
    sys.exit(1)
print("ALL CHECKS PASSED")
