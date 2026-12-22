#!/usr/bin/env python3
"""
AOBE Stats — vendor-reconciled budget check (Dec 22, 2026,
diagnosis 2).

The Dec 22 props outage's hardest fact: the vendor's own
dashboard showed 4,767 basketball requests for the day while
the app-side accounting stood in the tens of thousands and the
board sat empty. Two holes in apisports.ApiSportsClient made
that disagreement possible, and both are pinned here:

1. get() counted a request BEFORE the fetch and never gave the
   count back when the fetch provably never reached the vendor
   (DNS failure / connection refused). A stretch of network
   failures burned the durable daily budget — and with it the
   warmer's ceiling — on requests the vendor never saw.
   -> A provably-undelivered request is now refunded; an
      answered one (any HTTP status, error envelope, timeout,
      reset) still counts, and the daily hard stop still stops.

2. _budget_load adopted any durable count with no sanity
   bound and no log — unlike oddsapi's counters, which the
   morning fix hardened. A stored count above the client's
   own daily budget is one our spends can never produce
   (get() hard-stops AT the budget), so it is corrupt or
   foreign: it now resets LOUDLY to zero under halved caps
   for the process, and every legitimate fold logs the count
   it adopted, so the fact the Dec 22 diagnoses had to take
   on faith is in the log by default.

Run: python3 check_props_budget_reconcile_dec22.py
"""

import contextlib
import io
import json
import os
import socket
import sqlite3
import sys
import tempfile
import urllib.error

_TMP = tempfile.mkdtemp(prefix="aobe-reconcile-")
os.environ.pop("TURSO_DATABASE_URL", None)
os.environ.pop("TURSO_AUTH_TOKEN", None)
os.environ["AOBE_GUARD_STATE_DB"] = os.path.join(_TMP, "guard.db")
os.environ.pop("AOBE_ALLOW_MOCK", None)
# Pacing is not under test; keep request starts instant.
os.environ["AOBE_API_RATE_PER_MIN"] = "1000000"

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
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

DDL = ("CREATE TABLE IF NOT EXISTS guard_state ("
       "api TEXT NOT NULL, game_id TEXT NOT NULL, "
       "payload TEXT NOT NULL, updated_at REAL NOT NULL, "
       "PRIMARY KEY (api, game_id))")


def seed_budget(db_path, name, count, day):
    conn = sqlite3.connect(db_path)
    conn.execute(DDL)
    conn.execute(
        "INSERT OR REPLACE INTO guard_state VALUES "
        "('__budget__', ?, ?, ?)",
        (name, json.dumps({"day": day, "count": count}), 0.0))
    conn.commit()
    conn.close()


def stored_budget(db_path, name):
    conn = sqlite3.connect(db_path)
    row = conn.execute(
        "SELECT payload FROM guard_state WHERE api = "
        "'__budget__' AND game_id = ?", (name,)).fetchone()
    conn.close()
    return json.loads(row[0])["count"] if row else None


def raising(exc):
    def fake(req, timeout=None):
        raise exc
    return fake


orig_urlopen = apisports.urllib.request.urlopen
DAY = apisports.ApiSportsClient._budget_day()

# ------------------------------------------------------------------
# 1-4. Which failures spend the budget, and which are refunded.
# ------------------------------------------------------------------
db1 = os.path.join(_TMP, "g1.db")
os.environ["AOBE_GUARD_STATE_DB"] = db1

c = apisports.ApiSportsClient("t-dns", "https://x.invalid", "K",
                              daily_budget=100)
apisports.urllib.request.urlopen = raising(
    urllib.error.URLError(socket.gaierror(-2, "no dns")))
check("DNS failure returns None", c.get("/games") is None)
check("DNS failure is refunded (count 0)",
      c.requests_today() == 0)

c = apisports.ApiSportsClient("t-refused", "https://x.invalid",
                              "K", daily_budget=100)
apisports.urllib.request.urlopen = raising(
    urllib.error.URLError(ConnectionRefusedError(111, "refused")))
check("connection-refused returns None", c.get("/games") is None)
check("connection-refused is refunded (count 0)",
      c.requests_today() == 0)

c = apisports.ApiSportsClient("t-http", "https://x.invalid", "K",
                              daily_budget=100)
apisports.urllib.request.urlopen = raising(
    urllib.error.HTTPError("https://x.invalid/games", 429,
                           "Too Many Requests", {}, None))
check("HTTP 429 returns None", c.get("/games") is None)
check("HTTP 429 still counts (the vendor saw it)",
      c.requests_today() == 1)

c = apisports.ApiSportsClient("t-timeout", "https://x.invalid",
                              "K", daily_budget=100)
apisports.urllib.request.urlopen = raising(
    urllib.error.URLError(TimeoutError("timed out")))
check("timeout returns None", c.get("/games") is None)
check("timeout still counts (may have been delivered)",
      c.requests_today() == 1)

c = apisports.ApiSportsClient("t-ok", "https://x.invalid", "K",
                              daily_budget=100)
apisports.urllib.request.urlopen = \
    lambda req, timeout=None: FakeResp(ENVELOPE)
check("success returns the response",
      c.get("/games", {"n": "1"}) == [{"id": 1}])
check("success counts once", c.requests_today() == 1)

# ------------------------------------------------------------------
# 5. Answered requests still hard-stop at the daily budget.
# ------------------------------------------------------------------
calls = {"n": 0}


def counting_429(req, timeout=None):
    calls["n"] += 1
    raise urllib.error.HTTPError(req.full_url, 429, "x", {}, None)


c = apisports.ApiSportsClient("t-cap", "https://x.invalid", "K",
                              daily_budget=2)
apisports.urllib.request.urlopen = counting_429
c.get("/a")
c.get("/b")
check("two answered failures reach the cap",
      c.requests_today() == 2)
check("third call is refused with no fetch spent",
      c.get("/c") is None and calls["n"] == 2)

# ------------------------------------------------------------------
# 6. A storm of undelivered requests cannot close the warm gate.
#    (The Dec 22 signature, inverted: the vendor saw ~none of
#    them, so the app must not act as if the day were spent.)
# ------------------------------------------------------------------
os.environ.pop("AOBE_GUARD_STATE_DB", None)  # memory-only: fast
c = apisports.ApiSportsClient("basketball",
                              "https://v1.basketball.invalid",
                              "K",
                              daily_budget=apisports.
                              BASKETBALL_DAILY_BUDGET,
                              warm_ceiling=provider.
                              RealProviderMixin.
                              BASKETBALL_WARM_BUDGET_CEILING)
apisports.urllib.request.urlopen = raising(
    urllib.error.URLError(socket.gaierror(-2, "no dns")))
for i in range(55000):
    c.get(f"/p{i}")
check("55,000 undelivered attempts leave the count at 0",
      c.requests_today() == 0)
bp = provider.BasketballProvider([], "TESTKEY", [])
bp._clients["basketball"] = c
check("warm gate stays open after the undelivered storm",
      bp._warm_budget_ok())
os.environ["AOBE_GUARD_STATE_DB"] = db1

# ------------------------------------------------------------------
# 7. A corrupt durable count (> the client's own budget) resets
#    loudly to zero under halved caps.
# ------------------------------------------------------------------
db2 = os.path.join(_TMP, "g2.db")
os.environ["AOBE_GUARD_STATE_DB"] = db2
seed_budget(db2, "t-corrupt", 150, DAY)
c = apisports.ApiSportsClient("t-corrupt", "https://x.invalid",
                              "K", daily_budget=100,
                              warm_ceiling=60)
apisports.urllib.request.urlopen = \
    lambda req, timeout=None: FakeResp(ENVELOPE)
buf = io.StringIO()
with contextlib.redirect_stdout(buf):
    r = c.get("/games", {"n": "fold"})
out = buf.getvalue()
check("corrupt fold: the fetch still goes out", r == [{"id": 1}])
check("corrupt fold: count restarted (1 real request)",
      c.requests_today() == 1)
check("corrupt fold: caps halved for the process",
      c.daily_budget == 50 and c.warm_ceiling == 30)
check("corrupt fold: the reset is LOUD",
      "PROPS SUPPLY SILENT RISK" in out
      and "corrupt" in out and "150" in out)

# ------------------------------------------------------------------
# 8. A legitimate fold is adopted as-is and logged.
# ------------------------------------------------------------------
db3 = os.path.join(_TMP, "g3.db")
os.environ["AOBE_GUARD_STATE_DB"] = db3
seed_budget(db3, "t-legit", 40, DAY)
c = apisports.ApiSportsClient("t-legit", "https://x.invalid",
                              "K", daily_budget=100,
                              warm_ceiling=60)
buf = io.StringIO()
with contextlib.redirect_stdout(buf):
    c.get("/games", {"n": "fold"})
out = buf.getvalue()
check("legit fold: stored count adopted (40 + 1 fetch)",
      c.requests_today() == 41)
check("legit fold: caps untouched",
      c.daily_budget == 100 and c.warm_ceiling == 60)
check("legit fold: the adopted count is in the log",
      "durable budget count folded: 40" in out)

# ------------------------------------------------------------------
# 9. End to end at production scale: a corrupt basketball row
#    no longer bricks the provider's warmer.
# ------------------------------------------------------------------
db4 = os.path.join(_TMP, "g4.db")
os.environ["AOBE_GUARD_STATE_DB"] = db4
seed_budget(db4, "basketball", 75000, DAY)
bp = provider.BasketballProvider([], "TESTKEY", [])
client = bp._bb()
apisports.urllib.request.urlopen = \
    lambda req, timeout=None: FakeResp(ENVELOPE)
with contextlib.redirect_stdout(io.StringIO()):
    client.get("/games", {"n": "fold"})
check("corrupt 75,000 row: basketball budget halved to 35,000",
      client.daily_budget == 35000)
check("corrupt 75,000 row: count restarted",
      client.requests_today() == 1)
check("corrupt 75,000 row: the warmer gate is open again",
      bp._warm_budget_ok())

apisports.urllib.request.urlopen = orig_urlopen

print()
if FAILURES:
    print(f"{len(FAILURES)} FAILURES: {FAILURES}")
    sys.exit(1)
print("ALL BUDGET-RECONCILE CHECKS PASSED")
