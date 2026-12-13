#!/usr/bin/env python3
"""
AOBE Stats — stale-live guard check (no API key needed).

The feed can leave a finished game claiming "live" forever (seen
Dec 11, 2026: PHX @ DEN frozen at "Q4 · 3:41" the next morning).
The game mappers in apisports.py demote such a game to "final":

- primary:  start time older than the sport's longest plausible
  game (basketball 4h, football 5h) while the feed still says live;
- fallback: no usable start time and the (scores, clock) snapshot
  unchanged across observations spanning 15+ minutes;
- clock:    the (period, clock) pair frozen 45+ minutes (football)
  / 35+ minutes (basketball) while the feed still says live, even
  if the score keeps changing — but only for a game the feed has
  shown a clock for at least once.
- noclock:  a game the feed has NEVER shown a clock for: period
  label frozen 60+ minutes (basketball) / 75+ (football), closing
  periods (Q4 / OT) exempt, or live with no clock for 3h30m /
  4h30m in total (Dec 12, 2026: two college games stuck at "Q2"
  with no clock for an hour+ while their scores kept twitching).
- fast:     a prong of the noclock rule (Dec 12, 2026, second
  wave): a never-clocked game whose SCORE has not changed for
  10 minutes in a playing period demotes — halftime ("HT")
  exempt, a period change or a score change restarts the timer.
  Norfolk State, Youngstown State and Yale sat at "Q2" with
  frozen scores for up to an hour under the period prong alone.

Section (k) covers the live-freshness wiring that ships with the
fast prong: TTL_LIVE is 15s, the per-API cadence scales back per
extra live league (live_slate_ttl), and only leagues with a game
in progress earn a live cadence (provider._league_ttl).

All three trackers are mirrored into the app's durable store so
their timers survive host restarts; section (i) simulates
restarts (memory wiped, store kept) and proves the timers resume
where they left off instead of starting over.

Synthetic raw payloads in the documented AF / BB v1 shapes, with
`now` injected into the mappers so the polls are simulated, never
slept through.

Run:  venv/bin/python tests/check_stale.py
"""

import os
import sqlite3
import sys
import tempfile

os.environ.pop("API_SPORTS_KEY", None)
# The guard-persistence tests below use a temp SQLite file; keep
# any real store configuration out of this suite entirely.
os.environ.pop("TURSO_DATABASE_URL", None)
os.environ.pop("TURSO_AUTH_TOKEN", None)
os.environ.pop("AOBE_GUARD_STATE_DB", None)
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

# ---------------------------------------------------------------------------
# (g) Clock-keyed demotion: the (period, clock) pair frozen past the
#     sport's span demotes even while other fields keep changing.
#     Start times below are fresh enough that the age rule cannot
#     fire, so only the clock rule can act. (Dec 11, 2026: Mercer @
#     Montana State sat at "Halftime" ~an hour while the feed
#     dribbled changes that reset the snapshot fallback.)
# ---------------------------------------------------------------------------
# Football: frozen at 44 minutes still live, at 45 demoted.
raw = af_raw(9401, NOW - 2 * H, short="HT", timer="0:00",
             home=24, away=3)
g, _ = apisports.map_af_game(raw, "NCAAF", now=NOW)
check("(g1) frozen-clock football first sighting stays live",
      g["status"] == "live")
g, _ = apisports.map_af_game(raw, "NCAAF", now=NOW + 44 * 60)
check("(g1) football clock frozen 44 minutes still live",
      g["status"] == "live")
g, _ = apisports.map_af_game(raw, "NCAAF", now=NOW + 45 * 60)
check("(g1) football clock frozen 45 minutes demoted",
      g["status"] == "final" and g["detail"] == "Final")

# Basketball: the span is 35 minutes.
raw = bb_raw(9402, NOW - H, short="Q3", timer="5:00")
g, _ = apisports.map_bb_game(raw, "NBA", apisports.NBA_CODES, now=NOW)
check("(g2) frozen-clock basketball first sighting stays live",
      g["status"] == "live")
g, _ = apisports.map_bb_game(raw, "NBA", apisports.NBA_CODES,
                             now=NOW + 34 * 60)
check("(g2) basketball clock frozen 34 minutes still live",
      g["status"] == "live")
g, _ = apisports.map_bb_game(raw, "NBA", apisports.NBA_CODES,
                             now=NOW + 35 * 60)
check("(g2) basketball clock frozen 35 minutes demoted",
      g["status"] == "final")

# A moving clock resets the timer — first by the clock advancing,
# then by the period changing.
raw = af_raw(9403, NOW - 2 * H, short="Q3", timer="10:00")
apisports.map_af_game(raw, "NFL", now=NOW)
raw["game"]["status"]["timer"] = "9:00"
apisports.map_af_game(raw, "NFL", now=NOW + 44 * 60)
g, _ = apisports.map_af_game(raw, "NFL", now=NOW + 88 * 60)
check("(g3) clock advance restarts the frozen timer",
      g["status"] == "live")
raw["game"]["status"]["short"] = "Q4"
raw["game"]["status"]["long"] = "Quarter 4"
raw["game"]["status"]["timer"] = "15:00"
apisports.map_af_game(raw, "NFL", now=NOW + 89 * 60)
g, _ = apisports.map_af_game(raw, "NFL", now=NOW + 133 * 60)
check("(g3) period change restarts the frozen timer",
      g["status"] == "live")
g, _ = apisports.map_af_game(raw, "NFL", now=NOW + 134 * 60)
check("(g3) frozen 45 minutes after the last change demotes",
      g["status"] == "final")

# The Mercer case: the score moves while the clock stays frozen —
# the score change must NOT reset the clock timer.
raw = af_raw(9404, NOW - 2 * H, short="HT", timer="0:00",
             home=24, away=3)
apisports.map_af_game(raw, "NCAAF", now=NOW)
raw["scores"]["home"]["total"] = 27
g, _ = apisports.map_af_game(raw, "NCAAF", now=NOW + 30 * 60)
check("(g4) score change with frozen clock still live at 30 min",
      g["status"] == "live")
g, _ = apisports.map_af_game(raw, "NCAAF", now=NOW + 45 * 60)
check("(g4) score moved but clock frozen 45 minutes demotes",
      g["status"] == "final" and g["home_score"] == 27)

# A feed that never reports a clock: changing scores stay live no
# matter how long the period label sits still.
raw = bb_raw(9405, NOW - H, short="Q4", timer=None, home=98, away=95)
del raw["status"]["timer"]
g, _ = apisports.map_bb_game(raw, "NBA", apisports.NBA_CODES, now=NOW)
check("(g5) no-clock feed first sighting stays live",
      g["status"] == "live")
raw["scores"]["home"]["total"] = 110
raw["scores"]["away"]["total"] = 105
g, _ = apisports.map_bb_game(raw, "NBA", apisports.NBA_CODES,
                             now=NOW + 40 * 60)
check("(g5) no-clock feed with moving score live at 40 min",
      g["status"] == "live")
raw["scores"]["home"]["total"] = 121
g, _ = apisports.map_bb_game(raw, "NBA", apisports.NBA_CODES,
                             now=NOW + 80 * 60)
check("(g5) no-clock feed with moving score live at 80 min",
      g["status"] == "live")

# The feed blanks the timer at halftime: the game showed a clock in
# Q2, so the rule is armed and a frozen ("HT", no clock) pair still
# demotes once it sits past the span.
raw = af_raw(9406, NOW - 2 * H, short="Q2", timer="0:37",
             home=24, away=3)
apisports.map_af_game(raw, "NCAAF", now=NOW)
raw["game"]["status"]["short"] = "HT"
raw["game"]["status"]["long"] = "Halftime"
del raw["game"]["status"]["timer"]
g, _ = apisports.map_af_game(raw, "NCAAF", now=NOW + 5 * 60)
check("(g6) halftime pair change restarts the timer",
      g["status"] == "live")
g, _ = apisports.map_af_game(raw, "NCAAF", now=NOW + 49 * 60)
check("(g6) blank-timer halftime frozen 44 minutes still live",
      g["status"] == "live")
g, _ = apisports.map_af_game(raw, "NCAAF", now=NOW + 50 * 60)
check("(g6) blank-timer halftime frozen 45 minutes demoted",
      g["status"] == "final")

# ---------------------------------------------------------------------------
# (h) No-clock demotion: the feed has NEVER shown a clock for the
#     game, so the clock rule can never arm, and dribbling score
#     changes keep resetting the snapshot fallback. Start times
#     below are fresh enough that the age rule cannot fire, so
#     only the no-clock rule can act. (Dec 12, 2026: George
#     Washington vs Boston College and Georgia Tech vs Florida
#     sat at "Q2" with no clock for an hour+.)
# ---------------------------------------------------------------------------
def bb_noclock(gid, start, short="Q2", home=40, away=38):
    raw = bb_raw(gid, start, short=short, timer=None,
                 home=home, away=away)
    del raw["status"]["timer"]
    return raw


def af_noclock(gid, start, short="Q2", home=14, away=10):
    raw = af_raw(gid, start, short=short, timer=None,
                 home=home, away=away)
    del raw["game"]["status"]["timer"]
    return raw


# Basketball: period frozen at Q2. A score dribble at 30 minutes
# does NOT reset the period timer — that is the incident exactly.
raw = bb_noclock(9501, NOW - 30 * 60)
g, _ = apisports.map_bb_game(raw, "NCAAB", None, now=NOW)
check("(h1) no-clock Q2 first sighting stays live",
      g["status"] == "live")
raw["scores"]["home"]["total"] = 44
g, _ = apisports.map_bb_game(raw, "NCAAB", None, now=NOW + 30 * 60)
check("(h1) no-clock Q2 at 30 minutes still live (dribble ignored)",
      g["status"] == "live")
g, _ = apisports.map_bb_game(raw, "NCAAB", None, now=NOW + 61 * 60)
check("(h1) no-clock period frozen 61 minutes demoted",
      g["status"] == "final" and g["detail"] == "Final")
check("(h1) no-clock demotion keeps the last known score",
      g["home_score"] == 44 and g["away_score"] == 38)

# A period change restarts the period timer. (The score moves at
# each poll, as a live game's does — a frozen score is the fast
# prong's territory, section (j), not this one's.)
raw = bb_noclock(9502, NOW - 10 * 60, short="Q1")
apisports.map_bb_game(raw, "NCAAB", None, now=NOW)
raw["status"]["short"] = "Q2"
raw["status"]["long"] = "Quarter 2"
raw["scores"]["home"]["total"] = 44
g, _ = apisports.map_bb_game(raw, "NCAAB", None, now=NOW + 40 * 60)
check("(h2) period change at 40 minutes stays live",
      g["status"] == "live")
raw["scores"]["home"]["total"] = 52
g, _ = apisports.map_bb_game(raw, "NCAAB", None, now=NOW + 99 * 60)
check("(h2) 59 minutes after the change still live — timer reset",
      g["status"] == "live")
g, _ = apisports.map_bb_game(raw, "NCAAB", None, now=NOW + 101 * 60)
check("(h2) 61 minutes after the change demoted",
      g["status"] == "final")

# A game WITH a working clock is untouched by the new rule, even
# across 90 minutes of polls, and is never no-clock tracked.
raw = bb_raw(9503, NOW - 10 * 60, short="Q2", timer="5:32")
apisports.map_bb_game(raw, "NBA", apisports.NBA_CODES, now=NOW)
raw["status"]["timer"] = "4:10"
apisports.map_bb_game(raw, "NBA", apisports.NBA_CODES,
                      now=NOW + 30 * 60)
raw["status"]["short"] = "Q3"
raw["status"]["long"] = "Quarter 3"
raw["status"]["timer"] = "9:58"
apisports.map_bb_game(raw, "NBA", apisports.NBA_CODES,
                      now=NOW + 45 * 60)
raw["status"]["timer"] = "8:00"
g, _ = apisports.map_bb_game(raw, "NBA", apisports.NBA_CODES,
                             now=NOW + 90 * 60)
check("(h3) clocked game behaving normally stays live at 90 min",
      g["status"] == "live" and g["detail"] == "Q3 · 8:00")
check("(h3) clocked game is never no-clock tracked",
      ("bb", 9503) not in apisports._noclock_seen)

# Football: the period span is 75 minutes. (Score dribbles at 30
# and 70 minutes keep the fast prong out of this — it is the
# period prong on trial here.)
raw = af_noclock(9504, NOW - 30 * 60)
g, _ = apisports.map_af_game(raw, "NCAAF", now=NOW)
check("(h4) no-clock football first sighting stays live",
      g["status"] == "live")
raw["scores"]["home"]["total"] = 21
apisports.map_af_game(raw, "NCAAF", now=NOW + 30 * 60)
raw["scores"]["away"]["total"] = 17
apisports.map_af_game(raw, "NCAAF", now=NOW + 70 * 60)
g, _ = apisports.map_af_game(raw, "NCAAF", now=NOW + 74 * 60)
check("(h4) no-clock football period frozen 74 minutes still live",
      g["status"] == "live")
g, _ = apisports.map_af_game(raw, "NCAAF", now=NOW + 75 * 60)
check("(h4) no-clock football period frozen 75 minutes demoted",
      g["status"] == "final" and g["detail"] == "Final")

# Closing periods are exempt from the period prong (a long Q4 on a
# clock-less feed looks exactly like a real one), but the total
# no-clock cap still bounds them: basketball 3h30m. (The score
# keeps moving, as a live game's does — a 10-minute freeze would
# be the fast prong's kill, section (j), not the cap's.)
raw = bb_noclock(9505, NOW - 10 * 60, short="Q4", home=80, away=78)
apisports.map_bb_game(raw, "NBA", apisports.NBA_CODES, now=NOW)
raw["scores"]["home"]["total"] = 95
g, _ = apisports.map_bb_game(raw, "NBA", apisports.NBA_CODES,
                             now=NOW + 90 * 60)
check("(h5) no-clock Q4 exempt from the period prong at 90 min",
      g["status"] == "live")
raw["scores"]["home"]["total"] = 101
apisports.map_bb_game(raw, "NBA", apisports.NBA_CODES,
                      now=NOW + 205 * 60)
g, _ = apisports.map_bb_game(raw, "NBA", apisports.NBA_CODES,
                             now=NOW + 3 * H + 29 * 60)
check("(h5) no-clock game just inside the 3h30m cap stays live",
      g["status"] == "live")
g, _ = apisports.map_bb_game(raw, "NBA", apisports.NBA_CODES,
                             now=NOW + 3 * H + 31 * 60)
check("(h5) no-clock game past the 3h30m cap demoted",
      g["status"] == "final")

# The football cap is 4h30m, still inside the 5h start-age rule.
# (Score dribbles keep the fast prong out; the cap is on trial.)
raw = af_noclock(9506, NOW - 10 * 60, short="Q4")
apisports.map_af_game(raw, "NFL", now=NOW)
raw["scores"]["home"]["total"] = 17
apisports.map_af_game(raw, "NFL", now=NOW + 4 * H + 25 * 60)
g, _ = apisports.map_af_game(raw, "NFL", now=NOW + 4 * H + 29 * 60)
check("(h6) no-clock football just inside the 4h30m cap stays live",
      g["status"] == "live")
g, _ = apisports.map_af_game(raw, "NFL", now=NOW + 4 * H + 31 * 60)
check("(h6) no-clock football past the 4h30m cap demoted",
      g["status"] == "final")

# A clock appearing at any poll retires the no-clock rule for the
# game: when the timer later vanishes again, the (armed) clock
# rule owns the game, not this one.
raw = bb_noclock(9507, NOW - 10 * 60)
apisports.map_bb_game(raw, "NCAAB", None, now=NOW)
raw["scores"]["home"]["total"] = 43  # a dribble: not a zombie yet
g, _ = apisports.map_bb_game(raw, "NCAAB", None, now=NOW + 50 * 60)
check("(h7) no-clock at 50 minutes still live", g["status"] == "live")
raw["status"]["timer"] = "1:23"
g, _ = apisports.map_bb_game(raw, "NCAAB", None, now=NOW + 55 * 60)
check("(h7) clock appears — game stays live", g["status"] == "live")
check("(h7) clock appearing drops the no-clock tracking",
      ("bb", 9507) not in apisports._noclock_seen)
del raw["status"]["timer"]
g, _ = apisports.map_bb_game(raw, "NCAAB", None, now=NOW + 90 * 60)
check("(h7) clock gone again — clock rule owns it, still live",
      g["status"] == "live")

# ---------------------------------------------------------------------------
# (i) Restart survival: the trackers are mirrored into the durable
#     store (a temp SQLite file here, via AOBE_GUARD_STATE_DB), and
#     _reset_guard_state() wipes memory exactly the way a process
#     restart does — the next poll must rehydrate the timers and
#     resume them, not restart them. (Dec 12, 2026: Boston
#     University vs Maine and St. Bonaventure vs Temple stayed
#     "live" for an hour+ past the no-clock window across what
#     looked like a service restart.)
# ---------------------------------------------------------------------------
_guard_db_path = os.path.join(
    tempfile.mkdtemp(prefix="aobe-guard-"), "guard.db")
os.environ["AOBE_GUARD_STATE_DB"] = _guard_db_path
apisports._reset_guard_state()


def _guard_rows(gid):
    conn = sqlite3.connect(_guard_db_path)
    try:
        return conn.execute(
            "SELECT COUNT(*) FROM guard_state "
            "WHERE api = 'bb' AND game_id = ?", (str(gid),)
        ).fetchone()[0]
    finally:
        conn.close()


# (i1) No-clock game frozen in Q2 for 40 minutes, restart, then
# 25 more frozen minutes: 65 total across the restart demotes.
raw = bb_noclock(9601, NOW - 10 * 60)
g, _ = apisports.map_bb_game(raw, "NCAAB", None, now=NOW)
check("(i1) no-clock Q2 first sighting stays live",
      g["status"] == "live")
raw["scores"]["home"]["total"] = 45  # a dribble: must not matter
g, _ = apisports.map_bb_game(raw, "NCAAB", None, now=NOW + 40 * 60)
check("(i1) no-clock Q2 frozen 40 minutes still live",
      g["status"] == "live")
check("(i1) no-clock state persisted to the store",
      _guard_rows(9601) == 1)
apisports._reset_guard_state()
check("(i1) simulated restart wipes the in-memory trackers",
      ("bb", 9601) not in apisports._noclock_seen)
raw["scores"]["home"]["total"] = 48  # a dribble after the restart
g, _ = apisports.map_bb_game(raw, "NCAAB", None, now=NOW + 59 * 60)
check("(i1) 59 minutes across the restart still live",
      g["status"] == "live")
check("(i1) the period timer resumed, not restarted",
      apisports._noclock_seen[("bb", 9601)][2] == NOW)
g, _ = apisports.map_bb_game(raw, "NCAAB", None, now=NOW + 65 * 60)
check("(i1) 65 minutes frozen across the restart demoted",
      g["status"] == "final" and g["detail"] == "Final")

# (i2) Same, but the period changes after the restart: the timer
# resets at the change and the game lives a full new window.
raw = bb_noclock(9602, NOW - 10 * 60, short="Q1")
apisports.map_bb_game(raw, "NCAAB", None, now=NOW)
raw["scores"]["home"]["total"] = 44  # dribbles: not a zombie
apisports.map_bb_game(raw, "NCAAB", None, now=NOW + 40 * 60)
apisports._reset_guard_state()
raw["status"]["short"] = "Q2"
raw["status"]["long"] = "Quarter 2"
raw["scores"]["away"]["total"] = 41
g, _ = apisports.map_bb_game(raw, "NCAAB", None, now=NOW + 50 * 60)
check("(i2) period change after the restart stays live",
      g["status"] == "live")
raw["scores"]["home"]["total"] = 50
g, _ = apisports.map_bb_game(raw, "NCAAB", None, now=NOW + 109 * 60)
check("(i2) 59 minutes after the change still live — timer reset",
      g["status"] == "live")
g, _ = apisports.map_bb_game(raw, "NCAAB", None, now=NOW + 111 * 60)
check("(i2) 61 minutes after the change demoted",
      g["status"] == "final")

# (i3) The clock-freeze rule's state survives a restart too: a
# (Q3, "5:00") pair frozen 20 minutes before the restart demotes
# 35 minutes after it FIRST froze, not 35 after the restart.
raw = bb_raw(9603, NOW - H, short="Q3", timer="5:00")
apisports.map_bb_game(raw, "NBA", apisports.NBA_CODES, now=NOW)
apisports.map_bb_game(raw, "NBA", apisports.NBA_CODES,
                      now=NOW + 20 * 60)
apisports._reset_guard_state()
g, _ = apisports.map_bb_game(raw, "NBA", apisports.NBA_CODES,
                             now=NOW + 34 * 60)
check("(i3) clock frozen 34 minutes across the restart still live",
      g["status"] == "live")
check("(i3) the clock timer resumed, not restarted",
      apisports._clock_seen[("bb", 9603)][1] == NOW)
g, _ = apisports.map_bb_game(raw, "NBA", apisports.NBA_CODES,
                             now=NOW + 36 * 60)
check("(i3) clock frozen 36 minutes across the restart demoted",
      g["status"] == "final")

# (i4) The frozen-snapshot fallback state survives as well, and a
# game the feed finally reports finished loses its persisted row.
raw = bb_raw(9604, None)  # no start time -> snapshot fallback
apisports.map_bb_game(raw, "NBA", apisports.NBA_CODES, now=NOW)
apisports._reset_guard_state()
g, _ = apisports.map_bb_game(raw, "NBA", apisports.NBA_CODES,
                             now=NOW + 16 * 60)
check("(i4) snapshot frozen 16 minutes across the restart demoted",
      g["status"] == "final")
g, _ = apisports.map_bb_game(bb_raw(9601, NOW - 10 * 60, short="FT"),
                             "NCAAB", None, now=NOW + 70 * 60)
check("(i4) feed-final after demotion renders final",
      g["status"] == "final" and g["detail"] == "Final")
check("(i4) forget prunes the persisted row", _guard_rows(9601) == 0)

os.environ.pop("AOBE_GUARD_STATE_DB", None)
apisports._reset_guard_state()

# ---------------------------------------------------------------------------
# (j) Fast prong: a never-clocked game whose SCORE freezes in a
#     playing period demotes in 10 minutes, not 60+. (Dec 12,
#     2026, second wave: Norfolk State vs Hampton, Youngstown
#     State, and Yale vs UC Santa Barbara all sat at "Q2", no
#     clock, score frozen, while the period prong took an hour.)
#     Start times are fresh enough that the age rule cannot fire,
#     and every scenario stays inside the period spans, so only
#     the fast prong can act unless stated otherwise.
# ---------------------------------------------------------------------------
# (j1) The incident shape, replayed: Q2, no clock, 51-57 frozen.
raw = bb_noclock(9701, NOW - 30 * 60, home=51, away=57)
g, _ = apisports.map_bb_game(raw, "NCAAB", None, now=NOW)
check("(j1) frozen-score Q2 first sighting stays live",
      g["status"] == "live")
g, _ = apisports.map_bb_game(raw, "NCAAB", None, now=NOW + 9 * 60)
check("(j1) score frozen 9 minutes still live", g["status"] == "live")
g, _ = apisports.map_bb_game(raw, "NCAAB", None, now=NOW + 10 * 60)
check("(j1) score frozen 10 minutes demoted to final",
      g["status"] == "final" and g["detail"] == "Final")
check("(j1) fast demotion keeps the last known score",
      g["home_score"] == 51 and g["away_score"] == 57)

# (j2) A score change restarts the fast timer (and only it).
raw = bb_noclock(9702, NOW - 30 * 60)
apisports.map_bb_game(raw, "NCAAB", None, now=NOW)
raw["scores"]["home"]["total"] = 42
g, _ = apisports.map_bb_game(raw, "NCAAB", None, now=NOW + 9 * 60)
check("(j2) dribble at 9 minutes stays live", g["status"] == "live")
g, _ = apisports.map_bb_game(raw, "NCAAB", None, now=NOW + 18 * 60)
check("(j2) 9 minutes after the dribble still live",
      g["status"] == "live")
g, _ = apisports.map_bb_game(raw, "NCAAB", None, now=NOW + 19 * 60)
check("(j2) 10 minutes after the dribble demoted",
      g["status"] == "final")

# (j3) Halftime is exempt — and the frozen halftime score does
# not carry into the next period: the fast timer starts when
# play resumes (the period change restarts it).
raw = bb_noclock(9703, NOW - 30 * 60, short="HT")
g, _ = apisports.map_bb_game(raw, "NCAAB", None, now=NOW)
check("(j3) no-clock halftime first sighting stays live",
      g["status"] == "live")
g, _ = apisports.map_bb_game(raw, "NCAAB", None, now=NOW + 10 * 60)
check("(j3) halftime score frozen 10 minutes still live",
      g["status"] == "live")
g, _ = apisports.map_bb_game(raw, "NCAAB", None, now=NOW + 30 * 60)
check("(j3) halftime score frozen 30 minutes still live",
      g["status"] == "live")
raw["status"]["short"] = "Q3"
raw["status"]["long"] = "Quarter 3"
g, _ = apisports.map_bb_game(raw, "NCAAB", None, now=NOW + 35 * 60)
check("(j3) play resumes — still live, fast timer restarted",
      g["status"] == "live")
g, _ = apisports.map_bb_game(raw, "NCAAB", None, now=NOW + 44 * 60)
check("(j3) 9 minutes after the resumption still live",
      g["status"] == "live")
g, _ = apisports.map_bb_game(raw, "NCAAB", None, now=NOW + 45 * 60)
check("(j3) 10 frozen minutes after the resumption demoted",
      g["status"] == "final")

# (j4) Football halftime is exempt the same way.
raw = af_noclock(9704, NOW - 30 * 60, short="HT")
g, _ = apisports.map_af_game(raw, "NCAAF", now=NOW)
check("(j4) no-clock football halftime first sighting stays live",
      g["status"] == "live")
g, _ = apisports.map_af_game(raw, "NCAAF", now=NOW + 30 * 60)
check("(j4) football halftime frozen 30 minutes still live",
      g["status"] == "live")

# (j5) A game WITH a clock is never fast-tracked: its score can
# freeze for half an hour while the clock advances and it stays
# live (the clock rules own it, on their longer spans).
raw = bb_raw(9705, NOW - 10 * 60, short="Q2", timer="5:32",
             home=60, away=58)
g, _ = apisports.map_bb_game(raw, "NBA", apisports.NBA_CODES, now=NOW)
check("(j5) clocked game first sighting stays live",
      g["status"] == "live")
for mins, tmr in ((10, "4:45"), (20, "3:58"), (30, "2:30")):
    raw["status"]["timer"] = tmr
    g, _ = apisports.map_bb_game(raw, "NBA", apisports.NBA_CODES,
                                 now=NOW + mins * 60)
check("(j5) clocked game, score frozen 30 minutes, still live",
      g["status"] == "live" and g["detail"] == "Q2 · 2:30")
check("(j5) clocked game is never no-clock tracked",
      ("bb", 9705) not in apisports._noclock_seen)

# (j6) The fast timer is persisted like the others: 6 frozen
# minutes, a restart, then 4 more — 10 across the restart demotes,
# and the resumed score timer is the pre-restart one.
_fast_db_path = os.path.join(
    tempfile.mkdtemp(prefix="aobe-guard-fast-"), "guard.db")
os.environ["AOBE_GUARD_STATE_DB"] = _fast_db_path
apisports._reset_guard_state()


def _fast_rows(gid):
    conn = sqlite3.connect(_fast_db_path)
    try:
        return conn.execute(
            "SELECT COUNT(*) FROM guard_state "
            "WHERE api = 'bb' AND game_id = ?", (str(gid),)
        ).fetchone()[0]
    finally:
        conn.close()


raw = bb_noclock(9706, NOW - 30 * 60, home=51, away=57)
apisports.map_bb_game(raw, "NCAAB", None, now=NOW)
g, _ = apisports.map_bb_game(raw, "NCAAB", None, now=NOW + 6 * 60)
check("(j6) score frozen 6 minutes still live", g["status"] == "live")
check("(j6) fast-prong state persisted to the store",
      _fast_rows(9706) == 1)
apisports._reset_guard_state()
g, _ = apisports.map_bb_game(raw, "NCAAB", None, now=NOW + 9 * 60)
check("(j6) 9 frozen minutes across the restart still live",
      g["status"] == "live")
check("(j6) the score timer resumed, not restarted",
      apisports._noclock_seen[("bb", 9706)][4] == NOW)
g, _ = apisports.map_bb_game(raw, "NCAAB", None, now=NOW + 10 * 60)
check("(j6) 10 frozen minutes across the restart demoted",
      g["status"] == "final")

os.environ.pop("AOBE_GUARD_STATE_DB", None)
apisports._reset_guard_state()

# ---------------------------------------------------------------------------
# (k) Live freshness wiring: the fastest live cadence is 15s, the
#     adaptive rule scales it back per extra live league in the
#     API (the 7,000/day budget guardrail), and only leagues with
#     a game in progress earn a live cadence at all.
# ---------------------------------------------------------------------------
import provider as provmod  # noqa: E402

check("(k) base live TTL is 15 seconds", apisports.TTL_LIVE == 15)
check("(k) adaptive cadence: 0 or 1 live league -> 15s",
      apisports.live_slate_ttl(0) == 15
      and apisports.live_slate_ttl(1) == 15)
check("(k) adaptive cadence: 2 live leagues -> 30s, 3 -> 45s",
      apisports.live_slate_ttl(2) == 30
      and apisports.live_slate_ttl(3) == 45)
check("(k) the daily budget guard is unchanged",
      apisports.DAILY_BUDGET == 7000)

_mixin = provmod.RealProviderMixin()
_mixin._slate = None
check("(k) first build of a process uses the base live TTL",
      _mixin._league_ttl("NBA") == 15)
_mixin._slate = [{"league": "NBA", "status": "live"},
                 {"league": "NCAAB", "status": "upcoming"}]
check("(k) the live league earns the 15s cadence",
      _mixin._league_ttl("NBA") == 15)
check("(k) an idle league is never polled at live speed",
      _mixin._league_ttl("NCAAB") == apisports.TTL_SLATE)
check("(k) slate TTL follows the one live league",
      _mixin._slate_ttl() == 15)
_mixin._slate = [{"league": "NBA", "status": "live"},
                 {"league": "NCAAB", "status": "live"}]
check("(k) two live leagues scale both to 30s",
      _mixin._league_ttl("NBA") == 30
      and _mixin._league_ttl("NCAAB") == 30
      and _mixin._slate_ttl() == 30)
_mixin._slate = [{"league": "NBA", "status": "final"}]
check("(k) nothing live -> the slate rides the 5-minute TTL",
      _mixin._slate_ttl() == apisports.TTL_SLATE
      and _mixin._league_ttl("NBA") == apisports.TTL_SLATE)

print(f"\nAll {len(CHECKS)} checks passed.")
