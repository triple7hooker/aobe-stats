#!/usr/bin/env python3
"""
AOBE Stats — real-data mapping check (no API key needed).

Runs the API-Sports mapping functions in apisports.py against fixture
payloads shaped like the documented responses, and asserts the
normalized output carries every field the templates consume.

Fixture provenance:
- fixture_american_football_games.json — API-American-Football /games
  entry: identity wrapped under "game", quarter scores, status shorts
  (NS/Q1-Q4/OT/HT/FT) and league ids (NFL = 1) per the API-NFL docs at
  api-sports.io/documentation/nfl/v1. Team objects carry no "code",
  exercising the NFL_CODES fallback. The "timer" field is an
  UNVERIFIED assumption (see apisports.py docstring).
- fixture_nba_games.json — API-NBA v2 /games entry in the widely
  mirrored v2 shape (teams carry "code"; scores carry "points";
  status.short is the 1/2/3 status code; periods.current is the
  quarter). The v2 docs page is JS-rendered, so this shape is
  UNVERIFIED against the vendor's own example.
- fixture_american_football_player_statistics.json —
  /players/statistics entries with the documented box-score groups
  (passing / rushing / receiving, each figure a number). Whether the
  endpoint returns per-game entries like these (vs season aggregates)
  is UNVERIFIED; the provider handles both.
- The NBA team-statistics payload and the odds payload below are
  inline, in the documented shapes (v2 team statistics = a list
  holding one counting-stat dict per team; odds = bookmakers -> bets
  -> values, with value-label formats an UNVERIFIED assumption).

Run:  venv/bin/python tests/check_mapping.py
"""

import io
import json
import os
import sys
import tempfile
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


# ---------------------------------------------------------------------------
# 1. API-American-Football games mapping
# ---------------------------------------------------------------------------
af_env = load("fixture_american_football_games.json")
# The fixture is a game live RIGHT NOW (Q3): pin its kickoff to an
# hour ago so the stale-live guard in the mapper sees a plausible
# in-progress game whenever this suite runs.
af_env["response"][0]["game"]["date"]["timestamp"] = int(time.time()) - 3600
pair = apisports.map_af_game(af_env["response"][0], "NFL")
check("AF game maps", pair is not None)
g, meta = pair
check("AF teams", g["home"] == "Kansas City Chiefs" and g["away"] == "Buffalo Bills")
check("AF abbrs from code table (payload has no code)",
      g["home_abbr"] == "KC" and g["away_abbr"] == "BUF")
check("AF scores", g["home_score"] == 21 and g["away_score"] == 17)
check("AF status live", g["status"] == "live")
check("AF detail", g["detail"] == "Q3 · 5:32")
check("AF league/sport", g["league"] == "NFL" and g["sport"] == "football")
check("AF template fields present",
      all(k in g for k in ("id", "spread_open", "spread_now", "total_open",
                           "total_now", "stats", "injuries"))
      and set(g["stats"]) == {"away", "home"})
check("AF meta", meta["home_id"] == 12 and meta["away_id"] == 20
      and meta["league_id"] == 1 and meta["season"] == 2026)

# ---------------------------------------------------------------------------
# 2. API-NBA v2 games mapping
# ---------------------------------------------------------------------------
nba_env = load("fixture_nba_games.json")
pair = apisports.map_nba_game(nba_env["response"][0])
check("NBA game maps", pair is not None)
g2, meta2 = pair
check("NBA teams", g2["home"] == "Denver Nuggets" and g2["away"] == "Phoenix Suns")
check("NBA abbrs from payload code", g2["home_abbr"] == "DEN" and g2["away_abbr"] == "PHX")
check("NBA scores", g2["home_score"] == 109 and g2["away_score"] == 104)
check("NBA status/detail", g2["status"] == "live" and g2["detail"] == "Q4 · 3:41")
check("NBA Denver date (02:00Z = Dec 10 in Denver)",
      meta2["denver_date"] == "2026-12-10")

# ---------------------------------------------------------------------------
# 3. API-NBA v2 team statistics -> stat cards (inline documented shape)
# ---------------------------------------------------------------------------
NBA_TEAM_STATS = [
    {"team": {"id": 120, "name": "Denver Nuggets", "code": "DEN"},
     "statistics": [{"fastBreakPoints": 14, "pointsInPaint": 52,
                     "biggestLead": 11, "secondChancePoints": 12,
                     "pointsOffTurnovers": 18, "longestRun": 10,
                     "fgm": 40, "fga": 84, "fgp": "47.6",
                     "ftm": 18, "fta": 22, "ftp": "81.8",
                     "tpm": 11, "tpa": 30, "tpp": "36.7",
                     "offReb": 12, "defReb": 32, "totReb": 44,
                     "assists": 28, "pFouls": 19, "steals": 8,
                     "turnovers": 12, "blocks": 5, "plusMinus": "5"}]},
    {"team": {"id": 135, "name": "Phoenix Suns", "code": "PHX"},
     "statistics": [{"fastBreakPoints": 9, "pointsInPaint": 44,
                     "biggestLead": 6, "secondChancePoints": 8,
                     "pointsOffTurnovers": 11, "longestRun": 8,
                     "fgm": 38, "fga": 86, "fgp": "44.2",
                     "ftm": 14, "fta": 18, "ftp": "77.8",
                     "tpm": 10, "tpa": 32, "tpp": "31.3",
                     "offReb": 9, "defReb": 30, "totReb": 39,
                     "assists": 24, "pFouls": 20, "steals": 6,
                     "turnovers": 14, "blocks": 4, "plusMinus": "-5"}]},
]
minutes = apisports.nba_minutes_elapsed(meta2)
stats = apisports.map_nba_team_stats(NBA_TEAM_STATS, "DEN", "PHX", 109, 104, minutes)
check("NBA team stats map", stats is not None)
check("NBA stat cards identical keys both sides",
      set(stats["away"]) == set(stats["home"]))
check("NBA stat cards are the mock labels",
      set(stats["home"]) == {"Pace", "Off Rating", "Def Rating", "eFG%",
                             "Turnover %", "Off Reb %"})
check("NBA derived eFG% DEN = (40 + 0.5*11) / 84", stats["home"]["eFG%"] == "54.2%")
check("NBA derived Pace DEN", stats["home"]["Pace"] == "101.5")
check("NBA derived Off Rating DEN = 100*109/93.68",
      stats["home"]["Off Rating"] == "116.4")

# ---------------------------------------------------------------------------
# 4. Odds parsing: game lines + player prop lines (inline, assumed labels)
# ---------------------------------------------------------------------------
ODDS = [{
    "league": {"id": 1, "name": "NFL", "season": 2026},
    "game": {"id": 16001},
    "bookmakers": [{
        "id": 4, "name": "Bet365",
        "bets": [
            {"id": 2, "name": "Asian Handicap", "values": [
                {"value": "Home -3.5", "odd": "1.91"},
                {"value": "Away +3.5", "odd": "1.91"}]},
            {"id": 3, "name": "Over/Under", "values": [
                {"value": "Over 47.5", "odd": "1.90"},
                {"value": "Under 47.5", "odd": "1.90"}]},
            {"id": 91, "name": "Player Passing Yards", "values": [
                {"value": "Patrick Mahomes Over 274.5", "odd": "1.87"},
                {"value": "Patrick Mahomes Under 274.5", "odd": "1.87"},
                {"value": "Josh Allen Over 261.5", "odd": "1.87"}]},
        ]}],
}]
spread, total = apisports.parse_soccer_style_lines(ODDS)
check("odds spread/total (home perspective)", spread == -3.5 and total == 47.5)
prop_lines = apisports.parse_player_prop_lines(ODDS)
check("player prop lines parsed",
      prop_lines.get("patrick-mahomes") == [("Passing Yards", "Pass Yds", 274.5)]
      and prop_lines.get("josh-allen") == [("Passing Yards", "Pass Yds", 261.5)])

# ---------------------------------------------------------------------------
# 5. Player statistics fixture -> statline, log, prop with hit rate
# ---------------------------------------------------------------------------
ps_env = load("fixture_american_football_player_statistics.json")
first = apisports.af_player_statline(ps_env["response"][0])
check("AF player statline", first.get("Pass Yds") == 250
      and first.get("Rush Yds") == 28)

BOX = [
    {"player": {"id": 842, "name": "Patrick Mahomes"},
     "team": {"id": 12, "name": "Kansas City Chiefs"},
     "passing": {"completions": 26, "attempts": 38, "yards": 298,
                 "touchdowns": 3, "interceptions": 0},
     "rushing": {"carries": 6, "yards": 41, "touchdowns": 1},
     "receiving": {"receptions": 0, "yards": 0, "touchdowns": 0, "targets": 0}},
    {"player": {"id": 901, "name": "Travis Kelce"},
     "team": {"id": 12, "name": "Kansas City Chiefs"},
     "receiving": {"receptions": 7, "yards": 71, "touchdowns": 1, "targets": 9}},
    {"player": {"id": 730, "name": "Josh Allen"},
     "team": {"id": 20, "name": "Buffalo Bills"},
     "passing": {"completions": 25, "attempts": 37, "yards": 312,
                 "touchdowns": 2, "interceptions": 1},
     "rushing": {"carries": 8, "yards": 48, "touchdowns": 1}},
]

fp = provider.FootballProvider([], "fake-key", [])
client = fp._af()


def fake_get(path, params=None, ttl=0):
    if path == "/games/statistics/players":
        return BOX
    if path == "/players/statistics":
        return ps_env["response"] if (params or {}).get("player") == 842 else []
    if path == "/odds":
        return ODDS
    return None


client.get = fake_get
players = fp._fetch_players(g, meta)
check("only players with real history survive", len(players) == 1)
mahomes = players[0]
check("player name/team", mahomes["name"] == "Patrick Mahomes"
      and mahomes["team"] == "Kansas City Chiefs"
      and mahomes["team_abbr"] == "KC")
check("player position inferred QB", mahomes["position"] == "QB")
check("player season average", mahomes["season"].get("Pass Yds") == "278.6")
check("player log is last-10, newest first",
      len(mahomes["log"]) == 5
      and mahomes["log"][0]["stats"]["Pass Yds"] == 298
      and mahomes["log"][0]["date"] == "Dec 6")
check("player log columns", "Pass Yds" in mahomes["log_columns"])
check("player has exactly one prop", len(mahomes["props"]) == 1)
prop = mahomes["props"][0]
check("prop line + hit rate computed from the log",
      prop["market"] == "Passing Yards" and prop["stat"] == "Pass Yds"
      and prop["line"] == 274.5 and prop["hits"] == 3 and prop["of"] == 5
      and prop["l10_avg"] == "278.6" and prop["featured"] is True)
check("player matchup/game link", mahomes["matchup"] == "BUF @ KC"
      and mahomes["game_id"] == 16001)

# ---------------------------------------------------------------------------
# 6. Client: cache, request counter, errors-inside-200 handling
# ---------------------------------------------------------------------------
calls = {"n": 0}
payload = {"current": af_env}


class FakeResp:
    def __init__(self, data):
        self._buf = io.BytesIO(json.dumps(data).encode())

    def read(self):
        return self._buf.read()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def fake_urlopen(req, timeout=None):
    calls["n"] += 1
    return FakeResp(payload["current"])


orig_urlopen = apisports.urllib.request.urlopen
apisports.urllib.request.urlopen = fake_urlopen
try:
    c = apisports.ApiSportsClient("test", "https://example.invalid", "k")
    r1 = c.get("/games", {"league": 1}, ttl=60)
    r2 = c.get("/games", {"league": 1}, ttl=60)
    check("client returns response list", isinstance(r1, list) and len(r1) == 1)
    check("client cache serves the repeat call", r2 == r1 and calls["n"] == 1)
    check("client request counter", c.requests_today() == 1)
    payload["current"] = {"get": "odds", "parameters": {}, "results": 0,
                          "errors": {"token": "Invalid API key"}, "response": []}
    r3 = c.get("/odds", {"game": 1}, ttl=60)
    check("client treats envelope errors as failure", r3 is None)
    check("client counted the failed call too", c.requests_today() == 2)
finally:
    apisports.urllib.request.urlopen = orig_urlopen

# ---------------------------------------------------------------------------
# 7. Line snapshots: open = first point, now = last point
# ---------------------------------------------------------------------------
with tempfile.TemporaryDirectory() as tmp:
    orig_path = apisports.SNAPSHOT_PATH
    apisports.SNAPSHOT_PATH = os.path.join(tmp, "snaps.json")
    try:
        apisports.record_line_snapshot(16001, "NFL", -2.5, 46.5)
        apisports.record_line_snapshot(16001, "NFL", -2.5, 46.5)  # no change
        apisports.record_line_snapshot(16001, "NFL", -3.5, 47.5)
        opened = apisports.line_open_now(16001)
        check("snapshot open/now", opened is not None
              and opened[0] == -2.5 and opened[1] == 46.5
              and opened[2] == -3.5 and opened[3] == 47.5)
        check("snapshot history holds both points", len(opened[4]) == 2)
        check("no snapshots -> None", apisports.line_open_now(99999) is None)
    finally:
        apisports.SNAPSHOT_PATH = orig_path

# ---------------------------------------------------------------------------
# 8. No key and no fixture flag: the launch leagues serve NOTHING —
# never the mock slate (Dec 11, 2026 honesty fix). With the fixture
# flag on (local tests only), the mock slate is served as before.
# ---------------------------------------------------------------------------
os.environ.pop("AOBE_ALLOW_MOCK", None)
p = provider.get_provider()
games = p.todays_games()
LAUNCH = ("NFL", "NCAAF", "NBA", "NCAAB", "WNBA")
check("no mock games served without a key",
      not any(g["league"] in LAUNCH for g in games))
check("no mock player resolves without a key",
      p.player("josh-allen") is None)
check("no mock featured props without a key",
      len(p.featured_props()) == 0)

os.environ["AOBE_ALLOW_MOCK"] = "1"
p = provider.get_provider()
games = p.todays_games()
check("mock slate still served in fixture mode", len(games) == 12)
check("mock player still resolves", p.player("josh-allen")["name"] == "Josh Allen")
check("mock featured props still served", len(p.featured_props()) == 6)
os.environ.pop("AOBE_ALLOW_MOCK", None)

print(f"\nAll {len(CHECKS)} checks passed.")
