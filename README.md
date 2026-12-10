# AOBE Stats

**Educated bets, not educated guesses.**

A live sports statistics platform for sports bettors with an
all-sports switcher, FanDuel-style: pick a sport, then a league, and
every game is at most two taps away. Live slates today cover the NFL,
NCAA football, the NBA, NCAA basketball, the NHL, the Premier League,
MLS, and MLB. Each game gets one glanceable page: score and clock, the
efficiency numbers that matter, line movement (opening vs. current),
and injuries — built phone-first, because most fans check it mid-game.
Sports and leagues that have not lit up yet (WNBA, MMA, golf, tennis,
racing, and a More Sports bench of rugby, volleyball, handball,
cricket, and esports) show an honest coming-soon page — no fake stats.
Game pages follow the hero with stat cards, then (football and
basketball) the Player Props section, then line movement and injuries;
player pages use the same cards and the navy-header game-log table.

**Player props layer:** most bettors bet players, not games, so every
football and basketball game page carries a Player Props section — the
key players on both teams, each prop line (e.g. O/U 267.5 Pass Yds),
his last-10 average for that stat, and a 10-segment hit-rate bar
("Hit the over in 7 of last 10"). Every player has his own page:
season averages, a last-10 game log, and hit-rate cards for his main
props. The home page leads with a "Top Player Props Today" strip.
Hit rates are computed from the last-10 game log against the current
line — past results, presented as facts. There are no predictions
or picks anywhere on the site.

AOBE Stats is a statistics platform only. It is **not** a sportsbook,
takes no wagers, and carries no sportsbook affiliate links.

## Run it

```bash
cd ~/workspace/aobe-stats
venv/bin/python app.py
# open http://127.0.0.1:5057
```

(Port can be changed with the `PORT` environment variable.)

## What's in the box

- `app.py` — the whole web app (single-file Flask, inline templates).
  Routes: `/` (the slate, filterable with `?sport=` and `?league=`),
  `/game/<id>` (the live game page, with the Player Props section on
  football and basketball games), and `/player/<slug>` (season
  averages, last-10 game log, prop hit-rate cards).
- `provider.py` — the data layer. All data flows through here, and
  every sport family has its own provider entry point in it. Player
  data rides the same pattern: `players_for_game()`, `player()`, and
  `featured_props()` on each sport provider, aggregated by the facade.
  The two launch families mix in `RealProviderMixin` for the real
  feed; the rest serve mock until their plans are added.
- `apisports.py` — the API-Sports layer: HTTP client (stdlib only),
  TTL cache, daily-budget guard, line-snapshot store, and every
  response-mapping function. Its module docstring records which
  response shapes are confirmed from the vendor's documentation and
  which are unverified assumptions.
- `tests/` — fixtures shaped like documented API-Sports responses
  (football games, NBA games, football player statistics) and
  `check_mapping.py`, which verifies the mapping layer end to end
  with no key: `venv/bin/python tests/check_mapping.py`.
- `data/line_snapshots.json` — our own odds snapshot history,
  written at runtime (see Line movement below).
- `static/logo.png` — the AOBE Stats hawk logo (gold/blue on black).

## Data: the real API-Sports feed

The launch data source (per the research in
`~/workspace/research_notes/stathawk-data/report.md`):
API-American-Football for NFL + NCAAF, API-NBA v2 for the NBA, and
API-Basketball v1 for NCAAB. The owner holds a **free** API-Sports
account — 100 requests/day per API, no card. Without a key the app
runs on the realistic mock slate, exactly as before:

```bash
venv/bin/python app.py                       # mock data
API_SPORTS_KEY=<key> venv/bin/python app.py  # real data
```

**How the real data flows.** `get_provider()` reads `API_SPORTS_KEY`
from the environment and hands it to every provider. The football and
basketball providers then serve real data through `apisports.py`:

- **The slate is the source of truth.** `todays_games()` fetches
  today's games per league (NFL + NCAAF from API-American-Football
  with `timezone=America/Denver`; NBA from API-NBA v2 across the two
  UTC dates a Denver game day straddles, filtered back to Denver
  dates; NCAAB from API-Basketball v1). Game pages resolve from the
  slate and are enriched in place when viewed: team statistics,
  odds, and injuries, each on its own refresh timer.
- **Fallback is per league and total.** Any failed call — HTTP error,
  timeout, malformed payload, or a non-empty `errors` in the envelope
  (API-Sports reports many failures inside an HTTP 200) — leaves that
  league on its mock slate and never breaks a page. Verified with a
  bogus key: every league falls back and all pages serve 200.
- **Derived stats.** Basketball's Pace / Off & Def Rating / eFG% /
  Turnover % / Off Reb % are computed from the box-score counting
  stats (possessions ≈ FGA − OREB + TOV + 0.44·FTA) — no cheap API
  sells them finished. Football's cards are picked out of the team
  box score (total yards, yards/play, 3rd down, red zone, turnovers,
  plays/min pace). Upcoming games have no box score yet, so their
  stat cards fill in once the game starts.

**Cache TTLs** (in-memory, per endpoint; visitors never trigger an
API call directly — the cache does):

| Data | TTL |
| --- | --- |
| Games list / slate with a live game | 30 s |
| Slate with nothing live | 5 min |
| Team statistics | 60 s (live) / 15 min |
| Odds | 5 min |
| Injuries, player logs & season stats | 15 min |

**Free-tier budget behavior.** Each API host gets its own counter
and a soft cap of **95 requests/day** (the free tier allows 100).
Every request is logged to stdout with its daily count
(`[aobe-stats] api-sports nba: GET /games ... — request #12 today`).
At the cap, the client serves stale cache where it has it and the
providers fall back per league — the account is never burned. Be
aware of what that means on the free tier: a full evening of live
polling can exhaust 100 requests, so the free account proves the
feed; the Pro tiers (7,500/day per API, $19/mo each) are what a
public live slate runs on. Note also that API-Sports restricts which
seasons the free plan may query on some APIs — the providers retry
the previous season once on failure, and the date filter means only
genuinely current games can ever appear.

**Line movement.** Every odds fetch that yields a spread and total
appends a point to `data/line_snapshots.json` (only when the line
changed, capped at 200 points per game, pruned after 7 days). The
game page's opening line is the first snapshot we ever took and the
current line is the latest — line movement is our own stored
history, so it starts the first day the key is live and gets truer
every poll. Until the first snapshot exists, a real game's line
shows as PK / O/U 0.

**Player props, real path.** Key players are picked from the game's
player box score (top 3 per team). Last-10 logs and season averages
come from the player-statistics endpoints; prop lines come from the
odds endpoints' player markets **where a book offers them**, and hit
rates are computed from the last-10 log against the line — the same
math as the mock layer. A player with fewer than 3 logged games is
never shown (no history, no honest hit rate). If no book offers
player markets on a game, its players still get pages with logs and
averages, just no prop lines. Known gaps: neither basketball host
documents an injuries endpoint, so real basketball games show "No
injuries reported"; the home page's featured-props strip only
features players already built for a game page (building them on
spec would burn the request budget).

**Unverified assumptions** (flagged in `apisports.py` comments; the
parsers accept several shapes and degrade to "no data" rather than
guess): exact field names inside API-American-Football statistics
groups; whether AF `/players/statistics` returns per-game entries or
season aggregates (both are handled — aggregates trigger a bounded
team-schedule box-score crawl); whether game `status` objects carry
a `timer`; API-NBA v2 field-level shapes and whether v2 exposes an
odds endpoint (NBA lines fall back to matching the game on
API-Basketball v1, league 12); API-Basketball's NCAA league id
(116 — an empty response falls back to the mock NCAAB slate for that
league only) and whether v1 has a per-player statistics endpoint;
odds value-label formats ("Home -3.5", "Over 47.5", "Player Over
274.5"). The first session with a real key should re-check these
against live payloads.

**At deploy** (same Render pattern as Randy's other sites): set
`API_SPORTS_KEY` in the host's environment settings — the key never
goes in code, in the repo, or in chat. The app needs no other
configuration; `data/` must be writable for the snapshot file (on
an ephemeral disk the snapshot history resets with the instance,
which only costs line-movement history, never correctness of the
current line).

**Per-sport data plans:** API-Sports sells each sport family as a
separate API with its own plan — API-American-Football,
API-Basketball, API-Hockey, API-Football (soccer), and API-Baseball
are five different products, each priced like the two already
researched (~$19/mo Pro tier). So sports light up **in waves** as
plans are added: football + basketball first ($38/mo), then hockey
and soccer, then baseball, each with its own provider class in
`provider.py` (`FootballProvider`, `BasketballProvider`,
`HockeyProvider`, `SoccerProvider`, `BaseballProvider`). Hockey,
soccer, and baseball still serve mock data until their providers
are wired the same way.

## Still to build

- First live-key session: verify the unverified assumptions above
  against real payloads and tighten the parsers
- Accounts and a paywall for the premium tier
- Production deploy (same Render pattern as Randy's other sites),
  custom domain (aobestats.com)
- Hockey / soccer / baseball real-data wiring, as their plans land
- Pre-launch: a one-hour review with a Colorado sports/gaming
  attorney, per the research report's legal section

## Design

Bright and inviting (owner direction, Dec 10 2026): soft warm off-white
page with dark, high-contrast text and electric blue + gold accents
from the logo. The logo art is gold/blue on black, so it sits in a dark
header band while the rest of the page stays light. Big type and big
tap targets throughout; a two-level sticky switcher — sport tabs
(Football, Basketball, Baseball, Hockey, Soccer, MMA, Golf, Tennis,
Racing, More Sports) over league tabs for the selected sport, via
`?sport=` and `?league=` — puts any game within two taps. The home
view mixes the whole slate across sports. Game pages lead with a big
score/clock hero, then stat cards — one big number per team under one
short label, with each sport's own numbers (xG for soccer, save % for
hockey, probable pitchers and ERA/WHIP for baseball) — so the numbers
read at a glance, followed by line movement and injuries. Live game
pages auto-refresh every 45 seconds.
