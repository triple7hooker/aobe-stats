#!/usr/bin/env python3
"""
AOBE Stats — Founding Member offer check: the /pro page founding
section renders ONLY when both STRIPE_FOUNDING_* links are set,
carries the lock-in copy and both founding buttons when it does,
and the standard $9.99/$79 pricing stays on the page either way.

No API key, no server: the Flask test client against a throwaway
SQLite DB in mock mode. Founding links are monkeypatched on the
module (inject_user reads the globals per request).

Run: venv/bin/python tests/check_pro.py
"""

import os
import sys
import tempfile

os.environ.pop("API_SPORTS_KEY", None)  # mock-mode checks must not see a key
os.environ.pop("AOBE_STRIPE_FOUNDING_MONTHLY", None)
os.environ.pop("AOBE_STRIPE_FOUNDING_YEARLY", None)
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import app as appmod  # noqa: E402

FAIL = []


def check(name, cond):
    print(("PASS " if cond else "FAIL ") + name)
    if not cond:
        FAIL.append(name)


TMP = tempfile.mkdtemp(prefix="aobe-pro-")
appmod.DB_PATH = os.path.join(TMP, "app.db")
client = appmod.app.test_client()

DUMMY_M = "https://buy.stripe.com/TEST_founding_monthly"
DUMMY_Y = "https://buy.stripe.com/TEST_founding_yearly"

# --- constants ship with the real founding links (launched Dec 11) --
check("founding constants default to the real links",
      appmod.STRIPE_FOUNDING_MONTHLY
      == "https://buy.stripe.com/00weVdeaq1903Wy5d40gw09"
      and appmod.STRIPE_FOUNDING_YEARLY
      == "https://buy.stripe.com/9B66oH0jA41c2Su8pg0gw0a")

# --- mode A: no founding links -> no founding section ----------------
appmod.STRIPE_FOUNDING_MONTHLY = ""
appmod.STRIPE_FOUNDING_YEARLY = ""
r = client.get("/pro")
body = r.get_data(as_text=True)
check("pro page 200 without founding links", r.status_code == 200)
check("no founding section without links",
      "FOUNDING MEMBERS" not in body and "FOUNDING $" not in body)
check("standard pricing present without links",
      "Go Pro — $9.99/month" in body and "Go Pro — $79/year" in body
      and "Pro — $9.99/mo or $79/yr" in body)
check("standard stripe links used without founding links",
      appmod.STRIPE_PRO_MONTHLY in body
      and appmod.STRIPE_PRO_YEARLY in body)

# --- mode B: only one founding link -> still no section --------------
appmod.STRIPE_FOUNDING_MONTHLY = DUMMY_M
r = client.get("/pro")
body = r.get_data(as_text=True)
check("pro page 200 with only monthly founding link",
      r.status_code == 200)
check("no founding section with only one link",
      "FOUNDING MEMBERS" not in body)
appmod.STRIPE_FOUNDING_MONTHLY = ""

# --- mode C: both founding links -> section renders ------------------
appmod.STRIPE_FOUNDING_MONTHLY = DUMMY_M
appmod.STRIPE_FOUNDING_YEARLY = DUMMY_Y
r = client.get("/pro")
body = r.get_data(as_text=True)
check("pro page 200 with founding links", r.status_code == 200)
check("founding heading present", "FOUNDING MEMBERS — FIRST 10 ONLY" in body)
check("founding lock-in copy present",
      "brand new, and it&#39;s getting better every single day" in body
      or "brand new, and it's getting better every single day" in body)
check("founding rate copy present",
      "$4.99/month or $49/year" in body
      and "that rate never goes up for as long as you stay a member" in body)
check("founding fallback pricing copy present",
      "Pro is $9.99/month or $79/year for everyone" in body)
check("founding monthly button links to monthly link",
      f'href="{DUMMY_M}"' in body and "GO PRO — FOUNDING $4.99/mo" in body)
check("founding yearly button links to yearly link",
      f'href="{DUMMY_Y}"' in body and "GO PRO — FOUNDING $49/yr" in body)
check("founding spots line present",
      "Founding spots are counted from paid signups" in body
      and "these buttons come down" in body)
check("founding section sits above the Free vs Pro cards",
      body.index("FOUNDING MEMBERS") < body.index('<div class="vsgrid">'))
check("standard pricing still present with founding links",
      "Go Pro — $9.99/month" in body and "Go Pro — $79/year" in body)
check("after-you-pay steps are link-generic",
      "Pick a plan — monthly or yearly" in body
      and "same email" in body)

# --- back to empty: section disappears again --------------------------
appmod.STRIPE_FOUNDING_MONTHLY = ""
appmod.STRIPE_FOUNDING_YEARLY = ""
r = client.get("/pro")
body = r.get_data(as_text=True)
check("founding section gone when links cleared",
      r.status_code == 200 and "FOUNDING MEMBERS" not in body)

print()
if FAIL:
    print(f"{len(FAIL)} FAILURES: {FAIL}")
    sys.exit(1)
print("ALL PRO CHECKS PASSED")
