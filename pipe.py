"""AOBE Live Sports pipe — orchestration.

Dec 25, 2026 — the layer that moves AOBE Stats onto its own
supply (design spec Parts 3.2–3.5, built in the order Randy
set: reliability first). Three jobs, one background thread,
zero presence on any request path:

1. SCORES/SLATE INGEST. On a short cadence the pipe pulls
   the day's slate + live scores for NFL, NCAAF, NBA and
   NCAAB from the ESPN public feed (espn_feed.py) into the
   durable pipe store (pipe_store.py). Every attempt —
   landed, empty, or failed — writes a row in the attempt
   ledger with its outcome and, for a zero, its reason.
   There are no silent zeros.

2. SCORES SERVING (provider.py calls in). The vendor slate
   build stays the identity source, but a fresher pipe row
   wins for status/scores (overlay_slate — never regressing
   a final, never touching stats or lines), and when the
   vendor build fails outright, the stored pipe slate is
   served as the board (fallback_slate) instead of an
   empty one. Pipe fallback games carry NO vendor meta, so
   every vendor-bound layer treats them the way it treats
   mock-fallback games — complete as they are — and their
   grids stay honestly empty until the vendor returns or
   the warmer's store rows (keyed by the vendor's ids, a
   different seat) cover the real games.

3. THE UPCOMING WARMER. For every upcoming game on the
   slate (today's + the persisted fixtures), the pipe
   resolves both teams on ESPN, pulls their season
   statistics, builds the glance grid in the site's own
   label vocabulary (apisports.af_team_labels /
   bb_labels_pair — the same builders the vendor paths
   use, so a pipe grid is indistinguishable in shape from
   a vendor grid), and lands it in the durable team-stats
   store with source "espn-pipe". Fix 1's serve path then
   renders upcoming pages from OUR store instead of
   waiting on vendor statistics calls that land empty —
   the Dec 25 bare-glance-grid wound, closed at the supply
   end. An empty or unusable pull is logged in the ledger
   with its reason and stores NOTHING: stats_store.record
   refuses empty payloads, and this module never calls it
   with one.

Player lines are deliberately NOT this layer's job: the
pregame player builds already land through the existing
provider paths (the Dec 25 health read showed upcoming
pages serving team form and player lines while only the
glance grid stood bare). This layer lands the grid.

Cadence + appetite (the ledger makes both auditable):
scores every 60s for a league with a live game, else every
300s; team lists at most once per league per day; a warmer
pass every 600s, at most 12 games, each game's grid
re-landed at most every 6 hours. The design spec's 200/day
ESPN cap was written for a dark cross-check adapter; as the
primary ingest the honest bound is the cadence table
above, and every pull is on the ledger for anyone to count.

Failure doctrine: nothing in this module raises into a
caller. Ingest and warm failures are ledger rows and (on
change) a log line; overlay/fallback failures answer
"nothing applied" / None, which is the pre-pipe behavior.
"""

import os
import threading
import time

import apisports
import espn_feed
import pipe_store
import stats_store

# league -> the provider sport that owns it
LEAGUE_SPORT = {lg: spec[0]
                for lg, spec in espn_feed.LEAGUES.items()}
SPORT_LEAGUES = {}
for _lg, _sp in LEAGUE_SPORT.items():
    SPORT_LEAGUES.setdefault(_sp, []).append(_lg)

SCORES_LIVE_S = 60.0
SCORES_IDLE_S = 300.0
OVERLAY_MAX_AGE_S = 900.0
WARM_PASS_S = 600.0
WARM_FRESH_S = 6 * 3600.0
WARM_HORIZON_S = 48 * 3600.0
WARM_MAX_PER_PASS = 12

_providers = {}
_state_lock = threading.Lock()
_state = {
    "started": False,
    "last_attempt": {},      # league -> epoch of last scores try
    "league_live": {},       # league -> bool (last ingest saw live)
    "last_print": {},        # (kind, league) -> last printed reason
    "team_index": {},        # league -> (day_iso, index dict)
    "last_warm_pass": 0.0,
    "warm_landed_total": 0,
    "warm_landed_last_pass": 0,
    "warm_due_missing": 0,
}


def register_providers(providers):
    """The app's {sport: provider} dict (app.py's
    provider.providers). The warmer reads slates/fixtures
    through these and pokes their store caches after a
    landing, exactly the way a provider's own write-through
    does. Registration is what turns the pipe's serving
    half on; without it, ingest still runs and the store
    still fills."""
    _providers.update(providers or {})


# ------------------------------------------------------------------
# Scores / slate ingest
# ------------------------------------------------------------------

def _log_line(kind, league, reason, detail=""):
    """Print a pipe zero — but only when it is news: the
    same (kind, league, reason) prints once until the
    reason changes, so an all-day outage is a line per
    change, not a flood, while the ledger keeps every
    single attempt."""
    key = (kind, league)
    with _state_lock:
        if _state["last_print"].get(key) == reason:
            return
        _state["last_print"][key] = reason
    print(f"[aobe-stats] PIPE {kind} {league}: {reason}"
          + (f" — {detail}" if detail else ""), flush=True)


def ingest_scores(league, day=None, now=None):
    """One scores pull for one league: fetch, parse, land.
    Returns {"ok", "rows", "reason"}. Every outcome writes
    a ledger row; a landed pull also lands its rows in the
    store (an empty pull lands nothing and can never
    displace an earlier pull's rows)."""
    now = time.time() if now is None else float(now)
    day = day or apisports.denver_today().isoformat()
    payload, err = espn_feed.fetch_json(
        espn_feed.scoreboard_url(league, day))
    if payload is None:
        pipe_store.log_attempt("scores", league, False, 0,
                               reason=err, at=now)
        _log_line("scores", league, err)
        return {"ok": False, "rows": 0, "reason": err}
    rows = espn_feed.parse_scoreboard(payload, league)
    if not rows:
        pipe_store.log_attempt("scores", league, True, 0,
                               reason="no-events", at=now)
        _log_line("scores", league, "no-events",
                  f"scoreboard answered empty for {day}")
        return {"ok": True, "rows": 0, "reason": "no-events"}
    for r in rows:
        r["home_norm"] = apisports.norm_team_name(r["home_name"])
        r["away_norm"] = apisports.norm_team_name(r["away_name"])
    stored = pipe_store.record_scores(league, day, rows, now)
    pipe_store.log_attempt("scores", league, stored > 0,
                           stored, at=now)
    with _state_lock:
        _state["last_attempt"][league] = now
        _state["league_live"][league] = any(
            r["status"] == "live" for r in rows)
        _state["last_print"].pop(("scores", league), None)
    return {"ok": stored > 0, "rows": stored, "reason": None}


# ------------------------------------------------------------------
# Scores serving: overlay + fallback (provider.py calls in)
# ------------------------------------------------------------------

def _overlay_one(g, row, now):
    """Apply one pipe row to one slate game dict. Returns
    True when anything changed. The rules are the whole
    contract: a final is never regressed; a pipe final or
    a pipe live-start upgrades the vendor's staler read;
    same-class rows freshen scores/detail; upcoming rows
    change nothing (there is nothing yet to freshen)."""
    if now - (row.get("updated_at") or 0) > OVERLAY_MAX_AGE_S:
        return False
    pst, gst = row.get("status"), g.get("status")
    if gst == "final" and pst != "final":
        return False
    changed = False
    if pst in ("live", "final") and gst != pst:
        g["status"] = pst
        if row.get("detail"):
            g["detail"] = row["detail"]
        changed = True
    if pst in ("live", "final"):
        for ours, theirs in (("home_score", "home_score"),
                             ("away_score", "away_score")):
            if row.get(theirs) is not None \
                    and g.get(ours) != row[theirs]:
                g[ours] = row[theirs]
                changed = True
        if changed and row.get("detail"):
            g["detail"] = row["detail"]
    if changed:
        g["pipe_scores_at"] = row.get("updated_at")
    return changed


def overlay_slate(provider, now=None):
    """Freshen one provider's freshly built slate from the
    pipe store. Matches on league + both team names
    (normalized) — a row that does not match both sides is
    never applied. Returns the number of games changed;
    0 (the pre-pipe behavior) on any surprise."""
    now = time.time() if now is None else float(now)
    try:
        day = apisports.denver_today().isoformat()
        index = {}
        for league in SPORT_LEAGUES.get(provider.sport, []):
            for row in pipe_store.load_scores(league, day):
                key = (league, row.get("away_name") and
                       apisports.norm_team_name(row["away_name"]),
                       apisports.norm_team_name(
                           row.get("home_name") or ""))
                index[key] = row
        applied = 0
        for g in provider._slate or []:
            row = index.get((
                g.get("league"),
                apisports.norm_team_name(g.get("away") or ""),
                apisports.norm_team_name(g.get("home") or "")))
            if row is not None and _overlay_one(g, row, now):
                applied += 1
        return applied
    except Exception:
        return 0


def fallback_slate(provider, now=None):
    """The pipe's stored slate for one provider's leagues,
    as (games, meta) in the provider's own shapes — or None
    when the pipe holds nothing for today. Called only
    when the vendor build failed outright. The games carry
    NO meta entries on purpose (see the module docstring):
    _enrich treats a meta-less game as already complete, so
    no vendor-bound layer can spend or fail on a pipe game,
    and its page renders the real score line over an
    honestly empty grid. An ESPN event id that collides
    with a known vendor id (fixtures/meta) is skipped —
    the vendor's identity always wins."""
    try:
        day = apisports.denver_today().isoformat()
        known = set((getattr(provider, "_fixtures", None)
                     or {}).keys())
        known |= set((getattr(provider, "_meta", None)
                      or {}).keys())
        games = []
        for league in SPORT_LEAGUES.get(provider.sport, []):
            for row in pipe_store.load_scores(league, day):
                vid = row.get("vendor_game_id") or ""
                if not str(vid).isdigit():
                    continue
                gid = int(vid)
                if gid in known:
                    continue
                status = row.get("status") or "upcoming"
                games.append({
                    "id": gid,
                    "league": league,
                    "sport": provider.sport,
                    "away": row.get("away_name") or "",
                    "away_abbr": row.get("away_abbr") or "",
                    "home": row.get("home_name") or "",
                    "home_abbr": row.get("home_abbr") or "",
                    "status": status,
                    "detail": row.get("detail") or "",
                    "away_score": (row.get("away_score")
                                   if status != "upcoming"
                                   else None),
                    "home_score": (row.get("home_score")
                                   if status != "upcoming"
                                   else None),
                    "spread_open": 0.0, "spread_now": 0.0,
                    "total_open": 0.0, "total_now": 0.0,
                    "stats": {"away": {}, "home": {}},
                    "injuries": [],
                    "start_ts": row.get("start_ts"),
                    "pipe_only": True,
                })
        if not games:
            return None
        games.sort(key=lambda g: (g.get("start_ts") is None,
                                  g.get("start_ts") or 0))
        return games, {}
    except Exception:
        return None


# ------------------------------------------------------------------
# Team resolution (slate names -> ESPN ids)
# ------------------------------------------------------------------

def _team_index(league, now=None):
    """{by_name, by_loc, by_nick} for one league, fetched
    at most once per Denver day and cached in process.
    by_name keys are normalized ESPN display names; by_loc
    keys are normalized "location name" (the UConn fix);
    by_nick maps a normalized nickname (last word) to the
    list of ESPN ids carrying it, so an ambiguous nickname
    can never silently pick one."""
    now = time.time() if now is None else float(now)
    day = apisports.denver_today().isoformat()
    with _state_lock:
        cached = _state["team_index"].get(league)
    if cached is not None and cached[0] == day:
        return cached[1]
    payload, err = espn_feed.fetch_json(espn_feed.teams_url(league))
    if payload is None:
        pipe_store.log_attempt("teams", league, False, 0,
                               reason=err, at=now)
        _log_line("teams", league, err)
        return None
    teams = espn_feed.parse_teams(payload)
    if not teams:
        pipe_store.log_attempt("teams", league, True, 0,
                               reason="no-teams", at=now)
        _log_line("teams", league, "no-teams")
        return None
    index = {"by_name": {}, "by_loc": {}, "by_nick": {}}
    for t in teams:
        index["by_name"][
            apisports.norm_team_name(t["display_name"])
        ] = t["espn_id"]
        loc_name = apisports.norm_team_name(
            f"{t['location']} {t['name']}".strip())
        if loc_name:
            index["by_loc"][loc_name] = t["espn_id"]
        nick = apisports.norm_team_name(
            t["display_name"]).split(" ")[-1]
        if nick:
            index["by_nick"].setdefault(nick, []).append(
                t["espn_id"])
    pipe_store.log_attempt("teams", league, True, len(teams),
                           at=now)
    with _state_lock:
        _state["team_index"][league] = (day, index)
    return index


def resolve_team(league, slate_name, now=None):
    """One slate team name -> its ESPN id, or None. The
    chain is conservative on purpose: exact display name,
    then location+name, then a UNIQUE nickname. Anything
    less certain answers None and the game is skipped —
    a wrong team's numbers on a page are worse than an
    honest empty grid."""
    index = _team_index(league, now)
    if index is None or not slate_name:
        return None
    norm = apisports.norm_team_name(slate_name)
    hit = index["by_name"].get(norm) or index["by_loc"].get(norm)
    if hit:
        return hit
    nick = norm.split(" ")[-1] if norm else ""
    ids = index["by_nick"].get(nick) or []
    if len(ids) == 1:
        return ids[0]
    return None


# ------------------------------------------------------------------
# The upcoming warmer
# ------------------------------------------------------------------

def _team_stats(league, espn_id, cache, now):
    """One team's parsed ESPN season stats ({} when the
    pull failed or answered unusable), cached per pass so
    two games sharing a team cost one pull. Every pull —
    hit or zero — writes its ledger row here."""
    if espn_id in cache:
        return cache[espn_id]
    payload, err = espn_feed.fetch_json(
        espn_feed.team_stats_url(league, espn_id))
    if payload is None:
        pipe_store.log_attempt("teamstats", league, False, 0,
                               reason=err, at=now)
        _log_line("teamstats", league, err)
        cache[espn_id] = {}
        return cache[espn_id]
    stats = espn_feed.parse_team_stats(payload)
    if not stats:
        pipe_store.log_attempt("teamstats", league, True, 0,
                               reason="team-stats-empty",
                               detail=f"team {espn_id}", at=now)
        _log_line("teamstats", league, "team-stats-empty",
                  f"team {espn_id}")
    else:
        pipe_store.log_attempt("teamstats", league, True, 1,
                               at=now)
    cache[espn_id] = stats
    return stats


def _grid_for(sport, league, game, cache, now):
    """The glance-grid payload for one upcoming game from
    ESPN season stats — {"away": labels, "home": labels}
    in the site's own vocabulary — or None, with the zero
    already written to the ledger by the layer that hit
    it (resolution / fetch / usability)."""
    ids = {}
    for side in ("away", "home"):
        tid = resolve_team(league, game.get(side), now)
        if tid is None:
            pipe_store.log_attempt(
                "warm", league, False, 0,
                reason="team-unmatched",
                detail=str(game.get(side)), at=now)
            _log_line("warm", league, "team-unmatched",
                      str(game.get(side)))
            return None
        ids[side] = tid
    stats = {side: _team_stats(league, ids[side], cache, now)
             for side in ("away", "home")}
    if not stats["away"] or not stats["home"]:
        return None
    if sport == "football":
        per_side, games = {}, {}
        for side in ("away", "home"):
            flat, gp = espn_feed.af_flat(stats[side])
            if flat is None:
                pipe_store.log_attempt(
                    "warm", league, False, 0,
                    reason="team-stats-unusable",
                    detail=str(game.get(side)), at=now)
                return None
            labels = apisports.af_team_labels(flat, games=int(gp))
            if not labels:
                pipe_store.log_attempt(
                    "warm", league, False, 0,
                    reason="team-stats-unusable",
                    detail=str(game.get(side)), at=now)
                return None
            per_side[side] = labels
            games[side] = gp
        common = [k for k in per_side["away"]
                  if k in per_side["home"]]
        if not common:
            return None
        return {side: {k: per_side[side][k] for k in common}
                for side in ("away", "home")}
    # basketball
    inputs, games = {}, {}
    for side in ("away", "home"):
        built = espn_feed.bb_inputs(stats[side])
        gp = stats[side].get("gamesPlayed")
        if built is None or not gp:
            pipe_store.log_attempt(
                "warm", league, False, 0,
                reason="team-stats-unusable",
                detail=str(game.get(side)), at=now)
            return None
        inputs[side] = built
        games[side] = gp
    return apisports.bb_labels_pair(
        inputs["home"], inputs["away"],
        home_games=games["home"], away_games=games["away"])


def warm_game(sport, game, now=None, cache=None):
    """Land one upcoming game's glance grid in the durable
    team-stats store from ESPN season stats. Returns True
    when a payload landed. A payload is recorded ONLY when
    both sides produced usable labels (stats_store.record
    refuses empties regardless); the store row's source is
    "espn-pipe", so a page serving it labels it honestly.
    After a landing, the owning provider's store caches are
    poked with the same row its own write-through would
    have left, so the grid is visible on the next read
    instead of after the miss-cache TTL."""
    now = time.time() if now is None else float(now)
    cache = {} if cache is None else cache
    league = game.get("league")
    if league not in espn_feed.LEAGUES:
        return False
    payload = _grid_for(sport, league, game, cache, now)
    if not payload or not payload.get("away") \
            or not payload.get("home"):
        return False
    if not stats_store.record(sport, game["id"], payload,
                              False, now, source="espn-pipe"):
        return False
    pipe_store.log_attempt("warm", league, True, 1, at=now)
    provider = _providers.get(sport)
    if provider is not None:
        try:
            provider._stats_store_cache[game["id"]] = (
                (payload, now, False), now)
            provider._stats_source_cache[game["id"]] = \
                "espn-pipe"
        except Exception:
            pass
    with _state_lock:
        _state["warm_landed_total"] += 1
    return True


def warmer_pass(now=None):
    """One warmer sweep across the registered providers:
    every upcoming game inside the horizon whose store row
    is missing or older than WARM_FRESH_S is a candidate;
    the soonest WARM_MAX_PER_PASS are warmed. Returns
    (landed, due_missing). The due count is computed over
    ALL candidates (not just the capped few) — it is the
    health block's honest answer to "how many upcoming
    grids does the pipe still owe"."""
    now = time.time() if now is None else float(now)
    cache = {}
    due = []
    for sport, provider in list(_providers.items()):
        if sport not in SPORT_LEAGUES:
            continue
        games, seen = [], set()
        for source in ("todays_games", "upcoming_games"):
            fn = getattr(provider, source, None)
            if fn is None:
                continue
            try:
                for g in fn() or []:
                    if g.get("id") not in seen:
                        seen.add(g.get("id"))
                        games.append(g)
            except Exception:
                continue
        for g in games:
            if g.get("status") != "upcoming":
                continue
            start = g.get("start_ts")
            if start is not None and not (
                    now - 3600.0 <= start
                    <= now + WARM_HORIZON_S):
                continue
            row = stats_store.load(sport, g.get("id"))
            if row is not None \
                    and now - row[1] < WARM_FRESH_S:
                continue
            due.append((start is None, start or 0.0, sport, g))
    due.sort(key=lambda item: (item[0], item[1]))
    landed = 0
    for _none, _ts, sport, g in due[:WARM_MAX_PER_PASS]:
        if warm_game(sport, g, now, cache):
            landed += 1
    with _state_lock:
        _state["last_warm_pass"] = now
        _state["warm_landed_last_pass"] = landed
        _state["warm_due_missing"] = len(due)
    if due:
        print(f"[aobe-stats] PIPE warmer: {landed} landed, "
              f"{len(due)} upcoming grids due", flush=True)
    return landed, len(due)


# ------------------------------------------------------------------
# Health
# ------------------------------------------------------------------

def health_block(now=None):
    """The pipe's section of /admin/health: per-league
    ingest freshness read from the ledger + store, and the
    warmer's last-pass account. Report-only in this layer —
    it changes no surface's state and feeds no overall;
    the pipe has to earn that, the way the surfaces did."""
    now = time.time() if now is None else float(now)
    day = apisports.denver_today().isoformat()
    scores = {}
    for league in espn_feed.LEAGUES:
        scores[league] = pipe_store.league_summary(
            league, day, now)
    with _state_lock:
        warm = {
            "last_pass_age_s": (
                max(0.0, now - _state["last_warm_pass"])
                if _state["last_warm_pass"] else None),
            "landed_total": _state["warm_landed_total"],
            "landed_last_pass": _state["warm_landed_last_pass"],
            "due_missing": _state["warm_due_missing"],
        }
    return {"scores": scores, "warmer": warm,
            "attempts_24h": sum(
                s["attempts_24h"] for s in scores.values())}


# ------------------------------------------------------------------
# The thread
# ------------------------------------------------------------------

def _cycle(now):
    for league in espn_feed.LEAGUES:
        with _state_lock:
            last = _state["last_attempt"].get(league, 0.0)
            live = _state["league_live"].get(league, False)
        interval = SCORES_LIVE_S if live else SCORES_IDLE_S
        if now - last >= interval:
            with _state_lock:
                _state["last_attempt"][league] = now
            try:
                ingest_scores(league, now=now)
            except Exception:
                pass
    with _state_lock:
        last_pass = _state["last_warm_pass"]
    if now - last_pass >= WARM_PASS_S:
        try:
            warmer_pass(now)
        except Exception:
            pass


def _loop():
    # First scores pull lands immediately; the first warm
    # pass waits one cycle so the slate has had its chance
    # to build (the warmer reads through the providers).
    with _state_lock:
        _state["last_warm_pass"] = time.time() - WARM_PASS_S \
            + 60.0
    while True:
        try:
            _cycle(time.time())
        except Exception:
            pass
        time.sleep(20.0)


def start():
    """Start the pipe thread — once, and only in the real
    serving configuration, under the same gates as the
    keeper (AOBE_WARM_LIVE set by app.py, no mock mode)
    plus the pipe's own kill switch. Tests and tooling
    import the module and call its functions directly;
    the thread is never theirs to start."""
    if os.environ.get("PIPE_DISABLE"):
        return False
    if os.environ.get("AOBE_WARM_LIVE") != "1":
        return False
    if os.environ.get("AOBE_ALLOW_MOCK"):
        return False
    with _state_lock:
        if _state["started"]:
            return True
        _state["started"] = True
    thread = threading.Thread(target=_loop, daemon=True,
                              name="aobe-pipe")
    thread.start()
    print("[aobe-stats] PIPE started: ESPN ingest + upcoming "
          "warmer (ledger in pipe_attempts)", flush=True)
    return True
