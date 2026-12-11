#!/usr/bin/env python3
"""
AOBE Stats — My Ticket end-to-end check (no API key, no server).

Drives the Flask test client against a throwaway SQLite DB:
signed-out/free gating -> OVER/UNDER buttons render on game and
player pages (no more + My Slip, no game-level add) -> prop-line
movement shows against the first-seen snapshot -> Pro adds legs from
two different games -> the ticket numbers legs straight through in
game-start order with one combined copy text -> "Your line / Line
now" comparison -> live tracking math (unit + fixture integration)
-> legacy label/detail items still render -> backup/restore carries
the bet fields and tolerates old backups -> the schema migration
upgrades an old-format DB in place -> clear empties the ticket.

Run: venv/bin/python tests/check_slip.py
"""

import html as _html
import json
import os
import sqlite3
import sys
import tempfile

os.environ["AOBE_ALLOW_MOCK"] = "1"  # fixture mode: tests only, never prod

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import app as appmod  # noqa: E402

FAIL = []


def check(name, cond):
    print(("PASS " if cond else "FAIL ") + name)
    if not cond:
        FAIL.append(name)


def text_of(body):
    """Rendered page as a reader sees it: tags stripped, entities
    unescaped, whitespace collapsed."""
    import re
    return " ".join(_html.unescape(re.sub(r"<[^>]+>", " ", body)).split())


def use_db(tag):
    d = tempfile.mkdtemp(prefix=f"aobe-ticket-{tag}-")
    appmod.DATA_DIR = d
    appmod.DB_PATH = os.path.join(d, "app.db")
    return d


MAIN_DIR = use_db("main")
client = appmod.app.test_client()

EMAIL = "ticketcheck@example.com"
PW = "ticketcheck-pass-1"

# --- signed-out: /slip is the locked door, add bounces to the pitch ---
r = client.get("/slip")
check("signed-out /slip shows the locked door",
      r.status_code == 200 and "My Ticket is a Pro feature" in r.get_data(as_text=True))
r = client.post("/slip/add", data={"label": "X", "side": "Over",
                                   "market": "Points", "line": "9.5"})
check("signed-out add redirects to /pro pitch",
      r.status_code == 302 and "/pro?slip=1" in r.headers["Location"])
r = client.get("/ticket")
check("/ticket alias redirects to /slip",
      r.status_code == 302 and r.headers["Location"].endswith("/slip"))
r = client.get("/pro?slip=1")
check("/pro pitch names My Ticket",
      "My Ticket is a Pro feature" in r.get_data(as_text=True))
r = client.get("/")
check("signed-out nav shows My Ticket 🔒 teaser to /pro",
      r.status_code == 200
      and '<a href="/pro">My Ticket 🔒</a>' in r.get_data(as_text=True))

# --- signup (free), then free-user gating ---
r = client.post("/signup", data={"email": EMAIL, "password": PW,
                                 "password2": PW})
check("signup lands on /pro", r.status_code == 302 and "/pro" in r.headers["Location"])
r = client.post("/slip/add", data={"label": "X", "side": "Over",
                                   "market": "Points", "line": "9.5"})
check("free-user add redirects to /pro pitch",
      r.status_code == 302 and "/pro?slip=1" in r.headers["Location"])
r = client.get("/slip")
check("free-user /slip shows the locked door",
      "My Ticket is a Pro feature" in r.get_data(as_text=True))
r = client.get("/")
check("free-user nav shows My Ticket 🔒 teaser to /pro",
      r.status_code == 200
      and '<a href="/pro">My Ticket 🔒</a>' in r.get_data(as_text=True))

# --- OVER/UNDER buttons on game + player pages; the old adds are gone ---
games = appmod.provider.todays_games()
gid = games[0]["id"]  # mock game 1: Buffalo @ Kansas City, live
html = client.get(f"/game/{gid}").get_data(as_text=True)
check("game page renders OVER/UNDER prop buttons",
      "OVER 267.5" in html and "UNDER 267.5" in html
      and 'action="/slip/add"' in html)
check("game page has no + My Slip anywhere",
      "+ My Slip" not in html and "My Slip" not in html)
check("game-level add is gone", "+ My Slip — this game" not in html)
html = client.get("/player/josh-allen").get_data(as_text=True)
check("player page renders OVER/UNDER buttons",
      "OVER 267.5" in html and "UNDER 38.5" in html)
check("player page has the #props anchor", 'id="props"' in html)
check("player page has no + My Slip", "+ My Slip" not in html)

# --- prop-line movement: first render records first-seen; a seeded
#     earlier line then shows as "was ..." with a direction arrow ---
snap_path = os.path.join(MAIN_DIR, "prop_lines.json")
check("first render recorded first-seen prop lines",
      os.path.exists(snap_path))
snaps = json.load(open(snap_path))
check("first-seen keyed by game|player|stat",
      snaps.get(f"{gid}|josh-allen|Pass Yds") == [267.5])
snaps[f"{gid}|josh-allen|Pass Yds"] = 271.5
json.dump(snaps, open(snap_path, "w"))
html = client.get(f"/game/{gid}").get_data(as_text=True)
check("moved line shows 'was 271.5 ▼'", "was 271.5 ▼" in html)
check("unmoved lines show no 'was'", html.count('class="wasline"') == 1)
check("unit: first sight records silently",
      appmod._prop_move_text(999999, "unit-test", "Pts", 10.5) == "")
check("unit: later move up shows ▲",
      appmod._prop_move_text(999999, "unit-test", "Pts", 12.5)
      == "was 10.5 ▲")
check("unit: back at first-seen shows nothing",
      appmod._prop_move_text(999999, "unit-test", "Pts", 10.5) == "")
check("unit: move down shows ▼, first-seen never overwritten",
      appmod._prop_move_text(999999, "unit-test", "Pts", 8.5)
      == "was 10.5 ▼")

# --- flip Pro the way production does ---
r = client.post("/admin/member", json={"key": "Payne777", "email": EMAIL,
                                       "pro": True})
check("admin/member flips pro", r.status_code == 200 and r.get_json()["ok"])
r = client.get("/")
check("pro nav links My Ticket straight to /slip, no lock",
      r.status_code == 200
      and '<a href="/slip">My Ticket</a>' in r.get_data(as_text=True)
      and "My Ticket 🔒" not in r.get_data(as_text=True))

GAME1 = "Buffalo Bills @ Kansas City Chiefs"
GAME2 = "Las Vegas Raiders @ Denver Broncos"

# Add the LATER game first: numbering must follow the ticket's
# game-start order (live game first), straight through — one ticket.
r = client.post("/slip/add", data={
    "label": "Bo Nix", "market": "Passing Yards", "stat": "Pass Yds",
    "line": "221.5", "side": "Under", "game_id": "2",
    "player": "bo-nix", "game_label": GAME2,
    "source_url": "/game/2"})
check("pro add (game 2 leg) redirects back with confirmation",
      r.status_code == 302 and "slip_added=1" in r.headers["Location"]
      and "added_player=Bo+Nix" in r.headers["Location"]
      and "added_side=Under" in r.headers["Location"])
r = client.post("/slip/add", data={
    "label": "Josh Allen", "market": "Passing Yards", "stat": "Pass Yds",
    "line": "267.5", "side": "Over", "game_id": str(gid),
    "player": "josh-allen", "game_label": GAME1,
    "source_url": f"/game/{gid}"})
check("pro add (game 1 leg) redirects back with confirmation",
      r.status_code == 302 and "slip_added=1" in r.headers["Location"])

# The confirmation banner names the leg and points onward.
r = client.get(r.headers["Location"])
body = r.get_data(as_text=True)
check("banner names the added leg",
      "Leg added ✓" in body
      and "Josh Allen Over 267.5 Passing Yards" in body)
check("banner points onward across games",
      "Head to the board" in body and "add the next leg from another game" in body
      and "tap My Ticket" in body)

# --- the ticket: header count, global numbering in start order ---
body = client.get("/slip").get_data(as_text=True)
plain = _html.unescape(body)
check("ticket header counts legs", "My Ticket — 2 legs" in plain)
seen = text_of(body)
check("ticket carries the honesty line",
      "My Ticket — your planning ticket" in seen
      and "doesn't take bets" in seen
      and "copy it into your sportsbook app" in seen)
check("ticket carries the instruction line",
      "Tap OVER or UNDER on any player to add a leg" in seen
      and "it doesn't place a bet" in seen)
i_allen = plain.find("Josh Allen")
i_nix = plain.find("Bo Nix")
check("live game's group comes before the later game",
      -1 < i_allen < i_nix)
check("Leg 1 is the live-game leg (start order, straight through)",
      "Leg 1" in plain and plain.find("Leg 1") < i_allen < plain.find("Leg 2")
      and plain.find("Leg 2") < i_nix)
check("leg shows its bet", "Over 267.5 Passing Yards" in plain
      and "Under 221.5 Passing Yards" in plain)
check("leg shows Your line / Line now (unmoved)",
      "Your line: 267.5 · Line now: 267.5" in plain)
check("ticket has the Copy button", "Copy my ticket" in body)
check("copy text header is the ticket",
      "MY TICKET — AOBE Stats (aobestats.com)" in plain)
check("copy text is one combined ticket, numbered straight through",
      f"Leg 1: Josh Allen — Over 267.5 Passing Yards ({GAME1})" in plain
      and f"Leg 2: Bo Nix — Under 221.5 Passing Yards ({GAME2})" in plain)
check("copy text carries the honesty line",
      "AOBE Stats doesn't take bets — this ticket is for planning." in plain)

# --- live-tracking math (unit) ---
T = appmod._leg_tracking
check("unit: live Over needs the cashing total",
      T("live", 7, 9.5, "Over", "Assists")
      == "Now: 7 Assists — needs 10 for the Over")
check("unit: live Over already past the line",
      T("live", 12, 9.5, "Over", "Assists")
      == "Now: 12 Assists — over the line ✓ so far")
check("unit: live Under holding",
      T("live", 7, 9.5, "Under", "Assists")
      == "Now: 7 Assists — under the line ✓ so far")
check("unit: live Under busted for now",
      T("live", 12, 9.5, "Under", "Assists")
      == "Now: 12 Assists — over the line ✗ right now")
check("unit: final Over cashed",
      T("final", 11, 9.5, "Over", "Assists")
      == "Finished: 11 Assists — over the line ✓")
check("unit: final Over lost",
      T("final", 8, 9.5, "Over", "Assists")
      == "Finished: 8 Assists — under the line ✗")
check("unit: final Under cashed",
      T("final", 8, 9.5, "Under", "Assists")
      == "Finished: 8 Assists — under the line ✓")
check("unit: final push",
      T("final", 10, 10.0, "Over", "Assists")
      == "Finished: 10 Assists — right on the line (push)")
check("unit: upcoming game has no tracking",
      T("upcoming", 7, 9.5, "Over", "Assists") == "")

# --- live tracking + Bet-this-player, against fixture game data ---
real_game = appmod.provider.game(gid)
orig_game = appmod.provider.game


def fixture_game(status, allen_pass):
    g = dict(real_game)
    g["status"] = status
    g["live_players"] = {
        "away": {"team": g["away"], "abbr": g["away_abbr"], "rows": [
            {"name": "Josh Allen", "position": "QB",
             "pass": allen_pass, "pass_sub": "",
             "rush": "40", "rush_sub": "", "rec": None, "rec_sub": ""},
            {"name": "Zz Nobody", "position": "",
             "pass": "3", "pass_sub": "",
             "rush": "2", "rush_sub": "", "rec": None, "rec_sub": ""},
        ]},
        "home": {"team": g["home"], "abbr": g["home_abbr"], "rows": []},
    }
    return g


appmod.provider.game = lambda i: (fixture_game("final", "312") if i == gid
                                  else orig_game(i))
body = client.get("/slip").get_data(as_text=True)
plain = _html.unescape(body)
check("final tracking renders on the ticket",
      "Finished: 312 Passing Yards — over the line ✓" in plain)
check("copy text carries the live status",
      "Finished: 312 Passing Yards — over the line ✓" in plain)

appmod.provider.game = lambda i: (fixture_game("live", "200") if i == gid
                                  else orig_game(i))
body = client.get("/slip").get_data(as_text=True)
check("live tracking renders on the ticket",
      "Now: 200 Passing Yards — needs 268 for the Over"
      in _html.unescape(body))

html = client.get(f"/game/{gid}").get_data(as_text=True)
check("live row links to the player's props",
      "Bet this player" in html and "/player/josh-allen#props" in html)
check("row without a player page gets no button",
      html.count("Bet this player") == 1)
appmod.provider.game = orig_game

# --- Line now, moved against the pick ---
orig_pfg = appmod.provider.players_for_game


def moved_players(game_id):
    ps = orig_pfg(game_id)
    out = []
    for p in ps:
        p = dict(p)
        p["props"] = [dict(pr) for pr in p["props"]]
        for pr in p["props"]:
            if p["slug"] == "josh-allen" and pr["stat"] == "Pass Yds":
                pr["line"] = 271.5
        out.append(p)
    return out


appmod.provider.players_for_game = moved_players
body = client.get("/slip").get_data(as_text=True)
plain = _html.unescape(body)
check("ticket shows the line move against the pick",
      "Your line: 267.5 · Line now: 271.5 ▲" in plain)
check("copy text notes the moved line", "Line now: 271.5" in plain)
appmod.provider.players_for_game = orig_pfg

# --- legacy label/detail items still render ---
conn = appmod._db()
conn.execute(
    "INSERT INTO slip_items (user_id, created_at, label, detail, "
    "game_label, source_url) VALUES (1, ?, ?, ?, ?, ?)",
    ("2026-12-10T00:00:00", "Old Pick", "O/U 50.5 Total Points",
     "Some Game", "/game/1"))
conn.commit()
conn.close()
body = client.get("/slip").get_data(as_text=True)
check("legacy item still renders",
      "Old Pick" in body and "O/U 50.5 Total Points" in body)

# --- remove one leg ---
conn = appmod._db()
rows = conn.execute("SELECT id, label FROM slip_items ORDER BY id").fetchall()
conn.close()
check("three items stored", len(rows) == 3)
nix_id = [r["id"] for r in rows if r["label"] == "Bo Nix"][0]
r = client.post("/slip/remove", data={"item_id": str(nix_id)})
check("remove redirects to /slip",
      r.status_code == 302 and "/slip" in r.headers["Location"])
body = client.get("/slip").get_data(as_text=True)
check("removed leg is gone", "Bo Nix" not in body)
check("other leg remains", "Josh Allen" in body)

# --- backup carries the bet fields; restore keeps them ---
r = client.get("/admin/backup?key=Payne777")
backup = r.get_json()
allen = [s for s in backup["slip_items"] if s["label"] == "Josh Allen"]
check("backup includes slip_items with bet fields",
      len(allen) == 1 and allen[0]["side"] == "Over"
      and allen[0]["line"] == 267.5
      and allen[0]["market"] == "Passing Yards"
      and allen[0]["stat_key"] == "Pass Yds"
      and allen[0]["game_id"] == gid
      and allen[0]["player_key"] == "josh-allen")

use_db("fresh")
client2 = appmod.app.test_client()
r = client2.post("/admin/restore", json={"key": "Payne777", "backup": backup})
check("restore into fresh DB ok", r.status_code == 200 and r.get_json()["ok"])
r = client2.post("/login", data={"email": EMAIL, "password": PW})
check("login after restore", r.status_code == 302)
body = client2.get("/slip").get_data(as_text=True)
check("restored ticket keeps the leg and its bet",
      "Josh Allen" in body and "Over 267.5 Passing Yards" in body)

# --- restore tolerates old backups: no slip_items key at all, and
#     slip rows that predate the bet fields ---
old = {k: v for k, v in backup.items() if k != "slip_items"}
use_db("old1")
client3 = appmod.app.test_client()
r = client3.post("/admin/restore", json={"key": "Payne777", "backup": old})
check("restore tolerates backup without slip_items",
      r.status_code == 200 and r.get_json()["ok"])

stripped = json.loads(json.dumps(backup))
for s in stripped["slip_items"]:
    for k in ("market", "stat_key", "line", "side", "game_id", "player_key"):
        s.pop(k, None)
use_db("old2")
client4 = appmod.app.test_client()
r = client4.post("/admin/restore", json={"key": "Payne777", "backup": stripped})
check("restore tolerates slip rows without bet fields",
      r.status_code == 200 and r.get_json()["ok"])
r = client4.post("/login", data={"email": EMAIL, "password": PW})
body = client4.get("/slip").get_data(as_text=True)
check("fieldless restored items still render", "Josh Allen" in body)

# --- migration: an old-schema DB gains the bet columns in place ---
mig_dir = use_db("mig")
raw = sqlite3.connect(appmod.DB_PATH)
raw.execute(
    "CREATE TABLE slip_items ("
    "id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL, "
    "created_at TEXT NOT NULL, label TEXT NOT NULL, "
    "detail TEXT NOT NULL DEFAULT '', "
    "game_label TEXT NOT NULL DEFAULT '', "
    "source_url TEXT NOT NULL DEFAULT '')")
raw.execute(
    "INSERT INTO slip_items (user_id, created_at, label, detail, "
    "game_label, source_url) VALUES (1, '2026-12-01T00:00:00', "
    "'Ancient Pick', 'some detail', 'Old Game', '/game/1')")
raw.commit()
raw.close()
conn = appmod._db()  # opening the DB runs the guarded migration
cols = {r["name"] for r in conn.execute("PRAGMA table_info(slip_items)")}
row = conn.execute("SELECT label, side, line FROM slip_items").fetchone()
conn.close()
check("migration adds the bet columns",
      {"market", "stat_key", "line", "side", "game_id", "player_key"}
      <= cols)
check("migration keeps old rows readable",
      row["label"] == "Ancient Pick" and row["side"] == "")

# --- clear empties the ticket (back on the main DB) ---
appmod.DATA_DIR = MAIN_DIR
appmod.DB_PATH = os.path.join(MAIN_DIR, "app.db")
r = client.post("/slip/clear")
check("clear redirects to /slip", r.status_code == 302)
body = client.get("/slip").get_data(as_text=True)
check("cleared ticket shows the empty state", "Your ticket is empty" in body)

print()
if FAIL:
    print(f"{len(FAIL)} FAILURE(S): " + ", ".join(FAIL))
    sys.exit(1)
print("ALL TICKET CHECKS PASSED")
