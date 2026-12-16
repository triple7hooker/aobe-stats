#!/usr/bin/env python3
"""
AOBE Stats — Tonight board check (no API key needed).

Dec 16, 2026: the home board stood empty in the middle of the day
while real games were hours away — a restart / spent fetch budget
leaves the in-memory slate with nothing, and daytime visitors (and
sponsor prospects) landed on a bare page. The Tonight board is the
fallback: persisted upcoming fixtures (matchups + Denver start
times, clickable into their game pages), season numbers only where
the corrected pipeline has already cached them, never a score and
never a live label on a game that has not started.

This suite pins:
1. The football fixture path carries a POSTSEASON/bowl payload:
   a raw API-American-Football response shaped like tonight's bowl
   game (South Alabama vs Fresno State, Wed Dec 16, 2026, 5:30 PM
   Denver) maps through FootballProvider._fetch_slate as an
   upcoming NCAAF game — no week/stage filter anywhere in the path.
2. With the live board empty and persisted fixtures present, home
   renders the Tonight board: the bowl game with "5:30 PM",
   both teams, a /game/<id> link, and NO score; a basketball game
   whose pregame shell is cached renders its Season numbers; a
   game with no cached numbers renders cleanly without them.
3. When today's fixtures have all tipped, the board shows the
   next day labeled "Tomorrow — Thu Dec 17".
4. With live games present, home output is the live board and the
   Tonight board does not appear.
5. With NO persisted fixtures, home renders a clean page (200, no
   Tonight board, no fake games).
6. A persisted fixture's game page resolves through the provider
   (the Tonight link target): provider.game() serves the fixture
   and registers its meta.

Run: python3 tests/check_tonight_board.py
"""

import os
import sys
import tempfile
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

_TMP = tempfile.mkdtemp(prefix="aobe-tonight-")
os.environ.pop("TURSO_DATABASE_URL", None)
os.environ.pop("TURSO_AUTH_TOKEN", None)
os.environ["AOBE_GUARD_STATE_DB"] = os.path.join(_TMP, "guard.db")
os.environ.pop("AOBE_ALLOW_MOCK", None)
os.environ.pop("API_SPORTS_KEY", None)
os.environ.pop("MAINTENANCE_MODE", None)

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import apisports  # noqa: E402
import provider as providermod  # noqa: E402

DENVER = ZoneInfo("America/Denver")
FAILURES = []


def check(name, cond):
    print(("PASS " if cond else "FAIL ") + name)
    if not cond:
        FAILURES.append(name)


def denver_ts(day_offset, hour, minute=0):
    day = datetime.now(DENVER).date() + timedelta(days=day_offset)
    return datetime(day.year, day.month, day.day, hour, minute,
                    tzinfo=DENVER).timestamp()


BOWL_ID = 9916301
NBA_ID = 9916302
TOMORROW_ID = 9916303

# ---------------------------------------------------------------------------
# 1. The bowl payload through the football fixture path.
# ---------------------------------------------------------------------------

BOWL_RAW = {
    "game": {
        "id": BOWL_ID,
        "stage": "Postseason",
        "week": "Bowl",
        "date": {"date": "2026-12-16", "time": "17:30",
                 "timestamp": int(denver_ts(0, 17, 30)),
                 "timezone": "America/Denver"},
        "status": {"long": "Not Started", "short": "NS",
                   "timer": None},
        "venue": {"id": 0, "name": "Hancock Whitney Stadium",
                  "city": "Mobile"},
    },
    "league": {"id": 2, "name": "NCAA", "season": 2026,
               "country": {"code": "US", "name": "USA"}},
    "scores": {"away": {"total": None}, "home": {"total": None}},
    "teams": {
        "away": {"id": 0, "name": "Fresno State"},
        "home": {"id": 0, "name": "South Alabama"},
    },
}


class FakeAFClient:
    """Answers /games the way the vendor would for Denver today:
    the bowl game for the NCAA league, nothing for the NFL."""

    def __init__(self):
        self.calls = []

    def get(self, path, params=None, ttl=None):
        self.calls.append((path, dict(params or {})))
        if (params or {}).get("league") == 2:
            return [BOWL_RAW]
        return []

    def requests_today(self):
        return 0


fp = providermod.FootballProvider([], "fake-key")
fp._clients["american-football"] = FakeAFClient()
built = fp._fetch_slate()
games, meta = built if built else ([], {})
bowl = next((g for g in games if g["id"] == BOWL_ID), None)
check("bowl payload reaches the football slate", bowl is not None)
if bowl:
    check("bowl game is upcoming, never scored",
          bowl["status"] == "upcoming"
          and bowl["away_score"] is None
          and bowl["home_score"] is None)
    check("bowl teams mapped (Fresno State @ South Alabama)",
          bowl["away"] == "Fresno State"
          and bowl["home"] == "South Alabama"
          and bowl["league"] == "NCAAF")
    check("bowl start is 5:30 PM Denver today",
          bowl["start_ts"] == denver_ts(0, 17, 30))
    check("bowl meta registered for its game page",
          meta.get(BOWL_ID, {}).get("api") == "af")

# ---------------------------------------------------------------------------
# 2-5. Home rendering against persisted fixtures.
# ---------------------------------------------------------------------------

import app as appmod  # noqa: E402

prov = appmod.provider


def fixture_game(gid, league, sport, away, home, ts):
    return {
        "id": gid, "league": league, "sport": sport,
        "away": away, "away_abbr": "", "home": home, "home_abbr": "",
        "status": "upcoming", "detail": "",
        "away_score": None, "home_score": None,
        "spread_open": 0.0, "spread_now": 0.0,
        "total_open": 0.0, "total_now": 0.0,
        "stats": {"away": {}, "home": {}}, "injuries": [],
        "start_ts": ts,
    }


def fixture_meta(api, league_id, season, home_id, away_id):
    return {"api": api, "league_id": league_id, "season": season,
            "home_id": home_id, "away_id": away_id}


bowl_game = fixture_game(BOWL_ID, "NCAAF", "football",
                         "Fresno State", "South Alabama",
                         denver_ts(0, 17, 30))
nba_game = fixture_game(NBA_ID, "NBA", "basketball",
                        "Denver Nuggets", "Phoenix Suns",
                        denver_ts(0, 19, 0))
apisports.save_fixtures("football", [
    {"game": bowl_game,
     "meta": fixture_meta("af", 2, 2026, 0, 0)}])
apisports.save_fixtures("basketball", [
    {"game": nba_game,
     "meta": fixture_meta("bb", 12, "2026-2027", 0, 0)}])

# The NBA game's Season numbers, cached exactly the way the game
# page's pregame build leaves them; the bowl game has none.
shell = {"team_form": {"rows": [
    {"label": "Season", "away_pf": "110.2", "away_pa": "108.4",
     "home_pf": "115.6", "home_pa": "109.9"}]}}
bb = prov.providers["basketball"]
bb._pregame_cache[NBA_ID] = (0.0, shell)

client = appmod.app.test_client()
body = client.get("/").get_data(as_text=True)
check("empty board + fixtures -> Tonight board renders",
      "Tonight" in body)
check("bowl matchup on the board with both teams",
      "Fresno State" in body and "South Alabama" in body)
check("bowl start shown as 5:30 PM MT",
      "Upcoming · 5:30 PM MT" in body)
check("bowl card links to its game page",
      f'href="/game/{BOWL_ID}"' in body)
check("no score shown for an unplayed game",
      "Fresno State</span>\n      <span class=\"score\">" not in body
      and f'href="/game/{BOWL_ID}"' in body)
check("cached Season numbers render for the NBA game",
      "110.2 scored · 108.4 allowed per game" in body
      and "115.6 scored · 109.9 allowed per game" in body)
check("bowl game renders cleanly with NO numbers block",
      "scored ·" not in body.split(f"/game/{BOWL_ID}")[1]
      .split("/game/")[0])

# 3. Today's games all tipped -> tomorrow's slate, labeled.
tomorrow_game = fixture_game(TOMORROW_ID, "NBA", "basketball",
                             "Boston Celtics", "New York Knicks",
                             denver_ts(1, 18, 0))
for sp in prov.providers.values():
    if hasattr(sp, "_fixtures"):
        sp._fixtures = {}
prov.providers["basketball"]._fixtures = {
    TOMORROW_ID: (tomorrow_game,
                  fixture_meta("bb", 12, "2026-2027", 0, 0))}
body = client.get("/").get_data(as_text=True)
check("tipped today -> Tomorrow board with day + date label",
      "Tomorrow — Thu Dec 17" in body
      and "Boston Celtics" in body
      and "Fresno State" not in body)

# 4. Live games present -> the live board, no Tonight fallback.
for sp in prov.providers.values():
    if hasattr(sp, "_fixtures"):
        sp._fixtures = {}
live_game = dict(prov.providers["basketball"]._mock_games[0])
live_game["status"] = "live"
orig_todays = prov.todays_games
prov.todays_games = lambda: [live_game]
try:
    body = client.get("/").get_data(as_text=True)
finally:
    prov.todays_games = orig_todays
check("live games present -> live board renders, Tonight absent",
      live_game["away"] in body and "Tonight" not in body)

# 5. No fixtures at all -> clean page, no Tonight, no fake games.
body = client.get("/").get_data(as_text=True)
check("no fixtures -> clean 200 page, no Tonight board",
      "Tonight" not in body and "South Alabama" not in body
      and "Boston Celtics" not in body)

# 6. The bowl fixture's game page resolves through the provider.
fp2 = prov.providers["football"]
fp2.api_key = "fake-key"
fp2._slate, fp2._slate_at = [], __import__("time").time()
fp2._enrich = lambda g: None
fp2._fixtures = {BOWL_ID: (bowl_game,
                           fixture_meta("af", 2, 2026, 0, 0))}
g = fp2.game(BOWL_ID)
check("persisted bowl fixture serves its game page",
      g is not None and g["away"] == "Fresno State"
      and g["home"] == "South Alabama"
      and fp2._meta.get(BOWL_ID, {}).get("api") == "af")

print()
if FAILURES:
    print(f"{len(FAILURES)} FAILURE(S): " + "; ".join(FAILURES))
    sys.exit(1)
print("ALL TONIGHT BOARD CHECKS PASSED")
