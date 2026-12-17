#!/usr/bin/env python3
"""
AOBE Stats — the owner's billboard (headline banner).

Dec 16, 2026: Randy asked for "a place to send live messages from
us like a billboard" — one headline in front of every visitor: a
thank-you, a game-night headline, or a service apology when
something is down. The message lives in the durable settings
table (same store as accounts and store_taps), renders in HEADER
on every page only while set, and is managed from
/admin/billboard behind the admin key.

This suite pins:
1. Blank by default: no banner markup on public pages.
2. /admin/billboard is 403 without the key and on POST too.
3. The admin page loads with the key and says the billboard is
   blank.
4. Setting a message puts the banner — text, gold/blue classes,
   attention-cycle CSS and the marquee-measuring script — on
   home, sponsors, pro and props pages.
5. The message is durable: it is the settings row itself.
6. Markup inside a message is escaped, never raw HTML.
7. Clearing removes the banner everywhere.
8. AOBE Alert logo bookends: two caps at full banner height with
   the message fenced between them, the logo route serves the
   WebP with a long cache, and a missing asset degrades to a
   cap-less banner (never a broken page).

Run: python3 tests/check_billboard.py
"""

import json
import os
import sys
import tempfile

_TMP = tempfile.mkdtemp(prefix="aobe-billboard-")
os.environ.pop("TURSO_DATABASE_URL", None)
os.environ.pop("TURSO_AUTH_TOKEN", None)
os.environ.setdefault("AOBE_ALLOW_MOCK", "1")

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import app as appmod  # noqa: E402

# Isolate the database: prove the billboard against a temp DB,
# never the live data/ files.
appmod.DATA_DIR = _TMP
appmod.DB_PATH = os.path.join(_TMP, "app.db")

KEY = "?key=Payne777"
MSG = ("Props are down right now — our apologies. We're working "
       "frantically to get it fixed. Enjoy the rest of the site, "
       "and we'll have it back ASAP.")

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


client = appmod.app.test_client()

# 1: blank by default.
for path in ("/", "/sponsors"):
    body = client.get(path).get_data(as_text=True)
    check_true(f"{path} has no billboard while blank",
               'class="billboard"' not in body)

# 2: the admin page is locked without the key.
check("admin billboard no key",
      client.get("/admin/billboard").status_code, 403)
check("admin billboard bad key",
      client.get("/admin/billboard?key=nope").status_code, 403)
check("admin billboard POST no key",
      client.post("/admin/billboard",
                  data={"action": "set", "message": "x"}).status_code,
      403)

# 3: the admin page loads with the key and reports blank.
resp = client.get("/admin/billboard" + KEY)
check("admin billboard status", resp.status_code, 200)
body = resp.get_data(as_text=True)
check_true("admin page names the billboard", "Billboard" in body)
check_true("admin page says blank", "blank" in body)
check_true("admin page has Set button", "Set billboard" in body)
check_true("admin page has Clear button", "Clear billboard" in body)

# 4: set the message; the banner shows on every page, with the
# headline classes, the attention-cycle CSS and the measure script.
resp = client.post("/admin/billboard" + KEY,
                   data={"action": "set", "message": MSG})
check("set redirects", resp.status_code, 302)
# Jinja escapes apostrophes (&#39;) in the rendered page; the
# stored message itself is verbatim (pinned in check 5 below).
MSG_HTML = MSG.replace("'", "&#39;")
for path in ("/", "/sponsors", "/pro", "/props"):
    body = client.get(path).get_data(as_text=True)
    check_true(f"{path} shows the billboard banner",
               'class="billboard"' in body)
    check_true(f"{path} shows the billboard text", MSG_HTML in body)
    check_true(f"{path} carries the flash CSS",
               "@keyframes bbflash" in body)
    check_true(f"{path} carries the pacing script",
               "--bbshift" in body and "10000" in body)

# The admin page now reports what is showing.
body = client.get("/admin/billboard" + KEY).get_data(as_text=True)
check_true("admin page shows current message", MSG_HTML in body)

# 4a: /billboard.json — the public status endpoint other AOBE
# sites read. For the owner-message case it must match the
# rendered sign exactly: same state name, same text, and the
# text the pages render is the same string.
resp = client.get("/billboard.json")
check("billboard.json status", resp.status_code, 200)
check("billboard.json CORS is open",
      resp.headers.get("Access-Control-Allow-Origin"), "*")
data = json.loads(resp.get_data(as_text=True))
check("billboard.json state", data.get("state"), "message")
check("billboard.json text matches the sign", data.get("text"), MSG)
check_true("billboard.json has an updated stamp field",
           isinstance(data.get("updated"), str))
rendered = client.get("/").get_data(as_text=True)
check_true("rendered sign text is the JSON text",
           MSG_HTML in rendered and data.get("text") == MSG)

# 4b: AOBE Alert logo bookends (owner rule, Dec 16 2026): the logo
# caps the BEGINNING and the END of the banner at full height on
# every page; the message is fenced between the caps.
for path in ("/", "/sponsors", "/pro", "/props"):
    body = client.get(path).get_data(as_text=True)
    check(f"{path} has two logo bookends",
          body.count('class="bb-logo"'), 2)
    first = body.find('class="bb-logo"')
    last = body.rfind('class="bb-logo"')
    mid = body.find(MSG_HTML)
    check_true(f"{path} message fenced between the logos",
               -1 < first < mid < last,
               f"first={first} msg={mid} last={last}")
    check_true(f"{path} carries the bookend CSS",
               ".bb-logo" in body and "object-fit:contain" in body)

# The logo asset itself is served, as an image, with a long cache.
resp = client.get("/aobe-alert-logo.webp")
check("logo route status", resp.status_code, 200)
check_true("logo route is an image",
           resp.headers.get("Content-Type", "").startswith("image/"),
           resp.headers.get("Content-Type"))
check_true("logo route caches long",
           "max-age=604800" in resp.headers.get("Cache-Control", ""),
           resp.headers.get("Cache-Control"))
check_true("logo route serves real bytes", len(resp.get_data()) > 1000)

# Degradation: with the asset missing, the banner still renders —
# message, no caps, no broken-image markup.
_saved_logo = appmod._BILLBOARD_LOGO_FILE
appmod._BILLBOARD_LOGO_FILE = "aobe-alert-logo-missing.webp"
appmod._billboard_logo_cache.update(ok=True, at=0.0)
body = client.get("/").get_data(as_text=True)
check_true("missing asset: banner still shows",
           'class="billboard"' in body and MSG_HTML in body)
check_true("missing asset: no logo markup",
           'class="bb-logo"' not in body)
check("missing asset: logo route 404s",
      client.get("/aobe-alert-logo.webp").status_code, 404)
appmod._BILLBOARD_LOGO_FILE = _saved_logo
appmod._billboard_logo_cache.update(ok=False, at=0.0)
body = client.get("/").get_data(as_text=True)
check("asset restored: bookends back",
      body.count('class="bb-logo"'), 2)

# 5: durability — the settings row holds the message.
conn = appmod._db()
row = conn.execute(
    "SELECT value FROM settings WHERE key = 'billboard_message'"
).fetchone()
conn.close()
check("stored message", row["value"] if row else None, MSG)
check("helper reads it back", appmod._billboard_get(force=True), MSG)

# 6: markup in a message is escaped, never raw.
client.post("/admin/billboard" + KEY,
            data={"action": "set", "message": "<b>hi</b>"})
body = client.get("/").get_data(as_text=True)
check_true("markup escaped",
           "<b>hi</b>" not in body and "&lt;b&gt;hi" in body)

# 7: clear — the banner is gone everywhere.
resp = client.post("/admin/billboard" + KEY, data={"action": "clear"})
check("clear redirects", resp.status_code, 302)
for path in ("/", "/sponsors"):
    body = client.get(path).get_data(as_text=True)
    check_true(f"{path} has no billboard after clear",
               'class="billboard"' not in body)
check("helper empty after clear", appmod._billboard_get(force=True), "")

if FAIL:
    print("\nFAILURES:")
    for f in FAIL:
        print(" -", f)
    sys.exit(1)
print("\nALL OK")
