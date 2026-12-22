#!/usr/bin/env python3
"""
AOBE Stats — Dec 22, 2026 props outage: restart simulation.

Reproduces the live morning of Dec 22, 2026 end to end against
the real modules (oddsapi / provider / app), with the vendor
HTTP layer stubbed by the repo's own fixtures and a real sqlite
guard store standing in for the durable store:

- 08:03  the old process fetches prop lines for tonight's NBA
         game (the live log's three "propline:" lines).
- 08:29  a deploy restarts the process (the Dec 22 fix).
- 08:30  the new process warms: 13 NBA games in the slate,
         ZERO prop fetches, ZERO supply log lines, /props bare
         on every check — while home and /edge stay full.

Sections:
A. oddsapi timeline — which gate stops the 08:30 fetch, and
   whether it logs (the cadence gate on the durable 08:03 row;
   silent by design; the lines themselves survive).
B. provider warmer — the warm-budget gate: the ONLY caller of
   maybe_refresh can be switched off for the rest of the
   vendor day by a durable counter, with no log line at all.
C. app watchdog — the Dec 22 fix's own watchdog: its empty
   clock is process-local, so the 08:30 restart re-blinded it
   for a full 7200s, and even when it fires its remedy never
   triggers a player build, so it cannot refill the board
   while the warmer is gated.
D. restart-at-08:30 simulation — outage clock starts in
   process A, a deploy restarts mid-outage, and the board is
   still empty 7201s after the outage began: the watchdog
   must fire and the forced refresh must produce real fetch
   attempts. (Fails on the pre-patch code; passes patched.)

Run: python3 tests/check_props_restart_dec22.py
"""

import contextlib
import io
import json
import os
import sys
import tempfile
import time
import urllib.request
from datetime import datetime

_TMP = tempfile.mkdtemp(prefix="aobe-restart-sim-")
os.environ.pop("TURSO_DATABASE_URL", None)
os.environ.pop("TURSO_AUTH_TOKEN", None)
os.environ.pop("AOBE_ALLOW_MOCK", None)
os.environ.pop("API_SPORTS_KEY", None)
os.environ.pop("THE_ODDS_API_KEY", None)
os.environ["PROPLINE_API_KEY"] = "test-pl-key"
os.environ["AOBE_WARM_LIVE"] = "1"
os.environ["AOBE_GUARD_STATE_DB"] = os.path.join(_TMP, "guard.db")

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import apisports  # noqa: E402
import oddsapi  # noqa: E402
import provider as provider_mod  # noqa: E402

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


def capture(fn):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        out = fn()
    return out, buf.getvalue()


TIP = ts("2026-12-17T03:00:00Z")  # the fixture game's tip
GAME = {"id": 9001, "league": "NBA", "home": "Los Angeles Lakers",
        "away": "Denver Nuggets", "start_ts": TIP,
        "status": "upcoming"}

# ===========================================================================
# A. The oddsapi timeline: 08:03 fetch -> restart -> 08:30 refusal
# ===========================================================================
T_0803 = TIP - 10 * 3600   # far-cadence zone (REFRESH_FAR_S = 8h)
T_0830 = T_0803 + 27 * 60  # the deploy gap that morning

oddsapi._reset_memory()
CALLS.clear()
result, _log = capture(lambda: oddsapi.maybe_refresh(
    dict(GAME), now=T_0803))
check("A1 08:03 (old process): refresh fetches", result is True)
check("A1 08:03: two HTTP calls (events + event-odds)",
      len(CALLS) == 2)
check("A1 08:03: two PropLine requests counted",
      oddsapi.propline_requests_used(now=T_0803) == 2)

oddsapi._reset_memory()  # <- the 08:29 deploy restart
CALLS.clear()
result, log = capture(lambda: oddsapi.maybe_refresh(
    dict(GAME), now=T_0830))
check("A2 08:30 (new process): refresh refuses", result is False)
check("A2 08:30: ZERO fetch attempts after the restart",
      len(CALLS) == 0)
check("A2 08:30: the refusal is SILENT (no log line at all)",
      log == "")
lines, _at = oddsapi.cached_props(GAME["id"])
check("A3 the 08:03 lines survived the restart in the store",
      len(lines) >= 2)
result, _log = capture(lambda: oddsapi.maybe_refresh(
    dict(GAME), now=T_0830, force=True))
check("A4 force=True (the watchdog lever) fetches immediately",
      result is True and len(CALLS) == 2)

# ===========================================================================
# B. The provider warmer's warm-budget gate (the only caller)
# ===========================================================================
prov = provider_mod.BasketballProvider([], api_key="test-key")
WARM_GAME = {"id": 7001, "league": "NBA", "status": "upcoming",
             "home": "Los Angeles Lakers", "away": "Denver Nuggets",
             "start_ts": time.time() + 10 * 3600}
prov._slate = [WARM_GAME]
prov._slate_at = time.time()
prov.players_for_game = lambda gid: []
prov.game = lambda gid: None
prov.pregame = lambda gid: None
prov.scoring_window = lambda gid: None

refresh_calls = []
_real_maybe_refresh = oddsapi.maybe_refresh
oddsapi.maybe_refresh = lambda game, now=None, force=False: \
    refresh_calls.append(game.get("id")) or True


class FakeClient:
    def __init__(self, used, ceiling):
        self._used = used
        self.warm_ceiling = ceiling

    def requests_today(self):
        return self._used


# B1: the durable count has reached the warm ceiling — the
# warmer must refuse (budget discipline is correct) but, after
# the patch, it must SAY SO in the log.
prov._clients = {"basketball": FakeClient(
    used=provider_mod.RealProviderMixin.BASKETBALL_WARM_BUDGET_CEILING,
    ceiling=provider_mod.RealProviderMixin.
    BASKETBALL_WARM_BUDGET_CEILING)}
refresh_calls.clear()
_none, log = capture(lambda: prov._maybe_warm_live())
check("B1 budget-gated warmer: maybe_refresh never called",
      refresh_calls == [])
check("B1 budget-gated warmer: no warm pass started",
      prov._warm_busy is False)
check("B1 budget-gated warmer: the gate is LOUD "
      "(PROPS SUPPLY SILENT RISK naming client + count)",
      "PROPS SUPPLY SILENT RISK" in log
      and "basketball" in log
      and "50000" in log)

# B2 (control): under the ceiling the warm pass runs and the
# refresh fires for the due NBA game.
prov._clients = {"basketball": FakeClient(
    used=0,
    ceiling=provider_mod.RealProviderMixin.
    BASKETBALL_WARM_BUDGET_CEILING)}
refresh_calls.clear()
prov._maybe_warm_live()
deadline = time.time() + 5
while prov._warm_busy and time.time() < deadline:
    time.sleep(0.05)
check("B2 under-ceiling warmer: warm pass ran the refresh",
      refresh_calls == [7001])
oddsapi.maybe_refresh = _real_maybe_refresh

# ===========================================================================
# C. The app.py watchdog: restart blindness + remedy gap
# ===========================================================================
import app  # noqa: E402

DUE = {"id": 9101, "league": "NBA", "home": "Los Angeles Lakers",
       "away": "Denver Nuggets", "start_ts": TIP,
       "status": "upcoming"}
W0 = TIP - 12 * 3600  # board first seen empty, games due

forced = []
builds = []
_real_app_refresh = oddsapi.maybe_refresh
_real_props_board = app.provider.props_board
_real_todays_games = app.provider.todays_games
_real_players_for_game = app.provider.players_for_game
_real_snap_load = app._board_snap_load


def boot_watchdog():
    """Exactly what a host restart does to the watchdog: its
    in-memory state re-initializes. (The durable settings
    store — like the guard store — survives.)"""
    app._props_watchdog.clear()
    app._props_watchdog.update(
        {"empty_since": None, "force_at": 0.0, "loaded": False})


def clear_stamp():
    if hasattr(app, "_PROPS_WATCHDOG_SETTING"):
        app._bb_setting_set(app._PROPS_WATCHDOG_SETTING, "")


try:
    oddsapi.maybe_refresh = lambda game, now=None, force=False: \
        forced.append((game.get("id"), force)) or True
    app.provider.props_board = lambda limit=40: []
    app.provider.todays_games = lambda: [DUE]
    app.provider.players_for_game = lambda gid: \
        builds.append(gid) or []
    app._board_snap_load = lambda kind: None

    # C1 (control): one process, no restart — the watchdog as
    # the Dec 22 fix designed it fires past the window.
    clear_stamp()
    boot_watchdog()
    forced.clear()
    check("C1 first empty sighting only starts the clock",
          app._props_supply_watchdog(now=W0) is False)
    check("C1 inside the window it holds",
          app._props_supply_watchdog(now=W0 + 3600) is False)
    fired, log = capture(
        lambda: app._props_supply_watchdog(now=W0 + 7201))
    check("C1 past the window it forces a refresh", fired is True)
    check("C1 the forced call carries force=True",
          forced == [(9101, True)])
    check("C1 the force is LOUD", "PROPS SUPPLY SILENT" in log)
    check("C1 remedy: the firing also kicks a player build "
          "(the board's actual source)",
          builds == [9101])

    # C2: the Dec 22 shape — the outage begins in process A,
    # a deploy restarts the process an hour in, and the board
    # is still empty 7201s after the outage began.
    clear_stamp()
    boot_watchdog()
    forced.clear()
    builds.clear()
    check("C2 process A: clock starts at first empty sighting",
          app._props_supply_watchdog(now=W0) is False)
    boot_watchdog()  # <- the deploy restart, one hour in
    check("C2 process B: first tick after restart holds",
          app._props_supply_watchdog(now=W0 + 3601) is False)
    fired, log = capture(
        lambda: app._props_supply_watchdog(now=W0 + 7201))
    check("C2 board empty 7201s across a restart: watchdog "
          "STILL fires (its clock survived the restart)",
          fired is True)
    check("C2 the cross-restart force is LOUD",
          "PROPS SUPPLY SILENT" in log)
    check("C2 the cross-restart force happened",
          forced == [(9101, True)])
finally:
    oddsapi.maybe_refresh = _real_app_refresh
    app.provider.props_board = _real_props_board
    app.provider.todays_games = _real_todays_games
    app.provider.players_for_game = _real_players_for_game
    app._board_snap_load = _real_snap_load

# ===========================================================================
# D. Restart-at-08:30 simulation, real supply layer end to end:
#    the watchdog's forced refresh must end in fetch attempts.
# ===========================================================================
os.environ["AOBE_GUARD_STATE_DB"] = os.path.join(_TMP, "guard-d.db")
oddsapi._reset_memory()
CALLS.clear()
try:
    app.provider.props_board = lambda limit=40: []
    app.provider.todays_games = lambda: [DUE]
    app._board_snap_load = lambda kind: None
    clear_stamp()
    boot_watchdog()
    check("D process A: empty board, clock starts",
          app._props_supply_watchdog(now=W0) is False)
    boot_watchdog()  # <- the 08:30 deploy restart
    check("D process B: first tick holds (inside window)",
          app._props_supply_watchdog(now=W0 + 3601) is False)
    # The watchdog calls maybe_refresh without a clock (in
    # production both clocks are the wall clock), so pin the
    # wall clock to the simulated fire moment for this call.
    _real_time = time.time
    time.time = lambda: W0 + 7201
    try:
        fired, log = capture(
            lambda: app._props_supply_watchdog(now=W0 + 7201))
    finally:
        time.time = _real_time
    check("D watchdog fires across the restart", fired is True)
    check("D the forced refresh made real fetch attempts "
          "(events + event-odds)",
          len([u for u in CALLS if "/events?" in u]) == 1
          and len([u for u in CALLS if "/odds?" in u]) == 1)
    lines, _at = oddsapi.cached_props(DUE["id"])
    check("D the fetched lines landed in the supply cache",
          len(lines) >= 2)
finally:
    app.provider.props_board = _real_props_board
    app.provider.todays_games = _real_todays_games
    app._board_snap_load = _real_snap_load

# Leave no trace in the durable settings store: the watchdog
# stamp this suite persisted is a synthetic clock, and the
# Dec 22 supply suite (check_props_supply_silent_dec22.py)
# drives the same watchdog against the same store without
# knowing the stamp exists.
clear_stamp()
boot_watchdog()

print()
if FAILURES:
    print(f"{len(FAILURES)} FAILURE(S): " + "; ".join(FAILURES))
    sys.exit(1)
print("ALL CHECKS PASSED")
