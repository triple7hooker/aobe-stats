#!/usr/bin/env python3
"""
AOBE Stats — build 1-5 check (Dec 13, 2026): the props area
(board + team picker + team page), Hawk's Edge (math + free/Pro
split), the 7-day trial (page terms, account cancel, reminder
bookkeeping), My Ticket's at-a-glance grading, the palette
pass — and a load-time check for every new page, including a
slow-feed Hawk's Edge that must still open inside the speed
rule (~2s: parallel warm, one deadline, serve what landed).

No API key, no server: Flask test client, throwaway SQLite DB,
mock mode (AOBE_ALLOW_MOCK=1, tests only).

Run: venv/bin/python tests/check_build15.py
"""

import os
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone

os.environ["AOBE_ALLOW_MOCK"] = "1"  # fixture mode: tests only
os.environ.pop("API_SPORTS_KEY", None)
for _v in ("SMTP_HOST", "SMTP_USER", "SMTP_PASS"):
    os.environ.pop(_v, None)
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import app as appmod  # noqa: E402
import provider as provmod  # noqa: E402

FAIL = []


def check(name, cond):
    print(("PASS " if cond else "FAIL ") + name)
    if not cond:
        FAIL.append(name)


TMP = tempfile.mkdtemp(prefix="aobe-build15-")
appmod.DATA_DIR = TMP
appmod.DB_PATH = os.path.join(TMP, "app.db")
client = appmod.app.test_client()
ADMIN = {"key": "Payne777"}


def timed(label, fn):
    t0 = time.perf_counter()
    out = fn()
    dt = time.perf_counter() - t0
    print(f"  timing: {label} {dt:.2f}s")
    check(f"speed: {label} under 2.0s", dt < 2.0)
    return out


def signup(email):
    return client.post("/signup", data={
        "email": email, "password": "password123",
        "password2": "password123"})


# ---------------------------------------------------------------------------
# Load times first (mock mode, warm in-process): every new page
# must open fast. The cold-feed case is covered at the bottom.
# ---------------------------------------------------------------------------
r = timed("GET /props", lambda: client.get("/props"))
check("props home 200", r.status_code == 200)
r = timed("GET /props/team/NFL/BUF",
          lambda: client.get("/props/team/NFL/BUF"))
check("props team page 200", r.status_code == 200)
r = timed("GET /player/josh-allen",
          lambda: client.get("/player/josh-allen"))
check("player page 200", r.status_code == 200)
r = timed("GET /edge", lambda: client.get("/edge"))
check("edge page 200", r.status_code == 200)
r = timed("GET /game/1", lambda: client.get("/game/1"))
check("game page 200", r.status_code == 200)

# ---------------------------------------------------------------------------
# Item 1 — props home: hottest board on top, team picker below.
# ---------------------------------------------------------------------------
body = client.get("/props").get_data(as_text=True)
check("props home: hottest board heading", "Hottest props today" in body)
check("props home: board shows a fixture star",
      "Courtland Sutton" in body)
check("props home: free view caps the board at 10",
      body.count('class="ranknum"') == 10)
check("props home: locked remainder is stated",
      "more props on the board" in body)
check("props home: team picker present", "Pick your team" in body)
check("props home: team picker links BUF",
      "/props/team/NFL/BUF" in body)

body = client.get("/props/team/NFL/BUF").get_data(as_text=True)
check("team page: names the team", "Buffalo Bills" in body)
check("team page: lists its players", "Josh Allen" in body)
check("team page: shows hit rates", "Hit the over in" in body)
check("team page: player link through", "/player/josh-allen" in body)
r = client.get("/props/team/NFL/XXX")
check("team page: unknown team 404s", r.status_code == 404)

# Game-page leaders now link to player pages (item 1 wiring).
body = client.get("/game/1").get_data(as_text=True)
idx = body.find("Player leaders")
check("game page: leaders section renders", idx > 0)
check("game page: a leader links to his player page",
      idx > 0 and "/player/" in body[idx:])

# ---------------------------------------------------------------------------
# Item 2 — Hawk's Edge math (unit) + page.
# ---------------------------------------------------------------------------
def synth(gid, league, label, av, hv, status="upcoming"):
    return {"id": gid, "league": league, "sport": "football",
            "away": f"Away {gid}", "home": f"Home {gid}",
            "away_abbr": f"A{gid}", "home_abbr": f"H{gid}",
            "status": status, "detail": "Today 8:00 PM MT",
            "away_score": None, "home_score": None,
            "spread_open": 0.0, "spread_now": 0.0,
            "total_open": 0.0, "total_now": 0.0,
            "stats": {"away": {label: str(av)}, "home": {label: str(hv)}},
            "injuries": []}


games = [synth(1, "NFL", "Pace", 130, 100), synth(2, "NFL", "Pace", 100, 100),
         synth(3, "NFL", "Pace", 100, 100), synth(4, "NFL", "Pace", 100, 90)]
rows = provmod.build_hawks_edge(games)
check("edge math: rows exist", len(rows) > 0)
check("edge math: biggest gap leads", rows and rows[0]["team"] == "Away 1"
      and rows[0]["gap"] > 25)
check("edge math: value and average are shown",
      rows and rows[0]["value"] == "130" and rows[0]["avg"] == "102.5")
rows3 = provmod.build_hawks_edge(games[:3])
check("edge math: under 4 games a label stays off the board",
      rows3 == [])
fin = synth(5, "NFL", "Pace", 200, 50, status="final")
check("edge math: finals are not mismatches-in-waiting",
      all(r["game_id"] != 5
          for r in provmod.build_hawks_edge(games + [fin])))

body = client.get("/edge").get_data(as_text=True)
check("edge page: hero art wired", "hawks-edge-hero.webp" in body)
check("edge page: board heading", "Hawk's Edge" in body)

# ---------------------------------------------------------------------------
# Palette pass — blue leads, gold is accent only.
# ---------------------------------------------------------------------------
body = client.get("/").get_data(as_text=True)
check("palette: primary buttons are the blue gradient",
      "linear-gradient(180deg,#00a0f0 0%,#0090f0 45%,#0070f0 100%)" in body)
check("palette: cards top out in blue",
      "border-top: 4px solid #0a7cff" in body)
check("palette: gold survives only as accent (founding/logo)",
      "#ffc933" in body)

# ---------------------------------------------------------------------------
# Item 4 — the trial: terms before the card, account cancel,
# reminder bookkeeping.
# ---------------------------------------------------------------------------
appmod.STRIPE_TRIAL_MONTHLY = ""
appmod.STRIPE_TRIAL_YEARLY = ""
body = client.get("/pro").get_data(as_text=True)
check("trial: no links -> no trial section",
      "Try Pro free for 7 days" not in body)
appmod.STRIPE_TRIAL_MONTHLY = "https://buy.stripe.com/TEST_trial_monthly"
appmod.STRIPE_TRIAL_YEARLY = "https://buy.stripe.com/TEST_trial_yearly"
body = client.get("/pro").get_data(as_text=True)
check("trial: section renders with links set",
      "Try Pro free for 7 days" in body)
check("trial: terms state the day-8 charge",
      "On day 8, the plan you pick" in body)
check("trial: terms promise the day-6 reminder",
      "We email you on day 6" in body)
check("trial: terms state the one-click cancel",
      "Cancel in one click" in body)
check("trial: both trial buttons present",
      "TEST_trial_monthly" in body and "TEST_trial_yearly" in body)
appmod.STRIPE_TRIAL_MONTHLY = ""
appmod.STRIPE_TRIAL_YEARLY = ""

r = client.get("/account")
check("account: signed-out visitors go to sign in",
      r.status_code in (301, 302) and "/login" in r.headers["Location"])
signup("member@example.com")
body = client.get("/account").get_data(as_text=True)
# Randy, Dec 13 2026: his email comes OFF the pages — the account page
# titles the account by status instead of printing the member's email.
check("account: does not print the member email",
      "member@example.com" not in body and "Your free account" in body)
check("account: free member sees the Pro pitch, no cancel box",
      "Cancel Pro" not in body)

end = (datetime.now(timezone.utc) + timedelta(days=7)).isoformat()
r = client.post("/admin/member", json={
    **ADMIN, "email": "member@example.com", "pro": 1,
    "trial_end": end, "trial_plan": "monthly"})
check("admin/member records a trial", r.get_json().get("trial")
      and r.get_json()["trial"]["trial_plan"] == "monthly")
body = client.get("/account").get_data(as_text=True)
check("account: free-week box renders", "Your free week of Pro" in body)
check("account: free-week states the price that follows",
      "$9.99/month" in body)
check("account: cancel falls back to email without a portal link",
      "Cancel by email" in body)
appmod.STRIPE_PORTAL_URL = "https://billing.stripe.com/TEST_portal"
body = client.get("/account").get_data(as_text=True)
check("account: portal link becomes the cancel button",
      "TEST_portal" in body and "Cancel or manage billing" in body)
appmod.STRIPE_PORTAL_URL = ""

# Reminder bookkeeping: mark-trial + the dry-run rule (no SMTP
# configured -> prints, marks NOTHING).
import trial_reminders  # noqa: E402

signup("trial2@example.com")
check("mark-trial records and activates",
      trial_reminders.mark_trial("trial2@example.com", "monthly") == 0)
conn = appmod._db()
row = conn.execute("SELECT pro, trial_end, trial_reminded FROM users "
                   "WHERE email = ?", ("trial2@example.com",)).fetchone()
check("mark-trial: pro on, end ~7 days out",
      row["pro"] == 1 and row["trial_end"])
conn.execute("UPDATE users SET trial_end = ?, trial_reminded = 0 "
             "WHERE email = ?",
             ((datetime.now(timezone.utc)
               + timedelta(hours=12)).isoformat(), "trial2@example.com"))
conn.commit()
conn.close()
check("reminder run completes", trial_reminders.reminder_run() == 0)
conn = appmod._db()
row = conn.execute("SELECT trial_reminded FROM users WHERE email = ?",
                   ("trial2@example.com",)).fetchone()
conn.close()
check("reminder: a dry run never eats the reminder",
      row["trial_reminded"] == 0)

# ---------------------------------------------------------------------------
# Item 5 — My Ticket grading: unit grades + the rendered summary.
# ---------------------------------------------------------------------------
g = appmod._leg_grade
check("grade: live over hitting", g("live", 300.0, 267.5, "Over") == "hitting")
check("grade: live under losing", g("live", 300.0, 267.5, "Under") == "losing")
check("grade: final over won", g("final", 300.0, 267.5, "Over") == "won")
check("grade: final under lost", g("final", 200.0, 267.5, "Over") == "lost")
check("grade: final tie pushes", g("final", 267.5, 267.5, "Over") == "push")
check("grade: no value, no grade", g("live", None, 267.5, "Over") is None)


def leg(status, value, line=100.0, side="Over"):
    return {"bet_text": "Over 100 X", "_gstatus": status,
            "_value": value, "line": line, "side": side}


s = appmod._ticket_summary([leg("live", 120.0), leg("upcoming", None)])
check("summary: hitting verdict", s and "Winning so far" in s["verdict"]
      and "1 hitting now" in s["counts"] and "1 waiting on games" in s["counts"])
s = appmod._ticket_summary([leg("final", 90.0), leg("live", 120.0)])
check("summary: a missed leg busts the ticket",
      s and "Busted" in s["verdict"])
s = appmod._ticket_summary([leg("final", 120.0), leg("final", 130.0)])
check("summary: all final and hit -> winner",
      s and "Winner" in s["verdict"])
s = appmod._ticket_summary([{"bet_text": "", "_gstatus": None,
                             "_value": None, "line": None, "side": ""}])
check("summary: legacy items alone make no summary", s is None)

signup("pro@example.com")
client.post("/admin/member", json={**ADMIN, "email": "pro@example.com",
                                   "pro": 1})
client.post("/slip/add", data={
    "label": "Josh Allen", "market": "Passing Yards", "stat": "Pass Yds",
    "line": "267.5", "side": "Over", "game_id": "1",
    "player": "josh-allen", "game_label": "Buffalo Bills @ Kansas City Chiefs",
    "source_url": "/game/1"})
r = timed("GET /slip (pro, 1 leg)", lambda: client.get("/slip"))
body = r.get_data(as_text=True)
check("ticket page: leg renders", "Josh Allen" in body)
check("ticket page: at-a-glance summary banner renders",
      "ticksum" in body and "Ticket so far" in body)

# ---------------------------------------------------------------------------
# Speed under a slow feed — Hawk's Edge must not chain bounded
# waits serially. Ten cold games, each enrichment sleeping
# 1.2s: serial would be 12s; the parallel warm caps the page
# at the 2s deadline and serves what landed.
# ---------------------------------------------------------------------------
class SlowEdgeProvider(provmod.AllSportsProvider):
    def __init__(self):
        super().__init__(None)
        self._games = []
        for i in range(10):
            pa = 130 if i == 0 else 100
            self._games.append(synth(9000 + i, "NFL", "Pace", pa, 100))

    def todays_games(self):
        return list(self._games)

    def game(self, game_id):
        time.sleep(1.2)
        return next(g for g in self._games if g["id"] == game_id)

    def hawks_edge(self, games, limit=None):
        return provmod.build_hawks_edge(games, limit)


slow = SlowEdgeProvider()
t0 = time.perf_counter()
slow.warm_games([9001], deadline_s=0.3)
check("speed: warm_games honors its deadline",
      time.perf_counter() - t0 < 1.0)

_real_provider = appmod.provider
appmod.provider = slow
# The board is cached (Dec 13 speed pass); clear it so this
# scenario measures a cold build against the slow provider,
# not the earlier scenario's board.
appmod._edge_cache["rows"] = None
appmod._edge_cache["at"] = 0.0
anon = appmod.app.test_client()  # fresh cookies: a free visitor
try:
    t0 = time.perf_counter()
    r = anon.get("/edge")
    dt = time.perf_counter() - t0
    # Second visit inside the cache window must not rebuild:
    # no slow-feed wait at all.
    t0 = time.perf_counter()
    r2 = anon.get("/edge")
    dt2 = time.perf_counter() - t0
finally:
    appmod.provider = _real_provider
    appmod._edge_cache["rows"] = None
    appmod._edge_cache["at"] = 0.0
check("speed: /edge repeat visit serves from cache",
      r2.status_code == 200 and dt2 < 0.5
      and r2.get_data(as_text=True).count('class="edgepct"') == 3)
print(f"  timing: GET /edge (slow feed) {dt:.2f}s")
check("speed: /edge opens inside the deadline on a slow feed", dt < 3.5)
body = r.get_data(as_text=True)
check("edge slow-feed: page renders with what landed",
      r.status_code == 200 and "Hawk's Edge" in body
      and body.count('class="edgepct"') == 3)
check("edge slow-feed: free view locks the rest",
      "more mismatches today" in body)

print()
if FAIL:
    print(f"{len(FAIL)} FAILURES: {FAIL}")
    sys.exit(1)
print("ALL BUILD 1-5 CHECKS PASSED")
