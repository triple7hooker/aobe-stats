#!/usr/bin/env python3
"""
AOBE Stats — no placeholder lines on home cards.

Dec 16, 2026: with a 66-game slate, 63 home cards printed
"PK · O/U 0" — the 0.0 defaults for odds that had not landed yet,
reading to a bettor like a real pick'em with a total of zero.
card_line must say "Line not posted yet" instead, show whichever
half is real when only one half landed, and still print PK for a
true pick'em (spread 0 with a real total).

Run: python3 tests/check_no_placeholder_line.py
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("AOBE_ALLOW_MOCK", "1")

import app as appmod  # noqa: E402

FAIL = []


def check(name, got, want):
    if got != want:
        FAIL.append(f"{name}: got {got!r}, want {want!r}")
    else:
        print(f"ok  {name}: {got!r}")


def game(spread, total):
    return {"home_abbr": "BOS", "away_abbr": "WAS",
            "spread_now": spread, "total_now": total}


check("no odds landed", appmod.card_line(game(0.0, 0.0)),
      "Line not posted yet")
check("missing keys", appmod.card_line(
    {"home_abbr": "BOS", "away_abbr": "WAS"}), "Line not posted yet")
check("spread only", appmod.card_line(game(-4.5, 0.0)), "BOS -4.5")
check("true pick'em", appmod.card_line(game(0.0, 229.5)),
      "PK · O/U 229.5")
check("normal line", appmod.card_line(game(-13.5, 233.5)),
      "BOS -13.5 · O/U 233.5")
check("away favorite", appmod.card_line(game(3.5, 210.5)),
      "WAS -3.5 · O/U 210.5")

if FAIL:
    print("\nFAILURES:")
    for f in FAIL:
        print(" -", f)
    sys.exit(1)
print("\nAll placeholder-line checks pass.")
