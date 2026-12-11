#!/usr/bin/env python3
"""
AOBE Stats — stale-live guard check (no API key needed).

The feed can leave a finished game claiming "live" forever (seen
Dec 11, 2026: PHX @ DEN frozen at "Q4 · 3:41" the next morning).
The game mappers in apisports.py demote such a game to "final":

- primary:  start time older than the sport's longest plausible
  game (basketball 4h, football 5h) while the feed still says live;
- fallback: no usable start time and the (scores, clock) snapshot
  unchanged across observations spanning 15+ minutes.

Synthetic raw payloads in the documented AF / BB v1 shapes, with
`now` injected into the mappers so the polls are simulated, never
slept through.

Run:  venv/bin/python tests/check_stale.py
"""

import os
import sys

os.environ.pop("API_SPORTS_KEY", None)
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import apisports  # noqa: E402

CHECKS = []


def check(label, cond):
    CHECKS.append((label, bool(cond)))
    print(("PASS" if cond else "FAIL"), "-", label)
    if not cond:
        raise AssertionError(label)


NOW = 1_800_000_000  # fixed reference instant for every poll below
H = 3600


def bb_raw(gid, start, short="Q4", timer="3:41", home=109, away=104):
    raw = {
        "id": gid,
        "status": {"short": short, "long": "Quarter 4", "timer": timer},
        "league": {"id": 12, "name": "NBA", "season": "2025-2026"},
        "teams": {"home": {"id": 145, "name": "Denver Nuggets",
                           "code": "DEN"},
                  "away": {"id": 150, "name": "Phoenix Suns",
                           "code": "PHX"}},
        "scores": {"home": {"total": home}, "away": {"total": away}},
    }
    if start is not None:
        raw["timestamp"] = start
    return raw


def af_raw(gid, start, short="Q4", timer="3:41", home=24, away=21):
    return {
        "game": {"id": gid,
                 "date": {"timestamp": start},
                 "status": {"short": short, "long": "Quarter 4",
                            "timer": timer}},
        "league": {"id": 1, "season": 2026},
        "teams": {"home": {"id": 12, "name": "Kansas City Chiefs"},
                  "away": {"id": 20, "name": "Buffalo Bills"}},
        "scores": {"home": {"total": home}, "away": {"total": away}},
    }


# ---------------------------------------------------------------------------
# (a) Basketball: live status, tipped off 6h ago -> demoted to final.
#     This is the Dec 11 PHX @ DEN symptom, replayed synthetically.
# ---------------------------------------------------------------------------
g, _ = apisports.map_bb_game(bb_raw(9001, NOW - 6 * H), "NBA",
                             apisports.NBA_CODES, now=NOW)
check("(a) stale-live basketball demoted to final", g["status"] == "final")
check("(a) demoted detail is plain Final (no clock)",
      g["detail"] == "Final")
check("(a) demoted game keeps its last known score",
      g["home_score"] == 109 and g["away_score"] == 104)

# Just inside the threshold stays live: a 3h50m-old tipoff can still
# be an OT game.
g, _ = apisports.map_bb_game(bb_raw(9002, NOW - int(3.9 * H)), "NBA",
                             apisports.NBA_CODES, now=NOW)
check("(a2) basketball at 3.9h old is still live", g["status"] == "live")

# ---------------------------------------------------------------------------
# (b) Basketball: live status, tipped off 1h ago -> untouched.
# ---------------------------------------------------------------------------
g, _ = apisports.map_bb_game(bb_raw(9003, NOW - H), "NBA",
                             apisports.NBA_CODES, now=NOW)
check("(b) fresh-live basketball stays live", g["status"] == "live")
check("(b) fresh-live detail keeps quarter and clock",
      g["detail"] == "Q4 · 3:41")

# ---------------------------------------------------------------------------
# (c) Football: live status, kicked off 6h ago -> demoted to final.
# ---------------------------------------------------------------------------
g, _ = apisports.map_af_game(af_raw(9101, NOW - 6 * H), "NFL", now=NOW)
check("(c) stale-live football demoted to final", g["status"] == "final")
check("(c) demoted football detail/scores",
      g["detail"] == "Final" and g["home_score"] == 24
      and g["away_score"] == 21)

# A weather-delayed game at 4h50m is inside the football threshold.
g, _ = apisports.map_af_game(af_raw(9102, NOW - int(4.9 * H)), "NFL",
                             now=NOW)
check("(c2) football at 4.9h old is still live", g["status"] == "live")

# ---------------------------------------------------------------------------
# (d) Football: live status, kicked off 2h ago -> untouched.
# ---------------------------------------------------------------------------
g, _ = apisports.map_af_game(af_raw(9103, NOW - 2 * H), "NFL", now=NOW)
check("(d) fresh-live football stays live", g["status"] == "live")
check("(d) fresh-live football detail", g["detail"] == "Q4 · 3:41")

# ---------------------------------------------------------------------------
# (e) No start time: frozen snapshot across simulated polls spanning
#     15+ minutes demotes; any movement resets the clock.
# ---------------------------------------------------------------------------
raw = bb_raw(9201, None)
g, _ = apisports.map_bb_game(raw, "NBA", apisports.NBA_CODES, now=NOW)
check("(e) first sighting of a frozen game stays live",
      g["status"] == "live")
g, _ = apisports.map_bb_game(raw, "NBA", apisports.NBA_CODES,
                             now=NOW + 10 * 60)
check("(e) frozen for 10 minutes still live", g["status"] == "live")
g, _ = apisports.map_bb_game(raw, "NBA", apisports.NBA_CODES,
                             now=NOW + 16 * 60)
check("(e) frozen for 16 minutes demoted to final",
      g["status"] == "final" and g["detail"] == "Final")
check("(e) frozen-demoted game keeps its score",
      g["home_score"] == 109 and g["away_score"] == 104)

# A score change is movement: the frozen clock restarts.
raw2 = bb_raw(9202, None)
apisports.map_bb_game(raw2, "NBA", apisports.NBA_CODES, now=NOW)
raw2["scores"]["home"]["total"] = 111
g, _ = apisports.map_bb_game(raw2, "NBA", apisports.NBA_CODES,
                             now=NOW + 16 * 60)
check("(e2) score movement restarts the frozen clock",
      g["status"] == "live")
g, _ = apisports.map_bb_game(raw2, "NBA", apisports.NBA_CODES,
                             now=NOW + 32 * 60)
check("(e2) frozen again for 16 minutes demotes", g["status"] == "final")

# An unparseable start time falls back to snapshot tracking too.
raw3 = bb_raw(9203, None)
raw3["timestamp"] = "not-a-timestamp"
apisports.map_bb_game(raw3, "NBA", apisports.NBA_CODES, now=NOW)
g, _ = apisports.map_bb_game(raw3, "NBA", apisports.NBA_CODES,
                             now=NOW + 16 * 60)
check("(e3) unparseable start uses the frozen-snapshot fallback",
      g["status"] == "final")

# ---------------------------------------------------------------------------
# (f) A game the feed reports finished renders exactly as before —
#     and identically to a demoted one (no double handling).
# ---------------------------------------------------------------------------
g, _ = apisports.map_bb_game(bb_raw(9301, NOW - 6 * H, short="FT"),
                             "NBA", apisports.NBA_CODES, now=NOW)
check("(f) feed-final basketball unchanged",
      g["status"] == "final" and g["detail"] == "Final"
      and g["home_score"] == 109 and g["away_score"] == 104)
g2, _ = apisports.map_bb_game(bb_raw(9302, NOW - 6 * H), "NBA",
                              apisports.NBA_CODES, now=NOW)
check("(f) demoted and feed-final render identically",
      {k: g[k] for k in ("status", "detail", "home_score", "away_score")}
      == {k: g2[k] for k in ("status", "detail", "home_score",
                             "away_score")})
g, _ = apisports.map_af_game(af_raw(9303, NOW - 6 * H, short="FT"),
                             "NFL", now=NOW)
check("(f) feed-final football unchanged",
      g["status"] == "final" and g["detail"] == "Final")

# Not-started games are untouched by the guard.
g, _ = apisports.map_bb_game(bb_raw(9304, NOW + H, short="NS"),
                             "NBA", apisports.NBA_CODES, now=NOW)
check("(f) upcoming game stays upcoming", g["status"] == "upcoming")

print(f"\nAll {len(CHECKS)} checks passed.")
