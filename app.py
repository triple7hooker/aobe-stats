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

import atexit
import hashlib
import json
import math
import os
import re
import secrets
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from flask import (Flask, abort, jsonify, make_response, redirect,
                   render_template_string, request, url_for)
from werkzeug.security import check_password_hash, generate_password_hash

import apisports
import oddsapi
import ufc_profiles
from provider import get_provider, season_scoring

# The serving app opts in to background warming of live games'
# detail layers (provider._maybe_warm_live): a click on a live
# game should be served from caches, not pay the cold build.
os.environ.setdefault("AOBE_WARM_LIVE", "1")

app = Flask(__name__)

# ---------------------------------------------------------------------------
# Maintenance gate (owner's kill switch).
#
# When the MAINTENANCE_MODE environment variable is "on", every public
# route serves one clean branded maintenance page with HTTP 503 — no
# scores, no data, and no provider crawl or feed fetch is triggered.
# /admin/* stays live behind its key so state can be verified while the
# gate is up, and /static/* still serves so assets load normally.
# A request carrying the admin key as ?key=... also passes the gate, so
# the owner can verify fixed pages before reopening to the public.
# With the variable unset or not "on", the site behaves exactly as usual.
# ---------------------------------------------------------------------------

MAINTENANCE_PAGE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<link rel="manifest" href="/manifest.json">
<title>AOBE Stats — Back Momentarily</title>
<style>
  body { margin: 0; min-height: 100vh; display: flex; align-items: center;
         justify-content: center; background: #0b1220; color: #ffffff;
         font-family: Arial, Helvetica, sans-serif; text-align: center; }
  .box { padding: 2rem 1.5rem; max-width: 34rem; }
  .brand { font-size: 2.6rem; font-weight: 800; letter-spacing: .02em;
           color: #0090f0; margin: 0 0 .5rem; }
  .tagline { font-size: 1.15rem; font-style: italic; color: #ffd75e;
             margin: 0 0 1.75rem; }
  .msg { font-size: 1.25rem; line-height: 1.5; margin: 0; }
</style>
</head>
<body>
  <div class="box">
    <p class="brand">AOBE Stats</p>
    <p class="tagline">Educated bets, not educated guesses.</p>
    <p class="msg">We&rsquo;re down for a quick tune-up and will be back
       momentarily.</p>
  </div>
</body>
</html>
"""


@app.before_request
def _maintenance_gate():
    if os.environ.get("MAINTENANCE_MODE", "").strip().lower() != "on":
        return None
    if request.path.startswith("/admin/") or \
            request.path.startswith("/static/"):
        return None
    if _admin_ok(request.args.get("key", "")):
        return None
    resp = make_response(MAINTENANCE_PAGE, 503)
    resp.headers["Content-Type"] = "text/html; charset=utf-8"
    resp.headers["Retry-After"] = "300"
    return resp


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
# Founding Member offer (first 10 paid Pro signups, locked rate).
# Empty until the real founding payment links exist: the /pro page
# renders the founding section ONLY when both links are non-empty.
STRIPE_FOUNDING_MONTHLY = os.environ.get(
    "AOBE_STRIPE_FOUNDING_MONTHLY", "https://buy.stripe.com/00weVdeaq1903Wy5d40gw09")
STRIPE_FOUNDING_YEARLY = os.environ.get(
    "AOBE_STRIPE_FOUNDING_YEARLY", "https://buy.stripe.com/9B66oH0jA41c2Su8pg0gw0a")
SUPPORT_EMAIL = "aobeinc.27@gmail.com"

# The public domain every canonical URL, the sitemap and robots.txt
# point at (SEO pack, Dec 15, 2026) — the site also answers on its
# Render hostname, but aobestats.com is the one address search
# engines should index.
SITE_URL = "https://aobestats.com"

# 7-day free Pro trial (Randy's terms, Dec 13, 2026): card up front,
# converts on day 8 unless cancelled, plain terms on /pro BEFORE the
# card, a reminder email on day 6, and a cancel button on /account.
# The trial payment links are created in the Stripe dashboard (the
# connector's Stripe writes fail, so links are dashboard-only) and
# land here through the environment; empty until then, and the /pro
# trial section renders ONLY when both links are set — the same
# pattern as the founding links. A trial signup is recorded on the
# user row (trial_end / trial_plan / trial_reminded) by the order
# watch via /admin/member or trial_reminders.py --mark-trial, which
# is also what the day-6 reminder job reads. STRIPE_PORTAL_URL is
# the Stripe customer-portal link for the one-click cancel button;
# empty falls back to a "email us to cancel" button (the support
# inbox is watched every 30 minutes).
STRIPE_TRIAL_MONTHLY = os.environ.get("AOBE_STRIPE_TRIAL_MONTHLY", "")
STRIPE_TRIAL_YEARLY = os.environ.get("AOBE_STRIPE_TRIAL_YEARLY", "")
STRIPE_PORTAL_URL = os.environ.get("AOBE_STRIPE_PORTAL_URL", "")
TRIAL_DAYS = 7
TRIAL_PRICES = {"monthly": "$9.99/month", "yearly": "$79/year"}

# Free Pro Sunday — Sun Dec 13, 2026: every Pro section is open to
# every visitor until midnight Denver tonight. Self-closing: when the
# clock passes, the gates come back on their own — no second deploy.
FREE_PRO_END = datetime(2026, 12, 14, 0, 0, tzinfo=DENVER)

# PRO_PAYWALL — the master switch for every Pro gate (Dec 15, 2026:
# Randy converted AOBE Stats to FREE). Default "off": every visitor,
# signed in or not, gets the full props board, the full Hawk's Edge,
# the full line history and every stat — nothing content-wise asks
# for payment. Accounts still work (the email list is an asset) and
# My Ticket still needs a sign-in, since a ticket belongs to
# somebody. The Stripe links, checkout, portal and trial machinery
# stay in place, dormant: set PRO_PAYWALL=on in the environment and
# every gate below returns exactly as it was, no rebuild needed.
PRO_PAYWALL = os.environ.get("PRO_PAYWALL", "off").strip().lower() \
    in ("on", "1", "true", "yes")


def _free_pro_open():
    if not PRO_PAYWALL:
        return True
    return datetime.now(DENVER) < FREE_PRO_END


def _viewer_is_pro(user):
    """Content access for one viewer. With the paywall off, everyone
    reads everything — signed in or not. With it on, the member's
    own Pro flag (or the free-Sunday window) decides, as before."""
    if not PRO_PAYWALL:
        return True
    return bool(user and (user["pro"] or _free_pro_open()))


# Founding spots: the first 10 PAID Pro members. The house accounts
# below are comped, never counted. A short cache keeps the count off
# the per-render path.
COMPED_EMAILS = {"triple7hooker@gmail.com", "rowdypayne19@gmail.com",
                 "jessi.1957.willox@gmail.com"}
_founding_cache = {"left": 10, "at": 0.0}


def _founding_left():
    import time as _time
    now = _time.time()
    if now - _founding_cache["at"] < 300:
        return _founding_cache["left"]
    try:
        conn = _db()
        rows = conn.execute(
            "SELECT email FROM users WHERE pro = 1").fetchall()
        conn.close()
        paid = sum(1 for r in rows
                   if (r["email"] or "").lower() not in COMPED_EMAILS)
        left = max(0, 10 - paid)
    except Exception:
        left = _founding_cache["left"]
    _founding_cache.update(left=left, at=now)
    return left

# --- Durable database (Turso) -------------------------------------------
# Render's free disk is ephemeral: every restart wipes the local SQLite
# file, taking user accounts with it. When TURSO_DATABASE_URL is set,
# the app stores everything in a Turso (libSQL) database that lives
# outside Render, so restarts can no longer wipe accounts, visits or
# ticket legs. Without the env vars it falls back to the local file
# (local development and tests). The auth token lives ONLY in the
# Render environment — never in code, chat or memory.
TURSO_URL = os.environ.get("TURSO_DATABASE_URL", "").strip()
TURSO_TOKEN = os.environ.get("TURSO_AUTH_TOKEN", "").strip()


class _TursoRow(tuple):
    """sqlite3.Row stand-in over a libsql tuple row: supports index
    access, column-name access, keys() and dict(row)."""

    def __new__(cls, values, cols):
        self = tuple.__new__(cls, values)
        self._cols = cols
        return self

    def __getitem__(self, key):
        if isinstance(key, str):
            key = self._cols.index(key)
        return tuple.__getitem__(self, key)

    def keys(self):
        return list(self._cols)


class _TursoCursor:
    def __init__(self, cur):
        self._cur = cur
        self._cols = [d[0] for d in (cur.description or ())]
        self.lastrowid = getattr(cur, "lastrowid", None)
        self.rowcount = getattr(cur, "rowcount", -1)

    def _wrap(self, row):
        return None if row is None else _TursoRow(row, self._cols)

    def fetchone(self):
        return self._wrap(self._cur.fetchone())

    def fetchall(self):
        return [self._wrap(r) for r in self._cur.fetchall()]

    def __iter__(self):
        return iter(self.fetchall())


class _TursoConn:
    """Wraps a libsql connection with the sqlite3 surface app.py uses.

    `on_error` (FW1, Dec 30, 2026) is the remote-health hook:
    when a statement fails with what looks like a LINK error
    (see _looks_like_link_error), the wrapper tells the guard
    so the next _db() serves local SQLite instead of sending
    another worker into the hang. SQL-semantic errors (a bad
    column name, a constraint) are the caller's business and
    never trip the guard."""

    def __init__(self, raw, on_error=None):
        self._raw = raw
        self._on_error = on_error

    def execute(self, sql, params=()):
        try:
            cur = self._raw.execute(sql, params)
        except Exception as exc:
            if "UNIQUE constraint" in str(exc):
                raise sqlite3.IntegrityError(str(exc)) from exc
            if self._on_error is not None \
                    and _looks_like_link_error(exc):
                try:
                    self._on_error(
                        f"query failed: {exc.__class__.__name__}")
                except Exception:
                    pass
            raise
        return _TursoCursor(cur)

    def commit(self):
        self._raw.commit()

    def close(self):
        try:
            self._raw.close()
        except Exception:
            pass


# Schema + guarded migrations run ONCE per database target
# per process (Dec 17, 2026 — the slowness fix). _db() used
# to re-run 6 CREATE TABLEs + 2 PRAGMA probes on EVERY call;
# with Turso each statement is a remote round trip, so every
# page view paid ~10 sequential round trips before its real
# query — the toll behind the all-pages-slow-at-once spikes.
# The target key (Turso URL or DB_PATH) keeps tests that
# re-point DB_PATH mid-process correct: a new target gets
# its schema on first use, exactly as before.
# FW1 (Dec 30, 2026): the single "current target" slot
# became a SET of applied targets. The fail-fast guard
# below flips _db() between the remote and the local file
# as the remote's health changes; with a one-slot memory
# every flip would re-run the whole schema (a dozen remote
# round trips on the request path), while a set lets each
# target keep its schema and the flip costs one membership
# check. A target's schema is applied on its first use in
# the process and never needs re-applying — CREATE TABLE
# IF NOT EXISTS made it idempotent anyway; this just stops
# paying for the proof on every flip.
_SCHEMA_LOCK = threading.Lock()
_SCHEMA_TARGETS = set()


def _apply_schema(conn, target):
    with _SCHEMA_LOCK:
        if target in _SCHEMA_TARGETS:
            return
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
            "CREATE TABLE IF NOT EXISTS store_taps ("
            "day TEXT PRIMARY KEY, "
            "count INTEGER NOT NULL DEFAULT 0)")
        conn.execute(
            "CREATE TABLE IF NOT EXISTS settings ("
            "key TEXT PRIMARY KEY, "
            "value TEXT NOT NULL DEFAULT '')")
        conn.execute(
            "CREATE TABLE IF NOT EXISTS push_subscriptions ("
            "endpoint TEXT PRIMARY KEY, site TEXT NOT NULL, "
            "p256dh TEXT NOT NULL, auth TEXT NOT NULL, "
            "ua TEXT NOT NULL DEFAULT '', "
            "unit TEXT NOT NULL DEFAULT '', "
            "created_at REAL NOT NULL)")
        # The unit tag (the school / facility a phone enrolled
        # under, for the two-ring emergency fan-out) arrived
        # after the table's first staged build: add the column
        # to a table that predates it, guarded, the way the
        # rest of this schema migrates.
        _cols = [r[1] for r in conn.execute(
            "PRAGMA table_info(push_subscriptions)").fetchall()]
        if _cols and "unit" not in _cols:
            conn.execute(
                "ALTER TABLE push_subscriptions ADD COLUMN "
                "unit TEXT NOT NULL DEFAULT ''")
        conn.execute(
            "CREATE TABLE IF NOT EXISTS chat_messages ("
            "id INTEGER PRIMARY KEY, name TEXT NOT NULL, "
            "body TEXT NOT NULL, created_at TEXT NOT NULL)")
        conn.execute(
            "CREATE TABLE IF NOT EXISTS slip_items ("
            "id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL, "
            "created_at TEXT NOT NULL, label TEXT NOT NULL, "
            "detail TEXT NOT NULL DEFAULT '', "
            "game_label TEXT NOT NULL DEFAULT '', "
            "source_url TEXT NOT NULL DEFAULT '', "
            "market TEXT NOT NULL DEFAULT '', "
            "stat_key TEXT NOT NULL DEFAULT '', "
            "line REAL, "
            "side TEXT NOT NULL DEFAULT '', "
            "game_id INTEGER, "
            "player_key TEXT NOT NULL DEFAULT '')")
        # My Ticket upgrade: a leg is a real bet (market + line + side,
        # tied to a game and a player), not just a label/detail pair.
        # Guarded migration so existing databases gain the columns in
        # place; old rows keep empty bet fields and still render.
        existing = {r["name"] for r in
                    conn.execute("PRAGMA table_info(slip_items)")}
        for name, decl in _SLIP_ADDED_COLUMNS:
            if name not in existing:
                conn.execute(
                    f"ALTER TABLE slip_items ADD COLUMN {name} {decl}")
        # Trial tracking on the user row (Dec 13, 2026): when the
        # member's free week ends, which plan it converts to, and
        # whether the day-6 reminder has gone out. Same guarded
        # migration; existing members keep NULL/0 — no trial.
        user_cols = {r["name"] for r in
                     conn.execute("PRAGMA table_info(users)")}
        for name, decl in _USER_ADDED_COLUMNS:
            if name not in user_cols:
                conn.execute(
                    f"ALTER TABLE users ADD COLUMN {name} {decl}")
        _SCHEMA_TARGETS.add(target)

# ---------------------------------------------------------------------------
# FW1 — remote fail-fast + automatic local fallback (Dec 30, 2026).
#
# Tonight's outage, proven live: TURSO_DATABASE_URL points at a
# self-hosted sqld whose connection HANGS. The site was saved by
# hand — emptying the Turso env vars so the app fell back to
# local SQLite. The guard makes that save automatic, and its
# shape is dictated by two facts proven against the installed
# libsql client (0.1.11) on Dec 30, 2026:
#
# * The client's own `timeout` option does NOT bound the wait:
#   against a silent TCP server (accepts, never speaks) a
#   connect with timeout=2 had still not returned after 90s.
#   A refused port, by contrast, raises instantly.
# * Worse, the native connect can freeze the WHOLE PROCESS:
#   with the attempt on a side thread, the main thread printed
#   zero heartbeats in 25s — the call holds the interpreter
#   and never gives it back. No in-process guard (thread +
#   join deadline) can survive that, so the proof of life
#   below runs in a CHILD PROCESS the parent can kill.
#
# The guard, then:
#
# * _db() serves the remote ONLY while a child-process probe
#   (connect + SELECT 1) has succeeded within the health
#   window (_DB_REMOTE_HEALTH_S). When the stamp is stale,
#   the first caller pays one bounded probe (subprocess,
#   hard-killed at the deadline); everyone else in the
#   window connects directly, and a caller that finds a
#   probe already in flight serves local rather than wait.
# * Any failure — probe timeout/refusal, an exception at
#   connect, or a link-looking error on a later statement
#   (the _TursoConn hook above) — marks the remote DOWN for
#   _DB_REMOTE_COOLDOWN_S. During the cooldown every _db()
#   serves the local SQLite file without touching the
#   remote; the local file is always schema-ready (see
#   _SCHEMA_TARGETS), so the worst case for any request is
#   the local answer.
# * After the cooldown the next stale-window caller probes
#   again: a healed remote is picked back up automatically,
#   no restart, no human.
#
# Residual risk, stated plainly (BUILD-NOTES.md, Phase 2):
# a remote call made INSIDE a fresh health window can still
# freeze its worker if sqld goes silent at exactly that
# moment — with this client build that freeze is not
# survivable in-process. Gunicorn's worker timeout is the
# backstop there; the blast radius is one worker until the
# stamp goes stale and the probe flips the process to
# local, instead of every worker wedging on every request
# forever, which is what happened tonight.
#
# The bounds are env-tunable for the deploy, with tonight's
# lessons as the defaults: 3s to prove a connection, a 20s
# health window, 120s before re-probing a failed remote.
_DB_REMOTE_TIMEOUT_S = float(
    os.environ.get("AOBE_DB_REMOTE_TIMEOUT_S", "") or 3.0)
_DB_REMOTE_HEALTH_S = float(
    os.environ.get("AOBE_DB_REMOTE_HEALTH_S", "") or 20.0)
_DB_REMOTE_COOLDOWN_S = float(
    os.environ.get("AOBE_DB_REMOTE_COOLDOWN_S", "") or 120.0)
_DB_REMOTE = {"down_until": 0.0, "ok_until": 0.0,
              "probing": False}
_DB_REMOTE_LOCK = threading.Lock()

# SQL-semantic error markers: a statement the DATABASE
# rejected (as opposed to a statement the LINK never
# delivered). These never trip the guard.
_SQL_ERROR_MARKERS = ("no such", "syntax", "constraint",
                      "datatype", "readonly", "near \"",
                      "already exists", "interrupted")


def _looks_like_link_error(exc):
    """True when a libsql failure reads as the connection,
    not the SQL: refused / reset / timed out / unreachable /
    an HTTP-layer error from the sqld endpoint. Unknown
    errors count as link errors — the fail-safe direction:
    a wrongly tripped guard costs a cooldown of local
    answers, while a missed one costs the site."""
    msg = str(exc).lower()
    if any(m in msg for m in _SQL_ERROR_MARKERS):
        return False
    return True


def _remote_down():
    with _DB_REMOTE_LOCK:
        return time.time() < _DB_REMOTE["down_until"]


def _mark_remote_down(reason):
    with _DB_REMOTE_LOCK:
        until = time.time() + _DB_REMOTE_COOLDOWN_S
        fresh = until > _DB_REMOTE["down_until"]
        if fresh:
            _DB_REMOTE["down_until"] = until
    if fresh:
        print(f"[aobe-stats] DB GUARD: remote marked down "
              f"({reason}); serving local SQLite for "
              f"{_DB_REMOTE_COOLDOWN_S:.0f}s", flush=True)


_PROBE_CODE = (
    "import libsql, os\n"
    "kw = {'timeout': float(os.environ.get("
    "'AOBE_PROBE_TIMEOUT', '3'))}\n"
    "tok = os.environ.get('AOBE_PROBE_TOKEN')\n"
    "if tok:\n"
    "    kw['auth_token'] = tok\n"
    "c = libsql.connect(os.environ['AOBE_PROBE_URL'], **kw)\n"
    "c.execute('SELECT 1').fetchone()\n"
    "print('ok')\n"
)


def _probe_remote():
    """The remote's proof of life, run in a CHILD PROCESS:
    connect + SELECT 1, exit 0 with "ok" on success. The
    child exists because the client can freeze its whole
    process on a silent endpoint (see the FW1 header) — a
    child the parent can hard-kill at the deadline is the
    only bounded wait available. The URL and token reach
    the child through its environment (the same values this
    process already holds from its own environment; nothing
    new is exposed). Returns True only on a clean proof."""
    env = dict(os.environ)
    env["AOBE_PROBE_URL"] = TURSO_URL
    env["AOBE_PROBE_TIMEOUT"] = str(_DB_REMOTE_TIMEOUT_S)
    if TURSO_TOKEN:
        env["AOBE_PROBE_TOKEN"] = TURSO_TOKEN
    try:
        done = subprocess.run(
            [sys.executable, "-c", _PROBE_CODE],
            capture_output=True,
            timeout=_DB_REMOTE_TIMEOUT_S + 3.0, env=env)
    except Exception:
        return False
    return done.returncode == 0 and b"ok" in done.stdout


def _remote_connect():
    """A remote connection, or None when the remote is not
    currently proven healthy. The health gate: a successful
    child-process probe within _DB_REMOTE_HEALTH_S. A caller
    that finds the stamp stale runs the probe itself (one
    at a time — a caller that finds a probe in flight
    serves local instead of waiting); a failed probe marks
    the remote down for the cooldown. The direct connect
    after a fresh stamp is the operation the probe just
    proved, on the same endpoint, seconds apart."""
    now = time.time()
    with _DB_REMOTE_LOCK:
        if now < _DB_REMOTE["down_until"]:
            return None
        fresh = now < _DB_REMOTE["ok_until"]
        if not fresh:
            if _DB_REMOTE["probing"]:
                return None
            _DB_REMOTE["probing"] = True
    if not fresh:
        try:
            ok = _probe_remote()
        finally:
            with _DB_REMOTE_LOCK:
                _DB_REMOTE["probing"] = False
        if not ok:
            _mark_remote_down("proof-of-life probe failed")
            return None
        with _DB_REMOTE_LOCK:
            _DB_REMOTE["ok_until"] = \
                time.time() + _DB_REMOTE_HEALTH_S
    try:
        import libsql
        kwargs = {"timeout": _DB_REMOTE_TIMEOUT_S}
        if TURSO_TOKEN:
            kwargs["auth_token"] = TURSO_TOKEN
        raw = libsql.connect(TURSO_URL, **kwargs)
    except Exception as exc:
        _mark_remote_down(
            f"connect failed: {exc.__class__.__name__}")
        return None
    return _TursoConn(raw, on_error=_mark_remote_down)


def _db():
    conn = None
    target = DB_PATH
    if TURSO_URL and not _remote_down():
        conn = _remote_connect()
        if conn is not None:
            target = TURSO_URL
    if conn is None:
        os.makedirs(DATA_DIR, exist_ok=True)
        conn = sqlite3.connect(DB_PATH)
        conn.row_factory = sqlite3.Row
    if target not in _SCHEMA_TARGETS:
        _apply_schema(conn, target)
    return conn


_USER_ADDED_COLUMNS = (
    ("trial_end", "TEXT"),
    ("trial_plan", "TEXT NOT NULL DEFAULT ''"),
    ("trial_reminded", "INTEGER NOT NULL DEFAULT 0"),
)


_SLIP_ADDED_COLUMNS = (
    ("market", "TEXT NOT NULL DEFAULT ''"),
    ("stat_key", "TEXT NOT NULL DEFAULT ''"),
    ("line", "REAL"),
    ("side", "TEXT NOT NULL DEFAULT ''"),
    ("game_id", "INTEGER"),
    ("player_key", "TEXT NOT NULL DEFAULT ''"),
)


def _now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def current_user():
    token = request.cookies.get(SESSION_COOKIE)
    if not token:
        return None
    conn = _db()
    row = conn.execute(
        "SELECT u.id, u.email, u.pro, u.trial_end, u.trial_plan, "
        "u.trial_reminded FROM sessions s "
        "JOIN users u ON u.id = s.user_id WHERE s.token = ?",
        (token,)).fetchone()
    conn.close()
    return dict(row) if row else None


def _trial_state(user):
    """The signed-in member's trial facts for /account and /pro:
    None when the member has no trial on record; otherwise the
    end date, the plan it converts to, its price, and whether the
    free week is still running. Dates are Denver, plain words."""
    if not user or not user.get("trial_end"):
        return None
    try:
        end = datetime.fromisoformat(user["trial_end"])
    except (TypeError, ValueError):
        return None
    if end.tzinfo is None:
        end = end.replace(tzinfo=timezone.utc)
    end_denver = end.astimezone(DENVER)
    plan = user.get("trial_plan") or "monthly"
    return {
        "end": end,
        "end_label": end_denver.strftime("%A, %B %-d"),
        "active": datetime.now(timezone.utc) < end,
        "plan": plan,
        "price": TRIAL_PRICES.get(plan, TRIAL_PRICES["monthly"]),
    }


@app.context_processor
def inject_user():
    u = current_user()
    free_open = _free_pro_open()
    try:
        _bb_text, _bb_kind, _bb_lead, _bb_url = _billboard_current()
    except Exception:
        # The billboard must never take a page down with it:
        # any failure in the billboard/alert path degrades to
        # no banner at all, and the page renders as it would
        # with the board blank.
        _bb_text, _bb_kind, _bb_lead, _bb_url = "", "", "", ""
    try:
        # The whole display queue for the banner script's
        # rotation (Dec 20, 2026): dicts in the shape the
        # script consumes, lead and headline separate, as the
        # server-rendered banner has them. Its first item is
        # _billboard_current() by construction.
        _bb_queue = [{"kind": k, "lead": ld, "text": tx,
                      "url": ur}
                     for (tx, k, ld, ur) in _billboard_alerts()]
    except Exception:
        # Same rule: a queue failure degrades to the single
        # lead item the classic path already produced — the
        # banner shows it statically, it just does not rotate.
        _bb_queue = []
    try:
        _bb_tone = _billboard_tone_on()
    except Exception:
        # Same rule as the banner itself: the tone flag must
        # never take a page down — fall back to the default (off).
        _bb_tone = False
    return {"user": u,
            "billboard": _bb_text,
            "billboard_kind": _bb_kind,
            "billboard_lead": _bb_lead,
            "billboard_url": _bb_url,
            "billboard_alerts": _bb_queue,
            "billboard_tone": _bb_tone,
            "billboard_logo": _billboard_logo_ok(),
            "push_enabled": _push_enabled(),
            "push_units": _push_units(),
            "stripe_monthly": STRIPE_PRO_MONTHLY,
            "stripe_yearly": STRIPE_PRO_YEARLY,
            "stripe_founding_monthly": STRIPE_FOUNDING_MONTHLY,
            "stripe_founding_yearly": STRIPE_FOUNDING_YEARLY,
            "stripe_trial_monthly": STRIPE_TRIAL_MONTHLY,
            "stripe_trial_yearly": STRIPE_TRIAL_YEARLY,
            "stripe_portal_url": STRIPE_PORTAL_URL,
            "trial_open": bool(STRIPE_TRIAL_MONTHLY
                               and STRIPE_TRIAL_YEARLY),
            "trial_state": _trial_state(u),
            "support_email": SUPPORT_EMAIL,
            "paywall_on": PRO_PAYWALL,
            "free_sunday": bool(PRO_PAYWALL and free_open),
            "viewer_pro": _viewer_is_pro(u),
            "founding_left": _founding_left(),
            "founding_open": bool(STRIPE_FOUNDING_MONTHLY
                                  and STRIPE_FOUNDING_YEARLY)
            and _founding_left() > 0}


def _start_session(resp, user_id):
    token = secrets.token_urlsafe(32)
    conn = _db()
    conn.execute("INSERT INTO sessions (token, user_id, created_at) "
                 "VALUES (?, ?, ?)", (token, user_id, _now_iso()))
    conn.commit()
    conn.close()
    resp.set_cookie(SESSION_COOKIE, token, max_age=400 * 24 * 3600,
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
        "store_taps": [dict(r) for r in
                       conn.execute("SELECT * FROM store_taps")],
        "slip_items": [dict(r) for r in conn.execute("SELECT * FROM slip_items")],
        # FW2 (Dec 30, 2026): the owner's billboard rides
        # the backup too. The net used to cover accounts
        # only, so the guard that restored the four members
        # after the Dec 30 wipe could never bring the sign
        # back — the settings table was simply not in the
        # export. Only the two billboard keys ride along:
        # the sign is the owner's voice on every page, and
        # the board snapshots / alert state have their own
        # stores and their own recovery.
        "settings": [dict(r) for r in conn.execute(
            "SELECT * FROM settings WHERE key IN (?, ?)",
            (_BILLBOARD_KEY, _BILLBOARD_TONE_KEY))],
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
            "INSERT OR IGNORE INTO users (id, email, pw_hash, pro, "
            "created_at, trial_end, trial_plan, trial_reminded) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (r["id"], r["email"], r["pw_hash"], r.get("pro", 0),
             r["created_at"], r.get("trial_end"),
             r.get("trial_plan", ""), r.get("trial_reminded", 0)))
    for r in data.get("sessions", []):
        conn.execute(
            "INSERT OR IGNORE INTO sessions (token, user_id, created_at) "
            "VALUES (?, ?, ?)", (r["token"], r["user_id"], r["created_at"]))
    for r in data.get("visits", []):
        conn.execute(
            "INSERT OR IGNORE INTO visits (day, page, count) "
            "VALUES (?, ?, ?)", (r["day"], r["page"], r.get("count", 0)))
    for r in data.get("store_taps", []):
        conn.execute(
            "INSERT OR IGNORE INTO store_taps (day, count) "
            "VALUES (?, ?)", (r["day"], r.get("count", 0)))
    for r in data.get("slip_items", []):
        conn.execute(
            "INSERT OR IGNORE INTO slip_items "
            "(id, user_id, created_at, label, detail, game_label, "
            "source_url, market, stat_key, line, side, game_id, "
            "player_key) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (r["id"], r["user_id"], r["created_at"], r["label"],
             r.get("detail", ""), r.get("game_label", ""),
             r.get("source_url", ""), r.get("market", ""),
             r.get("stat_key", ""), r.get("line"), r.get("side", ""),
             r.get("game_id"), r.get("player_key", "")))
    # FW2 (Dec 30, 2026): the billboard comes back from the
    # backup — but a restore only ever FILLS A BLANK. A
    # backup value lands when the live row is missing or
    # empty; it never overwrites a message that is set
    # right now (the live database wins over any backup),
    # and an empty backup value restores nothing (a backup
    # taken while the sign was blank must not clear a sign
    # set since). That pair of rules is the whole lesson of
    # the Dec 30 blanks: a restart, a wipe, or a restore
    # can leave the sign as it was or bring a lost one
    # back — never blank a set one.
    for r in data.get("settings", []):
        key = r.get("key") or ""
        value = r.get("value") or ""
        if key not in (_BILLBOARD_KEY, _BILLBOARD_TONE_KEY) \
                or not value:
            continue
        conn.execute(
            "INSERT INTO settings (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = "
            "excluded.value WHERE settings.value = ''",
            (key, value))
    conn.commit()
    count = conn.execute("SELECT COUNT(*) c FROM users").fetchone()["c"]
    conn.close()
    # Re-read the sign from the store so this process
    # serves the restored value on the next page, not a
    # stale cache.
    try:
        _billboard_get(force=True)
        _billboard_tone_on(force=True)
    except Exception:
        pass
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
    found = cur.rowcount > 0
    # Trial recording rides the same call (Dec 13, 2026): when the
    # order watch confirms a Stripe trial checkout for this email,
    # it passes trial_end (ISO) + trial_plan ("monthly"/"yearly")
    # and the row gains the free-week facts the day-6 reminder job
    # and the /account page read. A fresh trial resets the
    # reminder flag.
    trial = None
    if found and payload.get("trial_end"):
        plan = payload.get("trial_plan") or "monthly"
        if plan not in TRIAL_PRICES:
            plan = "monthly"
        conn.execute(
            "UPDATE users SET trial_end = ?, trial_plan = ?, "
            "trial_reminded = 0 WHERE email = ?",
            (str(payload["trial_end"]), plan, email))
        trial = {"trial_end": str(payload["trial_end"]),
                 "trial_plan": plan}
    conn.commit()
    conn.close()
    return jsonify({"ok": found, "email": email, "pro": pro,
                    "trial": trial})


# ---------------------------------------------------------------------------
# Visit counter — counts only, never people.
#
# One row per (Denver day, page bucket): how many times the home page, a
# game page, a player page, and the Pro page were successfully viewed.
# No IPs, no user agents, no cookies — nothing that identifies a visitor.
# Counting must never break a page: any error is swallowed.
# ---------------------------------------------------------------------------

_PAGE_BUCKETS = {"home": "home", "game_page": "game",
                 "player_page": "player", "pro_page": "pro",
                 "props_board": "props", "props_team": "props",
                 "hawks_edge": "edge"}
_VISIT_PAGES = ["home", "game", "player", "pro", "props", "edge"]


# Dec 17, 2026 (speed fix a2): counts are aggregated in memory
# and flushed off the response path — by the keeper tick (every
# _KEEPER_TICK_S), by the /admin/stats read, and at process exit.
# The diagnosis (stats-slowness-diagnosis-dec17.md) showed the
# synchronous per-view _db() was the last mandatory remote toll
# on every page: when the store's latency degraded, every page
# slowed by exactly that toll. Trade-offs, accepted knowingly:
# counts in the store can lag one keeper tick, and a hard crash
# loses the unflushed tail (< one tick, or < _VISIT_FLUSH_MAX).
_VISIT_PENDING = {}
_VISIT_PENDING_TOTAL = [0]
_VISIT_PENDING_LOCK = threading.Lock()
_VISIT_FLUSH_MAX = 500

# Dec 30, 2026 (Randy's ask after a State Farm agent wanted the
# geography): the same counted view also tallies WHERE it came
# from — one row per (Denver day, place) in state_visits, where a
# place is a US state or a country. The address is matched to a
# place in the moment (geo_state, local data file) and thrown
# away: it is never stored, never logged, and there is no column
# that could hold it. The printed promise stays literally true:
# counts only, no IPs, no visitor details.
try:
    import geo_state as _geo_state
except Exception:
    _geo_state = None

_STATE_PENDING = {}


def _visit_place():
    """The place label for the current request's visitor, or
    None. First hop of X-Forwarded-For (the Render proxy chain)
    or the direct peer — the same extraction the chat pacing
    uses. Any failure returns None: counting never breaks a
    page, and an unplaceable visit simply isn't tallied."""
    try:
        if _geo_state is None:
            return None
        fwd = (request.headers.get("X-Forwarded-For")
               or "").split(",")
        first = fwd[0].strip() if fwd else ""
        return _geo_state.lookup(first or request.remote_addr)
    except Exception:
        return None


def _visit_flush():
    """Write the aggregated in-memory counts to the store with
    ONE _db() call. Best-effort: on failure the batch goes back
    into the pending map for the next flush."""
    with _VISIT_PENDING_LOCK:
        if not _VISIT_PENDING and not _STATE_PENDING:
            return
        batch = dict(_VISIT_PENDING)
        _VISIT_PENDING.clear()
        _VISIT_PENDING_TOTAL[0] = 0
        state_batch = dict(_STATE_PENDING)
        _STATE_PENDING.clear()
    try:
        conn = _db()
        for (day, page), n in batch.items():
            conn.execute(
                "INSERT INTO visits (day, page, count) "
                "VALUES (?, ?, ?) "
                "ON CONFLICT(day, page) "
                "DO UPDATE SET count = count + ?",
                (day, page, n, n))
        if state_batch:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS state_visits ("
                "day TEXT NOT NULL, place TEXT NOT NULL, "
                "count INTEGER NOT NULL DEFAULT 0, "
                "PRIMARY KEY (day, place))")
            for (day, place), n in state_batch.items():
                conn.execute(
                    "INSERT INTO state_visits (day, place, count) "
                    "VALUES (?, ?, ?) "
                    "ON CONFLICT(day, place) "
                    "DO UPDATE SET count = count + ?",
                    (day, place, n, n))
        conn.commit()
        conn.close()
    except Exception:
        with _VISIT_PENDING_LOCK:
            for key, n in batch.items():
                _VISIT_PENDING[key] = _VISIT_PENDING.get(key, 0) + n
                _VISIT_PENDING_TOTAL[0] += n
            for key, n in state_batch.items():
                _STATE_PENDING[key] = _STATE_PENDING.get(key, 0) + n


@app.after_request
def _count_visit(response):
    try:
        if request.method == "GET" and response.status_code == 200:
            if request.args.get("fragment") == "board":
                # In-place board refresh (Dec 20, 2026): a
                # fragment poll is the same visit refreshing
                # its scores, not a new page view — never
                # counted, or a viewer sitting on a live page
                # would mint a visit every few seconds.
                return response
            bucket = _PAGE_BUCKETS.get(request.endpoint or "")
            if bucket:
                day = datetime.now(DENVER).strftime("%Y-%m-%d")
                place = _visit_place()
                with _VISIT_PENDING_LOCK:
                    key = (day, bucket)
                    _VISIT_PENDING[key] = _VISIT_PENDING.get(key, 0) + 1
                    _VISIT_PENDING_TOTAL[0] += 1
                    if place:
                        skey = (day, place)
                        _STATE_PENDING[skey] = \
                            _STATE_PENDING.get(skey, 0) + 1
                    overflow = _VISIT_PENDING_TOTAL[0] >= _VISIT_FLUSH_MAX
                if overflow:
                    # The keeper tick is the normal flusher; this
                    # bound only fires if it is dead or stalled,
                    # and it keeps the pending map (and any loss
                    # window) small.
                    _visit_flush()
    except Exception:
        pass
    return response


atexit.register(_visit_flush)


def _board_fragment(html):
    """Slice the live-board region out of a rendered page.

    Pages that used to auto-refresh with a <meta> reload now
    mark their scores board with <!--bb-board--> ...
    <!--/bb-board--> and set window.BB_LIVE; a ?fragment=board
    request renders the page as usual and hands back only that
    region, and the page's own script swaps it in place — the
    page (and the Alert sign above it) never reloads, so the
    sign's flash/run/hold cycle is never restarted by a scores
    refresh. If the markers are missing, the full page is
    returned and the client-side probe refuses to swap it in.
    """
    anchor = '<div id="bb-board"><!--bb-board-->'
    a = html.find(anchor)
    if a >= 0:
        a += len('<div id="bb-board">')
    b = html.find("<!--/bb-board-->", a + 1) if a >= 0 else -1
    if a < 0 or b < 0:
        return html
    resp = make_response(html[a:b])
    resp.headers["Cache-Control"] = "no-store"
    return resp


# ---------------------------------------------------------------------------
# Store tap counter — counts only, never people.
#
# Dec 16, 2026 (Randy's ask: can we see stops in the store from the
# site?): every store-block link routes through /go/store/<key>
# first, so a tap is counted before the visitor lands on Printify.
# The map below is the ONLY set of redirect targets — the URL never
# comes from the request, so there is no open redirect; an unknown
# key is a 404. One row per Denver day in store_taps, the same
# durable pattern as visits (survives restarts and deploys).
# Counting must never strand a shopper: any error is swallowed and
# the redirect still goes out. No IPs, no visitor details.
# ---------------------------------------------------------------------------

_STORE_BASE = "https://the-standard-athletics.printify.me"
_STORE_LINKS = {
    "home": _STORE_BASE,
    "hoodie": _STORE_BASE + "/product/35984089",
    "badge": _STORE_BASE + "/product/36158538",
    "mug": _STORE_BASE + "/product/33136715",
}


def _count_store_tap():
    try:
        day = datetime.now(DENVER).strftime("%Y-%m-%d")
        conn = _db()
        conn.execute(
            "INSERT INTO store_taps (day, count) VALUES (?, 1) "
            "ON CONFLICT(day) DO UPDATE SET count = count + 1",
            (day,))
        conn.commit()
        conn.close()
    except Exception:
        pass


@app.route("/go/store/<key>")
def store_go(key):
    target = _STORE_LINKS.get(key)
    if target is None:
        abort(404)
    _count_store_tap()
    return redirect(target, code=302)


# ---------------------------------------------------------------------------
# Unified cross-domain visit counter (Dec 22, 2026 — Randy: "I want a
# counter on every single one of my domains"). counter.py holds the
# /beacon endpoint and the domain_visits store, in the same durable
# database as everything else here (Turso in production). Every other
# AOBE site carries the same one-line beacon snippet, which pings
# /beacon with its own hostname; the counts land in the "All AOBE
# sites" section of /admin/stats below. Counts only — no IPs, no
# visitor details, the same promise as the native counter above,
# which is untouched and stays the source of truth for AOBE Stats
# itself. The beacon's endpoint is not in _PAGE_BUCKETS, so the
# native counter never double-counts a beacon hit.
# ---------------------------------------------------------------------------

import counter as _domain_counter

_domain_counter.register(app, _db)

# Persistent team-stats store (Dec 22, 2026 — the "never empty
# again" layer): stats_store.py keeps every landed game-page
# team-stats payload in this same durable database, and the
# providers serve from it when the vendor answers empty, so a
# grid that has ever landed never renders bare again — across
# droughts and restarts alike. Registration is the same
# pattern as the counter above: the module borrows this app's
# _db() factory, and until it is registered (tests, tooling)
# every store call is a no-op, which is the pre-store behavior.
import stats_store as _stats_store

_stats_store.register(_db)

# AOBE Live Sports pipe (Dec 25, 2026): our own supply layer.
# pipe_store.py keeps the pipe's slate/scores rows and its
# attempt ledger in this same durable database (registered
# with the same _db() factory, the same pattern as the two
# stores above); pipe.py runs the ESPN ingest + the upcoming
# warmer on its own thread (started with the keeper, under
# the keeper's gates) and serves the scores overlay /
# fallback the providers call. Until registered, every pipe
# store call is a no-op — the pre-pipe behavior.
import pipe_store as _pipe_store

_pipe_store.register(_db)

# The Statpad reserve guard (Dec 25, 2026): statpad_guard.py
# keeps the Statpad spend budget (350 calls on first boot —
# the 499 the free period has left, minus a safety margin)
# and its call ledger in this same durable database,
# registered with the same _db() factory. statpad.py asks
# it before every outbound request; /admin/health reads it
# back as the statpad_guard block. Until registered (tests,
# tooling) the guard runs on its in-process count alone.
import statpad_guard as _statpad_guard

_statpad_guard.register(_db)

import pipe as _pipe

_pipe.register_providers(provider.providers)


@app.route("/admin/stats")
def admin_stats():
    if not _admin_ok(request.args.get("key", "")):
        abort(403)
    _visit_flush()  # the admin read always includes the latest views
    today = datetime.now(DENVER).date()
    conn = _db()
    by_day = {}
    for r in conn.execute(
            "SELECT day, page, count FROM visits WHERE day >= ?",
            ((today - timedelta(days=13)).isoformat(),)):
        by_day.setdefault(r["day"], {})[r["page"]] = r["count"]
    store_by_day = {}
    for r in conn.execute(
            "SELECT day, count FROM store_taps WHERE day >= ?",
            ((today - timedelta(days=13)).isoformat(),)):
        store_by_day[r["day"]] = r["count"]
    all_time = conn.execute(
        "SELECT COALESCE(SUM(count), 0) AS t FROM visits").fetchone()["t"]
    state_today, state_all, co_today, us_today = [], {}, 0, 0
    try:
        for r in conn.execute(
                "SELECT place, count FROM state_visits "
                "WHERE day = ?", (today.isoformat(),)):
            state_today.append({"place": r[0], "count": r[1]})
        for r in conn.execute(
                "SELECT place, COALESCE(SUM(count), 0) FROM "
                "state_visits GROUP BY place"):
            state_all[r[0]] = r[1]
        if _geo_state is not None:
            for row in state_today:
                if _geo_state.is_us_state(row["place"]):
                    us_today += row["count"]
                    if row["place"] == "Colorado":
                        co_today = row["count"]
        state_today.sort(key=lambda x: -x["count"])
    except Exception:
        state_today, state_all, co_today, us_today = [], {}, 0, 0
    co_pct = round(100.0 * co_today / us_today, 1) if us_today else 0
    conn.close()
    days = []
    for i in range(14):
        d = (today - timedelta(days=i)).isoformat()
        counts = by_day.get(d, {})
        days.append({"day": d, "counts": counts,
                     "store": store_by_day.get(d, 0),
                     "total": sum(counts.get(p, 0) for p in _VISIT_PAGES)})
    today_counts = by_day.get(today.isoformat(), {})
    try:
        domain_rows = _domain_counter.summary(_db)
    except Exception:
        domain_rows = []
    return render_template_string(
        ADMIN_STATS, days=days, today=today.isoformat(),
        today_counts=today_counts, today_total=days[0]["total"],
        today_store=store_by_day.get(today.isoformat(), 0),
        all_time=all_time, domain_rows=domain_rows,
        state_today=state_today[:15], state_all=state_all,
        co_today=co_today, us_today=us_today, co_pct=co_pct)


# ---------------------------------------------------------------------------
# Odds-market diagnostic (Dec 17, 2026).
#
# Randy ordered the empty /props board fixed; the working diagnosis
# (Dec 16) is that player-prop LINES never arrive — but nobody had
# ever captured what markets a real /odds payload actually carries,
# because the keys live only in the Render env and every fetch goes
# through the app's own client. This read-only admin probe closes
# that gap from inside the app: for a few of today's games per
# league it makes the EXACT odds call the player builders make
# (client.get("/odds", {"game": id}, ttl=TTL_ODDS) — same cache,
# same budget guard, same pacing) and reports every bet/market name
# in the raw payload, how many values each carries, a few example
# value labels, and what the current parsers make of it — including
# the markets the parsers ignore. It changes nothing: no parsing,
# rendering, budget, or billboard behavior. Behind the same admin
# key as /admin/stats; fails closed (403) without it.
# ---------------------------------------------------------------------------

_ODDS_DIAG_PER_LEAGUE = 3     # games sampled per league per run
_ODDS_DIAG_EXAMPLES = 3       # example value labels kept per market


def _odds_diag_markets(raw):
    """Aggregate one raw /odds payload by bet name: value counts,
    example labels, and how the player-prop parser sees each bet —
    which _PROP_MARKETS keyword (if any) the bet name trips, and how
    many of its value labels match the prop label regex. Markets the
    parser ignores are reported too: that is the point of the probe."""
    markets = {}
    bookmakers = set()
    total_values = 0
    for entry in raw or []:
        if not isinstance(entry, dict):
            continue
        for book in entry.get("bookmakers") or []:
            if not isinstance(book, dict):
                continue
            bookmakers.add(str(book.get("name") or "?"))
            for bet in book.get("bets") or []:
                if not isinstance(bet, dict):
                    continue
                name = str(bet.get("name") or "")
                slot = markets.setdefault(name, {
                    "values": 0, "labels_matching_prop_format": 0,
                    "examples": []})
                for v in bet.get("values") or []:
                    label = ""
                    if isinstance(v, dict):
                        label = str(v.get("value", "")).strip()
                    slot["values"] += 1
                    total_values += 1
                    if label and apisports._PROP_VALUE_RE.match(label):
                        slot["labels_matching_prop_format"] += 1
                    if label and label not in slot["examples"] \
                            and len(slot["examples"]) < _ODDS_DIAG_EXAMPLES:
                        slot["examples"].append(label)
    out = []
    for name in sorted(markets):
        slot = markets[name]
        keyword = next((mk[0] for mk in apisports._PROP_MARKETS
                        if mk[0] in name.lower()), None)
        out.append({
            "name": name,
            "values": slot["values"],
            "examples": slot["examples"],
            "prop_keyword": keyword,
            "labels_matching_prop_format":
                slot["labels_matching_prop_format"],
        })
    return {"bookmakers": sorted(bookmakers), "markets": out,
            "total_values": total_values}


def _odds_diag_game(client, game):
    """One game's odds payload, summarized. Rides the app's normal
    odds call, so a warm cache makes the probe free and a cold one
    costs exactly one budgeted, paced request — the same request
    the player builders would make for this game."""
    rec = {"game_id": game.get("id"),
           "matchup": f"{game.get('away', '?')} @ {game.get('home', '?')}",
           "status": game.get("status")}
    raw = None
    error = None
    try:
        raw = client.get("/odds", {"game": game.get("id")},
                         ttl=apisports.TTL_ODDS)
    except Exception as exc:  # a probe must never 500 the admin page
        error = exc.__class__.__name__
    if raw is None:
        rec["odds"] = ("unavailable (fetch failed, no key, "
                       "or budget out)")
        if error:
            rec["error"] = error
        return rec
    summary = _odds_diag_markets(raw)
    props = apisports.parse_player_prop_lines(raw)
    spread, total = apisports.parse_soccer_style_lines(raw)
    rec.update({
        "odds_entries": len(raw),
        "bookmakers": summary["bookmakers"],
        "markets": summary["markets"],
        "total_values": summary["total_values"],
        "parser_extracts": {
            "prop_players": len(props),
            "prop_lines": sum(len(v) for v in props.values()),
            "prop_sample": {slug: [list(t) for t in lines[:3]]
                            for slug, lines
                            in list(props.items())[:3]},
            "spread": spread,
            "total": total,
        },
    })
    return rec


def _stats_diag_probe(sub, game):
    """One read-only probe of the game page's team-stats path
    (Dec 22, 2026 — the empty "numbers that matter" diagnosis).

    Runs the provider's OWN _fetch_stats for one live/final game,
    exactly as _enrich does, and reports whether the glance grid
    would have data. It rides the app's client (cache, budget,
    pacing and breaker all apply), so a cold probe costs the same
    budgeted requests a game-page view would. When it lands
    nothing, the client log line for the underlying
    /games/statistics/teams call — which since diagnosis 3 quotes
    the vendor's refusal envelope verbatim — names the reason;
    read the Render log line written at the probe's moment."""
    rec = {"game_id": game.get("id"),
           "matchup": f"{game.get('away', '?')} @ {game.get('home', '?')}",
           "status": game.get("status")}
    meta = (getattr(sub, "_meta", None) or {}).get(game.get("id"))
    if meta is None:
        rec["stats_landed"] = False
        rec["reason"] = "no feed meta for this game in this process"
        return rec
    try:
        stats = sub._fetch_stats(game, meta)
    except Exception as exc:  # a probe must never 500 the admin page
        rec["stats_landed"] = False
        rec["reason"] = f"probe raised {exc.__class__.__name__}"
        return rec
    # Landing fix (Dec 22, 2026): the SHAPE of the answer the
    # probe's own fetch just drew — rows, team ids, flattened
    # stat keys per side — recorded by the provider on every
    # _fetch_stats. This is what separates "the vendor answered
    # empty" (rows 0) from "the vendor answered in a shape the
    # mappers cannot read" (rows 2, keys named here), the two
    # suspects the evening's spiral left standing.
    shape = (getattr(sub, "_stats_shape", None) or {}).get(
        game.get("id"))
    if shape is not None:
        rec["raw_shape"] = dict(
            shape, age_s=round(time.time() - shape["at"], 1))
    if not stats:
        rec["stats_landed"] = False
        rec["reason"] = ("fetch returned nothing — vendor refusal, "
                         "empty answer, or unmappable payload; the "
                         "client log line for the "
                         "/games/statistics/teams call at this "
                         "moment names which")
        return rec
    rec["stats_landed"] = True
    rec["labels"] = sorted((stats.get("away") or {}).keys())
    return rec


def _odds_diag_merge(records):
    """One league's markets across its sampled games: totals,
    in how many sampled games each market appeared, examples."""
    merged = {}
    for rec in records:
        for m in rec.get("markets") or []:
            slot = merged.setdefault(m["name"], {
                "values": 0, "labels_matching_prop_format": 0,
                "games": 0, "examples": [],
                "prop_keyword": m["prop_keyword"]})
            slot["values"] += m["values"]
            slot["labels_matching_prop_format"] += \
                m["labels_matching_prop_format"]
            slot["games"] += 1
            for ex in m["examples"]:
                if ex not in slot["examples"] and \
                        len(slot["examples"]) < _ODDS_DIAG_EXAMPLES:
                    slot["examples"].append(ex)
    return [dict(name=name, **merged[name]) for name in sorted(merged)]


@app.route("/admin/odds-markets")
def admin_odds_markets():
    if not _admin_ok(request.args.get("key", "")):
        abort(403)
    try:
        per_league = int(request.args.get("n", _ODDS_DIAG_PER_LEAGUE))
    except (TypeError, ValueError):
        per_league = _ODDS_DIAG_PER_LEAGUE
    per_league = max(1, min(5, per_league))
    league_filter = (request.args.get("league") or "").strip().lower()
    sports = {}
    subs = getattr(provider, "providers", {}) or {}
    for sport, client_attr in (("football", "_af"),
                               ("basketball", "_bb")):
        sub = subs.get(sport)
        if sub is None:
            continue
        entry = {"api_key_configured": bool(getattr(sub, "api_key", None))}
        client = None
        try:
            client = getattr(sub, client_attr)()
            entry["requests_today"] = client.requests_today()
            entry["daily_budget"] = client.daily_budget
        except Exception:
            client = None
        try:
            games = sub.todays_games()
        except Exception:
            games = []
        by_league = {}
        for g in games or []:
            by_league.setdefault(str(g.get("league") or "?"),
                                 []).append(g)
        leagues = {}
        for league in sorted(by_league):
            if league_filter and league_filter not in league.lower():
                continue
            ranked = sorted(
                by_league[league],
                key=lambda g: 0 if g.get("status") == "live"
                else 2 if g.get("status") == "final" else 1)
            records = []
            if client is not None:
                for g in ranked[:per_league]:
                    records.append(_odds_diag_game(client, g))
            # Game-page team-stats probe (Dec 22, 2026): one
            # live/final game per league through the provider's
            # own _fetch_stats — the exact call whose result the
            # "numbers that matter" grid renders. Upcoming games
            # are skipped: their season-rates path fans out to
            # many calls, too heavy for a read-only probe.
            probe = None
            for g in ranked:
                if g.get("status") in ("live", "final"):
                    probe = _stats_diag_probe(sub, g)
                    break
            leagues[league] = {
                "games_on_slate": len(by_league[league]),
                "games_sampled": len(records),
                "markets_all_sampled_games": _odds_diag_merge(records),
                "games": records,
                "team_stats_probe": probe,
            }
        entry["leagues"] = leagues
        sports[sport] = entry
    return jsonify({
        "generated_at": datetime.now(DENVER).isoformat(timespec="seconds"),
        "note": "Read-only probe: raw /odds payloads for a few of "
                "today's games, fetched through the app's own "
                "client (cache + budget + pacing apply). 'markets' "
                "lists EVERY bet name received, including ones the "
                "parsers ignore.",
        "parser_expects": {
            "payload_shape": "response[] -> bookmakers[] -> "
                             "bets[{name, values[{value, odd}]}]",
            "prop_bet_name_must_contain_one_of":
                [mk[0] for mk in apisports._PROP_MARKETS],
            "prop_value_label_format":
                '"<Player Name> Over <line>" or "<Player Name> '
                'Under <line>", anchored at the start of the '
                "label (regex ^(.+?)\\s+(?:over|under)\\s+"
                "(\\d+(?:\\.\\d+)?), case-insensitive)",
        },
        "sports": sports,
    })


# ---------------------------------------------------------------------------
# Billboard — the owner's headline banner (Dec 16, 2026).
#
# Randy asked for "a place to send live messages from us like a
# billboard": one headline in front of every visitor — a thank-you,
# a game-night headline ("Thursday Night Football: full numbers
# live"), or a service apology when something is down. The message
# lives in the durable store (the settings table — Turso in
# production, the same home as accounts and store_taps), so it
# survives restarts and redeploys. It renders in HEADER on every
# page, bright gold with electric-blue headline type, only while a
# message is set, and runs the flash / run / sit-still attention
# cycle defined in BASE_CSS. Set or cleared from /admin/billboard
# behind the same admin key as /admin/stats. Reads go through a
# short in-process cache so page loads never wait on the store;
# setting or clearing refreshes the cache on the spot.
# ---------------------------------------------------------------------------

_BILLBOARD_KEY = "billboard_message"
# 60s (Dec 17 speed fix a3; was 20s): the message set/clear, the
# tone switch and this cache all live in the one process, and the
# setters refresh the cache on the spot — a longer TTL only cuts
# cold-cache store reads at low traffic, where the worst spikes
# were seen. The same TTL gates the tone and logo caches.
_BILLBOARD_TTL = 60.0
_billboard_cache = {"value": "", "at": 0.0}
# FW2 (Dec 30, 2026): an EMPTY cached value gets a much
# shorter leash than a set one. Tonight, on the fallback
# database, every restart and every worker that had not
# seen the set yet served the boot-empty cache for the
# full 60s TTL — the owner set the apology and the sign
# stayed blank for a minute at a time, over and over.
# A set message keeps the Dec 17 speed fix (60s); an
# empty one is re-checked against the store within
# seconds, so a message set anywhere reaches every
# worker fast and a healed store is picked back up.
_BILLBOARD_EMPTY_TTL = 5.0

# AOBE Alert logo bookends (owner rule, Dec 16 2026 — NOT
# negotiable): Randy's AOBE Alert logo sits at the BEGINNING and
# the END of the billboard, full height of the banner, on every
# page and in every state (owner message, alert, test). The file
# ships at the repo root next to app.py and is served by the
# /aobe-alert-logo.webp route below. If the asset is ever missing
# the banner simply renders without the caps — the billboard must
# never break or take a page down with it.
_BILLBOARD_LOGO_FILE = "aobe-alert-logo.webp"
_billboard_logo_cache = {"ok": False, "at": 0.0}


def _billboard_logo_ok():
    now = time.time()
    if now - _billboard_logo_cache["at"] < _BILLBOARD_TTL:
        return _billboard_logo_cache["ok"]
    try:
        ok = os.path.isfile(os.path.join(
            app.root_path, _BILLBOARD_LOGO_FILE))
    except Exception:
        ok = False
    _billboard_logo_cache.update(ok=ok, at=now)
    return ok


def _billboard_get(force=False):
    """The owner's billboard message, from the durable
    store. The DATABASE value wins: whenever the cache is
    stale the store is read and its answer — set or
    cleared — replaces the cache. FW2 (Dec 30, 2026): a
    FAILED read is no longer cached as an empty sign. The
    old code swallowed the exception, cached "" and
    stamped it fresh for the full TTL, so one bad read at
    boot (tonight: the wedged remote) blanked the sign for
    a minute at a time even though the store held the
    message. Now a failed read serves the last known value
    and earns only the short empty-cache leash, so the
    next read retries within seconds."""
    now = time.time()
    cached = _billboard_cache["value"]
    ttl = _BILLBOARD_TTL if cached else _BILLBOARD_EMPTY_TTL
    if not force and now - _billboard_cache["at"] < ttl:
        return cached
    try:
        conn = _db()
        row = conn.execute(
            "SELECT value FROM settings WHERE key = ?",
            (_BILLBOARD_KEY,)).fetchone()
        conn.close()
    except Exception:
        _billboard_cache.update(value=cached, at=now)
        return cached
    value = (row["value"] or "") if row else ""
    _billboard_cache.update(value=value, at=now)
    return value


def _billboard_set(message):
    message = (message or "").strip()[:300]
    conn = _db()
    conn.execute(
        "INSERT INTO settings (key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (_BILLBOARD_KEY, message))
    conn.commit()
    conn.close()
    _billboard_cache.update(value=message, at=time.time())


def _bb_setting_set(key, value):
    conn = _db()
    conn.execute(
        "INSERT INTO settings (key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, value))
    conn.commit()
    conn.close()


def _bb_setting_get(key):
    try:
        conn = _db()
        row = conn.execute(
            "SELECT value FROM settings WHERE key = ?",
            (key,)).fetchone()
        conn.close()
        return (row["value"] or "") if row else ""
    except Exception:
        return ""


# ---------------------------------------------------------------------------
# Board snapshots in the durable store (Dec 18, 2026 — dial-in pass,
# item 1). Before this, the games slate, the props board and the
# Hawk's Edge rows lived only in this process's memory, so every
# restart/deploy emptied the boards until the keeper rebuilt them —
# and a deploy during live games left visitors staring at bare
# pages. Now the keeper writes the last good boards into the same
# durable store the accounts live in (Turso in production), and the
# routes seed from those snapshots when the in-memory board is
# still empty after a restart. A snapshot is only ever served the
# same Denver day it was written and inside its freshness window,
# and only while fresh data has not landed yet — it is the last
# REAL board, never sample data.
# ---------------------------------------------------------------------------

# Dec 22, 2026: the props window widens 1800s -> 7200s (the
# owner's standing call). At 30 minutes the snapshot aged out
# mid-stall and the page went bare while the supply layer was
# silently dead; two hours of last-real-board cover matches
# the Edge board's window and gives the supply watchdog below
# room to heal the feed before a visitor ever sees bare.
_BOARD_SNAP_MAX_AGE = {"games": 900.0, "props": 7200.0, "edge": 7200.0}
_board_snap_saved_at = {"at": 0.0}


def _board_snap_save(kind, data):
    try:
        _bb_setting_set("snap_board_" + kind, json.dumps({
            "at": time.time(),
            "day": datetime.now(DENVER).date().isoformat(),
            "data": data,
        }, default=str))
    except Exception:
        pass


def _board_snap_load(kind):
    """The last persisted board of this kind, or None when there is
    none, it is from another Denver day, or it is past its window."""
    try:
        raw = _bb_setting_get("snap_board_" + kind)
        if not raw:
            return None
        snap = json.loads(raw)
        if snap.get("day") != datetime.now(DENVER).date().isoformat():
            return None
        if time.time() - float(snap.get("at") or 0) > \
                _BOARD_SNAP_MAX_AGE.get(kind, 900.0):
            return None
        data = snap.get("data")
        return data if isinstance(data, list) and data else None
    except Exception:
        return None


def _board_snap_age(kind):
    """(age_seconds, entry_count) of the durable snapshot for
    one board kind, or None when there is no usable snapshot
    (missing, another Denver day). Unlike _board_snap_load this
    ignores the freshness window: the safeguard layer needs to
    know a snapshot EXISTS and how old it is even past the
    window the routes serve it under."""
    try:
        raw = _bb_setting_get("snap_board_" + kind)
        if not raw:
            return None
        snap = json.loads(raw)
        if snap.get("day") != datetime.now(DENVER).date().isoformat():
            return None
        data = snap.get("data")
        if not isinstance(data, list):
            return None
        return (time.time() - float(snap.get("at") or 0),
                len(data))
    except Exception:
        return None


def _board_snap_persist():
    """Keeper step (throttled to ~once a minute): write the current
    games / props / edge boards through to the durable store."""
    now = time.time()
    if now - _board_snap_saved_at["at"] < 60.0:
        return
    _board_snap_saved_at["at"] = now
    try:
        games = [g for g in provider.todays_games()
                 if g.get("league") in DATA_LEAGUES]
        if games:
            _board_snap_save("games", games)
    except Exception:
        pass
    try:
        entries = provider.props_board(40)
        if entries:
            _board_snap_save("props", entries)
    except Exception:
        pass
    try:
        with _edge_cache_lock:
            rows = _edge_cache.get("rows")
        if rows:
            _board_snap_save("edge", rows)
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Props supply watchdog (Dec 22, 2026 — the permanent fix for
# the silent /props outages of Dec 20 and Dec 22). The keeper
# already persists board snapshots and the request path already
# logs an empty board; what was missing is a step that NOTICES
# the pattern — prop games due, fetches due, the served board
# (live board + durable snapshot) still empty past the snapshot
# window — and forces the supply to try again, loudly, instead
# of waiting for a human to find a bare page. Forcing goes
# through oddsapi.maybe_refresh(force=True): it skips only the
# cadence / attempt throttles that can latch a stall, never
# the vendor budget caps, so a watchdog pass can spend at most
# a handful of requests inside the same daily allowance.
# ---------------------------------------------------------------------------

_PROPS_WATCHDOG_FORCE_S = 1800.0   # at most one forced pass / 30 min
_PROPS_WATCHDOG_GAMES = 4          # games per forced pass
_props_watchdog = {"empty_since": None, "force_at": 0.0,
                   "loaded": False}

# Dec 22, 2026 (diagnosis of the post-fix outage): the empty
# clock used to live only in this process's memory, so the
# 08:30 deploy restart re-blinded the watchdog for a full
# 7200s while the board had already been empty since 02:43 —
# it could not have produced a single PROPS SUPPLY line
# before ~10:31 no matter what the supply layer did. The
# stamp now persists in the settings store (the same durable
# home as the board snapshots), so a restart resumes the
# clock instead of restarting it.
_PROPS_WATCHDOG_SETTING = "props_watchdog_empty_since"
_PROPS_WATCHDOG_STAMP_MAX_AGE = 7 * 86400.0


def _props_watchdog_clock_load():
    """The persisted emptiness stamp (epoch), or None."""
    try:
        raw = _bb_setting_get(_PROPS_WATCHDOG_SETTING)
        return float(raw) if raw else None
    except (TypeError, ValueError):
        return None


def _props_watchdog_clock_store(value):
    try:
        _bb_setting_set(_PROPS_WATCHDOG_SETTING,
                        "" if value is None
                        else repr(float(value)))
    except Exception:
        pass


def _props_watchdog_set_empty_since(value):
    """Set the emptiness clock, writing through to the
    durable store on change only (the keeper ticks every
    ~20s; a steady state must not write)."""
    if _props_watchdog["empty_since"] == value:
        return
    _props_watchdog["empty_since"] = value
    _props_watchdog_clock_store(value)


def _props_watchdog_hydrate(now):
    """First pass of the process: fold the persisted stamp
    into memory, so the emptiness clock survives restarts.
    A stamp from the future (a test clock, a skewed host) or
    older than a week is not a live outage — ignore it."""
    if _props_watchdog["loaded"]:
        return
    _props_watchdog["loaded"] = True
    stored = _props_watchdog_clock_load()
    if stored is not None and stored <= now \
            and now - stored <= _PROPS_WATCHDOG_STAMP_MAX_AGE:
        _props_watchdog["empty_since"] = stored


def _props_due_games(now=None):
    """Games in oddsapi.LEAGUES (NBA / NFL / NCAAF) whose prop
    lines should exist right now — inside oddsapi's own fetch
    window (starts within a day, not past the post-start
    dead-line). Mirrors maybe_refresh's gates; the refresh
    itself re-checks them all anyway."""
    now = time.time() if now is None else now
    due = []
    try:
        games = provider.todays_games()
    except Exception:
        return due
    for g in games or []:
        if g.get("league") not in oddsapi.LEAGUES:
            continue
        start = g.get("start_ts")
        if not start:
            continue
        start = float(start)
        if start - now > oddsapi.WINDOW_S:
            continue
        if now > start + oddsapi.AFTER_START_S:
            continue
        due.append(g)
    return due


def _props_supply_watchdog(now=None):
    """One watchdog pass (keeper step). Returns True when a
    forced refresh was attempted. State lives in
    _props_watchdog; tests drive it with explicit `now`."""
    now = time.time() if now is None else now
    _props_watchdog_hydrate(now)
    try:
        entries = provider.props_board(40)
    except Exception:
        entries = []
    if not entries:
        entries = _board_snap_load("props") or []
    if entries:
        _props_watchdog_set_empty_since(None)
        return False
    due = _props_due_games(now)
    if not due:
        _props_watchdog_set_empty_since(None)
        return False
    if _props_watchdog["empty_since"] is None:
        _props_watchdog_set_empty_since(now)
        return False
    empty_for = now - _props_watchdog["empty_since"]
    if empty_for < _BOARD_SNAP_MAX_AGE.get("props", 7200.0):
        return False
    if now - _props_watchdog["force_at"] < _PROPS_WATCHDOG_FORCE_S:
        return False
    _props_watchdog["force_at"] = now
    print(f"[aobe-stats] PROPS SUPPLY SILENT: props board "
          f"empty for {int(empty_for)}s with {len(due)} prop "
          f"game(s) due; forcing refresh", flush=True)
    refreshed = []
    for game in due[:_PROPS_WATCHDOG_GAMES]:
        try:
            if oddsapi.maybe_refresh(game, force=True):
                refreshed.append(game.get("id"))
        except Exception as exc:
            print(f"[aobe-stats] PROPS SUPPLY SILENT: forced "
                  f"refresh raised for game {game.get('id')} "
                  f"({exc.__class__.__name__}: {exc})",
                  flush=True)
        # Dec 22, 2026 (diagnosis): a forced refresh only
        # refills the line cache — the board itself is built
        # by the player builds, whose only automatic driver
        # is the warmer, and the warmer can be budget-gated
        # shut (see provider._maybe_warm_live). Kick the
        # build for the same game, exactly as the warm
        # worker does right after its refresh, so a watchdog
        # pass can actually refill the board instead of
        # only re-buying lines nobody renders.
        # players_for_game self-bounds (async build, short
        # wait) and the vendor client's own daily budget
        # stays the hard stop underneath it.
        try:
            provider.players_for_game(game.get("id"))
        except Exception:
            pass
    # Dec 24, 2026 (instrumentation): a forced pass used to
    # leave no trace of what it hit — on Dec 24 eight forced
    # passes ran overnight and none recorded whether the
    # refresh landed or the build produced anyone. The pass
    # now closes with its outcome: which games actually
    # refreshed, and how many entries the board holds after.
    try:
        after = len(provider.props_board(40))
    except Exception:
        after = -1
    print(f"[aobe-stats] PROPS SUPPLY WATCHDOG: forced pass "
          f"done — refreshed={refreshed} "
          f"board_entries_after={after}", flush=True)
    return True


# ---------------------------------------------------------------------------
# Props per-game supply pass (Dec 24, 2026). The watchdog above
# only fires when the WHOLE board is empty. On the morning of
# Dec 24 the board held the NFL game while two due bowl games
# had nothing: their league's slate ask died with the exhausted
# API-Sports budget (the slate now folds their persisted
# fixtures back in — see provider._merge_todays_fixtures), the
# warmer — the only maybe_refresh caller — is gated off at
# that same budget, and the watchdog saw a non-empty board and
# stood down. But the props supply itself spends NOTHING from
# the API-Sports budget: lines are PropLine's (its own daily
# cap, enforced inside maybe_refresh) and pregame form falls
# back to Statpad when the primary build comes back empty. So
# a due game that is missing from the board gets its line
# refresh and its build kicked here, per game, on a plain
# cadence, whatever the board's overall state and whatever
# the warmer's gate says.
# ---------------------------------------------------------------------------

_PROPS_SUPPLY_PASS_S = 600.0    # per-game kick cadence
_props_supply_kicks = {}        # game id -> epoch of last kick


def _props_supply_pass(now=None):
    """One per-game props supply pass (keeper step). Returns
    the (game_id, action) kicks it made; a pass that finds
    every due game already on the board makes none."""
    now = time.time() if now is None else now
    due = _props_due_games(now)
    if not due:
        return []
    try:
        entries = provider.props_board(40)
    except Exception:
        entries = []
    on_board = {e.get("game_id") for e in entries or []}
    acted = []
    for game in due[:_PROPS_WATCHDOG_GAMES]:
        gid = game.get("id")
        if gid is None or gid in on_board:
            continue
        if now - _props_supply_kicks.get(gid, 0) \
                < _PROPS_SUPPLY_PASS_S:
            continue
        _props_supply_kicks[gid] = now
        try:
            lines, _lines_at = oddsapi.cached_props(gid)
        except Exception:
            lines = None
        if not lines:
            try:
                if oddsapi.maybe_refresh(game, force=True):
                    acted.append((gid, "lines-refreshed"))
                else:
                    acted.append((gid, "refresh-skipped"))
            except Exception as exc:
                print(f"[aobe-stats] PROPS SUPPLY PASS: refresh "
                      f"raised for game {gid} "
                      f"({exc.__class__.__name__}: {exc})",
                      flush=True)
            continue
        try:
            provider.players_for_game(gid)
            acted.append((gid, "build-kicked"))
        except Exception:
            pass
    if acted:
        print(f"[aobe-stats] PROPS SUPPLY PASS: due games off "
              f"the board kicked: {acted}", flush=True)
    return acted


def _seed_edge_cache():
    """Seed the Edge cache from the durable snapshot when a restart
    left it empty. The seed is stamped nearly-stale so the normal
    stale-while-revalidate path kicks a rebuild at once while the
    first visitor still sees the last real board."""
    with _edge_cache_lock:
        if _edge_cache.get("rows") is not None:
            return
    seeded = _board_snap_load("edge")
    if seeded:
        with _edge_cache_lock:
            if _edge_cache.get("rows") is None:
                _edge_cache["rows"] = seeded
                _edge_cache["at"] = time.time() - _EDGE_CACHE_TTL_S + 20.0


# ---------------------------------------------------------------------------
# Safeguard layer (Dec 22, 2026 — the owner's order: fail-proofs
# on every surface, NEVER silent, "just like if it were the
# emergency systems"). The day's two outages are the spec:
# /props stood empty ~10 hours before anyone noticed, and the
# game-page team stats emptied through a rate-limit spiral the
# owner found himself. He must never be the monitoring system
# again. Three parts:
#
#   1. /admin/health reports every surface's state from REAL
#      internal signals — client last-success stamps, breaker
#      states, slate contents, cache stamps — never invented.
#   2. Degraded-mode rendering: a surface with last-good real
#      data serves it, labeled "Updating — showing the latest
#      numbers we have", instead of going bare (the client and
#      the board snapshots carry the data; the game page and
#      /props carry the label).
#   3. Self-logging: every transition into degraded/empty while
#      games are in play writes a loud SAFEGUARD line, and so
#      does the recovery — "fixed" is only ever read off the
#      live state, never assumed from code.
#
# Finals are their own sub-surface (game_stats.finals): on
# Dec 22 the live grids healed within minutes of the rate-limit
# fix while a final's page (/game/528104) still stood empty —
# one blended stats state would have called that healthy.
# ---------------------------------------------------------------------------

_PROCESS_START = time.time()

_STATE_RANK = {"ok": 0, "degraded": 1, "empty": 2}


def _worse(a, b):
    return a if _STATE_RANK[a] >= _STATE_RANK[b] else b


def _surface_states(s):
    """Pure decision layer for the safeguard states: raw signals
    in (plain data, ages in seconds or None), per-surface
    {state, reason, last_good_age_s} out. Kept free of the app
    objects so the check suite can drive it with simulated
    signals and prove the states match the simulated reality.
    The boot grace: inside the first 180s of a process, an
    "empty" downgrades to "degraded" — the keeper pays the
    cold builds at boot, and a deploy must not read as an
    outage before its first cycles have run."""
    boot = s.get("process_age_s", 0) < 180.0
    out = {}

    sc = s["scores"]
    if sc["games"] == 0:
        if sc["snapshot_games"]:
            state, reason = "degraded", \
                "slate empty; the home board serves its snapshot"
        else:
            state, reason = "empty", \
                "no games on the slate and no snapshot behind it"
    elif sc["games_breaker_open"]:
        state, reason = "degraded", \
            "scores path breaker open; serving the last slate"
    elif sc["games_last_ok_age_s"] is None:
        state, reason = "degraded", \
            "games on the slate but no successful slate fetch " \
            "yet this process"
    elif sc["live"] and sc["games_last_ok_age_s"] > 300:
        state, reason = "degraded", \
            "slate refresh overdue with games live"
    else:
        state, reason = "ok", "slate current"
    out["scores"] = {"state": state, "reason": reason,
                     "last_good_age_s": sc["games_last_ok_age_s"]}

    # Dec 25, 2026 (pipe fix, diagnosis 4d): a third class —
    # upcoming. The Dec 25 game-page flaps were upcoming
    # games (bare season-rates grids hours before tip) and
    # no surface watched that class, so health read "ok"
    # over bare pages. Upcoming mirrors the finals rules
    # below. A caller driving this pure layer with a
    # partial signal dict (the check suites exec it
    # standalone) may omit the class; the real gather
    # always supplies it.
    for name, key in (("game_stats_live", "live"),
                      ("game_stats_finals", "finals"),
                      ("game_stats_upcoming", "upcoming")):
        gs = s.get(key)
        if gs is None:
            continue
        # F3 (Dec 22, 2026): the surface's last-good age is the
        # newest real data behind ANY of the page's stats
        # blocks, and a page serving team form / player lines
        # with a bare glance grid is degraded — never "empty".
        # "Empty" now means what a visitor would mean by it:
        # no stats block of any kind is landing.
        page_n = gs.get("with_page_stats", 0)
        _ages = [a for a in (gs["last_landing_age_s"],
                             gs.get("page_last_landing_age_s"),
                             gs.get("store_age_s"))
                 if a is not None]
        last_good = min(_ages) if _ages else None
        if gs["games"] == 0:
            state, reason = "ok", f"no {key} games on the slate"
        elif gs["with_stats"] >= gs["games"] and \
                not gs["breaker_open"]:
            state, reason = "ok", "grids filled"
        elif gs["with_stats"] >= gs["games"]:
            state, reason = "degraded", \
                "grids filled but the stats path breaker is open"
        elif page_n > 0:
            state, reason = "degraded", \
                f"{key} pages serve team form and player " \
                f"lines, but the glance grid is bare"
        elif gs["with_stats"] == 0:
            if key == "live":
                if gs["breaker_open"] or \
                        gs["path_last_ok_age_s"] is None or \
                        gs["path_last_ok_age_s"] > 300:
                    state, reason = "empty", \
                        "live games in play and no team stats " \
                        "are landing"
                else:
                    state, reason = "degraded", \
                        "stats landing but live grids not " \
                        "filled yet"
            else:
                if gs["breaker_open"] or \
                        gs["path_last_ok_age_s"] is None or \
                        gs["path_last_ok_age_s"] > 600:
                    state, reason = "empty", \
                        f"{key} on the slate and no {key} " \
                        "stats are landing"
                elif gs["last_landing_age_s"] is None and \
                        s.get("process_age_s", 0) > 600:
                    state, reason = "empty", \
                        f"no {key} stats have landed this process"
                else:
                    state, reason = "degraded", \
                        f"{key} on the slate, none carries " \
                        "stats yet"
        else:
            state, reason = "degraded", \
                f"{gs['games'] - gs['with_stats']} of " \
                f"{gs['games']} {key} games missing stats"
            if key in ("finals", "upcoming") and \
                    gs["last_landing_age_s"] is not None and \
                    gs["last_landing_age_s"] <= 1800:
                state, reason = "ok", \
                    f"{key} stats landing; coverage fills by " \
                    "warm rotation"
        # Landing fix (Dec 22, 2026): when nothing has landed
        # but the statistics path is drawing EMPTY answers, name
        # that in the reason. "No stats landing" over a path
        # whose last success reads fresh looks like a fetch
        # problem; a vendor answering with no rows is a data
        # problem, and the alarm text should say which.
        if gs["games"] > 0 and gs["with_stats"] == 0 and \
                gs.get("path_last_empty_age_s") is not None and \
                gs["path_last_empty_age_s"] <= 900:
            reason += (
                " — the vendor is answering statistics calls "
                "with no data (last empty answer "
                f"{int(gs['path_last_empty_age_s'])}s ago)")
        # Persistence layer (Dec 22, 2026): grids serving SAVED
        # numbers from the durable store are real data on real
        # pages, so the surface is degraded-with-data — never
        # "ok" (nothing fresh landed) and never "empty" (a
        # visitor sees numbers). The reason names the saved
        # data and its true age, so this state can never be
        # confused with "never landed": that is the with_stats
        # == 0 path above, untouched.
        store_n = gs.get("with_store_stats", 0)
        if store_n > 0 and gs["with_stats"] > 0:
            store_age = gs.get("store_age_s")
            age_txt = (f"{int(store_age)}s old"
                       if store_age is not None else "saved")
            if state == "ok":
                state = "degraded"
                if store_n >= gs["with_stats"]:
                    reason = (
                        f"grids filled from saved numbers "
                        f"(newest saved data {age_txt}); the "
                        f"feed has not answered since")
                else:
                    reason = (
                        f"grids filled; {store_n} grid(s) "
                        f"serving saved numbers (newest saved "
                        f"data {age_txt})")
            elif state == "degraded":
                reason += (
                    f" — {store_n} grid(s) serving saved "
                    f"numbers (newest saved data {age_txt})")
        out[name] = {"state": state, "reason": reason,
                     "last_good_age_s": last_good}

    pr = s["props"]
    if pr["due"] == 0:
        state, reason = "ok", "no prop games due"
        last_good = pr["board_age_s"]
    elif pr["board_entries"] > 0:
        if pr["board_age_s"] is not None and pr["board_age_s"] > 900:
            state, reason = "degraded", \
                "board serving player builds older than the " \
                "player TTL"
        else:
            state, reason = "ok", "board filled"
        last_good = pr["board_age_s"]
    elif pr["snapshot_entries"] > 0:
        if pr["snapshot_age_s"] is not None \
                and pr["snapshot_age_s"] \
                > _BOARD_SNAP_MAX_AGE.get("props", 7200.0):
            # Dec 24, 2026: the snapshot exists but is past the
            # age the /props route will serve it at — the route
            # shows an empty board, so health must not claim
            # the snapshot is serving. (Dec 24's incident: the
            # snapshot crossed its 7,200s window at ~02:00 and
            # the page went bare while health kept saying
            # "serving the durable snapshot" for six hours.)
            state, reason = "empty", \
                "live board empty; snapshot past its serve window"
        else:
            state, reason = "degraded", \
                "live board empty; serving the durable snapshot"
        last_good = pr["snapshot_age_s"]
    else:
        state, reason = "empty", \
            "prop games due and the board is empty"
        last_good = pr["board_age_s"]
    out["props"] = {"state": state, "reason": reason,
                    "last_good_age_s": last_good}

    ed = s["edge"]
    if ed["rows"]:
        if ed["cache_age_s"] is not None and ed["cache_age_s"] > 300:
            state, reason = "degraded", \
                "board not rebuilt inside four cache windows"
        else:
            state, reason = "ok", "board built"
        last_good = ed["cache_age_s"]
    elif ed["snapshot_entries"] > 0:
        state, reason = "degraded", \
            "no build yet; the route serves the durable snapshot"
        last_good = ed["snapshot_age_s"]
    elif ed["slate_games"] == 0:
        state, reason = "ok", "no games on the slate"
        last_good = ed["cache_age_s"]
    else:
        state, reason = "empty", \
            "games on the slate and no Edge board"
        last_good = ed["cache_age_s"]
    out["edge"] = {"state": state, "reason": reason,
                   "last_good_age_s": last_good}

    if boot:
        for block in out.values():
            if block["state"] == "empty":
                block["state"] = "degraded"
                block["reason"] += " (process warming up)"
    return out


def _min_age(ages):
    """The freshest of a set of ages (None-safe)."""
    vals = [a for a in ages if a is not None]
    return min(vals) if vals else None


# Dec 26, 2026 (hardening): the pipe-scores contribution
# to the health gather below is cached for a minute. See
# the note at the call site — pipe.health_block() is a
# remote-store aggregation, and this gather runs on the
# keeper's 20-second tick, on billboard verdicts, and on
# the health page; the cache is what keeps that cost
# bounded no matter how many gathers happen.
_PIPE_SCORES_CACHE = {"at": 0.0, "ages": []}


def _gather_health_signals(now=None):
    """Read the app's real state into the plain signal dict
    _surface_states decides on. Every value comes from an
    object that actually serves visitors — the slate dicts
    themselves (what a game page would render), the clients'
    last-success and breaker state, the player caches behind
    /props, the Edge cache, the durable snapshots. Nothing is
    fetched and nothing is estimated. NOTE (Dec 22, 2026): the
    older /admin/odds-markets team_stats_probe can lag reality
    — it reads through the negative cache and reported
    stats_landed:false for a game whose own page showed full
    stats two minutes later. Where a probe and the slate
    disagree, the slate (live page content) is ground truth;
    that is why this gather reads the slate dicts first and
    treats client stamps as supporting evidence."""
    now = time.time() if now is None else now
    try:
        games = [g for g in provider.todays_games()
                 if g.get("league") in DATA_LEAGUES]
    except Exception:
        games = []

    def _has_stats(g):
        try:
            return bool((g.get("stats") or {}).get("away"))
        except Exception:
            return False

    subs_by_sport = getattr(provider, "providers", None) or {}

    def _has_page_stats(g):
        """F3 (Dec 22, 2026): would this game's PAGE serve any
        stats block right now — the glance grid, the box-score
        player lines riding the game dict, or a cached pregame
        shell carrying team form / leaders? Health used to
        count only the grid; on Dec 22 evening the shells and
        lines were landing while the grid path spiralled, and
        the surface cried empty over pages carrying numbers.
        The instrument now measures what pages serve."""
        if _has_stats(g):
            return True
        try:
            if g.get("live_players"):
                return True
        except Exception:
            pass
        sub = subs_by_sport.get(g.get("sport"))
        fn = getattr(sub, "pregame_serves_stats", None)
        if fn is not None:
            try:
                return bool(fn(g.get("id")))
            except Exception:
                return False
        return False

    signals = {"now": now, "process_age_s": now - _PROCESS_START}
    signals["scores"] = {
        "games": len(games),
        "live": sum(1 for g in games if g.get("status") == "live"),
        "games_last_ok_age_s": None,
        "games_breaker_open": False,
        "snapshot_games": 0,
    }
    for key, status in (("live", "live"), ("finals", "final"),
                        ("upcoming", "upcoming")):
        # The game-stats classes measure the leagues the
        # stats layers serve (STATS_LEAGUES) — a scores-only
        # league's games carry no grids by design today and
        # must not count as missing stats here.
        cls = [g for g in games if g.get("status") == status
               and g.get("league") in STATS_LEAGUES]
        signals[key] = {
            "games": len(cls),
            "with_stats": sum(1 for g in cls if _has_stats(g)),
            # Persistence layer (Dec 22, 2026): of the grids
            # that would render, how many are serving SAVED
            # numbers from the durable store (the provider
            # marks them stats_from_store with the payload's
            # true landing epoch), and the age of the newest
            # saved data being served. A store-served grid is
            # real data on the page — degraded-with-data in
            # _surface_states, never "ok", never "empty".
            "with_store_stats": sum(
                1 for g in cls
                if _has_stats(g) and g.get("stats_from_store")),
            "store_age_s": _min_age(
                [now - g["stats_from_store"] for g in cls
                 if g.get("stats_from_store")]),
            "with_page_stats": sum(
                1 for g in cls if _has_page_stats(g)),
            "last_landing_age_s": None,
            "page_last_landing_age_s": None,
            "path_last_ok_age_s": None,
            "breaker_open": False,
        }
    games_ok_ages, stats_ok_ages = [], []
    stats_empty_ages = []
    games_breaker = stats_breaker = False
    landings = {"live": [], "finals": [], "upcoming": []}
    page_landings = {"live": [], "finals": [], "upcoming": []}
    board_ages = []
    for sub in (getattr(provider, "providers", None) or {}).values():
        try:
            landed = sub.stats_landings(now)
        except Exception:
            landed = {}
        for status, key in (("live", "live"), ("final", "finals"),
                            ("upcoming", "upcoming")):
            if landed.get(status) is not None:
                landings[key].append(landed[status])
        try:
            landed_page = sub.page_stats_landings(now)
        except Exception:
            landed_page = {}
        for status, key in (("live", "live"), ("final", "finals"),
                            ("upcoming", "upcoming")):
            if landed_page.get(status) is not None:
                page_landings[key].append(landed_page[status])
        try:
            clients = sub.client_health(now)
        except Exception:
            clients = {}
        for cdata in clients.values():
            paths = cdata.get("paths") or {}
            gpath = paths.get("/games") or {}
            if gpath.get("last_ok_age_s") is not None:
                games_ok_ages.append(gpath["last_ok_age_s"])
            if (gpath.get("breaker") or {}).get("open"):
                games_breaker = True
            spath = paths.get("/games/statistics/teams") or {}
            if spath.get("last_ok_age_s") is not None:
                stats_ok_ages.append(spath["last_ok_age_s"])
            if spath.get("last_empty_age_s") is not None:
                stats_empty_ages.append(spath["last_empty_age_s"])
            if (spath.get("breaker") or {}).get("open"):
                stats_breaker = True
        try:
            supply = sub.props_supply(now)
        except Exception:
            supply = {}
        if supply.get("newest_prop_build_age_s") is not None:
            board_ages.append(supply["newest_prop_build_age_s"])
    # Dec 26, 2026 (cutover completion): the ages above come
    # only from vendor clients, so with vendor calls off the
    # scores surface could never read ok again — no vendor
    # /games success is ever stamped while the pipe lands
    # fresh slates underneath. The pipe's own per-league
    # score landings count toward the same signal: the
    # freshest league ingest is the slate's last-ok age.
    #
    # Dec 26, 2026 (hardening, after the e2aae8f rollback):
    # as first written, this block called health_block() on
    # EVERY gather — and the gather runs on the keeper's
    # 20-second tick ("cheap reads only"), on billboard
    # verdicts, and on the health page, in the same single
    # worker that serves every page. health_block() is a
    # remote-store aggregation (18 queries over 5 fresh
    # connections, measured locally), so each gather's cost
    # rode the store's latency — the one new recurring load
    # that deploy carried, into a store already straining.
    # The pipe's ages move on ingest timescales (60s/300s
    # cadences), so the contribution is cached for a minute:
    # the signal is the same, the cost is bounded, and no
    # caller can re-enter the aggregation faster than the
    # cache allows. A failed refresh contributes no pipe
    # ages to that gather — exactly the uncached block's
    # failure shape — and leaves the cache stamp untouched,
    # so the next gather retries the refresh.
    try:
        if now - _PIPE_SCORES_CACHE["at"] >= 60.0:
            import pipe as _pipe_mod
            _ages = []
            _pipe_scores = (_pipe_mod.health_block(now).get(
                "scores") or {}).values()
            for _lg in _pipe_scores:
                if _lg.get("last_ok_age_s") is not None:
                    _ages.append(_lg["last_ok_age_s"])
            _PIPE_SCORES_CACHE["ages"] = _ages
            _PIPE_SCORES_CACHE["at"] = now
        games_ok_ages.extend(_PIPE_SCORES_CACHE["ages"])
    except Exception:
        pass
    signals["scores"]["games_last_ok_age_s"] = _min_age(games_ok_ages)
    signals["scores"]["games_breaker_open"] = games_breaker
    snap = _board_snap_age("games")
    if snap:
        signals["scores"]["snapshot_games"] = snap[1]
    for key in ("live", "finals", "upcoming"):
        signals[key]["last_landing_age_s"] = _min_age(landings[key])
        signals[key]["page_last_landing_age_s"] = _min_age(
            page_landings[key])
        signals[key]["path_last_ok_age_s"] = _min_age(stats_ok_ages)
        signals[key]["path_last_empty_age_s"] = _min_age(
            stats_empty_ages)
        signals[key]["breaker_open"] = stats_breaker

    try:
        entries = provider.props_board(40)
    except Exception:
        entries = []
    snap = _board_snap_age("props")
    signals["props"] = {
        "due": len(_props_due_games(now)),
        "board_entries": len(entries),
        "board_age_s": _min_age(board_ages),
        "snapshot_entries": snap[1] if snap else 0,
        "snapshot_age_s": snap[0] if snap else None,
    }

    with _edge_cache_lock:
        rows, at = _edge_cache.get("rows"), _edge_cache.get("at") or 0.0
    snap = _board_snap_age("edge")
    signals["edge"] = {
        "rows": len(rows) if rows else 0,
        "cache_age_s": (now - at) if rows else None,
        "snapshot_entries": snap[1] if snap else 0,
        "snapshot_age_s": snap[0] if snap else None,
        # The Edge board prices only the stats leagues'
        # games; a slate of scores-only games is "no games
        # on the slate" to this surface, not an empty board.
        "slate_games": len([g for g in games
                            if g.get("league") in STATS_LEAGUES]),
    }
    return signals


def _surface_health(now=None):
    """The full /admin/health document: per-surface states from
    _surface_states over freshly gathered signals, with the
    signal details attached so a reader (human or watch) can
    see WHY a surface reads as it does."""
    now = time.time() if now is None else now
    signals = _gather_health_signals(now)
    states = _surface_states(signals)
    overall = "ok"
    for block in states.values():
        overall = _worse(overall, block["state"])
    game_stats_state = _worse(
        _worse(states["game_stats_live"]["state"],
               states["game_stats_finals"]["state"]),
        states["game_stats_upcoming"]["state"])

    def _block(name, sig):
        b = dict(states[name])
        b["signals"] = {k: v for k, v in sig.items()}
        return b

    health = {
        "generated_at": datetime.now(DENVER).isoformat(
            timespec="seconds"),
        "process_age_s": int(signals["process_age_s"]),
        "overall": overall,
        "surfaces": {
            "scores": _block("scores", signals["scores"]),
            "game_stats": {
                "state": game_stats_state,
                "live": _block("game_stats_live", signals["live"]),
                "finals": _block("game_stats_finals",
                                 signals["finals"]),
                "upcoming": _block("game_stats_upcoming",
                                   signals["upcoming"]),
            },
            "props": _block("props", signals["props"]),
            "edge": _block("edge", signals["edge"]),
        },
    }
    # Statpad co-source diagnostics (Dec 23, 2026, round 2):
    # the gap-filler's own account of itself — whether it is
    # keyed, how many calls it has made this process, why its
    # most recent attempt missed, and how its most recent
    # match was made. Round 1's last_miss() hook shipped
    # unread by any surface, which is why the Dec 23 live
    # failure could not name its own cause from outside;
    # this block closes that. Read-only, defensive: any
    # surprise leaves health exactly as it was.
    #
    # THE CUTOVER (Dec 25, 2026): the statpad block above is
    # replaced by the supply block below. The vendors are
    # out of the serving path — their transports are
    # config-guarded off in apisports.py / statpad.py — and
    # health now says so in the open: the pipe is the
    # supply, and the vendor lines report their inert state
    # (enabled False, primary False, calls frozen at
    # whatever the process made before the cut). The detail
    # fields stay readable for the rollback case
    # (AOBE_VENDOR_CALLS=1), when they go live again.
    try:
        import sys as _sys
        _pmod = _sys.modules.get("provider")
        _sp = (getattr(_pmod, "statpad", None)
               if _pmod is not None else None)
    except Exception:
        _sp = None
    if _sp is not None:
        try:
            health["statpad"] = {
                "enabled": _sp.enabled(),
                "primary": _sp.primary_mode(),
                "calls": _sp.call_count(),
                "last_miss": _sp.last_miss(),
                "last_match": _sp.last_match(),
            }
        except Exception:
            pass
    # The Statpad reserve guard (Dec 25, 2026): the
    # fallback's budget book, read the same defensive way
    # — budget remaining until the reserve is spent, calls
    # used since the guard deployed, and the mode it
    # enforces (fallback-only). At budget_remaining 0
    # Statpad is inert until a manual reset.
    try:
        import statpad_guard as _sgmod
        health["statpad_guard"] = _sgmod.summary()
    except Exception:
        pass
    try:
        import apisports as _asmod
        health["supply"] = {
            "source": "espn-pipe",
            "vendor_calls_enabled": _asmod.vendor_calls_enabled(),
            "apisports": ("live" if _asmod.vendor_calls_enabled()
                          else "inert"),
            "statpad": ("live" if _asmod.vendor_calls_enabled()
                        else "inert"),
        }
    except Exception:
        pass
    # AOBE Live Sports pipe (Dec 25, 2026): the pipe reports
    # itself the same way — per-league ingest freshness read
    # from its own ledger and store, plus the warmer's
    # last-pass account (landed / still due). Since the
    # cutover the pipe IS the supply: this block is the
    # first place to look when a surface degrades.
    # Read-only, defensive: any surprise leaves health
    # exactly as it was.
    try:
        health["pipe"] = _pipe.health_block(now)
    except Exception:
        pass
    _safeguard_log(health, now)
    return health


_safeguard_seen = {}   # surface name -> (state, since epoch)


def _safeguard_log(health, now=None):
    """Loud, greppable transition lines (Dec 22, 2026): a
    surface ENTERING degraded/empty logs SAFEGUARD at once, and
    its return to ok logs the recovery with how long it was
    bad — the log alone can then prove an outage's shape and
    its end. Steady states log nothing. Driven by the keeper
    every tick and by every /admin/health read, so transitions
    are caught even between watch polls."""
    now = time.time() if now is None else now
    blocks = {
        "scores": health["surfaces"]["scores"],
        "game_stats_live": health["surfaces"]["game_stats"]["live"],
        "game_stats_finals":
            health["surfaces"]["game_stats"]["finals"],
        "game_stats_upcoming":
            health["surfaces"]["game_stats"]["upcoming"],
        "props": health["surfaces"]["props"],
        "edge": health["surfaces"]["edge"],
    }
    for name, block in blocks.items():
        state = block["state"]
        prev = _safeguard_seen.get(name)
        if prev is not None and prev[0] == state:
            continue
        _safeguard_seen[name] = (state, now)
        if state in ("degraded", "empty"):
            print(f"[aobe-stats] SAFEGUARD {name} {state} "
                  f"{block['reason']} (last good "
                  f"{block['last_good_age_s']}s ago)",
                  flush=True)
        elif prev is not None and prev[0] in ("degraded", "empty"):
            print(f"[aobe-stats] SAFEGUARD {name} ok recovered "
                  f"after {int(now - prev[1])}s {prev[0]} — "
                  f"{block['reason']}", flush=True)


def _safeguard_pass():
    """Keeper step: compute the surface states and log any
    transition. Cheap reads only — this runs every tick."""
    _surface_health()


@app.route("/admin/health")
def admin_health():
    if not _admin_ok(request.args.get("key", "")):
        abort(403)
    return jsonify(_surface_health())


# ---------------------------------------------------------------------------
# Alert tone — the owner's one switch (Randy, Dec 17, 2026).
#
# Randy's design, kept exactly as simple as he ordered it: ONE tone
# that we create, and in the same control panel where the owner
# types the message and clicks save there is ONE more switch —
# tone ON or tone OFF. No sound choices, no other options. The
# customer decides for their own site.
#
# Randy's three rulings (Dec 17, 2026):
# * DEFAULT IS OFF. Every sign starts silent; the owner turns the
#   tone on if they want sound on real alerts.
# * THE TEST ALWAYS SOUNDS. When the scheduled public self-test
#   runs, the tone sounds even if the owner's switch is off — the
#   test has to prove the sound works. Real alerts follow the
#   owner's switch; only the test overrides it. (Browser audio
#   rules still apply: a browser that won't allow sound shows the
#   visual test exactly as before.)
# * THE TONE SOUNDS LIKE AN ALERT. It is modeled on the familiar
#   AMBER/weather alert tone's character — loud, urgent, insistent
#   two-tone alternation — because that grab is the point. But it
#   is OUR OWN generated tone: it does NOT reproduce the EAS
#   broadcast attention signal (the 853+960 Hz pair) or the WEA
#   pattern, which are restricted to the broadcast system. Same
#   family, same grab, our notes.
#
# The tone is generated in the banner script below (Web Audio
# oscillators — no audio file): 660 Hz alternating with 880 Hz
# every ~0.2s for about 2 seconds at takeover, then it stops —
# never for the life of the alert. Each note is a sawtooth plus a
# slightly detuned second sawtooth: that roughness is the buzz,
# as close in character to the real alert buzz as our own notes
# can get. The switch controls ONLY the
# sound: the emergency takeover itself has no switch and is
# untouched (locked spec, non-negotiable 1). Covered by claim 13
# of the provisional filing.
# ---------------------------------------------------------------------------

_BILLBOARD_TONE_KEY = "billboard_tone"
_billboard_tone_cache = {"on": False, "at": 0.0}


def _billboard_tone_on(force=False):
    """The owner's tone switch. Default is OFF: the tone is on
    only when the store holds an explicit "on" — no settings row
    means off. Reads ride the same short cache as the message so
    page loads never wait on the store."""
    now = time.time()
    if not force and now - _billboard_tone_cache["at"] < _BILLBOARD_TTL:
        return _billboard_tone_cache["on"]
    on = _bb_setting_get(_BILLBOARD_TONE_KEY) == "on"
    _billboard_tone_cache.update(on=on, at=now)
    return on


def _billboard_tone_set(on):
    _bb_setting_set(_BILLBOARD_TONE_KEY, "on" if on else "off")
    _billboard_tone_cache.update(on=bool(on), at=time.time())


@app.route("/admin/billboard", methods=["GET", "POST"])
def admin_billboard():
    key = request.args.get("key", "")
    if not _admin_ok(key):
        abort(403)
    if request.method == "POST":
        action = request.form.get("action")
        if action == "clear":
            _billboard_set("")
        elif action == "tone_on":
            _billboard_tone_set(True)
        elif action == "tone_off":
            _billboard_tone_set(False)
        elif action == "test_start":
            _alert_test_start()
        elif action == "test_stop":
            _alert_test_stop()
        elif action == "district_activate":
            # ONE TAP of three (deliberate-tap arming,
            # owner's correction, Dec 18, 2026): this POST is
            # a single tap. Only the THIRD counted tap —
            # each one separated by a short, deliberate pause
            # the server enforces — fires the current wording
            # (the pre-written statement unless the district
            # pre-set its own). One tap alone NEVER fires
            # it: an accidental touch must not be able to
            # set off a lockdown. Nothing to type in the
            # moment, by design.
            if _district_tap("admin") >= _TAP_TAPS_NEEDED:
                _district_activate(
                    _district_wording(), via="admin",
                    unit=request.form.get("district_unit", ""))
        elif action == "district_wording_set":
            _district_wording_set(
                request.form.get("district_wording", ""))
        elif action == "district_code_new":
            _district_code_new(
                request.form.get("district_code_label", ""))
        elif action == "district_code_revoke":
            _district_code_revoke(
                request.form.get("district_code_id", ""))
        elif action == "district_clear":
            _district_clear()
        else:
            _billboard_set(request.form.get("message", ""))
        return redirect(url_for("admin_billboard", key=key))
    state = _alert_admin_state()
    if state.get("poller_stale") and _keeper_wanted():
        # The watch itself is down: kick the poller from here.
        # This only starts the background poll thread — this
        # page never fetches a feed itself.
        _alerts_maybe_poll()
    dcodes = [{
        "id": rec.get("id") or "",
        "label": rec.get("label") or "",
        "link": url_for("district_activate",
                        code=rec.get("code") or "",
                        _external=True),
        "created_label": datetime.fromtimestamp(
            rec.get("created_at") or 0, DENVER).strftime(
                "%b %d · %I:%M %p") if rec.get("created_at")
        else "unknown",
        "revoked": bool(rec.get("revoked")),
    } for rec in _district_codes()]
    dlog = list(reversed(_district_log_entries()))[:10]
    return render_template_string(
        ADMIN_BILLBOARD, current=_billboard_get(force=True), key=key,
        tone_on=_billboard_tone_on(force=True),
        alerts=state, effective=_billboard_current(),
        dcodes=dcodes, dlog=dlog)


# ---------------------------------------------------------------------------
# Billboard alert layer (Dec 16, 2026) — phase 2 of the billboard.
#
# Randy's order: "I want AMBER alerts built in and I want weather
# alerts built in" — the billboard doubles as a community alert
# board, something no other stats site has. When a qualifying
# alert is active it OVERRIDES the owner's message (AMBER outranks
# weather); when the alert expires or leaves the feed, the owner's
# message comes back on its own. Alert headlines are shown
# VERBATIM from the official feed — never edited, never
# paraphrased — with a Details link to the official record.
#
# Sources (both verified live on Dec 16, 2026):
# * Weather: the National Weather Service API,
#   https://api.weather.gov/alerts/active?area=CO — free, no key.
#   Qualifying = status Actual, severity Severe or Extreme, and
#   the event is a Warning (Tornado, Flash Flood, Severe
#   Thunderstorm, Winter Storm, Blizzard, Flood, Extreme Wind…).
# * AMBER: FEMA IPAWS. NCMEC (missingkids.org) publishes no live
#   AMBER-alert feed — its RSS is missing-child cases ("These are
#   not AMBER Alerts") and its poster search is a case database,
#   not an alert stream — and the IPAWS /recent/ endpoints answer
#   200 with an empty alert list. What works in production is the
#   IPAWS EAS Atom feed, https://apps.fema.gov/IPAWSOPEN_EAS_
#   SERVICE/rest/feed : it lists current EAS activations with
#   their SAME event code and state FIPS. AMBER activations go
#   out over EAS with event code CAE; a Colorado entry (state
#   FIPS 08) links to the full CAP message, whose headline we
#   show verbatim. Details link = that official CAP record.
# * SILVER (Dec 30, 2026): Colorado's Silver Alert is CBI's
#   Missing Senior Citizen Alert (est. 2006) — historically a
#   media-notification program with NO EAS/IPAWS code of its
#   own. The door opened in Aug 2024, when the FCC adopted a
#   dedicated SAME event code for exactly this class: MEP
#   (Missing and Endangered Persons, FCC-24-83), written to
#   cover Silver Alerts and other endangered-missing-person
#   activations. The ingest therefore accepts MEP-coded
#   Colorado activations from the same IPAWS EAS feed, under
#   EXACTLY the AMBER discipline — verbatim headline +
#   description, sign takeover, expiry/cancel restore — one
#   tier below AMBER (a missing child outranks a missing
#   senior; both outrank weather). CBI publishes NO official
#   machine-readable Silver Alert feed (checked Dec 30, 2026:
#   cbi.colorado.gov/alerts is program prose; activations go
#   out as media bulletins, email-signup notices, news
#   releases and social posts — none of it structured, none
#   of it carrying machine-readable expiry), so no second
#   source is wired: MEP over IPAWS is the one door, and a
#   generic code (LAE, LEW, or anything else) is NEVER read
#   as a Silver Alert, whatever its text mentions.
#
# Polling rides the keeper thread (a gated step in _keeper_tick,
# ~every 60 seconds, off the request path) and results are cached
# in process — page requests NEVER touch these feeds.
#
# Test mode: /admin/billboard can put the board into alert mode
# with the fixed TEST text for 20 minutes (auto-clear, or clear
# early from the same page). A monthly test is driven by an
# external cron hitting the same trigger; every test run is
# logged (stdout + a settings row the admin page shows).
# ---------------------------------------------------------------------------

_ALERT_POLL_S = 60.0
# Fail-proofing (Dec 16, 2026, Randy's standard: "the whole site
# can go down but the safeguards in this WILL NOT FAIL"):
# * the FIRST poll after a boot comes ~30s in, not one cadence —
#   a restart must not leave a blind window. The poll
#   runs on its own thread, off the request path, so this does
#   not touch the render path's no-sync-fetch rule.
_ALERT_FIRST_POLL_S = 30.0
# * every feed fetch gets one immediate retry — a single
#   transient blip must not cost a whole cadence.
_ALERT_RETRY_PAUSE_S = 2.0
# * the watch watches itself: no completed poll in 15 minutes
#   (fifteen missed cadences) is STALE and says so, loudly, on the
#   admin page — never silently.
_ALERT_STALE_S = 900.0
_ALERT_UA = "AOBEStats/1.0 (aobestats.com billboard alerts)"
_NWS_ALERTS_URL = "https://api.weather.gov/alerts/active?area=CO"
_IPAWS_FEED_URL = ("https://apps.fema.gov/IPAWSOPEN_EAS_SERVICE"
                   "/rest/feed")
_ALERT_TEST_TEXT = (
    "THIS IS A TEST \u2014 This is a test of the AOBE Stats "
    "community alert billboard. If this were a real emergency, "
    "official information would appear here. This is only a test.")
_ALERT_TEST_SECONDS = 20 * 60
_TEST_UNTIL_KEY = "billboard_test_until"
_TEST_LOG_KEY = "billboard_test_log"
_TEST_SKIP_KEY = "billboard_test_skip_log"
# District emergency tier (Dec 18, 2026 — locked spec amendment,
# Randy's word): a district's OWN emergency message, pushed from
# the /admin/billboard controls, outranks EVERYTHING on the sign
# — including the public test — while it is active. One settings
# row holds the whole record as JSON: {"active": bool,
# "message": str, "set_at": epoch}. Display-only: the tier
# touches nothing but what the sign shows.
_DISTRICT_KEY = "billboard_district"
_DISTRICT_WORDING_KEY = "billboard_district_wording"
_DISTRICT_CODES_KEY = "billboard_district_codes"
_DISTRICT_LOG_KEY = "billboard_district_log"
_DISTRICT_READINESS_KEY = "billboard_district_readiness"
_DISTRICT_SCRATCH_KEY = "billboard_district_scratch"
# The pre-written statement (owner's word, Dec 18, 2026): a
# completed tap sequence fires EXACTLY this text — no typing
# in the moment. A district may pre-set its own wording in
# advance (stored under _DISTRICT_WORDING_KEY); the big
# button and every activation code always fire the current
# wording, which is this statement unless the district
# changed it beforehand.
_DISTRICT_STATEMENT = "EMERGENCY LOCKDOWN IN PLACE"
_DISTRICT_LEAD = "\u26a0 EMERGENCY"
_DISTRICT_LOG_CAP = 50
# Deliberate-tap arming (owner's correction, Dec 18, 2026):
# one tap NEVER fires the lockdown — an accidental touch must
# not be able to set off a life-safety order. Firing takes
# THREE counted taps with a short, deliberate pause between
# them: tap, pause, tap, pause, tap. The owner's numbers: the
# pause is half a second to a second — a tap landing faster
# than _TAP_MIN_GAP_S after the previous counted one is a
# stumble or a double-click, so it does not advance the count
# (and does not reset it either); a count left hanging past
# _TAP_STEP_EXPIRY_S silently resets. A real firing completes
# in roughly 2–3 seconds: quick, but impossible by accident.
# The count lives SERVER-SIDE in the durable settings store,
# per source (the admin page, or one activation code): there
# is no final-step request a crafted POST can replay — the
# server must have counted taps 1 and 2, in order, before
# tap 3 can fire.
_DISTRICT_TAPSEQ_KEY = "billboard_district_tapseq"
_TAP_TAPS_NEEDED = 3
_TAP_MIN_GAP_S = 0.5
_TAP_STEP_EXPIRY_S = 5.0
_ALERT_LAST_OK_KEY = "billboard_alert_last_ok"
_ALERT_LAST_POLL_KEY = "billboard_alert_last_poll"
_ALERT_SNAPSHOT_KEY = "billboard_alert_snapshot"
# A persisted alert snapshot is adopted after a restart only
# while it is fresh — at most two cadences old. Older than that
# it is history, not a live alert, and the board waits for the
# first post-boot poll instead.
_ALERT_SNAPSHOT_MAX_AGE_S = 2 * _ALERT_POLL_S

_alert_lock = threading.Lock()
# "weather" is the FIRST active weather alert (the sign's lead
# item, kept for every existing consumer); "weather_alerts" is
# the FULL list of active weather alerts in display order —
# the sign rotates through all of them back-to-back so none is
# missed (owner's order, Dec 20, 2026).
_alert_state = {"amber": None, "silver": None, "weather": None,
                "weather_alerts": [],
                "amber_count": 0, "silver_count": 0,
                "weather_count": 0, "last_poll": 0.0, "last_ok": 0.0,
                "last_errors": ""}
# Boot grace, shortened (Dec 16 hardening): the first poll comes
# _ALERT_FIRST_POLL_S after startup — long enough to stay clear
# of the boot burst, short enough that a restart's blind window
# is ~30 seconds, not a full cadence. The poll runs on its own
# thread, off the request path. The cadence gate is its own
# clock: _alert_state["last_poll"] is a display stamp that only
# a real, completed poll may set — a freshly booted process
# honestly shows "never" for Last check until its first poll
# lands, instead of dressing the boot time up as a check.
_alert_last_gate = time.time() - (_ALERT_POLL_S
                                  - _ALERT_FIRST_POLL_S)
_alert_poll_lock = threading.Lock()
_alert_polling = False
_alert_rehydrated = False
_ALERT_BOOTED_AT = time.time()
_test_cache = {"until": 0.0, "at": 0.0}
_district_cache = {"state": None, "at": 0.0}
# Last district-tier failure worth shouting about (a store
# write that did not land). In-process on purpose: the admin
# page shows it as a loud banner while it is fresh, so a
# failed activation or clear can never pass as a quiet
# success. A successful activation/clear clears it.
_district_error = {"msg": "", "at": 0.0}
# Guards the tap-sequence read-modify-write so two taps racing
# in parallel threads can't both read the same count.
_district_tapseq_lock = threading.Lock()


def _alert_fetch(url, timeout=12):
    req = urllib.request.Request(
        url, headers={"User-Agent": _ALERT_UA, "Accept": "*/*"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", "replace")


def _alert_fetch_retry(url, fetch):
    """Fetch with one immediate retry. A single transient blip
    (connection reset, a 503) must not fail a whole leg for a
    full 5-minute cadence — the second attempt lands seconds
    later, still inside the same poll."""
    try:
        return fetch(url)
    except Exception:
        if _ALERT_RETRY_PAUSE_S:
            time.sleep(_ALERT_RETRY_PAUSE_S)
        return fetch(url)


def _alert_parse_ts(value):
    """ISO-8601 string -> epoch seconds, or None."""
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def _alert_expired(alert, now):
    exp = (alert or {}).get("expires")
    return bool(exp and exp <= now)


# --- Weather (National Weather Service) ------------------------------------

def _alert_desc_section(description, name):
    """One named section of an NWS alert description, verbatim.
    NWS descriptions are sectioned ("* WHAT...", "* WHERE...",
    "* WHEN...", "* IMPACTS..."): a section runs from its
    header to the next section header. The sign folds the
    section's line breaks to single spaces; the words are the
    alert's own, untouched. "" when the description carries no
    such section."""
    if not description:
        return ""
    text = str(description).replace("\r\n", "\n")
    m = re.search(r"\*\s*" + name + r"\s*\.\.\.", text)
    if not m:
        return ""
    rest = text[m.end():]
    cut = re.search(r"\n\s*\*", rest)
    if cut:
        rest = rest[:cut.start()]
    return " ".join(rest.split())


def _alert_what_line(description):
    """The WHAT section of an NWS alert description, verbatim —
    the alert's own statement of the expected conditions (wind
    speeds and gusts, snowfall, rainfall...). "" when the
    description carries no WHAT section (Red Flag warnings,
    for example, use WINDS / RELATIVE HUMIDITY sections
    instead — no substitute is invented for them; the sign
    then carries the alert's areas alone)."""
    return _alert_desc_section(description, "WHAT")


def _alert_place_line(p):
    """The sign's place text for one alert, verbatim: the
    description's own WHERE line when the alert states one —
    the areas in the alert's plain words, short enough for a
    driver at highway speed to take in at a glance (owner's
    rule, Dec 20, 2026) — else the alert's areaDesc zone list,
    also verbatim. One or the other, never a blend, never a
    paraphrase."""
    where = _alert_desc_section(p.get("description"), "WHERE")
    if where:
        return where
    return " ".join((p.get("areaDesc") or "").split())


def _alerts_from_nws(payload):
    """Qualifying Colorado warnings from an api.weather.gov
    /alerts/active payload, best first (Extreme before Severe,
    then most recently sent). Headlines pass through verbatim,
    and each alert also carries its own details for the sign —
    its place (the description's WHERE line, else areaDesc)
    and its WHAT conditions — verbatim from the same record
    (see _alert_sign_text)."""
    out = []
    for feat in (payload or {}).get("features") or []:
        p = feat.get("properties") or {}
        if (p.get("status") or "").lower() != "actual":
            continue
        if p.get("severity") not in ("Severe", "Extreme"):
            continue
        event = p.get("event") or ""
        if not event.endswith("Warning"):
            continue
        headline = p.get("headline") or ""
        if not headline:
            continue
        out.append({
            "headline": headline,
            "areas": _alert_place_line(p),
            "what": _alert_what_line(p.get("description")),
            "url": p.get("@id") or feat.get("id") or "",
            "expires": _alert_parse_ts(p.get("expires")
                                       or p.get("ends")),
            "event": event,
            "severity": p.get("severity"),
            "sent": _alert_parse_ts(p.get("sent")) or 0.0})
    out.sort(key=lambda a: (0 if a["severity"] == "Extreme" else 1,
                            -a["sent"]))
    return out


# --- AMBER (FEMA IPAWS EAS feed -> CAP message) -----------------------------

_ATOM_NS = {"a": "http://www.w3.org/2005/Atom"}


def _ipaws_entries(xml_text):
    """Entries of the IPAWS EAS Atom feed: event code, state FIPS
    list, and the link to the full CAP message."""
    root = ET.fromstring(xml_text)
    entries = []
    for e in root.findall("a:entry", _ATOM_NS):
        link_el = e.find("a:link", _ATOM_NS)
        states = [c.get("term") for c in e.findall("a:category",
                                                   _ATOM_NS)
                  if c.get("label") == "statefips"]
        entries.append({
            "event": (e.findtext("a:title", default="",
                                 namespaces=_ATOM_NS) or "").strip(),
            "link": link_el.get("href") if link_el is not None else "",
            "states": states})
    return entries


def _cap_text(root, name):
    for el in root.iter():
        if el.tag.rsplit("}", 1)[-1] == name:
            return (el.text or "").strip()
    return ""


# The SAME event codes this layer will EVER turn into a
# person-alert, with the event name used when a CAP omits
# its own: CAE (child abduction — AMBER) and, since Dec 30,
# 2026, MEP (Missing and Endangered Persons — the FCC's
# Aug 2024 code, FCC-24-83, adopted expressly to cover
# Silver Alerts). Nothing else qualifies, ever: a generic
# code (LAE, LEW, ADR…) is not a missing-person alert no
# matter what its text mentions, and a false alert on this
# board is the one unforgivable failure.
_CAP_EVENT_DEFAULTS = {
    "CAE": "Child Abduction Emergency",
    "MEP": "Missing and Endangered Persons",
}


def _alert_from_cap(xml_text, code="CAE"):
    """One CAP message -> a person-alert dict for the SAME
    event `code` (CAE = AMBER, MEP = Silver), or None when
    the message is not a live alert of that kind (wrong
    status, a cancel, the code not among the message's
    SAME event codes, no Colorado geocode, or no headline
    to show verbatim). The discipline is identical for
    both codes — it is the AMBER discipline, unchanged:
    status Actual, msgType Alert/Update, a Colorado SAME
    geocode (008xxx), and the CAP's own headline,
    description, areas, expiry and identifier carried
    through untouched."""
    root = ET.fromstring(xml_text)
    if _cap_text(root, "status") != "Actual":
        return None
    if _cap_text(root, "msgType") not in ("Alert", "Update"):
        return None
    info = None
    for el in root.iter():
        if el.tag.rsplit("}", 1)[-1] == "info":
            info = el
            break
    if info is None:
        return None

    def info_text(name):
        for el in info.iter():
            if el.tag.rsplit("}", 1)[-1] == name:
                return (el.text or "").strip()
        return ""

    codes, geos = [], []
    for el in info.iter():
        tag = el.tag.rsplit("}", 1)[-1]
        if tag == "eventCode":
            vn = vv = ""
            for child in el:
                ctag = child.tag.rsplit("}", 1)[-1]
                if ctag == "valueName":
                    vn = (child.text or "").strip()
                elif ctag == "value":
                    vv = (child.text or "").strip()
            if vn == "SAME":
                codes.append(vv)
        elif tag == "geocode":
            vn = vv = ""
            for child in el:
                ctag = child.tag.rsplit("}", 1)[-1]
                if ctag == "valueName":
                    vn = (child.text or "").strip()
                elif ctag == "value":
                    vv = (child.text or "").strip()
            if vn == "SAME":
                geos.append(vv)
    if code not in codes:
        return None
    if not any(g.startswith("008") for g in geos):
        return None
    headline = info_text("headline")
    if not headline:
        return None
    return {"headline": headline,
            # The CAP description is where the alert's
            # life-safety details live — for AMBER the child's
            # description and age, the suspect, the vehicle
            # and its tag; for a Silver activation the missing
            # senior's description, condition and last-seen
            # facts. It rides with the alert so the sign can
            # roll through ALL of it, verbatim (see
            # _amber_sign_text / _silver_sign_text).
            "description": " ".join(
                info_text("description").split()),
            "areas": " ".join(info_text("areaDesc").split()),
            "url": "",
            "expires": _alert_parse_ts(info_text("expires")),
            "event": info_text("event")
            or _CAP_EVENT_DEFAULTS.get(code, ""),
            "severity": info_text("severity") or "",
            "sent": _alert_parse_ts(_cap_text(root, "sent")) or 0.0,
            "identifier": _cap_text(root, "identifier")}


def _ipaws_leg(entries, code, prior, now, fetch, label):
    """One IPAWS EAS leg — the AMBER discipline, shared
    verbatim by CAE and MEP (Dec 30, 2026): from the feed
    entries, take this code's Colorado activations, read
    their CAPs (at most three), and the first one that
    verifies as a live alert of this kind IS the leg's
    alert. Returns (alert, count, errors).

    The failure rules are the failproofing Randy ordered,
    identical for both codes:
    * A CAP that cannot be read at all gives NO verdict.
      If the feed still lists an activation for this code
      but at least one listed CAP was unreadable and none
      verified, NEVER display anything unverified — and
      never drop a verified alert over a network blip
      either: keep the last verified alert while its CAP
      link is still listed, and say so via the error line.
    * When every listed CAP gave a verdict and none is a
      live alert of this kind (expired, cancelled away,
      wrong state), the clear is AUTHORITATIVE: the leg
      empties, and the standing message comes back. A
      cancel works exactly this way — IPAWS drops the
      entry, the next poll clears the tier, no flash-loop:
      the sign only ever shows the current poll's verified
      state, replaced wholesale each cycle."""
    errors = []
    cands = [e for e in entries
             if e["event"] == code and "08" in e["states"]
             and e["link"]]
    found = None
    verdicts = 0
    for e in cands[:3]:
        try:
            cap = _alert_from_cap(
                _alert_fetch_retry(e["link"], fetch), code)
            verdicts += 1
        except Exception:
            # Unreadable (fetch failed twice, or the CAP
            # would not parse): NO verdict from this entry.
            cap = None
        if cap and not _alert_expired(cap, now):
            cap["url"] = e["link"]
            found = cap
            break
    if found is not None:
        return found, 1, errors
    if cands and verdicts < len(cands[:3]):
        errors.append(
            f"{label}: a listed CAP could not be fetched; "
            "keeping the last verified alert, retrying "
            "next check")
        if (prior and prior.get("url")
                in [e["link"] for e in cands]
                and not _alert_expired(prior, now)):
            return prior, 1, errors
        return None, 0, errors
    # The feed was read and every listed CAP gave a
    # verdict — none is a live alert of this kind.
    # Authoritative clear.
    return None, 0, errors


# --- Polling -----------------------------------------------------------------

def _alert_last_ok_persisted():
    """The durable record of the last full-success poll, kept in
    the settings store next to the billboard message itself. The
    in-memory stamp resets on every restart; without this, the
    admin page claims a full success has "never" happened after
    every deploy until the first post-boot poll lands."""
    try:
        return float(_bb_setting_get(_ALERT_LAST_OK_KEY) or 0.0)
    except (TypeError, ValueError):
        return 0.0


def _alert_last_poll_persisted():
    """The durable record of the last COMPLETED poll (clean or
    not — a poll that ran proves the watch is alive). Kept next
    to the last-ok stamp so poller staleness can be judged
    across restarts, not just inside one process."""
    try:
        return float(_bb_setting_get(_ALERT_LAST_POLL_KEY) or 0.0)
    except (TypeError, ValueError):
        return 0.0


def _alert_poller_stale(now=None):
    """(stale, minutes) — is the alert watch itself down? The
    watch is stale when no poll has completed in _ALERT_STALE_S
    (three missed cadences). Measured from the later of the
    last completed poll (memory or the durable record) and
    this process's boot: a just-booted process is "starting",
    not stale — its first poll lands ~30s in."""
    now = now or time.time()
    with _alert_lock:
        last = _alert_state.get("last_poll") or 0.0
    last = max(last, _alert_last_poll_persisted())
    ref = max(last, _ALERT_BOOTED_AT)
    return (now - ref) > _ALERT_STALE_S, int((now - ref) // 60)


def _alert_maybe_rehydrate():
    """Adopt the last persisted alert snapshot, once per
    process, before the first post-boot poll lands — so a
    restart in the middle of a live alert does not blank the
    board back to the owner's message while the first poll is
    still ~30s out. Only the alerts are adopted, never the
    stamps (Last check stays honestly "never" until a real
    poll completes), and only while the snapshot is fresh
    (<= _ALERT_SNAPSHOT_MAX_AGE_S old): older than that it is
    history, not a live alert. The first real poll then
    confirms or clears what was adopted. Best-effort: any
    failure leaves the in-memory state exactly as it was."""
    global _alert_rehydrated
    if _alert_rehydrated:
        return
    _alert_rehydrated = True
    try:
        with _alert_lock:
            if _alert_state.get("last_poll"):
                return
        raw = _bb_setting_get(_ALERT_SNAPSHOT_KEY)
        if not raw:
            return
        snap = json.loads(raw)
        if (time.time() - float(snap.get("at") or 0.0)
                > _ALERT_SNAPSHOT_MAX_AGE_S):
            return
        with _alert_lock:
            if _alert_state.get("last_poll"):
                return
            adopted = snap.get("weather_alerts")
            if not isinstance(adopted, list):
                # A snapshot from before the rotation build
                # carries only the single lead alert — adopt it
                # as a one-item rotation.
                adopted = ([snap.get("weather")]
                           if snap.get("weather") else [])
            _alert_state.update(
                amber=snap.get("amber"),
                silver=snap.get("silver"),
                weather=snap.get("weather"),
                weather_alerts=adopted,
                amber_count=snap.get("amber_count") or 0,
                silver_count=snap.get("silver_count") or 0,
                weather_count=snap.get("weather_count") or 0)
    except Exception:
        pass


def _alerts_poll(fetch=None):
    """One poll of both feeds -> refresh the cached alert state.
    The legs are isolated and best-effort: one feed failing
    never blocks the other's alerts, a failed leg keeps its
    last verified state (alert AND count), and every failure is
    noted for the admin page. Every fetch gets one retry inside
    the cycle. A completed poll — clean or not — stamps
    last_poll in memory AND in the durable store, and persists
    an alert snapshot, so the watch's liveness and its current
    alerts both survive a restart."""
    fetch = fetch or _alert_fetch
    now = time.time()
    errors = []
    with _alert_lock:
        prior = dict(_alert_state)
    weather = prior.get("weather")
    # The full rotation list rides with the lead alert through
    # every keep-last-verified path: a failed leg keeps BOTH.
    weather_alerts = prior.get("weather_alerts")
    if not isinstance(weather_alerts, list):
        weather_alerts = [weather] if weather else []
    weather_count = prior.get("weather_count") or 0
    amber = prior.get("amber")
    amber_count = prior.get("amber_count") or 0
    silver = prior.get("silver")
    silver_count = prior.get("silver_count") or 0
    try:
        payload = json.loads(_alert_fetch_retry(_NWS_ALERTS_URL,
                                                fetch))
        live = [a for a in _alerts_from_nws(payload)
                if not _alert_expired(a, now)]
        weather_count = len(live)
        weather_alerts = live
        weather = live[0] if live else None
    except Exception as exc:
        errors.append(f"weather: {exc}")
    try:
        entries = _ipaws_entries(
            _alert_fetch_retry(_IPAWS_FEED_URL, fetch))
    except Exception as exc:
        # The EAS feed itself could not be read: BOTH
        # person-alert legs keep their last verified state
        # (the amber/silver variables above stay untouched),
        # and the failure is noted once per leg so the admin
        # page shows each watch as troubled, not silent.
        errors.append(f"amber: {exc}")
        errors.append(f"silver: {exc}")
        entries = None
    if entries is not None:
        for code, label in (("CAE", "amber"), ("MEP", "silver")):
            prior_alert = amber if label == "amber" else silver
            try:
                got, count, leg_errors = _ipaws_leg(
                    entries, code, prior_alert, now, fetch,
                    label)
            except Exception as exc:
                errors.append(f"{label}: {exc}")
                continue
            errors.extend(leg_errors)
            if label == "amber":
                amber, amber_count = got, count
            else:
                silver, silver_count = got, count
    with _alert_lock:
        _alert_state.update(
            amber=amber, silver=silver, weather=weather,
            weather_alerts=weather_alerts,
            amber_count=amber_count,
            silver_count=silver_count,
            weather_count=weather_count, last_poll=now,
            last_errors="; ".join(errors))
        if not errors:
            _alert_state["last_ok"] = now
    # Durable stamps + snapshot (best-effort; a store failure
    # must never fail the poll itself).
    try:
        _bb_setting_set(_ALERT_LAST_POLL_KEY, repr(now))
    except Exception:
        pass
    if not errors:
        try:
            _bb_setting_set(_ALERT_LAST_OK_KEY, repr(now))
        except Exception:
            pass
    try:
        _bb_setting_set(_ALERT_SNAPSHOT_KEY, json.dumps({
            "amber": amber, "silver": silver,
            "weather": weather,
            "weather_alerts": weather_alerts,
            "amber_count": amber_count,
            "silver_count": silver_count,
            "weather_count": weather_count, "at": now}))
    except Exception:
        pass
    # Phone companion (Dec 27, 2026): the same warnings that
    # just refreshed the sign fan out to subscribed phones.
    # Best-effort by construction — a push failure must never
    # fail the poll that feeds the sign.
    try:
        _push_on_poll()
    except Exception:
        pass
    return dict(_alert_state)


def _alerts_maybe_poll():
    """Keeper step: start a background poll when one is due
    (~every 60 seconds). Never blocks the keeper tick."""
    global _alert_polling, _alert_last_gate
    now = time.time()
    if now - _alert_last_gate < _ALERT_POLL_S:
        return
    _alert_last_gate = now
    with _alert_poll_lock:
        if _alert_polling:
            return
        _alert_polling = True

    def _run():
        global _alert_polling
        try:
            _alerts_poll()
        except Exception:
            pass
        finally:
            with _alert_poll_lock:
                _alert_polling = False

    try:
        threading.Thread(target=_run, daemon=True,
                         name="aobe-alerts").start()
    except Exception:
        # A thread that never started must not wedge the
        # polling flag — that would stop every future poll,
        # silently, forever.
        with _alert_poll_lock:
            _alert_polling = False


# --- Test mode ---------------------------------------------------------------

def _alert_test_until(force=False):
    now = time.time()
    # 30s cache (Dec 17 speed fix a3; was 5s): test start/stop
    # update this cache in-process, so the longer TTL is safe.
    if not force and now - _test_cache["at"] < 30.0:
        return _test_cache["until"]
    until = 0.0
    try:
        until = float(_bb_setting_get(_TEST_UNTIL_KEY) or 0.0)
    except (TypeError, ValueError):
        until = 0.0
    _test_cache.update(until=until, at=now)
    return until


def _alert_test_active(now=None):
    return _alert_test_until() > (now or time.time())


def _alert_test_start():
    """Start the 20-minute public test — UNLESS a district
    emergency is active. The district tier outranks even the
    test: a TEST banner must never replace a live district
    order on the sign, so a start requested while the tier is
    active (the scheduled cron hits this same path) is SKIPPED
    and the skip is logged — stdout plus a settings row the
    admin page shows. Returns True when the test started.

    Every test-cycle run — started OR skipped — also runs the
    district tier's silent readiness self-check (layer 3): it
    proves the tier end-to-end without ever showing a lockdown
    publicly, and logs PASS/FAIL where the watch can see it."""
    try:
        _district_readiness_check()
    except Exception:
        pass
    if _district_active():
        stamp = datetime.now(DENVER).strftime(
            "%b %d, %Y · %I:%M %p %Z")
        try:
            _bb_setting_set(_TEST_SKIP_KEY, stamp)
        except Exception:
            pass
        print(f"[billboard] ALERT TEST SKIPPED {stamp} "
              f"— a district emergency is active", flush=True)
        return False
    until = time.time() + _ALERT_TEST_SECONDS
    _bb_setting_set(_TEST_UNTIL_KEY, repr(until))
    stamp = datetime.now(DENVER).strftime("%b %d, %Y · %I:%M %p %Z")
    _bb_setting_set(_TEST_LOG_KEY, stamp)
    _test_cache.update(until=until, at=time.time())
    print(f"[billboard] ALERT TEST started {stamp} "
          f"(auto-clears in {_ALERT_TEST_SECONDS // 60} min)",
          flush=True)
    # Phone companion: the public test exercises the push path
    # too — a test that never reaches the phones proves nothing
    # about the phones. (A start SKIPPED for a live district
    # emergency returns above and sends no test push either:
    # the real emergency already owns both layers.)
    try:
        _push_test_fanout()
    except Exception:
        pass
    return True


def _alert_test_stop():
    _bb_setting_set(_TEST_UNTIL_KEY, "0")
    _test_cache.update(until=0.0, at=time.time())
    print("[billboard] ALERT TEST cleared from admin", flush=True)


# --- Phone companion: web push (Dec 27, 2026 — Randy's order) ---------------
#
# The gap this closes (Randy, Dec 27, 2026): the sign only warns
# people who are LOOKING at the website. A company's field and
# remote employees — his picture case is a co-op's linemen, out
# on poles — never see it, and a warning they never see is not a
# warning. The companion pushes the SAME warnings that drive
# the sign to those employees' phones, so the man in the field
# gets the severe-weather warning in his pocket and can watch
# for the AMBER car like everyone else.
#
# Layer 2 of three (the fail-proof doctrine, Randy's words —
# "fail-proof, 3 layers deep"):
#   Layer 1 — the website sign itself (already live).
#   Layer 2 — THIS: web push to phones. Free to run: the Web
#     Push protocol (RFC 8030 + VAPID, RFC 8292) is served from
#     the customer's own website; the browser makers' push
#     services (Google, Mozilla, Apple) relay the messages for
#     $0 — no per-message fee, no third-party account, no
#     outside service in the path. VAPID keys are generated on
#     the server and never leave it.
#   Layer 3 — SMS text fallback (SPECCED, not built here): for
#     the phones web push cannot reach. Real per-text costs are
#     recorded in ~/workspace/alert-phone-companion-dec27.md.
# What NO layer can beat, said plainly: a phone that is off or
# dead, and a phone whose owner revoked notification permission
# in the phone's own settings. Alert does not try to override
# the phone itself — see the sound doctrine below.
#
# SOUND AND VIBRATION — the owner's standing rule (Dec 27,
# 2026): an alert notification arrives WITH SOUND AND
# VIBRATION, at the highest importance the platform allows,
# and there is NO off-switch inside AOBE Alert — no mute
# toggle, no quiet hours, no per-alert sound setting, not at
# enrollment and not on any settings page. A warning a man can
# silence from inside the product is a warning that will be
# silenced. The one boundary outside the product's control is
# the phone itself: the operating system's own controls (the
# phone silenced wholesale, Do Not Disturb / Focus, or
# notification permission revoked at OS level) belong to the
# phone's owner. Everything Alert controls: sound ON.
# Mechanics, honestly: web push has no custom-sound API on any
# platform — with silent=false the phone plays its own default
# notification sound; the vibrate pattern below is honored on
# Android and ignored by iPhones (Apple lets the phone's own
# settings decide haptics); requireInteraction keeps the
# notice on screen until it is tapped where the platform
# supports it (Android, desktop Chrome).
#
# WHAT PUSHES — and what never does:
#   * Official warnings (NWS weather + IPAWS AMBER) for this
#     install's area — the same records, the same verbatim
#     text, the same full details the sign rolls (the details
#     law governs the phone exactly as it governs the sign:
#     where, how bad, until when, from the alert's own text;
#     for AMBER, the full issued description — child, suspect,
#     vehicle, tag). The notification body carries as much of
#     it as the format holds; tapping opens the site, where
#     the sign rolls ALL of it.
#   * The customer's OWN emergency trigger (the district tier)
#     — the ONLY thing the two rings scope (owner's refinement,
#     Dec 27, 2026). Weather and AMBER attach at the CUSTOMER
#     level (the district, the company — one subscription, one
#     website, one warning area) and go to every phone, always.
#     The emergency fans out in rings: RING 1, the affected
#     school/facility — its sign fires and its enrolled phones
#     get the full emergency alert; RING 2, every other
#     enrolled phone of the customer — a notification that an
#     emergency is happening at Ring 1 (off-site staff included,
#     so people outside the building learn of it at once and
#     can get help / send help), while their buildings' signs
#     do NOT fire and their buildings do NOT go into panic.
#     The all-clear follows the same rings. A phone's ring is
#     its enrollment tag (see _push_units / _push_rings).
#   * The scheduled public test — the test exercises the push
#     path exactly as it exercises the sign.
#   * NEVER the owner's ordinary messages (outage notices and
#     the like stay on the sign — a calmer class, by design),
#     and never anything from another customer: subscriptions
#     are stored under THIS install's site key, the subscribe
#     endpoint stamps the key server-side (a client cannot
#     name another customer's list), and a fan-out only ever
#     reads this install's rows.
#
# This is a SUPPLEMENTAL safety layer — an extra avenue for
# safety, never a replacement for 911 or for a customer's own
# official emergency systems. That framing is the product's
# standing doctrine and it applies to the phones unchanged.
#
# Delivery discipline (server side): a fan-out is triggered
# only by a NEW alert (durable sent-keys, kept 48h, so a
# restart mid-alert never re-blasts every phone); each send
# gets one immediate retry, mirroring the feed fetches; a push
# service answer of 404/410 means the subscription is gone and
# its row is deleted, never retried forever; sends carry a
# one-hour TTL so a phone that is briefly out of coverage
# still gets the warning when it comes back, instead of the
# push service dropping it on the floor; and every fan-out
# stamps its outcome where the admin page can show it. A push
# failure NEVER fails the poll, the sign, the test, or a
# district firing — each hook is wrapped and best-effort.
#
# Enrollment: a plain button that lives with the sign — "Get
# weather & AMBER alerts on your phone" — one tap asks the
# phone's permission and subscribes it. No app install, no
# account, no password. iPhone reality, stated plainly in the
# spec and in the on-page help: Apple only allows web push
# inside a Home Screen web app (iOS 16.4+), so an iPhone user
# first adds the site to the Home Screen and opens it from
# that icon; the button then works the same. There is
# deliberately NO unsubscribe control in the product (the
# owner's no-off-switch rule); the /alert-push/unsubscribe
# endpoint exists only for the browser/OS to retire a
# subscription and for the 410 cleanup path — nothing in any
# page links to it.

_PUSH_SITE = os.environ.get("AOBE_ALERT_SITE", "aobestats")
_PUSH_VAPID_SUB = "mailto:aobeinc.27@gmail.com"
_PUSH_VAPID_PRIV_KEY = "push_vapid_private"
_PUSH_VAPID_PUB_KEY = "push_vapid_public"
_PUSH_SENT_KEY = "push_sent_keys"
_PUSH_LAST_KEY = "push_last_fanout"
_PUSH_UNITS_KEY = "push_units"
_PUSH_SENT_KEEP_S = 48 * 3600.0
_PUSH_TTL_S = 3600
# The vibration pattern every alert notification carries:
# buzz, pause, buzz, pause, long buzz. Honored on Android;
# iPhones decide haptics in the phone's own settings.
_PUSH_VIBRATE = [300, 100, 300, 100, 600]
_push_lock = threading.Lock()
_push_send_lock = threading.Lock()
_push_sender = None  # test hook: a fake transport, (sub, payload) -> outcome
_push_vapid_cache = {"pub": "", "obj": None, "at": 0.0}
_push_enabled_cache = {"ok": None, "at": 0.0}


def _push_enabled():
    """The companion is available when its two libraries are
    importable and the owner has not disabled it outright
    (AOBE_PUSH_DISABLE=1). Cached for five minutes so the
    answer rides every page render for free. Any failure
    answers False — a page must never pay for the companion
    with an error."""
    if os.environ.get("AOBE_PUSH_DISABLE"):
        return False
    now = time.time()
    if (_push_enabled_cache["ok"] is None
            or now - _push_enabled_cache["at"] > 300.0):
        try:
            import pywebpush  # noqa: F401
            import cryptography  # noqa: F401
            ok = True
        except Exception:
            ok = False
        _push_enabled_cache.update(ok=ok, at=now)
    return bool(_push_enabled_cache["ok"])


def _push_vapid():
    """(public_key_b64url, vapid_object) for this install.

    The keypair is generated ONCE, on first need, and persisted
    (as a PEM in the settings store) next to the billboard's
    own rows — the private key never leaves the server and is
    never rendered anywhere. The public key is the uncompressed
    P-256 point, base64url, exactly as PushManager.subscribe
    wants it. The send path takes the loaded py_vapid object:
    pywebpush's string form expects DER, not PEM (proven the
    hard way in staging, Dec 27, 2026 — a PEM string raises
    inside Vapid.from_string), so the object is what crosses.
    Returns ("", None) when generation or storage fails: the
    companion then quietly disables itself rather than
    half-working."""
    now = time.time()
    if (_push_vapid_cache["obj"] is not None
            and now - _push_vapid_cache["at"] < 300.0):
        return _push_vapid_cache["pub"], _push_vapid_cache["obj"]
    pub = _bb_setting_get(_PUSH_VAPID_PUB_KEY) or ""
    pem = _bb_setting_get(_PUSH_VAPID_PRIV_KEY) or ""
    try:
        import base64
        from py_vapid import Vapid
        from cryptography.hazmat.primitives import (
            serialization)
        if pub and pem:
            v = Vapid.from_pem(pem.encode("utf-8"))
        else:
            v = Vapid()
            v.generate_keys()
            pem = v.private_key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.TraditionalOpenSSL,
                serialization.NoEncryption()).decode("utf-8")
            pub = base64.urlsafe_b64encode(
                v.public_key.public_bytes(
                    serialization.Encoding.X962,
                    serialization.PublicFormat.UncompressedPoint)
            ).rstrip(b"=").decode("utf-8")
            _bb_setting_set(_PUSH_VAPID_PRIV_KEY, pem)
            _bb_setting_set(_PUSH_VAPID_PUB_KEY, pub)
    except Exception:
        return "", None
    _push_vapid_cache.update(pub=pub, obj=v, at=now)
    return pub, v


# --- Sub-units: schools / facilities (the panic rings) -----------------------
#
# The customer unit — the district, the company — is ONE
# subscription, ONE website, ONE warning area. Weather and
# AMBER warnings attach at THAT level and go to every enrolled
# phone, always, no exceptions (the owner's lock, Dec 27,
# 2026). Schools / facilities exist in this design ONLY as
# sub-units for the customer-triggered emergency, in two
# rings:
#
#   RING 1 — the affected school/facility: its sign fires and
#     its enrolled phones get the full emergency alert.
#   RING 2 — every other enrolled phone of the customer: a
#     NOTIFICATION that an emergency is happening at Ring 1
#     (so off-site staff know and can send help) — but their
#     buildings' signs do NOT fire and their buildings do NOT
#     go into panic. One school's emergency never sets off
#     another school's building.
#
# A phone's ring is its enrollment TAG: the unit (school /
# facility name) the employee picked at enrollment — or the
# unit of the page they enrolled from. The configured unit
# list comes from the AOBE_ALERT_UNITS env (comma-separated)
# or the push_units settings row (a JSON list), set at
# install time. No list configured = a single-building
# customer: every emergency is Ring 1 for everybody, exactly
# as the companion first shipped.
#
# PRICING LOCK (the owner, Dec 27, 2026): the units are
# fan-out tags ONLY — never billing units. One subscription
# per website covers the WHOLE organization: every school /
# facility, the phone companion, the two-ring fan-out, and
# district-wide weather/AMBER, all inside the existing price
# ($19.77/mo 12-month, $15.99/mo 24-month). No per-building
# billing, no per-seat anything, anywhere in this design:
# "This isn't about making money with this. It's about safety
# for children."

def _push_units():
    """The configured sub-unit names for this install
    (schools in a district, facilities in a company). Empty
    list = no sub-units: a single-building customer."""
    raw = os.environ.get("AOBE_ALERT_UNITS") or ""
    names = [p.strip() for p in raw.split(",") if p.strip()]
    if not names:
        try:
            data = json.loads(
                _bb_setting_get(_PUSH_UNITS_KEY) or "[]")
            if isinstance(data, list):
                names = [str(p).strip() for p in data
                         if str(p).strip()]
        except Exception:
            names = []
    out = []
    for n in names:
        if n not in out:
            out.append(n[:80])
    return out


# --- Subscription store ------------------------------------------------------
#
# One row per phone (endpoint = the push service's address for
# that phone's subscription). The site column is stamped
# server-side at subscribe time from _PUSH_SITE — the install's
# own key — so one customer's list can never be read or written
# by another customer's install, and a client cannot subscribe
# itself onto a list it does not belong to. The unit column is
# the phone's panic-ring tag (above): it is validated against
# the configured unit list at the subscribe route, and it
# scopes ONLY the emergency fan-out — weather and AMBER ignore
# it completely and reach every phone on the list.

def _push_subscribe(endpoint, p256dh, auth, ua="", unit=""):
    conn = _db()
    conn.execute(
        "INSERT INTO push_subscriptions "
        "(endpoint, site, p256dh, auth, ua, unit, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(endpoint) DO UPDATE SET "
        "site = excluded.site, p256dh = excluded.p256dh, "
        "auth = excluded.auth, ua = excluded.ua, "
        "unit = excluded.unit, "
        "created_at = excluded.created_at",
        (endpoint, _PUSH_SITE, p256dh, auth, ua,
         (unit or "")[:80], time.time()))
    conn.commit()
    conn.close()


def _push_unsubscribe(endpoint):
    try:
        conn = _db()
        conn.execute(
            "DELETE FROM push_subscriptions WHERE endpoint = ?",
            (endpoint,))
        conn.commit()
        conn.close()
    except Exception:
        pass


def _push_subscribers():
    try:
        conn = _db()
        rows = conn.execute(
            "SELECT endpoint, p256dh, auth, unit FROM "
            "push_subscriptions WHERE site = ?",
            (_PUSH_SITE,)).fetchall()
        conn.close()
        return [{"endpoint": r["endpoint"], "p256dh": r["p256dh"],
                 "auth": r["auth"], "unit": r["unit"] or ""}
                for r in rows]
    except Exception:
        return []


def _push_count():
    try:
        conn = _db()
        row = conn.execute(
            "SELECT COUNT(*) AS n FROM push_subscriptions "
            "WHERE site = ?", (_PUSH_SITE,)).fetchone()
        conn.close()
        return int(row["n"]) if row else 0
    except Exception:
        return 0


# --- Payloads ----------------------------------------------------------------
#
# Every string below is built from the alert record's own
# fields — the same verbatim material the sign rolls (see
# _alert_sign_text / _amber_sign_text). Nothing is invented,
# nothing paraphrased, nothing trimmed except by the phone's
# own display. The tap target is this site's home page, where
# the sign rolls the FULL text.

def _push_alert_key(kind, alert):
    if kind in ("amber", "silver"):
        ident = (alert.get("identifier") or alert.get("url")
                 or alert.get("headline") or "")
        return f"{kind}:" + str(ident)
    ident = (alert.get("url") or
             ((alert.get("headline") or "") + "|"
              + str(alert.get("sent") or "")))
    return "wx:" + str(ident)


def _push_payload_weather(alert):
    title = (alert.get("event") or "Weather Warning")
    if alert.get("areas"):
        title += " — " + alert["areas"]
    parts = []
    if alert.get("what"):
        parts.append(alert["what"])
    parts.append(alert["headline"])
    return {"title": title, "body": " — ".join(parts),
            "url": "/", "kind": "weather",
            "tag": "aobe-" + _push_alert_key("weather", alert)}


def _push_payload_amber(alert):
    title = "AMBER ALERT"
    if alert.get("areas"):
        title += " — " + alert["areas"]
    body = alert["headline"]
    if alert.get("description"):
        body += " — " + alert["description"]
    elif alert.get("areas"):
        body += " — " + alert["areas"]
    return {"title": title, "body": body, "url": "/",
            "kind": "amber",
            "tag": "aobe-" + _push_alert_key("amber", alert)}


def _push_payload_silver(alert):
    """The phone payload for a Silver Alert (Dec 30, 2026)
    — _push_payload_amber's shape and rule, word for word:
    the activation's own headline and full description,
    verbatim, titled as what it is."""
    title = "SILVER ALERT"
    if alert.get("areas"):
        title += " — " + alert["areas"]
    body = alert["headline"]
    if alert.get("description"):
        body += " — " + alert["description"]
    elif alert.get("areas"):
        body += " — " + alert["areas"]
    return {"title": title, "body": body, "url": "/",
            "kind": "silver",
            "tag": "aobe-" + _push_alert_key("silver", alert)}


def _push_payload_emergency(message, unit=""):
    """RING 1 — the affected school/facility: the full
    emergency alert, the same words the sign fires with."""
    where = (" at " + unit) if unit else ""
    return {
        "title": _DISTRICT_LEAD + where + " — " + message,
        "body": (message + " — This emergency notice is also on "
                 "the website sign" + where + ". AOBE Alert is "
                 "a supplemental safety layer: in an emergency, "
                 "call 911."),
        "url": "/", "kind": "emergency", "tag": "aobe-emergency"}


def _push_payload_emergency_notice(message, unit):
    """RING 2 — the rest of the district/company: a
    NOTIFICATION that an emergency is happening at the
    affected unit, so staff elsewhere (on-site at other
    buildings, or off-site entirely) know at once and can
    send help. It is explicit that the reader's own building
    is NOT in emergency — and their building's sign does not
    fire. Same loud channel (sound + vibration, no mute):
    the rings scope WHO gets which words, never the volume."""
    return {
        "title": "Emergency at " + unit + " — notification",
        "body": ("An emergency has been triggered at " + unit +
                 ". Their message: " + message + " — Your "
                 "building is NOT in emergency; this is a "
                 "notification for the rest of the organization "
                 "so everyone knows and can send help. AOBE "
                 "Alert is a supplemental safety layer: in an "
                 "emergency, call 911."),
        "url": "/", "kind": "emergency_notice",
        "tag": "aobe-emergency"}


def _push_payload_emergency_clear(unit=""):
    """RING 1 all-clear."""
    where = (" at " + unit) if unit else ""
    return {
        "title": "ALL CLEAR — the emergency is over" + where,
        "body": ("The emergency notice has been cleared by your "
                 "organization. The sign is back to normal."),
        "url": "/", "kind": "emergency_clear",
        "tag": "aobe-emergency"}


def _push_payload_emergency_clear_notice(unit):
    """RING 2 all-clear: closes the notification loop for the
    buildings that were only ever notified."""
    return {
        "title": "ALL CLEAR at " + unit,
        "body": ("The emergency at " + unit + " is over. Your "
                 "building was not in emergency; this closes "
                 "the notification."),
        "url": "/", "kind": "emergency_clear_notice",
        "tag": "aobe-emergency"}


def _push_payload_test():
    return {"title": "TEST — AOBE Alert", "body": _ALERT_TEST_TEXT,
            "url": "/", "kind": "test", "tag": "aobe-test"}


# --- Delivery ----------------------------------------------------------------

def _push_send_one(sub, payload):
    """The real transport: one encrypted Web Push POST via
    pywebpush (VAPID-signed, aes128gcm). Returns "ok", "gone"
    (the push service says this subscription no longer exists —
    404/410) or "fail". Never raises."""
    _pub, vapid_obj = _push_vapid()
    if vapid_obj is None:
        return "fail"
    try:
        from pywebpush import webpush, WebPushException
    except Exception:
        return "fail"
    try:
        webpush(
            subscription_info={
                "endpoint": sub["endpoint"],
                "keys": {"p256dh": sub["p256dh"],
                         "auth": sub["auth"]}},
            data=json.dumps(payload),
            vapid_private_key=vapid_obj,
            vapid_claims={"sub": _PUSH_VAPID_SUB},
            ttl=_PUSH_TTL_S, timeout=10)
        return "ok"
    except WebPushException as exc:
        resp = getattr(exc, "response", None)
        if getattr(resp, "status_code", None) in (404, 410):
            return "gone"
        return "fail"
    except Exception:
        return "fail"


def _push_deliver(sub, payload):
    """One subscription, one payload, with ONE immediate retry
    on a plain failure — the same one-retry doctrine the feed
    fetches live by. "gone" is never retried: the phone has
    already told us the subscription is over. A transport that
    RAISES is a failure like any other: the real transport
    never raises, and this guard keeps even a broken one from
    ever failing a poll, a test, or a district firing."""
    sender = _push_sender or _push_send_one
    try:
        outcome = sender(sub, payload)
    except Exception:
        outcome = "fail"
    if outcome == "fail":
        try:
            outcome = sender(sub, payload)
        except Exception:
            outcome = "fail"
    return outcome


def _push_sent_keys():
    try:
        raw = _bb_setting_get(_PUSH_SENT_KEY)
        data = json.loads(raw) if raw else {}
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _push_mark_sent(keys):
    if not keys:
        return
    try:
        sent = _push_sent_keys()
        now = time.time()
        for k in keys:
            sent[k] = now
        sent = {k: v for k, v in sent.items()
                if now - float(v or 0) < _PUSH_SENT_KEEP_S}
        _bb_setting_set(_PUSH_SENT_KEY, json.dumps(sent))
    except Exception:
        pass


def _push_fanout_now(payloads, mark_keys=(), groups=None):
    """Deliver payloads to subscribed phones of THIS install,
    synchronously, and stamp the outcome. Gone subscriptions
    are deleted on the spot. Returns a summary dict; never
    raises.

    Default (groups=None): every payload to every phone — the
    weather / AMBER / test path, which is customer-wide by the
    owner's lock. `groups` is the targeted form, a list of
    (payload, [subscriptions]) pairs: the emergency rings,
    where Ring 1 and Ring 2 get different words."""
    if groups is None:
        subs = _push_subscribers()
        groups = [(p, subs) for p in payloads]
    sent = gone = failed = 0
    phones = set()
    for payload, targets in groups:
        for sub in targets:
            phones.add(sub["endpoint"])
            outcome = _push_deliver(sub, payload)
            if outcome == "ok":
                sent += 1
            elif outcome == "gone":
                gone += 1
                _push_unsubscribe(sub["endpoint"])
            else:
                failed += 1
    stamp = datetime.now(DENVER).strftime("%b %d · %I:%M %p")
    summary = {"at": stamp, "phones": len(phones), "sent": sent,
               "gone": gone, "failed": failed,
               "kinds": [p.get("kind") or "" for p, _t in groups]}
    try:
        _bb_setting_set(_PUSH_LAST_KEY, json.dumps(summary))
    except Exception:
        pass
    _push_mark_sent(list(mark_keys))
    print(f"[push] fan-out {stamp}: {sent} sent, {gone} gone, "
          f"{failed} failed, {len(phones)} phones, "
          f"kinds={summary['kinds']}", flush=True)
    return summary


def _push_fanout(payloads, mark_keys=(), groups=None):
    """The production entry point: the sends run on their own
    daemon thread, so a slow push service can never stall the
    poll cycle, the test trigger, or a district firing that
    asked for the fan-out. One pass at a time — a second call
    while a pass is running is dropped (the running pass reads
    the same subscriber list, and alert-level dedupe keeps the
    next poll honest). Returns the thread, or None."""
    if not payloads and not groups:
        return None
    if not _push_send_lock.acquire(blocking=False):
        return None

    def _run():
        try:
            _push_fanout_now(payloads, mark_keys, groups)
        except Exception:
            pass
        finally:
            _push_send_lock.release()

    try:
        t = threading.Thread(target=_run, daemon=True,
                             name="aobe-push")
        t.start()
        return t
    except Exception:
        _push_send_lock.release()
        return None


# --- Fan-out drivers -----------------------------------------------------------

def _push_on_poll():
    """After each poll: push the alerts that are NEW — an
    alert key the durable sent-keys have never seen. A warning
    that simply stays active across polls pushes ONCE; a
    restart mid-alert does not re-blast (the keys are in the
    durable store); an alert that arrives while the server was
    down pushes when the next poll sees it — at-least-once,
    never zero-times.

    Weather, AMBER and Silver attach at the CUSTOMER level — the
    district, the company: one subscription, one website, one
    warning area. They go to EVERY enrolled phone on the list,
    every school, every facility, always. The panic rings
    NEVER scope them (the owner's lock, Dec 27, 2026): there
    is no per-school weather area and no per-school warning
    feed anywhere in this design."""
    with _alert_lock:
        snap = dict(_alert_state)
    sent = _push_sent_keys()
    payloads, keys = [], []
    amber = snap.get("amber")
    if amber:
        k = _push_alert_key("amber", amber)
        if k not in sent:
            payloads.append(_push_payload_amber(amber))
            keys.append(k)
    silver = snap.get("silver")
    if silver:
        k = _push_alert_key("silver", silver)
        if k not in sent:
            payloads.append(_push_payload_silver(silver))
            keys.append(k)
    for alert in snap.get("weather_alerts") or []:
        k = _push_alert_key("weather", alert)
        if k not in sent:
            payloads.append(_push_payload_weather(alert))
            keys.append(k)
    if payloads:
        _push_fanout(payloads, keys)


def _push_test_fanout():
    """The public test reaches the phones too — called from
    _alert_test_start's success path only, so a test skipped
    for a live district emergency sends no test push."""
    _push_fanout([_push_payload_test()])


def _push_rings(unit):
    """Split this install's phones into the two emergency
    rings for a trigger at `unit`. Returns (ring1, ring2):
    ring1 = phones tagged with the affected unit; ring2 =
    every other phone on the list. Scoping falls back to
    ring1-for-everybody when there is nothing to scope by —
    no unit named on the trigger, or no phone on the list
    carries any unit tag (a single-building customer, or an
    install whose units were never configured): an emergency
    must never reach NOBODY because a tag was missing."""
    subs = _push_subscribers()
    unit = (unit or "").strip()
    if not unit or not any(s["unit"] for s in subs):
        return subs, []
    ring1 = [s for s in subs if s["unit"] == unit]
    ring2 = [s for s in subs if s["unit"] != unit]
    return ring1, ring2


def _push_emergency_fanout(message, unit=""):
    """The customer's own emergency trigger — the ONLY thing
    the rings scope. Ring 1 (the affected school/facility)
    gets the full emergency alert; Ring 2 (the rest of the
    district/company, including staff who are off-site) gets
    the notification that an emergency is happening at Ring
    1 — their buildings' signs do not fire and their
    buildings do not go into panic. Same loud channel for
    both rings: sound and vibration, no mute."""
    ring1, ring2 = _push_rings(unit)
    groups = [(_push_payload_emergency(message, unit), ring1)]
    if ring2:
        groups.append(
            (_push_payload_emergency_notice(message, unit),
             ring2))
    payloads = [p for p, _t in groups]
    _push_fanout(payloads, groups=groups)


def _push_emergency_clear_fanout(unit=""):
    """The all-clear follows the same rings the emergency
    took: Ring 1 hears the emergency is over; Ring 2 hears
    the notification is closed."""
    ring1, ring2 = _push_rings(unit)
    groups = [(_push_payload_emergency_clear(unit), ring1)]
    if ring2:
        groups.append(
            (_push_payload_emergency_clear_notice(unit), ring2))
    payloads = [p for p, _t in groups]
    _push_fanout(payloads, groups=groups)


def _push_admin_state():
    last = {}
    try:
        raw = _bb_setting_get(_PUSH_LAST_KEY)
        last = json.loads(raw) if raw else {}
        if not isinstance(last, dict):
            last = {}
    except Exception:
        last = {}
    unit_counts = {}
    for s in _push_subscribers():
        k = s["unit"] or "(no school/facility picked)"
        unit_counts[k] = unit_counts.get(k, 0) + 1
    return {"enabled": _push_enabled(), "site": _PUSH_SITE,
            "count": _push_count(), "last": last,
            "units": _push_units(), "unit_counts": unit_counts}


# --- Service worker ------------------------------------------------------------
#
# Served from this install's own origin at /alert-push/sw.js
# with Service-Worker-Allowed: / so its scope is the whole
# site. (A service worker can only ever control its own
# origin — that is a browser rule, and it is also the
# per-customer separation working as designed: each customer's
# install serves its own worker to its own people.)
#
# THE SOUND CONTRACT lives here: silent is FALSE, always; the
# vibration pattern always rides; requireInteraction keeps the
# notice up until it is tapped where supported. There is no
# setting anywhere in this file — or anywhere in the product —
# that turns any of that off.

_PUSH_SW_JS = """// AOBE Alert phone companion — service worker.
// Every push shows a notification, with sound and vibration.
// There is no silent mode and no mute: these are life-safety
// warnings. (Only the phone's own system settings can silence
// a phone, and those belong to the phone's owner.)
self.addEventListener('install', function(e) {
  self.skipWaiting();
});
self.addEventListener('activate', function(e) {
  e.waitUntil(self.clients.claim());
});
self.addEventListener('push', function(e) {
  var d = {};
  try { d = e.data ? e.data.json() : {}; } catch (err) { d = {}; }
  var title = d.title || 'AOBE Alert';
  var opts = {
    body: d.body || '',
    icon: '/aobe-alert-logo.webp',
    badge: '/aobe-alert-logo.webp',
    tag: d.tag || 'aobe-alert',
    renotify: true,
    silent: false,
    vibrate: [300, 100, 300, 100, 600],
    requireInteraction: true,
    data: { url: d.url || '/' }
  };
  e.waitUntil(self.registration.showNotification(title, opts));
});
self.addEventListener('notificationclick', function(e) {
  e.notification.close();
  var url = (e.notification.data && e.notification.data.url) || '/';
  e.waitUntil(
    self.clients.matchAll({ type: 'window', includeUncontrolled: true })
      .then(function(list) {
        for (var i = 0; i < list.length; i++) {
          if ('focus' in list[i]) {
            list[i].navigate(url);
            return list[i].focus();
          }
        }
        return self.clients.openWindow(url);
      })
  );
});
// If the browser rotates this phone's subscription, re-enroll
// the new one so the alerts keep coming — nobody should fall
// off the list in silence.
self.addEventListener('pushsubscriptionchange', function(e) {
  e.waitUntil(
    self.registration.pushManager.subscribe({
      userVisibleOnly: true,
      applicationServerKey: e.oldSubscription
        ? e.oldSubscription.options.applicationServerKey : null
    }).then(function(sub) {
      return fetch('/alert-push/subscribe', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(sub.toJSON())
      });
    }).catch(function() {})
  );
});
"""


# --- Routes --------------------------------------------------------------------

@app.route("/alert-push/vapid-key")
def alert_push_vapid_key():
    """The VAPID public key, so a phone can subscribe. Public
    information (it is half of a keypair whose private half
    never leaves the server); CORS open, like /billboard.json."""
    if not _push_enabled():
        abort(404)
    pub, vapid_obj = _push_vapid()
    if not pub or vapid_obj is None:
        abort(503)
    resp = make_response(jsonify({"publicKey": pub}))
    resp.headers["Access-Control-Allow-Origin"] = "*"
    return resp


@app.route("/alert-push/sw.js")
def alert_push_sw():
    if not _push_enabled():
        abort(404)
    resp = make_response(_PUSH_SW_JS)
    resp.headers["Content-Type"] = "application/javascript; charset=utf-8"
    resp.headers["Service-Worker-Allowed"] = "/"
    resp.headers["Cache-Control"] = "no-cache"
    return resp


@app.route("/alert-push/subscribe", methods=["POST"])
def alert_push_subscribe():
    """Enroll one phone. The site key is stamped HERE, from
    the install itself — the request body is never trusted to
    name a list. Same-origin by design (no CORS): enrollment
    happens on the customer's own site, where their sign
    install serves this route, so their people land on their
    list and nobody else's."""
    if not _push_enabled():
        abort(404)
    data = request.get_json(silent=True) or {}
    endpoint = str(data.get("endpoint") or "")
    keys = data.get("keys") or {}
    p256dh = str(keys.get("p256dh") or "")
    auth = str(keys.get("auth") or "")
    if (not endpoint.startswith("https://") or len(endpoint) > 1024
            or not p256dh or len(p256dh) > 256
            or not auth or len(auth) > 128):
        return jsonify({"ok": False,
                        "error": "bad subscription"}), 400
    # The panic-ring tag: when this customer has schools /
    # facilities configured, the enrolling employee must pick
    # theirs — the pick is validated against the configured
    # list, never trusted free-form. With no units configured
    # (a single-building customer) there is nothing to pick
    # and the tag stays empty. The tag scopes ONLY the
    # emergency fan-out; weather and AMBER ignore it.
    units = _push_units()
    unit = str(data.get("unit") or "").strip()[:80]
    if units and unit not in units:
        return jsonify({"ok": False,
                        "error": "pick your school or facility"}), 400
    if not units:
        unit = ""
    try:
        _push_subscribe(endpoint, p256dh, auth,
                        (request.headers.get("User-Agent")
                         or "")[:200], unit)
    except Exception:
        return jsonify({"ok": False,
                        "error": "could not save"}), 500
    return jsonify({"ok": True})


@app.route("/alert-push/unsubscribe", methods=["POST"])
def alert_push_unsubscribe():
    """Retire one subscription. This endpoint exists for the
    browser/OS (a subscription the phone itself has dropped)
    and for the 410 cleanup — it is NOT a user-facing
    off-switch: no page, button, or settings screen anywhere
    in AOBE Alert links here, by the owner's standing rule
    that Alert carries no mute."""
    data = request.get_json(silent=True) or {}
    endpoint = str(data.get("endpoint") or "")
    if endpoint:
        _push_unsubscribe(endpoint)
    return jsonify({"ok": True})


# --- District emergency tier -------------------------------------------------
#
# The district's own emergency message (locked spec amendment,
# Dec 18, 2026). An authorized official activates it from
# /admin/billboard; while active it is the ONLY thing the sign
# shows — above the test, above AMBER, above weather — in the
# same emergency face, until it is cleared from the same page,
# when whatever is current underneath (a live alert, or the
# owner's message) comes back on its own. The AMBER/weather
# pipeline underneath is untouched: polls keep fetching,
# validating and tracking exactly as before.
#
# FAIL-SAFE, by construction: every read of the tier goes
# through _district_state(), which NEVER raises and treats any
# missing, malformed or half-written record as INACTIVE. A
# corrupt district record degrades the sign to exactly today's
# behavior — never a 500, never a blank board. The tier is
# display-only: no outbound calls, no integrations, nothing
# outside the sign's own state row.
#
# ARMING (owner's correction, Dec 18, 2026): activation is
# deliberately NOT one tap. Firing takes three counted taps
# with a short pause between them, counted server-side (see
# _district_tap below) — one accidental touch can never set
# off a lockdown, and no crafted request can skip the count.
# Clear is the opposite on purpose: admin-only, ONE push.
# Slow to fire, fast to stand down.

def _district_state(force=False):
    """{"active": bool, "message": str, "set_at": float, ...} —
    the district tier's record. Inactive unless the stored
    record parses cleanly AND says active AND carries a
    non-empty message. Reads ride a short in-process cache like
    the test deadline's; activate/clear refresh it on the
    spot."""
    now = time.time()
    if (not force and _district_cache["state"] is not None
            and now - _district_cache["at"] < 30.0):
        return _district_cache["state"]
    state = {"active": False, "message": "", "set_at": 0.0,
             "via": "", "code_label": ""}
    try:
        raw = _bb_setting_get(_DISTRICT_KEY)
        if raw:
            rec = json.loads(raw)
            if isinstance(rec, dict) and rec.get("active") is True:
                message = rec.get("message")
                if isinstance(message, str) and message.strip():
                    state = {"active": True,
                             "message": message,
                             "set_at": float(rec.get("set_at")
                                             or 0.0),
                             "via": rec.get("via") or "",
                             "code_label":
                                 rec.get("code_label") or ""}
    except Exception:
        state = {"active": False, "message": "", "set_at": 0.0,
                 "via": "", "code_label": ""}
    _district_cache.update(state=state, at=now)
    return state


def _district_active(now=None):
    try:
        return bool(_district_state().get("active"))
    except Exception:
        return False


def _district_wording():
    """The text a completed tap sequence fires: the district's pre-set wording
    if one is stored, otherwise the pre-written statement,
    exactly as shipped. Read fresh from the store — wording is
    set in advance, in calm times, never typed in the moment."""
    try:
        wording = (_bb_setting_get(_DISTRICT_WORDING_KEY)
                   or "").strip()[:300]
    except Exception:
        wording = ""
    return wording or _DISTRICT_STATEMENT


def _district_wording_set(wording):
    wording = (wording or "").strip()[:300]
    if not wording:
        return False
    _bb_setting_set(_DISTRICT_WORDING_KEY, wording)
    return True


def _district_log(event, via, code_id="", code_label=""):
    """Append one entry to the district tier's log (newest
    last, capped). Every activation — admin button or code —
    and every clear lands here with its Denver stamp. Best-
    effort: a log failure never blocks the action itself."""
    try:
        entries = _district_log_entries()
        entries.append({
            "event": event, "via": via, "code_id": code_id,
            "code_label": code_label, "at": time.time(),
            "stamp": datetime.now(DENVER).strftime(
                "%b %d, %Y · %I:%M %p %Z")})
        _bb_setting_set(_DISTRICT_LOG_KEY,
                        json.dumps(entries[-_DISTRICT_LOG_CAP:]))
    except Exception:
        pass


def _district_log_entries():
    """The parsed log, oldest first. Corrupt or missing = an
    empty log, never an error."""
    try:
        raw = _bb_setting_get(_DISTRICT_LOG_KEY)
        entries = json.loads(raw) if raw else []
        return entries if isinstance(entries, list) else []
    except Exception:
        return []


def _district_activate(message, via="admin", code_id="",
                       code_label="", unit=""):
    """Turn the tier on with the given words, verbatim (trimmed
    at the edges, capped like the owner's message), and log who
    fired it. An empty message activates NOTHING — False.

    `unit` names the ONE school/facility this emergency is at
    (the two-ring scoping, Dec 27, 2026): it is recorded with
    the firing so the phone fan-out can ring correctly and the
    all-clear can follow the same rings, and /billboard.json
    publishes it so a school's own page can show the emergency
    while the district's other pages stay calm. Empty = the
    trigger named no single unit (a district-wide firing, or
    a single-building customer): every phone is Ring 1."""
    message = (message or "").strip()[:300]
    if not message:
        return False
    unit = (unit or "").strip()[:80]
    if unit and _push_units() and unit not in _push_units():
        unit = ""
    rec = {"active": True, "message": message,
           "set_at": time.time(), "via": via,
           "code_label": code_label, "unit": unit}
    try:
        _bb_setting_set(_DISTRICT_KEY, json.dumps(rec))
    except Exception:
        # FIRING fail-proof (layer 2): a write that did not
        # land is a FAILED firing — say so loudly, touch
        # nothing, and let the caller report failure. Never a
        # silent fake success on a life-safety control.
        _district_error.update(
            msg="ACTIVATION FAILED — the emergency did NOT "
                "fire. The store could not be written, so "
                "nothing was activated. Try again; if it "
                "repeats, the server needs a look NOW.",
            at=time.time())
        print("[billboard] DISTRICT ACTIVATION FAILED — store "
              "write error; NOTHING was activated", flush=True)
        return False
    _district_cache.update(state=dict(rec), at=time.time())
    _district_error.update(msg="", at=0.0)
    _district_log("activate", via, code_id, code_label)
    stamp = datetime.now(DENVER).strftime("%b %d, %Y · %I:%M %p %Z")
    who = f"code {code_label or code_id}" if via == "code" \
        else "admin"
    print(f"[billboard] DISTRICT EMERGENCY ACTIVATED {stamp} "
          f"by {who} — {message!r}", flush=True)
    # Phone companion (Dec 27, 2026): the emergency fans out
    # in two rings — Ring 1 (the affected unit's phones) gets
    # the full alert, Ring 2 (every other enrolled phone,
    # including staff who are off-site and cannot see any
    # sign) gets the notification. Loud, sound and vibration,
    # no mute. Best-effort: the firing itself already landed
    # in the store above; a push failure can never un-fire it
    # or fail it.
    try:
        _push_emergency_fanout(message, unit)
    except Exception:
        pass
    return True


def _district_clear():
    """Clear the tier. ADMIN ONLY — this is called from the
    /admin/billboard controls and nowhere else; activation
    codes can never reach it. Logged as an admin clear."""
    # The all-clear follows the rings the firing took: read
    # the firing's unit BEFORE the record is replaced.
    try:
        _fired_unit = _district_state().get("unit") or ""
    except Exception:
        _fired_unit = ""
    rec = {"active": False, "message": "", "set_at": 0.0,
           "via": "", "code_label": "", "unit": ""}
    try:
        _bb_setting_set(_DISTRICT_KEY, json.dumps(rec))
    except Exception:
        # Same firing rule as activation: a clear that did not
        # land did not happen — the tier is still in whatever
        # state the store holds, and the admin page must shout
        # instead of pretending the sign was restored.
        _district_error.update(
            msg="CLEAR FAILED — the store could not be "
                "written, so the district emergency may STILL "
                "BE ACTIVE. Try again; if it repeats, the "
                "server needs a look NOW.",
            at=time.time())
        print("[billboard] DISTRICT CLEAR FAILED — store "
              "write error", flush=True)
        return False
    _district_cache.update(state=dict(rec), at=time.time())
    _district_error.update(msg="", at=0.0)
    _district_log("clear", "admin")
    # Phone companion: the all-clear fans out on the same loud
    # channel, along the same rings — off-site staff who got
    # the emergency must hear that it is over from the same
    # place that told them.
    try:
        _push_emergency_clear_fanout(_fired_unit)
    except Exception:
        pass
    return True
    stamp = datetime.now(DENVER).strftime("%b %d, %Y · %I:%M %p %Z")
    print(f"[billboard] DISTRICT EMERGENCY CLEARED {stamp} "
          f"by admin", flush=True)


# --- Deliberate-tap arming ---------------------------------------------------
#
# The count behind the big button, on the admin page and on
# every activation-code page alike. State is one JSON row in
# the settings store: {source: {"step": n, "last": epoch}},
# where source is "admin" or "code:<code id>". Every tap is a
# POST; _district_tap() decides whether it counts:
#   * no live sequence, or the last counted tap is older than
#     _TAP_STEP_EXPIRY_S -> this tap is step 1 (a hanging
#     count has silently reset);
#   * less than _TAP_MIN_GAP_S since the last counted tap ->
#     a stumble/double-click: NOT counted, and the sequence is
#     left exactly as it was (the pause clock keeps running
#     from the last COUNTED tap);
#   * otherwise -> the count advances; reaching
#     _TAP_TAPS_NEEDED consumes the sequence and returns 3,
#     which is the caller's signal to fire.
# Partial sequences are not activations and are never written
# to the district log. If the store cannot be read or written,
# taps count for nothing and nothing fires — uncertainty never
# fires a life-safety order.

def _district_tapseq_all():
    """Every stored tap sequence, {source: {"step", "last"}}.
    Corrupt or missing = no sequences, never an error."""
    try:
        raw = _bb_setting_get(_DISTRICT_TAPSEQ_KEY)
        seqs = json.loads(raw) if raw else {}
        return seqs if isinstance(seqs, dict) else {}
    except Exception:
        return {}


def _district_tap(source, now=None):
    """Register ONE tap from `source` and return how many
    taps now count toward firing (0-3). 3 means FIRE — the
    sequence is consumed, so the next tap starts over at 1."""
    now = time.time() if now is None else now
    try:
        with _district_tapseq_lock:
            seqs = _district_tapseq_all()
            rec = seqs.get(source)
            step = 0
            last = 0.0
            if isinstance(rec, dict):
                try:
                    step = int(rec.get("step") or 0)
                    last = float(rec.get("last") or 0.0)
                except Exception:
                    step, last = 0, 0.0
            if step > 0:
                gap = now - last
                if gap > _TAP_STEP_EXPIRY_S:
                    step = 0  # abandoned: silently reset
                elif gap < _TAP_MIN_GAP_S:
                    # Too fast to be deliberate: doesn't
                    # count, doesn't reset.
                    return step
            step += 1
            if step >= _TAP_TAPS_NEEDED:
                seqs.pop(source, None)
                _bb_setting_set(_DISTRICT_TAPSEQ_KEY,
                                json.dumps(seqs))
                return _TAP_TAPS_NEEDED
            seqs[source] = {"step": step, "last": now}
            # Prune other sources' dead sequences while here,
            # so the row stays small.
            fresh = {}
            for src, r in seqs.items():
                if src == source:
                    fresh[src] = r
                elif isinstance(r, dict):
                    try:
                        if now - float(r.get("last") or 0.0) \
                                <= _TAP_STEP_EXPIRY_S:
                            fresh[src] = r
                    except Exception:
                        pass
            _bb_setting_set(_DISTRICT_TAPSEQ_KEY,
                            json.dumps(fresh))
            return step
    except Exception:
        return 0


def _district_tap_steps(source, now=None):
    """How many taps currently count for `source` (0 when
    there is no live sequence, or it has expired). Read-only —
    the button pages render their progress from this."""
    now = time.time() if now is None else now
    try:
        rec = _district_tapseq_all().get(source)
        if not isinstance(rec, dict):
            return 0
        step = int(rec.get("step") or 0)
        last = float(rec.get("last") or 0.0)
        if step <= 0 or now - last > _TAP_STEP_EXPIRY_S:
            return 0
        return min(step, _TAP_TAPS_NEEDED - 1)
    except Exception:
        return 0


# --- Readiness self-check (layer 3: proof it still works) -------------------
#
# A silent end-to-end proof of the tier, run as part of the
# weekly public-test cycle (see _alert_test_start) — including
# on the weeks the test itself SKIPS because a district
# emergency is active: the check is separate and silent either
# way. It verifies, WITHOUT ever putting a lockdown on the
# public sign:
#   1. the store round-trips (write + read-back + clear on a
#      scratch key the sign never reads);
#   2. the live district record parses — corruption is a FAIL
#      here even though the display layer degrades safely
#      past it (layer 1 hides the breakage; this layer is how
#      anyone FINDS OUT about it);
#   3. the codes table parses;
#   4. the renderer returns the emergency face for a
#      synthetic state pushed through the real display path
#      via the in-process cache only — the store and the live
#      sign are never touched by the probe.
# The verdict is printed to the server log AND stored under
# _DISTRICT_READINESS_KEY, and the admin page shows it. It
# NEVER raises and never changes what the sign shows.

def _district_readiness_check():
    problems = []
    try:
        nonce = secrets.token_hex(6)
        try:
            _bb_setting_set(_DISTRICT_SCRATCH_KEY, nonce)
            if _bb_setting_get(_DISTRICT_SCRATCH_KEY) != nonce:
                problems.append("scratch round-trip mismatch")
            _bb_setting_set(_DISTRICT_SCRATCH_KEY, "")
        except Exception as exc:
            problems.append(f"store round-trip failed: {exc}")
        raw = _bb_setting_get(_DISTRICT_KEY)
        if raw:
            try:
                if not isinstance(json.loads(raw), dict):
                    problems.append(
                        "district state is not a record")
            except Exception:
                problems.append(
                    "district state is CORRUPT (unparseable)")
        raw_codes = _bb_setting_get(_DISTRICT_CODES_KEY)
        if raw_codes:
            try:
                if not isinstance(json.loads(raw_codes), list):
                    problems.append("codes table is not a list")
            except Exception:
                problems.append(
                    "codes table is CORRUPT (unparseable)")
        saved = dict(_district_cache)
        try:
            probe = "READINESS PROBE \u2014 NOT A REAL EMERGENCY"
            _district_cache.update(state={
                "active": True, "message": probe,
                "set_at": time.time(), "via": "readiness",
                "code_label": ""}, at=time.time())
            text, kind, _lead, _url = _billboard_current()
            if (kind, text) != ("district", probe):
                problems.append(
                    "renderer did not return the emergency "
                    "face for a synthetic state")
        finally:
            _district_cache.update(saved)
    except Exception as exc:
        problems.append(f"readiness check itself failed: {exc}")
    ok = not problems
    stamp = datetime.now(DENVER).strftime("%b %d, %Y · %I:%M %p %Z")
    detail = "; ".join(problems) if problems else (
        "store round-trip, state parse, codes parse, "
        "renderer \u2014 all OK")
    try:
        _bb_setting_set(_DISTRICT_READINESS_KEY, json.dumps({
            "result": "PASS" if ok else "FAIL",
            "stamp": stamp, "detail": detail}))
    except Exception:
        pass
    print(f"[billboard] DISTRICT READINESS "
          f"{'PASS' if ok else 'FAIL'} {stamp} \u2014 {detail}",
          flush=True)
    return ok


def _district_readiness_label():
    """The last readiness verdict, for the admin page — or ""
    when no check has ever been recorded."""
    try:
        raw = _bb_setting_get(_DISTRICT_READINESS_KEY)
        rec = json.loads(raw) if raw else {}
        if isinstance(rec, dict) and rec.get("result"):
            return (f"{rec['result']} \u2014 "
                    f"{rec.get('stamp') or ''} \u2014 "
                    f"{rec.get('detail') or ''}")
    except Exception:
        pass
    return ""


# --- Activation codes --------------------------------------------------------
#
# Distributed access (owner's word, Dec 18, 2026): the district
# decides who can push the button — front office, teachers,
# coaches, whoever sees it first. The admin generates a code
# per person/place; each code is one unique link. Opening the
# link shows ONE big button carrying the statement; tapping
# it three times, with a deliberate pause between taps (each
# tap a POST — a link preview or mail scanner fetching the
# page can never fire it, and one tap alone never fires it),
# activates the tier with the current
# wording and logs which code fired and when. Codes activate
# ONLY: there is no clear path on a code, by design. Each code
# is individually revocable from the admin page; a revoked or
# unknown code does nothing at all.

def _district_codes():
    """The stored code records, oldest first. Corrupt or
    missing = no codes, never an error."""
    try:
        raw = _bb_setting_get(_DISTRICT_CODES_KEY)
        codes = json.loads(raw) if raw else []
        if not isinstance(codes, list):
            return []
        return [c for c in codes if isinstance(c, dict)
                and c.get("code")]
    except Exception:
        return []


def _district_code_new(label):
    """Mint one activation code. The secret is generated here
    and never chosen by a human; the label is the district's
    own name for who/where it goes ('Front office',
    'Mrs. Lee — Room 12')."""
    label = (label or "").strip()[:80] or "Unlabeled"
    rec = {"id": secrets.token_hex(4),
           "code": secrets.token_urlsafe(18),
           "label": label, "created_at": time.time(),
           "revoked": False}
    codes = _district_codes()
    codes.append(rec)
    _bb_setting_set(_DISTRICT_CODES_KEY, json.dumps(codes))
    return rec


def _district_code_revoke(code_id):
    codes = _district_codes()
    hit = False
    for rec in codes:
        if rec.get("id") == code_id and not rec.get("revoked"):
            rec["revoked"] = True
            hit = True
    if hit:
        _bb_setting_set(_DISTRICT_CODES_KEY, json.dumps(codes))
    return hit


def _district_code_lookup(code):
    """The live record for a presented code, or None — unknown
    and revoked codes are equally dead. Compared in constant
    time; the code IS the credential."""
    if not code:
        return None
    for rec in _district_codes():
        if rec.get("revoked"):
            continue
        if secrets.compare_digest(str(rec.get("code") or ""),
                                   str(code)):
            return rec
    return None


_DISTRICT_CODE_PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>District Emergency — AOBE Alert</title>
<style>
body { margin:0; font-family: "Segoe UI", Roboto, Arial, sans-serif;
  background:#fffdf7; color:#16283f; text-align:center;
  padding: 28px 16px; }
h1 { font-size: 24px; margin: 6px 0 4px; }
p { font-size: 17px; line-height: 1.45; }
.big { display:block; width:100%; max-width:560px; margin: 26px auto;
  background:#b00020; color:#ffffff; border:0; border-radius:14px;
  font-size: clamp(26px, 7vw, 40px); font-weight: 900;
  letter-spacing:.02em; padding: 34px 18px; cursor:pointer; }
.live { background:#b00020; color:#ffffff; font-weight:900;
  font-size:22px; border-radius:12px; padding:16px;
  max-width:560px; margin: 18px auto; }
</style></head>
<body>
<h1>District Emergency</h1>
{% if fired %}
<div class="live">&#9888; {{ wording }}<br>
<span style="font-size:17px;">The sign is now showing this on
every screen.</span></div>
<p>To stand it down, the district office clears it from the
district controls. This link cannot clear it.</p>
{% else %}
{% if already %}
<p><b>The emergency sign is already active.</b> Three more
deliberate taps keep it up.</p>
{% endif %}
<p>Three deliberate taps put this exact message on the sign
on every screen in the district:</p>
<form method="post" action="">
  <button class="big" type="submit">{% if steps == 1 %}1 OF 3 — TAP AGAIN{% elif steps == 2 %}2 OF 3 — TAP AGAIN{% else %}{{ wording }}{% endif %}</button>
</form>
<p><b>Tap 3 times — half a second apart — to fire. One tap alone never fires it.</b></p>
<p>This link only activates. Clearing is done by the district
office.</p>
{% endif %}
</body></html>
"""

_DISTRICT_CODE_FAILED = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>District Emergency — AOBE Alert</title>
</head>
<body style="font-family: Arial, sans-serif; text-align:center;
  padding: 40px 16px;">
<h1 style="color:#b00020;">&#9888; ACTIVATION FAILED</h1>
<p><b>The sign did NOT change.</b> The system could not record
the activation. Follow your district's protocol and tell the
district office immediately.</p>
</body></html>
"""

_DISTRICT_CODE_DEAD = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>District Emergency — AOBE Alert</title>
</head>
<body style="font-family: Arial, sans-serif; text-align:center;
  padding: 40px 16px;">
<h1>This activation link is not active.</h1>
<p>If you believe this is an emergency, follow your district's
protocol and contact the district office.</p>
</body></html>
"""


@app.route("/district/activate/<code>", methods=["GET", "POST"])
def district_activate(code):
    """Deliberate-tap activation link for a district-issued
    code. GET only SHOWS the button (a fetched preview can
    never fire it). Each POST is ONE tap; only the third
    counted tap — the server counts them, with a deliberate
    pause enforced between each — fires the current wording
    and logs the code. One tap alone NEVER fires it. There is
    deliberately NO clear on this route — codes activate, the
    district office clears."""
    rec = _district_code_lookup(code)
    if rec is None:
        return make_response(_DISTRICT_CODE_DEAD, 404)
    source = "code:" + (rec.get("id") or "")
    if request.method == "POST":
        step = _district_tap(source)
        if step < _TAP_TAPS_NEEDED:
            # A counted tap, not a firing: show the button
            # again with its progress (1 OF 3 / 2 OF 3).
            return render_template_string(
                _DISTRICT_CODE_PAGE, fired=False, steps=step,
                already=_district_active(),
                wording=_district_wording())
        # A code whose label names a configured school /
        # facility IS that unit's trigger (districts label
        # codes by school): the firing scopes to its rings.
        _code_label = rec.get("label") or ""
        fired = _district_activate(
            _district_wording(), via="code",
            code_id=rec.get("id") or "",
            code_label=_code_label,
            unit=_code_label if _code_label in _push_units()
            else "")
        if not fired:
            # The write did not land: NEVER show the success
            # page for a firing that did not happen.
            return make_response(_DISTRICT_CODE_FAILED, 500)
        return render_template_string(
            _DISTRICT_CODE_PAGE, fired=True,
            wording=_district_wording())
    return render_template_string(
        _DISTRICT_CODE_PAGE, fired=False,
        steps=_district_tap_steps(source),
        already=_district_active(), wording=_district_wording())


# --- What the billboard shows -------------------------------------------------

def _alert_sign_text(alert):
    """The sign's text for one weather alert: the NWS headline
    verbatim (it carries the until-when), then — when the
    alert itself states them — its own place and its own WHAT
    conditions, verbatim, in the same run, essentials first
    for a reader in motion: place, how bad, until when
    (owner's law, Dec 20, 2026: a sign that only names the
    warning type is not a warning — the sign must say where
    and how bad, from the alert's own text, never invented
    and never paraphrased). An alert with no WHAT section
    (e.g. Red Flag) carries its place alone; an alert with
    neither shows its headline alone, exactly as before."""
    text = alert["headline"]
    if alert.get("areas"):
        text += " \u2014 " + alert["areas"]
    if alert.get("what"):
        text += " \u2014 " + alert["what"]
    return text


def _amber_sign_text(alert):
    """The sign's text for an AMBER alert: the CAP headline
    verbatim, then the CAP's own description — the child's
    description and age, the suspect, the vehicle and its
    tag — verbatim and complete, in the same run. A child's
    life can depend on those details; the sign rolls through
    ALL of them, never just the words "AMBER Alert". When a
    CAP carries no description, its areas stand in; with
    neither, the headline alone shows, exactly as issued."""
    text = alert["headline"]
    if alert.get("description"):
        text += " \u2014 " + alert["description"]
    elif alert.get("areas"):
        text += " \u2014 " + alert["areas"]
    return text


def _silver_sign_text(alert):
    """The sign's text for a Silver Alert (an MEP
    activation): the CAP headline verbatim, then the CAP's
    own description — the missing senior's description,
    condition, vehicle and last-seen facts — verbatim and
    complete, in the same run, exactly the AMBER rule
    (_amber_sign_text): a life can depend on those
    details, so the sign rolls through ALL of them, never
    a summary. When a CAP carries no description, its
    areas stand in; with neither, the headline alone
    shows, exactly as issued."""
    text = alert["headline"]
    if alert.get("description"):
        text += " \u2014 " + alert["description"]
    elif alert.get("areas"):
        text += " \u2014 " + alert["areas"]
    return text


# ---------------------------------------------------------------------------
# Down notice on the billboard (Dec 22, 2026 — owner's order).
#
# There is no second banner: this is a MESSAGE SWAP inside the
# billboard above. While game stats or player props are down,
# the owner's message tier of the display queue is temporarily
# replaced by the two-minute-drill notice below; the moment the
# surfaces heal, the owner's message returns on its own. The
# emergency tiers (district, test, AMBER, weather) ALWAYS
# outrank the notice — the sign's first job is alerts, and a
# stats outage never pushes a warning off it. The notice is an
# ordinary queue item with the owner's-message kind and no
# lead, so it renders (and sounds) exactly like a house
# message, on the pages and in /billboard.json alike.
#
# Trigger rule (decided Dec 22, 2026): the notice shows when
# the current health read says game stats are behind — the
# live surface degraded or empty, or the finals surface empty,
# or finals degraded with NOTHING landed this process (the
# Dec 22 shape) — or props degraded or empty. Ordinary finals
# warm-rotation lag (degraded WITH landings flowing) does not
# trigger it: that is the board filling, not an outage. A
# surface serving saved numbers from the durable store IS
# still behind — its grids are degraded-with-data by design —
# so the notice shows then too; it clears when fresh numbers
# land, which is exactly what its copy says is being worked
# on. Anti-flap: the verdict is cached for 30s and the swap
# appears only after the same verdict has held for 300s, so a
# one-tick blip never flashes the sign; recovery is NOT
# smoothed — the owner's message returns on the first healthy
# read. Any failure computing the verdict degrades to the
# owner's message: the notice must never take the sign down
# with it, and must never cry wolf on a guess.
# ---------------------------------------------------------------------------

_DOWN_COPY = ("We're in a two-minute drill — {what} hit a "
              "snag and some numbers are running behind. "
              "We're working frantically to get everything "
              "back to full speed. Sorry for the "
              "inconvenience, and thanks for riding with us. "
              "— AOBE Stats")
_DOWN_TTL = 30.0          # verdict cache, cf. _BILLBOARD_TTL
# TONIGHT Dec 31: banner sensitivity loosened per Randy — revisit Jan 1.
# Persistence raised 120s -> 300s so a brief feed hiccup tonight never
# raises the drill banner; a real sustained outage still trips it, and
# recovery still clears it on the first healthy read (unchanged).
_DOWN_PERSIST_S = 300.0   # anti-flap persistence before swap
_down_cache = {"what": None, "at": 0.0, "since": 0.0}


def _down_raw_what():
    """The un-smoothed verdict from the current health read:
    "game stats", "player props", "game stats and player
    props", or None when every trigger surface is healthy.
    Reads _surface_health() — the same computation
    /admin/health serves and the keeper logs — so the sign
    can never disagree with the health page."""
    surfaces = _surface_health()["surfaces"]
    live = surfaces["game_stats"]["live"]
    finals = surfaces["game_stats"]["finals"]
    props = surfaces["props"]
    gs_down = live["state"] in ("degraded", "empty") or \
        finals["state"] == "empty" or \
        (finals["state"] == "degraded"
         and finals["last_good_age_s"] is None)
    props_down = props["state"] in ("degraded", "empty")
    if gs_down and props_down:
        return "game stats and player props"
    if gs_down:
        return "game stats"
    if props_down:
        return "player props"
    return None


def _down_what(now=None):
    """The verdict the sign acts on: _down_raw_what() cached
    for _DOWN_TTL and persistence-smoothed — a label appears
    only after it has held continuously for _DOWN_PERSIST_S,
    and disappears on the first read that no longer supports
    it (a changed label restarts the persistence clock for
    the new label)."""
    now = now or time.time()
    if now - _down_cache["at"] >= _DOWN_TTL:
        try:
            raw = _down_raw_what()
        except Exception:
            raw = None
        if raw != _down_cache["what"]:
            _down_cache["what"] = raw
            _down_cache["since"] = now
        _down_cache["at"] = now
    what = _down_cache["what"]
    if what is not None and \
            now - _down_cache["since"] >= _DOWN_PERSIST_S:
        return what
    return None


def _billboard_alerts(now=None):
    """The sign's full display queue: a list of (text, kind,
    lead, url) items, in the order the sign shows them.
    Priority: a district emergency (while one is active), then
    test mode, then AMBER, then Silver (a verified MEP
    activation, Dec 30, 2026), then weather, then the owner's
    message. District, test, AMBER and Silver are always a
    ONE-item queue — each of them owns the sign outright while
    active (AMBER first, always: the sign never rotates away
    from an AMBER alert; Silver likewise owns the sign below
    AMBER's tier). Weather is the one rotating tier (owner's
    order, Dec 20, 2026): when several warnings are active at
    once, EVERY one of them is in the queue, in the poll's
    order (Extreme before Severe, then most recently sent),
    and the sign cycles through them back-to-back so none is
    missed. Alert headlines are the feed's own words, verbatim,
    and weather and AMBER sign texts carry the alert's own
    details behind the headline (see _alert_sign_text and
    _amber_sign_text); a district message is the district's
    own words, verbatim."""
    now = now or time.time()
    _alert_maybe_rehydrate()
    try:
        district = _district_state()
    except Exception:
        # The tier must never take the sign down with it: any
        # failure reading it degrades to today's behavior.
        district = {"active": False, "message": "", "set_at": 0.0}
    if district.get("active"):
        return [(district["message"], "district",
                 _DISTRICT_LEAD, "")]
    if _alert_test_active(now):
        return [(_ALERT_TEST_TEXT, "test", "\u26a0 TEST", "")]
    with _alert_lock:
        amber = _alert_state.get("amber")
        silver = _alert_state.get("silver")
        weather = _alert_state.get("weather")
        weather_alerts = _alert_state.get("weather_alerts")
    if amber and not _alert_expired(amber, now):
        return [(_amber_sign_text(amber), "amber",
                 "\u26a0 AMBER ALERT", amber.get("url") or "")]
    if silver and not _alert_expired(silver, now):
        # Silver (Dec 30, 2026): a verified MEP activation
        # owns the sign outright while active, one tier
        # below AMBER — a missing child outranks a missing
        # senior — and above weather, the down notice and
        # the owner's message, exactly as AMBER does.
        return [(_silver_sign_text(silver), "silver",
                 "\u26a0 SILVER ALERT", silver.get("url") or "")]
    if not isinstance(weather_alerts, list) or not weather_alerts:
        # State from before the rotation build (or an adopted
        # old snapshot) carries only the lead alert — rotate
        # over what there is.
        weather_alerts = [weather] if weather else []
    items = [(_alert_sign_text(a), "weather", "\u26a0 WEATHER ALERT",
              a.get("url") or "")
             for a in weather_alerts
             if a and not _alert_expired(a, now)]
    if items:
        return items
    # Down notice (Dec 22, 2026): with no alert tier active,
    # a stats/props outage swaps the owner's message for the
    # two-minute-drill notice until the surfaces heal (see
    # _down_what for the trigger rule). The owner's message
    # itself is never edited or cleared — it waits in the
    # settings store and returns the moment the notice lifts.
    try:
        _down = _down_what(now)
    except Exception:
        _down = None
    if _down:
        return [(_DOWN_COPY.format(what=_down), "", "", "")]
    return [(_billboard_get(), "", "", "")]


def _billboard_current(now=None):
    """(text, kind, lead, url) — the billboard's lead content
    right now: the FIRST item of the display queue (see
    _billboard_alerts). Every consumer that shows a single
    headline — the server-rendered banner, the admin page —
    shows this one; the rotation through the rest of the
    queue happens in the banner script and in /billboard.json's
    "alerts" list."""
    return _billboard_alerts(now)[0]


@app.route("/billboard.json")
def billboard_json():
    """Public, read-only status of the sign (Dec 17, 2026): the
    same state the HTML billboard is showing right now, as JSON,
    so other AOBE sites (aobeinc.com first) can carry the same
    sign. Built ONLY from _billboard_alerts() — the one source
    of truth the pages render from — so the JSON can never drift
    from the sign. The text is exactly what the sign shows,
    badge wording included (the "Details" link is page furniture,
    not sign text, and stays out). CORS is open: this is public
    information, printed on every page of the site.

    Rotation (Dec 20, 2026): the top-level state/text/tone are
    the queue's FIRST item, exactly as they have always been —
    embeds carrying an older copy of the banner script keep
    working unchanged and show the lead alert. The "alerts"
    list carries the WHOLE queue (each item with the same
    state/text/tone shape, plus its Details url); a current
    script rotates through all of them back-to-back so no
    active warning is ever missed. The list has exactly one
    item whenever the sign is not in weather rotation
    (district, test, AMBER and the owner's message each own
    the sign outright)."""
    tone = bool(_billboard_tone_on())
    queue = []
    for text, kind, lead, url in _billboard_alerts():
        queue.append({
            "state": kind or "message",
            "text": f"{lead} {text}" if lead else text,
            # The badge wording on its own, so a rotating
            # script can rebuild the badge span per item
            # (text above is lead + headline, as always).
            "lead": lead,
            "tone": tone,
            "url": url})
    first = queue[0]
    with _alert_lock:
        last_poll = _alert_state.get("last_poll") or 0.0
    if not last_poll:
        last_poll = _alert_last_poll_persisted()
    updated = (datetime.fromtimestamp(last_poll, timezone.utc)
               .isoformat(timespec="seconds") if last_poll else "")
    # Two-ring scoping (Dec 27, 2026): when a district
    # emergency was fired AT one school/facility, its name
    # rides here so that school's own pages can show the
    # emergency while the district's other pages stay calm —
    # one school's emergency never sets off another school's
    # building. Empty whenever no unit-scoped emergency is
    # active. Older scripts ignore the extra key, as always.
    try:
        _d = _district_state()
        district_unit = (_d.get("unit") or "") \
            if _d.get("active") else ""
    except Exception:
        district_unit = ""
    resp = make_response(jsonify({
        "state": first["state"],
        "text": first["text"],
        # The owner's tone switch (Dec 17, 2026): embeds apply
        # the same rule the banner script does — the public test
        # sounds the tone (browser permitting); a real alert
        # sounds it only when "tone" is true; the owner's message
        # never sounds it.
        "tone": tone,
        "alerts": queue,
        "district_unit": district_unit,
        "updated": updated}))
    resp.headers["Access-Control-Allow-Origin"] = "*"
    return resp


def _alert_admin_state(now=None):
    """Alert-layer state for /admin/billboard: last poll, what is
    active, the test-mode status, and whether the poller itself
    has gone stale (the watch watching itself)."""
    now = now or time.time()
    _alert_maybe_rehydrate()
    stale, stale_minutes = _alert_poller_stale(now)
    with _alert_lock:
        snap = dict(_alert_state)
    if not snap.get("last_ok"):
        # This process has not seen a full success yet (fresh
        # boot); fall back to the durable record before claiming
        # "never" on the admin page.
        snap["last_ok"] = _alert_last_ok_persisted()

    def label(ts):
        if not ts:
            return "never"
        return datetime.fromtimestamp(ts, DENVER).strftime(
            "%b %d · %I:%M %p")

    def brief(alert):
        if not alert:
            return None
        return {"headline": alert["headline"],
                "event": alert.get("event") or "",
                "expires_label": label(alert.get("expires") or 0)}

    test_until = _alert_test_until()
    district = _district_state()
    return {
        "last_poll_label": label(snap.get("last_poll") or 0),
        "last_ok_label": label(snap.get("last_ok") or 0),
        "poller_stale": stale,
        "stale_minutes": stale_minutes,
        "errors": snap.get("last_errors") or "",
        "amber": brief(snap.get("amber")),
        "silver": brief(snap.get("silver")),
        "weather": brief(snap.get("weather")),
        "amber_count": snap.get("amber_count") or 0,
        "silver_count": snap.get("silver_count") or 0,
        "weather_count": snap.get("weather_count") or 0,
        "test_active": test_until > now,
        "test_until_label": label(test_until),
        "test_last": _bb_setting_get(_TEST_LOG_KEY) or "never",
        "test_skip_last": _bb_setting_get(_TEST_SKIP_KEY) or "",
        "district_active": bool(district.get("active")),
        "district_message": district.get("message") or "",
        "district_since_label": label(district.get("set_at")
                                      or 0),
        "district_via": district.get("via") or "",
        "district_code_label": district.get("code_label") or "",
        "district_wording": _district_wording(),
        "district_tap_step": _district_tap_steps("admin"),
        "district_error": (_district_error.get("msg") or "")
        if time.time() - (_district_error.get("at") or 0) < 300
        else "",
        "district_readiness": _district_readiness_label(),
        "push": _push_admin_state()}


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


def _fmt_line(x):
    """A prop line the way the site prints it: 267.5, 9.5, 10."""
    if x is None:
        return ""
    try:
        return f"{float(x):g}"
    except (TypeError, ValueError):
        return str(x)


# Prop stat label -> the Live Player Stats row field that carries the
# same number on a game page. Stats with no row field (receptions,
# threes — they live in the rows' sub-lines) simply get no tracking.
_STAT_ROW_KEY = {
    "Pts": "pts", "Reb": "reb", "Ast": "ast",
    "Pass Yds": "pass", "Rush Yds": "rush", "Rec Yds": "rec",
}


def _leg_bet_text(leg):
    """'Over 267.5 Passing Yards' for a bet leg; '' for a legacy
    label/detail item saved before legs carried a market and a line."""
    if leg.get("side") in ("Over", "Under") and leg.get("line") is not None:
        return (f"{leg['side']} {_fmt_line(leg['line'])} "
                f"{leg.get('market') or ''}").strip()
    return ""


def _leg_tracking(status, value, line, side, market):
    """The live/final verdict line for one leg, against the picked
    line only — a fact about the number, never a prediction.
    '' when there is nothing honest to say."""
    if value is None or line is None or side not in ("Over", "Under"):
        return ""
    v = _fmt_line(value)
    if status == "live":
        if side == "Over":
            if value > line:
                return f"Now: {v} {market} — over the line ✓ so far"
            target = math.floor(line) + 1
            return (f"Now: {v} {market} — needs {_fmt_line(target)} "
                    f"for the Over")
        if value > line:
            return f"Now: {v} {market} — over the line ✗ right now"
        if value == line:
            return f"Now: {v} {market} — right on the line"
        return f"Now: {v} {market} — under the line ✓ so far"
    if status == "final":
        if value == line:
            return f"Finished: {v} {market} — right on the line (push)"
        went_over = value > line
        if side == "Over":
            return (f"Finished: {v} {market} — over the line ✓" if went_over
                    else f"Finished: {v} {market} — under the line ✗")
        return (f"Finished: {v} {market} — under the line ✓" if not went_over
                else f"Finished: {v} {market} — over the line ✗")
    return ""


def _leg_grade(status, value, line, side):
    """One word for where a bet leg stands: won / lost / push for
    a finished game, hitting / losing / level for a live one,
    None when there is nothing honest to grade (no value yet, or
    not a bet leg). A fact about the number, never a prediction."""
    if value is None or line is None or side not in ("Over", "Under"):
        return None
    if status == "final":
        if value == line:
            return "push"
        went_over = value > line
        if side == "Over":
            return "won" if went_over else "lost"
        return "lost" if went_over else "won"
    if status == "live":
        if value == line:
            return "level"
        over = value > line
        if side == "Over":
            return "hitting" if over else "losing"
        return "losing" if over else "hitting"
    return None


def _ticket_summary(legs):
    """The whole ticket graded at a glance (build 1-5, item 5):
    counts per grade plus one verdict line. Built from the same
    live values the per-leg tracking text uses — the summary can
    never say more than the legs themselves say. None when the
    ticket holds no bet legs at all (legacy items don't grade)."""
    counts = {"won": 0, "lost": 0, "push": 0, "hitting": 0,
              "losing": 0, "level": 0, "waiting": 0}
    bet_legs = 0
    for leg in legs:
        if not leg.get("bet_text"):
            continue
        bet_legs += 1
        grade = _leg_grade(leg.get("_gstatus"), leg.get("_value"),
                           leg.get("line"), leg.get("side") or "")
        counts[grade if grade else "waiting"] += 1
    if not bet_legs:
        return None
    if counts["lost"]:
        verdict, cls = ("❌ Busted — a finished leg missed its line.",
                        "bust")
    elif counts["losing"]:
        verdict, cls = ("🔴 Behind right now — a live leg is under "
                        "its line.", "behind")
    elif (counts["won"] and not counts["hitting"]
          and not counts["level"] and not counts["waiting"]):
        verdict, cls = ("✅ Winner — every leg hit.", "win")
    elif counts["hitting"]:
        verdict, cls = ("🟢 Winning so far — every live leg is on "
                        "its number.", "win")
    elif counts["won"]:
        verdict, cls = ("🟢 On track — every finished leg hit.",
                        "win")
    else:
        verdict, cls = ("⏳ Nothing decided yet — grades land as "
                        "the games play.", "")
    labels = (("won", "won"), ("hitting", "hitting now"),
              ("level", "on the line"), ("losing", "behind now"),
              ("lost", "missed"), ("push", "pushed"),
              ("waiting", "waiting on games"))
    line = " · ".join(f"{counts[k]} {lab}" for k, lab in labels
                      if counts[k])
    return {"verdict": verdict, "cls": cls, "counts": line,
            "grades": counts}


def _leg_live_value(game, leg):
    """The leg player's current number for the leg's stat, read from
    the game's Live Player Stats rows — the same rows, matched the
    same way (feed name -> slug), as the game page shows. None when
    the game, the player, or the stat can't be matched."""
    if not game or game.get("status") not in ("live", "final"):
        return None
    row_key = _STAT_ROW_KEY.get(leg.get("stat_key") or "")
    if not row_key:
        return None
    target = leg.get("player_key") or ""
    label = (leg.get("label") or "").strip().lower()
    for side_name in ("away", "home"):
        block = (game.get("live_players") or {}).get(side_name) or {}
        for r in block.get("rows", []):
            rslug = apisports.slugify(r.get("name") or "")
            matched = bool(target) and (
                rslug == target or target.startswith(rslug + "-"))
            if not matched and label:
                matched = (r.get("name") or "").strip().lower() == label
            if not matched:
                continue
            raw = r.get(row_key)
            if raw is None:
                return None
            try:
                return float(str(raw).replace(",", ""))
            except (TypeError, ValueError):
                return None
    return None


_START_TIME_RE = re.compile(r"(\d{1,2}):(\d{2})\s*(AM|PM)", re.I)
_MONTH_DAY_RE = re.compile(
    r"(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)\s+(\d{1,2})", re.I)
_WEEKDAYS = {"Mon": 0, "Tue": 1, "Wed": 2, "Thu": 3, "Fri": 4,
             "Sat": 5, "Sun": 6}
_MONTHS = {name: i + 1 for i, name in enumerate(
    ("Jan", "Feb", "Mar", "Apr", "May", "Jun",
     "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"))}


def _parse_start_detail(detail, today=None):
    """Best-effort start datetime (Denver) from an upcoming game's
    detail string — 'Sun 2:25 PM MT', 'Today 8:30 PM MT',
    'Tomorrow 1:00 PM MT', 'Thu Mar 26, 2:10 PM MT'. None when the
    string carries no usable day or time. Used only to order a
    ticket's legs across games; never shown to anyone."""
    m = _START_TIME_RE.search(detail or "")
    if not m:
        return None
    hour = int(m.group(1)) % 12 + (12 if m.group(3).upper() == "PM" else 0)
    minute = int(m.group(2))
    today = today or datetime.now(DENVER).date()
    day = None
    md = _MONTH_DAY_RE.search(detail or "")
    if md:
        month = _MONTHS[md.group(1).title()]
        year = today.year
        day = datetime(year, month, int(md.group(2))).date()
        if day < today - timedelta(days=30):
            day = datetime(year + 1, month, int(md.group(2))).date()
    elif "Tomorrow" in detail:
        day = today + timedelta(days=1)
    elif "Today" in detail or "Tonight" in detail:
        day = today
    else:
        for name, num in _WEEKDAYS.items():
            if re.search(rf"\b{name}\b", detail or ""):
                ahead = (num - today.weekday()) % 7
                day = today + timedelta(days=ahead)
                break
    if day is None:
        return None
    return datetime(day.year, day.month, day.day, hour, minute,
                    tzinfo=DENVER)


_DT_MIN = datetime(1, 1, 1, tzinfo=timezone.utc)
_DT_MAX = datetime(9999, 12, 31, tzinfo=timezone.utc)


def _ticket_groups(legs, games_by_id, slate_index):
    """Group a ticket's legs by game, with the games ordered the way
    a cross-game parlay reads: games already started first (slate
    order), then upcoming games by start time, then anything whose
    game can't be resolved (legacy items) in add order. Legs inside
    a group stay in add order; numbering is assigned by the caller,
    straight through the groups, so the whole ticket reads as one."""
    by_game = {}
    for idx, leg in enumerate(legs):
        by_game.setdefault(leg["game_label"], []).append((idx, leg))

    def group_key(item):
        _gl, entries = item
        first_idx, first_leg = entries[0]
        g = games_by_id.get(first_leg.get("game_id") or 0)
        if g is None:
            return (1, _DT_MAX, 0, first_idx)
        idx = slate_index.get(g["id"], 9999)
        if g.get("status") in ("live", "final"):
            return (0, _DT_MIN, idx, first_idx)
        start = _parse_start_detail(g.get("detail") or "")
        return (0, start or _DT_MAX, idx, first_idx)

    groups = []
    for gl, entries in sorted(by_game.items(), key=group_key):
        groups.append({"game_label": gl,
                       "entries": [leg for _i, leg in entries]})
    return groups


# ---------------------------------------------------------------------------
# Prop-line movement — the spread/total pattern, applied to props.
#
# The site already snapshots a game's spread/total the first time it
# sees them and shows "Opened vs Now". Props get the same treatment:
# the first line this site ever sees for a (game, player, stat) prop
# is recorded in data/prop_lines.json, and every later render compares
# the freshest line the provider returns against it. The "was" line
# is always a line the feed actually published — never interpolated,
# never projected. Where the feed only publishes a line pre-game,
# the last known line is simply what renders, unmoved.
# ---------------------------------------------------------------------------

_PROP_SNAP_LOCK = threading.Lock()


def _prop_snap_path():
    return os.path.join(DATA_DIR, "prop_lines.json")


def _prop_store():
    try:
        with open(_prop_snap_path()) as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _prop_points_of(entry):
    """A store entry -> its series of sighted lines, oldest first.
    Entries written before the series existed are a bare float (the
    first-seen line) and read as a one-point series."""
    if isinstance(entry, dict):
        entry = entry.get("points")
    if isinstance(entry, (int, float)):
        return [float(entry)]
    points = []
    for v in entry or []:
        try:
            points.append(float(v))
        except (TypeError, ValueError):
            continue
    return points


def _prop_save(snaps):
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        tmp = _prop_snap_path() + ".tmp"
        with open(tmp, "w") as fh:
            json.dump(snaps, fh)
        os.replace(tmp, _prop_snap_path())
    except Exception:
        pass


def _prop_move_text(game_id, player_key, stat_key, current_line):
    """'was 271.5 ▼' when the freshest line differs from the first
    line seen for this prop; records the first-seen line on first
    sight, and appends a point to the prop's series whenever the
    line actually changes (the series feeds the movement chart).
    '' when the line is unchanged or unusable."""
    if game_id is None or current_line is None:
        return ""
    try:
        current = float(current_line)
    except (TypeError, ValueError):
        return ""
    key = f"{game_id}|{player_key}|{stat_key}"
    with _PROP_SNAP_LOCK:
        snaps = _prop_store()
        points = _prop_points_of(snaps.get(key))
        if not points:
            snaps[key] = [current]
            _prop_save(snaps)
            return ""
        if points[-1] != current:
            points.append(current)
            snaps[key] = points[-200:]
            _prop_save(snaps)
    first = points[0]
    if first == current:
        return ""
    arrow = "▲" if current > first else "▼"
    return f"was {_fmt_line(first)} {arrow}"


def _prop_history(game_id, player_key, stat_key):
    """The recorded series of lines for one prop, oldest first —
    read-only; [] when nothing has been sighted."""
    if game_id is None:
        return []
    key = f"{game_id}|{player_key}|{stat_key}"
    with _PROP_SNAP_LOCK:
        return _prop_points_of(_prop_store().get(key))


def _annotate_prop_moves(players, game_id):
    """Stamp each prop dict with its movement text for the templates,
    plus its movement chart when the recorded series has 2+ points.
    The line itself always comes fresh from the provider on this
    render (the pages auto-refresh); only the 'was' is remembered."""
    for p in players:
        for prop in p.get("props") or []:
            prop["move_text"] = _prop_move_text(
                game_id, p.get("slug") or "", prop.get("stat") or "",
                prop.get("line"))
            prop["chart"] = _svg_line_chart(
                _prop_history(game_id, p.get("slug") or "",
                              prop.get("stat") or ""),
                _fmt_line)


def _esc(text):
    return (str(text).replace("&", "&amp;").replace("<", "&lt;")
            .replace(">", "&gt;"))


def _svg_line_chart(values, fmt, hero=False):
    """Inline SVG chart of a line's recorded history — the Kalshi
    signature: an electric-blue line on the white card, the opening
    point muted and the current point in gold (the accent), each
    labeled with its value.
    Hand-rolled SVG, no JS libraries. '' unless there are 2+ usable
    points: a chart is drawn only from real recorded snapshots,
    never interpolated or projected.

    hero=True draws the hawk-eye cut for the game page's Line
    movement cards (owner direction, Dec 11, 2026): a 640x168
    canvas that renders ~150px tall at full card width, a 4px
    stroke, and big end dots and labels — readable in one look.
    The default cut is the prop chart, also enlarged: 480x118,
    3px stroke."""
    pts = []
    for v in values or []:
        try:
            pts.append(float(v))
        except (TypeError, ValueError):
            continue
    if len(pts) < 2:
        return ""
    if hero:
        w, h = 640, 168
        pad_x, top, bottom = 16, 36, 14
        stroke, r_open, r_now, font, label_y = 4, 7, 8, 18, 24
    else:
        w, h = 480, 118
        pad_x, top, bottom = 14, 28, 12
        stroke, r_open, r_now, font, label_y = 3, 5.5, 6, 14, 18
    lo, hi = min(pts), max(pts)
    if hi == lo:
        hi = lo + 1.0
    n = len(pts)
    xs = [pad_x + i * (w - 2 * pad_x) / (n - 1) for i in range(n)]
    ys = [top + (hi - v) / (hi - lo) * (h - top - bottom) for v in pts]
    coords = " ".join(f"{x:.1f},{y:.1f}" for x, y in zip(xs, ys))
    return (
        f'<svg viewBox="0 0 {w} {h}" role="img" '
        f'aria-label="Line movement chart" '
        f'style="width:100%;height:auto;display:block">'
        f'<polyline points="{coords}" fill="none" stroke="#0a7cff" '
        f'stroke-width="{stroke}" stroke-linejoin="round" '
        f'stroke-linecap="round"/>'
        f'<circle cx="{xs[0]:.1f}" cy="{ys[0]:.1f}" r="{r_open}" '
        f'fill="#9db4cc" stroke="#ffffff" stroke-width="2"/>'
        f'<circle cx="{xs[-1]:.1f}" cy="{ys[-1]:.1f}" r="{r_now}" '
        f'fill="#ffc933" stroke="#b97e00" stroke-width="2"/>'
        f'<text x="{xs[0]:.1f}" y="{label_y}" font-size="{font}" '
        f'font-weight="800" '
        f'fill="#44586e">Opened {_esc(fmt(pts[0]))}</text>'
        f'<text x="{xs[-1]:.1f}" y="{label_y}" font-size="{font}" '
        f'font-weight="800" '
        f'fill="#44586e" text-anchor="end">Now {_esc(fmt(pts[-1]))}</text>'
        f'</svg>')


def line_charts(g):
    """Hero movement charts for the game page, drawn from the game's
    own snapshot history (g['line_history']). Each series charts
    only with 2+ recorded snapshots; with less, the page keeps the
    big-number Opened/Now treatment and the 'was' text, and no
    chart is drawn."""
    hist = g.get("line_history") or []
    if len(hist) < 2:
        return {"spread": "", "total": ""}
    return {
        "spread": _svg_line_chart(
            [s.get("spread") for s in hist],
            lambda v: fmt_spread(g, v), hero=True),
        "total": _svg_line_chart(
            [s.get("total") for s in hist],
            lambda v: f"O/U {v:g}", hero=True),
    }


def latest_moves(g):
    """The last 3 recorded changes per market from the game's own
    snapshot history, newest first: [{when, text}] with Denver
    times. A snapshot is appended when either market moves, so a
    market's own changes are the points where ITS value differs
    from the previous snapshot — only real recorded moves, never
    interpolated. An empty list means that market has not moved in
    the recorded history; the template says so plainly."""
    hist = g.get("line_history") or []
    out = {"spread": [], "total": []}
    if len(hist) < 2:
        return out
    prev = hist[0]
    for snap in hist[1:]:
        try:
            when = datetime.fromisoformat(
                snap["ts"]).astimezone(DENVER).strftime("%-I:%M %p")
        except Exception:
            when = ""
        s_prev, s_cur = prev.get("spread"), snap.get("spread")
        if s_prev is not None and s_cur is not None and s_cur != s_prev:
            out["spread"].append({
                "when": when,
                "text": f"{fmt_spread(g, s_prev)} → {fmt_spread(g, s_cur)}",
            })
        t_prev, t_cur = prev.get("total"), snap.get("total")
        if t_prev is not None and t_cur is not None and t_cur != t_prev:
            out["total"].append({
                "when": when,
                "text": f"{t_prev:g} → {t_cur:g}",
            })
        prev = snap
    out["spread"] = out["spread"][-3:][::-1]
    out["total"] = out["total"][-3:][::-1]
    return out


def _leg_current_line(game_id, leg, players_cache):
    """The freshest line for a ticket leg's player + market, from the
    provider's props for that game at render time. None when the
    feed offers no such line right now — the ticket then shows only
    the line the member picked, and invents nothing."""
    if not game_id or not leg.get("player_key") or not leg.get("stat_key"):
        return None
    if game_id not in players_cache:
        try:
            players_cache[game_id] = provider.players_for_game(game_id) or []
        except Exception:
            players_cache[game_id] = []
    target = leg["player_key"]
    for p in players_cache[game_id]:
        slug = p.get("slug") or ""
        if not (slug == target or slug.startswith(target + "-")
                or target.startswith(slug + "-")):
            continue
        for prop in p.get("props") or []:
            if prop.get("stat") == leg["stat_key"]:
                try:
                    return float(prop["line"])
                except (KeyError, TypeError, ValueError):
                    return None
    return None

# ---------------------------------------------------------------------------
# Sport / league taxonomy for the two-level switcher.
# Level 1: sports. Level 2: leagues inside the selected sport.
# A league is in DATA_LEAGUES only when it runs on real data today
# (NFL/NCAAF + NBA/NCAAB via API-Sports; NHL via the pipe's own
# NHL feed since Dec 29, 2026; AHL via HockeyTech and ten soccer
# leagues via ESPN since Dec 30, 2026). WNBA is wired the same way
# (Dec 10, 2026) ahead of its May season: the provider fetches it on
# the same plan, and its slate simply stays empty until games exist.
# Sports and leagues not in it open a coming-soon page instead — no
# mock slate is ever shown as real.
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
    "hockey": ["NHL", "AHL"],
    "soccer": ["EPL", "LALIGA", "BUNDESLIGA", "SERIEA",
               "LIGUE1", "MLS", "LIGAMX", "UCL", "UEL",
               "WCUP"],
    "mma": ["UFC"],
    "golf": [],
    "tennis": [],
    "racing": [],
    "more": [],
}
LEAGUE_SPORT = {lg: sport for sport, lgs in SPORT_LEAGUES.items() for lg in lgs}
DATA_LEAGUES = ["NFL", "NCAAF", "NBA", "NCAAB", "WNBA", "NHL",
                "AHL", "EPL", "LALIGA", "BUNDESLIGA", "SERIEA",
                "LIGUE1", "MLS", "LIGAMX", "UCL", "UEL", "WCUP"]

# Leagues the deep-stats layers serve today — the glance grids,
# the player lines, the Edge windows. Through Dec 29, 2026 this
# was the football/basketball families only, and NHL ran scores
# only: a scores-only league must never read as a stats outage.
# Dec 30, 2026: the pipe's live layer lands summary grids (and
# player lines for hockey) for NHL, AHL and the ten soccer
# leagues, so they join this list the day their grids land —
# the rule this comment always stated. One honest limit: the
# pre-game season-rate warmer still speaks football/basketball
# only, so hockey and soccer grids land from the summary at
# tip-off / kickoff rather than before it; the game-stats
# surface's warm-rotation rule reads partial upcoming coverage
# as "stats landing" while any league's landings are fresh.
STATS_LEAGUES = ["NFL", "NCAAF", "NBA", "NCAAB", "WNBA", "NHL",
                 "AHL", "EPL", "LALIGA", "BUNDESLIGA", "SERIEA",
                 "LIGUE1", "MLS", "LIGAMX", "UCL", "UEL", "WCUP"]

LEAGUE_ORDER = ["NFL", "NCAAF", "NBA", "NCAAB", "WNBA", "NHL",
                "AHL", "EPL", "LALIGA", "BUNDESLIGA", "SERIEA",
                "LIGUE1", "MLS", "LIGAMX", "UCL", "UEL", "WCUP",
                "MLB"]
LEAGUE_NAMES = {
    "NFL": "NFL",
    "NCAAF": "College Football",
    "NBA": "NBA",
    "NCAAB": "College Basketball",
    "WNBA": "WNBA",
    "NHL": "NHL",
    "AHL": "AHL",
    "EPL": "Premier League",
    "LALIGA": "La Liga",
    "BUNDESLIGA": "Bundesliga",
    "SERIEA": "Serie A",
    "LIGUE1": "Ligue 1",
    "MLS": "MLS",
    "LIGAMX": "Liga MX",
    "UCL": "Champions League",
    "UEL": "Europa League",
    "WCUP": "World Cup",
    "MLB": "MLB",
    "UFC": "UFC",
}

# Extra sports listed on the More Sports coming-soon page.
MORE_SPORTS = ["Rugby", "Volleyball", "Handball", "Cricket", "Esports"]

# Per-league coming-soon overrides: a league whose launch is announced
# for a specific night gets its own honest page instead of the generic
# "joins the board soon" line. The league stays OUT of DATA_LEAGUES
# until its real feed is live — the override announces coverage, it
# never presents the league as a live-data league, and it never names
# a fight or fighter the feed has not delivered yet.
SOON_OVERRIDES = {}

# ---------------------------------------------------------------------------
# UFC 335 event page (Dec 12, 2026).
#
# The card below is the verified UFC.com card, checked at build time
# on fight day: UFC 335: Oliveira vs Lopes, T-Mobile Arena, Las Vegas.
# Early prelims 3:00 PM MST, prelims 5:00 PM MST, main card 7:00 PM
# MST. The four early-prelim results are UFC.com's official finals.
# Nothing here is invented: no odds, records, or stats are shown
# unless the API-MMA feed delivers them and they match a bout below
# by a confident fighter-pair match (see ufc_event_view and
# apisports.mma_pair_tier). UFC stays OUT of
# DATA_LEAGUES — a fight card is not a team-game slate, and the
# board must never present it as one.
# ---------------------------------------------------------------------------

UFC_EVENT = {
    "name": "UFC 335: Oliveira vs Lopes",
    "venue": "T-Mobile Arena · Las Vegas, Nevada",
    "date_label": "Saturday, Dec 12, 2026",
    "feed_date": "2026-12-12",
    "sections": [
        {"title": "Main Card", "time": "7:00 PM MST", "bouts": [
            {"division": "BMF Championship · Lightweight · 5 rounds",
             "a": "Charles Oliveira", "b": "Diego Lopes"},
            {"division": "Heavyweight · 5 rounds",
             "a": "Alex Pereira", "b": "Sergei Pavlovich"},
            {"division": "Flyweight",
             "a": "Brandon Moreno", "b": "Charles Johnson"},
            {"division": "Catchweight (165)",
             "a": "King Green", "b": "Jared Gordon"},
            {"division": "Light Heavyweight",
             "a": "Damian Pinas", "b": "Chris Ewert"},
        ]},
        {"title": "Prelims", "time": "5:00 PM MST", "bouts": [
            {"division": "Bantamweight",
             "a": "Kyler Phillips", "b": "Ethyn Ewing"},
            {"division": "Lightweight",
             "a": "Chase Hooper", "b": "Chris Padilla"},
            {"division": "Bantamweight",
             "a": "Chris Gutierrez", "b": "Cody Haddon"},
            {"division": "Catchweight (222)",
             "a": "Quentin Pasley", "b": "Junior Tafa"},
        ]},
        {"title": "Early Prelims", "time": "3:00 PM MST", "bouts": [
            {"division": "Women's Bantamweight",
             "a": "Jacqueline Cavalcanti", "b": "Michelle Montague",
             "status": "final",
             "result": "Michelle Montague def. Jacqueline Cavalcanti "
                       "· Technical submission (kimura) · "
                       "Round 2, 2:20"},
            {"division": "Featherweight",
             "a": "Malcolm Wellmaker", "b": "John Yannis",
             "status": "final",
             "result": "John Yannis def. Malcolm Wellmaker · "
                       "Split decision (29-28, 28-29, 29-28)"},
            {"division": "Women's Strawweight",
             "a": "Angela Hill", "b": "Shanelle Dyer",
             "status": "final",
             "result": "Angela Hill def. Shanelle Dyer · "
                       "Unanimous decision (29-28, 29-28, 29-28)"},
            {"division": "Flyweight",
             "a": "Roque Conceicao", "b": "Nilson Rojas",
             "status": "final",
             "result": "Roque Conceicao def. Nilson Rojas · "
                       "Unanimous decision (30-27, 29-27, 29-27)"},
        ]},
    ],
}


def _section_slug(title):
    return apisports.slugify(title)


def _record_line(rec):
    """'36-10-0' (+ ' · 1 NC') from a profile record dict."""
    if not rec:
        return ""
    line = f"{rec['wins']}-{rec['losses']}-{rec.get('draws', 0)}"
    if rec.get("nc"):
        line += f" · {rec['nc']} NC"
    return line


def _record_detail(rec):
    """Fight-page record line: W-L-D plus the KO/submission win
    counts the curated profile actually carries — absent when the
    profile doesn't state them."""
    line = _record_line(rec)
    if not line:
        return ""
    parts = []
    if rec.get("ko_wins") is not None:
        parts.append(f"{rec['ko_wins']} KO wins")
    if rec.get("sub_wins") is not None:
        parts.append(f"{rec['sub_wins']} submission wins")
    if parts:
        line += " · " + " · ".join(parts)
    return line


def _title_line(title, current):
    if current:
        return (f"Reigning {title['promotion']} {title['division']} "
                f"Champion")
    return (f"Former {title['promotion']} {title['division']} "
            f"Champion")


def _key_entries(entries):
    """Normalize curated key wins/losses to {opponent, method} dicts;
    a plain-string entry is a name with no method stated."""
    out = []
    for e in entries or []:
        if isinstance(e, str):
            out.append({"opponent": e, "method": ""})
        elif e.get("opponent"):
            out.append({"opponent": e["opponent"],
                        "method": e.get("method") or ""})
    return out


def _profile_compact(profile):
    """The card's one-line tale of the tape: record, age, height,
    reach — only the fields the profile actually carries."""
    if not profile:
        return ""
    parts = []
    rec = _record_line(profile.get("record"))
    if rec:
        parts.append(rec)
    if profile.get("age") is not None:
        parts.append(f"Age {profile['age']}")
    if profile.get("height"):
        parts.append(profile["height"])
    if profile.get("reach"):
        parts.append(f"Reach {profile['reach']}")
    return " · ".join(parts)


def _profile_side(name, profile):
    """One fighter's fight-page block: record detail, championship
    lines, key wins/losses — every line built only from fields the
    curated profile carries."""
    side = {"name": name, "profile": profile,
            "record": _record_detail((profile or {}).get("record")),
            "current_titles": [], "past_titles": [],
            "key_wins": [], "key_losses": []}
    if profile:
        if profile.get("current_title"):
            side["current_titles"].append(
                _title_line(profile["current_title"], True))
        for t in profile.get("past_titles") or []:
            side["past_titles"].append(_title_line(t, False))
        side["key_wins"] = _key_entries(profile.get("key_wins"))
        side["key_losses"] = _key_entries(profile.get("key_losses"))
    return side


def _tape_rows(pa, pb):
    """Tale-of-the-tape rows (Age/Height/Weight/Reach/Record): a row
    exists only when at least one man has the value; a missing side
    is an empty cell — absent, never a placeholder."""
    rows = []

    def add(label, va, vb):
        if va or vb:
            rows.append({"label": label, "a": va or "", "b": vb or ""})

    pa, pb = pa or {}, pb or {}
    add("Age",
        str(pa["age"]) if pa.get("age") is not None else "",
        str(pb["age"]) if pb.get("age") is not None else "")
    add("Height", pa.get("height"), pb.get("height"))
    add("Weight", pa.get("weight"), pb.get("weight"))
    add("Reach", pa.get("reach"), pb.get("reach"))
    add("Record", _record_line(pa.get("record")),
        _record_line(pb.get("record")))
    return rows


def ufc_event_view():
    """The UFC 335 page model: verified card + honest feed overlay.

    Stage A is the card itself and never depends on the feed. Stage B
    overlays API-MMA data ONLY where a feed fight confidently matches
    a card bout (apisports.mma_pair_tier: both fighters by canonical
    name key — exact or known alias — or one exact plus the other by
    surname with a compatible first name, and only when that claim is
    unambiguous) and its event names UFC 335: status, winner/result
    line, and per-fighter stat lines the feed actually sent. No
    match, no claim — the coverage line says plainly whether the
    live feed is connected.
    """
    event = json.loads(json.dumps(UFC_EVENT))  # deep copy; never mutate
    for section in event["sections"]:
        for bi, bout in enumerate(section["bouts"]):
            bout.setdefault("status", "scheduled")
            bout.setdefault("result", "")
            bout["stats"] = []
            # Every bout is clickable: its fight page lives at
            # /fight/<section-slug>-<index within the section>.
            bout["url"] = (f"/fight/"
                           f"{_section_slug(section['title'])}-{bi}")
            # Curated public-record profiles (ufc_profiles), attached
            # by exact card name. A fighter with no profile — or a
            # field the profile doesn't carry — renders exactly as
            # before: absent, never filled in.
            bout["profile_a"] = ufc_profiles.profile_for(
                event["name"], bout["a"])
            bout["profile_b"] = ufc_profiles.profile_for(
                event["name"], bout["b"])
            bout["compact_a"] = _profile_compact(bout["profile_a"])
            bout["compact_b"] = _profile_compact(bout["profile_b"])
    event["feed_connected"] = False
    event["coverage"] = (
        "The full card is up now. Results and fighter stats post "
        "here as the feed reports them — Pro members get the full "
        "UFC coverage.")
    try:
        feed = provider.ufc_feed(event["feed_date"])
    except Exception:
        feed = None
    if not feed or not feed.get("fights"):
        return event
    # Event gate first: only this event's fights can ever paint, and
    # duplicate rows for one fight id collapse to the first row.
    feed_fights, seen_ids = [], set()
    for fight in feed["fights"]:
        if "ufc 335" not in apisports.mma_name_key(fight.get("event")):
            continue
        fid = fight.get("id")
        if fid is not None:
            if fid in seen_ids:
                continue
            seen_ids.add(fid)
        feed_fights.append(fight)
    bouts = [bout for section in event["sections"]
             for bout in section["bouts"]]
    # Confident claims first (tier 2: both fighters by canonical
    # key), then tier 1 (one exact + surname with a compatible first
    # name). A feed fight paints at most one bout; a tier-1 claim
    # stands only when it is the bout's only candidate AND no other
    # bout wants the same fight. Anything less sure paints nothing.
    claims, claimed = {}, set()
    for tier in (2, 1):
        candidates = {}
        for bout in bouts:
            if id(bout) in claims:
                continue
            found = [f for f in feed_fights
                     if id(f) not in claimed
                     and apisports.mma_pair_tier(
                         bout["a"], bout["b"], f["first"]["name"],
                         f["second"]["name"]) == tier]
            if found:
                candidates[id(bout)] = (bout, found)
        if tier == 2:
            for bout_id, (bout, found) in candidates.items():
                if len(found) == 1:
                    claims[bout_id] = found[0]
                    claimed.add(id(found[0]))
        else:
            wanted = {}
            for bout_id, (bout, found) in candidates.items():
                for f in found:
                    wanted.setdefault(id(f), []).append(bout_id)
            for bout_id, (bout, found) in candidates.items():
                if len(found) == 1 and len(wanted[id(found[0])]) == 1:
                    claims[bout_id] = found[0]
                    claimed.add(id(found[0]))
    matched = 0
    for bout in bouts:
        fight = claims.get(id(bout))
        if not fight:
            continue
        matched += 1
        short = fight.get("status_short") or ""
        long = (fight.get("status_long") or "").lower()
        if short == "FT" or "finish" in long:
            bout["status"] = "final"
        elif short in ("", "NS") or "not started" in long:
            # Scheduled; a curated final is never downgraded.
            if bout["status"] != "final":
                bout["status"] = "scheduled"
        elif bout["status"] != "final":
            # A verified official final is never downgraded by a
            # lagging feed status.
            bout["status"] = "live"
            bout["status_label"] = fight.get("status_long") or "Live"
        winner = None
        for corner in ("first", "second"):
            if fight[corner].get("winner") is True:
                winner = fight[corner]["name"]
        # The result line uses the card's own spellings; the feed
        # asserts only WHO won (by canonical key) and HOW.
        winner_card = loser_card = None
        if winner:
            if apisports.mma_match_key(winner) \
                    == apisports.mma_match_key(bout["a"]):
                winner_card, loser_card = bout["a"], bout["b"]
            else:
                winner_card, loser_card = bout["b"], bout["a"]
        result_text = feed.get("results", {}).get(fight.get("id"), "")
        if winner_card and result_text:
            bout["result"] = (f"{winner_card} def. {loser_card}"
                              f" · {result_text}")
            bout["status"] = "final"
        elif winner_card and bout["status"] == "final" \
                and not bout["result"]:
            bout["result"] = f"Winner: {winner_card}"
        elif result_text and bout["status"] == "final" \
                and not bout["result"]:
            # The feed sent the method but no winner flag: show the
            # method it sent, never a guessed winner.
            bout["result"] = result_text
        stats = feed.get("stats", {})
        for corner in ("first", "second"):
            fighter = fight[corner]
            line = stats.get((fight.get("id"), fighter.get("id")))
            if line:
                label = (bout["a"] if apisports.mma_match_key(
                    fighter["name"]) == apisports.mma_match_key(bout["a"])
                    else bout["b"])
                bout["stats"].append({"name": label, "line": line})
    if matched:
        event["feed_connected"] = True
        event["coverage"] = (
            "Live feed connected — statuses, results, and fighter "
            "stats update here as the feed reports them. Pro "
            "members get the full UFC coverage.")
    return event


def ufc_fight_view(slug):
    """One bout's fight-page model, addressed /fight/<section>-<index>
    (e.g. /fight/main-card-3). Returns None for a malformed slug, an
    unknown section, or an out-of-range index — the route 404s.

    The bout carries the same honest overlay as the card (status,
    result, feed stat lines) plus both fighters' curated profiles
    shaped for the page: a tale-of-the-tape table and per-fighter
    blocks with records, championship lines, and key wins/losses.
    """
    m = re.match(r"^(.+)-(\d+)$", slug or "")
    if not m:
        return None
    section_slug, index = m.group(1), int(m.group(2))
    event = ufc_event_view()
    for section in event["sections"]:
        if _section_slug(section["title"]) != section_slug:
            continue
        if not 0 <= index < len(section["bouts"]):
            return None
        bout = section["bouts"][index]
        return {
            "event": event, "section": section, "bout": bout,
            "tape": _tape_rows(bout.get("profile_a"),
                               bout.get("profile_b")),
            "sides": [_profile_side(bout["a"], bout.get("profile_a")),
                      _profile_side(bout["b"], bout.get("profile_b"))],
        }
    return None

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
    positions (percent along a track) for the visual meter.

    A game whose odds have not landed yet carries 0.0 defaults for
    all four fields, and printing them reads "PK · O/U 0" — a fake
    pick'em with a total of zero, the same placeholder the home
    cards were fixed for (card_line). The rule here is the same:
    no real line at all -> return None and the template shows
    "Line not posted yet" for the whole section; a total that has
    not landed while a spread has is flagged posted=False and the
    template says the same for that half. A true pick'em (spread
    0 with a real total) is posted and still prints PK."""
    s_open = game.get("spread_open") or 0
    s_now = game.get("spread_now") or 0
    t_open = game.get("total_open") or 0
    t_now = game.get("total_now") or 0
    total_posted = bool(t_now or t_open)
    spread_posted = bool(s_now or s_open) or total_posted
    if not spread_posted and not total_posted:
        return None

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

    total_vm = {
        "open_label": f"O/U {t_open:g}",
        "now_label": f"O/U {t_now:g}",
        "open_pct": pct(t_open, t_open - 10, t_open + 10),
        "now_pct": pct(t_now, t_open - 10, t_open + 10),
        "text": t_text,
        "delta": f"{abs(t_delta):g}",
        "arrow": "▲" if t_now > t_open else "▼" if t_now < t_open else "",
        "posted": total_posted,
    }
    if not total_posted:
        # Never let an unlanded total print as "O/U 0": the
        # template shows "Line not posted yet" for this half.
        total_vm.update({
            "open_label": "Line not posted yet",
            "now_label": "Line not posted yet",
            "open_pct": 50.0, "now_pct": 50.0,
            "text": "Line not posted yet", "delta": "0", "arrow": "",
        })
    return {
        "spread": {
            "open_label": fmt_spread(game, s_open),
            "now_label": fmt_spread(game, s_now),
            "open_pct": pct(s_open, -12, 12),
            "now_pct": pct(s_now, -12, 12),
            "text": s_text,
            "delta": f"{abs(s_delta):g}",
            "arrow": "▲" if s_now > s_open else "▼" if s_now < s_open else "",
            "posted": spread_posted,
        },
        "total": total_vm,
    }


def card_line(game):
    """The home-card line. A game whose odds have not landed yet
    carries spread/total 0.0 defaults — printing those reads as a
    real pick'em with a total of zero, which misleads. Say plainly
    that the line is not posted yet; show whichever half is real
    when only one half has landed. A true pick'em (spread 0 with a
    real total) still prints PK."""
    spread = game.get("spread_now") or 0
    total = game.get("total_now") or 0
    if total:
        return f"{fmt_spread(game, spread)} · O/U {total:g}"
    if spread:
        return fmt_spread(game, spread)
    return "Line not posted yet"


# ---------------------------------------------------------------------------
# Templates
#
# Design (owner direction, Dec 10 2026): bright and inviting — soft warm
# off-white page, dark readable text, electric blue + gold accents from
# the logo. The logo art has a black background baked in, so it sits in a
# dark header band. Big type, big tap targets, stats readable at a glance.
# Palette pass (owner direction, Dec 13 2026): electric hawk blue
# (#0090f0 family) is the PRIMARY color — buttons, section headers,
# links, banners, card tops. Gold is an ACCENT ONLY: the logo band,
# founding prices, and thin highlights (the current-point dot on a
# chart, the PRO tag). "Don't make everything just yellow."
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
/* Small gold logo on every page (owner direction, Dec 13 2026): not big
   or flashy — the same mark, in the same place, on every page. */
.footlogo { margin-left: auto; line-height: 0; }
.footlogo img { width: 128px; height: auto; display: block; border-radius: 6px;
  background: #05070c; border-radius: 10px; padding: 6px 8px; }
/* Sponsor credit (owner direction, Dec 15 2026): the gold AOBE Inc. mark
   on the same dark chip as the footer emblem, with the credit line in
   small clean type under it — quiet, in the shared footer on every page. */
.sponsorcredit { text-align: center; margin: 16px 0 12px; }
.sponsorcredit img { width: 150px; height: auto; display: block;
  margin: 0 auto; background: #05070c; border-radius: 10px;
  padding: 6px 10px; }
.sponsorcredit .sponsortext { font-size: 13px; font-weight: 700;
  letter-spacing: .06em; color: #44586e; margin-top: 6px; }
.tagline { font-weight:800; letter-spacing:.12em;
  text-transform:uppercase; font-size: clamp(14px, 3.8vw, 17px); margin-top: 4px;
  background: linear-gradient(180deg,#fff3ae 0%,#ffc933 48%,#f5a300 55%,#ffd94d 100%);
  -webkit-background-clip: text; background-clip: text; color: transparent; }
/* The math line (owner direction, Dec 14 2026): big, bold, bright blue,
   right under the gold tagline so nobody can miss it. */
.mathline { font-weight:900; font-size: clamp(21px, 5.6vw, 30px);
  line-height: 1.25; color:#33a1ff; margin-top: 10px; }
.sub { color:#b9d2ee; font-size: 15px; margin-top: 6px; }

/* League switcher — big tappable tabs, sticky so it is always one tap away. */
.leaguenav { position: sticky; top: 0; z-index: 10; background:#fffdf7;
  border-bottom: 2px solid #e7dfca; padding: 10px 8px;
  display:flex; gap: 8px; justify-content:flex-start; overflow-x:auto; }
.leaguenav .tab { flex: 0 0 auto; display:inline-flex; align-items:center;
  min-height: 50px; padding: 10px 18px; border-radius: 999px;
  background:#ffffff; border: 2px solid #16283f; color:#16283f;
  font-size: 16px; font-weight: 800; white-space: nowrap; }
.leaguenav .tab.on { background: linear-gradient(180deg,#00a0f0 0%,#0090f0 45%,#0070f0 100%);
  border-color:#0070f0; color:#ffffff; box-shadow: 0 2px 8px rgba(0,112,240,.4); }

h2.league { color:#16283f; font-size: 21px; font-weight: 900;
  letter-spacing:.06em; text-transform: uppercase; margin: 26px 2px 12px;
  border-bottom: 3px solid; border-image: linear-gradient(90deg,#0070f0,#4da3ff,#00a0f0) 1;
  padding-bottom: 6px; }
.card { display:block; background:#ffffff; border:1px solid #e3dcc8;
  border-top: 4px solid #0a7cff;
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
  border-bottom: 3px solid; border-image: linear-gradient(90deg,#0070f0,#4da3ff,#00a0f0) 1;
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
.move .note { color:#33475e; font-size: 16px; font-weight: 800; margin-top: 10px; }

/* Line-movement chart (Kalshi-style sparkline) inside a .move card,
   and the big-number line strip under the game hero: the live number
   leads, its movement since open rides beside it. */
.chartbox { margin-top: 12px; border-top: 1px solid #eee7d3; padding-top: 10px; }
.propchart { margin-top: 10px; border-top: 1px solid #eee7d3; padding-top: 8px; }

/* Hawk-eye line movement (owner direction, Dec 11, 2026): the
   current line as one big number over the full-width hero chart,
   with the latest recorded moves listed under it — everything
   readable in a single look, no squinting. */
.bignow { display:flex; align-items:baseline; gap:12px; flex-wrap:wrap;
  margin-top: 8px; }
.bignum { font-size: 34px; font-weight: 900; color:#16283f; line-height: 1.1; }
.bigdelta { font-size: 18px; font-weight: 900; color:#b97e00; }
.bigopen { font-size: 15px; font-weight: 700; color:#44586e; margin-top: 2px; }
.moves { margin-top: 12px; border-top: 1px solid #eee7d3; padding-top: 10px; }
.moveslab { font-size: 13px; font-weight: 900; letter-spacing:.12em;
  text-transform: uppercase; color:#0a7cff; margin-bottom: 6px; }
.moverow { display:flex; gap:12px; font-size: 16px; padding: 3px 0; }
.movewhen { font-weight: 800; color:#44586e; min-width: 86px; }
.movetext { font-weight: 800; color:#16283f; }
.movesnone { font-size: 15px; font-weight: 700; color:#44586e; }
.propnow { display:flex; align-items:baseline; gap:10px; flex-wrap:wrap;
  margin-bottom: 6px; }
.propnownum { font-size: 26px; font-weight: 900; color:#16283f; }
.linestrip { display:flex; gap:12px; margin-bottom: 14px; }
.linecell { flex:1; background:#ffffff; border:1px solid #e3dcc8;
  border-top: 4px solid #0a7cff; border-radius: 16px; padding: 12px 10px 10px;
  text-align:center; box-shadow: 0 2px 8px rgba(22,40,63,.07); }
.linecell-lab { font-size: 13px; font-weight: 900; letter-spacing:.12em;
  color:#0a7cff; text-transform: uppercase; }
.linecell-num { font-size: 32px; font-weight: 900; color:#16283f;
  line-height: 1.15; margin-top: 2px; }
.linecell-sub { font-size: 14px; font-weight: 700; color:#44586e; margin-top: 2px; }
.mvdir { color:#b97e00; font-weight: 900; }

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
  border-top: 4px solid #0a7cff; border-radius: 16px;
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

/* UFC event page — one glance: event, start times, every bout. */
.ufc-hero { text-align:center; background:#05070c; color:#ffffff;
  border-radius:16px; padding:24px 16px 20px; margin-top:18px;
  border-bottom:4px solid #ffc933; box-shadow:0 4px 18px rgba(22,40,63,.18); }
.ufc-kicker { color:#ffc933; font-size:14px; font-weight:900;
  letter-spacing:.18em; text-transform:uppercase; }
.ufc-name { font-size:clamp(28px,7vw,40px); font-weight:900; line-height:1.08;
  margin-top:6px; }
.ufc-venue { color:#b9d2ee; font-size:16px; font-weight:700; margin-top:8px; }
.ufc-times { display:flex; justify-content:center; gap:8px; flex-wrap:wrap;
  margin-top:16px; }
.ufc-times span { border:2px solid #ffc933; border-radius:999px;
  padding:7px 13px; font-size:14px; font-weight:900; color:#ffffff; }
.ufc-cover { background:#ffffff; border:1px solid #e3dcc8;
  border-left:5px solid #0a7cff; border-radius:14px; padding:14px 16px;
  margin-top:14px; font-size:16px; font-weight:700; color:#33475e; }
.ufc-cover a { color:#0a7cff; font-weight:900; }
.fightcard { background:#ffffff; border:1px solid #e3dcc8;
  border-top:4px solid #0a7cff; border-radius:16px; padding:16px 18px;
  margin-bottom:12px; box-shadow:0 2px 8px rgba(22,40,63,.07); }
.fightcard.live { border-top-color:#d92c2c; }
.fight-div { color:#0a7cff; font-size:13px; font-weight:900;
  letter-spacing:.1em; text-transform:uppercase; }
.fight-names { font-size:clamp(20px,5.4vw,25px); font-weight:900;
  line-height:1.2; margin-top:5px; }
.fight-names .vs { color:#b97e00; font-size:.72em; letter-spacing:.08em; }
.fight-meta { display:flex; justify-content:space-between; gap:10px;
  flex-wrap:wrap; margin-top:10px; color:#44586e; font-size:15px;
  font-weight:800; }
.fight-final { color:#14532d; }
.fight-result { margin-top:9px; color:#16283f; font-size:16px;
  font-weight:800; }
.fight-stats { margin-top:10px; border-top:1px solid #eee7d3;
  padding-top:9px; color:#33475e; font-size:15px; font-weight:700; }
.fight-stats div + div { margin-top:5px; }
.fight-stats b { color:#16283f; }

/* Clickable fight cards + the fight page (tale of the tape). */
.fightlink { display:block; color:inherit; text-decoration:none; }
.fight-prof { margin-top:6px; color:#44586e; font-size:15px;
  font-weight:700; }
.fight-prof b { color:#16283f; }
.fightsec { background:#ffffff; border:1px solid #e3dcc8;
  border-top:4px solid #0a7cff; border-radius:16px;
  padding:16px 18px; margin-top:12px;
  box-shadow:0 2px 8px rgba(22,40,63,.07); }
.fightsec h3 { font-size:21px; font-weight:900; margin:0; color:#16283f; }
.tape { width:100%; border-collapse:collapse; margin-top:10px; }
.tape th, .tape td { padding:8px 6px; text-align:center; }
.tape .tname { font-size:18px; font-weight:900; color:#16283f; }
.tape .tval { font-size:19px; font-weight:900; color:#16283f; }
.tape .tlab { color:#0a7cff; font-size:12px; font-weight:900;
  letter-spacing:.1em; text-transform:uppercase; }
.tape tr.rowline td, .tape tr.rowline th { border-top:1px solid #eee7d3; }
.champ-now { margin-top:10px; background:#fff6d8;
  border:2px solid #ffc933; border-radius:12px; padding:9px 12px;
  font-weight:900; color:#7a5200; font-size:16px; }
.champ-past { margin-top:8px; color:#44586e; font-weight:800;
  font-size:15px; }
.keylist { margin-top:12px; }
.keylist .klab { color:#0a7cff; font-size:13px; font-weight:900;
  letter-spacing:.1em; text-transform:uppercase; }
.keylist .krow { font-size:16px; font-weight:700; color:#33475e;
  margin-top:3px; }

/* Player props — game-page cards, one per player, whole card taps through
   to the player page. Hit bars are 10 segments: filled = overs. */
.propteam { font-size: 17px; font-weight: 900; letter-spacing:.05em;
  margin: 20px 2px 10px; color:#16283f; }
.propcard { display:block; background:#ffffff; border:1px solid #e3dcc8;
  border-left: 5px solid #0a7cff; border-radius: 16px;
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
.hittext { margin-top: 6px; font-size: 15px; font-weight: 800; color:#0070f0; }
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

/* Player page. */
.phead { text-align:center; background:#ffffff; border:1px solid #e3dcc8;
  border-top: 4px solid #0a7cff; border-radius: 16px;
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
.formlab { color:#44586e; font-size: 13px; font-weight: 800; letter-spacing:.12em;
  text-transform: uppercase; margin: 14px 0 8px; }
table.log td.winlab { color:#44586e; font-size: 13px; font-weight: 800;
  letter-spacing:.06em; text-transform: uppercase; }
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
/* Billboard (owner direction, Dec 16 2026): the owner's headline
   banner, set from /admin/billboard — bright gold, electric-blue
   headline type, on every page while a message is set. The cycle
   is paced by the small script in HEADER — NO SPEED READING: a
   short flash burst to grab the eye, then the message runs
   (sitting still if it fits; scrolling left at a slow walking
   pace only if it is wider than the bar), then a long still hold
   (10s base plus ~1s per 2-3 words) resting on the tail of the
   message — the expiry and the details — before the next burst.
   The bar's box never changes size, so nothing on the page
   shifts. */
.billboard { background: linear-gradient(180deg,#ffe066 0%,#ffc933 55%,#f5a300 100%);
  color:#0070f0; font-weight:900;
  font-size: clamp(20px, 4.6vw, 32px); line-height:1.22;
  letter-spacing:.01em; overflow:hidden;
  border-bottom: 3px solid #b97e00;
  display:flex; align-items:stretch; padding:0; }
/* AOBE Alert logo bookends (owner rule, Dec 16 2026 — on every
   board, not negotiable): the logo caps the BEGINNING and the END
   of the banner at its full height; the message lives fenced in
   the middle block and can never run under a cap. The caps are
   solid black (the logo's own ground), shrink proportionally on
   narrow screens, and never disappear. */
.billboard .bb-logo { background:#000; object-fit:contain;
  align-self:stretch; flex:0 1 auto;
  width: clamp(72px, 19vw, 190px); min-width:56px; }
/* Colorado flag caps (owner request, Dec 29 2026): the state flag
   sits at the very BEGINNING and END of the billboard, outside the
   Alert logo bookends, full banner height like the logos. If the
   asset is ever missing the img removes itself — the billboard
   must never break over a picture. */
.billboard .bb-in .bb-flag-in { height:.92em; width:auto;
  vertical-align:-.14em; margin-right:12px; }
.billboard .bb-flag { object-fit:contain; align-self:stretch;
  flex:0 1 auto; width: clamp(52px, 12vw, 118px); min-width:40px;
  padding: 6px 4px; }
.billboard .bb-mid { flex:1 1 auto; min-width:0; overflow:hidden;
  text-align:center; padding: 14px 10px; }
.billboard .bb-in { display:inline-block; white-space:nowrap;
  will-change: transform; }
.billboard.bb-run .bb-in {
  transform: translateX(calc(-1 * var(--bbshift, 0px)));
  transition: transform var(--bbdur, 6s) linear; }
.billboard.bb-flash { animation: bbflash 2.9s linear 1; }
/* Alert layer: an active AMBER / weather alert (or the alert
   test) takes the same gold board over with a red lead badge and
   a slightly quicker flash — same brand, unmistakably urgent. */
.billboard .bb-lead { background:#b00020; color:#ffffff;
  border-radius:6px; padding:1px 10px; margin-right:4px;
  white-space:nowrap; }
.billboard .bb-details { color:#0057c2; white-space:nowrap; }
.billboard.bb-amber, .billboard.bb-silver, .billboard.bb-weather, .billboard.bb-test,
.billboard.bb-district {
  border-bottom: 4px solid #b00020; }
.billboard.bb-amber.bb-flash, .billboard.bb-silver.bb-flash, .billboard.bb-weather.bb-flash,
.billboard.bb-test.bb-flash, .billboard.bb-district.bb-flash {
  animation-duration: 2.2s; }
@keyframes bbflash {
  0% { opacity:1; } 12% { opacity:.1; } 24% { opacity:1; }
  36% { opacity:.1; } 48% { opacity:1; } 60% { opacity:.1; }
  72% { opacity:1; } 84% { opacity:.1; } 96%, 100% { opacity:1; } }
@media (prefers-reduced-motion: reduce) {
  .billboard, .billboard .bb-in { animation: none; transition: none; } }
/* One menu on every page (owner direction, Dec 13 2026 restructure):
   Scores · Props · Hawk's Edge · My Ticket · Pro. Blue leads; the
   current page's item is filled. Same row, same order, everywhere. */
.mainnav { display:flex; flex-wrap:wrap; gap:8px; align-items:center;
  justify-content:center; padding: 12px 12px 2px; }
.mainnav a { display:inline-block; padding: 9px 16px; border-radius: 999px;
  border: 2px solid #0090f0; color:#0070f0; background:#ffffff;
  font-size: 16px; font-weight: 800; white-space: nowrap; }
.mainnav a.on { color:#ffffff;
  background: linear-gradient(180deg,#00a0f0 0%,#0090f0 45%,#0070f0 100%);
  box-shadow: 0 2px 8px rgba(0,112,240,.4); }
/* Chat Room button stands out from the row (owner direction, Dec 21 2026):
   gold fill, dark letters, same pill shape. */
.mainnav a.chatbtn { color:#16283f; border-color:#f5a300;
  background: linear-gradient(180deg,#ffe066 0%,#ffc933 45%,#f5a300 100%);
  box-shadow: 0 2px 8px rgba(245,163,0,.45); }
.mainnav a.chatbtn.on { color:#16283f;
  background: linear-gradient(180deg,#ffd94d 0%,#ffb700 45%,#e09400 100%);
  box-shadow: 0 2px 10px rgba(245,163,0,.65); }
.probtn { display:inline-block; padding: 9px 18px; border-radius: 999px;
  font-weight: 900; letter-spacing:.04em; color:#ffffff !important;
  background: linear-gradient(180deg,#00a0f0 0%,#0090f0 45%,#0070f0 100%);
  box-shadow: 0 2px 8px rgba(0,112,240,.4); }
/* Inside the founding box the buttons stay gold: gold is the
   founding accent (and a blue button would vanish on blue). */
.founding .probtn { color:#16283f !important;
  background: linear-gradient(180deg,#ffe066 0%,#ffc933 45%,#f5a300 100%);
  box-shadow: 0 2px 8px rgba(245,163,0,.45); }
.probtn.big { display:block; text-align:center; font-size: 19px;
  padding: 15px 18px; margin-top: 12px; }
.protag { display:inline-block; font-size: 12px; font-weight: 900;
  letter-spacing:.1em; color:#16283f; border-radius: 6px; padding: 2px 7px;
  vertical-align: middle; margin-left: 8px;
  background: linear-gradient(180deg,#ffe066,#ffc933 55%,#f5a300); }
.sponsorbox { background:#ffffff; border:2px dashed #b9c9d8; border-radius:16px;
  padding:18px 16px; text-align:center; margin:18px 0; }
.sponsorbox .sponsorbox-tag { font-size:11px; font-weight:900; letter-spacing:.25em;
  color:#7d93a8; margin:0 0 6px; }
.sponsorbox .sponsorbox-pitch { color:#44586e; margin:0; }
.sponsorbox .sponsorbox-pitch a { color:#0070f0; font-weight:800; }
.locked { background:#ffffff; border:2px dashed #d8cfae; border-radius:16px;
  padding: 18px 16px; text-align:center; box-shadow: 0 2px 8px rgba(22,40,63,.06); }
.locked .big { font-size: 19px; font-weight: 900; color:#16283f; }
.locked p { color:#44586e; margin-top: 6px; }
.vsgrid { display:grid; grid-template-columns: 1fr 1fr; gap: 12px; }
@media (max-width: 560px) { .vsgrid { grid-template-columns: 1fr; } }
.vscard { background:#ffffff; border:1px solid #e3dcc8; border-radius:16px;
  padding: 16px; box-shadow: 0 2px 8px rgba(22,40,63,.07); }
.vscard.pro { border: 3px solid #0a7cff; }
.vscard h4 { font-size: 18px; font-weight: 900; margin-bottom: 8px; }
.vscard ul { list-style: none; }
.vscard li { padding: 5px 0 5px 24px; position: relative; font-size: 16px; }
.vscard li::before { content: "✓"; position: absolute; left: 2px;
  color:#0a7cff; font-weight: 900; }
.vscard li.no::before { content: "—"; color:#b9ac7f; }
.founding { background: linear-gradient(180deg,#00a0f0 0%,#0070f0 100%);
  border: 4px solid #ffc933; border-radius:16px;
  padding: 20px 18px; margin-bottom: 16px; text-align:center;
  box-shadow: 0 4px 18px rgba(0,128,240,.45); }
.founding h3 { font-size: 23px; font-weight: 900; letter-spacing:.02em;
  color:#ffd34d; margin-bottom: 8px; }
.founding p { font-size: 17px; color:#ffffff; line-height: 1.5; }
.founding b { color:#ffd34d; }
.founding .spots { font-size: 14px; color:#d6e9ff; font-weight: 700;
  margin-top: 12px; }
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

/* My Ticket — the Pro parlay planning ticket. The OVER / UNDER
   buttons are the big tap targets; the ticket page reuses
   .move/.propteam so it reads like the rest. */
.slipadd { margin-top: 10px; }
.betrow { display: flex; gap: 10px; margin-top: 10px; }
.betrow form { flex: 1; margin: 0; }
.betbtn { width: 100%; min-height: 52px; padding: 10px 8px;
  border-radius: 12px; cursor: pointer; font-size: 17px;
  font-weight: 900; letter-spacing: .03em; }
.betbtn.over { background: #0a7cff; border: 2px solid #0a7cff;
  color: #ffffff; }
.betbtn.under { background: #ffffff; border: 2px solid #16283f;
  color: #16283f; }
.betbtn:active { filter: brightness(.93); }
.legnum { color: #0070f0; font-weight: 900; }
.slipitem .track { color: #14532d; }
.wasline { color: #b97e00; font-weight: 800; font-size: 14px;
  margin-left: 8px; white-space: nowrap; }
.slipbtn { display:inline-flex; align-items:center; min-height: 44px;
  padding: 8px 16px; border-radius: 999px; cursor: pointer;
  background:#ffffff; border: 2px solid #0a7cff; color:#0a7cff;
  font-size: 15px; font-weight: 900; letter-spacing:.03em; }
.slipbtn:active { background:#eaf3ff; }
.slipbtn.gold { border-color:#0070f0; color:#ffffff;
  background: linear-gradient(180deg,#00a0f0 0%,#0090f0 45%,#0070f0 100%); }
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

/* Build 1-5 (Dec 13, 2026): props board, Hawk's Edge, trial,
   account, ticket summary. Same palette law: blue leads, gold
   only accents. */
.ranknum { display:inline-block; min-width: 34px; text-align:center;
  background: linear-gradient(180deg,#00a0f0,#0070f0); color:#ffffff;
  border-radius: 10px; font-weight: 900; font-size: 17px;
  padding: 3px 0; margin-right: 8px; vertical-align: middle; }
.edgerow { display:flex; gap:12px; align-items:center; }
.edgepct { flex: 0 0 auto; text-align:center; min-width: 86px; }
.edgepct .n { font-size: 30px; font-weight: 900; color:#0070f0;
  line-height: 1.05; }
.edgepct .d { font-size: 13px; font-weight: 900; letter-spacing:.08em;
  text-transform: uppercase; color:#44586e; }
.edgefacts { flex: 1; min-width: 0; }
.edgefacts .t { font-size: 19px; font-weight: 900; }
.edgefacts .s { color:#33475e; font-size: 15px; font-weight: 700;
  margin-top: 2px; }
.trialbox { background:#ffffff; border:1px solid #e3dcc8;
  border-top: 4px solid #0a7cff; border-radius:16px;
  padding: 18px 16px; margin-top: 16px;
  box-shadow: 0 2px 8px rgba(22,40,63,.07); }
.trialbox h3 { font-size: 22px; font-weight: 900; }
.trialbox ul { list-style: none; margin-top: 10px; }
.trialbox li { padding: 5px 0 5px 24px; position: relative;
  font-size: 16px; }
.trialbox li::before { content: "✓"; position: absolute; left: 2px;
  color:#0a7cff; font-weight: 900; }
.ticksum { border-radius: 16px; padding: 14px 16px; margin-bottom: 14px;
  background:#ffffff; border:1px solid #e3dcc8;
  border-left: 6px solid #0a7cff;
  box-shadow: 0 2px 8px rgba(22,40,63,.07); }
.ticksum .v { font-size: 20px; font-weight: 900; }
.ticksum .c { color:#44586e; font-weight: 700; font-size: 15px;
  margin-top: 3px; }
.ticksum.win { border-left-color: #2e7d4f; }
.ticksum.bust { border-left-color: #c62828; }
.ticksum.behind { border-left-color: #e07b00; }
.edgehero { margin-top: 14px; border-radius: 16px; overflow: hidden;
  border: 1px solid #e3dcc8; box-shadow: 0 4px 18px rgba(22,40,63,.14);
  line-height: 0; }
.edgehero img { width: 100%; height: auto; display: block; }

/* Tip jar (Dec 31, 2026, Plan B — Randy's design: big bright blue sign,
   gold letters, gold shine sweep, right under the nav buttons, nearly
   full width, sponsorship-box size. Note sits below the sign.) */
.tipjar { position: relative; overflow: hidden; margin: 14px 10px 0;
  background: linear-gradient(180deg, #0a4fd6, #062a8c);
  border: 4px solid #d4af37; border-radius: 18px;
  box-shadow: 0 6px 22px rgba(22,40,63,.28);
  display: flex; align-items: center; gap: 20px; padding: 18px 24px; }
.tipjar::after { content: ""; position: absolute; top: -25%; bottom: -25%;
  width: 130px; left: -180px; pointer-events: none;
  background: linear-gradient(100deg, transparent, rgba(255,240,180,.38), transparent);
  transform: skewX(-18deg); animation: tjshine 4.6s ease-in-out infinite; }
@keyframes tjshine { 0% { left: -180px; } 55% { left: 108%; } 100% { left: 108%; } }
.tipjar .tj-emblem { height: 112px; width: auto; flex: 0 0 auto; }
.tipjar .tj-main { flex: 1 1 auto; text-align: center; }
.tipjar .tj-head { font-family: Georgia, 'Times New Roman', serif;
  font-weight: 900; font-size: clamp(30px, 5.4vw, 56px); letter-spacing: 1px;
  line-height: 1.05;
  background: linear-gradient(180deg, #f7dc8a, #d4af37 55%, #9a7414);
  -webkit-background-clip: text; background-clip: text; color: transparent; }
.tipjar .tj-sub { color: #ffedb5; font-weight: 800;
  font-size: clamp(17px, 2.6vw, 26px); margin-top: 4px; }
.tipjar .tj-small { color: #f5d76e; font-weight: 700;
  font-size: clamp(13px, 1.9vw, 17px); margin-top: 2px; }
.tipjar .tj-btns { margin-top: 12px; display: flex; flex-wrap: wrap;
  gap: 10px; justify-content: center; }
.tipjar .tj-btns a { background: linear-gradient(180deg, #f7dc8a, #e9c860);
  color: #072b82; font-weight: 900; font-size: 20px; text-decoration: none;
  padding: 11px 20px; border-radius: 12px; border: 2px solid #92700f;
  box-shadow: 0 2px 6px rgba(0,0,0,.25); }
.tipjar .tj-btns a:active { transform: translateY(1px); }
.tj-note { margin: 8px 14px 0; text-align: center; color: #44586e;
  font-size: 15px; font-weight: 600; }
@media (max-width: 640px) { .tipjar .tj-emblem { height: 76px; }
  .tipjar { padding: 14px 12px; gap: 12px; } }
"""

HEADER = """
<div class="brandband">
  <img src="{{ url_for('static', filename='logo.png') }}" alt="AOBE Stats">
  <div class="tagline">Educated bets, not educated guesses.</div>
  <div class="mathline">The law of averages is real. Trust the math. Before you bet.</div>
  <div class="sub">Hawks don't guess. They see.</div>
  <div class="sub">Hawk vision: every stat that decides the game, in one glance.</div>
  <div class="sub">Live football, basketball, hockey and soccer stats — baseball and more coming soon</div>
</div>
<nav class="mainnav">
  <a class="{{ 'on' if request.path == '/' or request.path.startswith('/game') or request.path.startswith('/fight') else '' }}" href="{{ url_for('home') }}">Scores</a>
  <a class="{{ 'on' if request.path.startswith('/props') or request.path.startswith('/player') else '' }}" href="{{ url_for('props_board') }}">Props</a>
  <a class="{{ 'on' if request.path == '/edge' else '' }}" href="{{ url_for('hawks_edge') }}">Hawk's Edge</a>
  <a class="{{ 'on' if request.path == '/baseball' else '' }}" href="{{ url_for('baseball_page') }}">Baseball</a>
  <a class="chatbtn {{ 'on' if request.path == '/chat' else '' }}" href="{{ url_for('chat_page') }}">Chat Room</a>
  <a class="{{ 'on' if request.path in ('/slip', '/ticket') else '' }}" href="{{ url_for('slip_page') if viewer_pro else url_for('pro_page') }}">My Ticket</a>
  <a class="{{ 'on' if request.path == '/pro' else '' }}" href="{{ url_for('pro_page') }}">{% if paywall_on %}Pro{% else %}Advertise{% endif %}</a>
  <a class="{{ 'on' if request.path == '/sponsors' else '' }}" href="{{ url_for('sponsors_page') }}">Sponsors</a>
  <span class="footlogo"><img src="{{ url_for('static', filename='emblem-gold.png') }}" alt="AOBE"></span>
</nav>
<div class="tipjar">
  <img class="tj-emblem" src="{{ url_for('static', filename='emblem-gold.png') }}" alt="AOBE">
  <div class="tj-main">
    <div class="tj-head">KEEP STATS FREE</div>
    <div class="tj-sub">Drop a tip in the jar</div>
    <div class="tj-small">One time. Not a subscription. No strings.</div>
    <div class="tj-btns">
      <a href="https://buy.stripe.com/aFacN5d6m4lcfFg20S0gw0p" target="_blank" rel="noopener">$1</a>
      <a href="https://buy.stripe.com/14A7sLaYe6tk9gSgVM0gw0q" target="_blank" rel="noopener">$5</a>
      <a href="https://buy.stripe.com/cNiaEX0jA04Wct47lc0gw0r" target="_blank" rel="noopener">$10</a>
      <a href="https://buy.stripe.com/3cIcN53vMg3U8cOeNE0gw0s" target="_blank" rel="noopener">$25</a>
      <a href="https://buy.stripe.com/4gM14n1nE3h878K0WO0gw0t" target="_blank" rel="noopener">$50</a>
      <a href="https://buy.stripe.com/4gM4gz8Q62d4akW7lc0gw0u" target="_blank" rel="noopener">$100</a>
      <a href="https://buy.stripe.com/00w14n2rIaJA0Km0WO0gw0v" target="_blank" rel="noopener">Other</a>
    </div>
  </div>
</div>
<div class="tj-note">AOBE Stats is free for everybody &mdash; every score, every stat, no paywall. Every dollar goes to keeping this place live and free for the next person, too. Thank you. &mdash; Randy</div>
<div class="acctbar">
  {% if user %}
    <span>Signed in{% if user.pro %} · <b style="color:#0070f0">PRO</b>{% endif %}</span>
    {% if paywall_on and not user.pro %}<a class="probtn" href="{{ url_for('pro_page') }}">GO PRO</a>{% endif %}
    <a href="{{ url_for('account_page') }}">Account</a>
    <a href="{{ url_for('logout') }}">Sign out</a>
  {% else %}
    <a href="{{ url_for('login') }}">Sign in</a>
    {% if paywall_on %}<a class="probtn" href="{{ url_for('pro_page') }}">GO PRO</a>{% else %}<a href="{{ url_for('pro_page') }}">Advertise</a>{% endif %}
    <a href="{{ url_for('signup') }}">Create free account</a>
  {% endif %}
</div>
{% if billboard %}
<div class="billboard{% if billboard_kind %} bb-{{ billboard_kind }}{% endif %}" data-bb-kind="{{ billboard_kind }}" data-bb-tone="{{ 'on' if billboard_tone else 'off' }}"><img class="bb-flag" src="/colorado-flag.png" alt="Colorado" onerror="this.remove()">{% if billboard_logo %}<img class="bb-logo" src="/aobe-alert-logo.webp" alt="AOBE Alert" onerror="this.remove()">{% endif %}<span class="bb-mid"><span class="bb-in"><img class="bb-flag-in" src="/colorado-flag.png" alt="Colorado" onerror="this.remove()">{% if billboard_lead %}<span class="bb-lead">{{ billboard_lead }}</span> {% endif %}{{ billboard }}{% if billboard_url %} <a class="bb-details" href="{{ billboard_url }}" target="_blank" rel="noopener">Details</a>{% endif %}</span></span>{% if billboard_logo %}<img class="bb-logo" src="/aobe-alert-logo.webp" alt="" aria-hidden="true" onerror="this.remove()">{% endif %}<img class="bb-flag" src="/colorado-flag.png" alt="" aria-hidden="true" onerror="this.remove()"></div>
<script>
(function(){var b=document.querySelector('.billboard');if(!b)return;
var i=b.querySelector('.bb-in');if(!i)return;
var m=b.querySelector('.bb-mid');
function bbToneShouldPlay(kind,toneOn){return kind==="test"||(!!toneOn&&(kind==="amber"||kind==="silver"||kind==="weather"||kind==="district"));}
var bbCtx=null,bbArmed=false;
function bbArmTone(){try{var AC=window.AudioContext||window.webkitAudioContext;
if(!AC)return;if(!bbCtx){bbCtx=new AC();}
if(bbCtx.state==="suspended"){bbCtx.resume();}
if(bbCtx.state==="running"){bbArmed=true;}}catch(e){}}
if(window.addEventListener){["pointerdown","keydown","touchstart"].forEach(
function(ev){window.addEventListener(ev,bbArmTone,{passive:true});});}
function bbPlayTone(){if(!bbArmed||!bbCtx||bbCtx.state!=="running")return;
try{var t0=bbCtx.currentTime+0.02;var step=0.2;
for(var k=0;k<10;k++){var f=(k%2===0)?660:880;var s=t0+k*step;
[1,1.012].forEach(function(mul,idx){var o=bbCtx.createOscillator();
var g=bbCtx.createGain();o.type="sawtooth";o.frequency.value=f*mul;
g.gain.setValueAtTime(0.0001,s);
g.gain.exponentialRampToValueAtTime(idx===0?0.20:0.10,s+0.015);
g.gain.exponentialRampToValueAtTime(0.0001,s+step-0.02);
o.connect(g);g.connect(bbCtx.destination);
o.start(s);o.stop(s+step);});}}catch(e){}}
if(bbToneShouldPlay(b.getAttribute("data-bb-kind"),
b.getAttribute("data-bb-tone")==="on")){bbPlayTone();}
/* Rotation (Dec 20, 2026) — the canonical billboard cycle.
When several weather warnings are active at once, the sign
cycles through EVERY one of them back-to-back: flash in, run,
hold long enough to read (the same per-alert hold math as
always), then the next — so no active warning is missed.
BB_Q is the display queue the server rendered (the same items
/billboard.json publishes as "alerts"). District, test and
AMBER are always a one-item queue: each owns the sign outright
and is never rotated away from, exactly as before. A one-item
queue runs the original cycle unchanged.
The queue is re-polled every 60 seconds. A change of KIND at
the head of the queue — an AMBER or a test appearing, alerts
arriving or clearing — takes over at once. A change inside
the weather rotation is adopted at the end of the current
alert's hold, and the cycle then continues IN ORDER from the
current position — the position is a plain index, never a
text match, so a poll can never restart the sequence at the
first alert or yank an alert off the sign mid-read. The
position advances by one at the end of each alert's own
flash + run + hold, driven by the phase chain itself: flash
hands to run, run hands to hold, hold hands to the next
alert — and exactly one phase is ever pending at a time, so
the chain can never cancel its own next step. (An earlier
wall-clock build scheduled its own re-entry alongside the
flash phase; the second timer invalidated the first, the
run phase never fired, and the sign looped in flash.) The
pages no longer reload under the sign: live scores refresh
in place — the board region is re-fetched and swapped in,
the page itself never reloads — so every warning's flash,
full run and hold play uninterrupted, start to finish, in
list order, on every page that carries the sign. Under reduced-motion the queue still rotates, but
without the flash or the run: content swaps on the same hold
schedule. (The hosted-sign embeds on the other AOBE sites
carry copies of this script; they read the same payload.)
Every item's text carries the alert's own details behind
its headline — the areas and the expected conditions for a
weather warning, the full issued description for an AMBER
alert — and the hold rests on the END of the run, where the
tail sits (expiry, issuing office, details), so the whole
warning is readable start to finish on every cycle: flash,
full run at a walking pace (39 px/s — the owner's "a hair
faster", Dec 20, 2026), then the hold on the tail, then the
next warning. The phase chain is self-healing: a 1-second
watchdog re-fires any phase whose timer was throttled or
frozen by the browser (background or idle tabs, TV and
kiosk browsers, headless checks) — the rescue lands within
a couple of seconds of the due time, so a throttled timer
can never leave the sign sitting frozen between phases;
each phase still fires exactly once. A poll whose
payload is materially unchanged is a complete no-op for the
display, and a text-only payload never collapses a live
multi-alert rotation into a one-item queue. */
var BB_Q={{ billboard_alerts|tojson }};
if(!BB_Q||!BB_Q.length){BB_Q=[{kind:b.getAttribute("data-bb-kind")||"",
lead:"",text:(i.textContent||"").trim(),url:""}];}
var reduced=!!(window.matchMedia&&
matchMedia('(prefers-reduced-motion: reduce)').matches);
var qi=0,timers=[],pendingQ=null,shift=0,dur=0,hold=0,shown=null;
var phaseDue=0,phaseNext=null,phaseToken=0;
function later(fn,ms){var tk=++phaseToken;phaseNext=fn;
phaseDue=Date.now()+ms;
timers.push(setTimeout(function(){if(tk===phaseToken){
phaseNext=null;fn();}},ms));}
function bbWatchdog(){if(phaseNext&&Date.now()>phaseDue+1200){
var fn=phaseNext;phaseNext=null;phaseToken++;fn();}}
setInterval(bbWatchdog,1000);
function clearTimers(){for(var k=0;k<timers.length;k++)clearTimeout(timers[k]);timers=[];phaseNext=null;phaseToken++;}
function sig(q){var s=[];for(var k=0;k<q.length;k++){s.push(q[k].kind+"|"+q[k].text);}return s.join("||");}
function measure(){var words=(i.textContent||'').trim().split(/\\s+/).filter(Boolean).length;
hold=10000+Math.round(words/2.5)*1000;shift=0;dur=0;
var over=i.offsetWidth-((m?m.clientWidth:b.clientWidth)-20);
if(over>0){shift=over+10;dur=Math.max(4000,Math.round(shift/39)*1000);
(m||b).style.textAlign='left';
b.style.setProperty('--bbshift',shift+'px');
b.style.setProperty('--bbdur',(dur/1000)+'s');}
else{(m||b).style.textAlign='';b.style.removeProperty('--bbshift');
b.style.removeProperty('--bbdur');}}
function applyItem(it){b.className="billboard"+(it.kind?" bb-"+it.kind:"");
b.setAttribute("data-bb-kind",it.kind||"");
i.textContent="";
if(it.lead){var s=document.createElement("span");s.className="bb-lead";
s.textContent=it.lead;i.appendChild(s);
i.appendChild(document.createTextNode(" "+it.text));}
else{i.appendChild(document.createTextNode(it.text));}
if(it.url){i.appendChild(document.createTextNode(" "));
var a=document.createElement("a");a.className="bb-details";
a.href=it.url;a.target="_blank";a.rel="noopener";
a.textContent="Details";i.appendChild(a);}
b.classList.remove("bb-run");b.classList.remove("bb-flash");
shown=it;
measure();}
function settle(){b.classList.remove('bb-flash');b.classList.remove('bb-run');}
function stepFlash(){if(reduced){settle();later(stepAdvance,hold);return;}
b.classList.remove('bb-run');void b.offsetWidth;
b.classList.add('bb-flash');
/* The wait matches the flash the CSS actually runs — 2.2s
for the alert kinds, 2.9s for the owner's message — so the
scroll starts the moment the flash ends, no dead air. */
later(stepRun,b.getAttribute("data-bb-kind")?2200:2900);}
function stepRun(){b.classList.remove('bb-flash');
if(shift>0){void b.offsetWidth;b.classList.add('bb-run');
later(stepHold,dur);}else{later(stepHold,0);}}
function stepHold(){/* The run's end position is KEPT for the
whole hold: the sign rests on the TAIL of the warning — the
expiry, the issuing office, the details the run just carried
across — instead of snapping back to the head the instant
the scroll finishes. (The snap-back read as a fresh pop-up
that then sat frozen until the next flash, and the tail was
never on screen long enough to read.) The next item's
render resets the position as its own flash begins. */
later(stepAdvance,hold);}
function stepAdvance(){
if(pendingQ){BB_Q=pendingQ;pendingQ=null;}
qi=(qi+1)%BB_Q.length;playCurrent();}
function playCurrent(){var it=BB_Q[qi];
if(it!==shown){
if(bbToneShouldPlay(it.kind,b.getAttribute("data-bb-tone")==="on")){bbPlayTone();}
applyItem(it);}
if(BB_Q.length<2&&reduced){settle();return;}
stepFlash();}
function toItem(a){var kind=(a.state==="message")?"":(a.state||"");
var lead=a.lead||"";var text=a.text||"";
if(lead&&text.indexOf(lead+" ")===0){text=text.slice(lead.length+1);}
return {kind:kind,lead:lead,text:text,url:a.url||""};}
function poll(){try{fetch("/billboard.json").then(function(r){return r.json();})
.then(function(d){if(!d)return;
if(typeof d.tone==="boolean"){b.setAttribute("data-bb-tone",d.tone?"on":"off");}
var nq=null;
if(d.alerts&&d.alerts.length){nq=[];for(var k=0;k<d.alerts.length;k++){nq.push(toItem(d.alerts[k]));}}
else if(d.text){nq=[{kind:(d.state==="message")?"":(d.state||""),lead:"",text:d.text,url:""}];}
if(!nq||sig(nq)===sig(BB_Q))return;
if(nq.length===1&&BB_Q.length>1&&nq[0].kind===BB_Q[qi].kind)return;
if(nq[0].kind!==BB_Q[qi].kind){
BB_Q=nq;pendingQ=null;clearTimers();qi=0;playCurrent();}
else{pendingQ=nq;}}).catch(function(){});}catch(e){}}
shown=BB_Q[0];
measure();
playCurrent();
setInterval(poll,60000);
})();
</script>
{% endif %}
{% if push_enabled %}
<div class="bb-push" id="bb-push" hidden style="background:#101c2c; color:#f3e9cf; padding:10px 14px; text-align:center; border-bottom:3px solid #c9a227;">
  <button type="button" id="bb-push-btn" style="background:#c9a227; color:#101c2c; font-weight:800; font-size:16px; padding:9px 16px; border:0; border-radius:6px; cursor:pointer;">Get weather &amp; AMBER alerts on your phone</button>
  {% if push_units %}
  <div style="margin-top:8px;">
    <label for="bb-push-unit" style="font-size:14px; font-weight:700;">Your school / building:</label>
    <select id="bb-push-unit" style="font-size:15px; padding:7px 10px; border-radius:6px; border:0; max-width:90%;">
      <option value="">Pick your school or building</option>
      {% for u in push_units %}<option value="{{ u }}">{{ u }}</option>{% endfor %}
    </select>
    <div style="font-size:12.5px; margin-top:4px;">Weather and AMBER alerts go to everybody. Your pick matters only if YOUR building has an emergency — it tells us which phones are in that building.</div>
  </div>
  {% endif %}
  <div id="bb-push-note" style="margin-top:6px; font-size:13.5px; line-height:1.45;">Free. No app to install, no password. Alerts arrive with sound and vibration — on purpose. There is no mute button in AOBE Alert: these are life-safety warnings.</div>
</div>
<script>
(function(){
var box=document.getElementById('bb-push');if(!box)return;
var btn=document.getElementById('bb-push-btn');
var note=document.getElementById('bb-push-note');
var ios=/iphone|ipad|ipod/i.test(navigator.userAgent||"");
var standalone=(window.navigator.standalone===true)||(window.matchMedia&&window.matchMedia("(display-mode: standalone)").matches);
if(ios&&!standalone){
  /* iPhone/iPad: Apple allows web push only inside a Home
     Screen web app — say so plainly and give the steps. */
  btn.style.display="none";
  note.textContent="On iPhone: tap the Share button, then \u201cAdd to Home Screen\u201d, then open this site from that new icon and tap the alert button there. That is how Apple lets a website send alerts to your phone.";
  box.hidden=false;return;
}
if(!("serviceWorker" in navigator)||!("PushManager" in window)||!("Notification" in window)){return;}
box.hidden=false;
function urlB64ToUint8Array(b64){var pad="=".repeat((4-b64.length%4)%4);var raw=atob((b64+pad).replace(/-/g,"+").replace(/_/g,"/"));var arr=new Uint8Array(raw.length);for(var i=0;i<raw.length;i++){arr[i]=raw.charCodeAt(i);}return arr;}
function pickedUnit(){var sel=document.getElementById('bb-push-unit');return sel?sel.value:"";}
function postSub(sub){var body=sub.toJSON();var u=pickedUnit();if(u){body.unit=u;}return fetch("/alert-push/subscribe",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(body)});}
function markOn(){btn.textContent="Weather & AMBER alerts are ON for this phone";note.textContent="You are set. Alerts will arrive with sound and vibration — there is no mute in AOBE Alert, on purpose. (Only your phone\u2019s own settings can silence your phone.) Tap the button any time to re-check the connection.";}
navigator.serviceWorker.getRegistration("/").then(function(reg){return reg?reg.pushManager.getSubscription():null;}).then(function(sub){if(sub){markOn();postSub(sub).catch(function(){});}}).catch(function(){});
btn.addEventListener("click",function(){
  var sel=document.getElementById('bb-push-unit');
  if(sel&&!sel.value){note.textContent="First pick your school or building above — that tells us which building you are in if there is ever an emergency there.";sel.focus();return;}
  Notification.requestPermission().then(function(perm){
    if(perm!=="granted"){note.textContent="The phone did not allow alerts. AOBE Alert cannot switch them on from here — allow notifications for this site in the browser\u2019s site settings, then tap again.";return;}
    navigator.serviceWorker.register("/alert-push/sw.js",{scope:"/"})
    .then(function(reg){return fetch("/alert-push/vapid-key").then(function(r){return r.json();}).then(function(k){return reg.pushManager.subscribe({userVisibleOnly:true,applicationServerKey:urlB64ToUint8Array(k.publicKey)});});})
    .then(function(sub){return postSub(sub);})
    .then(function(){markOn();})
    .catch(function(){note.textContent="Something went wrong signing this phone up. Give it a moment and tap again.";});
  });
});
})();
</script>
{% endif %}
<script>
(function(){var s=window.BB_LIVE;if(!s)return;
function swap(){var box=document.getElementById('bb-board');if(!box)return;
var vid=box.querySelector('video');if(vid&&!vid.paused&&!vid.ended)return;
var url=location.pathname+location.search+
(location.search?'&':'?')+'fragment=board';
fetch(url,{cache:'no-store'}).then(function(r){return r.ok?r.text():null;})
.then(function(t){if(t===null)return;
if(t.replace(/^\s+/,'').indexOf('<!--bb-board-->')!==0)return;
box.innerHTML=t;}).catch(function(){});}
setInterval(swap,s*1000);})();
</script>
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
  <div style="background:linear-gradient(180deg,#00a0f0 0%,#0070f0 100%); border:2px solid #ffc933; border-radius:14px; padding:16px; text-align:center; margin-bottom:16px;">
    <p style="font-size:19px; font-weight:900; color:#ffffff; margin:0 0 6px;">Questions? Need to cancel?</p>
    <p style="font-size:16px; color:#ffffff; margin:0;">Email us at</p>
    <p style="margin:2px 0 6px;"><a href="mailto:aobeinc.27@gmail.com" style="color:#ffd34d; font-weight:800; font-size:20px;">aobeinc.27@gmail.com</a></p>
    <p style="font-size:17px; color:#ffffff; margin:0;">We take care of it fast.</p>
  </div>
  <p style="text-align:center; font-weight:800; letter-spacing:.08em; color:#0a7cff; margin-bottom:10px;">HAWKS DON'T GUESS. THEY SEE.</p>
  <p style="text-align:center; margin-bottom:10px;"><a href="{{ url_for('store_go', key='home') }}" target="_blank" rel="noopener" style="color:#0a7cff; font-weight:900; font-size:17px; letter-spacing:.04em;">AOBE STATS GEAR — CUPS, HATS &amp; SHIRTS</a></p>
  <div class="sponsorcredit">
    <img src="{{ url_for('static', filename='aobe-inc-logo.png') }}" alt="AOBE Inc.">
    <div class="sponsortext">Sponsored by AOBE Inc.</div>
  </div>
  <p><b>For information only.</b> The statistics shown here are facts about
  games already played or in progress, published for information and
  entertainment. No statistic, line, or trend on this site is a guarantee
  of any betting outcome, and nothing here is gambling advice.</p>
  <p style="margin-top:8px">AOBE™ Stats is not a sportsbook and takes no
  wagers. If gambling stops being fun, help is free and confidential:
  call or text 1-800-GAMBLER.</p>
</footer>
"""

STORE_AD = """
<style>
@keyframes doorflash { from { opacity:.15; transform:scale(.82);} to { opacity:1; transform:scale(1.12);} }
.doorarrow { color:#ffc933; font-size:clamp(30px,7vw,52px); font-weight:900; line-height:1; text-shadow:0 0 14px rgba(255,201,51,.95), 0 0 34px rgba(255,201,51,.55); animation:doorflash .55s ease-in-out infinite alternate; flex:0 0 auto; }
.doorarrow.flip { transform:scaleX(-1); animation-name:doorflashflip; }
@keyframes doorflashflip { from { opacity:.15; transform:scaleX(-1) scale(.82);} to { opacity:1; transform:scaleX(-1) scale(1.12);} }
@media (prefers-reduced-motion: reduce) { .doorarrow { animation:none; } }
</style>
<div style="background:#16283f; border:3px solid #ffc933; border-radius:16px; padding:20px 16px; text-align:center; margin:26px 0 6px;">
  <div style="display:flex; align-items:center; justify-content:center; gap:6px; margin:0 0 14px;">
    <span class="doorarrow" aria-hidden="true">&#10148;</span>
    <a href="{{ url_for('store_go', key='home') }}" target="_blank" rel="noopener" style="flex:1 1 auto; max-width:640px; min-width:0;"><img src="{{ url_for('static', filename='store-door.jpg') }}" alt="The AOBE Shop — shop now" style="width:100%; border-radius:12px; display:block; border:2px solid #ffc933;"></a>
    <span class="doorarrow flip" aria-hidden="true">&#10148;</span>
  </div>
  <div style="display:flex; gap:10px; justify-content:center; flex-wrap:wrap; margin-bottom:14px;">
    <a href="{{ url_for('store_go', key='hoodie') }}" target="_blank" rel="noopener" style="flex:0 1 190px; width:31%; min-width:96px;"><img src="{{ url_for('static', filename='store-ad-hoodie.jpg') }}" alt="AOBE Stats hoodie" style="width:100%; border-radius:10px; display:block;"></a>
    <a href="{{ url_for('store_go', key='badge') }}" target="_blank" rel="noopener" style="flex:0 1 190px; width:31%; min-width:96px;"><img src="{{ url_for('static', filename='store-ad-badge.jpg') }}" alt="AOBE Publishing badge hoodie" style="width:100%; border-radius:10px; display:block;"></a>
    <a href="{{ url_for('store_go', key='mug') }}" target="_blank" rel="noopener" style="flex:0 1 190px; width:31%; min-width:96px;"><img src="{{ url_for('static', filename='store-ad-mug.jpg') }}" alt="Fishing mug" style="width:100%; border-radius:10px; display:block;"></a>
  </div>
  <p style="color:#ffffff; font-size:16px; margin:0 0 14px;">Hoodies, tees, cups, hats and more — over 1,000 designs, printed when you order.</p>
  <p style="margin:0;"><a href="{{ url_for('store_go', key='home') }}" target="_blank" rel="noopener" style="background:#ffc933; color:#16283f; font-weight:900; font-size:19px; padding:12px 30px; border-radius:10px; text-decoration:none; display:inline-block; letter-spacing:.03em;">SHOP THE STORE</a></p>
</div>
"""

HOME_AD = """<div class="sponsorbox" data-slot="home-1" style="border-style:solid; border-color:#ffc933; background:#fffdf4;">
  <p class="sponsorbox-tag">SPONSORED</p>
    <p style="margin:0 0 6px;"><video controls preload="metadata" playsinline poster="{{ url_for('static', filename='buggy-commercial-poster.jpg') }}" style="width:100%; max-width:660px; display:block; margin:0 auto; border-radius:10px;"><source src="{{ url_for('static', filename='buggy-commercial.mp4') }}" type="video/mp4"></video></p>
  <p style="margin:0 0 6px; color:#16283f; font-size:17px;">Shop the stores. Or open your own.</p>
  <p style="margin:0 0 12px; color:#44586e;">Real stores run by real people — thousands of items to shop, and your own store is free to open. No rent. No listing fees.</p>
  <p style="margin:0;"><a href="https://fillmybuggy.com" target="_blank" rel="noopener sponsored" style="background:#ffc933; color:#16283f; font-weight:900; font-size:17px; padding:10px 26px; border-radius:10px; text-decoration:none; display:inline-block;">SHOP &amp; SELL ON BUGGY</a></p>
</div>
"""

ANTHBOT_AD = """<div class="sponsorbox" data-slot="edge-anthbot" style="border-style:solid; border-color:#ffc933; background:#fffdf4;">
  <p class="sponsorbox-tag">SPONSORED</p>
  <p style="margin:0 0 6px; color:#16283f; font-size:17px; font-weight:700;">A robot mows the lawn. You watch the game.</p>
  <p style="margin:0 0 12px; color:#44586e;">Anthbot robotic lawn mowers map your yard and keep it cut on their own — no pushing, no Saturday mornings lost to the mower.</p>
  <p style="margin:0;"><a href="https://www.awin1.com/cread.php?awinmid=127129&awinaffid=3185531" target="_blank" rel="noopener sponsored" style="background:#ffc933; color:#16283f; font-weight:900; font-size:17px; padding:10px 26px; border-radius:10px; text-decoration:none; display:inline-block;">SEE THE ROBOT MOWERS</a></p>
</div>
"""

DAVID_AD = """<div class="sponsorbox" data-slot="props-1" style="border-style:solid; border-color:#ffc933; background:#fffdf4;">
  <p class="sponsorbox-tag">SPONSORED</p>
  <p style="margin:0 0 6px;"><video controls preload="metadata" playsinline poster="{{ url_for('static', filename='mobile-home-parts-ad-poster.jpg') }}" style="width:100%; max-width:660px; display:block; margin:0 auto; border-radius:10px;"><source src="{{ url_for('static', filename='mobile-home-parts-ad.mp4') }}" type="video/mp4"></video></p>
  <p style="margin:0 0 6px; color:#16283f; font-size:17px; font-weight:700;">One of the only places to buy mobile home parts in a five-state area.</p>
  <p style="margin:0 0 12px; color:#44586e;">Colorado &bull; Utah &bull; Wyoming &bull; Nebraska &bull; Kansas — over 300 parts, in Fort Collins. Ships once weekly.</p>
  <p style="margin:0;"><a href="https://fillmybuggy.com/store/mobile-home-parts-4-u" target="_blank" rel="noopener sponsored" style="background:#ffc933; color:#16283f; font-weight:900; font-size:17px; padding:10px 26px; border-radius:10px; text-decoration:none; display:inline-block;">ORDER ONLINE — MOBILE HOME PARTS-4-U ON BUGGY</a></p>
</div>
"""

ETSY_HOUSE_AD = """<div class="sponsorbox" data-slot="etsy-house" style="border-style:solid; border-color:#ffc933; background:#fffdf4;">
  <p class="sponsorbox-tag">HOUSE AD &mdash; FROM OUR OWN SHOP</p>
  <p style="margin:0 0 6px;"><a href="https://fillmybuggy.com/store/triple-7-s" target="_blank" rel="noopener"><img src="{{ url_for('static', filename='etsy-big-game-party-kit.png') }}" alt="Big Game Party Kit" style="width:100%; max-width:520px; display:block; margin:0 auto; border-radius:10px;"></a></p>
  <p style="margin:0 0 4px; color:#16283f; font-size:22px; font-weight:900;">BIG GAME PARTY KIT &mdash; $7.77</p>
  <p style="margin:0 0 6px; color:#16283f; font-size:16px;">Bingo, trivia, prediction cards, banner &amp; more &mdash; 34 printable pages for game day.</p>
  <p style="margin:0 0 12px; color:#44586e; font-size:14px;">More football kits in the shop: bingo, trivia &amp; decor singles from $2.77. Get it at <strong>The Glory Shop by Payne</strong> on Etsy, or at <strong>TRIPLE 7&rsquo;s</strong> on Buggy.</p>
  <p style="margin:0;"><a href="https://www.etsy.com/shop/ThegloryshopByPayne" target="_blank" rel="noopener" style="background:#ffc933; color:#16283f; font-weight:900; font-size:17px; padding:10px 26px; border-radius:10px; text-decoration:none; display:inline-block;">SHOP ON ETSY</a> <a href="https://fillmybuggy.com/store/triple-7-s" target="_blank" rel="noopener" style="background:#ffc933; color:#16283f; font-weight:900; font-size:17px; padding:10px 26px; border-radius:10px; text-decoration:none; display:inline-block;">SHOP ON BUGGY</a></p>
</div>
"""

# SAFE MODE (Dec 30, 2026 — Randy's call during the all-day outage:
# "get the main page going... they gotta be able to get on the page").
# While AOBE_SAFE_MODE is unset or "1", the heavy background machinery
# stays OFF: no props supply watchdog/pass in the keeper tick, no
# AOBE Live Sports pipe thread, no post-deploy warmup self-check.
# Web workers serve pages and login from last-good data, and nothing
# in the background can latch a worker again. Set AOBE_SAFE_MODE=0 in
# the environment to bring the full machinery back — no code change.
_SAFE_MODE = os.environ.get("AOBE_SAFE_MODE", "1") != "0"

# Technical-difficulties sign (Dec 30, 2026): spliced at the top of
# the home page while safe mode is on, so every visitor who reaches
# the page knows what is going on instead of finding bare boards.
TECH_NOTICE = """
<div style="background:#7a1f1f; border:3px solid #ffc933; border-radius:14px; padding:16px; text-align:center; margin:18px 0 4px;">
  <p style="color:#ffffff; font-size:19px; font-weight:900; margin:0 0 6px;">Sorry we were down today &mdash; here&rsquo;s what happened</p>
  <p style="color:#ffffff; font-size:16px; margin:0;">This site crashed today under a crowd bigger than we were prepared for. So many of you showed up at once that we went down for most of the day &mdash; and we&rsquo;re sorry. You deserved better. We&rsquo;re rebuilding AOBE Stats bigger as fast as we can: this page and your login come back first, and the Props and Edge boards follow. Thank you for growing this site faster than we could keep up with. &mdash; Randy</p>
</div>
"""

HOME = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="impact-site-verification" value="16b60947-09d0-4b5c-b70c-f4dfee4ec76c">
<meta name="flexoffers-website-verification" content="480fc9c5-d624-4ff7-8456-9c93df687f9c">
<meta name="fo-verify" content="480fc9c5-d624-4ff7-8456-9c93df687f9c">
<meta name="viewport" content="width=device-width, initial-scale=1">
<link rel="manifest" href="/manifest.json">
{% if games | selectattr('status', 'equalto', 'live') | list %}<script>window.BB_LIVE=15;</script>{% endif %}
<title>AOBE Stats — Educated bets, not educated guesses.</title>
<meta name="description" content="Live scores, team stats, player props and Hawk's Edge mismatches for NFL, college football, NBA and college basketball. Free for everybody — no paywall.">
<link rel="canonical" href="{{ canonical }}">
<style>""" + BASE_CSS + """</style></head>
<body>
""" + HEADER + SPORT_NAV + LEAGUE_NAV + """
<div class="wrap">
""" + (TECH_NOTICE if _SAFE_MODE else "") + STORE_AD + """
<div id="bb-board"><!--bb-board-->
{% set ns = namespace(count=0) %}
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
  {% set ns.count = ns.count + 1 %}{% if ns.count == 4 %}""" + HOME_AD + """{% endif %}
  {% endfor %}
{% endfor %}
{% if tonight %}
  <h2 class="league">{{ tonight.label }}</h2>
  {% for block in tonight.leagues %}
  <h3 class="league">{{ league_names[block.league] }}</h3>
  {% for t in block.games %}
  <a class="card" href="{{ url_for('game_page', game_id=t.id) }}">
    <div class="row"><span class="team">{{ t.away }}</span></div>
    <div class="row"><span class="team">{{ t.home }}</span></div>
    <div class="meta">
      <span>Upcoming · {{ t.time }} MT</span>
    </div>
    {% if t.numbers %}
    <div class="meta"><span>{{ t.away }} — {{ t.numbers.away }}</span></div>
    <div class="meta"><span>{{ t.home }} — {{ t.numbers.home }}</span></div>
    {% endif %}
  </a>
  {% endfor %}
  {% endfor %}
{% endif %}
{% if ns.count < 4 %}""" + HOME_AD + """{% endif %}
""" + ETSY_HOUSE_AD + """
<!--/bb-board--></div>
""" + FOOTER + """
</div></body></html>
"""

SOON = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="impact-site-verification" value="16b60947-09d0-4b5c-b70c-f4dfee4ec76c">
<meta name="flexoffers-website-verification" content="480fc9c5-d624-4ff7-8456-9c93df687f9c">
<meta name="fo-verify" content="480fc9c5-d624-4ff7-8456-9c93df687f9c">
<meta name="viewport" content="width=device-width, initial-scale=1">
<link rel="manifest" href="/manifest.json">
<title>{{ soon.title }} — AOBE Stats</title>
<style>""" + BASE_CSS + """</style></head>
<body>
""" + HEADER + SPORT_NAV + LEAGUE_NAV + """
<div class="wrap">
<div class="soon">
  <div class="soonlogo"><img src="{{ url_for('static', filename='logo.png') }}" alt="AOBE Stats"></div>
  <div class="soonname">{{ soon.title }}</div>
  <div class="soonbig">{{ soon.big or "Coming soon — the Hawk is watching." }}</div>
  <p class="soonsub">{{ soon.line }}</p>
  {% if soon.pro %}
  <p class="soonsub"><a href="{{ url_for('pro_page') }}">See AOBE Stats Pro →</a></p>
  {% endif %}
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

UFC_PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="impact-site-verification" value="16b60947-09d0-4b5c-b70c-f4dfee4ec76c">
<meta name="flexoffers-website-verification" content="480fc9c5-d624-4ff7-8456-9c93df687f9c">
<meta name="fo-verify" content="480fc9c5-d624-4ff7-8456-9c93df687f9c">
<meta name="viewport" content="width=device-width, initial-scale=1">
<link rel="manifest" href="/manifest.json">
<script>window.BB_LIVE=15;</script>
<title>{{ event.name }} — AOBE Stats</title>
<style>""" + BASE_CSS + """</style></head>
<body>
""" + HEADER + SPORT_NAV + LEAGUE_NAV + """
<div class="wrap">
<div id="bb-board"><!--bb-board-->
<section class="ufc-hero">
  <div class="ufc-kicker">UFC · Tonight</div>
  <div class="ufc-name">{{ event.name }}</div>
  <div class="ufc-venue">{{ event.date_label }} · {{ event.venue }}</div>
  <div class="ufc-times">
    <span>Early Prelims 3:00 PM MST</span>
    <span>Prelims 5:00 PM MST</span>
    <span>Main Card 7:00 PM MST</span>
  </div>
</section>
""" + STORE_AD + """
<div class="ufc-cover">{{ event.coverage }}
  <a href="{{ url_for('pro_page') }}">See AOBE Stats Pro →</a></div>
{% for section in event.sections %}
<h2 class="league">{{ section.title }} · {{ section.time }}</h2>
{% for bout in section.bouts %}
<article class="fightcard {{ 'live' if bout.status == 'live' else '' }}">
 <a class="fightlink" href="{{ bout.url }}">
  <div class="fight-div">{{ bout.division }}</div>
  <div class="fight-names">{{ bout.a }} <span class="vs">VS</span> {{ bout.b }}</div>
  {% if bout.compact_a %}<div class="fight-prof"><b>{{ bout.a }}:</b> {{ bout.compact_a }}</div>{% endif %}
  {% if bout.compact_b %}<div class="fight-prof"><b>{{ bout.b }}:</b> {{ bout.compact_b }}</div>{% endif %}
  <div class="fight-meta">
    {% if bout.status == 'live' %}
      <span class="live-dot">● LIVE{% if bout.status_label %} · {{ bout.status_label }}{% endif %}</span>
    {% elif bout.status == 'final' %}
      <span class="fight-final">FINAL</span>
    {% else %}
      <span>{{ section.title }} · {{ section.time }}</span>
    {% endif %}
  </div>
  {% if bout.result %}<div class="fight-result">{{ bout.result }}</div>{% endif %}
  {% if bout.stats %}
  <div class="fight-stats">
    {% for s in bout.stats %}<div><b>{{ s.name }}:</b> {{ s.line }}</div>{% endfor %}
  </div>
  {% endif %}
  <div class="tapmore">Tale of the tape &amp; fighter profiles →</div>
 </a>
</article>
{% endfor %}
{% endfor %}
<!--/bb-board--></div>
""" + FOOTER + """
</div></body></html>
"""

FIGHT_PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="impact-site-verification" value="16b60947-09d0-4b5c-b70c-f4dfee4ec76c">
<meta name="flexoffers-website-verification" content="480fc9c5-d624-4ff7-8456-9c93df687f9c">
<meta name="fo-verify" content="480fc9c5-d624-4ff7-8456-9c93df687f9c">
<meta name="viewport" content="width=device-width, initial-scale=1">
<link rel="manifest" href="/manifest.json">
{% if fight.bout.status == 'live' %}<script>window.BB_LIVE=15;</script>{% endif %}
<title>{{ fight.bout.a }} vs {{ fight.bout.b }} — AOBE Stats</title>
<style>""" + BASE_CSS + """</style></head>
<body>
""" + HEADER + """
<div class="wrap">
<div id="bb-board"><!--bb-board-->
<div class="gamenav">
  <a class="back" href="{{ url_for('home') }}?sport=mma">← Full card: {{ fight.event.name }}</a>
</div>
<section class="ufc-hero">
  <div class="ufc-kicker">{{ fight.event.name }} · {{ fight.section.title }}</div>
  <div class="ufc-name">{{ fight.bout.a }} vs {{ fight.bout.b }}</div>
  <div class="ufc-venue">{{ fight.bout.division }} · {{ fight.section.time }} · {{ fight.event.date_label }}</div>
</section>
""" + STORE_AD + """
<div class="fightsec">
  <div class="fight-meta">
    {% if fight.bout.status == 'live' %}
      <span class="live-dot">● LIVE{% if fight.bout.status_label %} · {{ fight.bout.status_label }}{% endif %}</span>
    {% elif fight.bout.status == 'final' %}
      <span class="fight-final">FINAL</span>
    {% else %}
      <span>{{ fight.event.venue }}</span>
    {% endif %}
  </div>
  {% if fight.bout.result %}<div class="fight-result">{{ fight.bout.result }}</div>{% endif %}
  {% if fight.tape %}
  <table class="tape">
    <tr><th class="tname">{{ fight.bout.a }}</th><th></th><th class="tname">{{ fight.bout.b }}</th></tr>
    {% for row in fight.tape %}
    <tr class="rowline"><td class="tval">{{ row.a }}</td><td class="tlab">{{ row.label }}</td><td class="tval">{{ row.b }}</td></tr>
    {% endfor %}
  </table>
  {% endif %}
</div>
{% for side in fight.sides %}
{% if side.profile %}
<div class="fightsec">
  <h3>{{ side.name }}</h3>
  {% if side.record %}<div class="fight-result">Record: {{ side.record }}</div>{% endif %}
  {% for t in side.current_titles %}<div class="champ-now">{{ t }}</div>{% endfor %}
  {% for t in side.past_titles %}<div class="champ-past">{{ t }}</div>{% endfor %}
  {% if side.key_wins %}
  <div class="keylist"><div class="klab">Key wins</div>
    {% for k in side.key_wins %}<div class="krow">{{ k.opponent }}{% if k.method %} · {{ k.method }}{% endif %}</div>{% endfor %}
  </div>
  {% endif %}
  {% if side.key_losses %}
  <div class="keylist"><div class="klab">Key losses</div>
    {% for k in side.key_losses %}<div class="krow">{{ k.opponent }}{% if k.method %} · {{ k.method }}{% endif %}</div>{% endfor %}
  </div>
  {% endif %}
</div>
{% endif %}
{% endfor %}
{% if fight.bout.stats %}
<div class="fightsec">
  <h3>Fight stats — as the feed reported them</h3>
  <div class="fight-stats">
    {% for s in fight.bout.stats %}<div><b>{{ s.name }}:</b> {{ s.line }}</div>{% endfor %}
  </div>
</div>
{% endif %}
<!--/bb-board--></div>
""" + FOOTER + """
</div></body></html>
"""

GAME = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="impact-site-verification" value="16b60947-09d0-4b5c-b70c-f4dfee4ec76c">
<meta name="flexoffers-website-verification" content="480fc9c5-d624-4ff7-8456-9c93df687f9c">
<meta name="fo-verify" content="480fc9c5-d624-4ff7-8456-9c93df687f9c">
<meta name="viewport" content="width=device-width, initial-scale=1">
<link rel="manifest" href="/manifest.json">
<title>{{ g.away }} vs {{ g.home }}: Live Score, Team Stats & Line — AOBE Stats</title>
<meta name="description" content="{{ meta_desc }}">
<link rel="canonical" href="https://aobestats.com/game/{{ g.id }}">
{% if jsonld %}<script type="application/ld+json">{{ jsonld | safe }}</script>{% endif %}
{% if g.status == 'live' %}<script>window.BB_LIVE=15;</script>{% endif %}
<style>""" + BASE_CSS + """</style></head>
<body>
""" + HEADER + """
<div class="wrap">
<div id="bb-board"><!--bb-board-->
{% if request.args.get('slip_added') %}
<div class="slipok">Leg added ✓{% if request.args.get('added_player') %} — {{ request.args.get('added_player') }} {{ request.args.get('added_side') }} {{ request.args.get('added_line') }} {{ request.args.get('added_stat') }}{% endif %}. <a href="{{ url_for('home') }}">Head to the board</a> to add the next leg from another game, or <a href="{{ url_for('slip_page') }}">tap My Ticket</a> to see your ticket.</div>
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
""" + STORE_AD + """
{% if g.total_now %}
<div class="linestrip">
  <div class="linecell">
    <div class="linecell-lab">Spread · now</div>
    <div class="linecell-num">{{ mv.spread.now_label }}</div>
    <div class="linecell-sub">Opened {{ mv.spread.open_label }}{% if mv.spread.arrow %} <span class="mvdir">{{ mv.spread.arrow }}</span>{% endif %}</div>
  </div>
  <div class="linecell">
    <div class="linecell-lab">Total · now</div>
    <div class="linecell-num">{{ mv.total.now_label }}</div>
    <div class="linecell-sub">Opened {{ mv.total.open_label }}{% if mv.total.arrow %} <span class="mvdir">{{ mv.total.arrow }}</span>{% endif %}</div>
  </div>
</div>
{% endif %}

{% if g.pitchers %}
<h3 class="block">Probable pitchers</h3>
<div class="move">
  <div class="vals"><span>{{ g.away_abbr }} · <b>{{ g.pitchers.away }}</b></span>
    <span>{{ g.home_abbr }} · <b>{{ g.pitchers.home }}</b></span></div>
</div>
{% endif %}

<h3 class="block">The numbers that matter{% if g.status != 'live' and g.sport in ('football', 'basketball') %} · season rates{% endif %}</h3>
{% if g.stats_stale_age %}
<p class="factnote">Updating — showing the latest numbers we have{% if g.stats_stale_age >= 120 %} (from {{ (g.stats_stale_age // 60)|int }} min ago){% endif %}. Fresh numbers land the moment the feed answers again.</p>
{% endif %}
{% if g.stats_source == 'statpad' %}
<p class="factnote">Team numbers via Statpad.</p>
{% endif %}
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

{% if g.scoring %}
<h3 class="block">Scoring</h3>
<div class="logwrap">
<table class="log">
  {% for s in g.scoring %}
  <tr><td class="winlab">{{ s.label }}</td><td>{{ s.text }}</td></tr>
  {% endfor %}
</table>
</div>
<p class="factnote">Every goal, in the order the feed recorded it.</p>
{% endif %}

{% if pregame and pregame.team_form %}
<div class="formlab">Team scoring · points per game</div>
<div class="logwrap">
<table class="log">
  <tr><th>Window</th><th>GP</th><th>{{ pregame.team_form.away_abbr }} For</th><th>Against</th><th>GP</th><th>{{ pregame.team_form.home_abbr }} For</th><th>Against</th></tr>
  {% for r in pregame.team_form.rows %}
  <tr>
    <td>{{ r.label }}</td>
    <td>{{ r.away_gp if r.away_gp is not none else '—' }}</td>
    <td>{% if r.away_pf is not none %}<span class="lpnum">{{ r.away_pf }}</span>{% else %}—{% endif %}</td>
    <td>{% if r.away_pa is not none %}<span class="lpnum">{{ r.away_pa }}</span>{% else %}—{% endif %}</td>
    <td>{{ r.home_gp if r.home_gp is not none else '—' }}</td>
    <td>{% if r.home_pf is not none %}<span class="lpnum">{{ r.home_pf }}</span>{% else %}—{% endif %}</td>
    <td>{% if r.home_pa is not none %}<span class="lpnum">{{ r.home_pa }}</span>{% else %}—{% endif %}</td>
  </tr>
  {% endfor %}
</table>
</div>
<p class="factnote">From games already played this season — the season window is every game so far, and GP is the games behind each number.</p>
{% endif %}

{% if pregame %}
{% set leader_teams = pregame.teams | selectattr('has_leaders') | list %}
{% if leader_teams %}
<h3 class="block">Player leaders · season &amp; recent form</h3>
{% for t in leader_teams %}
<div class="propteam">{{ t.team }} · {{ t.abbr }}</div>
<div class="logwrap">
<table class="log">
  <tr><th>Player</th><th>Window</th>{% for _label, header in pregame.columns %}<th>{{ header }}</th>{% endfor %}<th>GP</th></tr>
  {% for p in t.leaders %}
  {% for w in p.window_rows %}
  <tr>
    {% if loop.first %}<td rowspan="{{ p.window_rows | length }}">{% if p.slug %}<a href="{{ url_for('player_page', slug=p.slug) }}" style="color:#0a7cff">{{ p.name }}</a>{% else %}{{ p.name }}{% endif %}{% if p.position %} <span class="lppos">{{ p.position }}</span>{% endif %}</td>{% endif %}
    <td class="winlab">{{ w.label }}</td>
    {% for label, _header in pregame.columns %}<td>{% if w.avgs[label] is not none %}<span class="lpnum">{{ w.avgs[label] }}</span>{% else %}—{% endif %}</td>{% endfor %}
    <td>{{ w.gp if w.gp is not none else '—' }}</td>
  </tr>
  {% endfor %}
  {% endfor %}
</table>
</div>
{% endfor %}
<p class="factnote">Per-game averages from games already played. A player with no games in a window shows nothing for that window. Facts from the feed, not a prediction.</p>
{% endif %}
{% endif %}

{% if g.live_players %}
<h3 class="block">{{ 'Live Player Stats' if g.status == 'live' else 'Player Stats' }}{% if g.status == 'live' %} · as it happens{% endif %}</h3>
{% for side in ('away', 'home') %}
{% if g.live_players[side] %}
<div class="propteam">{{ g.live_players[side].team }} · {{ g.live_players[side].abbr }}</div>
<div class="logwrap">
<table class="log">
  <tr><th>Player</th>{% if g.sport == 'basketball' %}<th>Pts</th><th>Reb</th><th>Ast</th>{% elif g.sport == 'hockey' %}<th>G</th><th>A</th><th>Pts</th><th>+/-</th><th>Shots</th>{% else %}<th>Pass Yds</th><th>Rush Yds</th><th>Rec Yds</th>{% endif %}<th></th></tr>
  {% for r in g.live_players[side].rows %}
  <tr>
    <td>{{ r.name }}{% if r.position %} <span class="lppos">{{ r.position }}</span>{% endif %}</td>
    {% if g.sport == 'basketball' %}
    <td>{% if r.pts is not none %}<span class="lpnum">{{ r.pts }}</span>{% if r.pts_sub %}<span class="lpsub">{{ r.pts_sub }}</span>{% endif %}{% else %}—{% endif %}</td>
    <td>{% if r.reb is not none %}<span class="lpnum">{{ r.reb }}</span>{% if r.reb_sub %}<span class="lpsub">{{ r.reb_sub }}</span>{% endif %}{% else %}—{% endif %}</td>
    <td>{% if r.ast is not none %}<span class="lpnum">{{ r.ast }}</span>{% if r.ast_sub %}<span class="lpsub">{{ r.ast_sub }}</span>{% endif %}{% else %}—{% endif %}</td>
    {% elif g.sport == 'hockey' %}
    <td>{% if r.g is not none %}<span class="lpnum">{{ r.g }}</span>{% if r.g_sub %}<span class="lpsub">{{ r.g_sub }}</span>{% endif %}{% else %}—{% endif %}</td>
    <td>{% if r.a is not none %}<span class="lpnum">{{ r.a }}</span>{% else %}—{% endif %}</td>
    <td>{% if r.pts is not none %}<span class="lpnum">{{ r.pts }}</span>{% else %}—{% endif %}</td>
    <td>{% if r.pm is not none %}<span class="lpnum">{{ r.pm }}</span>{% else %}—{% endif %}</td>
    <td>{% if r.shots is not none %}<span class="lpnum">{{ r.shots }}</span>{% else %}—{% endif %}</td>
    {% else %}
    <td>{% if r.pass is not none %}<span class="lpnum">{{ r.pass }}</span>{% if r.pass_sub %}<span class="lpsub">{{ r.pass_sub }}</span>{% endif %}{% else %}—{% endif %}</td>
    <td>{% if r.rush is not none %}<span class="lpnum">{{ r.rush }}</span>{% if r.rush_sub %}<span class="lpsub">{{ r.rush_sub }}</span>{% endif %}{% else %}—{% endif %}</td>
    <td>{% if r.rec is not none %}<span class="lpnum">{{ r.rec }}</span>{% if r.rec_sub %}<span class="lpsub">{{ r.rec_sub }}</span>{% endif %}{% else %}—{% endif %}</td>
    {% endif %}
    <td>{% if r.player_slug %}<a class="slipbtn" href="{{ url_for('player_page', slug=r.player_slug) }}#props">Bet this player ▸</a>{% endif %}</td>
  </tr>
  {% endfor %}
</table>
</div>
{% if g.live_players[side].goalies %}
<div class="logwrap">
<table class="log">
  <tr><th>Goalie</th><th>Saves</th><th>Shots Against</th><th>Goals Against</th><th></th></tr>
  {% for r in g.live_players[side].goalies %}
  <tr>
    <td>{{ r.name }}{% if r.position %} <span class="lppos">{{ r.position }}</span>{% endif %}</td>
    <td>{% if r.saves is not none %}<span class="lpnum">{{ r.saves }}</span>{% if r.saves_sub %}<span class="lpsub">{{ r.saves_sub }}</span>{% endif %}{% else %}—{% endif %}</td>
    <td>{% if r.sa is not none %}<span class="lpnum">{{ r.sa }}</span>{% else %}—{% endif %}</td>
    <td>{% if r.ga is not none %}<span class="lpnum">{{ r.ga }}</span>{% else %}—{% endif %}</td>
    <td></td>
  </tr>
  {% endfor %}
</table>
</div>
{% endif %}
{% endif %}
{% endfor %}
<p class="factnote">This game's box score — {% if g.sport == 'basketball' %}points, rebounds and assists{% elif g.sport == 'hockey' %}goals, assists and points for skaters, saves for goalies{% else %}passing, rushing and receiving yards{% endif %}{% if g.status == 'live' %}, updated as the game goes{% endif %}. Facts from the feed, not a prediction.</p>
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
      <span class="pl10">L10 avg {{ prop.l10_avg }}</span>{% if prop.move_text %}<span class="wasline">{{ prop.move_text }}</span>{% endif %}</div>
    <div class="hitbar">{% for i in range(prop.of) %}<span class="seg {{ 'on' if i < prop.hits }}"></span>{% endfor %}</div>
    <div class="hittext">Hit the over in {{ prop.hits }} of last {{ prop.of }}</div>
    <div class="betrow">
      <form method="post" action="{{ url_for('slip_add') }}">
        <input type="hidden" name="label" value="{{ p.name }}">
        <input type="hidden" name="market" value="{{ prop.market }}">
        <input type="hidden" name="stat" value="{{ prop.stat }}">
        <input type="hidden" name="line" value="{{ prop.line }}">
        <input type="hidden" name="side" value="Over">
        <input type="hidden" name="game_id" value="{{ g.id }}">
        <input type="hidden" name="player" value="{{ p.slug }}">
        <input type="hidden" name="game_label" value="{{ g.away }} @ {{ g.home }}">
        <input type="hidden" name="source_url" value="{{ url_for('game_page', game_id=g.id) }}">
        <button class="betbtn over" type="submit">OVER {{ prop.line }}</button>
      </form>
      <form method="post" action="{{ url_for('slip_add') }}">
        <input type="hidden" name="label" value="{{ p.name }}">
        <input type="hidden" name="market" value="{{ prop.market }}">
        <input type="hidden" name="stat" value="{{ prop.stat }}">
        <input type="hidden" name="line" value="{{ prop.line }}">
        <input type="hidden" name="side" value="Under">
        <input type="hidden" name="game_id" value="{{ g.id }}">
        <input type="hidden" name="player" value="{{ p.slug }}">
        <input type="hidden" name="game_label" value="{{ g.away }} @ {{ g.home }}">
        <input type="hidden" name="source_url" value="{{ url_for('game_page', game_id=g.id) }}">
        <button class="betbtn under" type="submit">UNDER {{ prop.line }}</button>
      </form>
    </div>
  </div>
  {% endfor %}
  <div class="tapmore"><a href="{{ url_for('player_page', slug=p.slug) }}" style="color:#0a7cff">Tap for full player page →</a></div>
</div>
{% endfor %}
{% endfor %}
{% endif %}

{% if mv %}
<h3 class="block">Line movement</h3>
<div class="move">
  <div class="ttl">Spread</div>
  <div class="bignow"><span class="bignum">{{ mv.spread.now_label }}</span>{% if mv.spread.arrow %}<span class="bigdelta">{{ mv.spread.arrow }} {{ mv.spread.delta }} since open</span>{% endif %}</div>
  <div class="bigopen">Opened {{ mv.spread.open_label }}</div>
  <div class="vals"><span>Opened <b>{{ mv.spread.open_label }}</b></span>
    <span>Now <b>{{ mv.spread.now_label }}</b></span></div>
  <div class="track"><div class="zero"></div>
    <div class="marker open" style="left: {{ mv.spread.open_pct }}%"></div>
    <div class="marker now" style="left: {{ mv.spread.now_pct }}%"></div>
  </div>
  <div class="legend"><span><span class="dot b"></span>Opening</span>
    <span><span class="dot g"></span>Current</span></div>
  <div class="note">{{ mv.spread.text }}</div>
  {% if charts and charts.spread %}<div class="chartbox">{{ charts.spread|safe }}</div>{% endif %}
  <div class="moves">
    {% if moves and moves.spread %}
    <div class="moveslab">Latest moves</div>
    {% for m in moves.spread %}<div class="moverow"><span class="movewhen">{{ m.when }}</span><span class="movetext">{{ m.text }}</span></div>{% endfor %}
    {% else %}
    <div class="movesnone">No movement since open</div>
    {% endif %}
  </div>
</div>
{% if mv.total.posted %}
<div class="move">
  <div class="ttl">Total (Over/Under)</div>
  <div class="bignow"><span class="bignum">{{ mv.total.now_label }}</span>{% if mv.total.arrow %}<span class="bigdelta">{{ mv.total.arrow }} {{ mv.total.delta }} since open</span>{% endif %}</div>
  <div class="bigopen">Opened {{ mv.total.open_label }}</div>
  <div class="vals"><span>Opened <b>{{ mv.total.open_label }}</b></span>
    <span>Now <b>{{ mv.total.now_label }}</b></span></div>
  <div class="track"><div class="zero"></div>
    <div class="marker open" style="left: {{ mv.total.open_pct }}%"></div>
    <div class="marker now" style="left: {{ mv.total.now_pct }}%"></div>
  </div>
  <div class="legend"><span><span class="dot b"></span>Opening</span>
    <span><span class="dot g"></span>Current</span></div>
  <div class="note">{{ mv.total.text }}</div>
  {% if charts and charts.total %}<div class="chartbox">{{ charts.total|safe }}</div>{% endif %}
  <div class="moves">
    {% if moves and moves.total %}
    <div class="moveslab">Latest moves</div>
    {% for m in moves.total %}<div class="moverow"><span class="movewhen">{{ m.when }}</span><span class="movetext">{{ m.text }}</span></div>{% endfor %}
    {% else %}
    <div class="movesnone">No movement since open</div>
    {% endif %}
  </div>
</div>
{% else %}
<div class="move">
  <div class="ttl">Total (Over/Under)</div>
  <div class="note">Line not posted yet</div>
</div>
{% endif %}
{% else %}
<h3 class="block">Line movement</h3>
<div class="move">
  <div class="note">Line not posted yet</div>
</div>
{% endif %}

<h3 class="block">Line movement history<span class="protag">PRO</span></h3>
{% if viewer_pro %}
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
  {% if free_sunday %}
  <p><b>🏈 Today only:</b> Pro is free till midnight — a free account
  opens this, no card.</p>
  <a class="probtn big" href="{{ url_for('signup') }}">Create free account — free</a>
  {% endif %}
  <a class="probtn big" href="{{ url_for('pro_page') }}">Unlock with Pro — $9.99/mo</a>
  <p style="margin-top:10px">Already paid? <a href="{{ url_for('login') }}" style="color:#0a7cff; font-weight:800">Sign in</a></p>
</div>
{% endif %}

<div class="sponsorbox" data-slot="game-1">
  <p class="sponsorbox-tag">SPONSORED</p>
  <p class="sponsorbox-pitch">This spot is open. Your banner could be
  here — <a href="{{ url_for('pro_page') }}">advertise on AOBE Stats</a>.</p>
</div>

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
<!--/bb-board--></div>
""" + FOOTER + """
</div></body></html>
"""


PLAYER = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="impact-site-verification" value="16b60947-09d0-4b5c-b70c-f4dfee4ec76c">
<meta name="flexoffers-website-verification" content="480fc9c5-d624-4ff7-8456-9c93df687f9c">
<meta name="fo-verify" content="480fc9c5-d624-4ff7-8456-9c93df687f9c">
<meta name="viewport" content="width=device-width, initial-scale=1">
<link rel="manifest" href="/manifest.json">
<title>{{ p.name }} — AOBE Stats</title>
<style>""" + BASE_CSS + """</style></head>
<body>
""" + HEADER + """
<div class="wrap">
{% if request.args.get('slip_added') %}
<div class="slipok">Leg added ✓{% if request.args.get('added_player') %} — {{ request.args.get('added_player') }} {{ request.args.get('added_side') }} {{ request.args.get('added_line') }} {{ request.args.get('added_stat') }}{% endif %}. <a href="{{ url_for('home') }}">Head to the board</a> to add the next leg from another game, or <a href="{{ url_for('slip_page') }}">tap My Ticket</a> to see your ticket.</div>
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
""" + STORE_AD + """
<h3 class="block" id="props">Prop hit rates</h3>
{% for prop in p.props %}
<div class="move">
  <div class="ttl">{{ prop.market }}</div>
  <div class="vals"><span>Line <b>O/U {{ prop.line }}</b></span>{% if prop.move_text %}<span class="wasline">{{ prop.move_text }}</span>{% endif %}
    <span>Last 10 avg <b>{{ prop.l10_avg }}</b></span></div>
  <div class="hitbar lg">{% for i in range(prop.of) %}<span class="seg {{ 'on' if i < prop.hits }}"></span>{% endfor %}</div>
  <div class="hittext">Hit the over in {{ prop.hits }} of last {{ prop.of }}</div>
  <div class="betrow">
    <form method="post" action="{{ url_for('slip_add') }}">
      <input type="hidden" name="label" value="{{ p.name }}">
      <input type="hidden" name="market" value="{{ prop.market }}">
      <input type="hidden" name="stat" value="{{ prop.stat }}">
      <input type="hidden" name="line" value="{{ prop.line }}">
      <input type="hidden" name="side" value="Over">
      <input type="hidden" name="game_id" value="{{ p.game_id }}">
      <input type="hidden" name="player" value="{{ p.slug }}">
      <input type="hidden" name="game_label" value="{% if g %}{{ g.away }} @ {{ g.home }}{% else %}{{ p.team }}{% endif %}">
      <input type="hidden" name="source_url" value="{{ url_for('player_page', slug=p.slug) }}">
      <button class="betbtn over" type="submit">OVER {{ prop.line }}</button>
    </form>
    <form method="post" action="{{ url_for('slip_add') }}">
      <input type="hidden" name="label" value="{{ p.name }}">
      <input type="hidden" name="market" value="{{ prop.market }}">
      <input type="hidden" name="stat" value="{{ prop.stat }}">
      <input type="hidden" name="line" value="{{ prop.line }}">
      <input type="hidden" name="side" value="Under">
      <input type="hidden" name="game_id" value="{{ p.game_id }}">
      <input type="hidden" name="player" value="{{ p.slug }}">
      <input type="hidden" name="game_label" value="{% if g %}{{ g.away }} @ {{ g.home }}{% else %}{{ p.team }}{% endif %}">
      <input type="hidden" name="source_url" value="{{ url_for('player_page', slug=p.slug) }}">
      <button class="betbtn under" type="submit">UNDER {{ prop.line }}</button>
    </form>
  </div>
  {% if prop.chart %}<div class="propchart"><div class="propnow"><span class="propnownum">O/U {{ prop.line }}</span>{% if prop.move_text %}<span class="wasline">{{ prop.move_text }}</span>{% endif %}</div>{{ prop.chart|safe }}</div>{% endif %}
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


PROPS = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="impact-site-verification" value="16b60947-09d0-4b5c-b70c-f4dfee4ec76c">
<meta name="flexoffers-website-verification" content="480fc9c5-d624-4ff7-8456-9c93df687f9c">
<meta name="fo-verify" content="480fc9c5-d624-4ff7-8456-9c93df687f9c">
<meta name="viewport" content="width=device-width, initial-scale=1">
<link rel="manifest" href="/manifest.json">
<title>Player Props Board — AOBE Stats</title>
<style>""" + BASE_CSS + """</style></head>
<body>
""" + HEADER + """
<div class="wrap">
<h3 class="block">Props</h3>
<h3 class="block" style="margin-top:18px">Hottest props today</h3>
<p class="factnote" style="margin-bottom:14px">Every player prop on
today's board, ranked by how often the player has beaten the line in
his last 10 games. Past results — facts, not a prediction.</p>
""" + STORE_AD + DAVID_AD + """
{% if props_stale_note %}
<p class="factnote" style="margin-bottom:14px">{{ props_stale_note }}</p>
{% endif %}
{% if entries %}
{% for e in entries %}
<div class="propcard">
  <div class="proprow"><span><span class="ranknum">{{ loop.index }}</span><a class="pname" href="{{ url_for('player_page', slug=e.slug) }}">{{ e.name }}</a></span>
    <span class="ppos">{{ e.league }} · {{ e.team_abbr }}</span></div>
  <div class="propblock">
    <div class="propmain"><span class="pline">O/U {{ e.line }} {{ e.stat }}</span>
      <span class="pl10">L10 avg {{ e.l10_avg }}</span></div>
    <div class="hitbar">{% for i in range(e.of) %}<span class="seg {{ 'on' if i < e.hits }}"></span>{% endfor %}</div>
    <div class="hittext">Hit the over in {{ e.hits }} of last {{ e.of }}</div>
    <div class="factnote">{{ e.matchup }} · <a href="{{ url_for('game_page', game_id=e.game_id) }}" style="color:#0a7cff; font-weight:800">Game page →</a></div>
  </div>
  <div class="tapmore"><a href="{{ url_for('player_page', slug=e.slug) }}" style="color:#0a7cff">Tap for full player page →</a></div>
</div>
{% endfor %}
{% if locked_count %}
<div class="locked">
  <div class="big">🔒 {{ locked_count }} more props on the board</div>
  <p>Pro members see the whole board — every player, every prop,
  ranked. The free board shows the top 10.</p>
  <a class="probtn big" href="{{ url_for('pro_page') }}">Unlock with Pro — $9.99/mo</a>
</div>
{% endif %}
{% else %}
<div class="locked">
  <div class="big">No player props on the board yet today</div>
  <p>The board fills in as today's games get their lines and player
  stats. Check back closer to game time — nothing here is ever
  made up to fill the page.</p>
  <a class="probtn big" href="{{ url_for('home') }}">See today's games</a>
</div>
{% endif %}
{% if teams %}
<h3 class="block">Pick your team</h3>
<p class="factnote" style="margin-bottom:14px">Pick a team, then a
player — his hit rates, last-10 log, and tonight's matchup.</p>
{% for league, tlist in teams|groupby('league') %}
<div class="propteam">{{ league }}</div>
{% for t in tlist %}
<a class="card" href="{{ url_for('props_team', league=t.league, abbr=t.team_abbr) }}">
  <div class="row"><span class="team">{{ t.team }}</span>
    <span class="line">{{ t.players|length }} player{{ 's' if t.players|length != 1 }}</span></div>
  <div class="meta"><span>{{ t.matchup }}</span><span>See the players →</span></div>
</a>
{% endfor %}
{% endfor %}
{% endif %}
""" + ETSY_HOUSE_AD + FOOTER + """
</div></body></html>
"""

PROPS_TEAM = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="impact-site-verification" value="16b60947-09d0-4b5c-b70c-f4dfee4ec76c">
<meta name="flexoffers-website-verification" content="480fc9c5-d624-4ff7-8456-9c93df687f9c">
<meta name="fo-verify" content="480fc9c5-d624-4ff7-8456-9c93df687f9c">
<meta name="viewport" content="width=device-width, initial-scale=1">
<link rel="manifest" href="/manifest.json">
<title>{{ grp.team }} props — AOBE Stats</title>
<style>""" + BASE_CSS + """</style></head>
<body>
""" + HEADER + """
<div class="wrap">
<div class="gamenav">
  <a class="back" href="{{ url_for('props_board') }}">← All props</a>
  <a class="back" href="{{ url_for('game_page', game_id=grp.game_id) }}">{{ grp.matchup }} game page →</a>
</div>
<h3 class="block">{{ grp.team }} — Player Props</h3>
<p class="factnote" style="margin-bottom:14px">{{ grp.league }} ·
{{ grp.matchup }} tonight. Pick a player for his full page — hit
rates, last-10 log, and the matchup.</p>
""" + STORE_AD + """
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
  </div>
  {% else %}
  <p class="factnote" style="margin-top:8px">No prop lines for this
  player today — his page still carries his season numbers and
  game log.</p>
  {% endfor %}
  <div class="tapmore"><a href="{{ url_for('player_page', slug=p.slug) }}" style="color:#0a7cff">Tap for full player page →</a></div>
</div>
{% endfor %}
""" + FOOTER + """
</div></body></html>
"""

EDGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="impact-site-verification" value="16b60947-09d0-4b5c-b70c-f4dfee4ec76c">
<meta name="flexoffers-website-verification" content="480fc9c5-d624-4ff7-8456-9c93df687f9c">
<meta name="fo-verify" content="480fc9c5-d624-4ff7-8456-9c93df687f9c">
<meta name="viewport" content="width=device-width, initial-scale=1">
<link rel="manifest" href="/manifest.json">
{% if rows | selectattr('status', 'equalto', 'live') | list %}<script>window.BB_LIVE=30;</script>{% endif %}
<title>Hawk's Edge — AOBE Stats</title>
<style>""" + BASE_CSS + """</style></head>
<body>
""" + HEADER + """
<div class="wrap">
<div id="bb-board"><!--bb-board-->
<div class="edgehero"><img src="{{ url_for('static', filename='hawks-edge-hero.webp') }}" alt="The AOBE hawk — Hawk's Edge"></div>
<h3 class="block">Hawk's Edge — Today's Mismatches</h3>
<p class="factnote" style="margin-bottom:14px">Today's biggest gaps
between a team's number and its league's average — the same numbers
on the game pages, ranked. Facts about games and season rates,
not picks and not a promise.</p>
""" + STORE_AD + """
{% if rows %}
{% set ns = namespace(count=0) %}
{% for r in rows %}
{% set ns.count = ns.count + 1 %}
<a class="card" href="{{ url_for('game_page', game_id=r.game_id) }}">
  <div class="edgerow">
    <div class="edgepct"><div class="n">{{ r.gap }}%</div>
      <div class="d">{{ r.dir }} avg</div></div>
    <div class="edgefacts">
      <div class="t">{{ r.team }} · {{ r.label }}</div>
      <div class="s">{{ r.value }} — league average today: {{ r.avg }}</div>
      <div class="s">{{ r.league }} · {{ r.matchup }}{% if r.status == 'live' %} · <span class="live-dot">● LIVE</span>{% elif r.detail %} · {{ r.detail }}{% endif %}</div>
    </div>
  </div>
</a>
{% if ns.count == 10 %}""" + ANTHBOT_AD + """{% endif %}
{% endfor %}
{% if ns.count < 10 %}""" + ANTHBOT_AD + """{% endif %}
{% if locked_count %}
<div class="locked">
  <div class="big">🔒 {{ locked_count }} more mismatches today</div>
  <p>Pro members see the full board. The free board shows the
  top 3 — the biggest gaps of the day.</p>
  <a class="probtn big" href="{{ url_for('pro_page') }}">Unlock with Pro — $9.99/mo</a>
</div>
{% endif %}
{% else %}
<div class="locked">
  <div class="big">No mismatches on the board yet today</div>
  <p>No game today has its numbers in yet. The board builds
  itself from today's games as their numbers land — check back
  closer to game time.</p>
  <a class="probtn big" href="{{ url_for('home') }}">See today's games</a>
</div>
{% endif %}
<!--/bb-board--></div>
""" + FOOTER + """
</div></body></html>
"""

ACCOUNT = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="impact-site-verification" value="16b60947-09d0-4b5c-b70c-f4dfee4ec76c">
<meta name="flexoffers-website-verification" content="480fc9c5-d624-4ff7-8456-9c93df687f9c">
<meta name="fo-verify" content="480fc9c5-d624-4ff7-8456-9c93df687f9c">
<meta name="viewport" content="width=device-width, initial-scale=1">
<link rel="manifest" href="/manifest.json">
<title>Your account — AOBE Stats</title>
<style>""" + BASE_CSS + """</style></head>
<body>
""" + HEADER + """
<div class="wrap">
<h3 class="block">Your account</h3>
<div class="move">
  <div class="ttl">{% if user.pro %}Your Pro account{% else %}Your free account{% endif %}</div>
  {% if user.pro %}
  <div class="note">You are Pro — every Pro section is open on your
  account. Thank you.</div>
  {% else %}
  <div class="note">You are on the free board — free forever.
  <a href="{{ url_for('pro_page') }}" style="color:#0a7cff; font-weight:800">See what Pro adds →</a></div>
  {% endif %}
</div>
{% if trial_state %}
<div class="trialbox">
  <h3>Your free week of Pro</h3>
  {% if trial_state.active %}
  <ul>
    <li>Pro is free until <b>{{ trial_state.end_label }}</b>.</li>
    <li>On {{ trial_state.end_label }}, <b>{{ trial_state.price }}</b>
    starts on the card you saved — unless you cancel before then.</li>
    <li>We email you the day before the first charge. No surprises.</li>
  </ul>
  {% else %}
  <div class="note" style="margin-top:8px">Your free week ended
  {{ trial_state.end_label }}. Your plan — {{ trial_state.price }} —
  runs from there unless you cancel.</div>
  {% endif %}
  {% if stripe_portal_url %}
  <a class="probtn big" href="{{ stripe_portal_url }}">Cancel or manage billing — one click</a>
  {% else %}
  <a class="probtn big" href="mailto:{{ support_email }}?subject=Cancel%20my%20Pro">Cancel by email — we take care of it fast</a>
  {% endif %}
  <p class="factnote" style="margin-top:10px">Cancel stops the next
  charge. Pro stays on until the end of the free week or the end of
  what you paid for — never cut off early.</p>
</div>
{% elif user.pro %}
<div class="trialbox">
  <h3>Cancel Pro</h3>
  <p class="factnote" style="margin-top:6px">Cancel stops the next
  charge. Pro stays on until the end of what you paid for.</p>
  {% if stripe_portal_url %}
  <a class="probtn big" href="{{ stripe_portal_url }}">Cancel or manage billing — one click</a>
  {% else %}
  <a class="probtn big" href="mailto:{{ support_email }}?subject=Cancel%20my%20Pro">Cancel by email — we take care of it fast</a>
  {% endif %}
</div>
{% endif %}
""" + FOOTER + """
</div></body></html>
"""

# The pre-free Pro sales page, kept intact and dormant (Dec 15,
# 2026): /pro renders the sponsor page below while the paywall is
# off, and this page returns unchanged if PRO_PAYWALL is ever
# switched back on.
PRO_LEGACY = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="impact-site-verification" value="16b60947-09d0-4b5c-b70c-f4dfee4ec76c">
<meta name="flexoffers-website-verification" content="480fc9c5-d624-4ff7-8456-9c93df687f9c">
<meta name="fo-verify" content="480fc9c5-d624-4ff7-8456-9c93df687f9c">
<meta name="viewport" content="width=device-width, initial-scale=1">
<link rel="manifest" href="/manifest.json">
<title>Go Pro — AOBE Stats</title>
<style>""" + BASE_CSS + """</style></head>
<body>
""" + HEADER + """
<div class="wrap">
<h3 class="block">AOBE Stats Pro</h3>
{% if free_sunday and not (user and user.pro) %}
<div class="founding" style="margin-bottom:14px">
  <h3>🏈 TODAY IS FREE</h3>
  <p>Every Pro stat is open till midnight tonight — free with a free
  account, no card. Subscribe today, and it's still yours tomorrow.</p>
</div>
{% endif %}
{% if trial_open and not (user and user.pro) %}
<div class="trialbox">
  <h3>Try Pro free for 7 days</h3>
  <p class="factnote" style="margin-top:6px">Read this first — exactly
  what happens, before any card:</p>
  <ul>
    <li><b>Free for 7 days.</b> You pay nothing today.</li>
    <li>Your card is saved now. <b>On day 8, the plan you pick
    starts</b> — $9.99/month or $79/year — unless you cancel.</li>
    <li><b>We email you on day 6</b>, before any charge, so the
    first charge is never a surprise.</li>
    <li><b>Cancel in one click</b> from your Account page, or by
    email. Cancel in the free week and you are never charged;
    Pro runs to the end of the free week either way.</li>
    <li>Use the <b>same email</b> at checkout as your account
    here, so we can switch Pro on.</li>
  </ul>
  <a class="probtn big" href="{{ stripe_trial_monthly }}">Start free week — then $9.99/mo</a>
  <a class="probtn big" href="{{ stripe_trial_yearly }}">Start free week — then $79/yr</a>
  <p class="factnote" style="margin-top:14px">Already in your free
  week? Cancel is right here — never buried:</p>
  {% if stripe_portal_url %}
  <a class="probtn big" href="{{ stripe_portal_url }}">Cancel my free week — one click</a>
  {% else %}
  <a class="probtn big" href="{{ url_for('account_page') }}">Cancel my free week — from your account page</a>
  {% endif %}
</div>
{% endif %}
{% if founding_open %}
<div class="founding">
  <h3>⭐ FOUNDING MEMBERS — FIRST 10 ONLY</h3>
  <p>The first 10 members lock <b>$4.99/month or $49/year</b> — for
  life. Once you're in, that price never goes up. After the 10 are
  gone, Pro is $9.99/month or $79/year.</p>
  <a class="probtn big" href="{{ stripe_founding_monthly }}">GO PRO — FOUNDING $4.99/mo</a>
  <a class="probtn big" href="{{ stripe_founding_yearly }}">GO PRO — FOUNDING $49/yr</a>
  <p class="spots">Spots left: {{ founding_left }} of 10 — counted
  from paid signups, in order.</p>
</div>
{% endif %}
{% if request.args.get('slip') %}
<div class="locked" style="margin-bottom:14px">
  <div class="big">🔒 My Ticket is a Pro feature</div>
  <p>My Ticket is your parlay planning ticket: tap <b>OVER</b> or
  <b>UNDER</b> on any player's prop and the leg lands on one ticket —
  legs from as many games as you like — that you can copy into your
  sportsbook app, so you never forget the parlay you were building.
  It places no bets; AOBE Stats doesn't take bets. Pro members get it
  today, along with line-movement history.</p>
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
      <li>Line movement history — every move, on every game page</li>
      <li>My Ticket — tap OVER or UNDER, build your parlay across games</li>
      <li>Player props board — every prop, ranked by hit rate</li>
      <li>Hawk's Edge — the full daily mismatch board</li>
      <li>Deep stats, trends, injury alerts — coming next, same price</li>
      <li>Founding price locked for life — it never goes up for you</li>
    </ul>
  </div>
</div>

<div class="move" style="margin-top:14px">
  <div class="ttl">Straight talk</div>
  <div class="note">Pro today is line history, My Ticket, the full
  props board and the full Hawk's Edge board — all live now. Deep
  stats, trends and injury alerts come next, at the same price.
  We never sell you a feature that isn't built yet.</div>
</div>


<h3 class="block">What happens after you pay</h3>
<div class="steps">
  <ol>
    <li>Pick a plan. Pay at Stripe's secure checkout.</li>
    <li>Make a free account here with the <b>same email</b> you paid with.</li>
    <li>We match your payment and switch Pro on — usually within the
    hour, always the same day. Confirmation comes from
    aobeinc.27@gmail.com.</li>
    <li>Sign in — Pro is open. Cancel anytime in Stripe; Pro runs to
    the end of what you paid for.</li>
  </ol>
</div>

{% if user and user.pro %}
<div class="move" style="margin-top:14px">
  <div class="note">You are Pro — thank you. Every Pro section is already
  open on your account.</div>
</div>
{% else %}
<a class="probtn big" href="{{ stripe_monthly }}">Go Pro — Regular $9.99/month</a>
<a class="probtn big" href="{{ stripe_yearly }}">Go Pro — Regular $79/year · Save $40</a>
{% if user %}
<p class="factnote" style="margin-top:10px">Signed in —
pay with the same email as your account here and step 4 is automatic to match.</p>
{% else %}
<p class="factnote" style="margin-top:10px">Already paid?
<a href="{{ url_for('login') }}" style="color:#0a7cff; font-weight:800">Sign in</a>
— or <a href="{{ url_for('signup') }}" style="color:#0a7cff; font-weight:800">create
your free account</a> with the email you paid with.</p>
{% endif %}
{% endif %}

<div class="move" style="margin-top:14px">
  <div class="note">The free board stays free forever. Pro pays for
  the deep tools — it never takes the free board away.</div>
</div>
""" + FOOTER + """
</div></body></html>
"""

# /pro while the site is free (Dec 15, 2026): the sponsor and
# affiliate page. The slots below are labeled containers an ad
# network script or an affiliate banner can fill later; until a
# real partner fills one, it carries the advertise-here pitch —
# never a fake ad, never placeholder junk.
PRO = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="impact-site-verification" value="16b60947-09d0-4b5c-b70c-f4dfee4ec76c">
<meta name="flexoffers-website-verification" content="480fc9c5-d624-4ff7-8456-9c93df687f9c">
<meta name="fo-verify" content="480fc9c5-d624-4ff7-8456-9c93df687f9c">
<meta name="viewport" content="width=device-width, initial-scale=1">
<link rel="manifest" href="/manifest.json">
<title>Advertise on AOBE Stats — Sponsors & Partners</title>
<meta name="description" content="Put your brand in front of real sports fans. AOBE Stats is free for everybody — sponsors and affiliate partners keep it that way.">
<link rel="canonical" href="https://aobestats.com/pro">
<style>""" + BASE_CSS + """</style></head>
<body>
""" + HEADER + """
<div class="wrap">
<h3 class="block">Advertise on AOBE Stats</h3>
<div class="move">
  <div class="note">Every stat on this site is <b>free now — for
  everybody</b>. Live scores, team stats, player props, Hawk's Edge:
  no paywall, no card, no sign-in needed to read it. Sponsors and
  partners are how it stays that way.</div>
</div>
""" + STORE_AD + """
<div class="move" style="margin-top:14px">
  <div class="ttl">Who you reach</div>
  <div class="note">Real fans checking real numbers before they bet —
  football and basketball, every day of the season. AOBE Stats opened
  in December 2026 and passed <b>3,000 visits in its first week</b>,
  with no ad spend behind it. The board is growing because the
  numbers are honest: educated bets, not educated guesses.</div>
</div>

<div class="move" style="margin-top:14px">
  <div class="ttl">What you get</div>
  <div class="note">
    <ul>
      <li>A labeled banner slot on the home page and on game pages —
      the pages fans open all day.</li>
      <li>A sponsor slot right here on this page.</li>
      <li>Affiliate partners: your link in a labeled slot, and we
      only get paid when a visitor leaves our site for yours or buys
      through it — the way it should be.</li>
    </ul>
  </div>
</div>

<h3 class="block">Sponsor spots</h3>
<div class="sponsorbox" data-slot="pro-1">
  <p class="sponsorbox-tag">SPONSORED</p>
  <p class="sponsorbox-pitch">This spot is open. Your banner could be
  here — <a href="mailto:{{ support_email }}">email us</a> and let's
  talk.</p>
</div>
<div class="sponsorbox" data-slot="pro-2">
  <p class="sponsorbox-tag">SPONSORED</p>
  <p class="sponsorbox-pitch">This spot is open. Your banner could be
  here — <a href="mailto:{{ support_email }}">email us</a> and let's
  talk.</p>
</div>
<div class="sponsorbox" data-slot="pro-3">
  <p class="sponsorbox-tag">SPONSORED</p>
  <p class="sponsorbox-pitch">This spot is open. Your banner could be
  here — <a href="mailto:{{ support_email }}">email us</a> and let's
  talk.</p>
</div>
""" + ETSY_HOUSE_AD + """

<div class="move" style="margin-top:14px">
  <div class="ttl">What sponsors get</div>
  <div class="note">
    <ul>
      <li>Every sponsor gets a place on our
      <a href="{{ url_for('sponsors_page') }}" style="color:#0070f0; font-weight:800">Sponsors
      page</a> — your name and your link, where every fan can see
      who stands with AOBE Stats.</li>
      <li>Your banner where the fans are: game pages are the
      most-viewed pages on this site, so that is where sponsor
      banners live.</li>
      <li>The biggest spot of all: <b>the Whole Page</b> — one
      page on this site that belongs to your business alone. Your
      name at the top, your story, your offers, your links. Nobody
      else on it.</li>
    </ul>
  </div>
</div>

<div class="move" style="margin-top:14px">
  <div class="ttl">Prices — plain and simple</div>
  <div class="note">
    <ul>
      <li><b>Sideline — $99 a month.</b> Your banner in the
      rotation on game pages.</li>
      <li><b>Starter — $199 a month.</b> A banner, plus your name
      on our Sponsors page.</li>
      <li><b>Featured — $349 a month.</b> A bigger banner that
      shows more often, home page included.</li>
      <li><b>Title Sponsor — $499 a month.</b> The top spot on
      the site, first position everywhere banners run.</li>
      <li><b>The Whole Page — $699 a month.</b> An entire page
      that is yours alone.</li>
    </ul>
    <p>One price does the deal. No fine print. Spots are sold by
    the season — three months to start, then month to month, and
    you can stop with 30 days' notice.</p>
    <p>Businesses already offered a founding spot keep the
    price they were offered.</p>
  </div>
</div>

<div class="move" style="margin-top:14px">
  <div class="ttl">Start here</div>
  <div class="note">One email is the whole process:
  <b>{{ support_email }}</b>. Tell us who you are and what you want
  to put in front of fans, and we'll answer with open spots and
  straight prices. No fine print — one price does the deal.</div>
</div>
""" + FOOTER + """
</div></body></html>
"""

# ---------------------------------------------------------------------------
# Sponsors (Dec 15, 2026): the businesses standing with AOBE Stats.
# Data-driven on purpose: when a real sponsor signs, add one entry
# here — name, logo (a file in static/), one-line blurb, link — and
# it shows on /sponsors. The list is EMPTY on purpose today: there
# are no sponsors yet, and this site never invents one. The founding
# spots below are what is for sale (prices live on /pro and are
# locked: $99 Sideline / $199 Starter / $349 Featured / $499 Title /
# $699 Whole Page, per month — do not restate prices here).
# ---------------------------------------------------------------------------
SPONSORS = []

FOUNDING_SPOTS = [
    {"tier": "Founding Whole Page Sponsor",
     "blurb": "An entire page on this site that belongs to your "
              "business alone — your name, your story, your offers."},
    {"tier": "Founding Title Sponsor",
     "blurb": "The top name on this page, and the top sponsor "
              "spot on the whole site."},
    {"tier": "Founding Featured Sponsor",
     "blurb": "A big place on this page, and a banner fans see "
              "every day."},
    {"tier": "Founding Starter Sponsor",
     "blurb": "Your name and your link on this page, in front of "
              "real fans."},
    {"tier": "Founding Sideline Sponsor",
     "blurb": "A place on this page — one of the first names "
              "fans will know."},
]

CHAT_PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="impact-site-verification" value="16b60947-09d0-4b5c-b70c-f4dfee4ec76c">
<meta name="flexoffers-website-verification" content="480fc9c5-d624-4ff7-8456-9c93df687f9c">
<meta name="fo-verify" content="480fc9c5-d624-4ff7-8456-9c93df687f9c">
<meta name="viewport" content="width=device-width, initial-scale=1">
<link rel="manifest" href="/manifest.json">
<title>Chat — AOBE Stats</title>
<style>""" + BASE_CSS + """
.chatwelcome { font-size: 18px; line-height: 1.5; color:#16283f;
  margin: 4px 0 14px; }
.chatrule { text-align:center; font-size: 22px; font-weight: 900;
  letter-spacing:.02em; color:#16283f; border-radius: 14px;
  padding: 13px 14px; margin-bottom: 16px;
  border: 3px solid #ffc933;
  background: linear-gradient(180deg,#ffe066 0%,#ffc933 45%,#f5a300 100%);
  box-shadow: 0 2px 8px rgba(245,163,0,.4); }
.chatlog { background:#ffffff; border:1px solid #e3dcc8; border-radius:16px;
  padding: 10px 16px; height: 430px; overflow-y: auto;
  box-shadow: 0 2px 8px rgba(22,40,63,.07); }
.chatmsg { padding: 8px 0; }
.chatmsg + .chatmsg { border-top: 1px solid #f0ead6; }
.chatmsg .n { color:#0070f0; font-weight: 900; font-size: 16px; }
.chatmsg .t { color:#7d93a8; font-size: 13px; font-weight: 700;
  margin-left: 8px; white-space: nowrap; }
.chatmsg .b { font-size: 16px; line-height: 1.45; color:#16283f;
  overflow-wrap: anywhere; }
.chatempty { color:#44586e; font-weight: 700; font-size: 16px;
  text-align:center; padding: 26px 10px; }
.chatbar { display:flex; gap:8px; flex-wrap:wrap; margin-top: 14px; }
.chatbar input { font-size: 17px; padding: 12px; border: 2px solid #d8cfae;
  border-radius: 10px; font-family: inherit; color:#16283f; }
#chatname { flex: 0 1 170px; min-width: 120px; }
#chatbody { flex: 1 1 220px; }
#chatpost { flex: 0 0 auto; min-height: 50px; padding: 12px 26px;
  border: none; border-radius: 999px; cursor: pointer; font-size: 18px;
  font-weight: 900; letter-spacing:.03em; color:#ffffff;
  background: linear-gradient(180deg,#00a0f0 0%,#0090f0 45%,#0070f0 100%);
  box-shadow: 0 2px 8px rgba(0,112,240,.4); }
#chatpost:active { filter: brightness(.93); }
.chaterr { color:#7c1d1d; font-weight: 700; font-size: 15px;
  min-height: 21px; margin-top: 8px; }
</style></head>
<body>
""" + HEADER + """
<div class="wrap">
<h3 class="block">The Chat Room</h3>
<p class="chatwelcome">This is your room. Talk stats with everybody, trade advice, share your picks, and help the next person read the numbers.</p>
<div class="chatrule">One rule: be nice.</div>
<div class="chatlog" id="chatlog" aria-live="polite">
  <div class="chatempty" id="chatempty">Loading the room&hellip;</div>
</div>
<div class="chatbar">
  <input id="chatname" type="text" maxlength="24" autocomplete="off"
    placeholder="Your name" aria-label="Your name">
  <input id="chatbody" type="text" maxlength="300" autocomplete="off"
    placeholder="Talk stats&hellip;" aria-label="Your message">
  <button id="chatpost" type="button">Post</button>
</div>
<div class="chaterr" id="chaterr"></div>
<script>
(function () {
  var log = document.getElementById('chatlog');
  var empty = document.getElementById('chatempty');
  var nameEl = document.getElementById('chatname');
  var bodyEl = document.getElementById('chatbody');
  var postBtn = document.getElementById('chatpost');
  var errEl = document.getElementById('chaterr');
  var lastId = 0, shown = {}, loaded = false;
  try { nameEl.value = localStorage.getItem('aobeChatName') || ''; }
  catch (e) {}
  nameEl.addEventListener('change', function () {
    try { localStorage.setItem('aobeChatName', nameEl.value); } catch (e) {}
  });
  function nearBottom() {
    return log.scrollHeight - log.scrollTop - log.clientHeight < 120;
  }
  function addMsg(m) {
    if (shown[m.id]) return;
    var row = document.createElement('div');
    row.className = 'chatmsg';
    var n = document.createElement('span');
    n.className = 'n'; n.textContent = m.name;
    var t = document.createElement('span');
    t.className = 't';
    t.textContent = new Date(m.ts).toLocaleTimeString([], {
      hour: 'numeric', minute: '2-digit'});
    var b = document.createElement('div');
    b.className = 'b'; b.textContent = m.body;
    row.appendChild(n); row.appendChild(t); row.appendChild(b);
    log.appendChild(row);
    shown[m.id] = row;
    if (m.id > lastId) lastId = m.id;
  }
  function applyData(d) {
    var stick = nearBottom() || !loaded;
    var keep = {};
    (d.ids || []).forEach(function (id) { keep[id] = 1; });
    Object.keys(shown).forEach(function (id) {
      if (!keep[id]) { shown[id].remove(); delete shown[id]; }
    });
    (d.messages || []).forEach(addMsg);
    loaded = true;
    if (empty) {
      empty.textContent = Object.keys(shown).length ?
        '' : 'Nobody has said a word yet — yours can be the first.';
      empty.style.display = Object.keys(shown).length ? 'none' : '';
    }
    if (stick) log.scrollTop = log.scrollHeight;
  }
  function poll() {
    fetch('/chat/messages?after=' + lastId, {cache: 'no-store'})
      .then(function (r) { return r.json(); })
      .then(applyData)
      .catch(function () {});
  }
  function post() {
    var body = bodyEl.value.trim();
    if (!body) { errEl.textContent = 'Write a message first.'; return; }
    postBtn.disabled = true;
    fetch('/chat/post', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({name: nameEl.value, body: body})
    }).then(function (r) {
      return r.json().then(function (d) { return {ok: r.ok, d: d}; });
    }).then(function (res) {
      postBtn.disabled = false;
      if (res.ok && res.d.ok) {
        bodyEl.value = '';
        errEl.textContent = '';
        if (res.d.message) addMsg(res.d.message);
        log.scrollTop = log.scrollHeight;
        poll();
      } else {
        errEl.textContent = (res.d && res.d.error) || 'That did not post — try again.';
      }
    }).catch(function () {
      postBtn.disabled = false;
      errEl.textContent = 'That did not post — try again.';
    });
  }
  postBtn.addEventListener('click', post);
  bodyEl.addEventListener('keydown', function (e) {
    if (e.key === 'Enter') post();
  });
  poll();
  setInterval(poll, 5000);
})();
</script>
""" + FOOTER + """
</div></body></html>
"""

SPONSORS_PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<link rel="manifest" href="/manifest.json">
<title>Our Sponsors — AOBE Stats</title>
<meta name="description" content="The businesses standing with AOBE Stats. Founding sponsor spots are open — be one of the first names here.">
<link rel="canonical" href="https://aobestats.com/sponsors">
<style>""" + BASE_CSS + """</style></head>
<body>
""" + HEADER + """
<div class="wrap">
<h3 class="block">Our Sponsors</h3>
<div class="move">
  <div class="note">These are the businesses standing with AOBE
  Stats. Their support keeps every stat on this site free for
  everybody. When you can, give them your business — and tell them
  AOBE Stats sent you.</div>
</div>
{% if sponsors %}
{% for s in sponsors %}
<div class="move" style="margin-top:14px">
  {% if s.logo %}<p style="text-align:center; margin:0 0 10px;"><img src="{{ url_for('static', filename=s.logo) }}" alt="{{ s.name }}" style="max-width:220px; width:100%; height:auto;"></p>{% endif %}
  <div class="ttl" style="text-align:center;">{{ s.name }}</div>
  <div class="note" style="text-align:center;">{{ s.blurb }}</div>
  <p style="text-align:center; margin-top:12px;"><a class="probtn" href="{{ s.url }}" target="_blank" rel="noopener">Visit {{ s.name }}</a></p>
</div>
{% endfor %}
{% else %}
<div class="move" style="margin-top:14px">
  <div class="ttl">Be the first name here</div>
  <div class="note">This page is new, and it is empty on purpose —
  we will not make up sponsors we do not have. The founding spots
  below are open right now. The businesses that take them will be
  the first names on this page, and fans remember who stood here
  first.</div>
</div>
{% endif %}

<h3 class="block">Founding spots — open now</h3>
{% for spot in founding_spots %}
<div class="sponsorbox">
  <p class="sponsorbox-tag">OPEN SPOT</p>
  <p style="font-weight:900; font-size:18px; color:#16283f; margin:0 0 4px;">{{ spot.tier }}</p>
  <p class="sponsorbox-pitch">{{ spot.blurb }} <b>This spot is open.</b></p>
</div>
{% endfor %}

<div class="move" style="margin-top:14px">
  <div class="ttl">Claim a founding spot</div>
  <div class="note">See the spots and the straight prices on our
  Advertise page. One price does the deal — no fine print.</div>
  <a class="probtn big" href="{{ url_for('pro_page') }}">See spots &amp; prices</a>
</div>
""" + STORE_AD + FOOTER + """
</div></body></html>
"""

# Baseball coming-soon page (Dec 22, 2026 — Randy's order:
# "we could put something up there for baseball. Some kind of
# message or something"). A static, honest message page: there
# is NO baseball data on the site yet (the feed starts with
# Spring Training, February 2027), so the page says exactly
# that and shows nothing else. It calls no provider, reads no
# slate, and renders the same whether the stats vendor is up
# or down — a message page must never go bare and must never
# invent numbers.
BASEBALL_PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<link rel="manifest" href="/manifest.json">
<title>Baseball — AOBE Stats</title>
<meta name="description" content="Baseball is coming to AOBE Stats — Spring Training, February 2027. Live scores and the full numbers that matter. No fake numbers, ever.">
<link rel="canonical" href="https://aobestats.com/baseball">
<style>""" + BASE_CSS + """</style></head>
<body>
""" + HEADER + """
<div class="wrap">
<h3 class="block">Baseball</h3>
<div class="move">
  <div class="note">Baseball is coming to AOBE Stats.
  Spring Training — February 2027. Live scores and the full
  numbers that matter, every game — same as football and
  basketball. Until then, no fake numbers. When there's no
  game, there's nothing to show — and we'd rather show you
  nothing than something made up. Educated bets, not educated
  guesses.</div>
</div>
""" + FOOTER + """
</div></body></html>
"""

PRIVACY = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<link rel="manifest" href="/manifest.json">
<title>Privacy Policy — AOBE Stats</title>
<meta name="description" content="What AOBE Stats collects, why, and what we never do with it — in plain words.">
<link rel="canonical" href="https://aobestats.com/privacy">
<style>""" + BASE_CSS + """</style></head>
<body>
""" + HEADER + """
<div class="wrap">
<h3 class="block">Privacy Policy</h3>
<div class="move">
  <div class="note">Plain words, no fine print. This page says what
  AOBE Stats collects, why we collect it, and what we never do with
  it. Last updated December 15, 2026.</div>
</div>

<div class="move" style="margin-top:14px">
  <div class="ttl">What we collect</div>
  <div class="note">
    <ul>
      <li>Your email address, if you make an account. That is how
      you sign in.</li>
      <li>Your password, stored scrambled. We cannot read it.</li>
      <li>Visit counts. We count which pages fans open, and how
      many, so we know what is working and what is not.</li>
      <li>If you email us, we keep that email so we can answer
      you.</li>
    </ul>
  </div>
</div>

<div class="move" style="margin-top:14px">
  <div class="ttl">Cookies</div>
  <div class="note">Cookies here do two jobs: keep you signed in,
  and keep the site working right. Nothing else. We do not use
  cookies to follow you around other sites.</div>
</div>

<div class="move" style="margin-top:14px">
  <div class="ttl">What we never do</div>
  <div class="note">
    <ul>
      <li>We never sell your personal information. Not to anyone,
      not ever.</li>
      <li>We do not take bets. AOBE Stats is not a sportsbook.</li>
      <li>The site is free, and we do not take payments on it. No
      card numbers and no bank details — we never see them and
      never store them.</li>
    </ul>
  </div>
</div>

<div class="move" style="margin-top:14px">
  <div class="ttl">Your choices</div>
  <div class="note">Want your account and your information deleted?
  Email us at <b>{{ support_email }}</b> and we will take care of
  it. Questions about this page? Same email — we answer fast.</div>
</div>
""" + FOOTER + """
</div></body></html>
"""

SLIP = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="impact-site-verification" value="16b60947-09d0-4b5c-b70c-f4dfee4ec76c">
<meta name="flexoffers-website-verification" content="480fc9c5-d624-4ff7-8456-9c93df687f9c">
<meta name="fo-verify" content="480fc9c5-d624-4ff7-8456-9c93df687f9c">
<meta name="viewport" content="width=device-width, initial-scale=1">
<link rel="manifest" href="/manifest.json">
{% if any_live %}<meta http-equiv="refresh" content="30">{% endif %}
<title>My Ticket — AOBE Stats</title>
<style>""" + BASE_CSS + """</style></head>
<body>
""" + HEADER + """
<div class="wrap">
<h3 class="block">My Ticket{% if leg_count %} — {{ leg_count }} leg{{ 's' if leg_count != 1 }}{% endif %}</h3>
<p class="factnote" style="margin-bottom:14px">My Ticket — your planning
ticket. AOBE Stats doesn't take bets; build your parlay here, then copy
it into your sportsbook app.</p>
""" + STORE_AD + """
{% if viewer_pro %}
<p class="factnote" style="margin-bottom:14px">Tap <b>OVER</b> or
<b>UNDER</b> on any player to add a leg. This ticket is for planning —
it doesn't place a bet.</p>
{% endif %}
{% if not viewer_pro %}
<div class="locked">
  <div class="big">🔒 My Ticket is a Pro feature</div>
  <p>Tap <b>OVER</b> or <b>UNDER</b> on any player's prop and the leg
  lands here — one ticket for your whole parlay, across every game,
  that you can copy and take with you.</p>
  {% if free_sunday %}
  <p><b>🏈 Today only:</b> Pro is free till midnight — a free account
  opens this, no card.</p>
  <a class="probtn big" href="{{ url_for('signup') }}">Create free account — free</a>
  {% endif %}
  <a class="probtn big" href="{{ url_for('pro_page') }}">Unlock with Pro — $9.99/mo</a>
  {% if not user %}<p style="margin-top:10px">Already paid? <a href="{{ url_for('login') }}" style="color:#0a7cff; font-weight:800">Sign in</a></p>{% endif %}
</div>
{% elif groups %}
{% if summary %}
<div class="ticksum {{ summary.cls }}">
  <div class="v">{{ summary.verdict }}</div>
  <div class="c">{{ summary.counts }} — graded live from the game stats, leg by leg below.</div>
</div>
{% endif %}
{% for grp in groups %}
<div class="propteam">{{ grp.game_label }}</div>
<div class="move">
  {% for it in grp.entries %}
  <div class="slipitem">
    <div><div class="lab"><span class="legnum">Leg {{ it.leg_no }}</span> · {{ it.label }}</div>
      {% if it.bet_text %}<div class="det">{{ it.bet_text }}</div>{% endif %}
      {% if it.line_note %}<div class="det">{{ it.line_note }}</div>{% endif %}
      {% if it.tracking %}<div class="det track">{{ it.tracking }}</div>{% endif %}
      {% if it.detail and not it.bet_text %}<div class="det">{{ it.detail }}</div>{% endif %}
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
  <div class="note" style="margin-bottom:10px">Copy your ticket and paste
  it into your sportsbook app or your notes — your ticket, your call.</div>
  <textarea id="sliptext" rows="{{ text_rows }}" readonly>{{ ticket_text }}</textarea>
  <button class="slipbtn gold" type="button" id="copybtn" style="margin-top:12px">Copy my ticket</button>
  <span id="copied" style="margin-left:10px; font-weight:800; color:#2e7d4f"></span>
</div>

<form method="post" action="{{ url_for('slip_clear') }}" onsubmit="return confirm('Clear your whole ticket? This cannot be undone.')" style="margin-top:16px; text-align:center">
  <button class="slipx" type="submit">Clear ticket</button>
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
  <div class="big">Your ticket is empty</div>
  <p>Head to any game, open a player, and tap <b>OVER</b> or <b>UNDER</b>
  on a prop — your first leg will be waiting for you here. Add legs
  from as many games as you like; that is what a parlay is.</p>
  <a class="probtn big" href="{{ url_for('home') }}">See today's games</a>
</div>
{% endif %}
""" + FOOTER + """
</div></body></html>
"""

LOGIN = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="impact-site-verification" value="16b60947-09d0-4b5c-b70c-f4dfee4ec76c">
<meta name="flexoffers-website-verification" content="480fc9c5-d624-4ff7-8456-9c93df687f9c">
<meta name="fo-verify" content="480fc9c5-d624-4ff7-8456-9c93df687f9c">
<meta name="viewport" content="width=device-width, initial-scale=1">
<link rel="manifest" href="/manifest.json">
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
<meta name="impact-site-verification" value="16b60947-09d0-4b5c-b70c-f4dfee4ec76c">
<meta name="flexoffers-website-verification" content="480fc9c5-d624-4ff7-8456-9c93df687f9c">
<meta name="fo-verify" content="480fc9c5-d624-4ff7-8456-9c93df687f9c">
<meta name="viewport" content="width=device-width, initial-scale=1">
<link rel="manifest" href="/manifest.json">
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
<meta name="impact-site-verification" value="16b60947-09d0-4b5c-b70c-f4dfee4ec76c">
<meta name="flexoffers-website-verification" content="480fc9c5-d624-4ff7-8456-9c93df687f9c">
<meta name="fo-verify" content="480fc9c5-d624-4ff7-8456-9c93df687f9c">
<meta name="viewport" content="width=device-width, initial-scale=1">
<link rel="manifest" href="/manifest.json">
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
  <div class="vals"><span>Props board <b>{{ today_counts.get('props', 0) }}</b></span>
    <span>Hawk's Edge <b>{{ today_counts.get('edge', 0) }}</b></span></div>
  <div class="vals"><span>Store taps <b>{{ today_store }}</b></span></div>
  <div class="note">Today's total: {{ today_total }} · All-time total: {{ all_time }}</div>
</div>
<h3 class="block">Last 14 days</h3>
<div class="logwrap">
<table class="log">
  <tr><th>Day</th><th>Home</th><th>Game</th><th>Player</th><th>Pro</th><th>Props</th><th>Edge</th><th>Store</th><th>Total</th></tr>
  {% for d in days %}
  <tr><td>{{ d.day }}</td><td>{{ d.counts.get('home', 0) }}</td><td>{{ d.counts.get('game', 0) }}</td><td>{{ d.counts.get('player', 0) }}</td><td>{{ d.counts.get('pro', 0) }}</td><td>{{ d.counts.get('props', 0) }}</td><td>{{ d.counts.get('edge', 0) }}</td><td>{{ d.store }}</td><td>{{ d.total }}</td></tr>
  {% endfor %}
</table>
</div>
<p class="factnote">Counts only — no IPs and no visitor details are stored.</p>
<h3 class="block">Where visits come from</h3>
<div class="move">
  <div class="note">Colorado today: <b>{{ co_today }}</b> of {{ us_today }} US visits whose state could be placed ({{ co_pct }}%). Place counting started Dec 30, 2026 — earlier visits were never placed, so this table only fills from here.</div>
</div>
<div class="logwrap">
<table class="log">
  <tr><th>Place</th><th>Today</th><th>All-time</th></tr>
  {% for r in state_today %}
  <tr><td>{{ r.place }}</td><td>{{ r.count }}</td><td>{{ state_all.get(r.place, 0) }}</td></tr>
  {% endfor %}
</table>
</div>
<p class="factnote">A visit's state is tallied in the moment from its internet address, and the address itself is thrown away — never stored. States are a good-faith estimate: a VPN or a phone carrier's gateway can place a visit in the wrong state. Place data: DB-IP (db-ip.com).</p>
<h3 class="block">All AOBE sites</h3>
<div class="logwrap">
<table class="log">
  <tr><th>Site</th><th>Today</th><th>All-time</th></tr>
  {% for r in domain_rows %}
  <tr><td>{{ r.domain }}</td><td>{{ r.today }}</td><td>{{ r.all_time }}</td></tr>
  {% endfor %}
</table>
</div>
<p class="factnote">Beacon counts from the other AOBE sites — today is the Denver day. AOBE Stats itself is counted natively in the totals above.</p>
""" + FOOTER + """
</div></body></html>
"""

ADMIN_CHAT = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<link rel="manifest" href="/manifest.json">
<title>Chat room — AOBE Stats admin</title>
<style>""" + BASE_CSS + """
.chatadm { padding: 10px 0; }
.chatadm + .chatadm { border-top: 1px solid #eee7d3; }
.chatadm .n { color:#0070f0; font-weight: 900; font-size: 16px; }
.chatadm .t { color:#7d93a8; font-size: 13px; font-weight: 700;
  margin-left: 8px; }
.chatadm .b { font-size: 16px; line-height: 1.45; color:#16283f;
  overflow-wrap: anywhere; margin: 3px 0 8px; }
</style></head>
<body>
""" + HEADER + """
<div class="wrap">
<h3 class="block">Chat room — private admin</h3>
<p class="factnote" style="margin-bottom:12px">The latest
{{ rows|length }} messages in the room, newest first. Remove takes
a message out of the room for everybody.</p>
{% if rows %}
{% for m in rows %}
<div class="chatadm">
  <span class="n">{{ m.name }}</span><span class="t">{{ m.when }}</span>
  <div class="b">{{ m.body }}</div>
  <form method="post" action="{{ url_for('admin_chat_remove') }}">
    <input type="hidden" name="key" value="{{ key }}">
    <input type="hidden" name="id" value="{{ m.id }}">
    <button class="slipx" type="submit">Remove</button>
  </form>
</div>
{% endfor %}
{% else %}
<div class="locked"><div class="big">The room is empty</div>
<p>No messages yet.</p></div>
{% endif %}
""" + FOOTER + """
</div></body></html>
"""

ADMIN_BILLBOARD = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<link rel="manifest" href="/manifest.json">
<title>Billboard — AOBE Stats admin</title>
<style>""" + BASE_CSS + """</style></head>
<body>
""" + HEADER + """
<div class="wrap">
<h3 class="block">Billboard — the headline on every page</h3>
<div class="move">
  <div class="ttl">What the billboard is for</div>
  <p>Whatever you type here shows at the top of <b>every page</b> on
  the site — big, gold, headline-style — until you clear it. Use it
  for a headline ("1,000 visits today — thank you!"), a game-night
  note ("Thursday Night Football: full numbers live"), or a service
  apology when something is down. One or two short lines read best.
  It flashes a few times to catch the eye, then stays up long
  enough to read at an easy pace — no speed reading — on a loop.</p>
  {% if current %}
  <div class="ttl">Now showing</div>
  <p><b>{{ current }}</b></p>
  {% else %}
  <p><b>The billboard is blank right now</b> — nothing is showing
  on the site.</p>
  {% endif %}
  <form method="post" action="{{ url_for('admin_billboard', key=key) }}">
    <p><textarea name="message" rows="3" maxlength="300"
      style="width:100%; font-size:17px; padding:10px; box-sizing:border-box;">{{ current }}</textarea></p>
    <p>
      <button type="submit" name="action" value="set"
        style="font-size:16px; font-weight:800; padding:10px 18px;">Set billboard</button>
      <button type="submit" name="action" value="clear"
        style="font-size:16px; font-weight:800; padding:10px 18px;">Clear billboard</button>
    </p>
  </form>
  <form method="post" action="{{ url_for('admin_billboard', key=key) }}">
    <p><b>Alert tone:</b>
    {% if tone_on %}ON — when an alert takes the billboard over,
    the sign sounds its alert tone (where a visitor's browser
    allows sound).{% else %}OFF — alerts take the billboard over
    in silence.{% endif %}
    The monthly test sounds the tone either way, so the sound
    itself stays proven.</p>
    <p>
      {% if tone_on %}
      <button type="submit" name="action" value="tone_off"
        style="font-size:16px; font-weight:800; padding:10px 18px;">Turn alert tone OFF</button>
      {% else %}
      <button type="submit" name="action" value="tone_on"
        style="font-size:16px; font-weight:800; padding:10px 18px;">Turn alert tone ON</button>
      {% endif %}
    </p>
  </form>
  <div class="note">Changes go live right away and stay up through
  restarts and redeploys until you clear them.</div>
</div>
<div class="move">
  <div class="ttl">Community alert layer — AMBER + weather</div>
  <p>When a real alert is active for Colorado, it <b>takes the
  billboard over</b> — AMBER alerts first, then severe weather
  warnings — with the official headline word for word. When the
  alert ends, your message above comes back on its own. Weather
  comes from the National Weather Service; AMBER alerts come
  from FEMA IPAWS (the EAS feed). Both are checked about every
  minute.</p>
  {% if alerts.poller_stale %}
  <p style="color:#b00020; font-weight:800; font-size:17px;">
  &#9888; ALERT POLLER STALE — no completed check in over
  {{ alerts.stale_minutes }} minutes. A live alert might not
  reach the board. The watch re-arms itself as pages load; if
  this warning is still here in 15 minutes, the server needs
  a look.</p>
  {% endif %}
  <p>Last check: <b>{{ alerts.last_poll_label }}</b>
  (last full success: {{ alerts.last_ok_label }})<br>
  {% if alerts.amber %}
  AMBER: <b>{{ alerts.amber.headline }}</b>
  (until {{ alerts.amber.expires_label }})<br>
  {% else %}AMBER: none active<br>{% endif %}
  {% if alerts.silver %}
  Silver: <b>{{ alerts.silver.headline }}</b>
  (until {{ alerts.silver.expires_label }})<br>
  {% else %}Silver: none active<br>{% endif %}
  {% if alerts.weather %}
  Weather: <b>{{ alerts.weather.headline }}</b>
  ({{ alerts.weather_count }} qualifying warning(s),
  until {{ alerts.weather.expires_label }})<br>
  {% else %}Weather: no qualifying warning<br>{% endif %}
  {% if alerts.errors %}Last check had trouble:
  {{ alerts.errors }}<br>{% endif %}
  {% if effective and effective[1] %}
  On the board right now: <b>{{ effective[2] }}</b> —
  {{ effective[0] }}
  {% endif %}</p>
  <div class="ttl">Alert test</div>
  <p>The test puts the board into alert mode with a clearly
  marked TEST message for 20 minutes, then clears itself. Run
  it about once a month so the board is proven, not just
  promised. Last test run: <b>{{ alerts.test_last }}</b>.</p>
  {% if alerts.test_skip_last %}
  <p style="color:#b00020; font-weight:800;">
  &#9888; Last scheduled test was SKIPPED
  ({{ alerts.test_skip_last }}) — a district emergency was
  active, and a test never replaces a live district order.</p>
  {% endif %}
  {% if alerts.test_active %}
  <p><b>A test is running now</b> — it clears itself at
  {{ alerts.test_until_label }}, or stop it early:</p>
  {% endif %}
  <form method="post" action="{{ url_for('admin_billboard', key=key) }}">
    <p>
      <button type="submit" name="action" value="test_start"
        style="font-size:16px; font-weight:800; padding:10px 18px;">Start alert test</button>
      <button type="submit" name="action" value="test_stop"
        style="font-size:16px; font-weight:800; padding:10px 18px;">Stop test</button>
    </p>
  </form>
</div>
<div class="move">
  <div class="ttl">District Emergency</div>
  {% if alerts.district_error %}
  <p style="background:#b00020; color:#ffffff; font-weight:900;
    font-size:18px; padding:12px 14px; border-radius:8px;">
  &#9888; {{ alerts.district_error }}</p>
  {% endif %}
  {% if alerts.district_active %}
  <p style="background:#b00020; color:#ffffff; font-weight:900;
    font-size:18px; padding:12px 14px; border-radius:8px;">
  &#9888; DISTRICT EMERGENCY ACTIVE — since
  {{ alerts.district_since_label }}<br>
  Showing on every page: {{ alerts.district_message }}<br>
  {% if alerts.district_via == 'code' %}Fired by activation
  code: {{ alerts.district_code_label }}{% else %}Fired from
  this admin page{% endif %}</p>
  {% endif %}
  <p>A district's own emergency order. While it is active it is
  the <b>only</b> thing the sign shows — above the test, above
  AMBER, above weather — in the emergency face. Clear it (this
  page only) and whatever is current underneath (a live alert,
  or the owner's message) comes back on its own. The alert
  watch underneath keeps running the whole time; this touches
  the sign's display and nothing else.</p>
  <p>Plain limits, never softened: this is one more screen, not
  a lockdown system. It reaches screens with a page open, rides
  the sign's ~60-second check-in, and never replaces the
  district's own protocol.</p>
  <div class="ttl">Three deliberate taps — no typing in the moment</div>
  <p>The big button fires the district's wording exactly as
  set below — but only on the <b>third</b> tap, with a short
  pause between taps. That is deliberate: one tap alone never
  fires it, so an accidental touch cannot set off a lockdown.
  Taps that come faster than the pause do not count, and if
  you stop partway the count quietly resets after a few
  seconds. Nothing to type, nothing to fill in.</p>
  <form method="post" action="{{ url_for('admin_billboard', key=key) }}">
    <p>
      {% if alerts.push.units %}
      <p><label for="district_unit" style="font-weight:700;">If this emergency is at ONE school or building, pick it:</label><br>
      <select id="district_unit" name="district_unit" style="font-size:16px; padding:8px 10px; max-width:100%;">
        <option value="">The whole district / company (no single building)</option>
        {% for u in alerts.push.units %}<option value="{{ u }}">{{ u }}</option>{% endfor %}
      </select><br>
      A picked building gets the full alert on its sign and its
      phones. Every other enrolled phone gets a notification
      that an emergency is happening there — the other
      buildings' signs stay calm. Leave it on the whole
      district when the emergency is everywhere.</p>
      {% endif %}
      <button type="submit" name="action" value="district_activate"
        style="display:block; width:100%; background:#b00020; color:#ffffff; border:0; border-radius:12px; font-size: clamp(22px, 5vw, 32px); font-weight:900; padding: 22px 14px;">{% if alerts.district_tap_step == 1 %}1 OF 3 — TAP AGAIN{% elif alerts.district_tap_step == 2 %}2 OF 3 — TAP AGAIN{% else %}{{ alerts.district_wording }}{% endif %}</button>
    </p>
    <p style="font-weight:700;">Tap 3 times — half a second apart — to fire. One tap alone never fires it.</p>
    <p>
      <button type="submit" name="action" value="district_clear"
        style="display:block; width:100%; background:#16283f; color:#ffffff; border:0; border-radius:12px; font-size: clamp(20px, 4.5vw, 28px); font-weight:900; padding: 18px 14px;">CLEAR — RESTORE THE SIGN</button>
    </p>
  </form>
  {% if alerts.district_readiness %}
  <p>Readiness self-check (runs silently with the weekly
  public test): <b>{{ alerts.district_readiness }}</b></p>
  {% endif %}
  <div class="ttl">District wording — set in advance</div>
  <p>The big button and every activation code fire exactly
  this text. Change it here in calm times; in the moment,
  nobody types anything.</p>
  <form method="post" action="{{ url_for('admin_billboard', key=key) }}">
    <p><textarea name="district_wording" rows="2" maxlength="300"
      style="width:100%; font-size:17px; padding:10px; box-sizing:border-box;">{{ alerts.district_wording }}</textarea></p>
    <p>
      <button type="submit" name="action" value="district_wording_set"
        style="font-size:16px; font-weight:800; padding:10px 18px;">Save wording</button>
    </p>
  </form>
  <div class="ttl">Activation codes — who else can push it</div>
  <p>One link per person or place the district chooses —
  front office, teachers, coaches, whoever sees it first.
  Opening a link shows the one big button; three deliberate
  taps (a short pause between each) fire the wording above,
  and the log below records which code fired
  and when. <b>Codes can only activate — they can never
  clear.</b> Clearing happens only on this page. Revoke a
  code the moment it should stop working.</p>
  <form method="post" action="{{ url_for('admin_billboard', key=key) }}">
    <p><input type="text" name="district_code_label" maxlength="80"
      placeholder="Who or where — e.g. Front office, Mrs. Lee Room 12"
      style="width:100%; font-size:16px; padding:10px; box-sizing:border-box;"></p>
    <p>
      <button type="submit" name="action" value="district_code_new"
        style="font-size:16px; font-weight:800; padding:10px 18px;">Generate activation code</button>
    </p>
  </form>
  {% if dcodes %}
  <table class="log">
    <tr><td>Who / where</td><td>Activation link</td><td>Status</td><td></td></tr>
    {% for c in dcodes %}
    <tr>
      <td>{{ c.label }}<br><span style="font-weight:400;">made {{ c.created_label }}</span></td>
      <td style="word-break:break-all; font-weight:400;">{% if c.revoked %}—{% else %}{{ c.link }}{% endif %}</td>
      <td>{% if c.revoked %}REVOKED{% else %}LIVE{% endif %}</td>
      <td>{% if not c.revoked %}
        <form method="post" action="{{ url_for('admin_billboard', key=key) }}">
          <input type="hidden" name="district_code_id" value="{{ c.id }}">
          <button type="submit" name="action" value="district_code_revoke"
            style="font-size:14px; font-weight:800; padding:6px 12px;">Revoke</button>
        </form>{% endif %}</td>
    </tr>
    {% endfor %}
  </table>
  {% else %}
  <p>No activation codes yet.</p>
  {% endif %}
  {% if dlog %}
  <div class="ttl">District log</div>
  <table class="log">
    {% for e in dlog %}
    <tr><td>{{ e.stamp }}</td>
    <td>{% if e.event == 'activate' %}ACTIVATED{% if e.via == 'code' %} by code: {{ e.code_label }}{% else %} by admin{% endif %}{% else %}CLEARED by admin{% endif %}</td></tr>
    {% endfor %}
  </table>
  {% endif %}
</div>
<div class="move">
  <div class="ttl">Phone companion — alerts on employees' phones</div>
  <p>The sign warns people who are looking at the site. The phone
  companion pushes the <b>same</b> warnings — severe weather in
  full detail and AMBER Alerts — to <b>every</b> subscribed
  phone. A district emergency fired at one building fans out
  in two rings: that building's phones get the full alert, and
  every other phone gets a notification that an emergency is
  happening there — while the other buildings' signs stay
  calm. Alerts arrive
  with sound and vibration; there is no mute anywhere in AOBE
  Alert, on purpose. The scheduled test exercises the phones
  too. Ordinary billboard messages never push — they stay on
  the sign. AOBE Alert is a supplemental safety layer, never a
  replacement for 911 or the district's own systems.</p>
  {% if alerts.push.enabled %}
  <p><b>{{ alerts.push.count }}</b> phone(s) subscribed on this
  site (list: {{ alerts.push.site }}).</p>
  {% if alerts.push.units %}
  <p>Schools / buildings on this site:
  {% for u in alerts.push.units %}<b>{{ u }}</b>
  ({{ alerts.push.unit_counts.get(u, 0) }} phone(s)){% if not loop.last %} · {% endif %}{% endfor %}.
  Weather and AMBER alerts go to every phone. In an emergency
  fired at one building, that building's phones get the full
  alert and the rest get a notification — the two rings.</p>
  {% endif %}
  {% if alerts.push.last %}
  <p>Last fan-out: {{ alerts.push.last.at }} —
  {{ alerts.push.last.sent }} sent,
  {{ alerts.push.last.failed }} failed,
  {{ alerts.push.last.gone }} gone (dead subscriptions,
  removed automatically).</p>
  {% else %}
  <p>No fan-out has run yet.</p>
  {% endif %}
  {% else %}
  <p><b>The companion is OFF</b> — its libraries are missing or
  AOBE_PUSH_DISABLE is set. The sign is unaffected.</p>
  {% endif %}
</div>
""" + FOOTER + """
</div></body></html>
"""


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

def _tonight_numbers(game_id):
    """Season scoring lines for one Tonight matchup, read ONLY
    from the corrected pipeline's caches (the game page's own
    pregame shell first, then the light scoring window — the same
    order the Edge board reads). Returns {"away": "...", "home":
    "..."} formatted lines, or None when neither cache holds the
    game: the matchup then renders cleanly with no numbers rather
    than waiting on — or inventing — a build."""
    w = None
    shell_cached = getattr(provider, "pregame_cached", None)
    if shell_cached is not None:
        try:
            w = season_scoring(shell_cached(game_id))
        except Exception:
            w = None
    if w is None:
        window_cached = getattr(provider, "scoring_window_cached",
                                None)
        if window_cached is not None:
            try:
                w = window_cached(game_id)
            except Exception:
                w = None
    if not w:
        return None
    apf, apa, hpf, hpa = w
    return {
        "away": f"{apf:.1f} scored · {apa:.1f} allowed per game",
        "home": f"{hpf:.1f} scored · {hpa:.1f} allowed per game",
    }


def _tonight_board(sport="", league=""):
    """The home page's empty-board fallback (Dec 16, 2026): when
    no live or final games are on the board, show the persisted
    upcoming fixtures — matchups + Denver start times, each
    linking to its game page, season numbers only where the
    corrected pipeline has already cached them. Today's remaining
    games under a "Tonight" heading; when today has none left, the
    next day that has games, labeled with its day and date. Pure
    read of the durable fixtures — no fetch, no wait, and never a
    score or a live label on a game that has not started. Returns
    None when no fixtures are persisted (the page then renders its
    clean empty state, exactly as before)."""
    try:
        fixtures = provider.upcoming_games()
    except Exception:
        return None
    now = datetime.now(DENVER)
    days = {}
    for g in fixtures:
        if g.get("league") not in DATA_LEAGUES:
            continue
        if sport and g.get("sport") != sport:
            continue
        if league and g.get("league") != league:
            continue
        ts = g.get("start_ts")
        if not ts:
            continue
        try:
            start = datetime.fromtimestamp(float(ts), tz=DENVER)
        except (TypeError, ValueError, OverflowError, OSError):
            continue
        if start <= now:
            continue  # already tipped: never present as upcoming
        days.setdefault(start.date(), []).append((start, g))
    if not days:
        return None
    day = min(days)
    entries = sorted(days[day], key=lambda p: p[0])
    if day == now.date():
        label = "Tonight"
    elif day == (now + timedelta(days=1)).date():
        label = f"Tomorrow — {day.strftime('%a %b %-d')}"
    else:
        label = day.strftime("%a %b %-d")
    leagues = []
    for start, g in entries:
        entry = {
            "id": g["id"], "league": g["league"],
            "away": g["away"], "home": g["home"],
            "time": start.strftime("%-I:%M %p"),
            "numbers": _tonight_numbers(g["id"]),
        }
        for block in leagues:
            if block["league"] == g["league"]:
                block["games"].append(entry)
                break
        else:
            leagues.append({"league": g["league"],
                            "games": [entry]})
    order = {name: i for i, name in enumerate(LEAGUE_ORDER)}
    leagues.sort(key=lambda b: order.get(b["league"], 99))
    return {"label": label, "leagues": leagues}


@app.route("/")
def home():
    games = provider.todays_games()
    for g in games:
        g["card_line"] = card_line(g)
    # Only real-data leagues ever reach a board. The mock slates for
    # sports whose feeds have not lit up (hockey, soccer, baseball)
    # stay hidden everywhere; those sports get a coming-soon page.
    games = [g for g in games if g["league"] in DATA_LEAGUES]
    if not games:
        # Restart seed (dial-in item 1): serve the last real board
        # persisted in the durable store until the keeper lands a
        # fresh slate — never a bare page, never sample games.
        seeded = _board_snap_load("games")
        if seeded:
            games = seeded
            for g in games:
                g["card_line"] = card_line(g)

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

    # UFC 335 event page: the MMA tab and the UFC league tab both land
    # on tonight's verified card (feed overlay inside ufc_event_view).
    if league == "UFC" or sport == "mma":
        if request.args.get("fragment") == "board":
            return _board_fragment(render_template_string(
                UFC_PAGE, event=ufc_event_view(),
                sport_items=sport_items, league_items=league_items,
            ))
        return render_template_string(
            UFC_PAGE, event=ufc_event_view(),
            sport_items=sport_items, league_items=league_items,
        )

    # Coming soon: a sport with no live-data league on the board yet
    # (no leagues at all, like MMA — or leagues whose feeds have not lit
    # up, like hockey/soccer/baseball), or a single league (e.g. WNBA)
    # whose data has not lit up. No fake stats, ever.
    soon = None
    if league and league in SOON_OVERRIDES:
        soon = dict(SOON_OVERRIDES[league])
    elif sport and not any(lg in DATA_LEAGUES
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
    # Home is scores only (owner direction, Dec 13 2026 restructure):
    # no featured-props strip, no teasers — props live on /props.
    # Empty board (Dec 16, 2026): fall back to the Tonight board —
    # persisted upcoming matchups + start times — so a daytime
    # visitor or a sponsor prospect never lands on a bare page.
    # When games exist, this stays None and the page is unchanged.
    tonight = None
    if not view:
        tonight = _tonight_board(sport=sport, league=league)
    canon = SITE_URL + "/"
    qs = []
    if sport:
        qs.append(f"sport={sport}")
    if league:
        qs.append(f"league={league}")
    if qs:
        canon += "?" + "&".join(qs)
    ctx = dict(
        games=view,
        leagues=leagues,
        league_names=LEAGUE_NAMES,
        sport_items=sport_items,
        league_items=league_items,
        canonical=canon,
        tonight=tonight,
    )
    if request.args.get("fragment") == "board":
        return _board_fragment(render_template_string(HOME, **ctx))
    return render_template_string(HOME, **ctx)


def _game_meta_desc(g, league_name):
    """Search-shaped description for one game page, built only from
    what the feed actually gave us: the teams, the league, the
    status or start time, the final score when there is one, and
    the line when the feed carries one. Nothing invented."""
    head = f"{g['away']} vs {g['home']} ({league_name})"
    if g["status"] == "live":
        body = "live score, team stats, player props and line movement"
    elif g["status"] == "final" and g.get("away_score") is not None \
            and g.get("home_score") is not None:
        body = (f"final score {g['away']} {g['away_score']}, "
                f"{g['home']} {g['home_score']} — team stats, "
                "player props and the closing line")
    else:
        body = f"{g['detail']} — team stats, player props and the line"
    desc = f"{head}: {body} on AOBE Stats."
    if g.get("spread_now") or g.get("total_now"):
        desc += f" Line: {card_line(g)}."
    return desc


def _game_jsonld(g, league_name):
    """SportsEvent structured data from the game's real fields.
    Anything the feed does not provide (venue, and the start time
    when no timestamp came with the game) is omitted from the
    block — never filled in."""
    event = {
        "@context": "https://schema.org",
        "@type": "SportsEvent",
        "name": f"{g['away']} vs {g['home']}",
        "sport": league_name,
        "url": f"{SITE_URL}/game/{g['id']}",
        "homeTeam": {"@type": "SportsTeam", "name": g["home"]},
        "awayTeam": {"@type": "SportsTeam", "name": g["away"]},
        "eventStatus": {
            "live": "https://schema.org/EventLive",
            "final": "https://schema.org/EventCompleted",
        }.get(g["status"], "https://schema.org/EventScheduled"),
    }
    ts = g.get("start_ts")
    if ts:
        try:
            event["startDate"] = datetime.fromtimestamp(
                float(ts), tz=timezone.utc).isoformat()
        except (TypeError, ValueError, OverflowError, OSError):
            pass
    return json.dumps(event)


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
    players = provider.players_for_game(game_id)
    _annotate_prop_moves(players, game_id)
    pregame = provider.pregame(game_id)
    # Player-page links resolve through one map: feed name -> slug
    # for every props-layer player in this game. A name that does
    # not resolve renders as plain text, never a dead link.
    page_slugs = {}
    for p in players:
        page_slugs.setdefault(apisports.slugify(p["name"]), p["slug"])
    if g.get("live_players"):
        # A Live Player Stats row links to the player's prop choices
        # only when that player actually has a page (a props-layer
        # player for this game). Rows are matched to players by feed
        # name -> slug, the same key the props layer is built on.
        for side in ("away", "home"):
            block = g["live_players"].get(side) or {}
            for r in block.get("rows", []):
                r["player_slug"] = page_slugs.get(
                    apisports.slugify(r.get("name") or ""))
    if pregame:
        # Pregame leaders get the same treatment (Dec 13, 2026):
        # the leaders table was the one player list on the page
        # with no way through to a player page.
        for t in pregame.get("teams") or []:
            for leader in t.get("leaders") or []:
                leader["slug"] = page_slugs.get(
                    apisports.slugify(leader.get("name") or ""))
    labels = list(g["stats"]["away"].keys())
    prop_groups = []
    for abbr, team in ((g["away_abbr"], g["away"]), (g["home_abbr"], g["home"])):
        ps = [p for p in players if p["team_abbr"] == abbr]
        if ps:
            prop_groups.append({"team": team, "abbr": abbr, "players": ps})
    league_name = LEAGUE_NAMES.get(g["league"], g["league"])
    ctx = dict(
        g=g, mv=movement(g), stat_labels=labels,
        league_name=league_name,
        prop_groups=prop_groups, hist=history_rows(g),
        charts=line_charts(g), moves=latest_moves(g), pregame=pregame,
        meta_desc=_game_meta_desc(g, league_name),
        jsonld=_game_jsonld(g, league_name),
    )
    if request.args.get("fragment") == "board":
        return _board_fragment(render_template_string(GAME, **ctx))
    return render_template_string(GAME, **ctx)


@app.route("/fight/<slug>")
def fight_page(slug):
    view = ufc_fight_view(slug)
    if view is None:
        abort(404)
    if request.args.get("fragment") == "board":
        return _board_fragment(render_template_string(
            FIGHT_PAGE, fight=view))
    return render_template_string(FIGHT_PAGE, fight=view)


@app.route("/player/<slug>")
def player_page(slug):
    p = provider.player(slug)
    if p is None:
        abort(404)
    _annotate_prop_moves([p], p["game_id"])
    return render_template_string(
        PLAYER, p=p, g=provider.game(p["game_id"]),
        league_name=LEAGUE_NAMES.get(p["league"], p["league"]),
    )


@app.route("/pro")
def pro_page():
    # Free era: /pro is the sponsor/affiliate page. If the paywall
    # is ever switched back on, the original Pro sales page
    # (PRO_LEGACY, kept intact) returns with it.
    if PRO_PAYWALL:
        return render_template_string(PRO_LEGACY)
    return render_template_string(PRO)


@app.route("/sponsors")
def sponsors_page():
    # The businesses standing with AOBE Stats, from the SPONSORS
    # list in code (empty today — honestly empty, never invented),
    # plus the founding spots that are open for sale.
    return render_template_string(
        SPONSORS_PAGE, sponsors=SPONSORS,
        founding_spots=FOUNDING_SPOTS)


@app.route("/baseball")
def baseball_page():
    # Baseball coming-soon (Dec 22, 2026): a static message
    # page only — no provider call, no slate read, nothing that
    # can go bare or invent a number. The feed arrives with
    # Spring Training, February 2027; until then this page is
    # the whole story, told straight.
    return render_template_string(BASEBALL_PAGE)


# ---------------------------------------------------------------------------
# The Chat Room (Dec 20, 2026 — Randy's order).
#
# One open room for the whole site at /chat: visitors talk stats
# back-and-forth and trade advice. No account needed — the site is
# free, and friction kills a room. A visitor picks a display name
# (kept in their own browser), types, and posts; every open room
# refreshes by polling every few seconds.
#
# The room has exactly ONE posted rule, in the owner's words:
# "One rule: be nice." The plumbing in this section — a length
# cap, a per-poster pace limit, plain-text-only messages rendered
# as text, and a quiet standard profanity filter that swaps in
# asterisks — is house mechanics, not posted policy. Randy reads
# the room like anyone, and at /admin/chat (same key as
# /admin/stats) he sees the latest messages with a one-click
# Remove for the day somebody breaks the one rule.
#
# Messages live in the durable database (the _db() store: Turso
# in production, the local file in dev), so the room survives
# restarts and deploys. The room holds the newest CHAT_KEEP
# messages; older ones roll off as new ones land.
# ---------------------------------------------------------------------------

CHAT_KEEP = 200          # messages the room holds
CHAT_MAX_BODY = 300      # characters in one message
CHAT_MAX_NAME = 24       # characters in a display name
CHAT_MIN_GAP_S = 3.0     # seconds between one poster's posts
CHAT_BURST_MAX = 12      # one poster's posts per minute, hard stop
CHAT_BURST_WINDOW_S = 60.0

# A standard profanity wordlist, kept quiet: a match swaps for
# asterisks of the same length. Plumbing — never a posted rule.
_CHAT_WORDS = (
    "fuck", "shit", "bitch", "bastard", "damn", "asshole", "dick",
    "pussy", "whore", "slut", "nigger", "nigga", "faggot", "fag",
    "cunt", "cock", "piss", "bullshit", "motherfucker", "fucker",
    "fucking", "shitty", "bitches", "douche", "jackass", "dumbass",
    "retard", "retarded",
)
_CHAT_WORD_RE = re.compile(
    r"\b(" + "|".join(re.escape(w) for w in _CHAT_WORDS) + r")\b",
    re.IGNORECASE)


def _chat_filter(text):
    return _CHAT_WORD_RE.sub(lambda m: "*" * len(m.group(0)), text)


def _chat_clean(text, cap):
    """One line of plain text: whitespace folded to single spaces,
    control characters dropped, hard-capped at `cap` characters."""
    text = re.sub(r"\s+", " ", str(text or "")).strip()
    text = "".join(ch for ch in text if ch.isprintable())
    return text[:cap].strip()


_chat_lock = threading.Lock()
_chat_posts = {}         # poster key -> [epoch seconds of recent posts]


def _chat_poster_key():
    """Who is posting, for pacing only — the first hop of
    X-Forwarded-For (the Render proxy chain) or the direct peer.
    Never stored with the message."""
    fwd = (request.headers.get("X-Forwarded-For") or "").split(",")
    first = fwd[0].strip() if fwd else ""
    return first or request.remote_addr or "unknown"


def _chat_rate_check(key, now):
    """(ok, error) for a post from `key` at `now`: at least
    CHAT_MIN_GAP_S since the last post, and at most CHAT_BURST_MAX
    posts inside the trailing window."""
    times = [t for t in _chat_posts.get(key, [])
             if now - t < CHAT_BURST_WINDOW_S]
    _chat_posts[key] = times
    if times and now - times[-1] < CHAT_MIN_GAP_S:
        return False, "Slow down — give it a few seconds between posts."
    if len(times) >= CHAT_BURST_MAX:
        return False, "Slow down — too many posts in the last minute."
    return True, ""


def _chat_recent(limit=CHAT_KEEP):
    conn = _db()
    rows = conn.execute(
        "SELECT id, name, body, created_at FROM chat_messages "
        "ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    conn.close()
    return [dict(r) for r in reversed(rows)]


def _chat_add(name, body):
    conn = _db()
    cur = conn.execute(
        "INSERT INTO chat_messages (name, body, created_at) "
        "VALUES (?, ?, ?)", (name, body, _now_iso()))
    mid = cur.lastrowid
    if not mid:
        mid = conn.execute(
            "SELECT MAX(id) AS m FROM chat_messages").fetchone()["m"]
    conn.execute(
        "DELETE FROM chat_messages WHERE id NOT IN "
        "(SELECT id FROM chat_messages ORDER BY id DESC LIMIT ?)",
        (CHAT_KEEP,))
    conn.commit()
    conn.close()
    return mid


def _chat_public(m):
    try:
        ts = int(datetime.fromisoformat(
            m["created_at"]).timestamp() * 1000)
    except Exception:
        ts = 0
    return {"id": m["id"], "name": m["name"], "body": m["body"],
            "ts": ts}


@app.route("/chat")
def chat_page():
    return render_template_string(CHAT_PAGE)


@app.route("/chat/messages")
def chat_messages_feed():
    # The room's live feed: every message newer than `after`, plus
    # the ids of everything the room currently holds, so an open
    # room can also drop a message the admin removed.
    after = request.args.get("after", default=0, type=int) or 0
    room = _chat_recent()
    resp = jsonify({
        "messages": [_chat_public(m) for m in room if m["id"] > after],
        "ids": [m["id"] for m in room]})
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.route("/chat/post", methods=["POST"])
def chat_post():
    payload = request.get_json(force=True, silent=True) or {}
    name = _chat_clean(payload.get("name"), CHAT_MAX_NAME) or "Guest"
    body = _chat_clean(payload.get("body"), CHAT_MAX_BODY)
    if not body:
        return jsonify({"ok": False,
                        "error": "Write a message first."}), 400
    key = _chat_poster_key()
    with _chat_lock:
        ok, why = _chat_rate_check(key, time.time())
        if not ok:
            return jsonify({"ok": False, "error": why}), 429
        name = _chat_filter(name)
        body = _chat_filter(body)
        mid = _chat_add(name, body)
        _chat_posts.setdefault(key, []).append(time.time())
    resp = jsonify({"ok": True, "message": {
        "id": mid, "name": name, "body": body,
        "ts": int(time.time() * 1000)}})
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.route("/admin/chat")
def admin_chat():
    if not _admin_ok(request.args.get("key", "")):
        abort(403)
    rows = []
    for m in reversed(_chat_recent()):
        try:
            when = datetime.fromisoformat(m["created_at"]) \
                .astimezone(DENVER).strftime("%b %d, %I:%M %p")
        except Exception:
            when = m["created_at"]
        rows.append({"id": m["id"], "name": m["name"],
                     "body": m["body"], "when": when})
    return render_template_string(
        ADMIN_CHAT, rows=rows, key=request.args.get("key", ""))


@app.route("/admin/chat/remove", methods=["POST"])
def admin_chat_remove():
    key = request.form.get("key", "")
    if not _admin_ok(key):
        abort(403)
    mid = request.form.get("id", default=0, type=int) or 0
    if mid:
        conn = _db()
        conn.execute("DELETE FROM chat_messages WHERE id = ?", (mid,))
        conn.commit()
        conn.close()
    return redirect(url_for("admin_chat", key=key))


@app.route("/sitemap.xml")
def sitemap():
    """Every public page a search engine should know: the boards,
    the league boards, and today's game pages. Built from the live
    slate, so it never lists a game that is not there."""
    urls = [f"{SITE_URL}/", f"{SITE_URL}/props", f"{SITE_URL}/edge",
            f"{SITE_URL}/chat", f"{SITE_URL}/pro",
            f"{SITE_URL}/sponsors", f"{SITE_URL}/privacy",
            f"{SITE_URL}/baseball"]
    for lg in DATA_LEAGUES:
        sport = LEAGUE_SPORT.get(lg)
        if sport:
            urls.append(f"{SITE_URL}/?sport={sport}&league={lg}")
    try:
        games = provider.todays_games()
    except Exception:
        games = []
    for g in games:
        if g["league"] in DATA_LEAGUES:
            urls.append(f"{SITE_URL}/game/{g['id']}")
    body = ['<?xml version="1.0" encoding="UTF-8"?>',
            '<urlset xmlns="http://www.sitemaps.org/schemas/'
            'sitemap/0.9">']
    for u in dict.fromkeys(urls):
        body.append(f"  <url><loc>{u.replace('&', '&amp;')}</loc></url>")
    body.append("</urlset>")
    resp = make_response("\n".join(body))
    resp.headers["Content-Type"] = "application/xml"
    return resp


@app.route("/robots.txt")
def robots_txt():
    resp = make_response(
        "User-agent: *\nAllow: /\n\n"
        f"Sitemap: {SITE_URL}/sitemap.xml\n")
    resp.headers["Content-Type"] = "text/plain"
    return resp


@app.route("/manifest.json")
def manifest():
    """Web app manifest for the Android app (TWA) build. The
    background color is the app icon's own electric blue, so the
    launch screen and the icon match; the theme color is the
    site's primary electric blue (#0090f0)."""
    body = {
        "name": "AOBE Stats",
        "short_name": "AOBE Stats",
        "start_url": "/",
        "display": "standalone",
        "background_color": "#007ad6",
        "theme_color": "#0090f0",
        "icons": [
            {"src": "/static/icon-192.png", "sizes": "192x192",
             "type": "image/png", "purpose": "any"},
            {"src": "/static/icon-512.png", "sizes": "512x512",
             "type": "image/png", "purpose": "any"},
        ],
    }
    resp = make_response(json.dumps(body, indent=2))
    resp.headers["Content-Type"] = "application/manifest+json"
    return resp


@app.route("/.well-known/assetlinks.json")
def assetlinks():
    """Digital Asset Links for the Android app (TWA): proves the
    app and this site belong together, so the app opens full
    screen with no browser bar. The contents live in
    data/assetlinks.json so the Play signing fingerprint can be
    filled in later without a code change."""
    path = os.path.join(app.root_path, "data", "assetlinks.json")
    try:
        with open(path, encoding="utf-8") as fh:
            body = fh.read()
    except OSError:
        abort(404)
    resp = make_response(body)
    resp.headers["Content-Type"] = "application/json"
    return resp


@app.route("/aobe-alert-logo.webp")
def aobe_alert_logo():
    """The AOBE Alert logo that bookends the billboard (beginning
    and end, full banner height — owner rule, Dec 16 2026). The
    file ships at the repo root next to app.py; served here the
    same way assetlinks.json is, with a long cache lifetime since
    the mark does not change. A missing file is a plain 404 and
    the billboard renders without the caps (see _billboard_logo_ok).
    """
    path = os.path.join(app.root_path, _BILLBOARD_LOGO_FILE)
    try:
        with open(path, "rb") as fh:
            body = fh.read()
    except OSError:
        abort(404)
    resp = make_response(body)
    resp.headers["Content-Type"] = "image/webp"
    resp.headers["Cache-Control"] = "public, max-age=604800"
    return resp


@app.route("/colorado-flag.png")
def colorado_flag():
    """The Colorado state flag that caps the billboard ends
    (owner request, Dec 29 2026). The file ships at the repo root
    next to app.py and is served the same way as the AOBE Alert
    logo; a missing file is a plain 404 and the billboard renders
    without the flag (the img removes itself on error)."""
    path = os.path.join(app.root_path, "colorado-flag.png")
    try:
        with open(path, "rb") as fh:
            body = fh.read()
    except OSError:
        abort(404)
    resp = make_response(body)
    resp.headers["Content-Type"] = "image/png"
    resp.headers["Cache-Control"] = "public, max-age=604800"
    return resp


@app.route("/google5f7637d7ef94e813.html")
def google_site_verification():
    """Google Search Console ownership verification file. Google
    checks this exact path and body to prove aobestats.com belongs
    to Randy's Google account. Do not remove: Search Console must
    stay verified."""
    resp = make_response(
        "google-site-verification: google5f7637d7ef94e813.html")
    resp.headers["Content-Type"] = "text/html; charset=utf-8"
    return resp


@app.route("/privacy")
def privacy_page():
    return render_template_string(PRIVACY)


# ---------------------------------------------------------------------------
# Player props hit-rate board (build 1-5, item 1).
#
# Every prop the props layer has built for today's games, ranked by
# hit rate on one page — the discovery surface the player pages
# never had (they were getting zero visits). Free sees the top 10;
# Pro sees the whole board. The board is built from data the app
# already fetched (provider.props_board), so it costs no extra
# upstream requests; early in the day it is honestly empty.
# ---------------------------------------------------------------------------

_PROPS_FREE_COUNT = 10
_EDGE_FREE_COUNT = 3
# Was: the cap on games the Edge build warmed before its
# deadline. The board build no longer warms anything (Dec 15,
# 2026 night fix — the warm flood competed for the shared fetch
# pool with the very builds the board needed, and the keeper /
# warmer keep the layers warm off the request path), so the
# constant is retired; the whole slate is read from cache.
_EDGE_ENRICH_CAP = 64
# Dec 15, 2026 (night): the windows read no longer carries a
# deadline at all — it reads provider caches only (see
# _build_edge_rows), which are dict lookups, so the whole slate
# is read every build. The 1s deadline it replaces was the
# board's starvation: it broke the gather after the first
# unbuilt shell, two or three games in, every build, all night.

# Hawk's Edge board cache (Dec 13, 2026 speed pass): building the
# board pays the slate read plus a bounded enrich warm, which put
# every /edge visit at ~3.5s live — the one page still above
# Randy's open-fast mark. The board is a daily mismatch ranking,
# not a live ticker, so it is computed once and served from cache
# for _EDGE_CACHE_TTL_S; a stale board is served as-is while one
# background thread rebuilds it (stale-while-revalidate), so no
# visitor after the first pays the build. Scores themselves stay
# live on the home and game pages, which are not cached here.
# Dec 15, 2026 (the ≤2s rule): the warm inside a build is capped
# at 1s, and the background keeper below keeps the board built
# continuously, so the first visitor after a deploy finds it
# ready instead of paying the build at all.
_EDGE_CACHE_TTL_S = 75
_edge_cache = {"at": 0.0, "rows": None}
_edge_cache_lock = threading.Lock()
_edge_refreshing = False


def _build_edge_rows():
    games = [g for g in provider.todays_games()
             if g["league"] in DATA_LEAGUES]
    # Season scoring windows (Dec 15, 2026 — the light-slate
    # fix; rebuilt the same night after the live board stood
    # empty through the live window). The first version read
    # shells through the blocking pregame() under a 1s
    # deadline, live games first, after flooding the shared
    # fetch pool with a 64-game enrich warm: the first game
    # without a built shell paid the full 2s layer wait, the
    # deadline broke the gather two or three games in, and the
    # only shells in the system all evening sat in different
    # leagues, each pool too small to deal a row. The board
    # build is now a pure read of provider caches, whole slate,
    # no deadline and no warm flood (the keeper and the warmer
    # do the building, off this path):
    #   * a cached pregame shell's Season row first — it is the
    #     game page's own number;
    #   * else the game's light scoring window (the board's
    #     own results-only build, kept warm by the warmer —
    #     see provider.scoring_window);
    #   * a game with neither is kicked so its light build
    #     starts now and joins the next board build.
    # Glance stats ride along on the slate dicts exactly as
    # before, whenever enrichment has landed them.
    windows = {}
    shell_cached = getattr(provider, "pregame_cached", None)
    window_cached = getattr(provider, "scoring_window_cached", None)
    window_kick = getattr(provider, "scoring_window_kick", None)
    for g in games:
        w = None
        if shell_cached is not None:
            try:
                w = season_scoring(shell_cached(g["id"]))
            except Exception:
                w = None
        if w is None and window_cached is not None:
            try:
                w = window_cached(g["id"])
            except Exception:
                w = None
        if w:
            windows[g["id"]] = w
        elif window_kick is not None:
            try:
                window_kick(g["id"])
            except Exception:
                pass
    if windows:
        try:
            return provider.hawks_edge(games, windows=windows)
        except TypeError:
            pass
    return provider.hawks_edge(games)


def _edge_kick():
    """Start ONE background Edge rebuild if none is running.
    Used by the stale-board path and by the keeper, so the board
    is rebuilt by whoever notices first — never by a visitor
    waiting on it."""
    global _edge_refreshing
    import time as _time
    with _edge_cache_lock:
        if _edge_refreshing:
            return
        _edge_refreshing = True

    def _refresh():
        global _edge_refreshing
        try:
            fresh = _build_edge_rows()
            with _edge_cache_lock:
                # An empty build is the ABSENCE of data (provider
                # caches still cold after a restart), not fresh
                # data: never let it overwrite a board that is
                # already showing rows — above all the snapshot
                # seed that covers exactly this gap (Dec 19, 2026
                # seed-race fix; see _seed_edge_cache). An empty
                # build over an empty/None cache still stores, so
                # the honest empty state keeps its fast path.
                if fresh or not _edge_cache.get("rows"):
                    _edge_cache["rows"] = fresh
                    _edge_cache["at"] = _time.time()
        except Exception:
            pass
        finally:
            with _edge_cache_lock:
                _edge_refreshing = False

    threading.Thread(target=_refresh, daemon=True).start()


def _edge_rows():
    """Board rows from cache when possible. First-ever build is
    synchronous but bounded (the slate read is served stale or
    in-flight by the provider, and the enrich warm is capped at
    1s), and the keeper normally has the board built before any
    visitor asks; after that, fresh rows serve instantly and
    stale rows serve while a single background rebuild runs."""
    import time as _time
    now = _time.time()
    with _edge_cache_lock:
        rows, at = _edge_cache["rows"], _edge_cache["at"]
    if rows is not None:
        if now - at >= _EDGE_CACHE_TTL_S:
            _edge_kick()
        return rows
    _seed_edge_cache()
    with _edge_cache_lock:
        seeded = _edge_cache["rows"]
    if seeded is not None:
        return seeded
    fresh = _build_edge_rows()
    with _edge_cache_lock:
        _edge_cache["rows"] = fresh
        _edge_cache["at"] = _time.time()
    return fresh


# ---------------------------------------------------------------------------
# Background keeper (Dec 15, 2026 — the owner's ≤2s rule: EVERY
# page opens in 2 seconds or less, cold or warm).
#
# The pattern this replaces: a visitor's request discovering stale
# or missing data and paying the feed crawl itself — the cold
# slate build on /, the stacked layer builds on a game page, the
# first Edge build (13-15s in production). Now a keeper thread
# does the crawling on a short tick, off the request path:
# refresh the slates, warm the day's game layers (which is also
# what fills the /props board's caches), and keep the Edge board
# built. Requests then only ever read ready data: fresh, or
# stale-but-real while a refresh runs behind them — the
# stale-while-revalidate contract the slate, the player layers
# and the Edge board all follow now. Freshness rules are
# unchanged: statuses still come from the feed's own fields, and
# a board with nothing real behind it renders its honest empty
# state instead of waiting.
#
# The keeper runs only in the real serving app (a real feed key,
# no mock mode, the warmer opt-in set at the top of this file).
# Tests and tooling import this module keyless or in mock mode
# and never start it.
# ---------------------------------------------------------------------------

_KEEPER_TICK_S = 20
_keeper_started = False
_keeper_thread = None
_keeper_lock = threading.Lock()


def _keeper_wanted():
    if os.environ.get("AOBE_WARM_LIVE") != "1":
        return False
    if os.environ.get("AOBE_ALLOW_MOCK"):
        return False
    try:
        return any(getattr(sp, "api_key", None)
                   for sp in provider.providers.values())
    except Exception:
        return False


def _keeper_tick():
    """One upkeep pass. Every step is best-effort: a feed failure
    leaves the last ready data in place and the next tick tries
    again."""
    import time as _time
    try:
        # Pays the cold slate build at boot, on this thread —
        # after that the slates stay inside their TTLs, so a
        # request's slate read is a copy, never a crawl.
        provider.todays_games()
    except Exception:
        pass
    try:
        # Warm the day's game detail layers (enrichment, props,
        # pre-game windows) across both real providers; each
        # warmer self-bounds and self-cadences.
        for sp in list(provider.providers.values()):
            warm = getattr(sp, "_maybe_warm_live", None)
            if warm is not None:
                warm()
    except Exception:
        pass
    try:
        # Seed the Edge cache from the durable snapshot BEFORE
        # this tick's kick can store an empty cold build over the
        # top of it (Dec 19, 2026 seed race: the first tick's
        # empty build made rows non-None for the life of the
        # process, so the request-path seed in _edge_rows could
        # never run). _seed_edge_cache self-gates: it no-ops
        # unless rows is None and a valid snapshot exists.
        _seed_edge_cache()
        with _edge_cache_lock:
            rows, at = _edge_cache["rows"], _edge_cache["at"]
        if rows is None or _time.time() - at >= _EDGE_CACHE_TTL_S:
            _edge_kick()
    except Exception:
        pass
    try:
        # Billboard alert layer: poll the NWS + IPAWS feeds on
        # their own ~5-minute gate, off the request path.
        _alerts_maybe_poll()
    except Exception:
        pass
    try:
        # Visit counts: flush the in-memory aggregates noted by
        # _count_visit (the response path itself does no store IO).
        _visit_flush()
    except Exception:
        pass
    try:
        # Dial-in item 1: keep the durable board snapshots fresh so
        # a restart never empties the boards.
        _board_snap_persist()
    except Exception:
        pass
    try:
        # Dec 22, 2026: the props supply watchdog — if the board
        # stays empty past its snapshot window while prop
        # fetches are due, force a refresh and log it loudly
        # (see _props_supply_watchdog).
        if not _SAFE_MODE:
            _props_supply_watchdog()
    except Exception:
        pass
    try:
        # Dec 24, 2026: the per-game props supply pass — a due
        # game missing from a NON-empty board still gets its
        # line refresh and build kicked, even while the warmer
        # is budget-gated (see _props_supply_pass).
        if not _SAFE_MODE:
            _props_supply_pass()
    except Exception:
        pass
    try:
        # Dec 22, 2026 (safeguards): surface-state pass — log a
        # SAFEGUARD line the moment any surface degrades or
        # empties, and again when it recovers. The surfaces must
        # report themselves; nobody should have to find a bare
        # page by hand ever again.
        _safeguard_pass()
    except Exception:
        pass


def _keeper_loop():
    import time as _time
    while True:
        try:
            _keeper_tick()
        except Exception:
            pass
        _time.sleep(_KEEPER_TICK_S)


def _start_keeper():
    """Start the keeper — and RE-ARM it if its thread has died.
    The old shape trusted a once-set flag forever: a dead keeper
    could never come back, and with it the alert poller, the
    board warmer, everything — silently. Now the thread itself
    is the truth: before_request calls this on every request,
    so the next page load after a keeper death revives it."""
    global _keeper_started, _keeper_thread
    with _keeper_lock:
        if _keeper_thread is not None:
            if _keeper_thread.is_alive():
                return
            _keeper_thread = None  # died — fall through, re-arm
        elif _keeper_started:
            return  # started once, unwanted here (tests/tooling)
        _keeper_started = True
    if not _keeper_wanted():
        return
    thread = threading.Thread(target=_keeper_loop, daemon=True,
                              name="aobe-keeper")
    with _keeper_lock:
        _keeper_thread = thread
    thread.start()
    if _SAFE_MODE:
        print("[aobe-stats] SAFE MODE: warmup, pipe and props supply "
              "are OFF — pages and login only (Dec 30, 2026).",
              flush=True)
    else:
        _start_warmup()
    # AOBE Live Sports pipe (Dec 25, 2026): the pipe thread
    # starts beside the keeper, under the same serving gates
    # (pipe.start checks them itself, plus its own kill
    # switch). It is ingest-only — no request path ever waits
    # on it — so a pipe failure can make our data older,
    # never the site slower.
    if _SAFE_MODE:
        pass  # pipe ingest stays off in safe mode (see _SAFE_MODE)
    else:
        try:
            _pipe.start()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Post-deploy warm-up self-check (Dec 18, 2026 — dial-in pass, item 3).
# After any deploy/restart, this thread exercises /, /props and /edge
# through the app's own test client until all three return 200 with
# the home board full and every page under 2 seconds, then records
# the result in the durable settings store (key warmup_last) and in
# the process log. The first real visitor never pays the cold cost,
# and the report is the app's own measurement, not a claim.
# ---------------------------------------------------------------------------

_WARMUP_MAX_ATTEMPTS = 45
_WARMUP_SLEEP_S = 10
_warmup_started = False
_warmup_lock = threading.Lock()


def _warmup_measure(client, path):
    started = time.time()
    try:
        resp = client.get(path)
        body = resp.get_data(as_text=True)
        return {"path": path, "status": resp.status_code,
                "seconds": round(time.time() - started, 2),
                "game_links": body.count("/game/")}
    except Exception as exc:
        return {"path": path, "status": 0,
                "seconds": round(time.time() - started, 2),
                "game_links": 0, "error": str(exc)[:120]}


def _warmup_selfcheck():
    client = app.test_client()
    result = None
    for attempt in range(1, _WARMUP_MAX_ATTEMPTS + 1):
        time.sleep(_WARMUP_SLEEP_S if attempt > 1 else 2)
        pages = [_warmup_measure(client, p)
                 for p in ("/", "/props", "/edge")]
        result = {"at": _now_iso(), "attempt": attempt, "pages": pages,
                  "ok": all(p["status"] == 200 and p["seconds"] < 2.0
                            for p in pages)
                  and pages[0]["game_links"] > 0}
        if result["ok"]:
            break
    try:
        _bb_setting_set("warmup_last", json.dumps(result))
    except Exception:
        pass
    print(f"[aobe-stats] warmup self-check: {json.dumps(result)}",
          flush=True)
    return result


def _start_warmup():
    global _warmup_started
    with _warmup_lock:
        if _warmup_started:
            return
        _warmup_started = True
    if not _keeper_wanted():
        return
    threading.Thread(target=_warmup_selfcheck, daemon=True,
                     name="aobe-warmup").start()


@app.before_request
def _keeper_lazy_start():
    # Covers a WSGI server importing the app (the __main__ block
    # below covers `python app.py`): the first request starts the
    # keeper; the call is a flag check after that.
    _start_keeper()
    return None


_props_empty_logged_at = {"at": 0.0}


def _props_empty_log():
    """Fail LOUD (in the log) when the props board renders empty —
    Dec 20, 2026: the board stood bare for 95+ minutes while every
    layer underneath failed silently. Throttled to one line per
    5 minutes, but the outage is on the record from its first
    empty page view."""
    now = time.time()
    if now - _props_empty_logged_at["at"] < 300.0:
        return
    _props_empty_logged_at["at"] = now
    print("[aobe-stats] PROPS BOARD EMPTY: provider board and "
          "durable snapshot both empty", flush=True)


def _props_board_age(now=None):
    """Age (seconds) of the newest prop-carrying player build
    behind the /props board, freshest across both families, or
    None when no build carries props. The board's last-good
    age for the degraded-mode label and /admin/health."""
    now = time.time() if now is None else now
    ages = []
    for sub in (getattr(provider, "providers", None) or {}).values():
        try:
            supply = sub.props_supply(now)
        except Exception:
            supply = {}
        if supply.get("newest_prop_build_age_s") is not None:
            ages.append(supply["newest_prop_build_age_s"])
    return min(ages) if ages else None


@app.route("/props")
def props_board():
    entries = provider.props_board(40)
    stale_note = ""
    if entries:
        # Degraded mode (Dec 22, 2026 safeguards): a board whose
        # newest prop-carrying build is older than the player
        # TTL is last-good data — serve it, and say so.
        age = _props_board_age()
        if age is not None and age > 900:
            stale_note = "Updating — showing the latest " \
                         "numbers we have."
    else:
        entries = _board_snap_load("props") or []
        if entries:
            # The live board is empty and the durable snapshot
            # is covering: real numbers, honestly labeled.
            stale_note = "Updating — showing the latest " \
                         "numbers we have."
    if not entries:
        _props_empty_log()
    user = current_user()
    pro = _viewer_is_pro(user)
    locked = 0
    if not pro and len(entries) > _PROPS_FREE_COUNT:
        locked = len(entries) - _PROPS_FREE_COUNT
        entries = entries[:_PROPS_FREE_COUNT]
    return render_template_string(
        PROPS, entries=entries, locked_count=locked,
        props_stale_note=stale_note,
        teams=provider.props_teams())


@app.route("/props/team/<league>/<abbr>")
def props_team(league, abbr):
    """One team's players in the props area: pick a player, land
    on his page — hit rates, last-10 log, tonight's matchup."""
    grp = provider.team_players(league, abbr)
    if grp is None:
        abort(404)
    return render_template_string(PROPS_TEAM, grp=grp)


@app.route("/edge")
def hawks_edge():
    # Rows come from _edge_rows(): the board build (slate read +
    # bounded enrich warm) runs at most once per cache window,
    # in the background after the first build, so this page opens
    # like the rest of the site instead of paying ~3.5s a visit.
    rows = _edge_rows()
    user = current_user()
    pro = _viewer_is_pro(user)
    locked = 0
    if not pro and len(rows) > _EDGE_FREE_COUNT:
        locked = len(rows) - _EDGE_FREE_COUNT
        rows = rows[:_EDGE_FREE_COUNT]
    if request.args.get("fragment") == "board":
        return _board_fragment(render_template_string(
            EDGE, rows=rows, locked_count=locked))
    return render_template_string(EDGE, rows=rows, locked_count=locked)


@app.route("/account")
def account_page():
    user = current_user()
    if not user:
        return redirect(url_for("login") + "?next=/account")
    return render_template_string(ACCOUNT)


# ---------------------------------------------------------------------------
# My Ticket — the Pro parlay planning ticket.
#
# A memory tool, nothing more: a member taps OVER or UNDER on a player
# prop and the pick is saved as a leg — player, market, the line at
# the moment of the pick, and the side — on one ticket that combines
# legs from as many games as the parlay needs. AOBE Stats takes no
# bets, links to no sportsbook, and never turns a ticket into a
# wager — the page says so. Adding is Pro-only: free and signed-out
# taps land on the /pro pitch.
# ---------------------------------------------------------------------------

@app.route("/slip")
def slip_page():
    user = current_user()
    groups, ticket_text = [], ""
    leg_count = 0
    summary, any_live = None, False
    if user and _viewer_is_pro(user):
        conn = _db()
        rows = conn.execute(
            "SELECT * FROM slip_items WHERE user_id = ? ORDER BY id",
            (user["id"],)).fetchall()
        conn.close()
        legs = [dict(r) for r in rows]
        # Speed rule (Dec 13, 2026): warm every game on the ticket
        # — detail layers and props layers — in parallel under one
        # 2-second deadline before grading anything, so a ticket
        # spanning six cold games opens in ~2s instead of paying
        # six bounded waits in a row. The grading below then reads
        # caches; anything still building lands for the next view
        # (the page auto-refreshes while a leg is live).
        try:
            provider.warm_games(
                [leg.get("game_id") for leg in legs], players=True)
        except Exception:
            pass
        # One fetch per game on the ticket, shared by the ordering,
        # the live tracking, and the line-now comparison.
        games_by_id, players_cache = {}, {}
        try:
            slate_index = {g["id"]: i for i, g in
                           enumerate(provider.todays_games())}
        except Exception:
            slate_index = {}
        for leg in legs:
            gid = leg.get("game_id")
            game = None
            if gid:
                if gid not in games_by_id:
                    try:
                        games_by_id[gid] = provider.game(gid)
                    except Exception:
                        games_by_id[gid] = None
                game = games_by_id[gid]
            leg["bet_text"] = _leg_bet_text(leg)
            leg["tracking"] = ""
            leg["_value"] = None
            leg["_gstatus"] = None
            if game is not None:
                leg["_gstatus"] = game.get("status")
                value = _leg_live_value(game, leg)
                leg["_value"] = value
                if value is not None:
                    leg["tracking"] = _leg_tracking(
                        game.get("status"), value, leg.get("line"),
                        leg.get("side") or "",
                        leg.get("market") or "")
            leg["line_note"] = ""
            leg["line_now"] = None
            if gid and leg.get("line") is not None and leg.get("side"):
                current = _leg_current_line(gid, leg, players_cache)
                if current is not None:
                    leg["line_now"] = current
                    note = (f"Your line: {_fmt_line(leg['line'])} · "
                            f"Line now: {_fmt_line(current)}")
                    if current != leg["line"]:
                        note += " ▲" if current > leg["line"] else " ▼"
                    leg["line_note"] = note
        groups = _ticket_groups(legs, games_by_id, slate_index)
        flat = []
        for grp in groups:
            for it in grp["entries"]:
                leg_count += 1
                it["leg_no"] = leg_count
                flat.append(it)
        summary = _ticket_summary(flat)
        any_live = any(leg.get("_gstatus") == "live" for leg in flat)
        if legs:
            lines = ["MY TICKET — AOBE Stats (aobestats.com)",
                     f"Member: {user['email']}", ""]
            if summary:
                lines.append(f"Ticket so far: {summary['verdict']}")
                lines.append(f"({summary['counts']})")
                lines.append("")
            for it in flat:
                line = f"Leg {it['leg_no']}: {it['label']}"
                if it["bet_text"]:
                    line += f" — {it['bet_text']}"
                elif it["detail"]:
                    line += f" — {it['detail']}"
                if it["game_label"]:
                    line += f" ({it['game_label']})"
                if (it.get("line_now") is not None
                        and it.get("line") is not None
                        and it["line_now"] != it["line"]):
                    line += f" · Line now: {_fmt_line(it['line_now'])}"
                lines.append(line)
                if it["tracking"]:
                    lines.append(f"   {it['tracking']}")
            lines.append("")
            lines.append(
                "AOBE Stats doesn't take bets — this ticket is for "
                "planning. Copy it into your sportsbook app.")
            ticket_text = "\n".join(lines)
    text_rows = (min(24, max(6, ticket_text.count("\n") + 2))
                 if ticket_text else 6)
    return render_template_string(
        SLIP, groups=groups, ticket_text=ticket_text,
        text_rows=text_rows, leg_count=leg_count,
        summary=summary, any_live=any_live)


@app.route("/ticket")
def ticket_page():
    return redirect(url_for("slip_page"))


@app.route("/slip/add", methods=["POST"])
def slip_add():
    user = current_user()
    if not user or not _viewer_is_pro(user):
        if not user and not PRO_PAYWALL:
            return redirect(url_for("login"))
        return redirect(url_for("pro_page") + "?slip=1")
    label = (request.form.get("label") or "").strip()[:120]
    if not label:
        return redirect(url_for("home"))
    # A leg is a bet: market + line + side. Anything less (a stale
    # form, a hand-rolled POST) falls back to a legacy label/detail
    # item rather than a half-built leg.
    side = (request.form.get("side") or "").strip()
    market = (request.form.get("market") or "").strip()[:80]
    stat_key = (request.form.get("stat") or "").strip()[:40]
    line = None
    if side in ("Over", "Under") and market:
        try:
            line = float(request.form.get("line"))
        except (TypeError, ValueError):
            line = None
    is_bet = side in ("Over", "Under") and bool(market) and line is not None
    if not is_bet:
        side, market, stat_key, line = "", "", "", None
    detail = "" if is_bet else (request.form.get("detail") or "").strip()[:240]
    try:
        game_id = int(request.form.get("game_id") or "")
    except (TypeError, ValueError):
        game_id = None
    player_key = (request.form.get("player") or "").strip()[:120]
    game_label = (request.form.get("game_label") or "").strip()[:160]
    source_url = (request.form.get("source_url") or "").strip()[:300]
    if not source_url.startswith("/") or source_url.startswith("//"):
        source_url = url_for("home")
    conn = _db()
    conn.execute(
        "INSERT INTO slip_items (user_id, created_at, label, detail, "
        "game_label, source_url, market, stat_key, line, side, "
        "game_id, player_key) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (user["id"], _now_iso(), label, detail, game_label, source_url,
         market, stat_key, line, side, game_id, player_key))
    conn.commit()
    conn.close()
    sep = "&" if "?" in source_url else "?"
    target = source_url + sep + "slip_added=1"
    if is_bet:
        target += "&" + urlencode({
            "added_player": label, "added_side": side,
            "added_line": _fmt_line(line), "added_stat": market})
    return redirect(target)


@app.route("/slip/remove", methods=["POST"])
def slip_remove():
    user = current_user()
    if not user or not _viewer_is_pro(user):
        if not user and not PRO_PAYWALL:
            return redirect(url_for("login"))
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
    if not user or not _viewer_is_pro(user):
        if not user and not PRO_PAYWALL:
            return redirect(url_for("login"))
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
    # Start the keeper BEFORE accepting requests, so its first
    # tick pays the cold slate build and the first visitor finds
    # warm boards (Dec 15, 2026 — the ≤2s rule).
    _start_keeper()
    port = int(os.environ.get("PORT", "5057"))
    app.run(host="0.0.0.0", port=port)
