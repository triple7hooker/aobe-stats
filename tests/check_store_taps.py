#!/usr/bin/env python3
"""
AOBE Stats — store tap counter.

Dec 16, 2026: Randy asked whether we can see "stops in the store
from the site." The store block's Printify links now route through
/go/store/<key>: the tap is counted (one durable row per Denver
day, the visits pattern), then a 302 sends the visitor to the exact
Printify URL they would have hit before.

This suite pins:
1. Each known key redirects 302 to its exact Printify destination
   (store home + the three product pages).
2. Taps increment today's durable store_taps row, one per tap.
3. An unknown key is a 404 and counts nothing — the redirect
   target never comes from the request (no open redirect).
4. The rendered STORE_AD and FOOTER carry /go/store/ links and no
   direct Printify hrefs.
5. /admin/stats shows "Store taps" with today's count, a Store
   column in the 14-day table, and store taps are NOT visit rows
   (they never inflate the visit totals).

Run: python3 tests/check_store_taps.py
"""

import os
import sys
import tempfile
from datetime import datetime
from zoneinfo import ZoneInfo

_TMP = tempfile.mkdtemp(prefix="aobe-storetaps-")
os.environ.pop("TURSO_DATABASE_URL", None)
os.environ.pop("TURSO_AUTH_TOKEN", None)
os.environ.setdefault("AOBE_ALLOW_MOCK", "1")

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import app as appmod  # noqa: E402
from flask import render_template_string  # noqa: E402

# Isolate the database: the counter must be proven against a temp
# DB, never the live data/ files.
appmod.DATA_DIR = _TMP
appmod.DB_PATH = os.path.join(_TMP, "app.db")

DENVER = ZoneInfo("America/Denver")
TODAY = datetime.now(DENVER).strftime("%Y-%m-%d")
BASE = "https://the-standard-athletics.printify.me"
EXPECTED = {
    "home": BASE,
    "hoodie": BASE + "/product/35984089",
    "badge": BASE + "/product/36158538",
    "mug": BASE + "/product/33136715",
}

FAIL = []


def check(name, got, want):
    if got != want:
        FAIL.append(f"{name}: got {got!r}, want {want!r}")
    else:
        print(f"ok  {name}: {got!r}")


def check_true(name, cond, detail=""):
    if not cond:
        FAIL.append(f"{name}: {detail}")
    else:
        print(f"ok  {name}")


def taps_today():
    conn = appmod._db()
    row = conn.execute(
        "SELECT count FROM store_taps WHERE day = ?",
        (TODAY,)).fetchone()
    conn.close()
    return row["count"] if row else 0


client = appmod.app.test_client()

# 1 + 2: every key redirects to its exact destination, and counts.
for key, want_url in EXPECTED.items():
    resp = client.get(f"/go/store/{key}")
    check(f"{key} status", resp.status_code, 302)
    check(f"{key} location", resp.headers.get("Location"), want_url)
check("count after one tap per key", taps_today(), 4)

resp = client.get("/go/store/home")
check("second home tap status", resp.status_code, 302)
check("count increments", taps_today(), 5)

# 3: unknown keys are rejected and count nothing.
resp = client.get("/go/store/evil")
check("unknown key status", resp.status_code, 404)
resp = client.get("/go/store/evil.com")
check("domain-looking key status", resp.status_code, 404)
check("rejected keys count nothing", taps_today(), 5)

# 4: the rendered blocks carry counting links only.
with appmod.app.test_request_context():
    ad_html = render_template_string(appmod.STORE_AD)
    foot_html = render_template_string(appmod.FOOTER)
for key in EXPECTED:
    check_true(f"STORE_AD links /go/store/{key}",
               f'href="/go/store/{key}"' in ad_html)
check_true("STORE_AD has no direct Printify href",
           'href="https://the-standard-athletics' not in ad_html)
check_true("FOOTER links /go/store/home",
           'href="/go/store/home"' in foot_html)
check_true("FOOTER has no direct Printify href",
           'href="https://the-standard-athletics' not in foot_html)

# 5: admin page surfaces the count; taps are not visit rows.
resp = client.get("/admin/stats?key=Payne777")
check("admin stats status", resp.status_code, 200)
body = resp.get_data(as_text=True)
check_true("admin shows Store taps line", "Store taps" in body)
check_true("admin shows today's tap count",
           f"Store taps <b>{taps_today()}</b>" in body)
check_true("admin table has Store column", "<th>Store</th>" in body)
conn = appmod._db()
store_visit_rows = conn.execute(
    "SELECT COUNT(*) AS c FROM visits WHERE page = 'store'"
).fetchone()["c"]
conn.close()
check("no 'store' rows in visits", store_visit_rows, 0)

if FAIL:
    print("\nFAILURES:")
    for f in FAIL:
        print(" -", f)
    sys.exit(1)
print("\nAll store-tap checks pass.")
