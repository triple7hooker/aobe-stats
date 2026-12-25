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

# league -> (sport family, scoreboard path, groups param).
# groups: NCAAF 80 = FBS (the bowls live there); NCAAB 50 =
# NCAA Division I. Without them the college scoreboards
# answer a partial "featured" slate — a quiet incompleteness
# this table exists to prevent.
LEAGUES = {
    "NFL": ("football", "football/nfl", None),
    "NCAAF": ("football", "football/college-football", "80"),
    "NBA": ("basketball", "basketball/nba", None),
    "NCAAB": ("basketball", "basketball/mens-college-basketball",
              "50"),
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


def fetch_json(url, timeout=8):
    """(payload, None) on success, (None, reason) on any
    failure. Reasons are short ledger vocabulary: the HTTP
    status when there is one, the exception class otherwise,
    "bad-json" for an undecodable body. Never raises."""
    opener = _opener or _urlopen
    try:
        body = opener(url, timeout)
    except Exception as exc:
        code = getattr(exc, "code", None)
        if code:
            return None, f"http-{code}"
        return None, f"fetch-{exc.__class__.__name__}"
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
    _sport, path, groups = LEAGUES[league]
    url = f"{BASE}/{path}/scoreboard?dates=" \
          f"{day_iso.replace('-', '')}&limit=300"
    if groups:
        url += f"&groups={groups}"
    return url


def teams_url(league):
    _sport, path, _groups = LEAGUES[league]
    return f"{BASE}/{path}/teams?limit=400"


def team_stats_url(league, espn_team_id):
    _sport, path, _groups = LEAGUES[league]
    return f"{BASE}/{path}/teams/{espn_team_id}/statistics"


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
