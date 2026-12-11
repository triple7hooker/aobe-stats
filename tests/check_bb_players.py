#!/usr/bin/env python3
"""
AOBE Stats — basketball player layer check (no API key needed).

Covers the API-Basketball v1 player wiring in provider.py /
apisports.py against fixture payloads, with the client's get()
stubbed per provider instance (the pattern check_mapping.py uses
for football):

- fixture_basketball_box_score.json — a /games/statistics/players
  response in the shape read verbatim from the vendor's docs
  example (flat per-player entries; minutes as "MM:SS" strings).
- fixture_basketball_player_history.json — per-game entries for
  one player, the payload the endpoint's player-id + season query
  is documented to return.
- The grouped per-team shape (groups -> players -> {name, value}
  statistics) that the American-Football endpoint turned out to
  have in production is fed through the normalizer both directly
  and end-to-end, so a shape surprise can never blank the section.
- Parameter discipline: the documented game parameter for the
  statistics endpoints is "id" ("game" is the odds endpoint's);
  the fallback spelling is tried only when the primary FAILS —
  an empty list is a real answer and triggers no second call.

Run:  venv/bin/python tests/check_bb_players.py
"""

import json
import os
import sys

os.environ["AOBE_ALLOW_MOCK"] = "1"  # fixture mode: tests only, never prod
import time

os.environ.pop("API_SPORTS_KEY", None)  # mock-mode checks must not see a key
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import apisports  # noqa: E402
import provider  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
CHECKS = []


def check(label, cond):
    CHECKS.append((label, bool(cond)))
    print(("PASS" if cond else "FAIL"), "-", label)
    if not cond:
        raise AssertionError(label)


def load(name):
    with open(os.path.join(HERE, name), encoding="utf-8") as fh:
        return json.load(fh)


BOX = load("fixture_basketball_box_score.json")["response"]
HISTORY = load("fixture_basketball_player_history.json")["response"]

RAW_GAME = {
    "id": 535001, "timestamp": 1796956200,
    "status": {"short": "Q3", "long": "Quarter 3"},
    "league": {"id": 12, "name": "NBA", "season": "2025-2026"},
    "teams": {"home": {"id": 145, "name": "Denver Nuggets", "code": "DEN"},
              "away": {"id": 150, "name": "Phoenix Suns", "code": "PHX"}},
    "scores": {"home": {"total": 78}, "away": {"total": 74}},
}
# RAW_GAME is a game live RIGHT NOW (Q3): pin its tipoff to an hour
# ago so the mapper's stale-live guard sees a plausible in-progress
# game whenever this suite runs.
RAW_GAME["timestamp"] = int(time.time()) - 3600

ODDS = [{
    "league": {"id": 12, "name": "NBA", "season": "2025-2026"},
    "game": {"id": 535001},
    "bookmakers": [{"id": 4, "name": "Bet365", "bets": [
        {"id": 31, "name": "Player Points", "values": [
            {"value": "Nikola Jokic Over 27.5", "odd": "1.87"},
            {"value": "Nikola Jokic Under 27.5", "odd": "1.87"},
            {"value": "Jamal Murray Over 21.5", "odd": "1.87"}]},
    ]}],
}]


def bb_entry(gid, tid, pid, name, pts, reb, ast, tpm):
    return {"game": {"id": gid}, "team": {"id": tid},
            "player": {"id": pid, "name": name}, "type": "starters",
            "minutes": "30:00",
            "field_goals": {"total": 8, "attempts": 15,
                            "percentage": None},
            "threepoint_goals": {"total": tpm, "attempts": tpm + 3,
                                 "percentage": None},
            "freethrows_goals": {"total": 2, "attempts": 2,
                                 "percentage": None},
            "rebounds": {"total": reb}, "assists": ast, "points": pts}


def _team_game(gid, ts, home, away):
    return {"id": gid, "timestamp": ts,
            "status": {"short": "FT", "long": "Finished"},
            "teams": {"home": home, "away": away},
            "scores": {"home": {"total": 110}, "away": {"total": 104}}}


DEN = {"id": 145, "name": "Denver Nuggets", "code": "DEN"}
PHX = {"id": 150, "name": "Phoenix Suns", "code": "PHX"}
LAL = {"id": 151, "name": "Los Angeles Lakers", "code": "LAL"}
TEAM_GAMES = [
    _team_game(8001, 1796407200, DEN, LAL),   # Dec 4, vs LAL
    _team_game(8002, 1796580000, PHX, DEN),   # Dec 6, @ PHX
    _team_game(8003, 1796752800, DEN, PHX),   # Dec 8, vs PHX
]
CRAWL_BOXES = {
    8001: [bb_entry(8001, 145, 1001, "Jamal Murray", 26, 6, 9, 4)],
    8002: [bb_entry(8002, 145, 1001, "Jamal Murray", 18, 3, 5, 1)],
    8003: [bb_entry(8003, 145, 1001, "Jamal Murray", 22, 4, 7, 2)],
}

GROUPED = [
    {"team": {"id": 145}, "game": {"id": 535001},
     "groups": [{"name": "player", "players": [
         {"player": {"id": 1002, "name": "Nikola Jokic"},
          "type": "starters",
          "statistics": [{"name": "Points", "value": "28"},
                         {"name": "Assists", "value": "11"},
                         {"name": "Total Rebounds", "value": "13"},
                         {"name": "Minutes", "value": "33:10"},
                         {"name": "Field Goals Made", "value": "11"},
                         {"name": "Field Goals Attempted",
                          "value": "19"},
                         {"name": "Three Pointers Made", "value": "2"}]},
         {"player": {"id": 1001, "name": "Jamal Murray"},
          "type": "starters",
          "statistics": [{"name": "Points", "value": "26"},
                         {"name": "Assists", "value": "8"},
                         {"name": "Total Rebounds", "value": "5"}]},
     ]}]},
    {"team": {"id": 150}, "game": {"id": 535001},
     "groups": [{"name": "player", "players": [
         {"player": {"id": 2001, "name": "Devin Booker"},
          "type": "starters",
          "statistics": [{"name": "Points", "value": "28"},
                         {"name": "Assists", "value": "6"},
                         {"name": "Total Rebounds", "value": "4"}]},
     ]}]},
]

# ---------------------------------------------------------------------------
# 1. Game mapping + statline helpers on the documented flat shape
# ---------------------------------------------------------------------------
pair = apisports.map_bb_game(RAW_GAME, "NBA", apisports.NBA_CODES)
check("BB game maps", pair is not None)
g, meta = pair
check("BB teams/meta", g["home"] == "Denver Nuggets"
      and g["sport"] == "basketball" and g["status"] == "live"
      and meta["home_id"] == 145 and meta["away_id"] == 150
      and meta["league_id"] == 12 and meta["season"] == "2025-2026")

jokic_entry = next(e for e in BOX if e["player"]["id"] == 1002)
check("BB statline (docs shape)",
      apisports.bb_player_statline(jokic_entry)
      == {"Pts": 28, "Reb": 13, "Ast": 11, "3PT": 2})
check("BB minutes parse MM:SS",
      abs(apisports.bb_player_minutes(jokic_entry) - (33 + 10 / 60)) < 1e-9)
check("BB minutes parse bare number",
      apisports.bb_player_minutes({"minutes": 31}) == 31.0)
check("BB field goals pair",
      apisports.bb_field_goals(jokic_entry) == (11, 19))
check("BB field goals: 'made' alias shape",
      apisports.bb_field_goals(
          {"field_goals": {"made": 7, "attempts": 12}}) == (7, 12))
check("BB field goals: combined 'M/A' string shape",
      apisports.bb_field_goals(
          {"field_goals": {"total": "11/19"}}) == (11, 19))
check("BB field goals: absent group stays (None, None)",
      apisports.bb_field_goals({"points": 4}) == (None, None))

# ---------------------------------------------------------------------------
# 2. Normalizer: flat passes through, grouped flattens
# ---------------------------------------------------------------------------
flat = apisports.bb_game_player_entries(BOX)
check("normalizer passes the flat shape through", flat == BOX)
grouped = apisports.bb_game_player_entries(GROUPED)
check("normalizer flattens the grouped shape", len(grouped) == 3)
gj = next(e for e in grouped if e["player"]["id"] == 1002)
check("grouped entry keeps team/game/player",
      gj["team"]["id"] == 145 and gj["game"]["id"] == 535001
      and gj["type"] == "starters")
check("grouped entry statline matches the flat one",
      apisports.bb_player_statline(gj)
      == {"Pts": 28, "Reb": 13, "Ast": 11, "3PT": 2})
check("grouped entry field goals + minutes survive",
      apisports.bb_field_goals(gj) == (11, 19)
      and abs(apisports.bb_player_minutes(gj) - (33 + 10 / 60)) < 1e-9)
check("normalizer skips garbage",
      apisports.bb_game_player_entries([None, 42, {"x": 1}]) == [])

GROUPED_FG_STRING = [
    {"team": {"id": 145}, "game": {"id": 535001},
     "groups": [{"name": "player", "players": [
         {"player": {"id": 1002, "name": "Nikola Jokic"},
          "type": "starters",
          "statistics": [{"name": "Points", "value": "28"},
                         {"name": "Assists", "value": "11"},
                         {"name": "Total Rebounds", "value": "13"},
                         {"name": "Field Goals", "value": "11/19"}]},
     ]}]},
]
fg_entries = apisports.bb_game_player_entries(GROUPED_FG_STRING)
check("grouped combined FG string flattens to a pair",
      len(fg_entries) == 1
      and apisports.bb_field_goals(fg_entries[0]) == (11, 19))

# ---------------------------------------------------------------------------
# 3. Live player lines (stubbed client, documented "id" parameter)
# ---------------------------------------------------------------------------
bp = provider.BasketballProvider([], "fake-key", [])
client = bp._bb()


def fake_get(path, params=None, ttl=0):
    params = params or {}
    if path == "/games/statistics/players":
        if "season" in params:  # per-player season query
            pid = params.get("id", params.get("player"))
            return HISTORY if pid == 1002 else []
        gid = params.get("id", params.get("game"))
        if gid == RAW_GAME["id"]:
            return BOX
        return CRAWL_BOXES.get(gid, [])
    if path == "/players/statistics":
        return []
    if path == "/games":
        return TEAM_GAMES if params.get("team") == 145 else []
    if path == "/odds":
        return ODDS
    return None


client.get = fake_get
live = bp._fetch_live_players(g, meta)
check("live lines built", live is not None
      and set(live) == {"away", "home"})
home_rows = live["home"]["rows"]
check("live home rows: producers only, scorers first",
      [r["name"] for r in home_rows] == ["Nikola Jokic", "Jamal Murray"])
jr = home_rows[0]
check("live row carries Pts/Reb/Ast where the template reads them",
      jr["pts"] == "28" and jr["reb"] == "13" and jr["ast"] == "11")
check("live row sub-line: minutes, FG, threes",
      jr["pts_sub"] == "33 min · FG 11/19 · 3PT 2"
      and jr["position"] == "Starter")
check("live away rows", [r["name"] for r in live["away"]["rows"]]
      == ["Devin Booker", "Bench Wing"]
      and live["away"]["rows"][0]["pts"] == "28")
check("live lines absent for an upcoming game",
      bp._fetch_live_players({**g, "status": "upcoming"}, meta) is None)

# Grouped shape end-to-end: same rows out of _fetch_live_players.
bp_g = provider.BasketballProvider([], "fake-key", [])
client_g = bp_g._bb()
client_g.get = lambda path, params=None, ttl=0: \
    GROUPED if path == "/games/statistics/players" else None
live_g = bp_g._fetch_live_players(g, meta)
check("grouped box score yields the same live rows",
      live_g is not None
      and live_g["home"]["rows"][0]["name"] == "Nikola Jokic"
      and live_g["home"]["rows"][0]["pts"] == "28"
      and "FG 11/19" in live_g["home"]["rows"][0]["pts_sub"])

# The production FG bug: a box-score shape whose field_goals group
# parses to (0, 0) under players who have plainly scored. The row
# must never print that pair — no FG bit at all beats a wrong one.
zero_fg_entry = {"player": {"id": 3001, "name": "Zero Shape"},
                 "type": "starters", "minutes": "30:00",
                 "points": 28, "rebounds": {"total": 6}, "assists": 4,
                 "field_goals": {"total": 0, "attempts": 0,
                                 "percentage": None}}
zero_row = provider._bb_live_row(
    zero_fg_entry, apisports.bb_player_statline(zero_fg_entry))
check("a parsed 0/0 FG pair is never printed",
      zero_row is not None and "FG" not in zero_row["pts_sub"]
      and zero_row["pts"] == "28")
shotless_entry = {"player": {"id": 3002, "name": "No Shots"},
                  "type": "bench", "minutes": "05:00",
                  "points": 0, "rebounds": {"total": 3}, "assists": 1,
                  "field_goals": {"total": 0, "attempts": 0,
                                  "percentage": None}}
shotless_row = provider._bb_live_row(
    shotless_entry, apisports.bb_player_statline(shotless_entry))
check("a genuinely shotless line prints minutes only, no FG 0/0",
      shotless_row is not None and "FG" not in shotless_row["pts_sub"])

# ---------------------------------------------------------------------------
# 4. Parameter discipline: "id" primary, fallback only on failure
# ---------------------------------------------------------------------------
calls = []
bp2 = provider.BasketballProvider([], "fake-key", [])
client2 = bp2._bb()


def rec_get_fail_primary(path, params=None, ttl=0):
    calls.append(dict(params or {}))
    if path == "/games/statistics/players":
        if "id" in (params or {}):
            return None  # primary spelling fails
        return BOX
    return None


client2.get = rec_get_fail_primary
raw = bp2._bb_box_score(RAW_GAME["id"], 0)
check("box score falls back to 'game' only when 'id' fails",
      raw == BOX and len(calls) == 2
      and "id" in calls[0] and "game" in calls[1])

calls.clear()
bp3 = provider.BasketballProvider([], "fake-key", [])
client3 = bp3._bb()


def rec_get_empty(path, params=None, ttl=0):
    calls.append(dict(params or {}))
    return []


client3.get = rec_get_empty
raw = bp3._bb_box_score(RAW_GAME["id"], 0)
check("an empty answer is real: no fallback call", raw == []
      and len(calls) == 1 and "id" in calls[0])

team_calls = []
bp4 = provider.BasketballProvider([], "fake-key", [])
client4 = bp4._bb()


def rec_teams(path, params=None, ttl=0):
    if path == "/games/statistics/teams":
        team_calls.append(dict(params or {}))
        if "id" in (params or {}):
            return [{"team": {"id": 145}, "statistics": []}]
        return None
    return None


client4.get = rec_teams
bp4._fetch_stats(g, meta)
check("team statistics uses 'id' and does not refetch on success",
      len(team_calls) == 1 and "id" in team_calls[0])

# ---------------------------------------------------------------------------
# 5. Props layer: season averages + hit rates from real series
# ---------------------------------------------------------------------------
players = bp._fetch_players(g, meta)
by_name = {p["name"]: p for p in players}
check("only players with real history survive",
      set(by_name) == {"Nikola Jokic", "Jamal Murray"})

jk = by_name["Nikola Jokic"]
check("season averages from the per-player series",
      jk["season"] == {"Pts": "29", "Reb": "12.5",
                       "Ast": "10.5", "3PT": "2"})
check("log is last-10, newest first",
      len(jk["log"]) == 4 and jk["log"][0]["stats"]["Pts"] == 34)
check("log columns", jk["log_columns"] == ["Pts", "Reb", "Ast", "3PT"])
check("player matchup/game link", jk["matchup"] == "PHX @ DEN"
      and jk["game_id"] == RAW_GAME["id"])
check("one prop, hit rate computed from the log",
      len(jk["props"]) == 1
      and jk["props"][0]["market"] == "Points"
      and jk["props"][0]["line"] == 27.5
      and jk["props"][0]["hits"] == 3 and jk["props"][0]["of"] == 4
      and jk["props"][0]["l10_avg"] == "29"
      and jk["props"][0]["featured"] is True)

jm = by_name["Jamal Murray"]
check("crawl-built history carries dates and opponents",
      jm["log"][0]["date"] == "Dec 8" and jm["log"][0]["opp"] == "vs PHX"
      and jm["log"][1]["opp"] == "@ PHX"
      and jm["log"][2]["opp"] == "vs LAL")
check("crawl season averages",
      jm["season"]["Pts"] == "22" and jm["season"]["Ast"] == "7"
      and jm["season"]["Reb"] == "4.3")
check("crawl prop hit rate",
      len(jm["props"]) == 1 and jm["props"][0]["hits"] == 2
      and jm["props"][0]["of"] == 3
      and jm["props"][0]["featured"] is False)

# ---------------------------------------------------------------------------
# 6. Templates render the numbers (real GAME / PLAYER templates)
# ---------------------------------------------------------------------------
import app as app_module  # noqa: E402
from flask import render_template_string  # noqa: E402

g2 = dict(g)
g2["live_players"] = live
g2["stats"] = {"away": {}, "home": {}}
with app_module.app.test_request_context():
    html = render_template_string(
        app_module.GAME, g=g2, mv=app_module.movement(g2),
        stat_labels=[], league_name="NBA", prop_groups=[], hist=[])
check("GAME template renders basketball live lines",
      "<th>Pts</th>" in html and "Nikola Jokic" in html
      and "FG 11/19" in html
      and "points, rebounds and assists" in html
      and "Pass Yds" not in html)

with app_module.app.test_request_context():
    phtml = render_template_string(
        app_module.PLAYER, p=jk, g=g, league_name="NBA")
check("PLAYER template renders averages + hit rate",
      "Season averages" in phtml and "12.5" in phtml
      and "Hit the over in 3 of last 4" in phtml)

mp = provider.get_provider()
fg = next(x for x in mp.todays_games() if x["sport"] == "football")
fg["live_players"] = {"away": {
    "team": fg["away"], "abbr": fg["away_abbr"], "rows": [
        {"name": "Josh Allen", "position": "QB",
         "pass": "312", "pass_sub": "25/37 · 2 TD",
         "rush": "48", "rush_sub": "8 car · 1 TD",
         "rec": None, "rec_sub": ""}]}}
with app_module.app.test_request_context():
    fhtml = render_template_string(
        app_module.GAME, g=fg, mv=app_module.movement(fg),
        stat_labels=list(fg["stats"]["away"].keys()),
        league_name="NFL", prop_groups=[], hist=[])
check("GAME template still renders football live lines",
      "Pass Yds" in fhtml and "Josh Allen" in fhtml
      and "<th>Pts</th>" not in fhtml)

# ---------------------------------------------------------------------------
# 7. WNBA wiring: same provider pattern, safe degradation
# ---------------------------------------------------------------------------
check("WNBA wired into BB_LEAGUES",
      [name for name, _, _ in provider.BasketballProvider.BB_LEAGUES]
      == ["NBA", "NCAAB", "WNBA"]
      and provider.BasketballProvider.BB_WNBA_LEAGUE_ID == 13)
check("WNBA season candidates are calendar-year based",
      provider.BasketballProvider._bb_seasons("WNBA")[0].isdigit()
      and "-" not in provider.BasketballProvider._bb_seasons("WNBA")[0])

WNBA_RAW = [{
    "id": 700001, "timestamp": 1796956200,
    "status": {"short": "Q3", "long": "Quarter 3"},
    "league": {"id": 13, "name": "WNBA", "season": "2026"},
    "teams": {"home": {"id": 401, "name": "Las Vegas Aces", "code": "LV"},
              "away": {"id": 402, "name": "New York Liberty",
                       "code": "NY"}},
    "scores": {"home": {"total": 61}, "away": {"total": 58}},
}]
bp_w = provider.BasketballProvider([], "fake-key", [])
client_w = bp_w._bb()
client_w.get = lambda path, params=None, ttl=0: \
    WNBA_RAW if (params or {}).get("league") == 13 else []
slate_w, _meta_w = bp_w._fetch_slate()
check("WNBA slate fetch maps its games",
      any(x["league"] == "WNBA" and x["home"] == "Las Vegas Aces"
          for x in slate_w))

bp_x = provider.BasketballProvider([], "fake-key", [])
client_x = bp_x._bb()
client_x.get = lambda path, params=None, ttl=0: []
slate_x, _meta_x = bp_x._fetch_slate()
check("empty WNBA fetch degrades to no WNBA games, never an error",
      all(x["league"] != "WNBA" for x in slate_x))

print(f"\nAll {len(CHECKS)} checks passed.")
