#!/usr/bin/env python3
"""
AOBE Stats — pacing fix checks (Dec 16, 2026).

The evening of Dec 16 the site had 66 games live and /props stood
empty, first (cold) page hits took 12-33s, and the game page's
Line Movement section printed fake "PK · O/U 0" lines for games
whose odds never landed. The vendor logs showed per-minute
rate-limit failures amid heavy basketball warming. This suite
pins the four fixes:

(a) Pacing: ApiSportsClient paces request starts through a
    rolling-window limiter with the vendor's per-minute
    semantics — starts under the limit are instant (a parallel
    page build never feels it), starts past the limit wait for
    the window to slide, and cache hits take no slot.
(b) Props warming: the warmer's cycle covers the FULL slate of
    non-final games (no 12-upcoming / 24-total caps), builds the
    props layer FIRST for each game, and an empty props build
    for a non-final game earns a quick retry instead of the full
    cadence mark.
(c) Line Movement: movement() returns None for a game with no
    real line, flags an unlanded total posted=False, and the
    game template prints "Line not posted yet" — never
    "PK · O/U 0" — for those games.

Run: venv/bin/python tests/check_pacing_fix.py
"""

import io
import json
import os
import sys
import tempfile
import time
import urllib.request

_TMP = tempfile.mkdtemp(prefix="aobe-pacing-")
os.environ.pop("TURSO_DATABASE_URL", None)
os.environ.pop("TURSO_AUTH_TOKEN", None)
os.environ["AOBE_GUARD_STATE_DB"] = os.path.join(_TMP, "guard.db")
os.environ["AOBE_ALLOW_MOCK"] = "1"  # for the app/template part (c)

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import apisports  # noqa: E402
import provider  # noqa: E402

FAILURES = []


def check(name, cond):
    print(("PASS " if cond else "FAIL ") + name)
    if not cond:
        FAILURES.append(name)


# ---------------------------------------------------------------------------
# (a) Pacing: token-bucket spacing of request starts
# ---------------------------------------------------------------------------

class FakeResp:
    def __init__(self, data):
        self._buf = io.BytesIO(json.dumps(data).encode())

    def read(self):
        return self._buf.read()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


starts = []
orig_urlopen = urllib.request.urlopen


def fake_urlopen(req, timeout=None):
    starts.append(time.monotonic())
    return FakeResp({"errors": [], "results": 0, "response": []})


os.environ["AOBE_API_RATE_PER_MIN"] = "5"   # 5 starts per window
os.environ["AOBE_API_WINDOW_S"] = "2"       # ...in a 2-second window
urllib.request.urlopen = fake_urlopen
try:
    client = apisports.ApiSportsClient("pacing-test",
                                       "https://example.invalid", "k")
    for i in range(8):
        client.get("/games", {"i": i})
    check("pacing: all 8 uncached gets fetched", len(starts) == 8)
    check("pacing: starts under the limit fire immediately",
          starts[4] - starts[0] < 0.3)
    check("pacing: the start past the limit waits for the window",
          starts[5] - starts[0] >= 1.7)
    check("pacing: later starts follow the sliding window",
          starts[-1] - starts[0] >= 1.7
          and starts[-1] - starts[5] < 1.5)
    client.get("/games", {"i": 0})  # cache hit — no fetch, no slot
    check("pacing: cache hits take no slot", len(starts) == 8)

    os.environ["AOBE_API_RATE_PER_MIN"] = "0"   # pacing disabled
    free = apisports.ApiSportsClient("pacing-off",
                                     "https://example.invalid", "k")
    t0 = time.monotonic()
    for i in range(6):
        free.get("/games", {"j": i})
    check("pacing: rate 0 disables pacing",
          time.monotonic() - t0 < 0.3 and len(starts) == 14)
finally:
    urllib.request.urlopen = orig_urlopen
    os.environ.pop("AOBE_API_RATE_PER_MIN", None)
    os.environ.pop("AOBE_API_WINDOW_S", None)

# ---------------------------------------------------------------------------
# (b) Props warming: full slate, props first, quick retry on empty
# ---------------------------------------------------------------------------

os.environ.pop("AOBE_ALLOW_MOCK", None)   # _allow_mock() reads env live
os.environ["AOBE_WARM_LIVE"] = "1"
try:
    bp = provider.BasketballProvider([], api_key="test-key")
    now = time.time()
    slate = []
    for i in range(5):   # live games, ids 101-105
        slate.append({"id": 101 + i, "status": "live",
                      "start_ts": now - 3600})
    for i in range(30):  # upcoming games, ids 201-230
        slate.append({"id": 201 + i, "status": "upcoming",
                      "start_ts": now + 3600 + i * 60})
    for i in range(10):  # finals, ids 301-310 (capped at 6 per cycle)
        slate.append({"id": 301 + i, "status": "final",
                      "start_ts": now - 7200})
    bp._slate = slate

    calls = []

    def players_stub(gid):
        calls.append(("players", gid))
        # Game 102 and every upcoming game build empty (no box yet
        # / a failed crawl); the rest return one built player.
        if gid == 102 or gid >= 201:
            return []
        return [{"slug": f"p{gid}"}]

    bp.players_for_game = players_stub
    bp.game = lambda gid: calls.append(("game", gid)) or {}
    bp.pregame = lambda gid: calls.append(("pregame", gid))
    bp.scoring_window = lambda gid: calls.append(("scoring", gid))

    bp._maybe_warm_live()
    deadline = time.time() + 30
    while time.time() < deadline:
        with bp._warm_lock:
            busy = bp._warm_busy
        if not busy and len(calls) >= 4 * 41:
            break
        time.sleep(0.05)

    warmed_players = [gid for kind, gid in calls if kind == "players"]
    check("warming: every live game warmed (5)",
          all(g in warmed_players for g in range(101, 106)))
    check("warming: every upcoming game warmed (30, no 12-cap)",
          all(g in warmed_players for g in range(201, 231)))
    check("warming: finals stay capped (<= 6 of 10)",
          sum(1 for g in warmed_players if g >= 301) <= 6)
    check("warming: no 24-game total cap (41 games built)",
          len(warmed_players) == 41)
    check("warming: a live game leads the cycle",
          calls[0][0] == "players" and 101 <= calls[0][1] <= 105)
    first_game_calls = [kind for kind, gid in calls[:4]]
    check("warming: props build runs before the other layers",
          first_game_calls == ["players", "game", "pregame", "scoring"])
    seen = bp._warm_seen
    check("warming: full build keeps the full cadence mark",
          time.time() - seen[101] < 10)
    check("warming: empty live build earns a quick retry",
          0 <= time.time() - seen[102] <=
          apisports.TTL_PLAYERS - bp.WARM_RETRY_S + 10)
    check("warming: empty upcoming build earns a quick retry",
          0 <= time.time() - seen[201] <= 1800 - bp.WARM_RETRY_S + 10)
finally:
    os.environ.pop("AOBE_WARM_LIVE", None)
    os.environ["AOBE_ALLOW_MOCK"] = "1"

# An empty player build is not cached for the full player TTL.
bp2 = provider.BasketballProvider([], api_key="test-key")
bp2._player_cache[999] = (time.time() - bp2.EMPTY_PLAYER_TTL_S - 5, [])
check("players: an empty build expires on the short TTL",
      bp2._player_cache[999][0] < time.time() - bp2.EMPTY_PLAYER_TTL_S)
bp2._player_cache[998] = (time.time() - bp2.EMPTY_PLAYER_TTL_S - 5,
                          [{"slug": "real"}])
check("players: a real build keeps the full TTL",
      bp2.EMPTY_PLAYER_TTL_S < apisports.TTL_PLAYERS)

# ---------------------------------------------------------------------------
# (c) Line Movement: no placeholder lines
# ---------------------------------------------------------------------------

import app as appmod  # noqa: E402
from flask import render_template_string  # noqa: E402

games = appmod.provider.todays_games()
base = games[0]

no_line = dict(base, spread_open=0.0, spread_now=0.0,
               total_open=0.0, total_now=0.0)
check("movement: no real line -> None", appmod.movement(no_line) is None)

missing = {k: v for k, v in base.items()
           if k not in ("spread_open", "spread_now",
                        "total_open", "total_now")}
check("movement: missing line keys -> None",
      appmod.movement(missing) is None)

spread_only = dict(base, total_open=0.0, total_now=0.0)
mv = appmod.movement(spread_only)
check("movement: spread-only game still builds", mv is not None)
check("movement: unlanded total flagged not posted",
      mv is not None and mv["total"]["posted"] is False)
check("movement: unlanded total never labels O/U 0",
      mv is not None and "O/U 0" not in mv["total"]["now_label"]
      and "O/U 0" not in mv["total"]["open_label"])

pk = appmod.movement(dict(base, spread_open=0.0, spread_now=0.0,
                          total_open=221.5, total_now=221.5))
check("movement: a true pick'em (real total) still prints PK",
      pk is not None and pk["spread"]["now_label"] == "PK"
      and pk["spread"]["posted"] is True)


def render_game(g):
    with appmod.app.test_request_context():
        return render_template_string(
            appmod.GAME, g=g, mv=appmod.movement(g),
            stat_labels=list(g["stats"]["away"].keys()),
            league_name="NFL", prop_groups=[],
            hist=appmod.history_rows(g), charts=appmod.line_charts(g),
            moves=appmod.latest_moves(g), pregame=None)


html = render_game(no_line)
check("template: no-line game says Line not posted yet",
      "Line not posted yet" in html)
check("template: no-line game never prints O/U 0", "O/U 0" not in html)
check("template: no-line game never prints a PK line",
      "PK" not in html)

html = render_game(spread_only)
check("template: spread-only game shows the real spread",
      mv["spread"]["now_label"] in html)
check("template: spread-only game says the total is not posted",
      "Line not posted yet" in html and "O/U 0" not in html)

html = render_game(base)
check("template: a real line renders the movement section as before",
      "Line movement" in html and "O/U 0" not in html
      and "Line not posted yet" not in html)

if FAILURES:
    print(f"\n{len(FAILURES)} FAILURE(S): " + ", ".join(FAILURES))
    sys.exit(1)
print("\nAll pacing-fix checks pass.")
