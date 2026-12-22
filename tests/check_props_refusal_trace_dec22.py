#!/usr/bin/env python3
"""
AOBE Stats — refusal traceability check (Dec 22, 2026,
diagnosis 3).

The live trace behind this suite: PropLine supply for a real
production game (519937, Raptors @ Wizards) was re-run through
the deployed oddsapi code against the real vendor and landed
43 lines from 14 players — the supply layer is healthy. The
builds that turn those lines into a board cross two API-Sports
paths (/games and /games/statistics/players), and production's
own log showed both paths' circuit breakers tripped inside
three minutes of the 09:41 boot. Two code holes made that
failure mode invisible and unrecoverable-from-the-log:

1. apisports.get() discarded HTTP error bodies unread. The
   vendor delivers its refusals as a non-200 status WITH the
   errors envelope ({"errors": {"rateLimit": ...}} /
   {"errors": {"requests": ...}}), but the generic failure
   path logged only "failed (HTTPError)" — the vendor's own
   reason never reached the log, and three diagnoses had to
   guess at it. An HTTP error now quotes its envelope exactly
   like the 200-with-errors path. Behavior is otherwise
   identical: the request still counts (the vendor answered),
   the breaker still notes the failure, the refund still
   applies only to provably-undelivered requests.

2. provider._maybe_warm_live's busy return was silent at ANY
   age. The one unbounded-wait call inside the warm loop is
   the durable-store connect (apisports._guard_connect /
   app._db carry no timeout), so a hung worker latched the
   warmer off for the life of the process with zero log
   lines — builds simply stopped. A latch held past ten
   minutes with games due now logs loudly (throttled). The
   latch itself, and all spend behavior, are unchanged.

Run: python3 check_props_refusal_trace_dec22.py
"""

import contextlib
import io
import json
import os
import socket
import sys
import tempfile
import time
import urllib.error
import urllib.request

_TMP = tempfile.mkdtemp(prefix="aobe-refusal-trace-")
os.environ.pop("TURSO_DATABASE_URL", None)
os.environ.pop("TURSO_AUTH_TOKEN", None)
os.environ.pop("AOBE_ALLOW_MOCK", None)
os.environ.pop("API_SPORTS_KEY", None)
os.environ["AOBE_GUARD_STATE_DB"] = os.path.join(_TMP, "guard.db")
os.environ["AOBE_WARM_LIVE"] = "1"
# Pacing is not under test; keep request starts instant.
os.environ["AOBE_API_RATE_PER_MIN"] = "1000000"

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import apisports  # noqa: E402
import provider as provider_mod  # noqa: E402

FAILURES = []


def check(name, cond):
    print(("PASS " if cond else "FAIL ") + name)
    if not cond:
        FAILURES.append(name)


def capture(fn):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        out = fn()
    return out, buf.getvalue()


class FakeResp:
    def __init__(self, data):
        self._buf = io.BytesIO(json.dumps(data).encode())
        self.headers = {}

    def read(self):
        return self._buf.read()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


REAL_URLOPEN = urllib.request.urlopen
MODE = {"kind": "ok", "data": {"response": []}}


def fake_urlopen(req, timeout=None):
    kind = MODE["kind"]
    if kind == "ok":
        return FakeResp(MODE["data"])
    if kind == "http":
        body = MODE["body"]
        fp = io.BytesIO(body if isinstance(body, bytes)
                        else json.dumps(body).encode())
        raise urllib.error.HTTPError(req.full_url, MODE["code"],
                                     "err", None, fp)
    if kind == "dns":
        raise urllib.error.URLError(socket.gaierror(-2, "no dns"))
    raise AssertionError("bad mode " + kind)


urllib.request.urlopen = fake_urlopen

# ------------------------------------------------------------------
# Part 1 — the vendor's refusal reason reaches the log.
# ------------------------------------------------------------------

client = apisports.ApiSportsClient(
    "basketball", "https://example.invalid", "test-key",
    daily_budget=70000, warm_ceiling=50000)
PATH = "/games/statistics/players"

# 1a. A 429 whose body carries the rateLimit envelope: the log
# must quote the envelope and the status, and the request must
# still count (the vendor answered — no refund).
MODE.update(kind="http", code=429,
            body={"errors": {"rateLimit": "You have exceeded "
                             "the limit of requests per minute "
                             "of your subscription."}})
out, log = capture(lambda: client.get(PATH, {"id": 1}))
check("429 refusal returns None", out is None)
check("429 refusal logs the vendor envelope verbatim",
      "returned errors {'rateLimit':" in log
      and "requests per minute" in log)
check("429 refusal logs the HTTP status", "(HTTP 429)" in log)
check("429 refusal still counts (no refund)",
      client.requests_today() == 1)
check("429 refusal notes a breaker failure",
      client._breaker.get(PATH, {}).get("streak") == 1)

# 1b. A 403 whose body carries the daily-limit envelope.
MODE.update(kind="http", code=403,
            body={"errors": {"requests": "You have reached the "
                             "request limit of your "
                             "subscription."}})
out, log = capture(lambda: client.get(PATH, {"id": 2}))
check("403 refusal returns None", out is None)
check("403 refusal logs the vendor envelope verbatim",
      "returned errors {'requests':" in log
      and "request limit of your subscription" in log)
check("403 refusal logs the HTTP status", "(HTTP 403)" in log)
check("403 refusal still counts (no refund)",
      client.requests_today() == 2)

# 1c. An HTTP error with an unreadable body falls back to the
# old failure line — no crash, no invented envelope.
MODE.update(kind="http", code=500, body=b"<html>oops</html>")
out, log = capture(lambda: client.get(PATH, {"id": 3}))
check("garbage-body HTTP error returns None", out is None)
check("garbage-body HTTP error keeps the old failure line",
      "failed (HTTPError)" in log and "returned errors" not in log)

# 1d. A provably-undelivered request (DNS) is still refunded
# (fix #3 preserved) and produces no envelope line.
before = client.requests_today()
MODE.update(kind="dns")
out, log = capture(lambda: client.get("/games", {"team": 1}))
check("DNS failure returns None", out is None)
check("DNS failure is refunded (fix #3 preserved)",
      client.requests_today() == before)
check("DNS failure logs no envelope", "returned errors" not in log)

# 1e. The 200-with-errors path is byte-for-byte the old shape.
MODE.update(kind="ok",
            data={"errors": {"token": "bad key"}, "response": []})
out, log = capture(lambda: client.get("/games", {"team": 9}))
check("200-with-errors returns None", out is None)
check("200-with-errors keeps the original log shape",
      "returned errors {'token': 'bad key'}" in log
      and "(HTTP" not in log)

# 1f. A clean success still returns the response list.
MODE.update(kind="ok", data={"response": [{"id": 1}]})
out, log = capture(lambda: client.get("/games", {"team": 10}))
check("clean success returns the response", out == [{"id": 1}])

# ------------------------------------------------------------------
# Part 2 — a stuck warm latch says so, loudly, with its age.
# ------------------------------------------------------------------

prov = provider_mod.BasketballProvider([], api_key="test-key")
now = time.time()
prov._slate = [{"id": 424242, "status": "upcoming",
                "league": "NBA", "start_ts": now + 3600,
                "home": "H", "away": "A"}]
prov._warm_seen = {}

# 2a. Latch held 700s with a game due: the loud line fires.
prov._warm_busy = True
prov._warm_since = now - 700
_real_time = provider_mod.time.time
provider_mod.time.time = lambda: now
try:
    _none, log = capture(lambda: prov._maybe_warm_live())
finally:
    provider_mod.time.time = _real_time
check("stuck latch (700s, game due) logs loudly",
      "PROPS SUPPLY SILENT RISK" in log
      and "held the warm latch for 700s" in log)

# 2b. The line is throttled: an immediate second pass is quiet.
provider_mod.time.time = lambda: now
try:
    _none, log = capture(lambda: prov._maybe_warm_live())
finally:
    provider_mod.time.time = _real_time
check("stuck-latch line is throttled", "SILENT RISK" not in log)

# 2c. A young latch (60s) is a normal pass in flight: quiet.
prov._warm_since = now - 60
prov._warm_latch_log_at = 0.0
provider_mod.time.time = lambda: now
try:
    _none, log = capture(lambda: prov._maybe_warm_live())
finally:
    provider_mod.time.time = _real_time
check("young latch (60s) stays quiet", "SILENT RISK" not in log)

# 2d. The worker's finally still releases the latch and now
# also clears the latch clock.
prov._warm_worker([])
check("worker finally releases the latch",
      prov._warm_busy is False)
check("worker finally clears the latch clock",
      getattr(prov, "_warm_since", None) == 0.0)

urllib.request.urlopen = REAL_URLOPEN

print()
if FAILURES:
    print(f"{len(FAILURES)} FAILURE(S):")
    for name in FAILURES:
        print("  - " + name)
    sys.exit(1)
print("ALL CHECKS PASSED")
