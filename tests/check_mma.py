#!/usr/bin/env python3
"""AOBE Stats — UFC 335 / API-MMA checks (no API key needed).

The feed payloads below use the documented API-MMA shapes read
Dec 12, 2026. They prove the strict mappers, the exact-pair overlay,
and the honest Stage A fallback; they are never served as live data.

Run: venv/bin/python tests/check_mma.py
"""

import os
import sys

os.environ.pop("API_SPORTS_KEY", None)
os.environ.pop("AOBE_ALLOW_MOCK", None)
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import apisports  # noqa: E402
import app as app_module  # noqa: E402
import provider  # noqa: E402

CHECKS = []


def check(label, cond):
    CHECKS.append((label, bool(cond)))
    print(("PASS" if cond else "FAIL"), "-", label)
    if not cond:
        raise AssertionError(label)


RAW_FIGHT = {
    "id": 9001,
    "date": "2026-12-12T19:00:00-07:00",
    "time": "19:00",
    "timestamp": 1797130800,
    "timezone": "America/Denver",
    "event": "UFC 335: Oliveira vs. Lopes",
    "category": "Lightweight",
    "main_card": True,
    "status": {"long": "Finished", "short": "FT"},
    "fighters": {
        "first": {"id": 11, "name": "Diego Lopes", "winner": True},
        "second": {"id": 12, "name": "Charles Oliveira", "winner": False},
    },
}

view = apisports.mma_fight_view(RAW_FIGHT)
check("documented fight maps", view is not None
      and view["event"].startswith("UFC 335")
      and view["first"]["winner"] is True)
check("fight without both fighters is dropped",
      apisports.mma_fight_view({"fighters": {"first": {"name": "A"}}}) is None)
check("name keys ignore accents/punctuation",
      apisports.mma_name_key("Roque Conceição")
      == apisports.mma_name_key("roque conceicao"))
check("result text names only sent fields",
      apisports.mma_result_text({
          "won_type": "SUB", "sub_type": "Kimura", "round": 2,
          "minute": "2:20"}) == "Submission (Kimura) · Round 2, 2:20")
check("empty result stays empty",
      apisports.mma_result_text({"round": 2}) == "")
check("stat line formats documented fields",
      apisports.mma_stat_line({
          "strikes": {"total": {"head": 10, "body": 4, "legs": 3}},
          "takedowns": {"landed": 2, "attempts": 5},
          "submissions": 1, "knockdowns": 0,
          "control_time": "3:21"})
      == "Strikes 17 (head 10 · body 4 · legs 3) · "
         "Takedowns 2/5 · Sub attempts 1 · Knockdowns 0 · Control 3:21")

# Stage A: no feed -> verified card, official early finals, no claim
# that a live feed is connected.
app_module.provider.ufc_feed = lambda date: {
    "fights": [], "results": {}, "stats": {}}
event = app_module.ufc_event_view()
bouts = [b for s in event["sections"] for b in s["bouts"]]
check("Stage A carries the full 13-bout card", len(bouts) == 13)
check("Stage A does not claim a connected feed",
      event["feed_connected"] is False
      and "land here as the feed delivers" in event["coverage"])
check("official early-prelim finals are present",
      sum(1 for b in bouts if b["status"] == "final") == 4
      and any("Michelle Montague def." in b["result"] for b in bouts))

# Stage B overlay: exact pair (reversed corners) + UFC 335 event only.
feed_fight = apisports.mma_fight_view(RAW_FIGHT)
other = dict(feed_fight, id=9002, event="Some Other Event")
app_module.provider.ufc_feed = lambda date: {
    "fights": [feed_fight, other],
    "results": {9001: "Submission (Kimura) · Round 2, 2:20"},
    "stats": {(9001, 11): "Strikes 17 (head 10 · body 4 · legs 3)"},
}
event = app_module.ufc_event_view()
main = event["sections"][0]["bouts"][0]
check("feed overlay marks exact-match bout final",
      event["feed_connected"] is True and main["status"] == "final")
check("feed overlay names winner and method",
      main["result"] == "Diego Lopes def. Charles Oliveira · "
                        "Submission (Kimura) · Round 2, 2:20")
check("feed overlay attaches only sent stats",
      main["stats"] == [{"name": "Diego Lopes",
                         "line": "Strikes 17 (head 10 · body 4 · legs 3)"}])
check("non-UFC-335 feed rows never overlay",
      sum(1 for s in event["sections"] for b in s["bouts"]
          if b["status"] == "final") == 5)

# Provider failure posture: no key -> empty feed, never mock fights.
check("no key means empty MMA feed",
      provider.MMAProvider(None).fights_for_date("2026-12-12")
      == {"fights": [], "results": {}, "stats": {}})

# Routes: both MMA tab and UFC league tab render the event page.
app_module.provider.ufc_feed = lambda date: {
    "fights": [], "results": {}, "stats": {}}
client = app_module.app.test_client()
for path in ("/?sport=mma", "/?sport=mma&league=UFC"):
    resp = client.get(path)
    body = resp.get_data(as_text=True)
    check(f"{path} renders UFC 335 card",
          resp.status_code == 200
          and "UFC 335: Oliveira vs Lopes" in body
          and "Charles Oliveira" in body
          and "Main Card · 7:00 PM MST" in body
          and "Live coverage starts tonight" not in body)

print(f"\nAll {len(CHECKS)} checks passed.")
