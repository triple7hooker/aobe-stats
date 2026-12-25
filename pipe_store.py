"""Durable store for the AOBE Live Sports pipe.

Dec 25, 2026 — the pipe's own storage (design spec Part 3.3,
first tables). Two tables in the SAME durable database the
app already uses (Turso in production, local SQLite
otherwise), reached through the app's own `_db()` factory
handed in via register() — the pattern counter.py set and
stats_store.py followed, reused rather than reinvented.

`pipe_scores` — one row per (league, Denver day, ESPN event
id): the slate + score line the ESPN ingest last landed for
that game, in OUR row shape, stamped with when it landed.
The scores path reads these rows first (overlay + fallback
in provider.py); the vendor remains the identity source and
the fallback, never the other way around.

`pipe_attempts` — the attempt ledger (spec Part 3.4/3.5 in
miniature): EVERY ingest attempt writes one row — what was
asked, when, whether it landed, how many rows, and when it
landed nothing, WHY, in the ledger's closed reason
vocabulary. There are no silent zeros in this system: an
empty answer is a row here, not an absence. The ledger is
also the quota book: health reads attempts-per-window from
it, so the pipe's appetite is a number, not a guess.

FAILURE DOCTRINE (stats_store's, verbatim in spirit): this
store is additive cover, never a new way to break. Every
function swallows its own errors; an unregistered or
unreachable store answers empty/None, which is exactly the
pre-pipe behavior everywhere the pipe is read. Nothing in
here can raise into a page render, an ingest pass, or the
health builder.
"""

import threading
import time

_SCORES_SQL = (
    "CREATE TABLE IF NOT EXISTS pipe_scores ("
    "league TEXT NOT NULL, day TEXT NOT NULL, "
    "vendor_game_id TEXT NOT NULL, "
    "home_name TEXT, away_name TEXT, "
    "home_norm TEXT, away_norm TEXT, "
    "home_abbr TEXT, away_abbr TEXT, "
    "home_score INTEGER, away_score INTEGER, "
    "status TEXT, detail TEXT, start_ts REAL, "
    "updated_at REAL NOT NULL, "
    "PRIMARY KEY (league, day, vendor_game_id))")

_ATTEMPTS_SQL = (
    "CREATE TABLE IF NOT EXISTS pipe_attempts ("
    "at REAL NOT NULL, kind TEXT NOT NULL, "
    "league TEXT NOT NULL, ok INTEGER NOT NULL, "
    "rows INTEGER NOT NULL DEFAULT 0, "
    "reason TEXT, detail TEXT)")

_UPSERT_SQL = (
    "INSERT INTO pipe_scores "
    "(league, day, vendor_game_id, home_name, away_name, "
    "home_norm, away_norm, home_abbr, away_abbr, home_score, "
    "away_score, status, detail, start_ts, updated_at) "
    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
    "ON CONFLICT(league, day, vendor_game_id) DO UPDATE SET "
    "home_name = excluded.home_name, "
    "away_name = excluded.away_name, "
    "home_norm = excluded.home_norm, "
    "away_norm = excluded.away_norm, "
    "home_abbr = excluded.home_abbr, "
    "away_abbr = excluded.away_abbr, "
    "home_score = excluded.home_score, "
    "away_score = excluded.away_score, "
    "status = excluded.status, "
    "detail = excluded.detail, "
    "start_ts = excluded.start_ts, "
    "updated_at = excluded.updated_at")

_SELECT_DAY_SQL = (
    "SELECT vendor_game_id, home_name, away_name, home_abbr, "
    "away_abbr, home_score, away_score, status, detail, "
    "start_ts, updated_at FROM pipe_scores "
    "WHERE league = ? AND day = ? ORDER BY start_ts")

_factory = {"get_conn": None}
_ensure_lock = threading.Lock()
_ensured = {"done": False}
_pruned_at = {"at": 0.0}

_ATTEMPT_KEEP_S = 7 * 86400.0


def register(get_conn):
    """Hand the module the host app's connection factory
    (app.py's `_db()`). Called once at startup, beside the
    stats store's registration. Until it is called, every
    function below is a quiet no-op — the pre-pipe
    behavior."""
    _factory["get_conn"] = get_conn


def _conn():
    get_conn = _factory["get_conn"]
    if get_conn is None:
        return None
    return get_conn()


def _ensure_tables(conn):
    if _ensured["done"]:
        return
    with _ensure_lock:
        if _ensured["done"]:
            return
        conn.execute(_SCORES_SQL)
        conn.execute(_ATTEMPTS_SQL)
        conn.commit()
        _ensured["done"] = True


def _close(conn):
    if conn is not None:
        try:
            conn.close()
        except Exception:
            pass


def record_scores(league, day, rows, at):
    """Land one ingest's score rows for (league, day).
    Returns the number of rows stored. An empty `rows`
    stores NOTHING and returns 0 — an empty ingest can
    never displace what an earlier ingest landed (the
    store-layer rule from the design spec, Part 3.3); the
    caller logs the empty attempt in the ledger instead."""
    if not rows:
        return 0
    conn = None
    try:
        conn = _conn()
        if conn is None:
            return 0
        _ensure_tables(conn)
        stored = 0
        for r in rows:
            conn.execute(_UPSERT_SQL, (
                str(league), str(day), str(r["vendor_game_id"]),
                r.get("home_name"), r.get("away_name"),
                r.get("home_norm"), r.get("away_norm"),
                r.get("home_abbr"), r.get("away_abbr"),
                r.get("home_score"), r.get("away_score"),
                r.get("status"), r.get("detail"),
                r.get("start_ts"), float(at)))
            stored += 1
        conn.commit()
        return stored
    except Exception:
        return 0
    finally:
        _close(conn)


def load_scores(league, day):
    """All stored rows for (league, day), start-time order,
    as plain dicts. [] when the store holds none, is
    unregistered, or is unreachable — the caller treats all
    three as "the pipe has nothing", which is the honest
    pre-pipe answer."""
    conn = None
    try:
        conn = _conn()
        if conn is None:
            return []
        _ensure_tables(conn)
        out = []
        for row in conn.execute(
                _SELECT_DAY_SQL, (str(league), str(day))):
            out.append({
                "vendor_game_id": row[0], "home_name": row[1],
                "away_name": row[2], "home_abbr": row[3],
                "away_abbr": row[4], "home_score": row[5],
                "away_score": row[6], "status": row[7],
                "detail": row[8], "start_ts": row[9],
                "updated_at": row[10],
            })
        return out
    except Exception:
        return []
    finally:
        _close(conn)


def log_attempt(kind, league, ok, rows, reason=None,
                detail=None, at=None):
    """Write one ledger row for one ingest attempt. Called
    for EVERY attempt — landed, empty, or failed — by the
    pipe's ingest functions. Also prunes the ledger to its
    keep window at most hourly, so the book stays small
    enough to read during an outage, which is when it
    matters. Returns True when the row landed."""
    at = time.time() if at is None else float(at)
    conn = None
    try:
        conn = _conn()
        if conn is None:
            return False
        _ensure_tables(conn)
        conn.execute(
            "INSERT INTO pipe_attempts "
            "(at, kind, league, ok, rows, reason, detail) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (at, str(kind), str(league), 1 if ok else 0,
             int(rows or 0),
             str(reason) if reason else None,
             str(detail)[:200] if detail else None))
        if at - _pruned_at["at"] > 3600.0:
            _pruned_at["at"] = at
            conn.execute(
                "DELETE FROM pipe_attempts WHERE at < ?",
                (at - _ATTEMPT_KEEP_S,))
        conn.commit()
        return True
    except Exception:
        return False
    finally:
        _close(conn)


def league_summary(league, day, now=None):
    """Health's per-league read of the book: how fresh the
    stored scores are, how many games the pipe holds for
    the day, how many attempts the last 24h cost, and the
    most recent zero (an attempt that landed nothing) with
    its reason. All ages in seconds; missing facts are
    None, never invented."""
    now = time.time() if now is None else float(now)
    out = {"games_today": 0, "scores_age_s": None,
           "attempts_24h": 0, "last_ok_age_s": None,
           "last_zero_reason": None, "last_zero_age_s": None}
    conn = None
    try:
        conn = _conn()
        if conn is None:
            return out
        _ensure_tables(conn)
        row = conn.execute(
            "SELECT COUNT(*), MAX(updated_at) FROM "
            "pipe_scores WHERE league = ? AND day = ?",
            (str(league), str(day))).fetchone()
        if row is not None:
            out["games_today"] = int(row[0] or 0)
            if row[1] is not None:
                out["scores_age_s"] = max(0.0, now - row[1])
        row = conn.execute(
            "SELECT COUNT(*) FROM pipe_attempts "
            "WHERE league = ? AND at > ?",
            (str(league), now - 86400.0)).fetchone()
        if row is not None:
            out["attempts_24h"] = int(row[0] or 0)
        row = conn.execute(
            "SELECT MAX(at) FROM pipe_attempts "
            "WHERE league = ? AND ok = 1 AND rows > 0",
            (str(league),)).fetchone()
        if row is not None and row[0] is not None:
            out["last_ok_age_s"] = max(0.0, now - row[0])
        row = conn.execute(
            "SELECT at, reason FROM pipe_attempts "
            "WHERE league = ? AND (ok = 0 OR rows = 0) "
            "ORDER BY at DESC LIMIT 1",
            (str(league),)).fetchone()
        if row is not None:
            out["last_zero_age_s"] = max(0.0, now - row[0])
            out["last_zero_reason"] = row[1]
        return out
    except Exception:
        return out
    finally:
        _close(conn)
