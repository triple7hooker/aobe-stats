"""ESPN public-feed adapter for the AOBE Live Sports pipe.

Dec 25, 2026 — the pipe's first catcher (design spec Part 3.2,
built dark-then-lit for the scores and upcoming-stats layers).
ESPN's public site API (site.api.espn.com) is a free feed the
ESPN website itself runs on. Two hard lessons are encoded here
from line one:

* BROWSER USER-AGENT, ALWAYS. The Dec 24, 02:00 deploy was
  rolled back because ESPN answers 403 to an application
  user-agent and 200 to a browser one. Every request this
  module makes carries the browser UA below; there is no code
  path that can send anything else.

* PARSERS ARE PROVEN AGAINST CAPTURED PAYLOADS. The parse
  functions below are pure (payload in, rows out) and are
  exercised by check_pipe_dec25.py against real payloads
  captured from the live feed on Dec 25, 2026 (fixtures/).
  A payload shape this module does not recognize parses to
  an empty list — a named zero for the caller's ledger,
  never an exception and never invented rows.

What this adapter knows (and nothing else in the pipe needs
to): the scoreboard URL shape per league, the FBS / Division I
group parameters that keep the college slates complete, the
status vocabulary ("pre" / "in" / "post"), and the team
statistics payload's stat names. It emits the pipe's own row
shapes; the glance-grid label vocabulary stays with
apisports.py (af_team_labels / bb_labels_pair), which this
module feeds with inputs in their own vocabulary.

Licensing note (resale-rights check, Dec 25, 2026): these
rows power AOBE's own pages only. Nothing here is a feed
for anyone else.
"""

import json
import urllib.request
from datetime import datetime, timezone

BROWSER_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
              "AppleWebKit/537.36 (KHTML, like Gecko) "
              "Chrome/131.0.0.0 Safari/537.36")

BASE = "https://site.api.espn.com/apis/site/v2/sports"

# THE LEAGUE REGISTRY (Dec 25, 2026, cutover layer). This
# table is the ONLY place a league's feed facts live: its
# sport family (which parser family + label builder serves
# it), its scoreboard path, its groups param, and its clock
# shape (period length x regulation periods, for live Pace).
# pipe.py derives its league/sport maps from this table and
# nothing else, so a new league is ONE entry here plus a
# parser family — no surgery anywhere else. A league whose
# family has no parser yet must not be added: an entry the
# pipe cannot parse is a silent zero with a name.
#
# groups: NCAAF 80 = FBS (the bowls live there); NCAAB 50 =
# NCAA Division I. Without them the college scoreboards
# answer a partial "featured" slate — a quiet incompleteness
# this table exists to prevent.
#
# NAMED NEXT LAYER (Randy, Dec 25, 2026 — design for these,
# do not build them in the cutover; see STAGE.md addendum):
# MLB, college baseball (only if the feed carries it), WNBA
# (basketball family — a registry entry plus a slate-side
# league the app does not carry yet), UFC (its own family;
# the scoreboard answers only with the browser UA this
# module always sends), NASCAR (ESPN's racing endpoints are
# dead — source unproven; February/Daytona is its proof
# window; design for it, promise nothing).
#
# BUILT Dec 30, 2026 (expansion stage): NHL (hockey family —
# scores stay on the NHL's own feed via nhl_feed.py; this
# entry exists so the pipe's live layer can read ESPN NHL
# summaries for the deep game-page stats) and SOCCER (ten
# leagues, soccer family: scoreboards + summaries incl.
# team totals and scoring plays, proven live Dec 30, 2026
# against all ten slugs below — every one answered 200 with
# its own league name; EPL carried 7 events that day, the
# rest were between matchdays, an honest zero).
LEAGUES = {
    "NFL": {"family": "football", "path": "football/nfl",
            "groups": None, "period_minutes": 15.0,
            "periods": 4},
    "NCAAF": {"family": "football",
              "path": "football/college-football",
              "groups": "80", "period_minutes": 15.0,
              "periods": 4},
    "NBA": {"family": "basketball", "path": "basketball/nba",
            "groups": None, "period_minutes": 12.0,
            "periods": 4},
    "NCAAB": {"family": "basketball",
              "path": "basketball/mens-college-basketball",
              "groups": "50", "period_minutes": 20.0,
              "periods": 2},
    "NHL": {"family": "hockey", "path": "hockey/nhl",
            "groups": None, "period_minutes": 20.0,
            "periods": 3},
    "EPL": {"family": "soccer", "path": "soccer/eng.1",
            "groups": None, "period_minutes": 45.0,
            "periods": 2},
    "LALIGA": {"family": "soccer", "path": "soccer/esp.1",
               "groups": None, "period_minutes": 45.0,
               "periods": 2},
    "BUNDESLIGA": {"family": "soccer", "path": "soccer/ger.1",
                   "groups": None, "period_minutes": 45.0,
                   "periods": 2},
    "SERIEA": {"family": "soccer", "path": "soccer/ita.1",
               "groups": None, "period_minutes": 45.0,
               "periods": 2},
    "LIGUE1": {"family": "soccer", "path": "soccer/fra.1",
               "groups": None, "period_minutes": 45.0,
               "periods": 2},
    "MLS": {"family": "soccer", "path": "soccer/usa.1",
            "groups": None, "period_minutes": 45.0,
            "periods": 2},
    "LIGAMX": {"family": "soccer", "path": "soccer/mex.1",
               "groups": None, "period_minutes": 45.0,
               "periods": 2},
    "UCL": {"family": "soccer", "path": "soccer/uefa.champions",
            "groups": None, "period_minutes": 45.0,
            "periods": 2},
    "UEL": {"family": "soccer", "path": "soccer/uefa.europa",
            "groups": None, "period_minutes": 45.0,
            "periods": 2},
    "WCUP": {"family": "soccer", "path": "soccer/fifa.world",
             "groups": None, "period_minutes": 45.0,
             "periods": 2},
}

_STATE_MAP = {"pre": "upcoming", "in": "live", "post": "final"}

# The fetch seam: production uses urllib with the browser UA;
# the check suite replaces this with a fixture reader. A
# replacement must accept (url, timeout) and return the raw
# response body as bytes, raising on any failure — the same
# contract _urlopen follows.
_opener = None


def set_opener(fn):
    """Swap the transport (tests only). Pass None to restore
    the real urllib transport."""
    global _opener
    _opener = fn


def _urlopen(url, timeout):
    req = urllib.request.Request(url, headers={
        "User-Agent": BROWSER_UA,
        "Accept": "application/json",
    })
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def fetch_body(url, timeout=8):
    """(body_bytes, None) on success, (None, reason) on any
    failure — fetch_json's transport half, exposed for the
    one adapter whose feed is not plain JSON (ahl_feed's
    JSONP-wrapped gameSummary). Same opener seam, same
    reason vocabulary. Never raises."""
    opener = _opener or _urlopen
    try:
        return opener(url, timeout), None
    except Exception as exc:
        code = getattr(exc, "code", None)
        if code:
            return None, f"http-{code}"
        return None, f"fetch-{exc.__class__.__name__}"


def fetch_json(url, timeout=8):
    """(payload, None) on success, (None, reason) on any
    failure. Reasons are short ledger vocabulary: the HTTP
    status when there is one, the exception class otherwise,
    "bad-json" for an undecodable body. Never raises."""
    body, err = fetch_body(url, timeout)
    if body is None:
        return None, err
    try:
        if isinstance(body, (bytes, bytearray)):
            body = body.decode("utf-8", "replace")
        return json.loads(body), None
    except Exception:
        return None, "bad-json"


def scoreboard_url(league, day_iso):
    """The day's scoreboard for one league. `day_iso` is the
    Denver slate day (YYYY-MM-DD); ESPN takes it as
    dates=YYYYMMDD."""
    entry = LEAGUES[league]
    url = f"{BASE}/{entry['path']}/scoreboard?dates=" \
          f"{day_iso.replace('-', '')}&limit=300"
    if entry["groups"]:
        url += f"&groups={entry['groups']}"
    return url


def teams_url(league):
    return f"{BASE}/{LEAGUES[league]['path']}/teams?limit=400"


def team_stats_url(league, espn_team_id):
    return f"{BASE}/{LEAGUES[league]['path']}/teams/" \
           f"{espn_team_id}/statistics"


def summary_url(league, event_id):
    """One game's summary: header (status + scores), team
    totals and the full box score. This is the live ingest's
    payload and the player-log crawl's payload (cutover
    layer, Dec 25, 2026)."""
    return f"{BASE}/{LEAGUES[league]['path']}/summary" \
           f"?event={event_id}"


def schedule_url(league, espn_team_id):
    """One team's season schedule: every event with its
    result. The pipe reads finals off it for team form
    (results) and for the player-log crawl (which finals to
    open summaries for)."""
    return f"{BASE}/{LEAGUES[league]['path']}/teams/" \
           f"{espn_team_id}/schedule"


def _parse_ts(text):
    """ESPN event date ("2026-12-25T18:00Z") -> epoch, or
    None. An unparseable date is a missing stamp, never a
    guessed one."""
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(
            str(text).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except (TypeError, ValueError):
        return None


def _score(value):
    """A competitor's score as an int, or None when the feed
    has not printed one (a pre-game's empty string is not a
    zero)."""
    if value is None or value == "":
        return None
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return None


def parse_scoreboard(payload, league):
    """Scoreboard payload -> pipe score rows, one per event:

        {vendor_game_id, home_name, away_name, home_abbr,
         away_abbr, home_score, away_score, status, detail,
         start_ts}

    An event missing either team's name is skipped (it
    cannot be matched or honestly shown); an event whose
    status state is not one of pre/in/post is skipped for
    the same reason. Scores stay None until the feed prints
    them. Returns [] for a payload with no usable events —
    the caller logs the zero; this function never invents.
    """
    rows = []
    if not isinstance(payload, dict):
        return rows
    for ev in payload.get("events") or []:
        if not isinstance(ev, dict):
            continue
        comps = ev.get("competitions") or []
        if not comps or not isinstance(comps[0], dict):
            continue
        sides = {}
        for c in comps[0].get("competitors") or []:
            if not isinstance(c, dict):
                continue
            team = c.get("team") or {}
            name = team.get("displayName") or team.get("name")
            if not name:
                continue
            sides[c.get("homeAway")] = {
                "name": name,
                "abbr": team.get("abbreviation") or "",
                "score": _score(c.get("score")),
            }
        if "home" not in sides or "away" not in sides:
            continue
        status = ev.get("status") or {}
        state = ((status.get("type") or {}).get("state") or "")
        mapped = _STATE_MAP.get(state)
        if mapped is None:
            continue
        detail = ((status.get("type") or {}).get("detail")
                  or (status.get("type") or {}).get("shortDetail")
                  or "")
        rows.append({
            "vendor_game_id": str(ev.get("id") or ""),
            "home_name": sides["home"]["name"],
            "away_name": sides["away"]["name"],
            "home_abbr": sides["home"]["abbr"],
            "away_abbr": sides["away"]["abbr"],
            "home_score": sides["home"]["score"],
            "away_score": sides["away"]["score"],
            "status": mapped,
            "detail": detail,
            "start_ts": _parse_ts(ev.get("date")),
        })
    return [r for r in rows if r["vendor_game_id"]]


def parse_teams(payload):
    """Teams-list payload -> [{espn_id, display_name,
    location, name, abbr}]. The location+name pair matters:
    ESPN prints "UConn Huskies" where our slate says
    "Connecticut Huskies" — location ("Connecticut") + name
    ("Huskies") rebuilds the slate's spelling."""
    out = []
    try:
        teams = payload["sports"][0]["leagues"][0]["teams"]
    except (TypeError, KeyError, IndexError):
        return out
    for entry in teams or []:
        team = (entry or {}).get("team") or {}
        if not team.get("id") or not team.get("displayName"):
            continue
        out.append({
            "espn_id": str(team["id"]),
            "display_name": team["displayName"],
            "location": team.get("location") or "",
            "name": team.get("name") or "",
            "abbr": team.get("abbreviation") or "",
        })
    return out


def parse_team_stats(payload):
    """Team-statistics payload -> {stat_name: float} across
    all categories (first occurrence wins), plus the
    payload's team display name under "__team__". Returns {}
    for a payload without the results/stats shape — the
    caller logs the zero and stores nothing."""
    out = {}
    if not isinstance(payload, dict):
        return out
    results = payload.get("results") or {}
    stats = results.get("stats") or {}
    for cat in stats.get("categories") or []:
        for s in (cat or {}).get("stats") or []:
            name = (s or {}).get("name")
            value = (s or {}).get("value")
            if name and name not in out \
                    and isinstance(value, (int, float)):
                out[name] = float(value)
    team = payload.get("team") or {}
    if team.get("displayName"):
        out["__team__"] = team["displayName"]
    return out


def bb_inputs(stats):
    """ESPN season totals -> the counting-input dict
    apisports.bb_labels_pair consumes (the same shape
    apisports._bb_stat_inputs returns), or None when any
    required input is missing. Totals, not averages: the
    labels derivation divides by games itself."""
    if not stats:
        return None
    keys = {
        "fgm": "fieldGoalsMade",
        "fga": "fieldGoalsAttempted",
        "fta": "freeThrowsAttempted",
        "tov": "turnovers",
        "oreb": "offensiveRebounds",
        "dreb": "defensiveRebounds",
        "tpm": "threePointFieldGoalsMade",
        "pts": "points",
    }
    out = {}
    for ours, theirs in keys.items():
        value = stats.get(theirs)
        if value is None:
            return None
        out[ours] = float(value)
    return out


def af_flat(stats):
    """ESPN season totals -> the flattened vocabulary
    apisports.af_team_labels reads (its _pick searches keys
    by substring, so the key names below are chosen to be
    found: total_yards, total_offensive_plays,
    third_down_conversions / third_down_attempts,
    turnovers). Returns (flat, games_played) or (None, None)
    when the season cannot be honestly rated — no games
    count, no yardage. Red Zone is deliberately absent:
    ESPN publishes only red-zone percentages (no attempts),
    and a bare percentage under that label would not mean
    what the label means on the vendor-built grids."""
    if not stats:
        return None, None
    games = stats.get("gamesPlayed") or stats.get(
        "teamGamesPlayed")
    total_yards = stats.get("totalYards")
    if not games or total_yards is None:
        return None, None
    flat = {"total_yards": float(total_yards)}
    plays = stats.get("totalOffensivePlays")
    if plays:
        flat["total_offensive_plays"] = float(plays)
    convs = stats.get("thirdDownConvs")
    atts = stats.get("thirdDownAttempts")
    if convs is not None and atts:
        flat["third_down_conversions"] = float(convs)
        flat["third_down_attempts"] = float(atts)
    giveaways = stats.get("totalGiveaways")
    if giveaways is not None:
        flat["turnovers"] = float(giveaways)
    return flat, float(games)


# ---------------------------------------------------------------------------
# Game summaries + schedules (cutover layer, Dec 25, 2026).
# The parsers below are proven against summary payloads
# captured live on Dec 25, 2026 (Spurs@Knicks NBA, Packers@
# Bears NFL — fixtures/espn_summary_*_live.json) and against
# the four captured team schedules. Shapes worth knowing:
#   * team totals live at boxscore.teams[] -> statistics[]
#     as {name, displayValue} pairs ("20-47" for made-att);
#   * player lines live at boxscore.players[] -> statistics[]
#     groups whose `keys` align positionally with each
#     athlete's `stats` array (basketball: one unnamed group;
#     football: named groups passing/rushing/receiving/...);
#   * the header carries status (period + displayClock) and
#     the competitors' current scores.
# Player lines are emitted in the SITE'S label vocabulary
# (apisports.af_player_statline / bb_player_statline keys) so
# the provider's prop machinery reads them unchanged.
# ---------------------------------------------------------------------------

_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul",
           "Aug", "Sep", "Oct", "Nov", "Dec")


def _fnum(value):
    """A printed stat value -> float, or None. ESPN prints
    counting stats as plain numbers in displayValue; anything
    else (a clock, a percentage string with a % sign) is not
    a counting number and stays None."""
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value.strip())
        except ValueError:
            return None
    return None


def _pair(value):
    """A "made-attempted" (or "made/attempted") printed pair
    -> (made, attempted) floats, or (None, None)."""
    if not isinstance(value, str):
        return None, None
    for sep in ("-", "/"):
        if sep in value:
            left, _s, right = value.partition(sep)
            made, att = _fnum(left), _fnum(right)
            if made is not None and att is not None:
                return made, att
    return None, None


def _elapsed_minutes(status, league):
    """Game-clock minutes elapsed from a summary/scoreboard
    status object (period + displayClock = time REMAINING in
    the period), using the registry's clock shape. Overtime
    periods count a full period length each — an estimate,
    used only for the football Pace label, the same spirit as
    the vendor path's own minutes estimate. None when the
    status carries no readable clock."""
    if not isinstance(status, dict):
        return None
    entry = LEAGUES.get(league) or {}
    plen = entry.get("period_minutes")
    period = status.get("period")
    clock = status.get("displayClock")
    if not plen or not isinstance(period, int) or period < 1 \
            or not isinstance(clock, str) or ":" not in clock:
        return None
    try:
        mm, ss = clock.split(":", 1)
        remaining = int(mm) + int(ss) / 60.0
    except (TypeError, ValueError):
        return None
    if remaining > plen:
        return None
    return (period - 1) * plen + (plen - remaining)


def _bb_player_line(keys, stats):
    """One basketball box-score line -> (site-label stats,
    minutes, fg-string). Labels are apisports' BB vocabulary:
    Pts / Reb / Ast / 3PT."""
    raw = dict(zip(keys or [], stats or []))
    out = {}
    for key, label in (("points", "Pts"), ("rebounds", "Reb"),
                       ("assists", "Ast")):
        value = _fnum(raw.get(key))
        if value is not None:
            out[label] = value
    made, _att = _pair(raw.get(
        "threePointFieldGoalsMade-threePointFieldGoalsAttempted"))
    if made is not None:
        out["3PT"] = made
    minutes = _fnum(raw.get("minutes"))
    fg = raw.get("fieldGoalsMade-fieldGoalsAttempted")
    return out, minutes, (fg if isinstance(fg, str) else None)


_AF_GROUP_LABELS = {
    "passing": (("passingYards", "Pass Yds"),
                ("passingTouchdowns", "Pass TD")),
    "rushing": (("rushingAttempts", "Carries"),
                ("rushingYards", "Rush Yds"),
                ("rushingTouchdowns", "Rush TD")),
    "receiving": (("receptions", "Rec"),
                  ("receivingYards", "Rec Yds"),
                  ("receivingTouchdowns", "Rec TD"),
                  ("receivingTargets", "Targets")),
}


def _af_player_line(group_name, keys, stats, out):
    """Merge one football box-score group (passing / rushing
    / receiving) into the athlete's site-label stats dict
    (apisports' AF vocabulary). Other groups (defense,
    kicking, returns) carry no labels the site's player
    lines use and are ignored."""
    mapping = _AF_GROUP_LABELS.get(group_name or "")
    if mapping is None:
        return
    raw = dict(zip(keys or [], stats or []))
    if group_name == "passing":
        cmp_, att = _pair(raw.get("completions/passingAttempts"))
        if cmp_ is not None:
            out["Cmp"] = cmp_
        if att is not None:
            out["Pass Att"] = att
    for key, label in mapping:
        value = _fnum(raw.get(key))
        if value is not None:
            out[label] = value


def _hk_player_line(group_name, keys, stats):
    """One hockey box-score line -> (site-label stats, toi,
    is_goalie). Skater groups (forwards / defenses) speak
    the G / A / Pts / +/- / Shots vocabulary; the goalies
    group speaks Saves / Shots Against / Goals Against /
    SV%. Points are goals + assists — arithmetic on printed
    numbers, the same derivation bb_summary_inputs runs for
    a missing points total. A goalie who never entered
    (no time on ice, no shots faced) returns empty stats
    and is dropped by the caller, like any line with no
    numbers. TOI rides along as the printed clock string;
    it is a display value, never a counting stat."""
    raw = dict(zip(keys or [], stats or []))
    toi = raw.get("timeOnIce")
    if not isinstance(toi, str) or not toi:
        toi = None
    if group_name == "goalies":
        saves = _fnum(raw.get("saves"))
        against = _fnum(raw.get("shotsAgainst"))
        ga = _fnum(raw.get("goalsAgainst"))
        if toi in (None, "0:00") and not against:
            return {}, toi, True
        out = {}
        if saves is not None:
            out["Saves"] = saves
        if against is not None:
            out["Shots Against"] = against
        if ga is not None:
            out["Goals Against"] = ga
        pct = raw.get("savePct")
        if isinstance(pct, str) and pct:
            out["SV%"] = pct
        return out, toi, True
    out = {}
    goals = _fnum(raw.get("goals"))
    assists = _fnum(raw.get("assists"))
    if goals is not None:
        out["G"] = goals
    if assists is not None:
        out["A"] = assists
    if goals is not None and assists is not None:
        out["Pts"] = goals + assists
    pm = _fnum(raw.get("plusMinus"))
    if pm is not None:
        out["+/-"] = pm
    shots = _fnum(raw.get("shotsTotal"))
    if shots is not None:
        out["Shots"] = shots
    return out, toi, False


def parse_box_players(payload, league):
    """Summary payload -> {side: [player, ...]} where each
    player is {pid, name, position, starter, stats, minutes,
    fg}: stats in the site's label vocabulary (floats),
    minutes/fg basketball-only (None for football — the
    payload prints neither there). A player whose line
    carries NO site-vocabulary stat is dropped: a name with
    no numbers is not a line. Football athletes carry no
    position in this payload (verified Dec 25, 2026) —
    position stays "" rather than being guessed from the
    group the athlete appears in."""
    out = {"away": [], "home": []}
    if not isinstance(payload, dict):
        return out
    family = (LEAGUES.get(league) or {}).get("family")
    box = payload.get("boxscore") or {}
    for block in box.get("players") or []:
        if not isinstance(block, dict):
            continue
        team = block.get("team") or {}
        side = None
        for t in box.get("teams") or []:
            if (t.get("team") or {}).get("id") == team.get("id"):
                side = t.get("homeAway")
                break
        if side not in out:
            continue
        merged = {}
        order = []
        for group in block.get("statistics") or []:
            if not isinstance(group, dict):
                continue
            for entry in group.get("athletes") or []:
                if not isinstance(entry, dict):
                    continue
                athlete = entry.get("athlete") or {}
                pid = athlete.get("id")
                name = athlete.get("displayName")
                if pid is None or not name:
                    continue
                pid = str(pid)
                if pid not in merged:
                    pos = athlete.get("position") or {}
                    merged[pid] = {
                        "pid": pid, "name": name,
                        "position": pos.get("abbreviation")
                        or "",
                        "starter": entry.get("starter"),
                        "stats": {}, "minutes": None,
                        "fg": None, "goalie": False,
                        "toi": None,
                    }
                    order.append(pid)
                player = merged[pid]
                if family == "basketball":
                    stats, minutes, fg = _bb_player_line(
                        group.get("keys"), entry.get("stats"))
                    player["stats"].update(stats)
                    if minutes is not None:
                        player["minutes"] = minutes
                    if fg is not None:
                        player["fg"] = fg
                elif family == "hockey":
                    stats, toi, goalie = _hk_player_line(
                        group.get("name"), group.get("keys"),
                        entry.get("stats"))
                    player["stats"].update(stats)
                    if toi is not None:
                        player["toi"] = toi
                    if goalie:
                        player["goalie"] = True
                else:
                    _af_player_line(group.get("name"),
                                    group.get("keys"),
                                    entry.get("stats"),
                                    player["stats"])
        for pid in order:
            player = merged[pid]
            if player["stats"]:
                out[side].append(player)
    return out


def _parse_scoring(comp, family):
    """Scoring plays from a summary header competition ->
    [{label, text, side}] in feed order (soccer only today;
    every other family returns []). The competition's
    details carry the feed's own scoringPlay flags: the
    clock it prints ("21'"), the scorer it names, and its
    penalty / own-goal flags. A detail the feed did not
    flag as a scoring play, or one naming no athlete, is
    not a goal this layer can honestly list and is skipped.
    The side resolves through the competition's own
    competitors, never by name matching."""
    if family != "soccer" or not isinstance(comp, dict):
        return []
    sides = {}
    for c in comp.get("competitors") or []:
        if isinstance(c, dict):
            tid = str((c.get("team") or {}).get("id") or "")
            if tid and c.get("homeAway") in ("away", "home"):
                sides[tid] = c["homeAway"]
    out = []
    for det in comp.get("details") or []:
        if not isinstance(det, dict) \
                or not det.get("scoringPlay"):
            continue
        parts = det.get("participants") or []
        athlete = ((parts[0] or {}).get("athlete")
                   if parts and isinstance(parts[0], dict)
                   else None) or {}
        name = athlete.get("displayName") or ""
        team = det.get("team") or {}
        if not name:
            continue
        text = name
        if team.get("displayName"):
            text += f" ({team['displayName']})"
        if det.get("penaltyKick"):
            text += " (pen)"
        if det.get("ownGoal"):
            text += " (OG)"
        out.append({
            "label": (det.get("clock") or {}).get(
                "displayValue") or "",
            "text": text,
            "side": sides.get(str(team.get("id") or "")),
        })
    return out


def parse_summary(payload, league):
    """Summary payload -> {state, detail, elapsed_minutes,
    scores, team_names, team_stats, players} or None when
    the payload has no readable header competition. state
    is the pipe vocabulary (upcoming/live/final) or None;
    team_stats are the raw {espn_name: displayValue} maps
    per side (the family helpers below turn them into label
    inputs); players is parse_box_players' output."""
    if not isinstance(payload, dict):
        return None
    header = payload.get("header") or {}
    comps = header.get("competitions") or []
    if not comps or not isinstance(comps[0], dict):
        return None
    comp = comps[0]
    status = comp.get("status") or {}
    state = _STATE_MAP.get(
        ((status.get("type") or {}).get("state") or ""))
    detail = ((status.get("type") or {}).get("detail")
              or (status.get("type") or {}).get("shortDetail")
              or "")
    scores, names = {}, {}
    for c in comp.get("competitors") or []:
        if not isinstance(c, dict):
            continue
        side = c.get("homeAway")
        if side not in ("away", "home"):
            continue
        scores[side] = _score(c.get("score"))
        names[side] = (c.get("team") or {}).get("displayName") \
            or ""
    team_stats = {}
    box = payload.get("boxscore") or {}
    for t in box.get("teams") or []:
        if not isinstance(t, dict):
            continue
        side = t.get("homeAway")
        if side not in ("away", "home"):
            continue
        stats = {}
        for s in t.get("statistics") or []:
            if isinstance(s, dict) and s.get("name"):
                stats[s["name"]] = s.get("displayValue")
        team_stats[side] = stats
        if side not in names or not names[side]:
            names[side] = (t.get("team") or {}).get(
                "displayName") or ""
    return {
        "state": state, "detail": detail,
        "elapsed_minutes": _elapsed_minutes(status, league),
        "scores": scores, "team_names": names,
        "team_stats": team_stats,
        "players": parse_box_players(payload, league),
        "scoring": _parse_scoring(
            comp, (LEAGUES.get(league) or {}).get("family")),
    }


def af_summary_flat(stats):
    """One side's summary team totals ({espn_name:
    displayValue}) -> the flat vocabulary af_team_labels
    reads in game mode (games=None): total_yards,
    total_offensive_plays, third_down_conversions /
    third_down_attempts, turnovers. None when the side has
    no yardage line at all. Red Zone stays absent, exactly
    as in af_flat: the summary's redZoneAttempts pair does
    not say which number is scores and which is attempts,
    and the label will not be guessed at."""
    if not stats:
        return None
    total = _fnum(stats.get("totalYards"))
    if total is None:
        return None
    flat = {"total_yards": total}
    plays = _fnum(stats.get("totalOffensivePlays"))
    if plays is not None:
        flat["total_offensive_plays"] = plays
    convs, atts = _pair(stats.get("thirdDownEff"))
    if convs is not None and atts:
        flat["third_down_conversions"] = convs
        flat["third_down_attempts"] = atts
    turnovers = _fnum(stats.get("turnovers"))
    if turnovers is not None:
        flat["turnovers"] = turnovers
    return flat


def bb_summary_inputs(stats, points):
    """One side's summary team totals + the side's score ->
    the counting-input dict bb_labels_pair consumes, or
    None when a required input is missing. Points come from
    the header score (the payload's own total); when the
    header has none, they are summed from the shooting
    splits — arithmetic on printed numbers, not invention."""
    if not stats:
        return None
    fgm, fga = _pair(stats.get(
        "fieldGoalsMade-fieldGoalsAttempted"))
    ftm, fta = _pair(stats.get(
        "freeThrowsMade-freeThrowsAttempted"))
    tpm, _tpa = _pair(stats.get(
        "threePointFieldGoalsMade-threePointFieldGoalsAttempted"))
    tov = _fnum(stats.get("totalTurnovers"))
    if tov is None:
        tov = _fnum(stats.get("turnovers"))
    oreb = _fnum(stats.get("offensiveRebounds"))
    dreb = _fnum(stats.get("defensiveRebounds"))
    if None in (fgm, fga, fta, tov, oreb, dreb, tpm):
        return None
    if points is None:
        if ftm is None:
            return None
        points = 2.0 * (fgm - tpm) + 3.0 * tpm + ftm
    return {"fgm": fgm, "fga": fga, "fta": fta, "tov": tov,
            "oreb": oreb, "dreb": dreb, "tpm": tpm,
            "pts": float(points)}


def hk_summary_labels(stats):
    """One side's NHL summary team totals ({espn_name:
    displayValue}) -> the site's hockey label vocabulary
    {label: display string}, or None when the side carries
    no shots line — the counting stat the whole grid hangs
    on. Labels the feed did not print for this side are
    absent, never zero-filled: the pipe keeps only labels
    both sides carry, so a missing line narrows the grid
    instead of inventing a number. Power Play prints as
    goals/opportunities ("2/4"), the way the feed counts
    it; Faceoff % takes its percent sign."""
    if not stats:
        return None
    if _fnum(stats.get("shotsTotal")) is None:
        return None
    out = {"Shots": str(stats["shotsTotal"]).strip()}
    for key, label in (("hits", "Hits"),
                       ("blockedShots", "Blocked Shots"),
                       ("takeaways", "Takeaways"),
                       ("giveaways", "Giveaways"),
                       ("penaltyMinutes", "Penalty Minutes")):
        value = stats.get(key)
        if value is not None and str(value).strip() != "":
            out[label] = str(value).strip()
    faceoff = stats.get("faceoffPercent")
    if faceoff is not None and str(faceoff).strip() != "":
        out["Faceoff %"] = str(faceoff).strip() + "%"
    pp_g = stats.get("powerPlayGoals")
    pp_o = stats.get("powerPlayOpportunities")
    if pp_g is not None and pp_o is not None:
        out["Power Play"] = f"{str(pp_g).strip()}/" \
                            f"{str(pp_o).strip()}"
    return out


def sc_summary_labels(stats):
    """One side's soccer summary team totals -> the site's
    soccer label vocabulary {label: display string}, or
    None when the side carries neither possession nor a
    shots line (a pre-game summary has no totals at all,
    and an empty grid is the honest answer there). Same
    absence rule as the hockey builder: unprinted labels
    are absent, never zero-filled."""
    if not stats:
        return None
    if _fnum(stats.get("possessionPct")) is None \
            and _fnum(stats.get("totalShots")) is None:
        return None
    out = {}
    poss = stats.get("possessionPct")
    if poss is not None and str(poss).strip() != "":
        out["Possession"] = str(poss).strip() + "%"
    for key, label in (("totalShots", "Shots"),
                       ("shotsOnTarget", "Shots on Target"),
                       ("wonCorners", "Corners"),
                       ("foulsCommitted", "Fouls"),
                       ("yellowCards", "Yellow Cards"),
                       ("redCards", "Red Cards"),
                       ("offsides", "Offsides"),
                       ("saves", "Saves")):
        value = stats.get(key)
        if value is not None and str(value).strip() != "":
            out[label] = str(value).strip()
    return out


def parse_schedule(payload, team_id):
    """Schedule payload for ONE team -> {team_name,
    team_abbr, results, finals}: results are (points_for,
    points_against) per finished game, NEWEST FIRST (the
    shape provider.team_windows consumes); finals are the
    same games with their identity — {event_id, date,
    date_label, pf, pa, opp_name, opp_abbr, home} — the
    player-log crawl opens summaries for these. A game
    whose scores are not printed yet is not a result and
    appears in neither list."""
    out = {"team_name": "", "team_abbr": "", "results": [],
           "finals": []}
    if not isinstance(payload, dict):
        return out
    team = payload.get("team") or {}
    out["team_name"] = team.get("displayName") or ""
    out["team_abbr"] = team.get("abbreviation") or ""
    wanted = str(team_id)
    events = [e for e in (payload.get("events") or [])
              if isinstance(e, dict)]
    for ev in reversed(events):
        comps = ev.get("competitions") or []
        if not comps or not isinstance(comps[0], dict):
            continue
        comp = comps[0]
        state = ((comp.get("status") or {}).get("type")
                 or {}).get("state")
        if state != "post":
            continue
        ours = theirs = None
        for c in comp.get("competitors") or []:
            if not isinstance(c, dict):
                continue
            score = c.get("score")
            if isinstance(score, dict):
                score = score.get("value")
                if score is None:
                    score = c["score"].get("displayValue")
            value = _score(score)
            if str((c.get("team") or {}).get("id")) == wanted:
                ours = (c, value)
            else:
                theirs = (c, value)
        if ours is None or theirs is None \
                or ours[1] is None or theirs[1] is None:
            continue
        pf, pa = ours[1], theirs[1]
        out["results"].append((pf, pa))
        ts = _parse_ts(ev.get("date"))
        label = ""
        if ts is not None:
            dt = datetime.fromtimestamp(ts, tz=timezone.utc)
            label = f"{_MONTHS[dt.month - 1]} {dt.day}"
        opp = theirs[0].get("team") or {}
        out["finals"].append({
            "event_id": str(ev.get("id") or ""),
            "date": ev.get("date") or "",
            "date_label": label, "pf": pf, "pa": pa,
            "opp_name": opp.get("displayName") or "",
            "opp_abbr": opp.get("abbreviation") or "",
            "home": ours[0].get("homeAway") == "home",
        })
    out["finals"] = [f for f in out["finals"] if f["event_id"]]
    return out
