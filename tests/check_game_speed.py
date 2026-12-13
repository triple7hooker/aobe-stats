#!/usr/bin/env python3
"""
AOBE Stats — game-page speed check (no real API key needed).

The cold game page used to take 20-30 seconds in production:
every upstream call behind it — team stats, odds, the props
layer's per-player history chains, the pre-game windows' team
crawls and season logs — ran SERIALLY on the request thread
(measured Dec 12, 2026: 28 calls, 8.4s at a modeled 0.3s/call,
89% of it in players_for_game). The fix, guarded here:

- the independent chains run in parallel on provider's shared
  fetch pool (same calls, same order, same content — just not
  one after another), and the client's per-key locks keep twin
  requests for the same call from paying twice;
- in the serving app (AOBE_WARM_LIVE=1), a background warmer
  builds live games' detail layers as part of slate polling, so
  a click is served from the caches with zero upstream calls.

The transport is a fake urlopen with a fixed 0.2s latency per
call; the real ApiSportsClient (cache, budget, key locks) and
the real provider code run against it. The history endpoints
answer thin (2 games: enough for a Season window, never the
3-game history bar), so every player build falls through all
four endpoint spellings into the box-score crawl — the expensive
real-world shape. A serial build of the players layer alone
would take 25 calls x 0.2s = 5.0s here; the assertions sit far
under that and far over the parallel build's ~1.2s.

Run:  venv/bin/python tests/check_game_speed.py
"""

import io
import json
import os
import sys
import threading
import time
import urllib.parse
import urllib.request

os.environ.pop("API_SPORTS_KEY", None)
os.environ.pop("AOBE_ALLOW_MOCK", None)   # the warmer must be testable
os.environ.pop("AOBE_WARM_LIVE", None)    # scenario 1: warmer off
os.environ.pop("TURSO_DATABASE_URL", None)
os.environ.pop("TURSO_AUTH_TOKEN", None)
os.environ.pop("AOBE_GUARD_STATE_DB", None)
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import apisports  # noqa: E402
import provider  # noqa: E402

CHECKS = []


def check(label, cond):
    CHECKS.append((label, bool(cond)))
    print(("PASS" if cond else "FAIL"), "-", label)
    if not cond:
        raise AssertionError(label)


LAT = 0.2
HERE = os.path.dirname(os.path.abspath(__file__))
BOX = json.load(open(os.path.join(
    HERE, "fixture_basketball_box_score.json")))["response"]

CALLS = {}
CALL_LOCK = threading.Lock()


def note(path):
    with CALL_LOCK:
        CALLS[path] = CALLS.get(path, 0) + 1


def total_calls():
    with CALL_LOCK:
        return sum(CALLS.values())


def reset_calls():
    with CALL_LOCK:
        CALLS.clear()


NOW = int(time.time())
RAW_GAME = {
    "id": 535001, "timestamp": NOW - 3600,
    "status": {"short": "Q3", "long": "Quarter 3"},
    "league": {"id": 12, "name": "NBA", "season": "2025-2026"},
    "teams": {"home": {"id": 145, "name": "Denver Nuggets", "code": "DEN"},
              "away": {"id": 150, "name": "Phoenix Suns", "code": "PHX"}},
    "scores": {"home": {"total": 78}, "away": {"total": 74}},
}
DEN = {"id": 145, "name": "Denver Nuggets", "code": "DEN"}
PHX = {"id": 150, "name": "Phoenix Suns", "code": "PHX"}
LAL = {"id": 151, "name": "Los Angeles Lakers", "code": "LAL"}


def _team_game(gid, home, away):
    return {"id": gid, "timestamp": NOW - 86400 * 3,
            "status": {"short": "FT", "long": "Finished"},
            "teams": {"home": home, "away": away},
            "scores": {"home": {"total": 110}, "away": {"total": 104}}}


TEAM_GAMES = [_team_game(8001, DEN, LAL), _team_game(8002, PHX, DEN),
              _team_game(8003, DEN, PHX)]
NAMES = {1001: ("Jamal Murray", 145), 1002: ("Nikola Jokic", 145),
         1003: ("Unused Bench", 145), 2001: ("Devin Booker", 150),
         2002: ("Bench Wing", 150)}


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


CRAWL_BOXES = {
    8001: [bb_entry(8001, 145, 1001, "Jamal Murray", 26, 6, 9, 4),
           bb_entry(8001, 145, 1002, "Nikola Jokic", 24, 12, 8, 2),
           bb_entry(8001, 150, 2001, "Devin Booker", 27, 4, 6, 3)],
    8002: [bb_entry(8002, 145, 1001, "Jamal Murray", 18, 3, 5, 1),
           bb_entry(8002, 145, 1002, "Nikola Jokic", 22, 11, 9, 1),
           bb_entry(8002, 150, 2001, "Devin Booker", 25, 5, 7, 2)],
    8003: [bb_entry(8003, 145, 1001, "Jamal Murray", 22, 4, 7, 2),
           bb_entry(8003, 145, 1002, "Nikola Jokic", 26, 13, 10, 3),
           bb_entry(8003, 150, 2001, "Devin Booker", 29, 6, 5, 4)],
}
ODDS = [{
    "league": {"id": 12, "name": "NBA", "season": "2025-2026"},
    "game": {"id": 535001},
    "bookmakers": [{"id": 4, "name": "Bet365", "bets": [
        {"id": 31, "name": "Player Points", "values": [
            {"value": "Nikola Jokic Over 27.5", "odd": "1.87"},
            {"value": "Nikola Jokic Under 27.5", "odd": "1.87"},
            {"value": "Jamal Murray Over 21.5", "odd": "1.87"}]}]}],
}]


def thin_history(pid):
    name, tid = NAMES.get(pid, ("Player %s" % pid, 145))
    return [bb_entry(8001, tid, pid, name, 20, 5, 5, 2),
            bb_entry(8002, tid, pid, name, 22, 6, 6, 2)]


class FakeResp:
    def __init__(self, payload):
        self._buf = io.BytesIO(json.dumps(payload).encode())

    def read(self):
        return self._buf.read()

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def fake_urlopen(req, timeout=None):
    time.sleep(LAT)
    url = urllib.parse.urlparse(req.full_url)
    path = url.path
    q = dict(urllib.parse.parse_qsl(url.query))
    note(path)
    resp = []
    if path == "/games":
        if "team" in q:
            resp = TEAM_GAMES
        elif q.get("league") == "12":
            resp = [RAW_GAME]
    elif path == "/games/statistics/players":
        if "season" in q:
            resp = thin_history(int(q.get("id") or q.get("player") or 0))
        else:
            gid = int(q.get("id") or q.get("game") or 0)
            resp = BOX if gid == 535001 else CRAWL_BOXES.get(gid, [])
    elif path == "/players/statistics":
        resp = thin_history(int(q.get("id") or q.get("player") or 0))
    elif path == "/odds":
        resp = ODDS
    return FakeResp({"errors": [], "results": len(resp), "response": resp})


orig_urlopen = urllib.request.urlopen
urllib.request.urlopen = fake_urlopen
try:
    # ------------------------------------------------------------------
    # Scenario 1: cold click, warmer off — parallel build.
    # ------------------------------------------------------------------
    bp = provider.BasketballProvider([], "fake-key", [])
    bp.todays_games()  # slate first (the board always precedes a click)
    reset_calls()

    t0 = time.time()
    g = bp.game(535001)
    t_game = time.time() - t0
    reset_calls()
    t0 = time.time()
    players = bp.players_for_game(535001)
    t_players = time.time() - t0
    n_players = total_calls()
    reset_calls()
    t0 = time.time()
    pre = bp.pregame(535001)
    t_pre = time.time() - t0

    check("cold click: game page game is the live fixture game",
          g is not None and g["status"] == "live"
          and g["home"] == "Denver Nuggets")
    check("cold click: Live Player Stats present from the box score",
          bool(g.get("live_players")))
    check(f"cold click: enrich fast ({t_game:.2f}s < 1.0s)",
          t_game < 1.0)
    check(f"cold click: players layer parallel ({t_players:.2f}s "
          f"< 3.0s; serial floor is 5.0s)", t_players < 3.0)
    check("cold click: parallel build made the serial call count "
          "(no duplicate fetches)", 20 <= n_players <= 25)
    check("cold click: exactly the three history-backed players "
          "built, all from this game",
          sorted(p["name"] for p in players)
          == ["Devin Booker", "Jamal Murray", "Nikola Jokic"]
          and all(p["game_id"] == 535001 for p in players))
    check(f"cold click: total {t_game + t_players + t_pre:.2f}s < 4.0s",
          t_game + t_players + t_pre < 4.0)
    check("cold click: pregame windows built for both teams",
          pre is not None and len(pre.get("teams", [])) == 2)

    # Warm repeat: everything from caches, zero upstream calls.
    reset_calls()
    t0 = time.time()
    bp.game(535001)
    bp.players_for_game(535001)
    bp.pregame(535001)
    check("warm click: zero upstream calls",
          total_calls() == 0)
    check(f"warm click: fast ({time.time() - t0:.2f}s < 0.5s)",
          time.time() - t0 < 0.5)

    # ------------------------------------------------------------------
    # Scenario 2: the serving app's warmer pre-builds live games.
    # ------------------------------------------------------------------
    os.environ["AOBE_WARM_LIVE"] = "1"
    bp2 = provider.BasketballProvider([], "fake-key", [])
    bp2.todays_games()  # slate build triggers the warmer
    deadline = time.time() + 30
    while time.time() < deadline:
        if not bp2._warm_busy and 535001 in bp2._player_cache \
                and 535001 in bp2._pregame_cache:
            break
        time.sleep(0.1)
    check("warmer: live game's detail layers built in background",
          535001 in bp2._player_cache and 535001 in bp2._pregame_cache)
    reset_calls()
    t0 = time.time()
    g2 = bp2.game(535001)
    players2 = bp2.players_for_game(535001)
    pre2 = bp2.pregame(535001)
    check("warmed click: zero upstream calls", total_calls() == 0)
    check(f"warmed click: instant ({time.time() - t0:.2f}s < 0.5s)",
          time.time() - t0 < 0.5)
    check("warmed click: same content as the cold build",
          sorted(p["name"] for p in players2)
          == sorted(p["name"] for p in players)
          and bool(g2.get("live_players")) and pre2 is not None)
    os.environ.pop("AOBE_WARM_LIVE", None)
finally:
    urllib.request.urlopen = orig_urlopen

print(f"\nAll {len(CHECKS)} checks passed.")
