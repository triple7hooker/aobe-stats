#!/usr/bin/env python3
"""
AOBE Stats — Dec 22, 2026 props supply permanent-fix check.

Twice (Dec 20, Dec 22) /props stood empty for hours in a fresh
process while the PropLine vendor was healthy: every seam in
the supply layer failed QUIETLY — the durable store swallowed
its exceptions, the counter loads latched onto failed or
corrupt reads for the life of the process, a malformed durable
props row raised a ValueError the warmer swallowed, and no
refusal logged anything. This suite pins the permanent fix:

1. STORE FAILURE FAILS LOUD + OPEN: a guard store whose
   connect raises ValueError (the libsql failure shape) still
   lets maybe_refresh fetch, leaves a PROPS SUPPLY SILENT RISK
   line naming the exception, and latches a cooldown so the
   broken store is not hammered on every call.
2. CORRUPT COUNTER RESETS: a daily counter row that is
   unparseable, or inflated past the cap our own spends can
   never cross, no longer reads as a spent day — it resets
   loudly to a conservative in-memory count under a halved
   cap and the refresh goes through.
3. MALFORMED ROW CANNOT KILL A GAME: a durable props row
   whose fetched_at is ISO text used to raise out of
   maybe_refresh (swallowed by the warmer, game dead for the
   life of the process). It is now treated as never fetched,
   logged, and the refresh proceeds.
4. RESTART SAFETY: after a simulated restart (the module's
   own _reset_memory — exactly what a host restart does), the
   durable counter, the cached lines and the cadence all
   survive, and the supply resumes fetching on its normal
   cadence with no human help.
5. FORCE: maybe_refresh(force=True) — the watchdog's lever —
   retries immediately past the cadence / attempt throttles,
   while a plain call stays throttled.
6. WATCHDOG (app.py): the props snapshot window is 7200s;
   with the served board empty past that window while prop
   games are due, the watchdog forces a refresh (force=True)
   and throttles itself; a non-empty board resets it.

Run: python3 tests/check_props_supply_silent_dec22.py
"""

import contextlib
import io
import json
import os
import sys
import tempfile
import urllib.request
from datetime import datetime

_TMP = tempfile.mkdtemp(prefix="aobe-supplyfix-")
os.environ.pop("TURSO_DATABASE_URL", None)
os.environ.pop("TURSO_AUTH_TOKEN", None)
os.environ.pop("AOBE_ALLOW_MOCK", None)
os.environ.pop("API_SPORTS_KEY", None)
os.environ.pop("THE_ODDS_API_KEY", None)
os.environ["PROPLINE_API_KEY"] = "test-pl-key"
# A real sqlite guard store for the restart section; the
# failure sections stub the connect function directly.
os.environ["AOBE_GUARD_STATE_DB"] = os.path.join(_TMP, "guard.db")

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import apisports  # noqa: E402
import oddsapi  # noqa: E402

FAILURES = []


def check(name, cond):
    print(("PASS " if cond else "FAIL ") + name)
    if not cond:
        FAILURES.append(name)


def _load(name):
    with open(os.path.join(os.path.dirname(__file__), name)) as fh:
        return json.load(fh)


NBA_EVENTS = _load("fixture_oddsapi_events_nba.json")
NBA_EVENT = _load("fixture_oddsapi_nba_event.json")
CALLS = []


class FakeResp:
    def __init__(self, data):
        self._buf = io.BytesIO(json.dumps(data).encode())
        self.headers = {}

    def read(self):
        return self._buf.read()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def fake_urlopen(req, timeout=None):
    url = req.full_url
    CALLS.append(url)
    if "/events?" in url:
        return FakeResp(NBA_EVENTS)
    if "/odds?" in url:
        return FakeResp(NBA_EVENT)
    raise AssertionError("unexpected URL: " + url)


urllib.request.urlopen = fake_urlopen


def ts(text):
    return datetime.fromisoformat(
        text.replace("Z", "+00:00")).timestamp()


GAME = {"id": 9001, "league": "NBA", "home": "Los Angeles Lakers",
        "away": "Denver Nuggets",
        "start_ts": ts("2026-12-17T03:00:00Z"),
        "status": "upcoming"}
T0 = GAME["start_ts"] - 3 * 3600
DAY = oddsapi._day_key(T0)

_real_configured = apisports._guard_store_configured
_real_connect = apisports._guard_connect


class FakeCursor:
    def __init__(self, row=None):
        self._row = row

    def fetchone(self):
        return self._row


class FakeConn:
    def __init__(self, rows=None):
        self.rows = rows or {}

    def execute(self, sql, params=()):
        if sql.strip().upper().startswith("SELECT"):
            payload = self.rows.get((params[0], params[1]))
            return FakeCursor((payload,) if payload is not None
                              else None)
        return FakeCursor()

    def commit(self):
        pass

    def close(self):
        pass


def capture(fn):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        out = fn()
    return out, buf.getvalue()


# --- 1. Store failure: loud + open + cooldown -------------------------------
connect_attempts = {"n": 0}


def dead_connect():
    connect_attempts["n"] += 1
    raise ValueError("simulated libsql connect failure")


oddsapi._reset_memory()
apisports._guard_store_configured = lambda: True
apisports._guard_connect = dead_connect
result, log = capture(lambda: oddsapi.maybe_refresh(dict(GAME), now=T0))
check("store-dead: refresh still fetches (fails open)",
      result is True)
check("store-dead: failure is LOUD and names the exception",
      "PROPS SUPPLY SILENT RISK" in log and "ValueError" in log)
attempts_after_first = connect_attempts["n"]
check("store-dead: cooldown latched",
      oddsapi._store_down(T0 + 60) is True)
oddsapi._store_read("__propline__", "requests-" + DAY)
check("store-dead: cooldown keeps the broken store untouched",
      connect_attempts["n"] == attempts_after_first)
apisports._guard_store_configured = _real_configured
apisports._guard_connect = _real_connect

# --- 2. Corrupt daily counter resets -----------------------------------------
for label, raw in (("unparseable", "abc"), ("inflated", 999999)):
    oddsapi._reset_memory()
    apisports._guard_store_configured = lambda: True
    apisports._guard_connect = lambda rows={
        ("__propline__", "requests-" + DAY):
            json.dumps({"day": DAY, "requests": raw})}: FakeConn(rows)
    result, log = capture(
        lambda: oddsapi.maybe_refresh(dict(GAME), now=T0))
    check(f"counter-{label}: refresh goes through (no fake spent day)",
          result is True)
    check(f"counter-{label}: reset is LOUD",
          "corrupt" in log and "PROPS SUPPLY SILENT RISK" in log)
    check(f"counter-{label}: conservative halved cap latched",
          oddsapi._pl_mem["cap_override"] ==
          oddsapi.PROPLINE_DAILY_REQUEST_CAP // 2)
    check(f"counter-{label}: count restarted from zero",
          oddsapi.propline_requests_used(now=T0) == 2)
apisports._guard_store_configured = _real_configured
apisports._guard_connect = _real_connect

# --- 3. Malformed durable props row ------------------------------------------
oddsapi._reset_memory()
apisports._guard_store_configured = lambda: True
apisports._guard_connect = lambda: FakeConn(rows={
    ("oddsapi", "9001"): json.dumps(
        {"fetched_at": "2026-12-17T00:00:00Z",
         "lines": {}, "lines_at": T0 - 100})})
result, log = capture(lambda: oddsapi.maybe_refresh(dict(GAME), now=T0))
check("malformed-row: refresh does not raise and fetches",
      result is True)
check("malformed-row: the row is called out in the log",
      "malformed durable props row" in log)
apisports._guard_store_configured = _real_configured
apisports._guard_connect = _real_connect

# --- 4. Restart safety (real sqlite guard store) ------------------------------
oddsapi._reset_memory()
CALLS.clear()
check("restart: first-process refresh fetches",
      oddsapi.maybe_refresh(dict(GAME), now=T0) is True)
check("restart: two requests counted",
      oddsapi.propline_requests_used(now=T0) == 2)
odds_calls = len([u for u in CALLS if "/odds?" in u])
oddsapi._reset_memory()  # <- the host restart
check("restart: counter survives the restart",
      oddsapi.propline_requests_used(now=T0) == 2)
check("restart: cached lines survive the restart",
      bool(oddsapi.cached_props(9001)[0]))
check("restart: cadence survives (no re-buy inside the window)",
      oddsapi.maybe_refresh(dict(GAME), now=T0 + 1800) is False)
check("restart: the cadence refusal made no call",
      len([u for u in CALLS if "/odds?" in u]) == odds_calls)
check("restart: supply resumes on cadence, unaided",
      oddsapi.maybe_refresh(dict(GAME),
                            now=T0 + oddsapi.REFRESH_S + 1) is True)

# --- 5. Force past the throttles ----------------------------------------------
# A fresh game id: section 4's durable row for 9001 carries a
# fetched_at ahead of this section's clock by design.
GAME2 = dict(GAME, id=9002)
oddsapi._reset_memory()
CALLS.clear()
check("force: first call fetches",
      oddsapi.maybe_refresh(dict(GAME2), now=T0) is True)
check("force: plain re-call is cadence-throttled",
      oddsapi.maybe_refresh(dict(GAME2), now=T0 + 60) is False)
check("force: forced call fetches anyway",
      oddsapi.maybe_refresh(dict(GAME2), now=T0 + 60,
                            force=True) is True)

# --- 6. The app.py watchdog ----------------------------------------------------
import app  # noqa: E402

check("watchdog: props snapshot window is 7200s",
      app._BOARD_SNAP_MAX_AGE.get("props") == 7200.0)

forced = []
_real_maybe_refresh = oddsapi.maybe_refresh
_real_props_board = app.provider.props_board
_real_todays_games = app.provider.todays_games
_real_snap_load = app._board_snap_load
try:
    oddsapi.maybe_refresh = lambda game, now=None, force=False: \
        forced.append((game.get("id"), force)) or True
    due_game = dict(GAME, start_ts=ts("2026-12-17T03:00:00Z"))
    app.provider.props_board = lambda limit=40: []
    app.provider.todays_games = lambda: [due_game]
    app._board_snap_load = lambda kind: None
    app._props_watchdog.update({"empty_since": None, "force_at": 0.0})
    W0 = T0
    check("watchdog: first empty sighting only starts the clock",
          app._props_supply_watchdog(now=W0) is False)
    check("watchdog: inside the window it holds",
          app._props_supply_watchdog(now=W0 + 3600) is False)
    fired, log = capture(
        lambda: app._props_supply_watchdog(now=W0 + 7201))
    check("watchdog: past the window it forces a refresh",
          fired is True)
    check("watchdog: the forced call carries force=True",
          forced == [(9001, True)])
    check("watchdog: the force is LOUD",
          "PROPS SUPPLY SILENT" in log)
    check("watchdog: it throttles its own forcing",
          app._props_supply_watchdog(now=W0 + 7201 + 60) is False)
    app.provider.props_board = lambda limit=40: [{"slug": "x"}]
    check("watchdog: a live board resets the empty clock",
          app._props_supply_watchdog(now=W0 + 7300) is False
          and app._props_watchdog["empty_since"] is None)
finally:
    oddsapi.maybe_refresh = _real_maybe_refresh
    app.provider.props_board = _real_props_board
    app.provider.todays_games = _real_todays_games
    app._board_snap_load = _real_snap_load

print()
if FAILURES:
    print(f"{len(FAILURES)} FAILURE(S): " + "; ".join(FAILURES))
    sys.exit(1)
print("ALL CHECKS PASSED")
