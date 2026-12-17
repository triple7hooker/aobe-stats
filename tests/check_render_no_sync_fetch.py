#!/usr/bin/env python3
"""
AOBE Stats — render-path check (Dec 16, 2026): a page request
never pays for an upstream fetch synchronously.

Cold first hits took 12-33s in production while warm hits took
under 2s: a request that finds no ready data must serve what
exists (stale or the honest empty state) and let the background
keeper/warmer refresh — never block on the feed. This check
riggs the transport to be slow (0.3s per call) and counting,
puts every provider in "first build still in flight" (the fresh
deploy state), and asserts /, /props and a game page each answer
in well under a second with ZERO upstream calls made.

Run: venv/bin/python tests/check_render_no_sync_fetch.py
"""

import io
import json
import os
import sys
import time
import urllib.request

os.environ["API_SPORTS_KEY"] = "fake-key"
for _v in ("AOBE_ALLOW_MOCK", "AOBE_WARM_LIVE", "TURSO_DATABASE_URL",
           "TURSO_AUTH_TOKEN", "AOBE_GUARD_STATE_DB", "PRO_PAYWALL"):
    os.environ.pop(_v, None)
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

FAILURES = []


def check(name, cond):
    print(("PASS " if cond else "FAIL ") + name)
    if not cond:
        FAILURES.append(name)


CALLS = []


class FakeResp:
    def __init__(self, data):
        self._buf = io.BytesIO(json.dumps(data).encode())

    def read(self):
        return self._buf.read()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def slow_urlopen(req, timeout=None):
    CALLS.append(req.full_url)
    time.sleep(0.3)
    return FakeResp({"errors": [], "results": 0, "response": []})


orig_urlopen = urllib.request.urlopen
urllib.request.urlopen = slow_urlopen
try:
    import app as appmod  # noqa: E402
    import provider as provmod  # noqa: E402

    # Fresh providers whose first slate build is "in flight":
    # the exact state of the first hit after a deploy.
    fresh = provmod.get_provider()
    appmod.provider = fresh
    for sp in fresh.providers.values():
        if hasattr(sp, "_slate_building"):
            sp._slate_building = True

    client = appmod.app.test_client()

    def timed(url):
        t0 = time.time()
        r = client.get(url)
        return r, time.time() - t0

    r, dt = timed("/")
    check(f"home answers fast with no slate yet ({dt:.2f}s)",
          r.status_code == 200 and dt < 1.0)
    r, dt = timed("/props")
    check(f"props answers fast with the honest empty board ({dt:.2f}s)",
          r.status_code == 200 and dt < 1.0
          and "No player props" in r.get_data(as_text=True))
    r, dt = timed("/game/535001")
    check(f"game page answers fast (404, no slate) ({dt:.2f}s)",
          r.status_code == 404 and dt < 1.0)
    check("no upstream call was made on any request thread",
          len(CALLS) == 0)
finally:
    urllib.request.urlopen = orig_urlopen

if FAILURES:
    print(f"\n{len(FAILURES)} FAILURE(S): " + ", ".join(FAILURES))
    sys.exit(1)
print("\nAll render-path checks pass.")
