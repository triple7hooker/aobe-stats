"""AOBE Live Sports pipe — orchestration.

Dec 25, 2026 — the layer that moves AOBE Stats onto its own
supply (design spec Parts 3.2–3.5, built in the order Randy
set: reliability first). Three jobs, one background thread,
zero presence on any request path:

1. SCORES/SLATE INGEST. On a short cadence the pipe pulls
   the day's slate + live scores for NFL, NCAAF, NBA and
   NCAAB from the ESPN public feed (espn_feed.py) — and,
   since Dec 29, 2026, the NHL from the NHL's own public
   feed (nhl_feed.py), scores only — into the durable
   pipe store (pipe_store.py). Every attempt —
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

THE CUTOVER LAYER (Dec 25, 2026, Randy's order: the paid
suppliers are out; the pipe runs everything). Two more
jobs join the three above, and the vendor transports are
config-guarded off in apisports.py / statpad.py:

4. LIVE GAME-STATS INGEST. While a game is live (and once
   when it flips final), the pipe pulls the game's ESPN
   summary on the live cadence, builds the glance grid
   from the summary's team totals in the same label
   vocabulary, lands it in the team-stats store with
   source "espn-pipe-live", builds the Live Player Stats
   rows from the box score, and pokes both onto the slate
   dict + provider caches. A live game's grid refreshes
   from OUR ingest only — no vendor statistics call is
   left in the serving path to wait on.

5. TEAM FORM + PLAYER LOGS. The props build's history and
   the pregame shell's team form/player leaders read the
   pipe's own crawl: one team's ESPN schedule (results
   for the windows) plus the summaries of its last ten
   finals (per-player log entries in the site's label
   vocabulary, the same slot shape the Statpad fallback
   used). The pipe also keeps the Edge board's
   scoring-window cache filled from these results, so the
   board never needs a vendor form crawl either.

   CUTOVER V2 (Dec 25, 2026) — the crawl's seat moved.
   In v1 the crawl above ran ON THE REQUEST PATH: a cold
   page asked team_bundles_for_game(), which crawled both
   teams (a schedule + up to ten summaries each) before
   answering, and under Christmas traffic those crawls
   saturated the single instance and game pages timed out
   (12:09–12:24; rolled back on the env switch). In v2
   the crawl runs ONLY on this thread, in bundle_pass:
   every team with a game inside the horizon gets its
   bundle built/refreshed in the background and landed in
   the durable bundle store (pipe_store.pipe_bundles).
   The serving door (team_bundle / team_bundles_for_game)
   reads the store and NOTHING else — it never resolves a
   team, never fetches, never waits. A team whose bundle
   is not in the store yet answers None and the page
   serves what it has (stored grid, the other side's
   form), however thin, inside the 2-second standard.

Cadence + appetite (the ledger makes both auditable):
scores every 60s for a league with a live game, else every
300s; team lists at most once per league per day; a warmer
pass every 600s, at most 12 games, each game's grid
re-landed at most every 6 hours; a bundle pass every 300s,
at most 12 teams, each team's bundle re-built at most
every 30 minutes (v1's on-demand cache TTL, kept as the
freshness contract — now paid by the background thread
instead of by a visitor's page load). The design spec's
200/day ESPN cap was written for a dark cross-check
adapter; as the primary ingest the honest bound is the
cadence table above, and every pull is on the ledger for
anyone to count.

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
import nhl_feed
import ahl_feed
import pipe_store
import stats_store

# The scores registry: every league the pipe INGESTS
# scores for — the ESPN leagues plus the NHL, which runs
# on its own feed (nhl_feed.py, Dec 29, 2026), plus the
# AHL on HockeyTech's feed (ahl_feed.py, Dec 30, 2026).
# The grid / bundle layers below keep keying on
# espn_feed.LEAGUES plus a family check: their builders
# speak football and basketball, and those checks are the
# fence that keeps another family's league out of
# machinery that cannot describe it. The LIVE layer is
# wider — it lands summary grids and player lines for
# hockey and soccer too; see live_grid_for's family
# dispatch and LIVE_LEAGUES.
SCORES_LEAGUES = {**espn_feed.LEAGUES, **nhl_feed.LEAGUES,
                  **ahl_feed.LEAGUES}

# league -> the provider sport that owns it, derived from
# the registries' family fields (the registries are the
# single source; see espn_feed.LEAGUES / nhl_feed.LEAGUES).
LEAGUE_SPORT = {lg: spec["family"]
                for lg, spec in SCORES_LEAGUES.items()}

# The feed each scores league is READ from: NHL and AHL
# keep their own adapters (their scores live there, in
# their own vocabularies); every other league in the
# registry is an ESPN league. The live layer reads game
# SUMMARIES per league too — not always from the scores
# feed; see _summary_for.
_SCORES_FEED = {"NHL": nhl_feed, "AHL": ahl_feed}
SPORT_LEAGUES = {}
for _lg, _sp in LEAGUE_SPORT.items():
    SPORT_LEAGUES.setdefault(_sp, []).append(_lg)

SCORES_LIVE_S = 60.0
SCORES_IDLE_S = 300.0
# Finals reconciliation window (Dec 26, 2026): a final's ONE
# landing used to be consumed at the first moment the
# scoreboard said "final" — fetched from a summary whose
# totals ESPN had not finished reconciling, poked onto a
# slate dict still labeled "live" (so the landing clocks
# stamped the live class, never finals), and then discarded
# by the status-change rebuild in favor of the store row.
# Nothing ever landed again (live_done), so the finals
# surface served the flip-moment snapshot all day and read
# degraded forever beside a finals landing clock that had
# never ticked. A final now re-lands on the recheck cadence
# inside this window after its first final landing — each
# re-landing lands on the final-status slate dict, stamps
# the finals clocks, and lets ESPN's reconciled totals
# replace the flip-moment ones — then it is done for good:
# a final's numbers cannot change after that, and no call
# is spent re-buying them.
FINAL_RECHECK_S = 1800.0
FINAL_RECHECK_EVERY_S = 300.0
# Settled (Dec 28, 2026): a final is settled when its window
# has closed AND its landings demonstrably flowed through the
# window — the last landing no more than one recheck cadence
# short of the window's end. A final whose landings stalled
# early (feed died mid-window) never settles: its stored row
# may still be the flip-moment snapshot, and it stays under
# the store stamp where the safeguard can see it.
SETTLED_MIN_FLOW_S = FINAL_RECHECK_S - FINAL_RECHECK_EVERY_S
# Hardening (Dec 26, 2026, after the e2aae8f rollback): the
# re-landings above are the only NEW recurring work the
# finals fix adds, so they carry a hard per-pass budget.
# A flip storm (a whole slate ending inside one pass) can
# make dozens of finals due at the same recheck tick; the
# pass lands the FINAL_MAX_PER_PASS whose windows close
# soonest and defers the rest to the next pass — the work
# per pass is bounded no matter how the slate flips, and
# no final's window is extended by deferral (the window is
# still measured from its first landing). First-ever
# landings are NOT budgeted: a final must land promptly,
# exactly as it did before the fix, and those are bounded
# by how many games can flip inside one pass.
FINAL_MAX_PER_PASS = 6
# live_done / final_since keep one small entry per final
# for the life of the process. Entries older than this
# belong to games whose rows have long rolled off the
# today/yesterday slates live_pass reads, so pruning them
# can never resurrect a landing; it just keeps the two
# dicts the size of two days of finals, not the season's.
FINAL_STATE_KEEP_S = 48 * 3600.0
OVERLAY_MAX_AGE_S = 900.0
WARM_PASS_S = 600.0
WARM_FRESH_S = 6 * 3600.0
WARM_HORIZON_S = 48 * 3600.0
WARM_MAX_PER_PASS = 12
LOGS_TTL_S = 1800.0
LOGS_MAX_GAMES = 10
SCORING_FRESH_S = 1800.0
# Cutover v2: the bundle pass (background-only crawl).
BUNDLE_PASS_S = 300.0
BUNDLE_FRESH_S = LOGS_TTL_S
BUNDLE_MAX_PER_PASS = 12
BUNDLE_HORIZON_S = WARM_HORIZON_S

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
    # cutover layer
    "last_live_pass": 0.0,
    "live_landed_total": 0,
    "live_landed_last_pass": 0,
    "live_done": {},         # event id (str) -> epoch final landed
    "final_since": {},       # event id (str) -> epoch of the FIRST
    #                          final landing (the reconciliation
    #                          window is measured from here, so
    #                          re-landings cannot extend it)
    "scoring_poked": {},     # game id -> epoch of last window poke
    # cutover v2: bundle pass account
    "last_bundle_pass": 0.0,
    "bundle_crawled_total": 0,
    "bundle_crawled_last_pass": 0,
    "bundle_due_missing": 0,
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
    # The league's own adapter serves the pull: ESPN
    # leagues from espn_feed, the NHL from nhl_feed (its
    # own official feed), the AHL from ahl_feed
    # (HockeyTech). All three adapters share the transport
    # and the row shape, so everything below this dispatch
    # is league-blind.
    feed = _SCORES_FEED.get(league, espn_feed)
    payload, err = feed.fetch_json(
        feed.scoreboard_url(league, day))
    if payload is None:
        pipe_store.log_attempt("scores", league, False, 0,
                               reason=err, at=now)
        _log_line("scores", league, err)
        return {"ok": False, "rows": 0, "reason": err}
    if feed is nhl_feed:
        rows = feed.parse_scoreboard(
            payload, league, nhl_feed.team_names(day, now))
    elif feed is ahl_feed:
        rows = feed.parse_scoreboard(payload, league, day)
    else:
        rows = feed.parse_scoreboard(payload, league)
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
    # Season-rate grids exist only where a builder speaks
    # the family's vocabulary (football / basketball).
    # Hockey and soccer joined the ESPN registry Dec 30,
    # 2026 for the LIVE layer's summaries; their upcoming
    # games carry no pre-built grid — the summary lands
    # theirs at tip-off / kickoff — and the warmer must
    # not spend pulls (or ledger noise) pretending
    # otherwise.
    if LEAGUE_SPORT.get(league) not in ("football",
                                        "basketball"):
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
            # The due count is the health block's answer to
            # "how many upcoming grids does the pipe still
            # owe" — it may only count grids the warmer can
            # actually build (football / basketball season
            # rates). Hockey and soccer grids land from the
            # live layer at tip-off / kickoff; counting them
            # here would owe the pipe work it never promised.
            if LEAGUE_SPORT.get(g.get("league")) not in (
                    "football", "basketball"):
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
    try:
        scoring_pass(now)
    except Exception:
        pass
    return landed, len(due)


# ------------------------------------------------------------------
# Live game-stats ingest (cutover layer)
# ------------------------------------------------------------------

def _summary(league, event_id, cache=None):
    """One summary fetch -> (parsed summary, reason). The
    fetch itself is NOT ledgered here: each caller ledgers
    its own outcome under its own kind (live / playerlogs)
    with the landing context only it knows. `cache`, when
    given, is a pass-scoped dict (league, event_id) ->
    (summary, reason): the two teams of one game, and the
    opponents across a bundle pass, share recent finals, so
    one pass should pay for each summary once."""
    if cache is not None:
        hit = cache.get((league, str(event_id)))
        if hit is not None:
            return hit
    payload, err = espn_feed.fetch_json(
        espn_feed.summary_url(league, event_id))
    if payload is None:
        out = (None, err)
    else:
        parsed = espn_feed.parse_summary(payload, league)
        out = (parsed, None) if parsed is not None \
            else (None, "summary-unreadable")
    if cache is not None:
        cache[(league, str(event_id))] = out
    return out


def live_grid_for(league, summary):
    """The glance-grid payload for one live/final game from
    its summary's team totals — {"away": labels, "home":
    labels} in the site's vocabulary, built by the same
    label builders the vendor paths use — or None when
    either side's totals cannot produce labels. Only
    labels derivable for BOTH sides are kept (the page
    indexes both sides by the same keys)."""
    sport = LEAGUE_SPORT.get(league)
    stats = summary.get("team_stats") or {}
    if sport == "football":
        per_side = {}
        for side in ("away", "home"):
            flat = espn_feed.af_summary_flat(stats.get(side))
            if flat is None:
                return None
            labels = apisports.af_team_labels(
                flat,
                minutes_elapsed=summary.get("elapsed_minutes"))
            if not labels:
                return None
            per_side[side] = labels
        common = [k for k in per_side["away"]
                  if k in per_side["home"]]
        if not common:
            return None
        return {side: {k: per_side[side][k] for k in common}
                for side in ("away", "home")}
    if sport == "basketball":
        inputs = {}
        for side in ("away", "home"):
            built = espn_feed.bb_summary_inputs(
                stats.get(side),
                (summary.get("scores") or {}).get(side))
            if built is None:
                return None
            inputs[side] = built
        return apisports.bb_labels_pair(
            inputs["home"], inputs["away"], 1, 1)
    if sport == "hockey":
        # Dec 30, 2026: the deep-stats landing. Each hockey
        # league's summary speaks its own feed's totals, so
        # the label builder is the league's adapter's; the
        # common-labels rule below is the football rule —
        # only labels derivable for BOTH sides are kept.
        build = ahl_feed.hk_summary_labels if league == "AHL" \
            else espn_feed.hk_summary_labels
        per_side = {}
        for side in ("away", "home"):
            labels = build(stats.get(side))
            if not labels:
                return None
            per_side[side] = labels
        common = [k for k in per_side["away"]
                  if k in per_side["home"]]
        if not common:
            return None
        return {side: {k: per_side[side][k] for k in common}
                for side in ("away", "home")}
    if sport == "soccer":
        # Dec 30, 2026: possession / shots / corners and
        # the rest of the summary's totals, same rule.
        per_side = {}
        for side in ("away", "home"):
            labels = espn_feed.sc_summary_labels(
                stats.get(side))
            if not labels:
                return None
            per_side[side] = labels
        common = [k for k in per_side["away"]
                  if k in per_side["home"]]
        if not common:
            return None
        return {side: {k: per_side[side][k] for k in common}
                for side in ("away", "home")}
    return None


def _af_live_row(player):
    """One Live Player Stats row from a parsed ESPN football
    box line — the same display shape provider._af_live_row
    builds from a vendor line (yardage values, volume/TD
    sub-lines, sort keys). Position stays "" — the summary
    payload carries no position for football athletes
    (verified Dec 25, 2026); the vendor filled it from its
    own entry shape, and the pipe does not guess one."""
    s = player["stats"]
    pass_att = s.get("Pass Att") or 0
    carries = s.get("Carries") or 0
    targets = s.get("Targets") or 0
    rec = s.get("Rec") or 0
    if not (pass_att or carries or targets or rec
            or s.get("Pass Yds") or s.get("Rush Yds")
            or s.get("Rec Yds")):
        return None

    def td_bit(v):
        return f"{v:g} TD" if v else ""

    pass_bits = []
    if pass_att or "Cmp" in s:
        pass_bits.append(f"{(s.get('Cmp') or 0):g}/{pass_att:g}")
    pass_bits.append(td_bit(s.get("Pass TD")))
    rush_bits = [f"{carries:g} car" if carries else "",
                 td_bit(s.get("Rush TD"))]
    rec_bits = [f"{rec:g} rec" if rec else "",
                f"{targets:g} tgt" if targets else "",
                td_bit(s.get("Rec TD"))]
    return {
        "name": player["name"],
        "position": player.get("position") or "",
        "pass": f"{s['Pass Yds']:g}" if "Pass Yds" in s else None,
        "pass_sub": " · ".join(b for b in pass_bits if b),
        "rush": f"{s['Rush Yds']:g}" if "Rush Yds" in s else None,
        "rush_sub": " · ".join(b for b in rush_bits if b),
        "rec": f"{s['Rec Yds']:g}" if "Rec Yds" in s else None,
        "rec_sub": " · ".join(b for b in rec_bits if b),
        "_pass_att": pass_att,
        "_pass_yds": s.get("Pass Yds") or 0,
        "_rush_yds": s.get("Rush Yds") or 0,
        "_rec_yds": s.get("Rec Yds") or 0,
    }


def _bb_live_row(player):
    """One Live Player Stats row from a parsed ESPN
    basketball box line — provider._bb_live_row's shape:
    Pts/Reb/Ast values, minutes + FG + threes as the points
    sub-line (FG printed only on a real shooting line, the
    Dec 22 honesty rule), "Starter" as the position for
    starters."""
    s = player["stats"]
    if not (s.get("Pts") or s.get("Reb") or s.get("Ast")):
        return None
    bits = []
    if player.get("minutes"):
        bits.append(f"{player['minutes']:.0f} min")
    fg = player.get("fg")
    if isinstance(fg, str) and "-" in fg:
        made, _sep, att = fg.partition("-")
        try:
            made_f, att_f = float(made), float(att)
        except ValueError:
            made_f = att_f = None
        if att_f:
            bits.append(f"FG {made_f:g}/{att_f:g}")
    if s.get("3PT"):
        bits.append(f"3PT {s['3PT']:g}")
    return {
        "name": player["name"],
        "position": "Starter" if player.get("starter") else "",
        "pts": f"{s['Pts']:g}" if "Pts" in s else None,
        "pts_sub": " · ".join(bits),
        "reb": f"{s['Reb']:g}" if "Reb" in s else None,
        "reb_sub": "",
        "ast": f"{s['Ast']:g}" if "Ast" in s else None,
        "ast_sub": "",
        "_pts": s.get("Pts") or 0,
    }


def _hk_live_row(player):
    """One Live Player Stats row from a parsed hockey box
    line (Dec 30, 2026) — the shape the game page's hockey
    branch renders. Skaters carry G / A / Pts / +/- / Shots
    as display strings (plus/minus with its sign printed)
    and the time-on-ice clock as the sub-line when the feed
    keeps one (ESPN does; the AHL feed does not, and its
    rows simply carry no sub-line). Goalies carry their own
    row kind — saves / shots against / goals against with
    the save percentage as the sub-line — and are kept
    apart from the skater rows by the caller. A player
    with no counting line at all returns None."""
    s = player["stats"]
    if player.get("goalie"):
        if not (s.get("Saves") or s.get("Shots Against")):
            return None
        bits = []
        if s.get("SV%"):
            bits.append(f"SV% {s['SV%']}")
        if player.get("toi"):
            bits.append(player["toi"])
        return {
            "name": player["name"],
            "position": player.get("position") or "G",
            "goalie": True,
            "saves": f"{s['Saves']:g}" if "Saves" in s
            else None,
            "saves_sub": " · ".join(bits),
            "sa": f"{s['Shots Against']:g}"
            if "Shots Against" in s else None,
            "ga": f"{s['Goals Against']:g}"
            if "Goals Against" in s else None,
            "_sa": s.get("Shots Against") or 0,
        }
    if not (s.get("G") or s.get("A") or s.get("Shots")):
        return None
    pm = s.get("+/-")
    return {
        "name": player["name"],
        "position": player.get("position") or "",
        "goalie": False,
        "g": f"{s['G']:g}" if "G" in s else None,
        "g_sub": f"{player['toi']} TOI"
        if player.get("toi") else "",
        "a": f"{s['A']:g}" if "A" in s else None,
        "pts": f"{s['Pts']:g}" if "Pts" in s else None,
        "pm": f"{pm:+g}" if pm is not None else None,
        "shots": f"{s['Shots']:g}" if "Shots" in s else None,
        "_pts": s.get("Pts") or 0,
        "_shots": s.get("Shots") or 0,
    }


def live_players_for(league, summary, row):
    """{side: {"team", "abbr", "rows"}} for one game from
    its summary's box score — the container provider's own
    _fetch_live_players returns, with the same row shapes
    and the same top-N cuts (football: passers first, then
    by best yardage, 10 a side; basketball: by points,
    8 a side). A side with no usable lines is absent."""
    sport = LEAGUE_SPORT.get(league)
    out = {}
    players = summary.get("players") or {}
    for side in ("away", "home"):
        if sport == "hockey":
            # Dec 30, 2026: skaters by points (then shots),
            # top 10 a side like football's cut; goalies
            # ride in their own list on the same side block
            # — the page renders them under their own
            # heading, never mixed into the skater table.
            skaters, goalies = [], []
            for p in players.get(side) or []:
                r = _hk_live_row(p)
                if r is None:
                    continue
                (goalies if r["goalie"] else skaters).append(r)
            if not skaters and not goalies:
                continue
            skaters.sort(key=lambda r: (-r["_pts"],
                                        -r["_shots"]))
            goalies.sort(key=lambda r: -r["_sa"])
            out[side] = {
                "team": row.get(f"{side}_name") or "",
                "abbr": row.get(f"{side}_abbr") or "",
                "rows": skaters[:10],
                "goalies": goalies,
            }
            continue
        built = []
        for p in players.get(side) or []:
            r = (_af_live_row(p) if sport == "football"
                 else _bb_live_row(p) if sport == "basketball"
                 else None)
            if r is not None:
                built.append(r)
        if not built:
            continue
        if sport == "football":
            built.sort(key=lambda r: (
                0 if r["_pass_att"] else 1,
                -(r["_pass_yds"] if r["_pass_att"]
                  else max(r["_rush_yds"], r["_rec_yds"]))))
            built = built[:10]
        else:
            built.sort(key=lambda r: -r["_pts"])
            built = built[:8]
        out[side] = {
            "team": row.get(f"{side}_name") or "",
            "abbr": row.get(f"{side}_abbr") or "",
            "rows": built,
        }
    return out


def _poke_live(provider, game, grid, players, is_final, now,
               scoring=None):
    """Write one live landing onto the slate dict + the
    provider's caches, mirroring _apply_stats_landing's
    assignments: fresh stamps for the game's status class,
    the store cache holding the landed row, the source
    named, the final marked landed when it is one. The
    summary's scoring plays (soccer scorers; the AHL's
    period goals) ride the same poke onto game["scoring"]
    (Dec 30, 2026) — the game page's scoring block reads
    them from the dict the way it reads live_players."""
    gid = game["id"]
    game["stats"] = grid
    game["stats_from_store"] = None
    game["stats_stale_age"] = None
    game["stats_source"] = "espn-pipe-live"
    if players:
        game["live_players"] = players
    if scoring:
        game["scoring"] = scoring
    # Dec 26, 2026: the clocks take the LANDING's class, not
    # the dict's current label. The final landing is poked
    # within the same pipe cycle that ingested the flip —
    # the slate dict it finds is routinely still labeled
    # "live" (the rebuild that relabels it is TTL/request
    # driven and always lags the ingest) — so keying the
    # stamp off the dict stamped the live class and the
    # finals clock never ticked, all day, for every final.
    status = "final" if is_final else \
        (game.get("status") or "live")
    try:
        provider._stats_ok_at[status] = now
        provider._page_stats_ok_at[status] = now
        provider._stats_store_cache[gid] = ((grid, now,
                                             is_final), now)
        provider._stats_source_cache[gid] = "espn-pipe-live"
        provider._stats_serve[gid] = None
        if is_final:
            provider._landed_final_stats.add(gid)
    except Exception:
        pass


def present_settled_game(league, row):
    """Present one settled final's stored landing on its
    slate dict (Dec 28, 2026). A settled final — window
    closed, landings flowed through it (live_pass checks
    before calling) — holds numbers that cannot change, and
    the durable store's row IS its landing. But a slate
    rebuild or a store serve can stamp the dict as
    saved-numbers cover (stats_from_store), which is the
    drought label; left alone it sits there forever, aging,
    because nothing ever lands the game again — the finals
    surface read degraded all day on Dec 28 while every
    number on it was final and correct. Presenting the row
    unmarked spends no ESPN call and stamps no landing
    clock — no landing is claimed; the dict simply carries
    the landing it already had, the way _poke_live left it.
    Returns True when the dict was (re)presented."""
    sport = LEAGUE_SPORT.get(league)
    if sport is None:
        return False
    event_id = str(row.get("vendor_game_id") or "")
    if not event_id.isdigit():
        return False
    gid = int(event_id)
    provider = _providers.get(sport)
    if provider is None:
        return False
    try:
        game = next((x for x in (provider._slate or [])
                     if x.get("id") == gid), None)
    except Exception:
        game = None
    if game is None:
        return False
    if (game.get("stats") or {}).get("away") and \
            not game.get("stats_from_store"):
        return False  # already presenting its landing
    stored = stats_store.load(sport, gid)
    if not stored:
        return False
    payload, _landed_at, is_final = stored
    if not is_final or not (payload or {}).get("away"):
        return False
    game["stats"] = payload
    game["stats_from_store"] = None
    game["stats_stale_age"] = None
    game["stats_source"] = "espn-pipe-live"
    return True


def _espn_event_for(row, day, cache):
    """The ESPN event id for one NHL slate row, or None.
    NHL scores (and therefore the pipe store's rows) are
    keyed by the NHL feed's game ids, but the deep stats
    live in ESPN's summary, keyed by ESPN's event ids —
    and the two feeds number the same game differently.
    The bridge is the day's ESPN scoreboard: parse it once
    per pass (cached on the pass's cache dict), index its
    events by the two teams' normalized names, and answer
    from the index. A game the index cannot name answers
    None — a named zero for the caller, never a guess: the
    wrong game's stats are worse than no stats."""
    key = ("nhl-espn-day", day)
    index = cache.get(key) if cache is not None else None
    if index is None:
        index = {}
        payload, _err = espn_feed.fetch_json(
            espn_feed.scoreboard_url("NHL", day))
        if payload is not None:
            for r in espn_feed.parse_scoreboard(payload,
                                                "NHL"):
                pair = (apisports.norm_team_name(
                            r.get("away_name") or ""),
                        apisports.norm_team_name(
                            r.get("home_name") or ""))
                if all(pair):
                    index[pair] = str(
                        r.get("vendor_game_id") or "")
        if cache is not None:
            cache[key] = index
    pair = (apisports.norm_team_name(row.get("away_name")
                                     or ""),
            apisports.norm_team_name(row.get("home_name")
                                     or ""))
    found = index.get(pair)
    return found if found and found.isdigit() else None


def _summary_for(league, row, day, cache=None):
    """One game's parsed summary -> (summary, reason),
    from whichever feed carries that league's deep stats:
    the AHL's from HockeyTech's gameSummary, the NHL's
    from ESPN's summary (through the event-id bridge
    above — the slate row is keyed by the NHL feed's id),
    every other league's from its own ESPN summary. The
    reason vocabulary is the ledger's: a feed's own reason,
    "summary-unreadable", or "espn-event-unmatched" when
    the NHL bridge cannot name the game."""
    if league == "AHL":
        payload, err = ahl_feed.fetch_game_summary(
            str(row.get("vendor_game_id") or ""))
        if payload is None:
            return None, err
        parsed = ahl_feed.parse_game_summary(payload)
        return (parsed, None) if parsed is not None \
            else (None, "summary-unreadable")
    if league == "NHL":
        event_id = _espn_event_for(row, day, cache)
        if event_id is None:
            return None, "espn-event-unmatched"
        return _summary(league, event_id, cache)
    return _summary(league,
                    str(row.get("vendor_game_id") or ""),
                    cache)


def land_live_game(league, row, now=None, day=None,
                   cache=None):
    """Land one live (or just-final) game's grid + player
    lines from its summary (see _summary_for for which
    feed serves which league). Returns True when a grid
    landed in the store. Every outcome is ledgered under
    kind "live"; a summary that cannot produce a grid is a
    named zero and stores nothing (the last good grid, if
    any, keeps serving). `day` is the slate day the row
    was ingested under (the NHL bridge reads that day's
    ESPN scoreboard); it defaults to the row's own Denver
    start date. `cache` is the pass-scoped summary cache,
    shared so one pass pays for each summary — and each
    day's NHL scoreboard — once."""
    now = time.time() if now is None else float(now)
    sport = LEAGUE_SPORT.get(league)
    if sport is None:
        return False
    event_id = str(row.get("vendor_game_id") or "")
    if not event_id.isdigit():
        return False
    gid = int(event_id)
    if day is None:
        start_ts = row.get("start_ts")
        if start_ts:
            from datetime import datetime as _dt
            day = _dt.fromtimestamp(
                start_ts, tz=apisports.DENVER
            ).date().isoformat()
        else:
            day = apisports.denver_today().isoformat()
    summary, err = _summary_for(league, row, day, cache)
    if summary is None:
        pipe_store.log_attempt("live", league, False, 0,
                               reason=err,
                               detail=f"event {event_id}", at=now)
        _log_line("live", league, err, f"event {event_id}")
        return False
    grid = live_grid_for(league, summary)
    if not grid or not grid.get("away") or not grid.get("home"):
        pipe_store.log_attempt("live", league, True, 0,
                               reason="grid-unusable",
                               detail=f"event {event_id}", at=now)
        _log_line("live", league, "grid-unusable",
                  f"event {event_id}")
        return False
    is_final = row.get("status") == "final" \
        or summary.get("state") == "final"
    if not stats_store.record(sport, gid, grid, is_final, now,
                              source="espn-pipe-live"):
        return False
    players = live_players_for(league, summary, row)
    provider = _providers.get(sport)
    if provider is not None:
        try:
            game = next((x for x in (provider._slate or [])
                         if x.get("id") == gid), None)
        except Exception:
            game = None
        if game is not None:
            _poke_live(provider, game, grid, players,
                       is_final, now,
                       scoring=summary.get("scoring"))
    pipe_store.log_attempt("live", league, True, 1, at=now)
    with _state_lock:
        _state["live_landed_total"] += 1
        if is_final:
            _state["live_done"][event_id] = now
            # The reconciliation window opens at the FIRST
            # final landing and is never extended by the
            # re-landings it allows (see FINAL_RECHECK_S).
            _state["final_since"].setdefault(event_id, now)
    return True


# The leagues the LIVE layer lands grids for: every ESPN
# registry league (football / basketball, plus hockey's
# NHL summaries and the ten soccer leagues since Dec 30,
# 2026) and the AHL, whose summaries live on HockeyTech's
# feed. Scores ingest is wider still (SCORES_LEAGUES);
# this list is exactly the leagues live_grid_for can
# describe.
LIVE_LEAGUES = list(espn_feed.LEAGUES) + [
    lg for lg in ahl_feed.LEAGUES
    if lg not in espn_feed.LEAGUES]


def live_pass(now=None):
    """One live-ingest sweep: every game the pipe store
    shows live gets its grid refreshed from its summary,
    and every game that has flipped final gets its final
    landing — retried on later passes until it lands, then
    re-landed on the FINAL_RECHECK_EVERY_S cadence inside
    the FINAL_RECHECK_S reconciliation window so the
    flip-moment snapshot is replaced by the feed's settled
    totals and the landing reaches the final-status slate
    dict (see the constants). Re-landings are budgeted per
    pass (FINAL_MAX_PER_PASS, oldest window first) so the
    sweep's work is bounded however the slate flips.
    Yesterday's rows are checked too — a late game can cross
    Denver midnight still live.
    Returns the number of grids landed this pass."""
    now = time.time() if now is None else float(now)
    today = apisports.denver_today()
    from datetime import timedelta
    days = [today.isoformat(),
            (today - timedelta(days=1)).isoformat()]
    landed = 0
    reland = []
    cache = {}
    for league in LIVE_LEAGUES:
        seen = set()
        for day in days:
            for row in pipe_store.load_scores(league, day):
                event_id = str(row.get("vendor_game_id") or "")
                if event_id in seen:
                    continue
                seen.add(event_id)
                status = row.get("status")
                if status == "live":
                    if land_live_game(league, row, now,
                                      day=day, cache=cache):
                        landed += 1
                elif status == "final":
                    with _state_lock:
                        first = _state["final_since"].get(
                            event_id)
                        last = _state["live_done"].get(
                            event_id)
                    if first is None:
                        # Never landed: due now (a failure
                        # retries on the next pass, exactly
                        # as before). First landings are not
                        # budgeted — see FINAL_MAX_PER_PASS.
                        if land_live_game(league, row, now,
                                          day=day, cache=cache):
                            landed += 1
                    elif (now - first < FINAL_RECHECK_S and
                          (last is None or
                           now - last >= FINAL_RECHECK_EVERY_S)):
                        # Landed, inside the reconciliation
                        # window, on the recheck cadence:
                        # collect, don't land yet — the pass
                        # lands a bounded number of these,
                        # oldest window first (below).
                        reland.append((first, league, row))
                    elif (now - first >= FINAL_RECHECK_S and
                          last is not None and
                          last - first >= SETTLED_MIN_FLOW_S):
                        # Settled (Dec 28, 2026): the window
                        # has closed with landings flowing
                        # through it, so the stored row is
                        # the final's settled landing. If a
                        # rebuild or a store serve has stamped
                        # the slate dict as saved-numbers
                        # cover, present the landing as what
                        # it is. A final whose landings
                        # stalled early never reaches this
                        # branch — it stays stamped, visible.
                        present_settled_game(league, row)
                    # Past the window the numbers cannot
                    # change — done for good.
    # The budgeted re-landings: oldest window first, so a
    # deferral costs a later slot, never a final's last
    # chance; the window is re-checked at landing time, so
    # a candidate whose window closed while it waited is
    # skipped, not landed late.
    reland.sort(key=lambda item: item[0])
    for first, league, row in reland[:FINAL_MAX_PER_PASS]:
        if now - first >= FINAL_RECHECK_S:
            continue
        if land_live_game(league, row, now, cache=cache):
            landed += 1
    with _state_lock:
        # Prune landing bookkeeping older than two days of
        # finals (see FINAL_STATE_KEEP_S) — one bounded sweep
        # per pass over two small dicts.
        cutoff = now - FINAL_STATE_KEEP_S
        for book in (_state["live_done"],
                     _state["final_since"]):
            for event_id in [eid for eid, at in book.items()
                             if at < cutoff]:
                del book[event_id]
        _state["last_live_pass"] = now
        _state["live_landed_last_pass"] = landed
    if landed:
        print(f"[aobe-stats] PIPE live: {landed} game grids "
              f"landed", flush=True)
    return landed


# ------------------------------------------------------------------
# Team form + player logs (cutover layer; v2: background-warmed)
# ------------------------------------------------------------------

def crawl_team_bundle(league, slate_name, now=None,
                      summary_cache=None):
    """BACKGROUND ONLY — the bundle crawl. One team's
    bundle — {"results": [(pf, pa), ...] newest first,
    "logs": {pid: slot}, "finals": [...]} — from its ESPN
    schedule + the summaries of its last LOGS_MAX_GAMES
    finals, landed in the durable bundle store
    (pipe_store.pipe_bundles) for the serving door to read.
    Slots are the shape the props build has always consumed
    ({pid, name, position, entries, entry0, line0}; entries
    newest first, each {"date", "opp", "stats"} in the
    site's label vocabulary, football entries carrying the
    summed "TD" the rank formula reads).

    This is v1's team_bundle with its seat moved: v1 ran
    this crawl on the request path behind a 30-minute
    in-process cache, and cold caches under Christmas
    traffic are what saturated the instance. The ONLY
    caller now is bundle_pass, on the pipe thread. Never
    call this from a serving path — that is the v2 law,
    and the load suite (check_cutover2_load_dec25.py)
    proves the serving paths make zero upstream calls.

    None when the team cannot be resolved or its schedule
    cannot be fetched — failures are NOT stored, so a later
    pass retries. An honestly empty team (no finals yet)
    IS stored, so the serving door reads the fact instead
    of re-asking. Every fetch is ledgered."""
    now = time.time() if now is None else float(now)
    if league not in espn_feed.LEAGUES or not slate_name:
        return None
    tid = resolve_team(league, slate_name, now)
    if tid is None:
        pipe_store.log_attempt("playerlogs", league, False, 0,
                               reason="team-unmatched",
                               detail=str(slate_name), at=now)
        _log_line("playerlogs", league, "team-unmatched",
                  str(slate_name))
        return None
    payload, err = espn_feed.fetch_json(
        espn_feed.schedule_url(league, tid))
    if payload is None:
        pipe_store.log_attempt("schedule", league, False, 0,
                               reason=err,
                               detail=str(slate_name), at=now)
        _log_line("schedule", league, err, str(slate_name))
        return None
    parsed = espn_feed.parse_schedule(payload, tid)
    pipe_store.log_attempt("schedule", league, True,
                           len(parsed["results"]), at=now)
    bundle = {"results": parsed["results"], "logs": {},
              "finals": parsed["finals"]}
    if not parsed["finals"]:
        pipe_store.log_attempt("playerlogs", league, True, 0,
                               reason="no-finals",
                               detail=str(slate_name), at=now)
        pipe_store.save_bundle(
            league, apisports.norm_team_name(slate_name), tid,
            slate_name, bundle, now)
        with _state_lock:
            _state["bundle_crawled_total"] += 1
        return bundle
    team_norm = apisports.norm_team_name(parsed["team_name"])
    slots = {}
    entries_total = 0
    for fin in parsed["finals"][:LOGS_MAX_GAMES]:
        summary, serr = _summary(league, fin["event_id"],
                                 summary_cache)
        if summary is None:
            pipe_store.log_attempt(
                "playerlogs", league, False, 0, reason=serr,
                detail=f"event {fin['event_id']}", at=now)
            continue
        side = None
        for cand in ("away", "home"):
            if apisports.norm_team_name(
                    (summary.get("team_names") or {}).get(cand)
                    or "") == team_norm:
                side = cand
                break
        if side is None:
            pipe_store.log_attempt(
                "playerlogs", league, True, 0,
                reason="summary-team-mismatch",
                detail=f"event {fin['event_id']}", at=now)
            continue
        opp = (f"vs {fin['opp_abbr']}" if fin["home"]
               else f"@ {fin['opp_abbr']}") \
            if fin["opp_abbr"] else fin["opp_name"]
        landed_here = 0
        for p in (summary.get("players") or {}).get(side) or []:
            stats = dict(p["stats"])
            if LEAGUE_SPORT.get(league) == "football":
                tds = sum(stats.get(k) or 0 for k in
                          ("Pass TD", "Rush TD", "Rec TD"))
                if tds:
                    stats["TD"] = tds
            slot = slots.setdefault(p["pid"], {
                "pid": p["pid"], "name": p["name"],
                "position": p.get("position") or "",
                "entries": [], "entry0": None, "line0": None})
            slot["entries"].append({
                "date": fin["date_label"], "opp": opp,
                "stats": stats})
            landed_here += 1
        entries_total += landed_here
        pipe_store.log_attempt("playerlogs", league, True,
                               landed_here,
                               detail=f"event {fin['event_id']}",
                               at=now)
    for slot in slots.values():
        if slot["entries"]:
            slot["entry0"] = slot["entries"][0]
            slot["line0"] = slot["entries"][0]["stats"]
    bundle["logs"] = {pid: s for pid, s in slots.items()
                      if s["entries"]}
    pipe_store.save_bundle(
        league, apisports.norm_team_name(slate_name), tid,
        slate_name, bundle, now)
    with _state_lock:
        _state["bundle_crawled_total"] += 1
    if entries_total:
        print(f"[aobe-stats] PIPE playerlogs {league} "
              f"{slate_name}: {entries_total} entries across "
              f"{len(bundle['logs'])} players", flush=True)
    return bundle


def team_bundle(league, slate_name, now=None):
    """The SERVING door for one team's bundle: the stored
    bundle the background bundle pass built, or None when
    the pipe has not built one for this team. READ-ONLY by
    construction — it loads from the durable store and
    does nothing else: no team resolution, no fetch, no
    wait, whatever the store's state. (In v1 this function
    WAS the crawl; the crawl now lives in
    crawl_team_bundle and runs only on the pipe thread.)
    `now` is accepted for call-shape compatibility and is
    unused — staleness is the bundle pass's problem, never
    the reader's."""
    if league not in espn_feed.LEAGUES or not slate_name:
        return None
    got = pipe_store.load_bundle(
        league, apisports.norm_team_name(slate_name))
    if got is None:
        return None
    return got[0]


def team_bundles_for_game(game, now=None):
    """{"away": bundle|None, "home": bundle|None} for one
    slate game, or None when the pipe can describe NEITHER
    side (the props build then answers the way it answers
    any source that cannot describe the game). One side may
    legitimately come back with empty logs — a team with no
    finals yet — while the other side's logs stand.

    V2: both sides are STORE READS (see team_bundle). This
    door is on the serving path — the props build, the
    pregame shell and the Edge scoring pass all read
    through it — and it must never crawl: a side whose
    bundle the background pass has not landed yet answers
    None and the caller serves thin."""
    league = (game or {}).get("league")
    if league not in espn_feed.LEAGUES:
        return None
    # Bundles are football / basketball machinery (the
    # pregame leaders read them through basketball labels
    # for every non-football sport). Hockey and soccer
    # joined the registry for the live layer; they stay
    # out of this door so no caller ever reads a hockey
    # game through basketball vocabulary.
    if LEAGUE_SPORT.get(league) not in ("football",
                                        "basketball"):
        return None
    away = team_bundle(league, game.get("away"), now)
    home = team_bundle(league, game.get("home"), now)
    if away is None and home is None:
        return None
    return {"away": away, "home": home}


def _bundle_candidates(now):
    """(start_ts, league, slate_name) for every team with a
    live or upcoming game inside the bundle horizon, read
    off the registered providers' slates — the same
    enumeration the warmer uses, so bundle coverage tracks
    grid coverage exactly. Soonest game first; a team on
    several games appears once, at its soonest."""
    seen = {}
    for sport, provider in list(_providers.items()):
        if sport not in SPORT_LEAGUES:
            continue
        games, gseen = [], set()
        for source in ("todays_games", "upcoming_games"):
            fn = getattr(provider, source, None)
            if fn is None:
                continue
            try:
                for g in fn() or []:
                    if g.get("id") not in gseen:
                        gseen.add(g.get("id"))
                        games.append(g)
            except Exception:
                continue
        for g in games:
            if g.get("status") not in ("upcoming", "live"):
                continue
            start = g.get("start_ts")
            if start is not None and not (
                    now - 3600.0 <= start
                    <= now + BUNDLE_HORIZON_S):
                continue
            league = g.get("league")
            if league not in espn_feed.LEAGUES:
                continue
            # Football / basketball only — the same fence
            # as team_bundles_for_game, so the crawl never
            # spends pulls building bundles no reader may
            # describe a hockey or soccer game with.
            if LEAGUE_SPORT.get(league) not in (
                    "football", "basketball"):
                continue
            for side in ("away", "home"):
                name = g.get(side)
                if not name:
                    continue
                key = (league,
                       apisports.norm_team_name(name))
                if key not in seen or (
                        start is not None and (
                            seen[key][0] is None
                            or start < seen[key][0])):
                    seen[key] = (start, league, name)
    out = sorted(seen.values(),
                 key=lambda item: (item[0] is None,
                                   item[0] or 0.0))
    return out


def bundle_pass(now=None):
    """One bundle-warming sweep (BACKGROUND ONLY — the
    pipe thread calls this; it is the crawl's only seat).
    Every candidate team whose stored bundle is missing or
    older than BUNDLE_FRESH_S is due; the soonest-game
    BUNDLE_MAX_PER_PASS are crawled, sharing one summary
    cache so a final two candidate teams played costs one
    fetch. Returns (crawled, due). The due count is over
    ALL candidates — health's honest answer to "how many
    teams' bundles does the pipe still owe"."""
    now = time.time() if now is None else float(now)
    candidates = _bundle_candidates(now)
    due = []
    for start, league, name in candidates:
        built = pipe_store.bundle_built_at(
            league, apisports.norm_team_name(name))
        if built is None or now - built >= BUNDLE_FRESH_S:
            due.append((league, name))
    summary_cache = {}
    crawled = 0
    for league, name in due[:BUNDLE_MAX_PER_PASS]:
        if crawl_team_bundle(league, name, now,
                             summary_cache) is not None:
            crawled += 1
    with _state_lock:
        _state["last_bundle_pass"] = now
        _state["bundle_crawled_last_pass"] = crawled
        _state["bundle_due_missing"] = len(due)
    if due:
        print(f"[aobe-stats] PIPE bundles: {crawled} crawled, "
              f"{len(due)} teams due", flush=True)
    return crawled, len(due)


# ------------------------------------------------------------------
# Edge scoring windows (cutover layer)
# ------------------------------------------------------------------

def scoring_pass(now=None):
    """Keep the providers' scoring-window caches filled for
    slate games from the pipe's own results, so the Edge
    board's windows never wait on a vendor form crawl.
    The window is (away_pf, away_pa, home_pf, home_pa) —
    each side's season mean points for/against over its
    finished games, the same numbers the vendor shell's
    season window carries. A game whose either side has no
    finished games is skipped (the board already omits
    games without windows). Poked entries carry the
    cache's own (stamp, window) shape and are refreshed on
    SCORING_FRESH_S, not on every pass. (V2: the bundles it
    reads are store reads — a game whose teams' bundles
    the bundle pass has not landed yet is skipped this
    pass and picked up once they land; the window is a
    30-minute-cadence cache, so the lag is one pass, never
    a request-path crawl.)"""
    now = time.time() if now is None else float(now)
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
            if g.get("status") not in ("upcoming", "live"):
                continue
            gid = g.get("id")
            with _state_lock:
                poked = _state["scoring_poked"].get(gid, 0.0)
            if now - poked < SCORING_FRESH_S:
                continue
            bundles = team_bundles_for_game(g, now)
            if not bundles:
                continue
            per_side = {}
            ok = True
            for side in ("away", "home"):
                bundle = bundles.get(side)
                results = (bundle or {}).get("results") or []
                if not results:
                    ok = False
                    break
                per_side[side] = (
                    sum(r[0] for r in results) / len(results),
                    sum(r[1] for r in results) / len(results))
            if not ok:
                continue
            window = (per_side["away"][0], per_side["away"][1],
                      per_side["home"][0], per_side["home"][1])
            try:
                provider._scoring_cache[gid] = (now, window)
            except Exception:
                continue
            with _state_lock:
                _state["scoring_poked"][gid] = now


# ------------------------------------------------------------------
# Health
# ------------------------------------------------------------------

def health_block(now=None):
    """The pipe's section of /admin/health: per-league
    ingest freshness read from the ledger + store, the
    warmer's and live pass accounts, and (v2) the `bundles`
    block — bundle coverage read from the durable store
    plus the bundle pass's last-pass account. The bundles
    block is the pre-flip readiness gauge: teams covered,
    entries held, oldest bundle age, and how many teams
    the last pass still owed. Report-only — it changes no
    surface's state and feeds no overall; the pipe has to
    earn that, the way the surfaces did."""
    now = time.time() if now is None else float(now)
    day = apisports.denver_today().isoformat()
    scores = {}
    for league in SCORES_LEAGUES:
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
        live = {
            "last_pass_age_s": (
                max(0.0, now - _state["last_live_pass"])
                if _state["last_live_pass"] else None),
            "landed_total": _state["live_landed_total"],
            "landed_last_pass": _state["live_landed_last_pass"],
            "finals_landed": len(_state["live_done"]),
        }
        bundles_state = {
            "last_pass_age_s": (
                max(0.0, now - _state["last_bundle_pass"])
                if _state["last_bundle_pass"] else None),
            "crawled_total": _state["bundle_crawled_total"],
            "crawled_last_pass":
                _state["bundle_crawled_last_pass"],
            "due_missing": _state["bundle_due_missing"],
        }
    bundles = pipe_store.bundle_summary(now)
    bundles.update(bundles_state)
    # `logs` is kept for shape compatibility with v1's
    # block; in v2 its count is the durable store's team
    # count (the in-process cache it used to measure no
    # longer exists — the store is the cache).
    logs = {"teams_cached": bundles["teams"]}
    return {"scores": scores, "warmer": warm, "live": live,
            "logs": logs, "bundles": bundles,
            "attempts_24h": sum(
                s["attempts_24h"] for s in scores.values())}


# ------------------------------------------------------------------
# The thread
# ------------------------------------------------------------------

def _cycle(now):
    for league in SCORES_LEAGUES:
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
        any_live = any(_state["league_live"].values())
        last_live = _state["last_live_pass"]
        # Finals stewardship (Dec 28, 2026): the live pass is
        # also the finals pass — it services the reconciliation
        # windows and presents settled finals. Gating it on
        # live games alone truncated the window of the day's
        # last flip (nothing live left to keep the pass
        # running, so its remaining re-landings never ran) and
        # left settled finals under their store stamps
        # overnight. Open windows run on the live cadence;
        # settled stewardship on the idle cadence — the pass
        # itself is the same bounded sweep the warmer and
        # bundle passes already run at those cadences.
        window_open = any(
            now - t < FINAL_RECHECK_S
            for t in _state["final_since"].values())
        stewarding = bool(_state["final_since"])
    if ((any_live or window_open)
            and now - last_live >= SCORES_LIVE_S) or \
            (stewarding and now - last_live >= SCORES_IDLE_S):
        try:
            live_pass(now)
        except Exception:
            pass
    with _state_lock:
        last_pass = _state["last_warm_pass"]
    if now - last_pass >= WARM_PASS_S:
        try:
            warmer_pass(now)
        except Exception:
            pass
    with _state_lock:
        last_bundle = _state["last_bundle_pass"]
    if now - last_bundle >= BUNDLE_PASS_S:
        try:
            bundle_pass(now)
        except Exception:
            pass


def _loop():
    # First scores pull lands immediately; the first warm
    # pass waits one cycle so the slate has had its chance
    # to build (the warmer reads through the providers).
    # The first bundle pass waits only ~30s — bundles are
    # the props build's whole supply in v2, so coverage
    # starts landing before the first grid is due.
    with _state_lock:
        _state["last_warm_pass"] = time.time() - WARM_PASS_S \
            + 60.0
        _state["last_bundle_pass"] = time.time() \
            - BUNDLE_PASS_S + 30.0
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
          "warmer + background bundle pass (ledger in "
          "pipe_attempts, bundles in pipe_bundles)", flush=True)
    return True
