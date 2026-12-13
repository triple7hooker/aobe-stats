#!/usr/bin/env python3
"""
AOBE Stats — hawk-eye check: the enlarged hero line-movement
charts, the big current number with its since-open movement, the
latest-moves readout, the 15-second live refresh, and the live
odds TTL (60s) wiring with its budget guardrails.

No API key, no server: pure helpers run directly, the rest drives
the Flask test client / template renders in mock mode, plus a
stubbed-provider pass over the enrich TTL gate.

Run: venv/bin/python tests/check_hawkeye.py
"""

import inspect
import os
import sys
import tempfile

os.environ.pop("API_SPORTS_KEY", None)  # mock-mode checks must not see a key
os.environ["AOBE_ALLOW_MOCK"] = "1"  # fixture mode: tests only, never prod
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import apisports  # noqa: E402
import app as appmod  # noqa: E402
import provider as provmod  # noqa: E402

FAIL = []


def check(name, cond):
    print(("PASS " if cond else "FAIL ") + name)
    if not cond:
        FAIL.append(name)


GAME = {"home_abbr": "KC", "away_abbr": "BUF", "home": "Kansas City Chiefs",
        "away": "Buffalo Bills"}

# --- hero chart geometry ---------------------------------------------
hero = appmod._svg_line_chart([45.5, 46.5, 47.5],
                              lambda v: f"O/U {v:g}", hero=True)
check("hero chart uses the 640x168 hawk-eye canvas",
      'viewBox="0 0 640 168"' in hero and "<polyline" in hero)
check("hero chart stroke is 4px with big end dots",
      'stroke-width="4"' in hero and 'r="7"' in hero and 'r="8"' in hero)
check("hero chart still labels Opened and Now",
      "Opened O/U 45.5" in hero and "Now O/U 47.5" in hero)
check("hero chart is empty under 2 points",
      appmod._svg_line_chart([47.5], lambda v: str(v), hero=True) == "")

prop = appmod._svg_line_chart([27.5, 28.5], lambda v: f"{v:g}")
check("prop chart enlarged to the 480x118 cut with a 3px stroke",
      'viewBox="0 0 480 118"' in prop and 'stroke-width="3"' in prop)

hist3 = [{"ts": "2026-12-10T18:00:00+00:00", "spread": -2.5, "total": 45.5},
         {"ts": "2026-12-10T19:00:00+00:00", "spread": -3.0, "total": 46.5},
         {"ts": "2026-12-10T20:00:00+00:00", "spread": -3.5, "total": 47.5}]
charts = appmod.line_charts(dict(GAME, line_history=hist3))
check("game line charts are hero charts now",
      'viewBox="0 0 640 168"' in charts["spread"]
      and 'viewBox="0 0 640 168"' in charts["total"])

# --- movement view model: delta for the big number --------------------
mv = appmod.movement(dict(GAME, spread_open=-2.5, spread_now=-3.5,
                          total_open=46.5, total_now=47.5))
check("movement carries the since-open delta amounts",
      mv["spread"]["delta"] == "1" and mv["total"]["delta"] == "1")
check("movement arrows point the way the lines moved",
      mv["spread"]["arrow"] == "▼" and mv["total"]["arrow"] == "▲")
flat = appmod.movement(dict(GAME, spread_open=-2.5, spread_now=-2.5,
                            total_open=46.5, total_now=46.5))
check("an unmoved line has no arrow and a zero delta",
      flat["spread"]["arrow"] == "" and flat["spread"]["delta"] == "0")

# --- latest moves: only real recorded changes, newest first -----------
hist_moves = [
    {"ts": "2026-12-11T22:05:00+00:00", "spread": -2.5, "total": 142.5},
    {"ts": "2026-12-11T23:12:00+00:00", "spread": -3.0, "total": 142.5},
    {"ts": "2026-12-12T00:03:00+00:00", "spread": -3.0, "total": 144.5},
    {"ts": "2026-12-12T00:41:00+00:00", "spread": -3.5, "total": 144.5},
]
moves = appmod.latest_moves(dict(GAME, line_history=hist_moves))
check("total moves read old -> new with Denver times",
      moves["total"] == [{"when": "5:03 PM", "text": "142.5 → 144.5"}])
check("spread moves are newest first with team labels",
      moves["spread"] == [
          {"when": "5:41 PM", "text": "KC -3 → KC -3.5"},
          {"when": "4:12 PM", "text": "KC -2.5 → KC -3"}])
check("a market that never moved has no moves",
      appmod.latest_moves(dict(GAME, line_history=[
          {"ts": "2026-12-11T22:05:00+00:00", "spread": -2.5,
           "total": 142.5},
          {"ts": "2026-12-11T23:12:00+00:00", "spread": -3.0,
           "total": 142.5}]))["total"] == [])
check("no moves from a single snapshot or none",
      appmod.latest_moves(dict(GAME, line_history=hist_moves[:1]))
      == {"spread": [], "total": []}
      and appmod.latest_moves(dict(GAME)) == {"spread": [], "total": []})
many = [{"ts": f"2026-12-11T2{i}:00:00+00:00", "spread": -1.0 - i,
         "total": 40.0} for i in range(6)]
check("moves are capped at the last 3",
      len(appmod.latest_moves(dict(GAME, line_history=many))["spread"]) == 3)

# --- full game template: big number, hero chart, moves, refresh -------
from flask import render_template_string  # noqa: E402
games = appmod.provider.todays_games()
g_live = dict(games[0], line_history=hist_moves)  # mock game 1 is live
with appmod.app.test_request_context():
    full = render_template_string(
        appmod.GAME, g=g_live, mv=appmod.movement(g_live),
        stat_labels=list(g_live["stats"]["away"].keys()),
        league_name="NFL", prop_groups=[],
        hist=appmod.history_rows(g_live), charts=appmod.line_charts(g_live),
        moves=appmod.latest_moves(g_live))
check("game page shows the big current number with since-open movement",
      'class="bignum"' in full and "since open" in full
      and "Opened KC -2.5" in full)
check("game page renders the hero charts",
      full.count('viewBox="0 0 640 168"') == 2)
check("game page lists the latest moves under the charts",
      "Latest moves" in full and "142.5 → 144.5" in full
      and "5:41 PM" in full)
check("live game page auto-refreshes every 15 seconds",
      '<meta http-equiv="refresh" content="15">' in full
      and 'content="45"' not in full and 'content="30"' not in full)

g_one = dict(games[0], line_history=hist_moves[:1])
with appmod.app.test_request_context():
    one = render_template_string(
        appmod.GAME, g=g_one, mv=appmod.movement(g_one),
        stat_labels=list(g_one["stats"]["away"].keys()),
        league_name="NFL", prop_groups=[],
        hist=appmod.history_rows(g_one), charts=appmod.line_charts(g_one),
        moves=appmod.latest_moves(g_one))
check("under 2 snapshots: no chart, big number stays, text says no movement",
      "<svg" not in one and 'class="bignum"' in one
      and "No movement since open" in one)

# --- live TTL wiring ----------------------------------------------------
check("live odds TTL is 60s and the slate (scores/clock) TTL is 15s",
      apisports.TTL_ODDS_LIVE == 60 and apisports.TTL_LIVE == 15
      and apisports.TTL_ODDS == 300)
check("the daily budget guard is unchanged",
      apisports.DAILY_BUDGET == 7000)
check("both real providers accept an odds ttl",
      "ttl" in inspect.signature(
          provmod.FootballProvider._fetch_lines).parameters
      and "ttl" in inspect.signature(
          provmod.BasketballProvider._fetch_lines).parameters)

# The enrich gate: a live game polls odds at 60s, an upcoming game
# at 300s. Stub every other fetch; capture the ttl _fetch_lines gets.
TMP = tempfile.mkdtemp(prefix="aobe-hawkeye-")
apisports.SNAPSHOT_PATH = os.path.join(TMP, "line_snapshots.json")
fp = provmod.FootballProvider([], api_key="hawkeye-test")
fp._init_real()
captured = []
fp._fetch_lines = lambda g, meta, ttl=None: (captured.append(ttl),
                                             (-3.5, 47.5))[1]
fp._fetch_stats = lambda g, meta: None
fp._fetch_injuries = lambda g, meta: []
fp._fetch_live_players = lambda g, meta: None
for status, want in (("live", 60), ("upcoming", 300)):
    captured.clear()
    fp._enrich_at = {}
    g = {"id": 987001, "league": "NFL", "status": status,
         "spread_open": -2.5, "spread_now": -2.5,
         "total_open": 46.5, "total_now": 46.5, "stats": {},
         "injuries": [], "line_history": []}
    fp._meta = {987001: {}}
    fp._enrich(g)
    check(f"enrich polls {status} odds at {want}s", captured == [want])

# --- player page: enlarged prop chart + big current line --------------
# Seed one earlier sighting of Josh Allen's passing line at 266.5;
# the page render then sights the current 267.5, which records the
# move and gives the prop a 2-point series to chart.
PTMP = tempfile.mkdtemp(prefix="aobe-hawkeye-props-")
appmod.DATA_DIR = PTMP
appmod.DB_PATH = os.path.join(PTMP, "app.db")
appmod._prop_move_text(1, "josh-allen", "Pass Yds", 266.5)
client = appmod.app.test_client()
phtml = client.get("/player/josh-allen").get_data(as_text=True)
check("player page prop chart is the enlarged 480x118 cut",
      'viewBox="0 0 480 118"' in phtml)
check("player page prop chart carries the big current line + was-line",
      'class="propnownum">O/U 267.5' in phtml and "was 266.5 ▲" in phtml)

print()
if FAIL:
    print(f"{len(FAIL)} FAILURES: {FAIL}")
    sys.exit(1)
print("ALL HAWK-EYE CHECKS PASSED")
