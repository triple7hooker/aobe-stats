"""The Statpad reserve guard — fallback-only, on a budget.

Dec 25, 2026 — Randy's order, after Statpad's 80% email
(2,001 of 2,500 free-period requests used, reset Jan 23,
2027; 499 left): "guard the last 499 Statpad requests,
fallback only." The pipe cutover was rolled back the same
day (AOBE_VENDOR_CALLS=1), so the vendors feed the site
again and Statpad is once more the fallback half of the
dual-run. This module is the guard that keeps the reserve
alive until the Jan 23 reset:

1. FALLBACK ONLY. While the guard stands, Statpad is never
   the primary or co-primary source for game/team stats:
   statpad.primary_mode() answers False whatever
   STATS_PRIMARY says, so the providers' first-ask branches
   never fire, and Statpad answers only where the providers
   already call it — after the API-Sports path for that
   game came back empty or unusable (the gap-fill seat it
   was built for), or in the props build after the
   API-Sports build produced nobody for a due, lined game.

2. A HARD BUDGET, IN THE APP'S OWN DATABASE. The guard
   keeps a persistent counter (this module's tables, the
   pipe_store pattern: the app's `_db()` factory handed in
   via register()). On first use after this layer deploys
   it initializes to INITIAL_BUDGET (350) allowed calls —
   the 499 Statpad reported remaining, minus a safety
   margin for the calls the email's count may lag and for
   the gap-fills that matter most late in the period.
   Every outbound Statpad request decrements it BEFORE the
   request is made and writes a ledger row naming the
   endpoint and the reason (fallback-empty / props-due).
   At zero, Statpad goes fully inert — statpad.enabled()
   answers False and its entry points answer the same
   None shapes they answer with the vendor cut on — until
   the budget is manually reset (reset_budget()).

3. NO SILENT SPEND. Every authorized call and every
   blocked attempt is a row in `statpad_guard_calls`
   (blocked attempts throttled per endpoint so a hot loop
   cannot flood the book; the spend rows are never
   throttled). /admin/health reads the book through
   summary(): budget remaining, calls used since deploy,
   mode.

STATE DISCIPLINE: the app is a single process and its only
Statpad spender, so the in-process count is authoritative
while the process lives; the database row is its durable
mirror — written through on every spend, read back only
when the process (re)initializes. A manual reset made
directly against the database therefore takes effect on
the next service restart; reset_budget() called in-process
takes effect at once.

FAILURE DOCTRINE (pipe_store's, verbatim in spirit): the
guard is a brake, never a new way to break the site. Every
function swallows its own errors. If the store is
unreachable mid-flight, the in-process count carries the
law alone, so a database hiccup can neither silently
un-guard the reserve nor wedge the providers; the ledger
rows for those calls are simply missing, and the gap is
bounded by the hiccup's length. Until register() is
called (tests, tooling), the guard runs on its in-process
count from the start — the suites see the same budget law
as production, just without persistence.

MANUAL RESET: reset_budget(n) sets the remaining budget to
n (default INITIAL_BUDGET) and writes a "manual-reset"
ledger row. There is deliberately no env switch and no
admin route in this layer: resetting the reserve is a
human decision Randy makes (e.g. at the Jan 23 reset, or
if he pays), executed by a one-line Python call against
the app database followed by a service restart, or by a
future admin action calling reset_budget() in-process.
"""

import threading
import time

INITIAL_BUDGET = 350

_STATE_SQL = (
    "CREATE TABLE IF NOT EXISTS statpad_guard_state ("
    "id INTEGER PRIMARY KEY CHECK (id = 1), "
    "budget_remaining INTEGER NOT NULL, "
    "calls_used INTEGER NOT NULL DEFAULT 0, "
    "initialized_at REAL NOT NULL)")

_CALLS_SQL = (
    "CREATE TABLE IF NOT EXISTS statpad_guard_calls ("
    "at REAL NOT NULL, endpoint TEXT NOT NULL, "
    "reason TEXT NOT NULL, allowed INTEGER NOT NULL)")

# Blocked-attempt rows are throttled per endpoint: the
# spend rows are the audit trail and are never throttled,
# but a provider retry loop against an exhausted budget
# must not turn the ledger into a flood.
_BLOCK_LOG_MIN_S = 60.0
_CALL_KEEP_S = 40 * 86400.0   # past the Jan 23 reset horizon

_factory = {"get_conn": None}
_lock = threading.Lock()
_ensured = {"done": False}
_mem = {"remaining": None, "used": 0}
_block_logged_at = {}
_pruned_at = {"at": 0.0}


def register(get_conn):
    """Hand the module the host app's connection factory
    (app.py's `_db()`). Called once at startup, beside the
    pipe store's registration. Until it is called, the
    guard runs on its in-process count (see the module
    header)."""
    _factory["get_conn"] = get_conn


def _conn():
    get_conn = _factory["get_conn"]
    if get_conn is None:
        return None
    return get_conn()


def _ensure_tables(conn):
    if _ensured["done"]:
        return
    conn.execute(_STATE_SQL)
    conn.execute(_CALLS_SQL)
    conn.commit()
    _ensured["done"] = True


def _close(conn):
    if conn is not None:
        try:
            conn.close()
        except Exception:
            pass


def _init_db(conn):
    """The state row, created at INITIAL_BUDGET on first
    use after deploy. Returns (remaining, used). A row
    that already exists is read, never re-initialized —
    redeploys do not refill the reserve."""
    _ensure_tables(conn)
    row = conn.execute(
        "SELECT budget_remaining, calls_used FROM "
        "statpad_guard_state WHERE id = 1").fetchone()
    if row is None:
        conn.execute(
            "INSERT INTO statpad_guard_state "
            "(id, budget_remaining, calls_used, initialized_at) "
            "VALUES (1, ?, 0, ?)",
            (INITIAL_BUDGET, time.time()))
        conn.commit()
        return INITIAL_BUDGET, 0
    return int(row[0]), int(row[1])


def _load_state():
    """Initialize the in-process count: from the database
    when one is registered, else at INITIAL_BUDGET. Called
    with _lock held, only while the count is unloaded.
    Never raises."""
    conn = None
    try:
        conn = _conn()
        if conn is not None:
            remaining, used = _init_db(conn)
            _mem["remaining"] = remaining
            _mem["used"] = used
            return
    except Exception:
        pass
    finally:
        _close(conn)
    _mem["remaining"] = INITIAL_BUDGET
    _mem["used"] = 0


def _state():
    """(remaining, used) from the in-process count,
    loading it first if this process has not yet."""
    with _lock:
        if _mem["remaining"] is None:
            _load_state()
        return _mem["remaining"], _mem["used"]


def _persist_spend():
    """Write one spend through to the database mirror:
    a relative decrement, so the row stays right even if
    it was reset while this process was down. Best-effort
    by doctrine — the in-process count has already moved
    and carries the law either way."""
    conn = None
    try:
        conn = _conn()
        if conn is None:
            return
        _init_db(conn)
        conn.execute(
            "UPDATE statpad_guard_state SET "
            "budget_remaining = budget_remaining - 1, "
            "calls_used = calls_used + 1 "
            "WHERE id = 1 AND budget_remaining > 0")
        conn.commit()
    except Exception:
        pass
    finally:
        _close(conn)


def _log_call(endpoint, reason, allowed, at=None):
    """One ledger row. Best-effort by doctrine: a failed
    write loses the row, never the call's answer."""
    at = time.time() if at is None else float(at)
    conn = None
    try:
        conn = _conn()
        if conn is None:
            return False
        _ensure_tables(conn)
        conn.execute(
            "INSERT INTO statpad_guard_calls "
            "(at, endpoint, reason, allowed) VALUES (?, ?, ?, ?)",
            (at, str(endpoint)[:120], str(reason)[:40],
             1 if allowed else 0))
        if at - _pruned_at["at"] > 3600.0:
            _pruned_at["at"] = at
            conn.execute(
                "DELETE FROM statpad_guard_calls WHERE at < ?",
                (at - _CALL_KEEP_S,))
        conn.commit()
        return True
    except Exception:
        return False
    finally:
        _close(conn)


def _note_blocked_locked(endpoint):
    """A blocked-attempt ledger row, throttled per
    endpoint. Called with _lock held."""
    now = time.time()
    last = _block_logged_at.get(endpoint, 0.0)
    if now - last >= _BLOCK_LOG_MIN_S:
        _block_logged_at[endpoint] = now
        _log_call(endpoint, "blocked-budget", False, at=now)


def authorize(endpoint, reason):
    """The one door every outbound Statpad request passes
    through (statpad._get). True — the budget decremented
    first, the spend ledgered — when a call may go out
    under `reason` ("fallback-empty" / "props-due").
    False when the reserve is exhausted: the caller must
    answer exactly as it does with Statpad disabled, and
    the blocked attempt is ledgered (throttled per
    endpoint) under the reason "blocked-budget"."""
    with _lock:
        if _mem["remaining"] is None:
            _load_state()
        if _mem["remaining"] <= 0:
            _note_blocked_locked(endpoint)
            return False
        # Decrement first, in the same breath as the
        # decision: a crash between the request and the
        # bookkeeping must err toward having spent.
        _mem["remaining"] -= 1
        _mem["used"] += 1
    _persist_spend()
    _log_call(endpoint, reason, True)
    return True


def exhausted():
    """True when the reserve is spent. statpad.enabled()
    reads this so an exhausted guard presents exactly the
    disabled shape."""
    remaining, _used = _state()
    return remaining <= 0


def note_blocked(endpoint):
    """Ledger a blocked attempt from an entry point that
    never reached the transport (statpad.fetch_* finding
    enabled() False on an exhausted guard). Same per-
    endpoint throttle as authorize()'s blocked rows."""
    with _lock:
        if _mem["remaining"] is None:
            _load_state()
        _note_blocked_locked(endpoint)


def summary():
    """Health's read of the book: how much reserve is
    left, how much has been spent since this layer
    deployed, and the mode the guard enforces."""
    remaining, used = _state()
    return {"budget_remaining": remaining,
            "calls_used": used,
            "mode": "fallback-only"}


def reset_budget(n=None):
    """Manual reset (see the module header): set the
    remaining budget to n (default INITIAL_BUDGET),
    ledger the reset, and return the new remaining count.
    calls_used stays cumulative since deploy — it is the
    period's spend history, not a gauge to rewind."""
    n = INITIAL_BUDGET if n is None else int(n)
    with _lock:
        if _mem["remaining"] is None:
            _load_state()
    conn = None
    try:
        conn = _conn()
        if conn is not None:
            _init_db(conn)
            conn.execute(
                "UPDATE statpad_guard_state SET "
                "budget_remaining = ? WHERE id = 1", (n,))
            conn.commit()
    except Exception:
        pass
    finally:
        _close(conn)
    with _lock:
        _mem["remaining"] = n
    _log_call("(guard)", "manual-reset", True)
    return n


def reset_for_tests():
    """Test hygiene: forget the in-process count, so the
    next read re-initializes (from a test's fresh database
    when one is registered). Production never calls this.
    The registered factory is the test's to replace."""
    with _lock:
        _mem["remaining"] = None
        _mem["used"] = 0
        _block_logged_at.clear()
    _ensured["done"] = False
