#!/usr/bin/env python3
"""
AOBE Stats — basketball Ultra-plan budget check (no API key needed).

Dec 16, 2026: API-Basketball was upgraded at the vendor from Pro
(7,500 requests/day) to Ultra (75,000/day), but the app carried its
own Pro-sized guards, so the site would have kept refusing
basketball fetches — most painfully today, with the count already
at 7,585, over the old 7,000 guard. This suite pins the per-sport
budgets:

1. The basketball client is constructed with the Ultra-sized guard
   (70,000) and warmer ceiling (50,000); football keeps Pro
   (7,000 / 5,500); MMA keeps the default Pro guard.
2. A basketball client whose vendor-day count already reads 7,585
   is NOT budget-blocked — a fetch goes out and the count moves.
3. A football client at 7,000 IS blocked — the fetch is refused
   and the count does not move.
4. The warmer gate stays open for a basketball provider whose
   client has spent 20,000, and closes for a football provider
   whose client reaches 5,500.

Run: python3 tests/check_basketball_ultra_budget.py
"""

import io
import json
import os
import sys
import tempfile

_TMP = tempfile.mkdtemp(prefix="aobe-ultra-")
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

bp = provider.BasketballProvider([], "TESTKEY", [])
fp = provider.FootballProvider([], "TESTKEY", [])
bb = bp._client("basketball", bp.api_base)
fb = fp._client("american-football", fp.api_base)

# 1. Per-sport construction.
check("plan constants: Pro guard 7,000 / Ultra guard 70,000",
      apisports.DAILY_BUDGET == 7000
      and apisports.BASKETBALL_DAILY_BUDGET == 70000)
check("basketball client guard is Ultra-sized (70,000)",
      bb.daily_budget == 70000)
check("basketball client warmer ceiling is 50,000",
      bb.warm_ceiling == 50000
      and provider.RealProviderMixin.BASKETBALL_WARM_BUDGET_CEILING
      == 50000)
check("football client stays Pro (7,000 / 5,500)",
      fb.daily_budget == 7000 and fb.warm_ceiling == 5500)
mma = provider.MMAProvider("TESTKEY")._mma_client()
check("MMA client stays on the default Pro guard (7,000)",
      mma.daily_budget == 7000)

orig_urlopen = apisports.urllib.request.urlopen
apisports.urllib.request.urlopen = \
    lambda req, timeout=None: FakeResp(ENVELOPE)
try:
    day = bb._budget_day()

    # 2. Today's real basketball count (7,585) is under the new
    # guard: the fetch goes out instead of being refused.
    bb._counts[day] = 7585
    r = bb.get("/games", {"n": "ultra"}, ttl=60)
    check("basketball at 7,585 is NOT budget-blocked",
          r is not None and bb.requests_today() == 7586)

    # 3. Football at its Pro guard is still a hard stop.
    fb._counts[day] = 7000
    r = fb.get("/games", {"n": "pro"}, ttl=60)
    check("football at 7,000 IS budget-blocked",
          r is None and fb.requests_today() == 7000)

    # 4. Warmer gates are per-client now.
    bb._counts[day] = 20000
    check("warmer gate open for basketball at 20,000",
          bp._warm_budget_ok())
    bb._counts[day] = 50000
    check("warmer gate closed for basketball at its 50,000 ceiling",
          not bp._warm_budget_ok())
    fb._counts[day] = 5499
    check("warmer gate open for football at 5,499",
          fp._warm_budget_ok())
    fb._counts[day] = 5500
    check("warmer gate closed for football at 5,500",
          not fp._warm_budget_ok())
finally:
    apisports.urllib.request.urlopen = orig_urlopen

print()
if FAILURES:
    print(f"{len(FAILURES)} FAILURES: {FAILURES}")
    sys.exit(1)
print("ALL BASKETBALL-ULTRA BUDGET CHECKS PASSED")
