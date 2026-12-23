"""Persistent last-good store for game-page team stats.

Dec 22, 2026 — the "never empty again" layer. All evening the
vendor (API-Sports) intermittently answered team-statistics
calls with HTTP 200 and an empty response, and the app's
last-good cover for that lived in process memory: the
in-client cache and the slate dicts. During a vendor drought
the grids had nothing to serve, and every restart wiped what
cover there was — finals worst of all, because a final's
numbers never change once landed, yet a cold process had
never landed them and could not buy them while the vendor
was answering empty.

This module is the durable twin of that memory. Every
team-stats payload the providers land (the mapped glance-grid
dict, both sides) is written through to a `team_stats_store`
table in the SAME durable store the app already uses for its
members, visits and domain counts (Turso in production,
local SQLite otherwise) — app.py hands in its own `_db()`
connection factory via register(), exactly the pattern
counter.py established for the domain counter, so the
connection pattern (libsql wrapper, env vars, schema
handling) is the app's own, reused, not reinvented.

One row per (sport, game): the providers fetch and map team
stats per game — both sides in one payload — so the game's
row is the natural grain. `landed_at` is the epoch the
payload's data actually landed (a landing served from the
client's stale cache writes its TRUE age, not the serve
time), and `is_final` marks a payload landed for a game that
was already final: those numbers can never change again, and
the providers treat a final-flagged row as permanent — served
forever, never re-bought.

Dec 22, 2026 (Statpad transition): a row also records WHICH
feed landed it — the optional `source` column ("apisports" /
"statpad"), added by a guarded migration so a store created
before tonight gains it in place. Source is bookkeeping for
the page's honest labeling (a stored serve can still say
whose numbers they are); it changes nothing about what is
stored or served. A store whose migration cannot run keeps
working exactly as before, with source simply unrecorded:
record() accepts and drops it, load_source() answers None.

FAILURE DOCTRINE: this store is additive cover, never a new
way to break. Every function here swallows its own errors.
If the factory was never registered (tests, tooling), or the
store is unreachable, or a payload will not serialize, the
functions quietly do nothing and reads answer None — which
is exactly today's behavior (memory cache only). Nothing in
here can raise into a page render, an enrich, or a warm pass.
"""

import json
import threading

_SCHEMA_SQL = (
    "CREATE TABLE IF NOT EXISTS team_stats_store ("
    "sport TEXT NOT NULL, game_id TEXT NOT NULL, "
    "payload_json TEXT NOT NULL, landed_at REAL NOT NULL, "
    "is_final INTEGER NOT NULL DEFAULT 0, source TEXT, "
    "PRIMARY KEY (sport, game_id))")

_UPSERT_SQL = (
    "INSERT INTO team_stats_store "
    "(sport, game_id, payload_json, landed_at, is_final) "
    "VALUES (?, ?, ?, ?, ?) "
    "ON CONFLICT(sport, game_id) DO UPDATE SET "
    "payload_json = excluded.payload_json, "
    "landed_at = excluded.landed_at, "
    "is_final = excluded.is_final")

_UPSERT_SOURCE_SQL = (
    "INSERT INTO team_stats_store "
    "(sport, game_id, payload_json, landed_at, is_final, source) "
    "VALUES (?, ?, ?, ?, ?, ?) "
    "ON CONFLICT(sport, game_id) DO UPDATE SET "
    "payload_json = excluded.payload_json, "
    "landed_at = excluded.landed_at, "
    "is_final = excluded.is_final, "
    "source = excluded.source")

_SELECT_SQL = (
    "SELECT payload_json, landed_at, is_final FROM "
    "team_stats_store WHERE sport = ? AND game_id = ?")

_SELECT_SOURCE_SQL = (
    "SELECT source FROM team_stats_store "
    "WHERE sport = ? AND game_id = ?")

_factory = {"get_conn": None}
_ensure_lock = threading.Lock()
_ensured = {"done": False}
_source_col = {"ok": False}
_warned = {"bad_payload": False}


def register(get_conn):
    """Hand the module the host app's connection factory
    (app.py's `_db()`). Called once at startup, beside the
    domain counter's registration. Until it is called, every
    function below is a no-op — the pre-store behavior."""
    _factory["get_conn"] = get_conn


def _conn():
    get_conn = _factory["get_conn"]
    if get_conn is None:
        return None
    return get_conn()


def _ensure_table(conn):
    """Create the table once per process (idempotent DDL,
    once-guarded like counter.py's, so the hot paths never
    pay a schema round trip per call). Also runs the guarded
    source-column migration: a table created before the
    Statpad transition has no `source` column, so it is
    added in place when missing. A migration that cannot
    run (an exotic connection wrapper, a locked store)
    only costs the source bookkeeping — _source_col stays
    False and every function proceeds without it."""
    if _ensured["done"]:
        return
    with _ensure_lock:
        if _ensured["done"]:
            return
        conn.execute(_SCHEMA_SQL)
        conn.commit()
        try:
            cols = [r[1] for r in conn.execute(
                "PRAGMA table_info(team_stats_store)").fetchall()]
            if cols and "source" not in cols:
                conn.execute(
                    "ALTER TABLE team_stats_store "
                    "ADD COLUMN source TEXT")
                conn.commit()
            _source_col["ok"] = True
        except Exception:
            _source_col["ok"] = False
        _ensured["done"] = True


def record(sport, game_id, payload, is_final, landed_at,
           source=None):
    """Write-through: store one landed payload. `payload` is
    the mapped glance-grid dict the provider landed (both
    sides); `landed_at` is the epoch that data landed (the
    caller backdates it when the landing was served stale, so
    the store never makes old data look new). `source` names
    the feed that landed it ("apisports" / "statpad") and is
    recorded when the store carries the column; it is pure
    bookkeeping — a store without the column drops it and
    the row lands exactly as before. Returns True when the
    row landed. Any failure — no factory, store down,
    payload not JSON-serializable — returns False and
    changes nothing: a landing the store cannot keep is still
    a landing, served from memory exactly as before."""
    if not payload:
        return False
    try:
        body = json.dumps(payload)
    except (TypeError, ValueError):
        if not _warned["bad_payload"]:
            _warned["bad_payload"] = True
            print("[aobe-stats] stats_store: a landed payload "
                  "was not JSON-serializable and was not "
                  "stored (served from memory as before)",
                  flush=True)
        return False
    conn = None
    try:
        conn = _conn()
        if conn is None:
            return False
        _ensure_table(conn)
        if _source_col["ok"]:
            conn.execute(_UPSERT_SOURCE_SQL,
                         (str(sport), str(game_id), body,
                          float(landed_at), 1 if is_final else 0,
                          str(source) if source else None))
        else:
            conn.execute(_UPSERT_SQL,
                         (str(sport), str(game_id), body,
                          float(landed_at), 1 if is_final else 0))
        conn.commit()
        return True
    except Exception:
        return False
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def load_source(sport, game_id):
    """The feed that landed one game's stored row —
    "apisports" / "statpad" — or None: no row, a row landed
    before sources were recorded, no factory, a store
    without the column, or the store unreachable. Same
    failure doctrine as load(): every failure is a quiet
    None, and the caller serves the payload unlabeled,
    which is exactly the pre-transition behavior."""
    conn = None
    try:
        conn = _conn()
        if conn is None:
            return None
        _ensure_table(conn)
        if not _source_col["ok"]:
            return None
        row = conn.execute(
            _SELECT_SOURCE_SQL,
            (str(sport), str(game_id))).fetchone()
        if row is None or not row[0]:
            return None
        return str(row[0])
    except Exception:
        return None
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def load(sport, game_id):
    """(payload, landed_at, is_final) for one game, or None —
    no row, no factory, or the store unreachable. The payload
    comes back exactly as it landed (JSON round trip of the
    mapped dict). A row whose body will not parse reads as no
    row: corrupt cover is worse than honest empty."""
    conn = None
    try:
        conn = _conn()
        if conn is None:
            return None
        _ensure_table(conn)
        row = conn.execute(
            _SELECT_SQL, (str(sport), str(game_id))).fetchone()
        if row is None:
            return None
        try:
            payload = json.loads(row[0])
        except (TypeError, ValueError):
            return None
        if not payload:
            return None
        return payload, float(row[1]), bool(row[2])
    except Exception:
        return None
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
