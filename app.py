"""
AOBE Stats — live sports statistics for bettors.
Educated bets, not educated guesses.

A stats platform only: AOBE Stats is not a sportsbook, takes no wagers,
and carries no sportsbook affiliate links.

Run it:
    venv/bin/python app.py          (or: python3 app.py inside the venv)
Then open http://127.0.0.1:5057

Data comes from provider.py — mock games until API_SPORTS_KEY is set.
"""

import hashlib
import json
import os
import secrets
import sqlite3
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from flask import (Flask, abort, jsonify, make_response, redirect,
                   render_template_string, request, url_for)
from werkzeug.security import check_password_hash, generate_password_hash

from provider import get_provider

app = Flask(__name__)
provider = get_provider()

# ---------------------------------------------------------------------------
# Accounts + Pro membership.
#
# Free is free forever: live scores, glance stat cards, and the current
# line on every game. Pro ($9.99/mo or $79/yr through Stripe payment
# links) unlocks the line-movement history on every game page, with the
# deep stat sheet, trends, and injury alerts rolling out to Pro members
# at the same price. Activation v1 is by hand: the member pays on Stripe,
# creates an account here with the same email, and /admin/member flips
# the pro flag (the Stripe receipt email is the match key).
#
# Accounts live in a SQLite file beside the line snapshots. The host's
# disk is ephemeral, so /admin/backup + /admin/restore mirror The Truth's
# safety net: a guard job exports regularly and restores after a wipe.
# The admin key is stored only as a SHA-256 digest.
# ---------------------------------------------------------------------------

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE_DIR, "data")
DB_PATH = os.path.join(DATA_DIR, "app.db")
ADMIN_KEY_DIGEST = hashlib.sha256(b"Payne777").hexdigest()
SESSION_COOKIE = "aobe_session"
DENVER = ZoneInfo("America/Denver")

STRIPE_PRO_MONTHLY = os.environ.get(
    "AOBE_STRIPE_MONTHLY", "https://buy.stripe.com/8x228rgiy19064G4900gw07")
STRIPE_PRO_YEARLY = os.environ.get(
    "AOBE_STRIPE_YEARLY", "https://buy.stripe.com/bJeeVdfeu9FwfFgaxo0gw08")
SUPPORT_EMAIL = "thestandardgloryshop@gmail.com"


def _db():
    os.makedirs(DATA_DIR, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute(
        "CREATE TABLE IF NOT EXISTS users ("
        "id INTEGER PRIMARY KEY, email TEXT UNIQUE NOT NULL, "
        "pw_hash TEXT NOT NULL, pro INTEGER NOT NULL DEFAULT 0, "
        "created_at TEXT NOT NULL)")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS sessions ("
        "token TEXT PRIMARY KEY, user_id INTEGER NOT NULL, "
        "created_at TEXT NOT NULL)")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS visits ("
        "day TEXT NOT NULL, page TEXT NOT NULL, "
        "count INTEGER NOT NULL DEFAULT 0, "
        "PRIMARY KEY (day, page))")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS slip_items ("
        "id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL, "
        "created_at TEXT NOT NULL, label TEXT NOT NULL, "
        "detail TEXT NOT NULL DEFAULT '', "
        "game_label TEXT NOT NULL DEFAULT '', "
        "source_url TEXT NOT NULL DEFAULT '')")
    return conn


def _now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def current_user():
    token = request.cookies.get(SESSION_COOKIE)
    if not token:
        return None
    conn = _db()
    row = conn.execute(
        "SELECT u.id, u.email, u.pro FROM sessions s "
        "JOIN users u ON u.id = s.user_id WHERE s.token = ?",
        (token,)).fetchone()
    conn.close()
    return dict(row) if row else None


@app.context_processor
def inject_user():
    return {"user": current_user(),
            "stripe_monthly": STRIPE_PRO_MONTHLY,
            "stripe_yearly": STRIPE_PRO_YEARLY}


def _start_session(resp, user_id):
    token = secrets.token_urlsafe(32)
    conn = _db()
    conn.execute("INSERT INTO sessions (token, user_id, created_at) "
                 "VALUES (?, ?, ?)", (token, user_id, _now_iso()))
    conn.commit()
    conn.close()
    resp.set_cookie(SESSION_COOKIE, token, max_age=90 * 24 * 3600,
                    httponly=True, samesite="Lax")
    return resp


def _admin_ok(key):
    return bool(key) and hashlib.sha256(key.encode()).hexdigest() == ADMIN_KEY_DIGEST


@app.route("/admin/backup")
def admin_backup():
    if not _admin_ok(request.args.get("key", "")):
        abort(403)
    conn = _db()
    data = {
        "users": [dict(r) for r in conn.execute("SELECT * FROM users")],
        "sessions": [dict(r) for r in conn.execute("SELECT * FROM sessions")],
        "visits": [dict(r) for r in conn.execute("SELECT * FROM visits")],
        "slip_items": [dict(r) for r in conn.execute("SELECT * FROM slip_items")],
    }
    conn.close()
    return jsonify(data)


@app.route("/admin/restore", methods=["POST"])
def admin_restore():
    payload = request.get_json(force=True, silent=True) or {}
    if not _admin_ok(payload.get("key", "")):
        abort(403)
    data = payload.get("backup") or {}
    conn = _db()
    for r in data.get("users", []):
        conn.execute(
            "INSERT OR IGNORE INTO users (id, email, pw_hash, pro, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (r["id"], r["email"], r["pw_hash"], r.get("pro", 0), r["created_at"]))
    for r in data.get("sessions", []):
        conn.execute(
            "INSERT OR IGNORE INTO sessions (token, user_id, created_at) "
            "VALUES (?, ?, ?)", (r["token"], r["user_id"], r["created_at"]))
    for r in data.get("visits", []):
        conn.execute(
            "INSERT OR IGNORE INTO visits (day, page, count) "
            "VALUES (?, ?, ?)", (r["day"], r["page"], r.get("count", 0)))
    for r in data.get("slip_items", []):
        conn.execute(
            "INSERT OR IGNORE INTO slip_items "
            "(id, user_id, created_at, label, detail, game_label, source_url) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (r["id"], r["user_id"], r["created_at"], r["label"],
             r.get("detail", ""), r.get("game_label", ""),
             r.get("source_url", "")))
    conn.commit()
    count = conn.execute("SELECT COUNT(*) c FROM users").fetchone()["c"]
    conn.close()
    return jsonify({"ok": True, "users": count})


@app.route("/admin/member", methods=["POST"])
def admin_member():
    payload = request.get_json(force=True, silent=True) or {}
    if not _admin_ok(payload.get("key", "")):
        abort(403)
    email = (payload.get("email") or "").strip().lower()
    pro = 1 if payload.get("pro") else 0
    conn = _db()
    cur = conn.execute("UPDATE users SET pro = ? WHERE email = ?", (pro, email))
    conn.commit()
    found = cur.rowcount > 0
    conn.close()
    return jsonify({"ok": found, "email": email, "pro": pro})


# ---------------------------------------------------------------------------
# Visit counter — counts only, never people.
#
# One row per (Denver day, page bucket): how many times the home page, a
# game page, a player page, and the Pro page were successfully viewed.
# No IPs, no user agents, no cookies — nothing that identifies a visitor.
# Counting must never break a page: any error is swallowed.
# ---------------------------------------------------------------------------

_PAGE_BUCKETS = {"home": "home", "game_page": "game",
                 "player_page": "player", "pro_page": "pro"}
_VISIT_PAGES = ["home", "game", "player", "pro"]


@app.after_request
def _count_visit(response):
    try:
        if request.method == "GET" and response.status_code == 200:
            bucket = _PAGE_BUCKETS.get(request.endpoint or "")
            if bucket:
                day = datetime.now(DENVER).strftime("%Y-%m-%d")
                conn = _db()
                conn.execute(
                    "INSERT INTO visits (day, page, count) VALUES (?, ?, 1) "
                    "ON CONFLICT(day, page) "
                    "DO UPDATE SET count = count + 1",
                    (day, bucket))
                conn.commit()
                conn.close()
    except Exception:
        pass
    return response


@app.route("/admin/stats")
def admin_stats():
    if not _admin_ok(request.args.get("key", "")):
        abort(403)
    today = datetime.now(DENVER).date()
    conn = _db()
    by_day = {}
    for r in conn.execute(
            "SELECT day, page, count FROM visits WHERE day >= ?",
            ((today - timedelta(days=13)).isoformat(),)):
        by_day.setdefault(r["day"], {})[r["page"]] = r["count"]
    all_time = conn.execute(
        "SELECT COALESCE(SUM(count), 0) AS t FROM visits").fetchone()["t"]
    conn.close()
    days = []
    for i in range(14):
        d = (today - timedelta(days=i)).isoformat()
        counts = by_day.get(d, {})
        days.append({"day": d, "counts": counts,
                     "total": sum(counts.get(p, 0) for p in _VISIT_PAGES)})
    today_counts = by_day.get(today.isoformat(), {})
    return render_template_string(
        ADMIN_STATS, days=days, today=today.isoformat(),
        today_counts=today_counts, today_total=days[0]["total"],
        all_time=all_time)


def history_rows(g):
    """Line-movement history for the game page: snapshot points with
    Denver times and spread/total labels, oldest first."""
    rows = []
    for snap in g.get("line_history") or []:
        try:
            ts = datetime.fromisoformat(snap["ts"]).astimezone(DENVER)
            when = ts.strftime("%b %d · %I:%M %p")
        except Exception:
            when = snap.get("ts", "")
        rows.append({
            "when": when,
            "spread": fmt_spread(g, snap["spread"]),
            "total": f"O/U {snap['total']:g}",
        })
    return rows


def _slip_line_detail(sport, status, r):
    """One-line summary of a Live Player Stats row, for a My Slip entry:
    the player's headline numbers from this game, nothing more."""
    if sport == "basketball":
        parts = [("Pts", r.get("pts")), ("Reb", r.get("reb")),
                 ("Ast", r.get("ast"))]
    else:
        parts = [("Pass Yds", r.get("pass")), ("Rush Yds", r.get("rush")),
                 ("Rec Yds", r.get("rec"))]
    bits = [f"{v} {k}" for k, v in parts if v is not None]
    if not bits:
        return ""
    head = "Tonight" if status == "live" else "Final line"
    return head + ": " + " · ".join(bits)

# ---------------------------------------------------------------------------
# Sport / league taxonomy for the two-level switcher.
# Level 1: sports. Level 2: leagues inside the selected sport.
# A league is in DATA_LEAGUES only when it runs on real data today
# (NFL/NCAAF + NBA/NCAAB via API-Sports). Sports and leagues not in it
# open a coming-soon page instead — no mock slate is ever shown as real.
# ---------------------------------------------------------------------------

SPORT_ORDER = ["football", "basketball", "baseball", "hockey", "soccer",
               "mma", "golf", "tennis", "racing", "more"]
SPORT_NAMES = {
    "football": "Football",
    "basketball": "Basketball",
    "baseball": "Baseball",
    "hockey": "Hockey",
    "soccer": "Soccer",
    "mma": "MMA",
    "golf": "Golf",
    "tennis": "Tennis",
    "racing": "Racing",
    "more": "More Sports",
}
SPORT_LEAGUES = {
    "football": ["NFL", "NCAAF"],
    "basketball": ["NBA", "NCAAB", "WNBA"],
    "baseball": ["MLB"],
    "hockey": ["NHL"],
    "soccer": ["EPL", "MLS"],
    "mma": [],
    "golf": [],
    "tennis": [],
    "racing": [],
    "more": [],
}
LEAGUE_SPORT = {lg: sport for sport, lgs in SPORT_LEAGUES.items() for lg in lgs}
DATA_LEAGUES = ["NFL", "NCAAF", "NBA", "NCAAB"]

LEAGUE_ORDER = ["NFL", "NCAAF", "NBA", "NCAAB", "NHL", "EPL", "MLS", "MLB"]
LEAGUE_NAMES = {
    "NFL": "NFL",
    "NCAAF": "College Football",
    "NBA": "NBA",
    "NCAAB": "College Basketball",
    "WNBA": "WNBA",
    "NHL": "NHL",
    "EPL": "Premier League",
    "MLS": "MLS",
    "MLB": "MLB",
}

# Extra sports listed on the More Sports coming-soon page.
MORE_SPORTS = ["Rugby", "Volleyball", "Handball", "Cricket", "Esports"]

# ---------------------------------------------------------------------------
# Small formatting helpers
# ---------------------------------------------------------------------------

def fmt_spread(game, value):
    """Spread is stored from the home team's perspective (-3.5 = home -3.5)."""
    if value == 0:
        return "PK"
    if value < 0:
        return f"{game['home_abbr']} {value:g}"
    return f"{game['away_abbr']} -{value:g}"


def spread_favorite(game, value):
    if value < 0:
        return game["home"]
    if value > 0:
        return game["away"]
    return "even"


def movement(game):
    """Build the line-movement view model: opening vs current, with marker
    positions (percent along a track) for the visual meter."""
    s_open, s_now = game["spread_open"], game["spread_now"]
    t_open, t_now = game["total_open"], game["total_now"]

    def pct(value, lo, hi):
        p = (value - lo) / (hi - lo) * 100
        return max(2.0, min(98.0, p))

    s_delta = s_now - s_open
    if s_delta < 0:
        s_text = f"Moved {abs(s_delta):g} toward {game['home_abbr']}"
    elif s_delta > 0:
        s_text = f"Moved {s_delta:g} toward {game['away_abbr']}"
    else:
        s_text = "No movement since open"

    t_delta = t_now - t_open
    if t_delta > 0:
        t_text = f"Total bet up {t_delta:g} point{'s' if abs(t_delta) != 1 else ''}"
    elif t_delta < 0:
        t_text = f"Total bet down {abs(t_delta):g} point{'s' if abs(t_delta) != 1 else ''}"
    else:
        t_text = "Total unchanged since open"

    return {
        "spread": {
            "open_label": fmt_spread(game, s_open),
            "now_label": fmt_spread(game, s_now),
            "open_pct": pct(s_open, -12, 12),
            "now_pct": pct(s_now, -12, 12),
            "text": s_text,
        },
        "total": {
            "open_label": f"O/U {t_open:g}",
            "now_label": f"O/U {t_now:g}",
            "open_pct": pct(t_open, t_open - 10, t_open + 10),
            "now_pct": pct(t_now, t_open - 10, t_open + 10),
            "text": t_text,
        },
    }


def card_line(game):
    return f"{fmt_spread(game, game['spread_now'])} · O/U {game['total_now']:g}"


# ---------------------------------------------------------------------------
# Templates
#
# Design (owner direction, Dec 10 2026): bright and inviting — soft warm
# off-white page, dark readable text, electric blue + gold accents from
# the logo. The logo art has a black background baked in, so it sits in a
# dark header band. Big type, big tap targets, stats readable at a glance.
# ---------------------------------------------------------------------------

BASE_CSS = """
* { box-sizing: border-box; margin: 0; padding: 0; }
body { background:#fffdf7; color:#16283f; font-size:17px; line-height:1.45;
  font-family:"Segoe UI", Roboto, "Helvetica Neue", Arial, sans-serif;
  -webkit-font-smoothing:antialiased; }
a { color: inherit; text-decoration: none; }
.wrap { max-width: 660px; margin: 0 auto; padding: 0 14px 28px; }

/* Dark brand band — the logo art is gold/blue on black, so the band makes
   it look intentional while the rest of the page stays bright. */
.brandband { background:#05070c; text-align:center; padding: 20px 12px 16px;
  border-bottom: 4px solid; border-image: linear-gradient(90deg,#b97e00,#ffc933,#fff0a8,#ffc933,#b97e00) 1; }
.brandband img { width: min(340px, 84vw); height: auto; }
.tagline { font-weight:800; letter-spacing:.12em;
  text-transform:uppercase; font-size: clamp(14px, 3.8vw, 17px); margin-top: 4px;
  background: linear-gradient(180deg,#fff3ae 0%,#ffc933 48%,#f5a300 55%,#ffd94d 100%);
  -webkit-background-clip: text; background-clip: text; color: transparent; }
.sub { color:#b9d2ee; font-size: 15px; margin-top: 6px; }

/* League switcher — big tappable tabs, sticky so it is always one tap away. */
.leaguenav { position: sticky; top: 0; z-index: 10; background:#fffdf7;
  border-bottom: 2px solid #e7dfca; padding: 10px 8px;
  display:flex; gap: 8px; justify-content:flex-start; overflow-x:auto; }
.leaguenav .tab { flex: 0 0 auto; display:inline-flex; align-items:center;
  min-height: 50px; padding: 10px 18px; border-radius: 999px;
  background:#ffffff; border: 2px solid #16283f; color:#16283f;
  font-size: 16px; font-weight: 800; white-space: nowrap; }
.leaguenav .tab.on { background: linear-gradient(180deg,#ffe066 0%,#ffc933 45%,#f5a300 100%);
  border-color:#d98f00; color:#16283f; box-shadow: 0 2px 8px rgba(245,163,0,.45); }

h2.league { color:#16283f; font-size: 21px; font-weight: 900;
  letter-spacing:.06em; text-transform: uppercase; margin: 26px 2px 12px;
  border-bottom: 3px solid; border-image: linear-gradient(90deg,#f5a300,#ffe066,#ffc933) 1;
  padding-bottom: 6px; }
.card { display:block; background:#ffffff; border:1px solid #e3dcc8;
  border-top: 4px solid #ffc933;
  border-radius: 16px; padding: 16px 18px; margin-bottom: 14px;
  box-shadow: 0 2px 8px rgba(22,40,63,.07); }
.card:active { border-color:#0a7cff; }
.row { display:flex; justify-content:space-between; align-items:center; gap:10px; }
.team { font-size: 20px; font-weight: 800; }
.score { font-size: 26px; font-weight: 900; color:#0a7cff;
  min-width: 40px; text-align:right; }
.meta { color:#44586e; font-size: 15px; font-weight: 600; margin-top: 10px;
  display:flex; justify-content:space-between; gap:10px; flex-wrap:wrap; }
.live-dot { color:#d92c2c; font-weight:900; letter-spacing:.06em; }
.line { color:#0a7cff; font-weight:800; }

footer.disclaimer { margin-top: 34px; border-top: 2px solid #e7dfca;
  padding: 18px 4px 8px; color:#44586e; font-size: 14px; line-height: 1.6; }

.gamenav { display:flex; gap:10px; flex-wrap:wrap; margin: 16px 0 4px; }
.back { display:inline-flex; align-items:center; min-height: 50px;
  padding: 10px 18px; background:#ffffff; border: 2px solid #16283f;
  border-radius: 999px; color:#0a7cff; font-weight: 800; font-size: 16px; }

.hero { text-align:center; background:#ffffff; border:1px solid #e3dcc8;
  border-radius: 16px; padding: 20px 14px; margin-top: 14px;
  box-shadow: 0 2px 8px rgba(22,40,63,.07); }
.hero .lg { color:#0a7cff; letter-spacing:.2em; font-size: 14px;
  text-transform: uppercase; font-weight: 900; }
.hero .clock { color:#d92c2c; font-weight: 900; margin-top: 8px; font-size: 19px; }
.hero .clock.up { color:#a86e00; }
.hero .matchup { display:flex; justify-content:space-around; align-items:center;
  margin-top: 14px; gap: 8px; }
.hero .side { flex: 1; }
.hero .abbr { font-size: 15px; color:#44586e; font-weight:800; letter-spacing:.1em; }
.hero .name { font-size: 18px; font-weight: 800; margin-top: 2px; }
.hero .big { font-size: 58px; font-weight: 900; color:#16283f; line-height: 1.05; }
.hero .vs { color:#8a97a8; font-weight: 900; font-size: 20px; }

h3.block { color:#16283f; font-size: 19px; font-weight: 900;
  letter-spacing:.1em; text-transform: uppercase; margin: 28px 2px 12px;
  border-bottom: 3px solid; border-image: linear-gradient(90deg,#f5a300,#ffe066,#ffc933) 1;
  padding-bottom: 6px; }

/* Glanceable stat cards: one big number per team, one short label. */
.statgrid { display:grid; grid-template-columns: 1fr 1fr; gap: 12px; }
.statcard { background:#ffffff; border:1px solid #e3dcc8; border-top: 4px solid #0a7cff;
  border-radius: 16px;
  padding: 14px 12px 12px; text-align:center;
  box-shadow: 0 2px 8px rgba(22,40,63,.07); }
.statlab { color:#44586e; font-size: 14px; font-weight: 800;
  letter-spacing:.1em; text-transform: uppercase; margin-bottom: 8px; }
.statrow { display:flex; justify-content:space-around; align-items:flex-start; gap:6px; }
.statside { flex: 1; min-width: 0; }
.statnum { font-size: clamp(21px, 6.2vw, 29px); font-weight: 900;
  color:#16283f; line-height: 1.15; }
.statteam { color:#0a7cff; font-size: 13px; font-weight: 900;
  letter-spacing:.1em; margin-top: 3px; }

.move { background:#ffffff; border:1px solid #e3dcc8; border-radius: 16px;
  padding: 16px 18px; margin-bottom: 14px;
  box-shadow: 0 2px 8px rgba(22,40,63,.07); }
.move .ttl { font-weight: 900; font-size: 18px; }
.move .vals { display:flex; justify-content:space-between; margin-top: 8px;
  font-size: 16px; color:#33475e; }
.move .vals b { color:#16283f; font-size: 18px; }
.track { position: relative; height: 12px; background:#dfe8f3;
  border-radius: 6px; margin: 16px 2px 8px; }
.track .zero { position:absolute; left:50%; top:-3px; width:2px; height:18px;
  background:#9db4cc; }
.marker { position:absolute; top: 50%; width: 16px; height: 16px;
  border-radius: 50%; transform: translate(-50%, -50%); border: 2px solid #ffffff;
  box-shadow: 0 0 0 1px rgba(22,40,63,.35); }
.marker.open { background:#0a7cff; }
.marker.now { background: radial-gradient(circle at 35% 35%, #ffec9e, #ffc933 55%, #f0a500); }
.legend { display:flex; gap:18px; font-size:14px; font-weight: 600;
  color:#44586e; margin-top: 6px; }
.dot { display:inline-block; width:10px; height:10px; border-radius:50%;
  margin-right:6px; vertical-align: 0; }
.dot.b { background:#0a7cff; } .dot.g { background:#ffc933; }
.move .note { color:#a86e00; font-size: 16px; font-weight: 800; margin-top: 10px; }

.inj { background:#ffffff; border:1px solid #e3dcc8; border-radius: 16px;
  padding: 8px 18px; box-shadow: 0 2px 8px rgba(22,40,63,.07); }
.inj .item { padding: 12px 0; }
.inj .item + .item { border-top: 1px solid #eee7d3; }
.inj .who { font-weight: 800; font-size: 17px; }
.inj .st { font-weight: 900; font-size: 14px; letter-spacing:.06em;
  text-transform: uppercase; margin-left: 8px; }
.st.out { color:#c62828; } .st.questionable { color:#a86e00; } .st.probable { color:#2e7d4f; }
.inj .note { color:#33475e; font-size: 15px; margin-top: 3px; }

/* Second nav row (leagues) sticks just under the sport row; its active
   tab is electric blue so the two levels read differently at a glance. */
.leaguenav.row2 { top: 72px; z-index: 9; }
.leaguenav.lg .tab.on { background: linear-gradient(180deg,#4da3ff 0%,#0a7cff 55%,#0063d6 100%);
  border-color:#0063d6; color:#ffffff; box-shadow: 0 2px 8px rgba(10,124,255,.4); }

/* Coming-soon card for sports / leagues not on the board yet. */
.soon { text-align:center; background:#ffffff; border:1px solid #e3dcc8;
  border-top: 4px solid #ffc933; border-radius: 16px;
  padding: 30px 18px 26px; margin-top: 22px;
  box-shadow: 0 2px 8px rgba(22,40,63,.07); }
.soonlogo { display:inline-block; background:#05070c; border-radius:14px;
  padding: 10px 16px; }
.soonlogo img { width: 132px; height: auto; display:block; }
.soonname { font-size: 27px; font-weight: 900; letter-spacing:.06em;
  text-transform: uppercase; margin-top: 16px; }
.soonbig { font-size: 20px; font-weight: 800; color:#0a7cff; margin-top: 6px; }
.soonsub { color:#44586e; font-size: 16px; margin-top: 10px; }
.chips { display:flex; flex-wrap:wrap; gap:8px; justify-content:center;
  margin-top: 18px; }
.chip { border:2px solid #16283f; border-radius:999px; padding: 8px 16px;
  font-weight:800; font-size: 15px; background:#ffffff; }

/* Player props — game-page cards, one per player, whole card taps through
   to the player page. Hit bars are 10 segments: filled = overs. */
.propteam { font-size: 17px; font-weight: 900; letter-spacing:.05em;
  margin: 20px 2px 10px; color:#16283f; }
.propcard { display:block; background:#ffffff; border:1px solid #e3dcc8;
  border-left: 5px solid #ffc933; border-radius: 16px;
  padding: 14px 16px; margin-bottom: 12px;
  box-shadow: 0 2px 8px rgba(22,40,63,.07); }
.propcard:active { border-color:#0a7cff; }
.proprow { display:flex; justify-content:space-between; align-items:baseline;
  gap:10px; flex-wrap:wrap; }
.pname { font-size: 19px; font-weight: 900; }
.ppos { color:#0a7cff; font-weight: 800; font-size: 14px; letter-spacing:.06em; }
.propblock + .propblock { border-top: 1px solid #eee7d3;
  margin-top: 12px; padding-top: 10px; }
.propmain { display:flex; justify-content:space-between; align-items:baseline;
  gap:10px; flex-wrap:wrap; margin-top: 10px; }
.propblock:first-of-type .propmain { margin-top: 8px; }
.pline { font-size: 18px; font-weight: 900; color:#16283f; }
.pl10 { color:#44586e; font-weight: 700; font-size: 15px; }
.hitbar { display:flex; gap:3px; margin-top: 8px; }
.hitbar .seg { flex:1; height: 12px; border-radius: 3px; background:#e3ebf5; }
.hitbar .seg.on { background: linear-gradient(180deg,#4da3ff,#0a7cff 60%,#0063d6);
  box-shadow: inset 0 0 0 1px rgba(0,80,180,.35); }
.hitbar.lg .seg { height: 16px; }
.hittext { margin-top: 6px; font-size: 15px; font-weight: 800; color:#a86e00; }
.tapmore { margin-top: 12px; font-size: 14px; font-weight: 800; color:#0a7cff;
  letter-spacing:.04em; }
.factnote { color:#44586e; font-size: 15px; margin-top: 4px; }

/* Live Player Stats — this game's box score on the game page:
   passing / rushing / receiving yards, big, with the volume detail
   (Cmp/Att, carries, receptions, TDs) as a sub-line per column. */
.lpnum { font-size: 22px; font-weight: 900; color:#16283f; }
.lpsub { display:block; font-size: 14px; font-weight: 700; color:#44586e;
  margin-top: 1px; white-space: nowrap; }
.lppos { color:#0a7cff; font-weight: 800; font-size: 13px;
  letter-spacing:.06em; }

/* Home page: Top Player Props Today strip. */
.propstrip { display:flex; gap: 10px; overflow-x:auto; padding: 4px 2px 12px; }
.featcard { flex: 0 0 auto; width: 216px; background:#ffffff;
  border:1px solid #e3dcc8; border-top: 4px solid #0a7cff; border-radius: 16px;
  padding: 12px 14px; box-shadow: 0 2px 8px rgba(22,40,63,.07); }
.featcard:active { border-color:#0a7cff; }
.featcard .fname { font-size: 17px; font-weight: 900; }
.featcard .fteam { color:#0a7cff; font-weight: 800; font-size: 13px;
  letter-spacing:.06em; margin-top: 2px; }
.featcard .fline { font-size: 16px; font-weight: 900; margin-top: 8px; }
.featcard .fmeta { color:#44586e; font-weight: 700; font-size: 13px; margin-top: 6px; }

/* Player page. */
.phead { text-align:center; background:#ffffff; border:1px solid #e3dcc8;
  border-top: 4px solid #ffc933; border-radius: 16px;
  padding: 20px 14px 16px; margin-top: 14px;
  box-shadow: 0 2px 8px rgba(22,40,63,.07); }
.phead .pmeta { color:#0a7cff; letter-spacing:.18em; font-size: 14px;
  text-transform: uppercase; font-weight: 900; }
.phead .pname2 { font-size: 31px; font-weight: 900; margin-top: 6px; line-height: 1.1; }
.phead .ppos2 { color:#44586e; font-weight: 800; font-size: 16px; margin-top: 4px; }
.seasonrow { display:flex; flex-wrap:wrap; gap: 8px; justify-content:center;
  margin-top: 16px; }
.seasonchip { background:#fffdf7; border:2px solid #e7dfca; border-radius: 12px;
  padding: 8px 10px; text-align:center; min-width: 74px; }
.seasonchip .v { font-size: 20px; font-weight: 900; color:#16283f; }
.seasonchip .k { font-size: 12px; font-weight: 800; letter-spacing:.08em;
  color:#44586e; text-transform: uppercase; margin-top: 2px; }
.seaslab { color:#44586e; font-size: 13px; font-weight: 800; letter-spacing:.12em;
  text-transform: uppercase; margin-top: 10px; }
.logwrap { background:#ffffff; border:1px solid #e3dcc8; border-radius: 16px;
  overflow:hidden; box-shadow: 0 2px 8px rgba(22,40,63,.07); }
table.log { width:100%; border-collapse: collapse; }
table.log th { background:#16283f; color:#ffffff; font-size: 13px;
  letter-spacing:.08em; text-transform: uppercase; padding: 10px 8px;
  text-align: right; }
table.log th:first-child, table.log th:nth-child(2) { text-align: left; }
table.log td { padding: 10px 8px; text-align: right; font-weight: 700;
  font-size: 16px; border-top: 1px solid #eee7d3; }
table.log td:first-child { font-weight: 800; text-align: left; white-space: nowrap; }
table.log td:nth-child(2) { text-align: left; }
table.log tr:nth-child(even) td { background:#fffdf7; }
.acctbar { display:flex; flex-wrap:wrap; gap:8px; align-items:center;
  justify-content:center; padding: 10px 12px 2px; font-size: 15px;
  font-weight: 700; color:#44586e; text-align:center; }
.acctbar a { color:#0a7cff; font-weight: 800; }
.probtn { display:inline-block; padding: 9px 18px; border-radius: 999px;
  font-weight: 900; letter-spacing:.04em; color:#16283f !important;
  background: linear-gradient(180deg,#ffe066 0%,#ffc933 45%,#f5a300 100%);
  box-shadow: 0 2px 8px rgba(245,163,0,.45); }
.probtn.big { display:block; text-align:center; font-size: 19px;
  padding: 15px 18px; margin-top: 12px; }
.protag { display:inline-block; font-size: 12px; font-weight: 900;
  letter-spacing:.1em; color:#16283f; border-radius: 6px; padding: 2px 7px;
  vertical-align: middle; margin-left: 8px;
  background: linear-gradient(180deg,#ffe066,#ffc933 55%,#f5a300); }
.locked { background:#ffffff; border:2px dashed #d8cfae; border-radius:16px;
  padding: 18px 16px; text-align:center; box-shadow: 0 2px 8px rgba(22,40,63,.06); }
.locked .big { font-size: 19px; font-weight: 900; color:#16283f; }
.locked p { color:#44586e; margin-top: 6px; }
.vsgrid { display:grid; grid-template-columns: 1fr 1fr; gap: 12px; }
@media (max-width: 560px) { .vsgrid { grid-template-columns: 1fr; } }
.vscard { background:#ffffff; border:1px solid #e3dcc8; border-radius:16px;
  padding: 16px; box-shadow: 0 2px 8px rgba(22,40,63,.07); }
.vscard.pro { border: 3px solid #ffc933; }
.vscard h4 { font-size: 18px; font-weight: 900; margin-bottom: 8px; }
.vscard ul { list-style: none; }
.vscard li { padding: 5px 0 5px 24px; position: relative; font-size: 16px; }
.vscard li::before { content: "✓"; position: absolute; left: 2px;
  color:#0a7cff; font-weight: 900; }
.vscard li.no::before { content: "—"; color:#b9ac7f; }
.steps { background:#ffffff; border:1px solid #e3dcc8; border-radius:16px;
  padding: 16px 18px; box-shadow: 0 2px 8px rgba(22,40,63,.07); }
.steps ol { margin-left: 20px; }
.steps li { padding: 5px 0; font-size: 16px; }
.authform { background:#ffffff; border:1px solid #e3dcc8; border-radius:16px;
  padding: 18px 16px; box-shadow: 0 2px 8px rgba(22,40,63,.07); }
.authform label { display:block; font-weight: 800; font-size: 14px;
  letter-spacing:.06em; text-transform: uppercase; color:#44586e;
  margin: 12px 0 5px; }
.authform input { width:100%; font-size: 17px; padding: 12px;
  border: 2px solid #d8cfae; border-radius: 10px; }
.authform button { width:100%; margin-top: 16px; font-size: 18px;
  font-weight: 900; padding: 13px; border: none; border-radius: 999px;
  color:#16283f; cursor: pointer;
  background: linear-gradient(180deg,#ffe066 0%,#ffc933 45%,#f5a300 100%); }
.formerr { background:#fdecec; border:1px solid #e5a3a3; color:#7c1d1d;
  border-radius: 10px; padding: 10px 12px; font-weight: 700; }

/* My Slip — the Pro planning sheet. Add buttons are big tap targets;
   the slip page reuses .move/.propteam so it reads like the rest. */
.slipadd { margin-top: 10px; }
.slipbtn { display:inline-flex; align-items:center; min-height: 44px;
  padding: 8px 16px; border-radius: 999px; cursor: pointer;
  background:#ffffff; border: 2px solid #0a7cff; color:#0a7cff;
  font-size: 15px; font-weight: 900; letter-spacing:.03em; }
.slipbtn:active { background:#eaf3ff; }
.slipbtn.gold { border-color:#d98f00; color:#16283f;
  background: linear-gradient(180deg,#ffe066 0%,#ffc933 45%,#f5a300 100%); }
.slipok { background:#e9f7ee; border:1px solid #9fd3ae; color:#14532d;
  border-radius: 12px; padding: 12px 14px; font-weight: 800;
  margin-top: 14px; text-align:center; }
.slipok a { color:#0a7cff; font-weight: 900; }
.slipitem { display:flex; justify-content:space-between; align-items:center;
  gap:10px; padding: 12px 0; }
.slipitem + .slipitem { border-top: 1px solid #eee7d3; }
.slipitem .lab { font-weight: 900; font-size: 17px; }
.slipitem .det { color:#44586e; font-weight: 700; font-size: 15px;
  margin-top: 2px; }
.slipx { flex: 0 0 auto; min-height: 44px; padding: 8px 14px;
  border-radius: 999px; cursor: pointer; background:#ffffff;
  border: 2px solid #d8cfae; color:#7c1d1d; font-size: 14px;
  font-weight: 900; }
#sliptext { width:100%; font-size: 15px; line-height: 1.5; padding: 12px;
  border: 2px solid #d8cfae; border-radius: 10px; background:#fffdf7;
  color:#16283f; font-family: inherit; }
"""

HEADER = """
<div class="brandband">
  <img src="{{ url_for('static', filename='logo.png') }}" alt="AOBE Stats">
  <div class="tagline">Educated bets, not educated guesses.</div>
  <div class="sub">Hawks don't guess. They see.</div>
  <div class="sub">Hawk vision: every stat that decides the game, in one glance.</div>
  <div class="sub">Live football and basketball stats — baseball, hockey, soccer and more coming soon</div>
</div>
<div class="acctbar">
  {% if user %}
    <span>{{ user.email }}{% if user.pro %} · <b style="color:#b97e00">PRO</b>{% endif %}</span>
    {% if user.pro %}<a href="{{ url_for('slip_page') }}">My Slip</a>{% else %}<a href="{{ url_for('pro_page') }}">My Slip 🔒</a>{% endif %}
    {% if not user.pro %}<a class="probtn" href="{{ url_for('pro_page') }}">GO PRO</a>{% endif %}
    <a href="{{ url_for('logout') }}">Sign out</a>
  {% else %}
    <a href="{{ url_for('login') }}">Sign in</a>
    <a class="probtn" href="{{ url_for('pro_page') }}">GO PRO</a>
    <a href="{{ url_for('signup') }}">Create free account</a>
  {% endif %}
</div>
"""

SPORT_NAV = """
<nav class="leaguenav">
  {% for it in sport_items %}
  <a class="tab {{ 'on' if it.on else '' }}" href="{{ it.url }}">{{ it.name }}</a>
  {% endfor %}
</nav>
"""

LEAGUE_NAV = """
{% if league_items %}
<nav class="leaguenav lg row2">
  {% for it in league_items %}
  <a class="tab {{ 'on' if it.on else '' }}" href="{{ it.url }}">{{ it.name }}</a>
  {% endfor %}
</nav>
{% endif %}
"""

FOOTER = """
<footer class="disclaimer">
  <p style="text-align:center; font-weight:800; letter-spacing:.08em; color:#0a7cff; margin-bottom:10px;">HAWKS DON'T GUESS. THEY SEE.</p>
  <p><b>For information only.</b> The statistics shown here are facts about
  games already played or in progress, published for information and
  entertainment. No statistic, line, or trend on this site is a guarantee
  of any betting outcome, and nothing here is gambling advice.</p>
  <p style="margin-top:8px">AOBE Stats is not a sportsbook and takes no
  wagers. If gambling stops being fun, help is free and confidential:
  call or text 1-800-GAMBLER.</p>
</footer>
"""

HOME = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>AOBE Stats — Educated bets, not educated guesses.</title>
<style>""" + BASE_CSS + """</style></head>
<body>
""" + HEADER + SPORT_NAV + LEAGUE_NAV + """
<div class="wrap">
{% if featured %}
  <h2 class="league">Top Player Props Today</h2>
  <div class="propstrip">
  {% for f in featured %}
  <a class="featcard" href="{{ url_for('player_page', slug=f.slug) }}">
    <div class="fname">{{ f.name }}</div>
    <div class="fteam">{{ f.team_abbr }} · {{ f.matchup }}</div>
    <div class="fline">O/U {{ f.line }} {{ f.stat }}</div>
    <div class="hitbar">{% for i in range(f.of) %}<span class="seg {{ 'on' if i < f.hits }}"></span>{% endfor %}</div>
    <div class="fmeta">L10 avg {{ f.l10_avg }} · over in {{ f.hits }}/{{ f.of }}</div>
  </a>
  {% endfor %}
  </div>
{% endif %}
{% for league in leagues %}
  <h2 class="league">{{ league_names[league] }}</h2>
  {% for g in games if g.league == league %}
  <a class="card" href="{{ url_for('game_page', game_id=g.id) }}">
    <div class="row"><span class="team">{{ g.away }}</span>
      <span class="score">{{ g.away_score if g.away_score is not none else '' }}</span></div>
    <div class="row"><span class="team">{{ g.home }}</span>
      <span class="score">{{ g.home_score if g.home_score is not none else '' }}</span></div>
    <div class="meta">
      <span>{% if g.status == 'live' %}<span class="live-dot">● LIVE</span> · {% endif %}{{ g.detail }}</span>
      <span class="line">{{ g.card_line }}</span>
    </div>
  </a>
  {% endfor %}
{% endfor %}
""" + FOOTER + """
</div></body></html>
"""

SOON = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{{ soon.title }} — AOBE Stats</title>
<style>""" + BASE_CSS + """</style></head>
<body>
""" + HEADER + SPORT_NAV + LEAGUE_NAV + """
<div class="wrap">
<div class="soon">
  <div class="soonlogo"><img src="{{ url_for('static', filename='logo.png') }}" alt="AOBE Stats"></div>
  <div class="soonname">{{ soon.title }}</div>
  <div class="soonbig">Coming soon — the Hawk is watching.</div>
  <p class="soonsub">{{ soon.line }}</p>
  {% if soon.more_list %}
  <div class="chips">
    {% for s in soon.more_list %}<span class="chip">{{ s }}</span>{% endfor %}
  </div>
  <p class="soonsub">Each one joins the board in its turn.</p>
  {% endif %}
</div>
""" + FOOTER + """
</div></body></html>
"""

GAME = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{{ g.away }} vs {{ g.home }} — AOBE Stats</title>
{% if g.status == 'live' %}<meta http-equiv="refresh" content="45">{% endif %}
<style>""" + BASE_CSS + """</style></head>
<body>
""" + HEADER + """
<div class="wrap">
{% if request.args.get('slip_added') %}
<div class="slipok">Added ✓ — <a href="{{ url_for('slip_page') }}">view My Slip</a></div>
{% endif %}
<div class="gamenav">
  <a class="back" href="{{ url_for('home') }}">← All games</a>
  <a class="back" href="{{ url_for('home') }}?sport={{ g.sport }}&league={{ g.league }}">More {{ league_name }} →</a>
</div>
<div class="hero">
  <div class="lg">{{ league_name }}</div>
  <div class="clock {{ '' if g.status == 'live' else 'up' }}">
    {% if g.status == 'live' %}● LIVE · {% endif %}{{ g.detail }}</div>
  <div class="matchup">
    <div class="side">
      <div class="abbr">{{ g.away_abbr }}</div>
      <div class="name">{{ g.away }}</div>
      <div class="big">{{ g.away_score if g.away_score is not none else '–' }}</div>
    </div>
    <div class="vs">@</div>
    <div class="side">
      <div class="abbr">{{ g.home_abbr }}</div>
      <div class="name">{{ g.home }}</div>
      <div class="big">{{ g.home_score if g.home_score is not none else '–' }}</div>
    </div>
  </div>
</div>

<form class="slipadd" method="post" action="{{ url_for('slip_add') }}" style="text-align:center">
  <input type="hidden" name="label" value="{{ g.away }} @ {{ g.home }}">
  <input type="hidden" name="detail" value="Line now: {{ mv.spread.now_label }} · {{ mv.total.now_label }}">
  <input type="hidden" name="game_label" value="{{ g.away }} @ {{ g.home }}">
  <input type="hidden" name="source_url" value="{{ url_for('game_page', game_id=g.id) }}">
  <button class="slipbtn" type="submit">+ My Slip — this game</button>
</form>

{% if g.pitchers %}
<h3 class="block">Probable pitchers</h3>
<div class="move">
  <div class="vals"><span>{{ g.away_abbr }} · <b>{{ g.pitchers.away }}</b></span>
    <span>{{ g.home_abbr }} · <b>{{ g.pitchers.home }}</b></span></div>
</div>
{% endif %}

<h3 class="block">The numbers that matter{% if g.status != 'live' %} · season rates{% endif %}</h3>
<div class="statgrid">
  {% for label in stat_labels %}
  <div class="statcard">
    <div class="statlab">{{ label }}</div>
    <div class="statrow">
      <div class="statside">
        <div class="statnum">{{ g.stats.away[label] }}</div>
        <div class="statteam">{{ g.away_abbr }}</div>
      </div>
      <div class="statside">
        <div class="statnum">{{ g.stats.home[label] }}</div>
        <div class="statteam">{{ g.home_abbr }}</div>
      </div>
    </div>
  </div>
  {% endfor %}
</div>

{% if g.live_players %}
<h3 class="block">{{ 'Live Player Stats' if g.status == 'live' else 'Player Stats' }}{% if g.status == 'live' %} · as it happens{% endif %}</h3>
{% for side in ('away', 'home') %}
{% if g.live_players[side] %}
<div class="propteam">{{ g.live_players[side].team }} · {{ g.live_players[side].abbr }}</div>
<div class="logwrap">
<table class="log">
  <tr><th>Player</th>{% if g.sport == 'basketball' %}<th>Pts</th><th>Reb</th><th>Ast</th>{% else %}<th>Pass Yds</th><th>Rush Yds</th><th>Rec Yds</th>{% endif %}<th></th></tr>
  {% for r in g.live_players[side].rows %}
  <tr>
    <td>{{ r.name }}{% if r.position %} <span class="lppos">{{ r.position }}</span>{% endif %}</td>
    {% if g.sport == 'basketball' %}
    <td>{% if r.pts is not none %}<span class="lpnum">{{ r.pts }}</span>{% if r.pts_sub %}<span class="lpsub">{{ r.pts_sub }}</span>{% endif %}{% else %}—{% endif %}</td>
    <td>{% if r.reb is not none %}<span class="lpnum">{{ r.reb }}</span>{% if r.reb_sub %}<span class="lpsub">{{ r.reb_sub }}</span>{% endif %}{% else %}—{% endif %}</td>
    <td>{% if r.ast is not none %}<span class="lpnum">{{ r.ast }}</span>{% if r.ast_sub %}<span class="lpsub">{{ r.ast_sub }}</span>{% endif %}{% else %}—{% endif %}</td>
    {% else %}
    <td>{% if r.pass is not none %}<span class="lpnum">{{ r.pass }}</span>{% if r.pass_sub %}<span class="lpsub">{{ r.pass_sub }}</span>{% endif %}{% else %}—{% endif %}</td>
    <td>{% if r.rush is not none %}<span class="lpnum">{{ r.rush }}</span>{% if r.rush_sub %}<span class="lpsub">{{ r.rush_sub }}</span>{% endif %}{% else %}—{% endif %}</td>
    <td>{% if r.rec is not none %}<span class="lpnum">{{ r.rec }}</span>{% if r.rec_sub %}<span class="lpsub">{{ r.rec_sub }}</span>{% endif %}{% else %}—{% endif %}</td>
    {% endif %}
    <td><form method="post" action="{{ url_for('slip_add') }}">
      <input type="hidden" name="label" value="{{ r.name }}">
      <input type="hidden" name="detail" value="{{ r.slip_detail }}">
      <input type="hidden" name="game_label" value="{{ g.away }} @ {{ g.home }}">
      <input type="hidden" name="source_url" value="{{ url_for('game_page', game_id=g.id) }}">
      <button class="slipbtn" type="submit">+ My Slip</button>
    </form></td>
  </tr>
  {% endfor %}
</table>
</div>
{% endif %}
{% endfor %}
<p class="factnote">This game's box score — {% if g.sport == 'basketball' %}points, rebounds and assists{% else %}passing, rushing and receiving yards{% endif %}{% if g.status == 'live' %}, updated as the game goes{% endif %}. Facts from the feed, not a prediction.</p>
{% endif %}

{% if prop_groups %}
<h3 class="block">Player Props</h3>
{% for grp in prop_groups %}
<div class="propteam">{{ grp.team }} · {{ grp.abbr }}</div>
{% for p in grp.players %}
<div class="propcard">
  <div class="proprow"><a class="pname" href="{{ url_for('player_page', slug=p.slug) }}">{{ p.name }}</a>
    <span class="ppos">{{ p.position }} · {{ p.team_abbr }}</span></div>
  {% for prop in p.props %}
  <div class="propblock">
    <div class="propmain"><span class="pline">O/U {{ prop.line }} {{ prop.stat }}</span>
      <span class="pl10">L10 avg {{ prop.l10_avg }}</span></div>
    <div class="hitbar">{% for i in range(prop.of) %}<span class="seg {{ 'on' if i < prop.hits }}"></span>{% endfor %}</div>
    <div class="hittext">Hit the over in {{ prop.hits }} of last {{ prop.of }}</div>
    <form class="slipadd" method="post" action="{{ url_for('slip_add') }}">
      <input type="hidden" name="label" value="{{ p.name }}">
      <input type="hidden" name="detail" value="O/U {{ prop.line }} {{ prop.stat }} · L10 avg {{ prop.l10_avg }}">
      <input type="hidden" name="game_label" value="{{ g.away }} @ {{ g.home }}">
      <input type="hidden" name="source_url" value="{{ url_for('game_page', game_id=g.id) }}">
      <button class="slipbtn" type="submit">+ My Slip</button>
    </form>
  </div>
  {% endfor %}
  <div class="tapmore"><a href="{{ url_for('player_page', slug=p.slug) }}" style="color:#0a7cff">Tap for full player page →</a></div>
</div>
{% endfor %}
{% endfor %}
{% endif %}

<h3 class="block">Line movement</h3>
<div class="move">
  <div class="ttl">Spread</div>
  <div class="vals"><span>Opened <b>{{ mv.spread.open_label }}</b></span>
    <span>Now <b>{{ mv.spread.now_label }}</b></span></div>
  <div class="track"><div class="zero"></div>
    <div class="marker open" style="left: {{ mv.spread.open_pct }}%"></div>
    <div class="marker now" style="left: {{ mv.spread.now_pct }}%"></div>
  </div>
  <div class="legend"><span><span class="dot b"></span>Opening</span>
    <span><span class="dot g"></span>Current</span></div>
  <div class="note">{{ mv.spread.text }}</div>
</div>
<div class="move">
  <div class="ttl">Total (Over/Under)</div>
  <div class="vals"><span>Opened <b>{{ mv.total.open_label }}</b></span>
    <span>Now <b>{{ mv.total.now_label }}</b></span></div>
  <div class="track"><div class="zero"></div>
    <div class="marker open" style="left: {{ mv.total.open_pct }}%"></div>
    <div class="marker now" style="left: {{ mv.total.now_pct }}%"></div>
  </div>
  <div class="legend"><span><span class="dot b"></span>Opening</span>
    <span><span class="dot g"></span>Current</span></div>
  <div class="note">{{ mv.total.text }}</div>
</div>

<h3 class="block">Line movement history<span class="protag">PRO</span></h3>
{% if user and user.pro %}
  {% if hist %}
  <div class="logwrap">
  <table class="log">
    <tr><th>Time (Denver)</th><th>Spread</th><th>Total</th></tr>
    {% for h in hist %}
    <tr><td>{{ h.when }}</td><td>{{ h.spread }}</td><td>{{ h.total }}</td></tr>
    {% endfor %}
  </table>
  </div>
  <p class="factnote">Every point is recorded the moment this line moves.
  Facts, not a prediction.</p>
  {% else %}
  <div class="move"><div class="note">History is building — a new point is
  recorded every time this line moves.</div></div>
  {% endif %}
{% else %}
<div class="locked">
  <div class="big">🔒 Every move this line has made</div>
  <p>Pro members see the full history — every spread and total change,
  from the first snapshot to right now.{% if hist %} This line has already
  moved {{ hist|length }} time{{ 's' if hist|length != 1 }}.{% endif %}</p>
  <a class="probtn big" href="{{ url_for('pro_page') }}">Unlock with Pro — $9.99/mo</a>
  <p style="margin-top:10px">Already paid? <a href="{{ url_for('login') }}" style="color:#0a7cff; font-weight:800">Sign in</a></p>
</div>
{% endif %}

<h3 class="block">Injuries</h3>
<div class="inj">
  {% for inj in g.injuries %}
  <div class="item">
    <span class="who">{{ inj.team }} · {{ inj.player }}</span>
    <span class="st {{ inj.status|lower }}">{{ inj.status }}</span>
    <div class="note">{{ inj.note }}</div>
  </div>
  {% else %}
  <div class="item"><span class="who">No injuries reported.</span></div>
  {% endfor %}
</div>
""" + FOOTER + """
</div></body></html>
"""


PLAYER = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{{ p.name }} — AOBE Stats</title>
<style>""" + BASE_CSS + """</style></head>
<body>
""" + HEADER + """
<div class="wrap">
{% if request.args.get('slip_added') %}
<div class="slipok">Added ✓ — <a href="{{ url_for('slip_page') }}">view My Slip</a></div>
{% endif %}
<div class="gamenav">
  <a class="back" href="{{ url_for('home') }}">← All games</a>
  {% if g %}<a class="back" href="{{ url_for('game_page', game_id=g.id) }}">← {{ g.away_abbr }} @ {{ g.home_abbr }}</a>{% endif %}
</div>
<div class="phead">
  <div class="pmeta">{{ league_name }} · {{ p.team }}</div>
  <div class="pname2">{{ p.name }}</div>
  <div class="ppos2">{{ p.position }} · {{ p.team_abbr }}</div>
  <div class="seasonrow">
    {% for k, v in p.season.items() %}
    <div class="seasonchip"><div class="v">{{ v }}</div><div class="k">{{ k }}</div></div>
    {% endfor %}
  </div>
  <div class="seaslab">Season averages</div>
</div>

<h3 class="block">Prop hit rates</h3>
{% for prop in p.props %}
<div class="move">
  <div class="ttl">{{ prop.market }}</div>
  <div class="vals"><span>Line <b>O/U {{ prop.line }}</b></span>
    <span>Last 10 avg <b>{{ prop.l10_avg }}</b></span></div>
  <div class="hitbar lg">{% for i in range(prop.of) %}<span class="seg {{ 'on' if i < prop.hits }}"></span>{% endfor %}</div>
  <div class="hittext">Hit the over in {{ prop.hits }} of last {{ prop.of }}</div>
  <form class="slipadd" method="post" action="{{ url_for('slip_add') }}">
    <input type="hidden" name="label" value="{{ p.name }}">
    <input type="hidden" name="detail" value="O/U {{ prop.line }} {{ prop.market }} · L10 avg {{ prop.l10_avg }}">
    <input type="hidden" name="game_label" value="{% if g %}{{ g.away }} @ {{ g.home }}{% else %}{{ p.team }}{% endif %}">
    <input type="hidden" name="source_url" value="{{ url_for('player_page', slug=p.slug) }}">
    <button class="slipbtn" type="submit">+ My Slip</button>
  </form>
</div>
{% endfor %}
<p class="factnote">Hit rates are past results — facts from the last 10 games,
not a prediction of the next one.</p>

<h3 class="block">Last 10 games</h3>
<div class="logwrap">
<table class="log">
  <tr><th>Date</th><th>Opp</th>{% for c in p.log_columns %}<th>{{ c }}</th>{% endfor %}</tr>
  {% for row in p.log %}
  <tr><td>{{ row.date }}</td><td>{{ row.opp }}</td>{% for c in p.log_columns %}<td>{{ row.stats[c] }}</td>{% endfor %}</tr>
  {% endfor %}
</table>
</div>
""" + FOOTER + """
</div></body></html>
"""


PRO = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Go Pro — AOBE Stats</title>
<style>""" + BASE_CSS + """</style></head>
<body>
""" + HEADER + """
<div class="wrap">
<h3 class="block">AOBE Stats Pro</h3>
{% if request.args.get('slip') %}
<div class="locked" style="margin-bottom:14px">
  <div class="big">🔒 My Slip is a Pro feature</div>
  <p>My Slip is your planning sheet: tap <b>+ My Slip</b> on any player,
  prop, or line and it is saved to one sheet you can copy and take with
  you — so you never forget the parlay you were building. It is a memory
  tool only; AOBE Stats doesn't take bets. Pro members get it today,
  along with line-movement history.</p>
</div>
{% endif %}
<div class="vsgrid">
  <div class="vscard">
    <h4>Free — forever</h4>
    <ul>
      <li>Live scores on every game</li>
      <li>Glance stat cards — the numbers that matter</li>
      <li>The current line on every game</li>
      <li>Player props with last-10 hit rates</li>
      <li>No card, no trial, never taken back</li>
    </ul>
  </div>
  <div class="vscard pro">
    <h4>Pro — $9.99/mo or $79/yr</h4>
    <ul>
      <li>Line movement history on every game page — live now</li>
      <li>My Slip — the tap-to-save planning sheet for the players and lines you like — live now</li>
      <li>Deep stat sheet — rolling out to Pro members next</li>
      <li>Trends &amp; head-to-head — rolling out to Pro members next</li>
      <li>Injury alerts — rolling out to Pro members next</li>
      <li>Founding price, locked in — it never goes up for you</li>
    </ul>
  </div>
</div>

<div class="move" style="margin-top:14px">
  <div class="ttl">Straight talk</div>
  <div class="note">Pro today is line-movement history — every move a line
  has made, on every game page — plus My Slip, the planning sheet where
  you tap + My Slip on any player or line and keep the ones you like
  together. Both live right now. The deep stat sheet,
  trends &amp; head-to-head, and injury alerts roll out to Pro members
  next, at this same locked founding price. We will never sell you a
  feature that is not built yet as if it were already here.</div>
</div>

<h3 class="block">What happens after you pay</h3>
<div class="steps">
  <ol>
    <li>Pick monthly or yearly below — you go to Stripe's secure checkout.</li>
    <li>Pay — Stripe emails your receipt.</li>
    <li>Create a free account here with the <b>same email</b> you paid with.</li>
    <li>We match your payment to your account and switch Pro on — usually
    within the hour, always within one business day. Your confirmation
    email comes from thestandardgloryshop@gmail.com.</li>
    <li>Sign in and the Pro sections open. Cancel anytime in Stripe —
    Pro stays on until the end of the period you paid for.</li>
  </ol>
</div>

{% if user and user.pro %}
<div class="move" style="margin-top:14px">
  <div class="note">You are Pro — thank you. Every Pro section is already
  open on your account.</div>
</div>
{% else %}
<a class="probtn big" href="{{ stripe_monthly }}">Go Pro — $9.99/month</a>
<a class="probtn big" href="{{ stripe_yearly }}">Go Pro — $79/year · Save $40</a>
{% if user %}
<p class="factnote" style="margin-top:10px">Signed in as {{ user.email }} —
pay with this same email and step 4 is automatic to match.</p>
{% else %}
<p class="factnote" style="margin-top:10px">Already paid?
<a href="{{ url_for('login') }}" style="color:#0a7cff; font-weight:800">Sign in</a>
— or <a href="{{ url_for('signup') }}" style="color:#0a7cff; font-weight:800">create
your free account</a> with the email you paid with.</p>
{% endif %}
{% endif %}

<div class="move" style="margin-top:14px">
  <div class="note">And the free board stays free forever — live scores,
  glance stat cards, and the current line on every game, no card, ever.
  Pro pays for the history and the deep tools; it never takes the free
  board away.</div>
</div>
""" + FOOTER + """
</div></body></html>
"""

SLIP = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>My Slip — AOBE Stats</title>
<style>""" + BASE_CSS + """</style></head>
<body>
""" + HEADER + """
<div class="wrap">
<h3 class="block">My Slip</h3>
<p class="factnote" style="margin-bottom:14px">My Slip — your planning
sheet. AOBE Stats doesn't take bets; this is just so you don't forget
what you liked.</p>
{% if not user or not user.pro %}
<div class="locked">
  <div class="big">🔒 My Slip is a Pro feature</div>
  <p>Tap <b>+ My Slip</b> on any player, prop, or line and it lands here —
  one sheet you can copy and take with you, so the parlay you were
  building never slips your mind.</p>
  <a class="probtn big" href="{{ url_for('pro_page') }}">Unlock with Pro — $9.99/mo</a>
  {% if not user %}<p style="margin-top:10px">Already paid? <a href="{{ url_for('login') }}" style="color:#0a7cff; font-weight:800">Sign in</a></p>{% endif %}
</div>
{% elif groups %}
{% for grp in groups %}
<div class="propteam">{{ grp.game_label }}</div>
<div class="move">
  {% for it in grp.entries %}
  <div class="slipitem">
    <div><div class="lab">{{ it.label }}</div>
      {% if it.detail %}<div class="det">{{ it.detail }}</div>{% endif %}
      {% if it.source_url %}<div class="det"><a href="{{ it.source_url }}" style="color:#0a7cff; font-weight:800">Back to the game →</a></div>{% endif %}
    </div>
    <form method="post" action="{{ url_for('slip_remove') }}">
      <input type="hidden" name="item_id" value="{{ it.id }}">
      <button class="slipx" type="submit">Remove</button>
    </form>
  </div>
  {% endfor %}
</div>
{% endfor %}

<h3 class="block">Take it with you</h3>
<div class="move">
  <div class="note" style="margin-bottom:10px">Copy your slip and paste it
  into your sportsbook app or your notes — your sheet, your call.</div>
  <textarea id="sliptext" rows="{{ text_rows }}" readonly>{{ slip_text }}</textarea>
  <button class="slipbtn gold" type="button" id="copybtn" style="margin-top:12px">Copy my slip</button>
  <span id="copied" style="margin-left:10px; font-weight:800; color:#2e7d4f"></span>
</div>

<form method="post" action="{{ url_for('slip_clear') }}" onsubmit="return confirm('Clear your whole slip? This cannot be undone.')" style="margin-top:16px; text-align:center">
  <button class="slipx" type="submit">Clear slip</button>
</form>
<script>
(function () {
  var btn = document.getElementById('copybtn');
  var ta = document.getElementById('sliptext');
  var done = document.getElementById('copied');
  btn.addEventListener('click', function () {
    function ok() { done.textContent = 'Copied ✓'; }
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(ta.value).then(ok, function () {
        ta.focus(); ta.select(); if (document.execCommand('copy')) { ok(); }
      });
    } else {
      ta.focus(); ta.select(); if (document.execCommand('copy')) { ok(); }
    }
  });
})();
</script>
{% else %}
<div class="locked">
  <div class="big">Your slip is empty</div>
  <p>Head to any game page and tap <b>+ My Slip</b> on a player, a prop,
  or the game line — it will be waiting for you here.</p>
  <a class="probtn big" href="{{ url_for('home') }}">See today's games</a>
</div>
{% endif %}
""" + FOOTER + """
</div></body></html>
"""

LOGIN = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Sign in — AOBE Stats</title>
<style>""" + BASE_CSS + """</style></head>
<body>
""" + HEADER + """
<div class="wrap">
<h3 class="block">Sign in</h3>
<form class="authform" method="post" action="{{ url_for('login') }}">
  {% if error %}<div class="formerr">{{ error }}</div>{% endif %}
  <label for="email">Email</label>
  <input id="email" name="email" type="email" autocomplete="email" required>
  <label for="password">Password</label>
  <input id="password" name="password" type="password" autocomplete="current-password" required>
  <button type="submit">Sign in</button>
  <p class="factnote" style="margin-top:12px">No account yet?
  <a href="{{ url_for('signup') }}" style="color:#0a7cff; font-weight:800">Create a free account</a> —
  it takes a few seconds and the free board is free forever.</p>
</form>
""" + FOOTER + """
</div></body></html>
"""

SIGNUP = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Create free account — AOBE Stats</title>
<style>""" + BASE_CSS + """</style></head>
<body>
""" + HEADER + """
<div class="wrap">
<h3 class="block">Create your free account</h3>
<form class="authform" method="post" action="{{ url_for('signup') }}">
  {% if error %}<div class="formerr">{{ error }}</div>{% endif %}
  <label for="email">Email</label>
  <input id="email" name="email" type="email" autocomplete="email" required>
  <label for="password">Password (8+ characters)</label>
  <input id="password" name="password" type="password" autocomplete="new-password" required>
  <label for="password2">Password again</label>
  <input id="password2" name="password2" type="password" autocomplete="new-password" required>
  <button type="submit">Create free account</button>
  <p class="factnote" style="margin-top:12px">Free forever — no card.
  Paid for Pro on Stripe? Use the <b>same email</b> here so we can match
  your payment and switch Pro on.</p>
  <p class="factnote" style="margin-top:8px">Already have an account?
  <a href="{{ url_for('login') }}" style="color:#0a7cff; font-weight:800">Sign in</a></p>
</form>
""" + FOOTER + """
</div></body></html>
"""

ADMIN_STATS = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Visit counts — AOBE Stats admin</title>
<style>""" + BASE_CSS + """</style></head>
<body>
""" + HEADER + """
<div class="wrap">
<h3 class="block">Visits — private admin</h3>
<div class="move">
  <div class="ttl">Today — {{ today }} (Denver)</div>
  <div class="vals"><span>Home <b>{{ today_counts.get('home', 0) }}</b></span>
    <span>Game pages <b>{{ today_counts.get('game', 0) }}</b></span></div>
  <div class="vals"><span>Player pages <b>{{ today_counts.get('player', 0) }}</b></span>
    <span>Pro page <b>{{ today_counts.get('pro', 0) }}</b></span></div>
  <div class="note">Today's total: {{ today_total }} · All-time total: {{ all_time }}</div>
</div>
<h3 class="block">Last 14 days</h3>
<div class="logwrap">
<table class="log">
  <tr><th>Day</th><th>Home</th><th>Game</th><th>Player</th><th>Pro</th><th>Total</th></tr>
  {% for d in days %}
  <tr><td>{{ d.day }}</td><td>{{ d.counts.get('home', 0) }}</td><td>{{ d.counts.get('game', 0) }}</td><td>{{ d.counts.get('player', 0) }}</td><td>{{ d.counts.get('pro', 0) }}</td><td>{{ d.total }}</td></tr>
  {% endfor %}
</table>
</div>
<p class="factnote">Counts only — no IPs and no visitor details are stored.</p>
""" + FOOTER + """
</div></body></html>
"""


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

@app.route("/")
def home():
    games = provider.todays_games()
    for g in games:
        g["card_line"] = card_line(g)
    # Only real-data leagues ever reach a board. The mock slates for
    # sports whose feeds have not lit up (hockey, soccer, baseball)
    # stay hidden everywhere; those sports get a coming-soon page.
    games = [g for g in games if g["league"] in DATA_LEAGUES]

    sport = request.args.get("sport", "")
    if sport not in SPORT_NAMES:
        sport = ""
    league = request.args.get("league", "")
    if league:
        owner = LEAGUE_SPORT.get(league)
        if owner is None:
            league = ""
        else:
            sport = owner  # a league link always lands in its own sport
    if sport and league and league not in SPORT_LEAGUES.get(sport, []):
        league = ""

    base = url_for("home")
    sport_items = [{"name": "All Sports", "url": base, "on": not sport}]
    for code in SPORT_ORDER:
        sport_items.append({
            "name": SPORT_NAMES[code],
            "url": f"{base}?sport={code}",
            "on": sport == code,
        })

    league_items = []
    if sport and SPORT_LEAGUES.get(sport):
        league_items.append({
            "name": f"All {SPORT_NAMES[sport]}",
            "url": f"{base}?sport={sport}",
            "on": not league,
        })
        for lg in SPORT_LEAGUES[sport]:
            league_items.append({
                "name": LEAGUE_NAMES[lg],
                "url": f"{base}?sport={sport}&league={lg}",
                "on": league == lg,
            })

    # Coming soon: a sport with no live-data league on the board yet
    # (no leagues at all, like MMA — or leagues whose feeds have not lit
    # up, like hockey/soccer/baseball), or a single league (e.g. WNBA)
    # whose data has not lit up. No fake stats, ever.
    soon = None
    if sport and not any(lg in DATA_LEAGUES
                         for lg in SPORT_LEAGUES.get(sport, [])):
        soon = {
            "title": SPORT_NAMES[sport],
            "line": f"{SPORT_NAMES[sport]} joins the board soon — the stats, "
                    "the lines, the injuries, all of it, the moment the Hawk lands.",
        }
        if sport == "more":
            soon["more_list"] = MORE_SPORTS
    elif league and league not in DATA_LEAGUES:
        soon = {
            "title": LEAGUE_NAMES[league],
            "line": f"The {LEAGUE_NAMES[league]} joins the board soon — the stats, "
                    "the lines, the injuries, all of it, the moment the Hawk lands.",
        }
    if soon is not None:
        return render_template_string(
            SOON, soon=soon, sport_items=sport_items, league_items=league_items,
        )

    if league:
        view = [g for g in games if g["league"] == league]
        leagues = [league] if view else []
    elif sport:
        view = [g for g in games if g["sport"] == sport]
        leagues = [lg for lg in LEAGUE_ORDER if any(g["league"] == lg for g in view)]
    else:
        view = games
        leagues = [lg for lg in LEAGUE_ORDER if any(g["league"] == lg for g in view)]
    # The featured-props strip belongs to the full All Sports board only.
    featured = provider.featured_props() if not sport and not league else []
    return render_template_string(
        HOME,
        games=view,
        leagues=leagues,
        league_names=LEAGUE_NAMES,
        sport_items=sport_items,
        league_items=league_items,
        featured=featured,
    )


@app.route("/game/<int:game_id>")
def game_page(game_id):
    g = provider.game(game_id)
    if g is None:
        abort(404)
    if g["league"] not in DATA_LEAGUES:
        # A mock game from a sport whose feed has not lit up: never
        # render it as a real game page — the sport page says
        # "Coming soon" instead.
        return redirect(f"{url_for('home')}?sport={g['sport']}")
    if g.get("live_players"):
        for side in ("away", "home"):
            block = g["live_players"].get(side) or {}
            for r in block.get("rows", []):
                r["slip_detail"] = _slip_line_detail(
                    g["sport"], g["status"], r)
    labels = list(g["stats"]["away"].keys())
    players = provider.players_for_game(game_id)
    prop_groups = []
    for abbr, team in ((g["away_abbr"], g["away"]), (g["home_abbr"], g["home"])):
        ps = [p for p in players if p["team_abbr"] == abbr]
        if ps:
            prop_groups.append({"team": team, "abbr": abbr, "players": ps})
    return render_template_string(
        GAME, g=g, mv=movement(g), stat_labels=labels,
        league_name=LEAGUE_NAMES.get(g["league"], g["league"]),
        prop_groups=prop_groups, hist=history_rows(g),
    )


@app.route("/player/<slug>")
def player_page(slug):
    p = provider.player(slug)
    if p is None:
        abort(404)
    return render_template_string(
        PLAYER, p=p, g=provider.game(p["game_id"]),
        league_name=LEAGUE_NAMES.get(p["league"], p["league"]),
    )


@app.route("/pro")
def pro_page():
    return render_template_string(PRO)


# ---------------------------------------------------------------------------
# My Slip — the Pro planning sheet.
#
# A memory tool, nothing more: a member taps + My Slip on a player prop,
# a live-stats row, or a game line, and the pick is saved to one sheet
# they can copy and take with them. AOBE Stats takes no bets, links to
# no sportsbook, and never turns a slip into a wager — the page says so.
# Adding is Pro-only: free and signed-out taps land on the /pro pitch.
# ---------------------------------------------------------------------------

@app.route("/slip")
def slip_page():
    user = current_user()
    groups, slip_text = [], ""
    if user and user["pro"]:
        conn = _db()
        rows = conn.execute(
            "SELECT * FROM slip_items WHERE user_id = ? ORDER BY id",
            (user["id"],)).fetchall()
        conn.close()
        by_game = {}
        for r in rows:
            by_game.setdefault(r["game_label"], []).append(dict(r))
        groups = [{"game_label": gl, "entries": items}
                  for gl, items in by_game.items()]
        if rows:
            lines = ["MY SLIP — AOBE Stats (aobestats.com)",
                     f"Member: {user['email']}", ""]
            for grp in groups:
                lines.append(f"— {grp['game_label']} —")
                for it in grp["entries"]:
                    line = f"• {it['label']}"
                    if it["detail"]:
                        line += f" — {it['detail']}"
                    lines.append(line)
                lines.append("")
            lines.append("Planning sheet only — AOBE Stats doesn't take bets.")
            slip_text = "\n".join(lines)
    text_rows = min(24, max(6, slip_text.count("\n") + 2)) if slip_text else 6
    return render_template_string(
        SLIP, groups=groups, slip_text=slip_text, text_rows=text_rows)


@app.route("/slip/add", methods=["POST"])
def slip_add():
    user = current_user()
    if not user or not user["pro"]:
        return redirect(url_for("pro_page") + "?slip=1")
    label = (request.form.get("label") or "").strip()[:120]
    if not label:
        return redirect(url_for("home"))
    detail = (request.form.get("detail") or "").strip()[:240]
    game_label = (request.form.get("game_label") or "").strip()[:160]
    source_url = (request.form.get("source_url") or "").strip()[:300]
    if not source_url.startswith("/") or source_url.startswith("//"):
        source_url = url_for("home")
    conn = _db()
    conn.execute(
        "INSERT INTO slip_items (user_id, created_at, label, detail, "
        "game_label, source_url) VALUES (?, ?, ?, ?, ?, ?)",
        (user["id"], _now_iso(), label, detail, game_label, source_url))
    conn.commit()
    conn.close()
    sep = "&" if "?" in source_url else "?"
    return redirect(source_url + sep + "slip_added=1")


@app.route("/slip/remove", methods=["POST"])
def slip_remove():
    user = current_user()
    if not user or not user["pro"]:
        return redirect(url_for("pro_page") + "?slip=1")
    try:
        item_id = int(request.form.get("item_id") or 0)
    except ValueError:
        item_id = 0
    conn = _db()
    conn.execute("DELETE FROM slip_items WHERE id = ? AND user_id = ?",
                 (item_id, user["id"]))
    conn.commit()
    conn.close()
    return redirect(url_for("slip_page"))


@app.route("/slip/clear", methods=["POST"])
def slip_clear():
    user = current_user()
    if not user or not user["pro"]:
        return redirect(url_for("pro_page") + "?slip=1")
    conn = _db()
    conn.execute("DELETE FROM slip_items WHERE user_id = ?", (user["id"],))
    conn.commit()
    conn.close()
    return redirect(url_for("slip_page"))


@app.route("/signup", methods=["GET", "POST"])
def signup():
    error = None
    if request.method == "POST":
        email = (request.form.get("email") or "").strip().lower()
        pw = request.form.get("password") or ""
        pw2 = request.form.get("password2") or ""
        if not email or "@" not in email:
            error = "Enter a valid email address."
        elif len(pw) < 8:
            error = "Password must be at least 8 characters."
        elif pw != pw2:
            error = "The two passwords do not match — try again."
        else:
            conn = _db()
            try:
                cur = conn.execute(
                    "INSERT INTO users (email, pw_hash, pro, created_at) "
                    "VALUES (?, ?, 0, ?)",
                    (email, generate_password_hash(pw), _now_iso()))
                conn.commit()
                user_id = cur.lastrowid
            except sqlite3.IntegrityError:
                user_id = None
            conn.close()
            if user_id is None:
                error = ("That email already has an account — "
                         "sign in instead.")
            else:
                # Land new accounts on /pro: it explains the free board
                # and, for Stripe payers, confirms the match step.
                return _start_session(make_response(redirect(url_for("pro_page"))),
                                      user_id)
    return render_template_string(SIGNUP, error=error)


@app.route("/login", methods=["GET", "POST"])
def login():
    error = None
    if request.method == "POST":
        email = (request.form.get("email") or "").strip().lower()
        pw = request.form.get("password") or ""
        conn = _db()
        row = conn.execute(
            "SELECT id, pw_hash FROM users WHERE email = ?",
            (email,)).fetchone()
        conn.close()
        if row and check_password_hash(row["pw_hash"], pw):
            nxt = request.args.get("next") or ""
            if not nxt.startswith("/") or nxt.startswith("//"):
                nxt = url_for("home")
            return _start_session(make_response(redirect(nxt)), row["id"])
        error = ("That email and password do not match. Try again, or "
                 "create a free account.")
    return render_template_string(LOGIN, error=error)


@app.route("/logout")
def logout():
    token = request.cookies.get(SESSION_COOKIE)
    if token:
        conn = _db()
        conn.execute("DELETE FROM sessions WHERE token = ?", (token,))
        conn.commit()
        conn.close()
    resp = make_response(redirect(url_for("home")))
    resp.delete_cookie(SESSION_COOKIE)
    return resp


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "5057"))
    app.run(host="0.0.0.0", port=port)
