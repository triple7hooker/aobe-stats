"""AHL public-feed adapter for the AOBE Live Sports pipe.

Dec 30, 2026 — the pipe's third catcher, built for
HockeyTech's public feed (lscluster.hockeytech.com), the
feed the AHL's own site and apps run on. No key, no vendor,
no resale: these rows power AOBE's own pages only, exactly
like the ESPN and NHL adapters'. The Colorado Eagles —
Randy's local team — are in this data.

Two views carry the league:

* modulekit / scorebar — the board's scores. One pull
  returns a three-day window (yesterday / today / tomorrow
  by the feed's own clock) as plain JSON; the parser keeps
  only the rows belonging to the Denver slate day asked
  for, keyed off each game's own ISO start stamp converted
  to Denver — the feed's Date field is venue-local and a
  late Pacific start is the same Denver evening.

* statviewfeed / gameSummary — the deep layer (the view
  name is case-sensitive: "gameSummary" answers, every
  other spelling returns an InvalidView error; the
  modulekit game-summary tab names — game_summary,
  gamesummary, game, gamecenter, boxscore, gamesheet —
  all answer "Undefined Tab"). The payload is JSONP-
  wrapped ((...) around the JSON) and carries team totals
  (shots, power play, penalty minutes), full skater and
  goalie lines, and the period-by-period scoring summary
  with scorers and assists. Probed live Dec 30, 2026
  against game 1029568 (Charlotte @ Cleveland, final).

espn_feed's doctrine holds here, unchanged:

* BROWSER USER-AGENT, ALWAYS — the transport is
  espn_feed's own (fetch_json for the scorebar,
  fetch_body for the JSONP payload), so the UA discipline
  and the ledger's reason vocabulary are shared.

* PARSERS ARE PROVEN AGAINST CAPTURED PAYLOADS. The parse
  functions below are pure and are exercised against real
  payloads captured from the live feed on Dec 30, 2026.
  A shape this module does not recognize parses to an
  empty list / None — a named zero for the caller, never
  an exception and never invented rows.

* NAMES COME FROM THE FEED. Team names are the feed's own
  LongName ("Colorado Eagles"); player names are the
  feed's firstName + lastName.

WHAT THE FEED DOES NOT CARRY (and this adapter therefore
never prints): the AHL's team totals report hits and
faceoffs as 0 for every team — untracked, not played —
so the label builder omits both, and skater time-on-ice
prints "0:00" even for skaters who played, so AHL lines
carry no TOI. What IS real: shots, power-play goals and
opportunities, penalty minutes, and every skater/goalie
counting line in the gameSummary.
"""

import json
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import espn_feed

BASE = "https://lscluster.hockeytech.com/feed/index.php"
KEY = "33dcb980ec36bdaf"
CLIENT = "ahl"

# This adapter's league registry, shaped like the other
# adapters' (pipe.py merges all three for its league/sport
# maps and its scores-ingest cycle).
LEAGUES = {
    "AHL": {"family": "hockey"},
}

# The feed's GameStatus vocabulary -> the pipe's status
# vocabulary. "1" is a scheduled game (its GameStatusString
# is the venue-local start time), "2" is in progress, "4"
# is final. A status outside this map is a shape this
# adapter does not recognize: the game is skipped, never
# guessed at.
_STATE_MAP = {"1": "upcoming", "2": "live", "4": "final"}

_DENVER = ZoneInfo("America/Denver")
_ORDINALS = {1: "1st", 2: "2nd", 3: "3rd"}

# The transport seam is espn_feed's: one opener, one
# browser UA, one reason vocabulary, and the check suites'
# set_opener swap drives this adapter too.
fetch_json = espn_feed.fetch_json


def scoreboard_url(league, day_iso):
    """The scorebar pull. The feed takes no date — it
    answers its own three-day window and parse_scoreboard
    keeps the asked-for Denver day's rows."""
    return (f"{BASE}?feed=modulekit&view=scorebar"
            f"&key={KEY}&client_code={CLIENT}")


def game_summary_url(game_id):
    """One game's statviewfeed gameSummary (JSONP-wrapped).
    The view name is case-sensitive — see the module
    docstring."""
    return (f"{BASE}?feed=statviewfeed&view=gameSummary"
            f"&game_id={game_id}&key={KEY}"
            f"&client_code={CLIENT}")


def fetch_game_summary(game_id, timeout=8):
    """(payload, None) on success, (None, reason) on any
    failure — espn_feed.fetch_json's contract, over the
    JSONP-wrapped body: the wrapper is stripped before the
    JSON parse, and a body that is neither wrapped JSON
    nor plain JSON answers "bad-json". Never raises."""
    body, err = espn_feed.fetch_body(
        game_summary_url(game_id), timeout)
    if body is None:
        return None, err
    try:
        if isinstance(body, (bytes, bytearray)):
            body = body.decode("utf-8", "replace")
        text = body.strip()
        if text.startswith("(") and text.endswith(")"):
            text = text[1:-1]
        return json.loads(text), None
    except Exception:
        return None, "bad-json"


def _start_detail(start_ts, slate_day):
    """An upcoming game's detail in the site's house style
    (nhl_feed._start_detail's words, re-derived here so
    this adapter keeps no second dependency): "Today
    5:00 PM MT" on the slate day, "Tomorrow ..." the day
    after, else the weekday."""
    if start_ts is None:
        return ""
    dt = datetime.fromtimestamp(start_ts, tz=_DENVER)
    text = dt.strftime("%-I:%M %p")
    try:
        asked = datetime.strptime(
            slate_day, "%Y-%m-%d").date()
    except (TypeError, ValueError):
        asked = None
    if asked is not None and dt.date() == asked:
        return f"Today {text} MT"
    if asked is not None and dt.date() == asked + timedelta(
            days=1):
        return f"Tomorrow {text} MT"
    return f"{dt.strftime('%a')} {text} MT"


def _live_detail(game):
    """A live game's detail from its period + clock fields,
    in the house style ("2nd Period · 17:11" — the clock
    the feed prints is time remaining in the period, the
    same convention the NHL adapter reads). An intermission
    says so; overtime and the shootout name themselves. A
    live game whose period the feed has not printed yet
    reads plainly "Live"."""
    if str(game.get("Intermission") or "") == "1":
        return "Intermission"
    try:
        period = int(game.get("Period") or 0)
    except (TypeError, ValueError):
        period = 0
    clock = str(game.get("GameClock") or "").strip()
    if period >= 5:
        return "Shootout"
    if period == 4:
        return f"OT · {clock}" if clock else "OT"
    ordinal = _ORDINALS.get(period)
    if ordinal and clock:
        return f"{ordinal} Period · {clock}"
    return "Live"


def _final_detail(game):
    """A final's detail from the period it ended in: the
    scorebar prints period 4 for an overtime finish and 5
    for a shootout, the same convention nhl_feed reads off
    its outcome stamp."""
    try:
        period = int(game.get("Period") or 0)
    except (TypeError, ValueError):
        period = 0
    if period >= 5:
        return "Final · SO"
    if period == 4:
        return "Final · OT"
    return "Final"


def parse_scoreboard(payload, league, day_iso):
    """Scorebar payload -> pipe score rows for ONE Denver
    slate day, in espn_feed.parse_scoreboard's exact row
    shape ({vendor_game_id, home_name, away_name,
    home_abbr, away_abbr, home_score, away_score, status,
    detail, start_ts}).

    The scorebar answers a three-day window whatever day
    is asked for, so a game belongs to the day when its
    own ISO start stamp falls on that day IN DENVER (the
    feed's Date field is venue-local; a 7:00 PM Pacific
    start is a 8:00 PM Denver start the same evening, and
    the stamp — not the venue's calendar — is the slate's
    truth). A game missing either team's name or code, or
    carrying a GameStatus outside the known vocabulary, is
    skipped. Scores stay None until the feed prints them.
    Returns [] when the window holds no game for the day —
    the caller logs the zero; this function never invents.
    """
    rows = []
    if not isinstance(payload, dict):
        return rows
    kit = payload.get("SiteKit") or {}
    for g in kit.get("Scorebar") or []:
        if not isinstance(g, dict):
            continue
        mapped = _STATE_MAP.get(str(g.get("GameStatus")
                                     or ""))
        if mapped is None:
            continue
        start_ts = espn_feed._parse_ts(
            g.get("GameDateISO8601"))
        if start_ts is None:
            continue
        denver_day = datetime.fromtimestamp(
            start_ts, tz=_DENVER).date().isoformat()
        if denver_day != day_iso:
            continue
        home = (g.get("HomeLongName") or "").strip()
        away = (g.get("VisitorLongName") or "").strip()
        home_abbr = (g.get("HomeCode") or "").strip()
        away_abbr = (g.get("VisitorCode") or "").strip()
        if not home or not away or not home_abbr \
                or not away_abbr:
            continue
        if mapped == "live":
            detail = _live_detail(g)
        elif mapped == "final":
            detail = _final_detail(g)
        else:
            detail = _start_detail(start_ts, day_iso)
        rows.append({
            "vendor_game_id": str(g.get("ID") or ""),
            "home_name": home,
            "away_name": away,
            "home_abbr": home_abbr,
            "away_abbr": away_abbr,
            "home_score": espn_feed._score(
                g.get("HomeGoals")),
            "away_score": espn_feed._score(
                g.get("VisitorGoals")),
            "status": mapped,
            "detail": detail,
            "start_ts": start_ts,
        })
    return [r for r in rows if r["vendor_game_id"]]


def hk_summary_labels(stats):
    """One side's AHL gameSummary team totals -> the site's
    hockey label vocabulary {label: display string}, or
    None when the side carries no shots line. Only the
    totals this feed actually tracks are labeled: shots,
    power play (goals/opportunities, the way the feed
    counts it) and penalty minutes. Hits and faceoffs are
    printed 0 for every team by this feed — untracked,
    not played — and stay absent rather than reading as
    a real zero."""
    if not isinstance(stats, dict):
        return None
    shots = espn_feed._fnum(stats.get("shots"))
    if shots is None:
        return None
    out = {"Shots": f"{shots:g}"}
    pp_g = espn_feed._fnum(stats.get("powerPlayGoals"))
    pp_o = espn_feed._fnum(
        stats.get("powerPlayOpportunities"))
    if pp_g is not None and pp_o is not None:
        out["Power Play"] = f"{pp_g:g}/{pp_o:g}"
    pim = espn_feed._fnum(stats.get("penaltyMinuteCount"))
    if pim is not None:
        out["Penalty Minutes"] = f"{pim:g}"
    return out


def _player_name(info):
    first = (info or {}).get("firstName") or ""
    last = (info or {}).get("lastName") or ""
    return f"{first} {last}".strip()


def _skater_line(entry):
    """One AHL skater entry -> the shared hockey player
    shape espn_feed.parse_box_players emits ({pid, name,
    position, starter, stats, minutes, fg, goalie, toi}),
    with stats in the G / A / Pts / +/- / Shots / PIM
    vocabulary. Points are the feed's own printed points.
    The feed's skater TOI prints "0:00" for players who
    plainly played (see the module docstring), so toi
    stays None here — an AHL line never shows a clock the
    feed did not really keep. None when the entry carries
    no usable line."""
    info = (entry or {}).get("info") or {}
    stats = (entry or {}).get("stats") or {}
    name = _player_name(info)
    if not name or info.get("id") is None:
        return None
    out = {}
    for key, label in (("goals", "G"), ("assists", "A"),
                       ("points", "Pts"),
                       ("plusMinus", "+/-"),
                       ("shots", "Shots"),
                       ("penaltyMinutes", "PIM")):
        value = espn_feed._fnum(stats.get(key))
        if value is not None:
            out[label] = value
    if not out:
        return None
    return {
        "pid": str(info["id"]), "name": name,
        "position": info.get("position") or "",
        "starter": bool(entry.get("starting")),
        "stats": out, "minutes": None, "fg": None,
        "goalie": False, "toi": None,
    }


def _goalie_line(entry):
    """One AHL goalie entry -> the shared hockey player
    shape with the goalie vocabulary (Saves / Shots
    Against / Goals Against / SV%). SV% is saves over
    shots against — arithmetic on printed numbers — and
    prints the way ESPN prints it (".964"). A goalie who
    never entered (no time on ice, no shots faced) returns
    None: a name with no numbers is not a line."""
    info = (entry or {}).get("info") or {}
    stats = (entry or {}).get("stats") or {}
    name = _player_name(info)
    if not name or info.get("id") is None:
        return None
    toi = stats.get("timeOnIce")
    if not isinstance(toi, str) or not toi:
        toi = None
    saves = espn_feed._fnum(stats.get("saves"))
    against = espn_feed._fnum(stats.get("shotsAgainst"))
    ga = espn_feed._fnum(stats.get("goalsAgainst"))
    if toi in (None, "0:00") and not against:
        return None
    out = {}
    if saves is not None:
        out["Saves"] = saves
    if against is not None:
        out["Shots Against"] = against
    if ga is not None:
        out["Goals Against"] = ga
    if saves is not None and against:
        out["SV%"] = f"{saves / against:.3f}".lstrip("0")
    if not out:
        return None
    return {
        "pid": str(info["id"]), "name": name,
        "position": info.get("position") or "G",
        "starter": bool(entry.get("starting")),
        "stats": out, "minutes": None, "fg": None,
        "goalie": True, "toi": toi,
    }


def _scoring(payload):
    """The gameSummary's period goals -> [{label, text,
    side}] in game order: "1st · 2:19" / "Josh Eernisse
    (CLE) · assists Roman Ahcan, Max McCue", with the
    feed's own strength flags appended — (PP), (SH),
    (EN), (PS). A goal naming no scorer is skipped: the
    feed's word or nothing."""
    out = []
    for period in payload.get("periods") or []:
        if not isinstance(period, dict):
            continue
        pinfo = period.get("info") or {}
        plabel = pinfo.get("longName") or ""
        for goal in period.get("goals") or []:
            if not isinstance(goal, dict):
                continue
            scorer = _player_name(goal.get("scoredBy"))
            if not scorer:
                continue
            team = goal.get("team") or {}
            abbr = team.get("abbreviation") or ""
            text = f"{scorer} ({abbr})" if abbr else scorer
            assists = [_player_name(a)
                       for a in goal.get("assists") or []]
            assists = [a for a in assists if a]
            if assists:
                text += " · assists " + ", ".join(assists)
            props = goal.get("properties") or {}
            for key, tag in (("isPowerPlay", "PP"),
                             ("isShortHanded", "SH"),
                             ("isEmptyNet", "EN"),
                             ("isPenaltyShot", "PS")):
                if str(props.get(key) or "") == "1":
                    text += f" ({tag})"
            when = str(goal.get("time") or "").strip()
            label = f"{plabel} · {when}" if plabel and when \
                else (plabel or when)
            out.append({"label": label, "text": text,
                        "side": None})
    return out


def parse_game_summary(payload, game_id=None):
    """gameSummary payload -> espn_feed.parse_summary's
    shape ({state, detail, elapsed_minutes, scores,
    team_names, team_stats, players, scoring}) or None
    when the payload has no readable details block.
    team_stats are the feed's raw totals per side (the
    label builder is hk_summary_labels above, the same
    split the ESPN families keep); players are the shared
    hockey shape (see _skater_line / _goalie_line), so the
    pipe's hockey row builder serves both leagues'
    summaries unchanged. state reads the payload's own
    final/started stamps; the slate's scorebar row stays
    the status authority — this state only tells the live
    layer whether the landing is a final's."""
    if not isinstance(payload, dict):
        return None
    details = payload.get("details") or {}
    if not details:
        return None
    if str(details.get("final") or "") == "1":
        state = "final"
    elif str(details.get("started") or "") == "1":
        state = "live"
    else:
        state = "upcoming"
    sides = {}
    for key, side in (("visitingTeam", "away"),
                      ("homeTeam", "home")):
        team = payload.get(key) or {}
        info = team.get("info") or {}
        players = []
        for entry in team.get("skaters") or []:
            line = _skater_line(entry)
            if line is not None:
                players.append(line)
        for entry in team.get("goalies") or []:
            line = _goalie_line(entry)
            if line is not None:
                players.append(line)
        sides[side] = {
            "name": info.get("name") or "",
            "stats": team.get("stats") or {},
            "players": players,
        }
    scores = {}
    for side in ("away", "home"):
        goals = sides[side]["stats"].get("goals")
        scores[side] = espn_feed._score(goals)
    return {
        "state": state, "detail": "",
        "elapsed_minutes": None,
        "scores": scores,
        "team_names": {side: sides[side]["name"]
                       for side in ("away", "home")},
        "team_stats": {side: sides[side]["stats"]
                       for side in ("away", "home")},
        "players": {side: sides[side]["players"]
                    for side in ("away", "home")},
        "scoring": _scoring(payload),
    }
