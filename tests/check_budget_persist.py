#!/usr/bin/env python3
"""
AOBE Stats — daily-budget persistence check (no API key needed).

Dec 16, 2026: the site woke up with every slate empty. The slate
code was proven fine; the production failure was the vendor link —
and the amplifier was in the client: the daily request counts
lived only in process memory, so every deploy/restart zeroed the
app's own 7,000/day guard while API-Sports kept counting, and the
counts were keyed to Denver's day while the vendor's quota resets
at 00:00 UTC. This suite pins the fix:

1. Counts are keyed to the vendor (UTC) day.
2. Counts are mirrored into the durable guard store, so a fresh
   client (a restart) resumes the day's count instead of starting
   over — and the hard budget stop engages from the resumed count.
3. A persisted count from a previous vendor day is ignored.
4. The warmer's ceiling check (provider.WARM_BUDGET_CEILING)
   reports False once a client is at/over the ceiling.

Run: python3 tests/check_budget_persist.py
"""

import io
import json
import os
import sys
import tempfile
from datetime import datetime, timedelta, timezone

_TMP = tempfile.mkdtemp(prefix="aobe-budget-")
os.environ.pop("TURSO_DATABASE_URL", None)
os.environ.pop("TURSO_AUTH_TOKEN", None)
os.environ["AOBE_GUARD_STATE_DB"] = os.path.join(_TMP, "guard.db")
os.environ.pop("AOBE_ALLOW_MOCK", None)

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import apisports  # noqa: E402
import provider  # noqa: E402

FAILURES = []


def check(name, cond):
    print(("PASS " if cond else "FAIL ") + name)
    if not cond:
        FAILURES.append(name)


class FakeResp:
    def __init__(self, data):
        self._buf = io.BytesIO(json.dumps(data).encode())

    def read(self):
        return self._buf.read()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


ENVELOPE = {"get": "games", "parameters": {}, "results": 1,
            "errors": [], "response": [{"id": 1}]}

orig_urlopen = apisports.urllib.request.urlopen
apisports.urllib.request.urlopen = \
    lambda req, timeout=None: FakeResp(ENVELOPE)
try:
    # 1+2. Spend on one client, then a "restarted" client resumes.
    a = apisports.ApiSportsClient("basketball",
                                  "https://example.invalid", "k")
    for i in range(25):
        a.get("/games", {"n": i}, ttl=60)
    check("client counts its requests", a.requests_today() == 25)

    import sqlite3
    conn = sqlite3.connect(os.environ["AOBE_GUARD_STATE_DB"])
    row = conn.execute(
        "SELECT payload FROM guard_state "
        "WHERE api = '__budget__' AND game_id = 'basketball'"
    ).fetchone()
    conn.close()
    check("count mirrored into the durable store", row is not None)
    stored = json.loads(row[0]) if row else {}
    check("stored count tracks the spend (>= 20 of 25)",
          stored.get("count", 0) >= 20)
    check("stored day is the vendor (UTC) day",
          stored.get("day") == datetime.now(timezone.utc)
          .date().isoformat())

    a._budget_save(a.requests_today())  # the throttle's next write
    b = apisports.ApiSportsClient("basketball",
                                  "https://example.invalid", "k")
    b.get("/games", {"n": "fresh"}, ttl=60)
    check("restarted client resumes the count (25 + its own call)",
          b.requests_today() == 26)

    b.daily_budget = 26
    r = b.get("/games", {"n": "over"}, ttl=60)
    check("hard budget stop engages from the resumed count",
          r is None and b.requests_today() == 26)

    # 3. Yesterday's persisted count does not carry over.
    yesterday = (datetime.now(timezone.utc) - timedelta(days=1)) \
        .date().isoformat()
    conn = sqlite3.connect(os.environ["AOBE_GUARD_STATE_DB"])
    conn.execute(
        "INSERT OR REPLACE INTO guard_state "
        "(api, game_id, payload, updated_at) VALUES "
        "('__budget__', 'mma', ?, 0)",
        (json.dumps({"day": yesterday, "count": 6999}),))
    conn.commit()
    conn.close()
    c = apisports.ApiSportsClient("mma", "https://example.invalid",
                                  "k")
    c.get("/games", {"n": 1}, ttl=60)
    check("a previous vendor day's count is ignored",
          c.requests_today() == 1)
finally:
    apisports.urllib.request.urlopen = orig_urlopen

# 4. Warmer ceiling.
bp = provider.BasketballProvider([], "TESTKEY", [])


class _Stub:
    def __init__(self, n):
        self._n = n

    def requests_today(self):
        return self._n


bp._clients = {"basketball": _Stub(100)}
check("warmer allowed under the ceiling", bp._warm_budget_ok())
bp._clients = {"basketball": _Stub(
    provider.RealProviderMixin.WARM_BUDGET_CEILING)}
check("warmer stopped at the ceiling", not bp._warm_budget_ok())
bp._clients = {"basketball": _Stub(100), "other": _Stub(99999)}
check("any client over the ceiling stops the warmer",
      not bp._warm_budget_ok())

print()
if FAILURES:
    print(f"{len(FAILURES)} FAILURES: {FAILURES}")
    sys.exit(1)
print("ALL BUDGET-PERSISTENCE CHECKS PASSED")
