#!/usr/bin/env python3
"""
AOBE Stats — live football player stats check (no API key needed).

Verifies the game page's Live Player Stats wiring against the
CONFIRMED /games/statistics/players shape (see apisports.py module
docstring): one entry per team, "groups" -> "players" ->
"statistics" as {name, value} pairs with STRING (or null) values.

The fixture below is a realistic grouped payload for the BUF @ KC
game from fixture_american_football_games.json (team ids: KC = 12,
BUF = 20): a QB with passing + rushing lines, an RB with rushing +
receiving, a WR with receiving — plus a defensive group (must be
ignored), an unknown stat name (must be ignored), and a null value
(must be skipped, not crash).

Asserts the three yardage numbers land exactly where the GAME
template reads them: g["live_players"][side]["rows"][i] with
"pass" / "rush" / "rec" display strings and volume sub-lines.

Run:  venv/bin/python tests/check_live_players.py
"""

import json
import os
import sys
import time

os.environ.pop("API_SPORTS_KEY", None)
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


def stat(name, value):
    return {"name": name, "value": value}


GROUPED_BOX = [
    {"team": {"id": 12, "name": "Kansas City Chiefs"},
     "groups": [
         {"name": "passing", "players": [
             {"player": {"id": 842, "name": "Patrick Mahomes"},
              "statistics": [stat("completions", "26"),
                             stat("attempts", "38"),
                             stat("yards", "298"),
                             stat("touchdowns", "3"),
                             stat("interceptions", "0"),
                             stat("rating", "118.4")]}]},
         {"name": "rushing", "players": [
             {"player": {"id": 842, "name": "Patrick Mahomes"},
              "statistics": [stat("attempts", "6"),
                             stat("yards", "41"),
                             stat("touchdowns", "1")]},
             {"player": {"id": 855, "name": "Isiah Pacheco"},
              "statistics": [stat("attempts", "14"),
                             stat("yards", "63"),
                             stat("touchdowns", "0")]}]},
         {"name": "receiving", "players": [
             {"player": {"id": 901, "name": "Travis Kelce"},
              "statistics": [stat("receptions", "7"),
                             stat("targets", "9"),
                             stat("yards", "71"),
                             stat("touchdowns", "1")]},
             {"player": {"id": 902, "name": "Xavier Worthy"},
              "statistics": [stat("receptions", "4"),
                             stat("targets", "6"),
                             stat("yards", "58"),
                             stat("touchdowns", "0")]}]},
         {"name": "defensive", "players": [
             {"player": {"id": 950, "name": "Chris Jones"},
              "statistics": [stat("tackles", "5"),
                             stat("sacks", "1")]}]},
     ]},
    {"team": {"id": 20, "name": "Buffalo Bills"},
     "groups": [
         {"name": "passing", "players": [
             {"player": {"id": 730, "name": "Josh Allen"},
              "statistics": [stat("completions", "25"),
                             stat("attempts", "37"),
                             stat("yards", "312"),
                             stat("touchdowns", "2"),
                             stat("interceptions", "1")]}]},
         {"name": "rushing", "players": [
             {"player": {"id": 730, "name": "Josh Allen"},
              "statistics": [stat("attempts", "8"),
                             stat("yards", "48"),
                             stat("touchdowns", "1")]},
             {"player": {"id": 731, "name": "James Cook"},
              "statistics": [stat("attempts", "17"),
                             stat("yards", "88"),
                             stat("touchdowns", "1")]}]},
         {"name": "receiving", "players": [
             {"player": {"id": 731, "name": "James Cook"},
              "statistics": [stat("receptions", "3"),
                             stat("targets", "4"),
                             stat("yards", "25"),
                             stat("touchdowns", "0")]},
             {"player": {"id": 732, "name": "Khalil Shakir"},
              "statistics": [stat("receptions", "6"),
                             stat("targets", "8"),
                             stat("yards", "62"),
                             stat("touchdowns", "0"),
                             stat("longest", None)]}]},
     ]},
]

# ---------------------------------------------------------------------------
# 1. Normalizer: grouped shape -> flat entries, players merged across
#    groups, defensive group and unknown stats dropped.
# ---------------------------------------------------------------------------
entries = apisports.af_game_player_entries(GROUPED_BOX)
check("grouped box normalizes to 7 offensive players", len(entries) == 7)
by_name = {(e["player"]["name"]): e for e in entries}
check("defensive-only player excluded", "Chris Jones" not in by_name)
mahomes = by_name["Patrick Mahomes"]
check("QB merged across passing + rushing groups",
      "passing" in mahomes and "rushing" in mahomes)
check("normalized entry keeps team + player identity",
      mahomes["team"]["id"] == 12 and mahomes["player"]["id"] == 842)
check("string values became numbers",
      mahomes["passing"]["yards"] == 298
      and mahomes["passing"]["completions"] == 26)

# ---------------------------------------------------------------------------
# 2. Statline: the three yardages + TDs + volume labels.
# ---------------------------------------------------------------------------
line = apisports.af_player_statline(mahomes)
check("QB statline: passing line",
      line.get("Pass Yds") == 298 and line.get("Pass TD") == 3
      and line.get("Cmp") == 26 and line.get("Pass Att") == 38)
check("QB statline: rushing line",
      line.get("Rush Yds") == 41 and line.get("Carries") == 6
      and line.get("Rush TD") == 1)
cook = apisports.af_player_statline(by_name["James Cook"])
check("RB statline: rushing + receiving lines",
      cook.get("Rush Yds") == 88 and cook.get("Carries") == 17
      and cook.get("Rec Yds") == 25 and cook.get("Rec") == 3
      and cook.get("Targets") == 4)
kelce = apisports.af_player_statline(by_name["Travis Kelce"])
check("WR/TE statline: receiving line",
      kelce.get("Rec Yds") == 71 and kelce.get("Rec") == 7
      and kelce.get("Rec TD") == 1 and kelce.get("Targets") == 9)

# ---------------------------------------------------------------------------
# 3. Flat shape passes through untouched (props/history path input).
# ---------------------------------------------------------------------------
flat = [{"player": {"id": 1, "name": "Flat Example"},
         "team": {"id": 12, "name": "Kansas City Chiefs"},
         "passing": {"yards": 100, "touchdowns": 1,
                     "completions": 9, "attempts": 12}}]
out = apisports.af_game_player_entries(flat)
check("flat entries pass through unchanged", out == flat)
check("garbage in -> nothing out, no crash",
      apisports.af_game_player_entries(None) == []
      and apisports.af_game_player_entries([{"x": 1}, "junk"]) == [])

# ---------------------------------------------------------------------------
# 4. Provider: live rows land where the template reads them, through
#    the real game() enrichment path.
# ---------------------------------------------------------------------------
af_env = load("fixture_american_football_games.json")
# Same pin as check_mapping.py: the fixture is a game live RIGHT
# NOW, so its kickoff is an hour ago whenever this suite runs —
# otherwise the mapper's stale-live guard (correctly) demotes it.
af_env["response"][0]["game"]["date"]["timestamp"] = int(time.time()) - 3600
g, meta = apisports.map_af_game(af_env["response"][0], "NFL")
check("fixture game is the live BUF @ KC game",
      g["status"] == "live" and meta["home_id"] == 12
      and meta["away_id"] == 20)

fp = provider.FootballProvider([], "fake-key", [])
client = fp._af()


def fake_get(path, params=None, ttl=0):
    if path == "/games/statistics/players":
        return GROUPED_BOX
    return None


client.get = fake_get
fp._slate = [g]
fp._meta = {g["id"]: meta}
import time as _time
fp._slate_at = _time.time()
g2 = fp.game(g["id"])
check("game() enrichment attaches live_players", "live_players" in g2)
lp = g2["live_players"]
kc_rows = lp["home"]["rows"]
buf_rows = lp["away"]["rows"]
check("both teams present with team names",
      lp["home"]["team"] == "Kansas City Chiefs"
      and lp["away"]["team"] == "Buffalo Bills")
check("passer sorted first for KC", kc_rows[0]["name"] == "Patrick Mahomes")
m = kc_rows[0]
check("QB row: passing yards front and center",
      m["pass"] == "298" and m["pass_sub"] == "26/38 · 3 TD")
check("QB row: rushing yards + carries/TD sub-line",
      m["rush"] == "41" and m["rush_sub"] == "6 car · 1 TD")
check("QB row: no receiving line -> None (template shows a dash)",
      m["rec"] is None)
kelce_row = next(r for r in kc_rows if r["name"] == "Travis Kelce")
check("TE row: receiving yards + rec/tgt/TD sub-line",
      kelce_row["rec"] == "71"
      and kelce_row["rec_sub"] == "7 rec · 9 tgt · 1 TD")
cook_row = next(r for r in buf_rows if r["name"] == "James Cook")
check("RB row: rushing AND receiving yards both land",
      cook_row["rush"] == "88" and cook_row["rush_sub"] == "17 car · 1 TD"
      and cook_row["rec"] == "25"
      and cook_row["rec_sub"] == "3 rec · 4 tgt")
check("BUF passer first too", buf_rows[0]["name"] == "Josh Allen"
      and buf_rows[0]["pass"] == "312")

# ---------------------------------------------------------------------------
# 5. Fallbacks: upcoming game, failed fetch, and the "game"-param
#    second chance.
# ---------------------------------------------------------------------------
upcoming = dict(g, status="upcoming")
check("upcoming game -> no live lines, no fetch needed",
      fp._fetch_live_players(upcoming, meta) is None)

fp2 = provider.FootballProvider([], "fake-key", [])
client2 = fp2._af()
client2.get = lambda path, params=None, ttl=0: None
check("failed fetch -> None, page renders as before",
      fp2._fetch_live_players(g, meta) is None)

fp3 = provider.FootballProvider([], "fake-key", [])
client3 = fp3._af()


def picky_get(path, params=None, ttl=0):
    if path == "/games/statistics/players":
        if (params or {}).get("id") is not None:
            return None  # pretend "id" is rejected...
        return GROUPED_BOX  # ...but "game" answers
    return None


client3.get = picky_get
lp3 = fp3._fetch_live_players(g, meta)
check('"game" param fallback rescues the section',
      lp3 is not None and lp3["home"]["rows"][0]["pass"] == "298")

print(f"\nAll {len(CHECKS)} live-player checks passed.")
