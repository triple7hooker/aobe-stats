#!/usr/bin/env python3
"""
AOBE Stats — Phase 1 (Kalshi-look) check: line-movement charts,
the big-number market strip, the prop series behind the charts,
the 400-day session cookie, and the WNBA board wiring.

No API key, no server: pure helpers run directly, the rest drives
the Flask test client against a throwaway SQLite DB in mock mode.

Run: venv/bin/python tests/check_charts.py
"""

import os
import sys
import tempfile

os.environ.pop("API_SPORTS_KEY", None)  # mock-mode checks must not see a key
os.environ["AOBE_ALLOW_MOCK"] = "1"  # fixture mode: tests only, never prod
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import app as appmod  # noqa: E402

FAIL = []


def check(name, cond):
    print(("PASS " if cond else "FAIL ") + name)
    if not cond:
        FAIL.append(name)


# --- the SVG helper: charts only from 2+ real points ----------------
svg = appmod._svg_line_chart([45.5, 46.5, 47.5], lambda v: f"O/U {v:g}")
check("chart renders svg + polyline for 3 points",
      svg.startswith("<svg") and "<polyline" in svg)
check("chart labels opening and current values",
      "Opened O/U 45.5" in svg and "Now O/U 47.5" in svg)
check("chart is empty for a single point",
      appmod._svg_line_chart([47.5], lambda v: str(v)) == "")
check("chart is empty for no points",
      appmod._svg_line_chart([], lambda v: str(v)) == ""
      and appmod._svg_line_chart(None, lambda v: str(v)) == "")
check("chart renders a flat 2-point series",
      appmod._svg_line_chart([10.5, 10.5], lambda v: str(v)).startswith("<svg"))
check("chart skips unusable values",
      appmod._svg_line_chart([10.5, None, "x", 11.5],
                             lambda v: str(v)).startswith("<svg"))

# --- game line charts from snapshot history --------------------------
GAME = {"home_abbr": "KC", "away_abbr": "BUF", "home": "Kansas City Chiefs",
        "away": "Buffalo Bills"}
hist3 = [{"ts": "2026-12-10T18:00:00+00:00", "spread": -2.5, "total": 45.5},
         {"ts": "2026-12-10T19:00:00+00:00", "spread": -3.0, "total": 46.5},
         {"ts": "2026-12-10T20:00:00+00:00", "spread": -3.5, "total": 47.5}]
charts = appmod.line_charts(dict(GAME, line_history=hist3))
check("game charts render for spread and total with 3 snapshots",
      charts["spread"].startswith("<svg") and charts["total"].startswith("<svg"))
check("spread chart labels use the site spread format",
      "Opened BUF" not in charts["spread"]  # -2.5 is a home (KC) spread
      and "KC -2.5" in charts["spread"] and "KC -3.5" in charts["spread"])
check("total chart labels carry O/U values",
      "O/U 45.5" in charts["total"] and "O/U 47.5" in charts["total"])
check("no charts with a single snapshot",
      appmod.line_charts(dict(GAME, line_history=hist3[:1]))
      == {"spread": "", "total": ""})
check("no charts with no history",
      appmod.line_charts(dict(GAME)) == {"spread": "", "total": ""})

# --- the prop series: first-seen kept, changes appended --------------
TMP = tempfile.mkdtemp(prefix="aobe-charts-")
appmod.DATA_DIR = TMP
appmod.DB_PATH = os.path.join(TMP, "app.db")
check("prop first sighting records quietly",
      appmod._prop_move_text(4242, "some-player", "Pts", 27.5) == "")
check("prop history after one sighting has one point",
      appmod._prop_history(4242, "some-player", "Pts") == [27.5])
check("prop move still compares against first seen",
      appmod._prop_move_text(4242, "some-player", "Pts", 28.5)
      == "was 27.5 ▲")
check("prop history appends the changed line",
      appmod._prop_history(4242, "some-player", "Pts") == [27.5, 28.5])
players = [{"slug": "some-player",
            "props": [{"stat": "Pts", "line": 28.5, "market": "Points"}]}]
appmod._annotate_prop_moves(players, 4242)
check("prop with 2+ sightings gets a chart",
      players[0]["props"][0]["chart"].startswith("<svg"))
players = [{"slug": "new-player",
            "props": [{"stat": "Pts", "line": 10.5, "market": "Points"}]}]
appmod._annotate_prop_moves(players, 4242)
check("prop with a single sighting gets no chart",
      players[0]["props"][0]["chart"] == "")

# --- legacy store entries (bare float) still read --------------------
import json  # noqa: E402
with open(appmod._prop_snap_path()) as fh:
    store = json.load(fh)
store["777|legacy-player|Pts"] = 9.5
with open(appmod._prop_snap_path(), "w") as fh:
    json.dump(store, fh)
check("legacy float entry reads as a one-point series",
      appmod._prop_history(777, "legacy-player", "Pts") == [9.5])
check("legacy entry keeps first-seen semantics on a move",
      appmod._prop_move_text(777, "legacy-player", "Pts", 10.5)
      == "was 9.5 ▲"
      and appmod._prop_history(777, "legacy-player", "Pts") == [9.5, 10.5])

# --- pages: market strip, cookie, WNBA board -------------------------
client = appmod.app.test_client()
games = appmod.provider.todays_games()
gid = games[0]["id"]  # mock game 1: Buffalo @ Kansas City
html = client.get(f"/game/{gid}").get_data(as_text=True)
check("game page leads with the big-number line strip",
      "linestrip" in html and "Spread · now" in html
      and "Total · now" in html and "KC -3.5" in html
      and "Opened" in html)
check("game page draws no chart without snapshot history",
      "Line movement chart" not in html)

# The full GAME template with a real snapshot history renders charts.
from flask import render_template_string  # noqa: E402
g_hist = dict(games[0], line_history=hist3)
with appmod.app.test_request_context():
    full = render_template_string(
        appmod.GAME, g=g_hist, mv=appmod.movement(g_hist),
        stat_labels=list(g_hist["stats"]["away"].keys()),
        league_name="NFL", prop_groups=[],
        hist=appmod.history_rows(g_hist), charts=appmod.line_charts(g_hist))
check("game template renders both movement charts from history",
      full.count("Line movement chart") == 2 and "<polyline" in full)

r = client.post("/signup", data={"email": "chartcheck@example.com",
                                 "password": "chartcheck-pass-1",
                                 "password2": "chartcheck-pass-1"})
cookie = r.headers.get("Set-Cookie", "")
check("session cookie lasts 400 days",
      "Max-Age=34560000" in cookie)

check("WNBA is a data league now", "WNBA" in appmod.DATA_LEAGUES)
r = client.get("/?sport=basketball&league=WNBA")
body = r.get_data(as_text=True)
check("WNBA page is a live board, not coming-soon",
      r.status_code == 200 and "joins the board soon" not in body)

print()
if FAIL:
    print(f"{len(FAIL)} FAILURES: {FAIL}")
    sys.exit(1)
print("ALL CHART CHECKS PASSED")
