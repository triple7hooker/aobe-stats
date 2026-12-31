"""
AOBE Stats — data provider layer.

Everything the web app shows comes through this module, so swapping the
mock feed for the real API-Sports feed is a one-file change.

How it works:
- Every sport family has its own provider entry point (FootballProvider,
  BasketballProvider, HockeyProvider, SoccerProvider, BaseballProvider),
  because API-Sports sells each family as its own API with its own plan.
  get_provider() returns AllSportsProvider, a facade that aggregates the
  per-sport providers; get_sport_provider(sport) returns just one.
- If the environment variable API_SPORTS_KEY is NOT set, the providers
  serve realistic sample games shaped the way API-Sports responses look.
- If API_SPORTS_KEY IS set, the two launch families (football via
  API-American-Football, basketball via API-Basketball v1 — NBA is
  league 12 and the NCAA is league 116 on that one Pro plan) fetch
  real data through apisports.py — HTTP client, TTL cache, daily
  budget guard, odds snapshots, and the response mappers — and fall
  back to the mock slate per league whenever a call fails, so the
  prototype never breaks. Hockey runs on the pipe's own NHL feed
  since Dec 29, 2026 (nhl_feed.py — scores only; its provider's
  slate is the pipe fallback, like the launch families' while
  their vendor calls are guarded off). Soccer and baseball stay
  on mock until their own plans are added (one plan per family).

Normalized game dict (what app.py consumes):
    id, league, sport ("football" | "basketball" | "hockey" |
    "soccer" | "baseball"),
    (baseball only, optional) pitchers: {away, home} probable pitchers,
    home, away, home_abbr, away_abbr,
    status ("live" | "upcoming" | "final"),
    detail (clock/quarter text, or start time for upcoming games),
    home_score, away_score (None before tip/kick),
    spread_open, spread_now   (home-team perspective: -3.5 = home favored by 3.5)
    total_open, total_now,
    stats: {away: {...}, home: {...}}  sport-specific keys, pre-formatted labels
    injuries: [{team, player, status, note}]

Normalized player dict (what app.py consumes for the props layer):
    slug, name, team, team_abbr, sport, league, position, game_id,
    matchup ("BUF @ KC"),
    season: {stat label: pre-formatted season average},
    log_columns: [stat labels shown in the game log],
    log: [{date, opp, stats: {label: value}}]  — last 10, most recent first
    props: [{market, stat, line, l10_avg, hits, of, featured}]
    Hit rates are computed from the log (hits = games over the line).
    They are past results — facts, never predictions or picks.
"""

import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta

import apisports
import oddsapi
import statpad
import stats_store
from apisports import (
    TTL_GAME_STATS,
    TTL_GAME_STATS_FINAL,
    TTL_INJURIES,
    TTL_LIVE,
    TTL_LIVE_PLAYERS,
    TTL_ODDS,
    TTL_ODDS_LIVE,
    TTL_PLAYERS,
    TTL_SLATE,
)

# ---------------------------------------------------------------------------
# Mock data — shaped like API-Sports responses, normalized for the templates.
# ---------------------------------------------------------------------------

MOCK_GAMES = [
    {
        "id": 1,
        "league": "NFL",
        "sport": "football",
        "away": "Buffalo Bills", "away_abbr": "BUF",
        "home": "Kansas City Chiefs", "home_abbr": "KC",
        "status": "live",
        "detail": "Q3 · 5:32",
        "away_score": 17, "home_score": 21,
        "spread_open": -2.5, "spread_now": -3.5,
        "total_open": 46.5, "total_now": 47.5,
        "stats": {
            "away": {"Yds / Play": "6.1", "Red Zone": "2/4 · 50%", "3rd Down": "4/10 · 40%",
                     "Turnovers": "1", "Pace": "1.05 plays/min", "Total Yds": "289"},
            "home": {"Yds / Play": "6.8", "Red Zone": "3/3 · 100%", "3rd Down": "5/8 · 63%",
                     "Turnovers": "0", "Pace": "1.12 plays/min", "Total Yds": "312"},
        },
        "injuries": [
            {"team": "BUF", "player": "WR K. Coleman", "status": "Out", "note": "Hamstring — did not travel."},
            {"team": "KC", "player": "RB I. Pacheco", "status": "Questionable", "note": "Knee — limited in practice all week."},
        ],
    },
    {
        "id": 2,
        "league": "NFL",
        "sport": "football",
        "away": "Las Vegas Raiders", "away_abbr": "LV",
        "home": "Denver Broncos", "home_abbr": "DEN",
        "status": "upcoming",
        "detail": "Sun 2:25 PM MT",
        "away_score": None, "home_score": None,
        "spread_open": -6.5, "spread_now": -7.0,
        "total_open": 43.5, "total_now": 43.5,
        "stats": {
            "away": {"Yds / Play": "5.2", "Red Zone": "54%", "3rd Down": "36%",
                     "Turnovers": "1.4 / game", "Pace": "1.02 plays/min", "Total Yds": "318 / game"},
            "home": {"Yds / Play": "5.7", "Red Zone": "61%", "3rd Down": "42%",
                     "Turnovers": "0.9 / game", "Pace": "1.08 plays/min", "Total Yds": "352 / game"},
        },
        "injuries": [
            {"team": "LV", "player": "TE B. Bowers", "status": "Questionable", "note": "Ankle — game-time decision."},
            {"team": "DEN", "player": "CB P. Surtain II", "status": "Probable", "note": "Shoulder — full practice Friday."},
        ],
    },
    {
        "id": 3,
        "league": "NCAAF",
        "sport": "football",
        "away": "Navy Midshipmen", "away_abbr": "NAVY",
        "home": "Army Black Knights", "home_abbr": "ARMY",
        "status": "upcoming",
        "detail": "Sat 1:00 PM MT",
        "away_score": None, "home_score": None,
        "spread_open": 2.5, "spread_now": 1.5,
        "total_open": 38.5, "total_now": 37.5,
        "stats": {
            "away": {"Yds / Play": "5.4", "Red Zone": "58%", "3rd Down": "44%",
                     "Turnovers": "0.8 / game", "Pace": "1.15 plays/min", "Total Yds": "385 / game"},
            "home": {"Yds / Play": "5.6", "Red Zone": "63%", "3rd Down": "47%",
                     "Turnovers": "0.7 / game", "Pace": "1.18 plays/min", "Total Yds": "402 / game"},
        },
        "injuries": [
            {"team": "NAVY", "player": "QB B. Horvath", "status": "Probable", "note": "Thumb — expected to start."},
        ],
    },
    {
        "id": 4,
        "league": "NBA",
        "sport": "basketball",
        "away": "Phoenix Suns", "away_abbr": "PHX",
        "home": "Denver Nuggets", "home_abbr": "DEN",
        "status": "live",
        "detail": "Q4 · 3:41",
        "away_score": 104, "home_score": 109,
        "spread_open": -4.5, "spread_now": -5.5,
        "total_open": 228.5, "total_now": 231.5,
        "stats": {
            "away": {"Pace": "99.8", "Off Rating": "114.2", "Def Rating": "116.9",
                     "eFG%": "54.1%", "Turnover %": "13.8%", "Off Reb %": "24.6%"},
            "home": {"Pace": "100.6", "Off Rating": "119.4", "Def Rating": "112.8",
                     "eFG%": "57.3%", "Turnover %": "11.9%", "Off Reb %": "29.8%"},
        },
        "injuries": [
            {"team": "PHX", "player": "G D. Booker", "status": "Out", "note": "Calf strain — second straight game missed."},
            {"team": "DEN", "player": "F A. Gordon", "status": "Questionable", "note": "Hamstring — warmed up, decision at tip."},
        ],
    },
    {
        "id": 5,
        "league": "NBA",
        "sport": "basketball",
        "away": "Boston Celtics", "away_abbr": "BOS",
        "home": "New York Knicks", "home_abbr": "NYK",
        "status": "upcoming",
        "detail": "Tonight 8:30 PM MT",
        "away_score": None, "home_score": None,
        "spread_open": 1.5, "spread_now": 2.5,
        "total_open": 224.5, "total_now": 223.5,
        "stats": {
            "away": {"Pace": "98.4", "Off Rating": "118.1", "Def Rating": "110.6",
                     "eFG%": "56.8%", "Turnover %": "11.2%", "Off Reb %": "26.1%"},
            "home": {"Pace": "97.9", "Off Rating": "116.7", "Def Rating": "111.9",
                     "eFG%": "55.4%", "Turnover %": "12.6%", "Off Reb %": "28.4%"},
        },
        "injuries": [
            {"team": "BOS", "player": "F J. Tatum", "status": "Probable", "note": "Ankle — expected to play."},
            {"team": "NYK", "player": "C M. Robinson", "status": "Out", "note": "Ankle management — resting on the back-to-back."},
        ],
    },
    {
        "id": 6,
        "league": "NCAAB",
        "sport": "basketball",
        "away": "Michigan State Spartans", "away_abbr": "MSU",
        "home": "Duke Blue Devils", "home_abbr": "DUKE",
        "status": "live",
        "detail": "2nd Half · 8:17",
        "away_score": 58, "home_score": 63,
        "spread_open": -6.5, "spread_now": -7.5,
        "total_open": 142.5, "total_now": 144.5,
        "stats": {
            "away": {"Pace": "68.2", "Off Rating": "108.6", "Def Rating": "97.4",
                     "eFG%": "51.2%", "Turnover %": "17.9%", "Off Reb %": "31.5%"},
            "home": {"Pace": "69.5", "Off Rating": "115.8", "Def Rating": "94.1",
                     "eFG%": "54.9%", "Turnover %": "15.6%", "Off Reb %": "35.2%"},
        },
        "injuries": [
            {"team": "MSU", "player": "G J. Richardson", "status": "Probable", "note": "Illness — dressed and available."},
        ],
    },
    {
        "id": 7,
        "league": "NCAAB",
        "sport": "basketball",
        "away": "UConn Huskies", "away_abbr": "UCONN",
        "home": "Kansas Jayhawks", "home_abbr": "KU",
        "status": "upcoming",
        "detail": "Tonight 7:00 PM MT",
        "away_score": None, "home_score": None,
        "spread_open": -3.5, "spread_now": -4.5,
        "total_open": 139.5, "total_now": 140.5,
        "stats": {
            "away": {"Pace": "66.8", "Off Rating": "112.4", "Def Rating": "96.8",
                     "eFG%": "53.6%", "Turnover %": "16.4%", "Off Reb %": "33.1%"},
            "home": {"Pace": "70.1", "Off Rating": "114.9", "Def Rating": "95.3",
                     "eFG%": "55.1%", "Turnover %": "15.1%", "Off Reb %": "34.7%"},
        },
        "injuries": [
            {"team": "UCONN", "player": "C T. Reed Jr.", "status": "Questionable", "note": "Groin — limited minutes if he goes."},
            {"team": "KU", "player": "G D. Peterson", "status": "Out", "note": "Hamstring — third game missed."},
        ],
    },
]

MOCK_HOCKEY = [
    {
        "id": 8,
        "league": "NHL",
        "sport": "hockey",
        "away": "Edmonton Oilers", "away_abbr": "EDM",
        "home": "Colorado Avalanche", "home_abbr": "COL",
        "status": "live",
        "detail": "2nd Period · 8:44",
        "away_score": 2, "home_score": 3,
        "spread_open": -1.5, "spread_now": -1.5,
        "total_open": 6.5, "total_now": 7.5,
        "stats": {
            "away": {"Shots on Goal": "24", "Save %": ".889", "Power Play %": "1/4 · 25%",
                     "Faceoff %": "47.2%", "Hits": "18"},
            "home": {"Shots on Goal": "27", "Save %": ".917", "Power Play %": "2/5 · 40%",
                     "Faceoff %": "52.8%", "Hits": "21"},
        },
        "injuries": [
            {"team": "EDM", "player": "D D. Nurse", "status": "Questionable", "note": "Upper body — left the morning skate early."},
            {"team": "COL", "player": "LW G. Landeskog", "status": "Out", "note": "Knee — on injured reserve."},
        ],
    },
    {
        "id": 9,
        "league": "NHL",
        "sport": "hockey",
        "away": "Vegas Golden Knights", "away_abbr": "VGK",
        "home": "Dallas Stars", "home_abbr": "DAL",
        "status": "upcoming",
        "detail": "Tonight 6:30 PM MT",
        "away_score": None, "home_score": None,
        "spread_open": -1.5, "spread_now": -1.5,
        "total_open": 6.5, "total_now": 6.5,
        "stats": {
            "away": {"Shots on Goal": "29.8 / game", "Save %": ".904", "Power Play %": "24.1%",
                     "Faceoff %": "50.6%", "Hits": "20.4 / game"},
            "home": {"Shots on Goal": "30.6 / game", "Save %": ".908", "Power Play %": "26.3%",
                     "Faceoff %": "51.9%", "Hits": "18.9 / game"},
        },
        "injuries": [
            {"team": "VGK", "player": "C J. Eichel", "status": "Probable", "note": "Maintenance day — expected to play."},
        ],
    },
]

MOCK_SOCCER = [
    {
        "id": 10,
        "league": "EPL",
        "sport": "soccer",
        "away": "Arsenal", "away_abbr": "ARS",
        "home": "Manchester City", "home_abbr": "MCI",
        "status": "live",
        "detail": "67'",
        "away_score": 1, "home_score": 2,
        "spread_open": -0.5, "spread_now": -0.5,
        "total_open": 2.5, "total_now": 3.5,
        "stats": {
            "away": {"Possession %": "46%", "Shots": "9", "Shots on Target": "4",
                     "xG": "1.12", "Corners": "5", "Fouls": "8"},
            "home": {"Possession %": "54%", "Shots": "12", "Shots on Target": "6",
                     "xG": "1.86", "Corners": "7", "Fouls": "6"},
        },
        "injuries": [
            {"team": "ARS", "player": "M B. Saka", "status": "Out", "note": "Hamstring — targeting a return next month."},
            {"team": "MCI", "player": "M Rodri", "status": "Questionable", "note": "Knock — on the bench, available if needed."},
        ],
    },
    {
        "id": 11,
        "league": "MLS",
        "sport": "soccer",
        "away": "LA Galaxy", "away_abbr": "LA",
        "home": "Colorado Rapids", "home_abbr": "COL",
        "status": "upcoming",
        "detail": "Sat 7:30 PM MT",
        "away_score": None, "home_score": None,
        "spread_open": 0.5, "spread_now": 0.5,
        "total_open": 2.5, "total_now": 3.0,
        "stats": {
            "away": {"Possession %": "52%", "Shots": "13.8 / game", "Shots on Target": "4.9 / game",
                     "xG": "1.55 / game", "Corners": "5.4 / game", "Fouls": "10.8 / game"},
            "home": {"Possession %": "49%", "Shots": "12.6 / game", "Shots on Target": "4.3 / game",
                     "xG": "1.38 / game", "Corners": "4.8 / game", "Fouls": "11.6 / game"},
        },
        "injuries": [
            {"team": "LA", "player": "M R. Puig", "status": "Out", "note": "Knee — long-term absence."},
            {"team": "COL", "player": "F R. Navarro", "status": "Probable", "note": "Ankle — full training this week."},
        ],
    },
]

MOCK_BASEBALL = [
    {
        "id": 12,
        "league": "MLB",
        "sport": "baseball",
        "away": "San Francisco Giants", "away_abbr": "SF",
        "home": "Colorado Rockies", "home_abbr": "COL",
        "status": "upcoming",
        "detail": "Opening Day · Thu Mar 26, 2:10 PM MT",
        "away_score": None, "home_score": None,
        "spread_open": 1.5, "spread_now": 1.5,
        "total_open": 10.5, "total_now": 10.5,
        "pitchers": {"away": "RHP Logan Webb", "home": "LHP Kyle Freeland"},
        "stats": {
            "away": {"SP ERA": "3.47", "SP WHIP": "1.12", "Team AVG": ".248",
                     "Home Runs": "176", "Runs / Game": "4.4", "Bullpen ERA": "3.89"},
            "home": {"SP ERA": "5.12", "SP WHIP": "1.44", "Team AVG": ".244",
                     "Home Runs": "161", "Runs / Game": "4.6", "Bullpen ERA": "4.92"},
        },
        "injuries": [
            {"team": "COL", "player": "SS E. Tovar", "status": "Probable", "note": "Ankle — expected ready for Opening Day."},
        ],
    },
]

# ---------------------------------------------------------------------------
# Mock players — the props layer. Shaped like API-Sports player-statistics
# responses (per-game logs + season averages), normalized for the app.
# Prop lines stand in for odds snapshots. Hit rates are COMPUTED from the
# last-10 series below (hits = games that went over the line) — the same
# math the real feed will use, so nothing on the page is a made-up rate.
# ---------------------------------------------------------------------------

_GAME_INDEX = {g["id"]: g for g in
               MOCK_GAMES + MOCK_HOCKEY + MOCK_SOCCER + MOCK_BASEBALL}

# Last-10 schedules per team, most recent first: (date, opponent).
TEAM_SCHEDULES = {
    "NFL:BUF": [("Dec 6", "vs MIA"), ("Nov 29", "@ NE"), ("Nov 22", "vs NYJ"),
                ("Nov 15", "@ PIT"), ("Nov 8", "vs TB"), ("Nov 1", "@ HOU"),
                ("Oct 25", "vs KC"), ("Oct 18", "@ MIA"), ("Oct 11", "vs BAL"),
                ("Oct 4", "@ NYJ")],
    "NFL:KC": [("Dec 6", "@ DEN"), ("Nov 29", "vs HOU"), ("Nov 22", "@ LAC"),
               ("Nov 15", "vs PHI"), ("Nov 8", "@ LV"), ("Nov 1", "vs IND"),
               ("Oct 25", "@ BUF"), ("Oct 18", "vs WAS"), ("Oct 11", "@ JAX"),
               ("Oct 4", "vs DET")],
    "NFL:LV": [("Dec 6", "vs DEN"), ("Nov 29", "@ PHI"), ("Nov 22", "vs LAC"),
               ("Nov 15", "@ KC"), ("Nov 8", "vs CHI"), ("Nov 1", "@ IND"),
               ("Oct 25", "vs TEN"), ("Oct 18", "@ NE"), ("Oct 11", "vs JAX"),
               ("Oct 4", "@ DAL")],
    "NFL:DEN": [("Dec 6", "@ LV"), ("Nov 29", "vs KC"), ("Nov 22", "@ WAS"),
                ("Nov 15", "vs GB"), ("Nov 8", "@ CIN"), ("Nov 1", "vs NYJ"),
                ("Oct 25", "@ HOU"), ("Oct 18", "vs DAL"), ("Oct 11", "@ PHI"),
                ("Oct 4", "vs LAC")],
    "NCAAF:NAVY": [("Nov 28", "vs USF"), ("Nov 21", "@ Tulsa"), ("Nov 14", "vs FAU"),
                   ("Nov 7", "@ Memphis"), ("Oct 31", "vs UAB"), ("Oct 24", "@ Temple"),
                   ("Oct 17", "vs ECU"), ("Oct 10", "@ Notre Dame"),
                   ("Oct 3", "vs Air Force"), ("Sep 26", "@ Charlotte")],
    "NCAAF:ARMY": [("Nov 28", "vs UTSA"), ("Nov 21", "@ Tulane"), ("Nov 14", "vs Tulsa"),
                   ("Nov 7", "@ UAB"), ("Oct 31", "vs Memphis"), ("Oct 24", "@ FAU"),
                   ("Oct 17", "vs Temple"), ("Oct 10", "@ ECU"),
                   ("Oct 3", "vs Air Force"), ("Sep 26", "@ North Texas")],
    "NBA:PHX": [("Dec 8", "vs LAL"), ("Dec 5", "@ GSW"), ("Dec 3", "vs MIN"),
                ("Nov 30", "@ SAC"), ("Nov 28", "vs OKC"), ("Nov 25", "@ LAC"),
                ("Nov 22", "vs MEM"), ("Nov 19", "@ DAL"), ("Nov 17", "vs UTA"),
                ("Nov 14", "@ POR")],
    "NBA:DEN": [("Dec 8", "@ MIN"), ("Dec 5", "vs GSW"), ("Dec 3", "@ OKC"),
                ("Nov 30", "vs LAC"), ("Nov 28", "@ UTA"), ("Nov 25", "vs SAC"),
                ("Nov 22", "@ MEM"), ("Nov 19", "vs DAL"), ("Nov 17", "@ HOU"),
                ("Nov 14", "vs POR")],
    "NBA:BOS": [("Dec 8", "vs CLE"), ("Dec 5", "@ MIA"), ("Dec 3", "vs TOR"),
                ("Nov 30", "@ CHI"), ("Nov 28", "vs IND"), ("Nov 25", "@ ATL"),
                ("Nov 22", "vs ORL"), ("Nov 19", "@ PHI"), ("Nov 17", "vs MIL"),
                ("Nov 14", "@ DET")],
    "NBA:NYK": [("Dec 8", "@ TOR"), ("Dec 5", "vs MIA"), ("Dec 3", "@ ORL"),
                ("Nov 30", "vs CHI"), ("Nov 28", "@ CLE"), ("Nov 25", "vs ATL"),
                ("Nov 22", "@ IND"), ("Nov 19", "vs PHI"), ("Nov 17", "@ BKN"),
                ("Nov 14", "vs MIL")],
    "NCAAB:MSU": [("Dec 5", "vs UNC"), ("Dec 2", "@ Iowa"), ("Nov 29", "vs UK"),
                  ("Nov 25", "@ WIS"), ("Nov 22", "vs ILL"), ("Nov 19", "@ OSU"),
                  ("Nov 15", "vs OAK"), ("Nov 12", "@ CMU"), ("Nov 8", "vs BGSU"),
                  ("Nov 5", "@ DET")],
    "NCAAB:DUKE": [("Dec 5", "@ KU"), ("Dec 2", "vs TEX"), ("Nov 29", "@ FLA"),
                   ("Nov 25", "vs ARK"), ("Nov 22", "@ UGA"), ("Nov 19", "vs HOW"),
                   ("Nov 15", "@ Army"), ("Nov 12", "vs NIU"), ("Nov 8", "@ WCU"),
                   ("Nov 5", "vs SCST")],
    "NCAAB:UCONN": [("Dec 5", "vs BYU"), ("Dec 2", "@ ILL"), ("Nov 29", "vs DAY"),
                    ("Nov 25", "@ St. John's"), ("Nov 22", "vs KU"),
                    ("Nov 19", "@ PC"), ("Nov 15", "vs UML"), ("Nov 12", "@ COL"),
                    ("Nov 8", "vs UNH"), ("Nov 5", "@ CCSU")],
    "NCAAB:KU": [("Dec 5", "vs DUKE"), ("Dec 2", "@ UNC"), ("Nov 29", "vs ND"),
                 ("Nov 25", "@ TENN"), ("Nov 22", "@ UCONN"), ("Nov 19", "vs MIZZ"),
                 ("Nov 15", "@ NCST"), ("Nov 12", "vs GB"), ("Nov 8", "@ FUR"),
                 ("Nov 5", "vs TAMC")],
}

# Raw player rows:
#   (slug, name, team, team_abbr, position, game_id, season, series, props)
#   series: {stat label: [last-10 values, most recent first]}
#   props:  (market, stat label, line, featured?)
_RAW_PLAYERS = [
    # --- Game 1: Buffalo @ Kansas City (NFL) ---
    ("josh-allen", "Josh Allen", "Buffalo Bills", "BUF", "QB", 1,
     {"Pass Yds": "274.6", "Rush Yds": "43.8", "Pass TD": "2.1", "INT": "0.8"},
     {"Pass Yds": [312, 285, 244, 301, 268, 329, 255, 290, 273, 261],
      "Rush Yds": [48, 35, 61, 22, 44, 57, 31, 39, 52, 28]},
     [("Passing Yards", "Pass Yds", 267.5, True),
      ("Rushing Yards", "Rush Yds", 38.5, False)]),
    ("james-cook", "James Cook", "Buffalo Bills", "BUF", "RB", 1,
     {"Rush Yds": "79.3", "Rec": "2.8", "Rush TD": "0.8", "Total Yds": "104.6"},
     {"Rush Yds": [88, 64, 102, 71, 55, 93, 78, 60, 84, 69],
      "Rec": [3, 2, 4, 3, 1, 4, 2, 3, 5, 2]},
     [("Rushing Yards", "Rush Yds", 67.5, False),
      ("Receptions", "Rec", 2.5, False)]),
    ("khalil-shakir", "Khalil Shakir", "Buffalo Bills", "BUF", "WR", 1,
     {"Rec Yds": "55.9", "Rec": "5.2", "Targets": "6.8", "Rec TD": "0.3"},
     {"Rec Yds": [62, 45, 71, 38, 55, 80, 29, 64, 51, 47],
      "Rec": [6, 4, 7, 3, 5, 8, 3, 6, 5, 4]},
     [("Receiving Yards", "Rec Yds", 48.5, False),
      ("Receptions", "Rec", 4.5, False)]),
    ("patrick-mahomes", "Patrick Mahomes", "Kansas City Chiefs", "KC", "QB", 1,
     {"Pass Yds": "281.2", "Rush Yds": "25.4", "Pass TD": "2.2", "INT": "0.6"},
     {"Pass Yds": [298, 261, 335, 247, 289, 312, 258, 276, 301, 269],
      "Rush Yds": [28, 15, 34, 19, 26, 41, 12, 23, 31, 18]},
     [("Passing Yards", "Pass Yds", 274.5, True),
      ("Rushing Yards", "Rush Yds", 22.5, False)]),
    ("travis-kelce", "Travis Kelce", "Kansas City Chiefs", "KC", "TE", 1,
     {"Rec Yds": "63.4", "Rec": "6.1", "Targets": "7.9", "Rec TD": "0.5"},
     {"Rec Yds": [71, 48, 86, 55, 63, 42, 78, 59, 67, 51],
      "Rec": [7, 5, 9, 6, 6, 4, 8, 6, 7, 5]},
     [("Receiving Yards", "Rec Yds", 57.5, False),
      ("Receptions", "Rec", 5.5, False)]),
    ("xavier-worthy", "Xavier Worthy", "Kansas City Chiefs", "KC", "WR", 1,
     {"Rec Yds": "53.1", "Rec": "3.9", "Targets": "5.6", "Rush Yds": "12.3"},
     {"Rec Yds": [58, 41, 73, 36, 65, 49, 82, 44, 57, 39]},
     [("Receiving Yards", "Rec Yds", 52.5, False)]),
    # --- Game 2: Las Vegas @ Denver (NFL) ---
    ("geno-smith", "Geno Smith", "Las Vegas Raiders", "LV", "QB", 2,
     {"Pass Yds": "228.9", "Pass TD": "1.2", "INT": "1.1", "Rush Yds": "14.6"},
     {"Pass Yds": [238, 196, 264, 215, 243, 178, 229, 251, 204, 237]},
     [("Passing Yards", "Pass Yds", 221.5, False)]),
    ("ashton-jeanty", "Ashton Jeanty", "Las Vegas Raiders", "LV", "RB", 2,
     {"Rush Yds": "64.8", "Rec": "3.4", "Rush TD": "0.5", "Total Yds": "88.2"},
     {"Rush Yds": [72, 48, 86, 55, 63, 41, 78, 52, 69, 58],
      "Rec": [4, 3, 5, 2, 4, 3, 6, 2, 4, 3]},
     [("Rushing Yards", "Rush Yds", 59.5, False),
      ("Receptions", "Rec", 3.5, False)]),
    ("bo-nix", "Bo Nix", "Denver Broncos", "DEN", "QB", 2,
     {"Pass Yds": "238.7", "Rush Yds": "28.9", "Pass TD": "1.7", "INT": "0.7"},
     {"Pass Yds": [251, 218, 276, 231, 247, 198, 263, 242, 229, 255],
      "Rush Yds": [31, 22, 38, 18, 29, 44, 25, 33, 21, 36]},
     [("Passing Yards", "Pass Yds", 234.5, False),
      ("Rushing Yards", "Rush Yds", 26.5, False)]),
    ("courtland-sutton", "Courtland Sutton", "Denver Broncos", "DEN", "WR", 2,
     {"Rec Yds": "64.2", "Rec": "5.4", "Targets": "8.1", "Rec TD": "0.5"},
     {"Rec Yds": [74, 52, 88, 61, 45, 79, 57, 66, 93, 49],
      "Rec": [6, 4, 8, 5, 4, 7, 5, 6, 8, 4]},
     [("Receiving Yards", "Rec Yds", 58.5, False),
      ("Receptions", "Rec", 4.5, False)]),
    # --- Game 3: Navy @ Army (NCAAF) ---
    ("blake-horvath", "Blake Horvath", "Navy Midshipmen", "NAVY", "QB", 3,
     {"Rush Yds": "89.4", "Pass Yds": "101.2", "Total TD": "1.9", "INT": "0.4"},
     {"Rush Yds": [96, 78, 112, 64, 89, 121, 73, 95, 84, 58],
      "Pass Yds": [88, 124, 67, 142, 95, 58, 131, 76, 108, 84]},
     [("Rushing Yards", "Rush Yds", 82.5, False),
      ("Passing Yards", "Pass Yds", 94.5, False)]),
    ("eli-heidenreich", "Eli Heidenreich", "Navy Midshipmen", "NAVY", "RB", 3,
     {"Rush Yds": "49.6", "Rec Yds": "30.8", "Total TD": "0.8"},
     {"Rush Yds": [52, 38, 64, 29, 47, 71, 33, 55, 41, 49],
      "Rec Yds": [34, 18, 42, 25, 31, 12, 38, 27, 44, 21]},
     [("Rushing Yards", "Rush Yds", 47.5, False),
      ("Receiving Yards", "Rec Yds", 28.5, False)]),
    ("cale-hellums", "Cale Hellums", "Army Black Knights", "ARMY", "QB", 3,
     {"Rush Yds": "96.1", "Pass Yds": "76.8", "Total TD": "2.0"},
     {"Rush Yds": [104, 86, 129, 77, 93, 115, 68, 99, 91, 82],
      "Pass Yds": [64, 92, 45, 118, 73, 52, 96, 61, 84, 57]},
     [("Rushing Yards", "Rush Yds", 88.5, False),
      ("Passing Yards", "Pass Yds", 78.5, False)]),
    ("noah-short", "Noah Short", "Army Black Knights", "ARMY", "RB", 3,
     {"Rush Yds": "67.3", "Rec Yds": "18.4", "Rush TD": "0.7"},
     {"Rush Yds": [68, 52, 84, 47, 71, 59, 92, 44, 66, 73]},
     [("Rushing Yards", "Rush Yds", 61.5, False)]),
    # --- Game 4: Phoenix @ Denver (NBA) ---
    ("kevin-durant", "Kevin Durant", "Phoenix Suns", "PHX", "SF", 4,
     {"Pts": "27.6", "Reb": "6.4", "Ast": "4.8", "3PT": "2.6"},
     {"Pts": [31, 24, 29, 35, 22, 28, 33, 26, 30, 25],
      "Reb": [7, 5, 8, 6, 9, 4, 7, 6, 8, 5],
      "3PT": [3, 2, 4, 3, 1, 3, 4, 2, 3, 2]},
     [("Points", "Pts", 26.5, True),
      ("Rebounds", "Reb", 6.5, False),
      ("Threes", "3PT", 2.5, False)]),
    ("jalen-green", "Jalen Green", "Phoenix Suns", "PHX", "SG", 4,
     {"Pts": "20.4", "Reb": "3.8", "Ast": "3.1", "3PT": "2.4"},
     {"Pts": [22, 17, 26, 14, 21, 24, 18, 23, 16, 20]},
     [("Points", "Pts", 19.5, False)]),
    ("nikola-jokic", "Nikola Jokic", "Denver Nuggets", "DEN", "C", 4,
     {"Pts": "29.4", "Reb": "12.8", "Ast": "10.1", "FG%": "56.2%"},
     {"Pts": [32, 27, 35, 24, 30, 38, 26, 29, 33, 25],
      "Reb": [14, 11, 16, 12, 13, 15, 10, 14, 12, 13],
      "Ast": [11, 9, 12, 8, 10, 13, 9, 11, 10, 7]},
     [("Points", "Pts", 28.5, True),
      ("Rebounds", "Reb", 12.5, False),
      ("Assists", "Ast", 9.5, False)]),
    ("jamal-murray", "Jamal Murray", "Denver Nuggets", "DEN", "PG", 4,
     {"Pts": "22.1", "Ast": "6.6", "Reb": "4.2", "3PT": "2.5"},
     {"Pts": [24, 19, 27, 18, 23, 29, 20, 25, 17, 22],
      "Ast": [7, 5, 9, 6, 8, 7, 4, 8, 6, 7]},
     [("Points", "Pts", 21.5, False),
      ("Assists", "Ast", 6.5, False)]),
    # --- Game 5: Boston @ New York (NBA) ---
    ("jayson-tatum", "Jayson Tatum", "Boston Celtics", "BOS", "SF", 5,
     {"Pts": "27.9", "Reb": "8.6", "Ast": "5.4", "3PT": "2.9"},
     {"Pts": [30, 25, 34, 22, 28, 31, 26, 29, 24, 33],
      "Reb": [9, 7, 11, 8, 10, 6, 9, 8, 12, 7]},
     [("Points", "Pts", 27.5, False),
      ("Rebounds", "Reb", 8.5, False)]),
    ("jaylen-brown", "Jaylen Brown", "Boston Celtics", "BOS", "SG", 5,
     {"Pts": "23.8", "Reb": "6.1", "Ast": "4.4", "3PT": "2.6"},
     {"Pts": [26, 21, 29, 19, 24, 27, 22, 25, 20, 28],
      "3PT": [3, 2, 4, 1, 3, 2, 3, 4, 2, 3]},
     [("Points", "Pts", 23.5, False),
      ("Threes", "3PT", 2.5, False)]),
    ("jalen-brunson", "Jalen Brunson", "New York Knicks", "NYK", "PG", 5,
     {"Pts": "26.8", "Ast": "7.6", "Reb": "3.4", "3PT": "2.4"},
     {"Pts": [29, 24, 33, 21, 27, 31, 25, 28, 23, 30],
      "Ast": [8, 6, 10, 7, 9, 8, 5, 9, 7, 8]},
     [("Points", "Pts", 26.5, True),
      ("Assists", "Ast", 7.5, False)]),
    ("karl-anthony-towns", "Karl-Anthony Towns", "New York Knicks", "NYK", "C", 5,
     {"Pts": "23.2", "Reb": "10.9", "Ast": "3.1", "FG%": "52.4%"},
     {"Pts": [25, 19, 28, 21, 24, 17, 26, 23, 20, 27],
      "Reb": [12, 9, 14, 10, 11, 8, 13, 10, 9, 12]},
     [("Points", "Pts", 22.5, False),
      ("Rebounds", "Reb", 10.5, False)]),
    # --- Game 6: Michigan State @ Duke (NCAAB) ---
    ("jase-richardson", "Jase Richardson", "Michigan State Spartans", "MSU", "G", 6,
     {"Pts": "13.8", "Reb": "3.1", "Ast": "2.4", "3PT": "1.9"},
     {"Pts": [16, 11, 19, 9, 14, 17, 12, 15, 10, 18],
      "3PT": [2, 1, 3, 1, 2, 3, 1, 2, 0, 3]},
     [("Points", "Pts", 13.5, False),
      ("Threes", "3PT", 1.5, False)]),
    ("jeremy-fears-jr", "Jeremy Fears Jr.", "Michigan State Spartans", "MSU", "PG", 6,
     {"Pts": "11.2", "Ast": "6.9", "Reb": "2.8", "Stl": "1.6"},
     {"Pts": [13, 9, 15, 8, 12, 16, 10, 14, 7, 11],
      "Ast": [8, 6, 9, 5, 7, 10, 6, 8, 4, 7]},
     [("Points", "Pts", 11.5, False),
      ("Assists", "Ast", 6.5, False)]),
    ("cameron-boozer", "Cameron Boozer", "Duke Blue Devils", "DUKE", "PF", 6,
     {"Pts": "18.7", "Reb": "9.2", "Ast": "3.4", "FG%": "57.8%"},
     {"Pts": [21, 16, 24, 14, 19, 22, 15, 20, 17, 23],
      "Reb": [10, 8, 12, 7, 9, 11, 6, 10, 8, 9]},
     [("Points", "Pts", 17.5, True),
      ("Rebounds", "Reb", 8.5, False)]),
    ("isaiah-evans", "Isaiah Evans", "Duke Blue Devils", "DUKE", "SG", 6,
     {"Pts": "12.9", "Reb": "2.6", "Ast": "1.8", "3PT": "2.8"},
     {"Pts": [15, 10, 18, 8, 13, 16, 11, 14, 9, 17],
      "3PT": [3, 2, 4, 1, 3, 4, 2, 3, 1, 4]},
     [("Points", "Pts", 12.5, False),
      ("Threes", "3PT", 2.5, False)]),
    # --- Game 7: UConn @ Kansas (NCAAB) ---
    ("solo-ball", "Solo Ball", "UConn Huskies", "UCONN", "SG", 7,
     {"Pts": "14.8", "Reb": "3.4", "Ast": "1.9", "3PT": "2.6"},
     {"Pts": [17, 12, 19, 11, 15, 18, 13, 16, 10, 20],
      "3PT": [3, 2, 4, 1, 3, 3, 2, 4, 1, 4]},
     [("Points", "Pts", 14.5, False),
      ("Threes", "3PT", 2.5, False)]),
    ("alex-karaban", "Alex Karaban", "UConn Huskies", "UCONN", "PF", 7,
     {"Pts": "13.9", "Reb": "5.6", "Ast": "2.2", "Blk": "1.1"},
     {"Pts": [15, 11, 17, 12, 14, 18, 10, 16, 13, 15],
      "Reb": [6, 4, 8, 5, 7, 6, 3, 7, 5, 6]},
     [("Points", "Pts", 13.5, False),
      ("Rebounds", "Reb", 5.5, False)]),
    ("flory-bidunga", "Flory Bidunga", "Kansas Jayhawks", "KU", "C", 7,
     {"Pts": "10.8", "Reb": "7.9", "Blk": "1.8", "FG%": "66.1%"},
     {"Pts": [12, 8, 14, 9, 11, 15, 7, 13, 10, 12],
      "Reb": [9, 6, 11, 7, 8, 10, 5, 9, 7, 8]},
     [("Points", "Pts", 10.5, False),
      ("Rebounds", "Reb", 7.5, False)]),
    ("melvin-council-jr", "Melvin Council Jr.", "Kansas Jayhawks", "KU", "PG", 7,
     {"Pts": "11.9", "Ast": "4.8", "Reb": "3.6", "Stl": "1.4"},
     {"Pts": [13, 9, 15, 10, 12, 16, 8, 14, 11, 13],
      "Ast": [5, 4, 7, 3, 6, 5, 4, 6, 5, 4]},
     [("Points", "Pts", 11.5, False),
      ("Assists", "Ast", 4.5, False)]),
]


def _fmt_avg(values):
    avg = sum(values) / len(values)
    s = f"{avg:.1f}"
    return s[:-2] if s.endswith(".0") else s


def _build_player(raw):
    slug, name, team, abbr, position, game_id, season, series, props = raw
    game = _GAME_INDEX[game_id]
    schedule = TEAM_SCHEDULES[f"{game['league']}:{abbr}"]
    log = [
        {"date": date, "opp": opp,
         "stats": {stat: vals[i] for stat, vals in series.items()}}
        for i, (date, opp) in enumerate(schedule)
    ]
    prop_views = []
    for market, stat, line, featured in props:
        vals = series[stat]
        prop_views.append({
            "market": market, "stat": stat, "line": line,
            "l10_avg": _fmt_avg(vals),
            "hits": sum(1 for v in vals if v > line),
            "of": len(vals), "featured": featured,
        })
    return {
        "slug": slug, "name": name, "team": team, "team_abbr": abbr,
        "sport": game["sport"], "league": game["league"],
        "position": position, "game_id": game_id,
        "matchup": f"{game['away_abbr']} @ {game['home_abbr']}",
        "season": season, "log_columns": list(series.keys()), "log": log,
        "props": prop_views,
    }


PLAYERS = [_build_player(raw) for raw in _RAW_PLAYERS]

# Per-sport views of the original football/basketball slate.
MOCK_FOOTBALL = [g for g in MOCK_GAMES if g["sport"] == "football"]
MOCK_BASKETBALL = [g for g in MOCK_GAMES if g["sport"] == "basketball"]


# ---------------------------------------------------------------------------
# Pre-game windows — Season / Last 10 / Last 5 per-game averages, for
# players and for teams, shown on the game page BEFORE the game starts
# (and left in place during it). Everything here is computed from games
# already played: a player's per-game log (most recent first) and a
# team's actual results. Honesty rules, same as everywhere else on the
# site:
#   * A window with no games behind it is None — never a relabeled
#     copy of another window.
#   * The Season window comes ONLY from season-scoped endpoint data
#     (per-game entries for the whole season). Recent-form crawl data
#     is never dressed up as "Season".
#   * Every window carries its games-played count, so a 2-game average
#     can never pose as a season.
# ---------------------------------------------------------------------------

# (label, column header) per sport for the leaders tables. Football
# adds a combined TD column, synthesized per game from whichever of
# Pass TD / Rush TD / Rec TD the log carries.
FB_LEADER_LABELS = ("Pass Yds", "Rush Yds", "Rec Yds", "TD")
BB_LEADER_LABELS = ("Pts", "Reb", "Ast")
LEADER_COLUMNS = {
    "football": [("Pass Yds", "Pass"), ("Rush Yds", "Rush"),
                 ("Rec Yds", "Rec"), ("TD", "TD")],
    "basketball": [("Pts", "Pts"), ("Reb", "Reb"), ("Ast", "Ast")],
}
WINDOW_ORDER = (("season", "Season"), ("last10", "Last 10"),
                ("last5", "Last 5"))


def _with_td(stats):
    """Copy of a football statline with a combined "TD" total, added
    only when the line carries at least one TD component."""
    tds = [stats[k] for k in ("Pass TD", "Rush TD", "Rec TD")
           if k in stats]
    if not tds:
        return stats
    out = dict(stats)
    out["TD"] = sum(tds)
    return out


def window_averages(entries, labels):
    """One window's per-game averages from log entries (most recent
    first; each entry a {"stats": {label: number}} dict).

    A stat the player did not record in a game he appeared in counts
    as 0 for that game (he played; he recorded none of it). A stat
    absent from EVERY entry in the window is None — the feed never
    tracked it, and a made-up 0 would be a lie of a different kind.
    Returns {"gp": games, "avgs": {label: str|None}} or None."""
    if not entries:
        return None
    avgs = {}
    for label in labels:
        if any(label in e["stats"] for e in entries):
            avgs[label] = apisports.fmt_avg(
                [e["stats"].get(label, 0) for e in entries])
        else:
            avgs[label] = None
    return {"gp": len(entries), "avgs": avgs}


def player_windows(recent_log, season_log, labels):
    """The three windows for one player.

    recent_log: last-10 log from the team's recent box scores.
    season_log: full-season per-game entries from a season-scoped
    endpoint, or None when that source did not answer — the Season
    window is then omitted, not approximated. When the season log
    exists it is also the freshest source for Last 10 / Last 5 (same
    games, one source, no seams)."""
    out = {"season": None, "last10": None, "last5": None}
    if season_log:
        out["season"] = window_averages(season_log, labels)
    src = season_log if season_log else recent_log
    if src:
        out["last10"] = window_averages(src[:10], labels)
        out["last5"] = window_averages(src[:5], labels)
    return out


def window_rows(windows):
    """Flatten a player_windows() dict into display rows, in window
    order, skipping windows that do not exist."""
    rows = []
    for key, label in WINDOW_ORDER:
        w = windows.get(key)
        if w:
            rows.append({"key": key, "label": label, "gp": w["gp"],
                         "avgs": w["avgs"]})
    return rows


def team_windows(results):
    """Scoring windows from a team's actual results: a list of
    (points_for, points_against) for finals this season, most recent
    first. Season covers every result given; Last 10 / Last 5 slice
    the same list. A window with no results is None."""
    if not results:
        return None

    def block(rs):
        if not rs:
            return None
        return {"gp": len(rs),
                "pf": apisports.fmt_avg([r[0] for r in rs]),
                "pa": apisports.fmt_avg([r[1] for r in rs])}

    return {"season": block(results), "last10": block(results[:10]),
            "last5": block(results[:5])}


def _leader_rows(leaders):
    """True when at least one leader has at least one window row."""
    return any(p["window_rows"] for p in leaders)


def _board_entries(players):
    """Flatten player dicts into props-board entries: one entry
    per (player, prop), carrying everything the board renders.
    Entries exist only where a real prop exists — a player with
    no prop line or no hit-rate history behind it contributes
    nothing, so the board can never invent a row."""
    out = []
    for p in players:
        for prop in p.get("props") or []:
            out.append({
                "slug": p["slug"], "name": p["name"],
                "team": p["team"], "team_abbr": p["team_abbr"],
                "league": p["league"], "sport": p["sport"],
                "game_id": p["game_id"], "matchup": p["matchup"],
                "market": prop["market"], "stat": prop["stat"],
                "line": prop["line"], "l10_avg": prop["l10_avg"],
                "hits": prop["hits"], "of": prop["of"],
            })
    return out


def _board_sort(entries):
    """Strongest hit rates first: rate, then the size of the
    history behind it, then raw hits — a 9-of-10 outranks a
    3-of-3, and a longer real history breaks ties."""
    return sorted(
        entries,
        key=lambda e: (-(e["hits"] / e["of"]) if e["of"] else 0.0,
                       -e["of"], -e["hits"], e["name"]))


# Dec 24, 2026 (props instrumentation): the pregame build used
# to be able to yield zero players for a game and say NOTHING —
# on Dec 24 an NFL game with 34 cached PropLine lines built
# zero players for 14 hours across two processes, the warmer
# and the supply watchdog, and no log line anywhere said which
# gate zeroed it (the lines, the form crawl, the slug join, or
# the history bar). Every pregame build now leaves one line
# per game per path, throttled like the supply logs: how many
# lines were cached, how many form players the history source
# saw, how many of them carried a line, and how many players
# actually built. A zero names its gate.
_props_build_log_at = {}


def _log_props_build(game, via, lines, form_players, slug_hits,
                     built):
    gid = (game or {}).get("id")
    now = time.time()
    key = (gid, via)
    if now - _props_build_log_at.get(key, 0) < 1800:
        return
    _props_build_log_at[key] = now
    print(f"[aobe-stats] PROPS BUILD game {gid} "
          f"({(game or {}).get('league')} "
          f"{(game or {}).get('away')} @ "
          f"{(game or {}).get('home')}) via {via}: "
          f"lines={lines} form_players={form_players} "
          f"slug_hits={slug_hits} built={built}", flush=True)


def _prop_lines_for(prop_lines, name):
    """One player's cached lines under whichever name order the
    player vendor uses: the natural slug, or its token-reversed
    alias (oddsapi.cached_props already indexes both orders in
    the dict it returns, collision-guarded — this is the same
    acceptance on the lookup side, so a candidate admitted by
    the alias is built from the alias's lines too)."""
    slug = apisports.slugify(name)
    lines = prop_lines.get(slug)
    if lines:
        return lines
    return prop_lines.get("-".join(reversed(slug.split("-"))),
                          [])


def _team_groups(players):
    """Group player dicts by team for the props area's team
    picker (Dec 13, 2026, item 1 refinement): one group per
    (league, team) with the team's game today and its players —
    players carrying props first, then the rest by name. A group
    exists only where real players were built; nothing is
    invented to fill the picker."""
    groups = {}
    for p in players:
        key = (p["league"], p["team_abbr"])
        g = groups.setdefault(key, {
            "league": p["league"], "team": p["team"],
            "team_abbr": p["team_abbr"], "game_id": p["game_id"],
            "matchup": p["matchup"], "sport": p["sport"],
            "players": []})
        g["players"].append(p)
    out = []
    for g in groups.values():
        g["players"].sort(key=lambda p: (0 if p.get("props") else 1,
                                         p["name"]))
        out.append(g)
    out.sort(key=lambda g: (g["league"], g["team"]))
    return out


# ---------------------------------------------------------------------------
# Hawk's Edge — the daily mismatch board (build 1-5, item 2).
#
# A mismatch is a fact, not a pick: for every stat label the game
# pages already show, compare each team's number against the
# average of that same number across today's slate in the same
# league, and rank the biggest gaps. The inputs are only the
# normalized game dicts the app already builds (the glance stat
# cards' own numbers — season rates before a game, live rates
# during it), so the board costs no extra upstream requests of
# its own; the route enriches a bounded slice of the slate first.
# Honesty rules, same as everywhere else:
#   * A label needs at least EDGE_MIN_GAMES games carrying it on
#     today's slate before its "league average" means anything.
#   * A team is only compared on a label BOTH teams carry.
#   * No stats, no row — a game the feed has not enriched yet
#     simply does not appear.
#
# Dec 15, 2026 — the light-slate fix. The board sat empty on a
# Tuesday night with live games on it, for two compounding
# reasons: the pool behind each "league average" only counted
# live/upcoming games, and a label needed four such games in one
# league before any gap counted — a bar a weeknight slate (one
# bowl game, two NBA games) can never clear. Now:
#   * The averages pool from EVERY game on today's slate in the
#     league, finals included — a finished game's numbers are
#     still today's numbers, and a bigger pool is a truer
#     average. Rows are still only dealt to live/upcoming games:
#     a final is not a mismatch-in-waiting.
#   * Two games carrying a label is enough for its average to
#     count (EDGE_MIN_GAMES 4 -> 2).
#   * A second, always-on source joins the glance cards: each
#     game's Season scoring window from its own game page (the
#     Team scoring table — points for/against per game), passed
#     in as `windows` by the route. On nights the per-game box
#     stats have not landed, the season windows the pages DO
#     carry still fill the board — same measure, same ranking.
#   * Gaps under EDGE_MIN_GAP_PCT are noise, not mismatches,
#     and never take a row.
#
# Dec 15, 2026 (night) — why the board still stood empty after
# the light-slate fix, and what changed. The windows above were
# gathered through the BLOCKING pregame() under a 1-second
# deadline, live games first: the first game without a built
# shell paid the full 2s layer wait, the deadline broke the
# loop after two or three games, and the two shells that did
# exist all evening sat in different leagues with pools too
# small to deal a row. Worse, the full shell is the heaviest
# build in the system, so during the live window most games
# have no shell at all. Now the windows have their own light
# build (RealProviderMixin.scoring_window: the team-form
# results half only — no leaders, no season logs), the warmer
# keeps it warm for the whole slate, and the board build reads
# caches only (shell first — it is the game page's own number —
# then the light window), kicking light builds for the games
# it could not read. The board never waits on a build again.
# ---------------------------------------------------------------------------

EDGE_MIN_GAMES = 2      # games per league/label before a gap counts
EDGE_MIN_GAP_PCT = 1.0  # smaller gaps are noise, not mismatches
EDGE_MAX_PER_GAME = 2   # rows per game, so one game can't flood it

EDGE_SCORE_LABEL = "Scoring per game"
EDGE_ALLOW_LABEL = "Scoring allowed per game"


def _stat_value(text):
    """Float from a pre-formatted stat string ('102.3', '52.1%'),
    else None."""
    if text is None:
        return None
    try:
        return float(str(text).strip().rstrip("%"))
    except (TypeError, ValueError):
        return None


def season_scoring(shell):
    """(away_pf, away_pa, home_pf, home_pa) floats from a pregame
    shell's joined Season window — the same four numbers the game
    page's Team scoring table prints — or None when the shell or
    any of the four is missing. A side the feed cannot describe
    keeps the whole game out of the scoring pools rather than
    letting a partial window pose as a season rate."""
    form = (shell or {}).get("team_form") or {}
    for row in form.get("rows") or []:
        if row.get("label") != "Season":
            continue
        vals = tuple(_stat_value(row.get(k)) for k in
                     ("away_pf", "away_pa", "home_pf", "home_pa"))
        if any(v is None for v in vals):
            return None
        return vals
    return None


def build_hawks_edge(games, limit=None, windows=None):
    """Today's biggest statistical mismatches from normalized
    game dicts, biggest gap first. Each row: the team, the stat,
    its number, the league's average for that stat today, and
    how far above or below the average the team sits (percent).

    The averages pool from every game on today's slate in the
    league (finals included); rows are dealt only to live and
    upcoming games. `windows`, when given, maps game id ->
    season_scoring() tuple and adds the game pages' Season
    scoring windows as a second set of labels."""
    games = games or []
    windows = windows or {}
    cands = [g for g in games
             if g.get("status") in ("live", "upcoming")]
    pools = {}   # (league, label) -> [every team's value today]
    parsed = {}  # game id -> {label: (away value, home value)}
    for g in games:
        stats = g.get("stats") or {}
        away, home = stats.get("away") or {}, stats.get("home") or {}
        per = {}
        for label in away:
            if label not in home:
                continue
            av, hv = _stat_value(away[label]), _stat_value(home[label])
            if av is None or hv is None:
                continue
            per[label] = (av, hv)
            pools.setdefault((g["league"], label), []).extend([av, hv])
        parsed[g["id"]] = per
    rows = []

    def add_row(g, label, side, val, pool, value_text):
        mean = sum(pool) / len(pool)
        if not mean:
            return
        pct = (val - mean) / abs(mean) * 100.0
        gap = abs(round(pct, 1))
        if gap < EDGE_MIN_GAP_PCT:
            return
        pct_fmt = "%" if "%" in label else ""
        rows.append({
            "game_id": g["id"], "league": g["league"],
            "sport": g["sport"],
            "matchup": f"{g['away']} @ {g['home']}",
            "detail": g.get("detail") or "",
            "status": g["status"],
            "label": label,
            "team": g[side], "team_abbr": g[f"{side}_abbr"],
            "value": value_text,
            "avg": apisports.fmt_avg(pool) + pct_fmt,
            "pct": round(pct, 1),
            "gap": gap,
            "dir": "above" if pct >= 0 else "below",
        })

    for g in cands:
        for label, (av, hv) in parsed.get(g["id"], {}).items():
            pool = pools.get((g["league"], label)) or []
            if len(pool) < EDGE_MIN_GAMES * 2:
                continue
            stats = g.get("stats") or {}
            for side, val in (("away", av), ("home", hv)):
                add_row(g, label, side, val, pool,
                        (stats.get(side) or {}).get(label))
    # Season scoring windows: pools again span the whole slate;
    # only live/upcoming games are dealt rows.
    wpools = {}
    for g in games:
        w = windows.get(g["id"])
        if not w:
            continue
        apf, apa, hpf, hpa = w
        wpools.setdefault((g["league"], "pf"), []).extend([apf, hpf])
        wpools.setdefault((g["league"], "pa"), []).extend([apa, hpa])
    for g in cands:
        w = windows.get(g["id"])
        if not w:
            continue
        apf, apa, hpf, hpa = w
        for key, label, av, hv in (
                ("pf", EDGE_SCORE_LABEL, apf, hpf),
                ("pa", EDGE_ALLOW_LABEL, apa, hpa)):
            pool = wpools.get((g["league"], key)) or []
            if len(pool) < EDGE_MIN_GAMES * 2:
                continue
            for side, val in (("away", av), ("home", hv)):
                add_row(g, label, side, val, pool,
                        apisports.fmt_avg([val]))
    rows.sort(key=lambda r: (-r["gap"], r["matchup"], r["label"]))
    out, per_game = [], {}
    for r in rows:
        if per_game.get(r["game_id"], 0) >= EDGE_MAX_PER_GAME:
            continue
        per_game[r["game_id"]] = per_game.get(r["game_id"], 0) + 1
        out.append(r)
        if limit and len(out) >= limit:
            break
    return out


def _pregame_shell(game, sport, teams):
    """Assemble the game page's pre-game block from per-team pieces
    ({"side", "team", "abbr", "leaders", "team_windows"}), or None
    when there is nothing real to show. The team scoring form joins
    both teams' windows window-by-window: a side missing a window
    renders as a dash, and a window neither side has is dropped."""
    form_rows = []
    for key, label in WINDOW_ORDER:
        row = {"label": label}
        any_side = False
        for t in teams:
            tw = (t.get("team_windows") or {}).get(key)
            row[f"{t['side']}_gp"] = tw["gp"] if tw else None
            row[f"{t['side']}_pf"] = tw["pf"] if tw else None
            row[f"{t['side']}_pa"] = tw["pa"] if tw else None
            any_side = any_side or tw is not None
        if any_side:
            form_rows.append(row)
    for t in teams:
        t["has_leaders"] = _leader_rows(t["leaders"])
    if not form_rows and not any(t["has_leaders"] for t in teams):
        return None
    return {
        "columns": LEADER_COLUMNS[sport],
        "teams": teams,
        "team_form": ({"away_abbr": game["away_abbr"],
                       "home_abbr": game["home_abbr"],
                       "rows": form_rows} if form_rows else None),
    }


def _avg_total(window):
    """Sum of a window's numeric averages (0 for missing) — a rough
    production total used only to rank leaders against each other."""
    if not window:
        return 0.0
    total = 0.0
    for v in window["avgs"].values():
        n = apisports._num(v)
        if n is not None:
            total += n
    return total


# ---------------------------------------------------------------------------
# Per-sport providers. API-Sports sells each sport family as its own API
# with its own plan, so each sport gets its own provider entry point and
# can light up independently as plans are added (see README).
# ---------------------------------------------------------------------------

def _allow_mock():
    """Fixture mode for the local test suites ONLY: AOBE_ALLOW_MOCK=1
    re-enables serving the sample slate when there is no API key or a
    fetch fails. Production never sets it — without it, a failed feed
    means an empty slate, never fake games (Randy's rule, Dec 11,
    2026). Read lazily so tests can set it before creating providers.
    """
    return os.environ.get("AOBE_ALLOW_MOCK") == "1"


class SportProvider:
    """Base class for one sport family's provider: the mock slate.

    The launch subclasses (football, basketball) mix in
    RealProviderMixin to serve the real API-Sports feed when a key is
    present, and fall back to these mock implementations whenever the
    key is absent or a fetch fails, so the site never breaks.
    """

    sport = ""
    api_base = ""

    def __init__(self, mock_games, api_key=None, mock_players=None):
        self._mock_games = mock_games
        self._mock_players = mock_players or []
        self.api_key = api_key

    def _headers(self):
        return {"x-apisports-key": self.api_key} if self.api_key else {}

    # Mock implementations. FootballProvider and BasketballProvider
    # override these with the real API-Sports feed (see RealProviderMixin
    # below) and call back into these via super() whenever the key is
    # absent or a fetch fails.
    def todays_games(self):
        return list(self._mock_games)

    def game(self, game_id):
        for g in self._mock_games:
            if g["id"] == game_id:
                return g
        return None

    # Mock player layer. The launch providers override this with real
    # player-statistics mapping; hit rates stay computed from the
    # last-10 log against the current line, exactly as the mock does.
    def players_for_game(self, game_id):
        return [p for p in self._mock_players if p["game_id"] == game_id]

    def player(self, slug):
        for p in self._mock_players:
            if p["slug"] == slug:
                return p
        return None

    def featured_props(self):
        out = []
        for p in self._mock_players:
            for prop in p["props"]:
                if prop.get("featured"):
                    out.append({"slug": p["slug"], "name": p["name"],
                                "team_abbr": p["team_abbr"],
                                "game_id": p["game_id"],
                                "matchup": p["matchup"], **prop})
        return out

    def props_board(self, limit=40):
        """The player props hit-rate board (mock path): every
        fixture player's props, ranked by hit rate."""
        return _board_sort(_board_entries(self._mock_players))[:limit]

    def props_teams(self):
        """Team picker groups (mock path): teams with at least
        one prop-carrying player today."""
        return [g for g in _team_groups(self._mock_players)
                if any(p.get("props") for p in g["players"])]

    def team_players(self, league, abbr):
        """One team's props group, or None when the team has no
        built players in that league today."""
        for g in _team_groups(self._mock_players):
            if g["league"] == league and g["team_abbr"] == abbr:
                return g
        return None

    def pregame(self, game_id):
        """Mock pre-game windows, built from the fixture players'
        last-10 logs. The fixtures carry no team results (their
        schedules list dates and opponents but no scores), so team
        scoring windows are omitted in fixture mode — the same
        omit-don't-invent rule as production. Season averages come
        from each fixture player's declared season dict; the
        fixtures carry no season games-played count, so gp is None
        on that one window here (production always has a real one).
        Real providers override this via RealProviderMixin."""
        game = self.game(game_id)
        players = [p for p in self._mock_players
                   if p["game_id"] == game_id]
        if game is None or not players:
            return None
        labels = FB_LEADER_LABELS if self.sport == "football" \
            else BB_LEADER_LABELS
        teams = []
        for side in ("away", "home"):
            abbr = game[f"{side}_abbr"]
            leaders = []
            for p in players:
                if p["team_abbr"] != abbr:
                    continue
                log = [{"stats": _with_td(r["stats"])}
                       for r in p["log"]]
                windows = player_windows(log, None, labels)
                season_avgs = {label: p["season"].get(label)
                               for label in labels}
                if any(v is not None for v in season_avgs.values()):
                    windows["season"] = {"gp": None,
                                          "avgs": season_avgs}
                leaders.append({
                    "name": p["name"], "position": p["position"],
                    "slug": p.get("slug"),
                    "windows": windows,
                    "window_rows": window_rows(windows),
                    "_rank": _avg_total(windows["last10"]),
                })
            leaders.sort(key=lambda p: -p["_rank"])
            for p in leaders:
                p.pop("_rank", None)
            teams.append({"side": side, "team": game[side],
                          "abbr": abbr, "leaders": leaders[:4],
                          "team_windows": None})
        return _pregame_shell(game, self.sport, teams)

    # Hawk's Edge light scoring windows: the mock base has no
    # team results to score from (see pregame above), so every
    # surface reads as no window. RealProviderMixin overrides.
    def scoring_window(self, game_id):
        return None

    def scoring_window_cached(self, game_id):
        return None

    def scoring_window_kick(self, game_id):
        return None

    def pregame_cached(self, game_id):
        return None


# ---------------------------------------------------------------------------
# Real-data providers for the two launch families. apisports.py owns the
# HTTP client, cache, budget guard, snapshots, and response mapping;
# these classes own the per-league fetch strategy and the fallback
# policy: any failed call leaves that league on its mock slate, and no
# exception ever escapes into the app.
# ---------------------------------------------------------------------------

def _af_rank(statline):
    """Key-player ranking for a football box-score line."""
    return (statline.get("Pass Yds", 0) + statline.get("Rush Yds", 0)
            + statline.get("Rec Yds", 0) + statline.get("Rec", 0) * 8)


def _ensure_featured(players):
    """Pregame builds filter out players whose history cannot
    support a prop, which can take a side's featured (rank-0)
    player with it. If no surviving prop is featured, feature
    the first surviving player's first prop — the board's one
    highlighted card per game, as the live path marks it."""
    if players and not any(prop.get("featured")
                           for p in players for prop in p["props"]):
        players[0]["props"][0]["featured"] = True


def _fmt_count(v):
    return f"{v:g}"


def _af_live_row(entry, line):
    """One Live Player Stats row from a normalized box-score line:
    the three yardage numbers as display strings, with the volume
    detail (Cmp/Att, carries, receptions/targets, TDs) as a small
    sub-line per column. Returns None for a player with no offensive
    involvement at all. The _-prefixed keys are sort keys only."""
    player = entry.get("player") or {}
    name = player.get("name")
    if not name:
        return None
    pass_att = line.get("Pass Att") or 0
    carries = line.get("Carries") or 0
    targets = line.get("Targets") or 0
    rec = line.get("Rec") or 0
    if not (pass_att or carries or targets or rec
            or line.get("Pass Yds") or line.get("Rush Yds")
            or line.get("Rec Yds")):
        return None

    def td_bit(v):
        return f"{_fmt_count(v)} TD" if v else ""

    pass_bits = []
    if pass_att or "Cmp" in line:
        pass_bits.append(
            f"{_fmt_count(line.get('Cmp') or 0)}/{_fmt_count(pass_att)}")
    pass_bits.append(td_bit(line.get("Pass TD")))
    rush_bits = [f"{_fmt_count(carries)} car" if carries else "",
                 td_bit(line.get("Rush TD"))]
    rec_bits = [f"{_fmt_count(rec)} rec" if rec else "",
                f"{_fmt_count(targets)} tgt" if targets else "",
                td_bit(line.get("Rec TD"))]
    return {
        "name": name,
        "position": apisports.af_player_position(line, entry),
        "pass": _fmt_count(line["Pass Yds"]) if "Pass Yds" in line else None,
        "pass_sub": " · ".join(b for b in pass_bits if b),
        "rush": _fmt_count(line["Rush Yds"]) if "Rush Yds" in line else None,
        "rush_sub": " · ".join(b for b in rush_bits if b),
        "rec": _fmt_count(line["Rec Yds"]) if "Rec Yds" in line else None,
        "rec_sub": " · ".join(b for b in rec_bits if b),
        "_pass_att": pass_att,
        "_pass_yds": line.get("Pass Yds") or 0,
        "_rush_yds": line.get("Rush Yds") or 0,
        "_rec_yds": line.get("Rec Yds") or 0,
    }


def _af_entry_date(raw):
    """'Dec 6'-style date from an AF game object or player entry."""
    game = raw.get("game") or raw
    date = game.get("date") or {}
    ts = date.get("timestamp") if isinstance(date, dict) else None
    if ts:
        return datetime.fromtimestamp(ts, tz=apisports.DENVER).strftime("%b %-d")
    text = date.get("date") if isinstance(date, dict) else None
    if text:
        try:
            return datetime.fromisoformat(str(text)).strftime("%b %-d")
        except ValueError:
            return ""
    return ""


def _af_opp(raw_game, team_id):
    """"vs XXX" / "@ XXX" for a team in an AF game payload."""
    teams = raw_game.get("teams") or {}
    home_t, away_t = teams.get("home") or {}, teams.get("away") or {}
    if team_id == home_t.get("id"):
        return f"vs {apisports.team_abbr(away_t, apisports.NFL_CODES)}"
    if team_id == away_t.get("id"):
        return f"@ {apisports.team_abbr(home_t, apisports.NFL_CODES)}"
    return ""


def _player_dict(slug, name, team, abbr, sport, league, position, game,
                 season, log, props, column_order):
    return {
        "slug": slug, "name": name, "team": team, "team_abbr": abbr,
        "sport": sport, "league": league, "position": position,
        "game_id": game["id"],
        "matchup": f"{game['away_abbr']} @ {game['home_abbr']}",
        "season": season,
        "log_columns": [c for c in column_order
                        if any(c in row["stats"] for row in log)],
        "log": log, "props": props,
    }


# Shared fetch pool for the game page's independent upstream calls.
# A cold game page used to run them one after another on the
# request thread — per-player history chains, per-team form
# crawls, box-score crawls — and added up to 20-30 seconds
# (Dec 12, 2026). They are independent, so they run here instead;
# results come back in input order and exceptions propagate
# exactly as the serial code's did. Pool tasks never wait on
# other pool tasks beyond one level (a build waiting on its
# box-score fetches, whose fetches wait on nothing), and the
# client's per-key locks keep twin requests for the same call
# from paying twice.
_FETCH_POOL = ThreadPoolExecutor(max_workers=12,
                                 thread_name_prefix="aobe-fetch")
_POOL_LOCAL = threading.local()


def _submit_fetch(fn, *args):
    """Submit one fetch build to the shared pool, depth-marked.

    Dec 23, 2026 (round 4): _parallel_map's anti-deadlock
    guard runs a fan-out inline when the caller is already
    inside a pool task (depth >= 1) — but it can only see
    callers that entered through _parallel_map's own run()
    wrapper. The layer builders (_enrich's parts, players,
    pregame, scoring windows) submitted with raw
    _FETCH_POOL.submit, which never sets the marker, so a
    pool worker running an aggregation build entered
    _parallel_map at depth 0, fanned its sub-fetches out to
    the same pool and blocked on them. When a warm storm put
    enough workers inside blocking fan-outs at once, every
    worker was a parent waiting on children that could never
    get a worker, and the pool seized for the life of the
    process — game stats, player builds and every other
    pool-fed layer silently stopped while the request-thread
    paths (slate, scores, Edge) stayed healthy. Every fetch
    build now goes through here, so a fan-out inside any pool
    task runs inline on the task's own thread and the wait
    graph stays acyclic."""
    def run(*a):
        _POOL_LOCAL.depth = getattr(_POOL_LOCAL, "depth", 0) + 1
        try:
            return fn(*a)
        finally:
            _POOL_LOCAL.depth -= 1
    return _FETCH_POOL.submit(run, *args)


def _parallel_map(fn, items):
    """fn over items on the shared fetch pool, results in input
    order. One item runs inline — no pool hop for the common
    single-fetch case.

    A map called from INSIDE a pool task that itself fanned out
    (depth >= 1) also runs inline. Without that cap the fan-out
    nests — a players build's per-player jobs each fan out their
    own history crawl — and once every pool worker is a parent
    waiting on children queued behind it, nothing ever runs
    again: the Dec 15, 2026 starvation deadlock, which froze
    the caches mid-build whenever the warmer, a click and the
    Edge warm landed together. Inline at depth >= 1 keeps the
    top level parallel (the level that matters for speed) and
    makes the wait graph acyclic: a waiting parent's children
    are either running or queued behind tasks that never wait
    on the queue."""
    items = list(items)
    if len(items) <= 1:
        return [fn(item) for item in items]
    if getattr(_POOL_LOCAL, "depth", 0) >= 1:
        return [fn(item) for item in items]

    def run(item):
        _POOL_LOCAL.depth = getattr(_POOL_LOCAL, "depth", 0) + 1
        try:
            return fn(item)
        finally:
            _POOL_LOCAL.depth -= 1

    return list(_FETCH_POOL.map(run, items))


def _twin_refused(client, path, lane=""):
    """True when a param-spelling fallback call (the "game" twin
    of an "id" ask, in the raw box-score / team-stats helpers)
    would only buy a second refusal: the path's last failure
    inside the window was the vendor's per-minute rate limit.
    The twin exists for a wrong param guess on a healthy vendor,
    whose refusal is a validation error — never a rate limit —
    so the twin still fires then; under a rate limit it doubles
    the burn and the breaker strikes at exactly the wrong
    moment (Dec 22, 2026). Duck-typed stub clients (tests,
    tooling) may not carry the probe: for them the twin always
    fires, exactly as before this fix."""
    fn = getattr(client, "_ratelimited_recently", None)
    if fn is None:
        return False
    try:
        return bool(fn(path, lane=lane))
    except TypeError:
        # A client from before the laned breakers: ask it the
        # old way rather than treating it as never-refused.
        try:
            return bool(fn(path))
        except Exception:
            return False
    except Exception:
        return False


def _get_laned(client, path, params, ttl, neg_ttl, lane,
               empty_neg_ttl=0):
    """client.get() on a breaker lane (Dec 22, 2026 spiral fix),
    for clients that carry the lane parameter. Duck-typed stub
    clients (tests, tooling) whose get() predates lanes are
    called exactly as before — the same tolerance _twin_refused
    has always shown the probe it consults. empty_neg_ttl
    (landing fix) rides the same pass-through: a client too old
    to know it falls back to the pre-landing call shape."""
    try:
        return client.get(path, params, ttl=ttl,
                          neg_ttl=neg_ttl, lane=lane,
                          empty_neg_ttl=empty_neg_ttl)
    except TypeError:
        return client.get(path, params, ttl=ttl, neg_ttl=neg_ttl)


def _shell_serves_stats(built):
    """True when a pregame shell carries any of the stats the
    game page renders from it: the team-scoring windows
    (team_form) or a team's player leaders. F3 (Dec 22, 2026):
    health's page-truth test for the shell block — a shell with
    neither is an empty build, not a landing."""
    if not built:
        return False
    if built.get("team_form"):
        return True
    return any(t.get("has_leaders") or t.get("leaders")
               for t in built.get("teams") or [])


def _serve_stale_age(client, path, params):
    """The age (seconds) of the data behind one exact ask when
    the client served it STALE — its last-good cache entry under
    the degraded-mode rule (Dec 22, 2026 safeguards) — or None
    when the answer was fresh or there is no entry. Duck-typed
    like _twin_refused: stub clients without entry_state read
    as fresh, exactly as before this layer existed."""
    fn = getattr(client, "entry_state", None)
    if fn is None:
        return None
    try:
        st = fn(path, params)
    except Exception:
        return None
    if st and st.get("stale"):
        return st.get("age_s")
    return None


def _entry_belongs_to_team(entry, teams_row, team_id):
    """True when a box-score entry belongs to team_id in this game.
    By team id first. When the entry's team id matches NEITHER side
    of the game — the feed keys some payloads by a different team id
    than its schedule uses (Dec 15, 2026: Buffalo's form and scores
    answered under the schedule id while its player statistics did
    not join) — the entry still belongs when the name the feed
    prints on it equals this team's name in the game row exactly
    (normalized) and the entry is not carrying the opponent's id.
    A name is the feed's own join key, never a guess."""
    et = entry.get("team") or {}
    if et.get("id") == team_id:
        return True
    home = (teams_row or {}).get("home") or {}
    away = (teams_row or {}).get("away") or {}
    if team_id == home.get("id"):
        mine, opp = home, away
    elif team_id == away.get("id"):
        mine, opp = away, home
    else:
        return False
    if et.get("id") is not None and et.get("id") == opp.get("id"):
        return False
    return bool(mine.get("name")) and apisports.norm_team_name(
        et.get("name")) == apisports.norm_team_name(mine.get("name"))


def _entry_side(entry, game, meta):
    """'away'/'home'/None for one of THIS game's box-score entries:
    by team id first, then by the name the feed prints on the entry
    against the game's own team names. An entry whose id matches
    neither side and whose name matches neither team is dropped —
    never assigned by guess."""
    et = entry.get("team") or {}
    if et.get("id") == meta["away_id"]:
        return "away"
    if et.get("id") == meta["home_id"]:
        return "home"
    name = apisports.norm_team_name(et.get("name"))
    if name and name == apisports.norm_team_name(game["away"]):
        return "away"
    if name and name == apisports.norm_team_name(game["home"]):
        return "home"
    return None


def _finals_fingerprint(teams_row, stamp):
    """Identity of one finished game for dedupe: the two team ids
    and the calendar day. The team+season /games answer can carry
    the same game registered more than once (multiple league
    entries); counting every registration inflates games played
    and poisons the box-score crawl window (Dec 15, 2026: one
    team's form showed 23 games in a 13-game season)."""
    home = (teams_row or {}).get("home") or {}
    away = (teams_row or {}).get("away") or {}
    day = None
    if stamp:
        try:
            day = datetime.fromtimestamp(
                int(stamp), apisports.DENVER).date().isoformat()
        except (TypeError, ValueError, OverflowError, OSError):
            day = None
    return (home.get("id"), away.get("id"), day)


def _finals_identity(teams_row, scores_row, stamp, team_id):
    """Real-world identity parts of one finished game in a team's
    own /games answer, for duplicate detection that survives the
    feed's variant team records.

    The id fingerprint above misses live duplicates: the feed can
    register the same game a second time under DIFFERENT team
    records (Dec 15, 2026, Buffalo: the feed holds both "Buffalo"
    and "Buffalo State" entries, and the duplicate registrations
    carry ids the fingerprint has never seen, so a 13-game season
    counted 23). What identifies a game in the real world is when
    it was played, who the opponent was, and what the score was —
    so the parts are: the calendar day, the opponent's ids and
    printed names (either may vary between registrations; both
    are kept), and the score line from the queried team's side
    (points for/against) when that side can be told, else the
    unordered totals. When the queried team's own record is the
    variant in a registration, neither side is its id — then both
    sides are opponent candidates and the score line stays
    unordered; the registration is still recognizably the same
    game by day plus either side's record or the shared score."""
    teams_row = teams_row or {}
    scores_row = scores_row or {}
    home = teams_row.get("home") or {}
    away = teams_row.get("away") or {}
    home_total = apisports._int(
        (scores_row.get("home") or {}).get("total"))
    away_total = apisports._int(
        (scores_row.get("away") or {}).get("total"))
    day = None
    if stamp:
        try:
            day = datetime.fromtimestamp(
                int(stamp), apisports.DENVER).date().isoformat()
        except (TypeError, ValueError, OverflowError, OSError):
            day = None
    pf = pa = None
    if team_id is not None and home.get("id") == team_id:
        pf, pa, opp = home_total, away_total, (away,)
    elif team_id is not None and away.get("id") == team_id:
        pf, pa, opp = away_total, home_total, (home,)
    else:
        opp = (home, away)
    opp_ids = {t.get("id") for t in opp if t.get("id") is not None}
    opp_names = {n for n in
                 (apisports.norm_team_name(t.get("name")) for t in opp)
                 if n}
    totals = None
    if home_total is not None and away_total is not None:
        totals = (min(home_total, away_total),
                  max(home_total, away_total))
    return {"day": day, "opp_ids": opp_ids, "opp_names": opp_names,
            "pf": pf, "pa": pa, "totals": totals}


def _same_real_game(a, b):
    """True when two finals in ONE team's /games answer are the
    same real game registered twice. A team plays one game a day,
    so the day must agree; within the day, the registrations are
    the same game when the opponent's record agrees on either key
    the feed gives (id or printed name) or the score line agrees
    (oriented by the queried team when both sides could be told,
    unordered totals otherwise). When nothing can corroborate —
    no day, a different opponent on every key and a different or
    missing score — the rows are kept apart: merging on a guess
    would erase a real game, the same lie in the other direction."""
    if not a["day"] or a["day"] != b["day"]:
        return False
    if a["opp_ids"] & b["opp_ids"] or a["opp_names"] & b["opp_names"]:
        return True
    if a["pf"] is not None and b["pf"] is not None:
        return (a["pf"], a["pa"]) == (b["pf"], b["pa"])
    return a["totals"] is not None and a["totals"] == b["totals"]


def _drop_duplicate_finals(rows, identities):
    """rows minus duplicate registrations of a game already kept
    (first registration wins — the same determinism the id
    fingerprint had)."""
    kept_rows, kept = [], []
    for row, ident in zip(rows, identities):
        if any(_same_real_game(ident, k) for k in kept):
            continue
        kept_rows.append(row)
        kept.append(ident)
    return kept_rows


def _group_duplicate_finals(rows, identities):
    """The same dedupe as _drop_duplicate_finals, but keeping the
    registrations together: a list of groups, one per real game,
    each group holding every registration of that game in answer
    order (the kept registration first). The form builders need
    the twins: a game is corroborated by ANY of its registrations'
    box scores, not just the kept one's."""
    groups, kept = [], []
    for row, ident in zip(rows, identities):
        for group, k in zip(groups, kept):
            if _same_real_game(ident, k):
                group.append(row)
                break
        else:
            groups.append([row])
            kept.append(ident)
    return groups


def _finals_group_result(rows, team_id, team_name=None):
    """(points_for, points_against) for one real game from the
    first of its registrations that attributes to the team (feed
    id, else printed name — see _finals_side), or None when no
    registration carries a usable score for the team."""
    for r in rows:
        scores = r.get("scores") or {}
        home_total = apisports._int(
            (scores.get("home") or {}).get("total"))
        away_total = apisports._int(
            (scores.get("away") or {}).get("total"))
        if home_total is None or away_total is None:
            continue
        side = _finals_side(r.get("teams"), team_id, team_name)
        if side == "home":
            return (home_total, away_total)
        if side == "away":
            return (away_total, home_total)
    return None


def _finals_side(teams_row, team_id, team_name=None):
    """Which side of a finals row is the queried team: "home",
    "away", or None. By feed id first, then by the name the feed
    prints on the row — the same join the game-stats mapper uses,
    because the feed does not always register a team's games under
    the id the schedule used (Dec 15, 2026). A row whose sides
    match neither is not attributed on a guess."""
    teams_row = teams_row or {}
    home = teams_row.get("home") or {}
    away = teams_row.get("away") or {}
    if team_id is not None:
        if home.get("id") == team_id:
            return "home"
        if away.get("id") == team_id:
            return "away"
    if team_name:
        want = apisports.norm_team_name(team_name)
        if want:
            if apisports.norm_team_name(home.get("name")) == want:
                return "home"
            if apisports.norm_team_name(away.get("name")) == want:
                return "away"
    return None


def _af_verdict_key(team_id, row):
    """Durable-store key for one registration's box verdict: the
    queried team, the game id, both sides' feed ids, and the
    row's own score line. The score line pins the verdict to the
    exact fixture row it was proven on — a verdict can never be
    read back against a different game wearing the same id."""
    teams_row = row.get("teams") or {}
    ids = sorted(str((t or {}).get("id")) for t in
                 (teams_row.get("home"), teams_row.get("away")))
    scores = row.get("scores") or {}
    home_total = apisports._int((scores.get("home") or {}).get("total"))
    away_total = apisports._int((scores.get("away") or {}).get("total"))
    gid = (row.get("game") or {}).get("id")
    return f"{team_id}|{gid}|{','.join(ids)}|{home_total}|{away_total}"


# A real american-football team cannot play more finals in one
# season than this: an NFL team maxes at 21 (17 regular-season
# games plus 4 playoff rounds), a college team at ~16. A /games
# answer longer than this is not one team's season — the feed has
# merged another school's record into this team's (Dec 15, 2026:
# the FBS Buffalo Bulls' 13 finals and the Division III Buffalo
# State Bengals' 10 share one team record, 23 finals, every row
# stamped with the same league id, so neither the identity
# dedupe nor the competition-scoped crawl can separate them).
# What separates them is the player box scores: the real games
# carry entries joining the teams in the row, the merged
# school's games carry empty boxes (verified on the live feed,
# game by game: 13 boxes with entries joining the team, 10 boxes
# with zero entries, no exceptions). The box-evidence filter in
# _af_team_form arms only past this count, and stands only when
# what survives is itself a plausible season — at least
# _AF_MIN_KEPT_FINALS games and at most this count again —
# otherwise the unfiltered answer stands, exactly as before.
_AF_MAX_PLAUSIBLE_FINALS = 22
_AF_MIN_KEPT_FINALS = 8

# The merged record's NAME (Dec 15, 2026): the feed calls team
# record 141 "Buffalo State" — the Division III school's name —
# but the same record carries the University at Buffalo Bulls'
# FBS games (the North Texas bowl game among them), and showing
# the Bengals' name over a Bulls game is simply wrong (the owner
# caught it on the live site). The record is never renamed; the
# DISPLAY name for one of its games is chosen by the game's own
# tier evidence, the same evidence the box filter above trusts:
# a betting line on the game, or a box score whose entries join
# either side of the row, marks a Bulls game and displays
# "Buffalo". A game with neither — no line, a silent box — is a
# true Bengals game and keeps the feed's name. No other team
# record is touched, and the feed's own name remains the join
# key for feed payloads (see _feed_team_name).
_MERGED_RECORD_ID = 141
_MERGED_FEED_NAME = "Buffalo State"
_MERGED_DISPLAY_NAME = "Buffalo"


def _team_games_answer(client, team_id, season, league_id, has_final):
    """The /games answer a team's form crawl builds from.

    Competition scope (Dec 15, 2026): a team record in this feed
    can span competitions. The record behind the Buffalo bowl
    fixture carries the FBS Bulls' 13 games AND the Division III
    Buffalo State Bengals' 10 games, and the unscoped answer
    returns them all — the live page read Season GP 23 (18.6 for
    / 34.3 against) with the Bengals' scores (their real 2026
    results: 112 points for, 500 against over 10 games) filling
    the Last 10 / Last 5 windows, byte-identical across three
    deploys, because the slab is recomputed from the same answer
    every build. The foreign games' box scores are EMPTY in the
    statistics path (the leaders crawl walks past them and lands
    on the real games), so no box-score evidence can separate
    them: no entry joins the team, and no entry joins neither
    side either — the positive-evidence exclusion can never
    fire. What separates them is the feed's own attribution:
    the schedule it gives for this team IN the fixture's
    competition. When the fixture's league is known, ask for
    that scoped schedule and build from it. Fall back to the
    unscoped answer when the scoped one yields no finals — a
    wrong league guess must never blank a team's windows.
    has_final(row) is the caller's finished-game test, so the
    fallback triggers on a scoped answer that holds no finished
    game, not merely a non-empty one."""
    if league_id is not None:
        scoped = client.get("/games", {"team": team_id,
                                       "season": season,
                                       "league": league_id},
                            ttl=TTL_PLAYERS)
        if any(has_final(r) for r in scoped or []):
            return scoped
    return client.get("/games", {"team": team_id,
                                 "season": season},
                      ttl=TTL_PLAYERS)


def _row_league_matches(row, league_id):
    """True unless the row's own league stamp names a different
    competition than the fixture's. The stamp is the feed
    speaking about its own row — positive evidence, not a guess.
    A row carrying no stamp is given the benefit of the doubt:
    the absence of a stamp is not evidence of anything."""
    if league_id is None:
        return True
    stamp = (row.get("league") or {}).get("id")
    return stamp is None or stamp == league_id


class RealProviderMixin:
    """Real-feed behavior shared by the launch providers.

    The slate is the source of truth: todays_games() builds it from the
    API (per-league mock fallback on failure), game() resolves from it
    and enriches the entry in place (team stats, odds -> line
    snapshots, injuries), and the player layer builds lazily per game
    and registers players by slug for their pages. Enrichment parts
    refresh on their own TTLs (see apisports.py); the client underneath
    enforces the daily request budget.
    """

    # A page never waits longer than this for a data layer: whatever
    # is not ready in time is served stale (or empty) while the fetch
    # finishes behind the scenes and fills the caches (Dec 13, 2026 —
    # game pages hung 25s+ when the feeds answered slowly).
    ENRICH_WAIT_S = 2.0
    # A submitted enrich part that has not finished inside
    # this window is treated as wedged and evicted (round 4).
    ENRICH_INFLIGHT_EVICT_S = 300
    LAYER_WAIT_S = 2.0
    # An EMPTY player build (a crawl that failed or raced a
    # rate limit) is cached only this long, not the full player
    # TTL: before Dec 16, 2026 a failed pass froze a live game's
    # props layer empty for 15 minutes at a time, and the /props
    # board — which reads only these caches — never recovered
    # during the evening slate.
    EMPTY_PLAYER_TTL_S = 120
    # A FAILED team-stats fetch is retried after this long, not
    # after the part's full cadence (Dec 22, 2026 safeguards —
    # the finals gap): the enrich mark used to be stamped in
    # full even when the fetch landed nothing, so one refusal
    # inside a breaker window froze a final's grid for the whole
    # 900s non-live cadence while live games (120s cadence)
    # healed in minutes — exactly the split seen live that
    # evening, live grids back, finals grids still bare. A
    # landed fetch keeps its full cadence; only the failure
    # mark is backdated, and only by the difference.
    STATS_FAIL_RETRY_S = 120
    # Persistence layer (Dec 22, 2026): how long a durable-store
    # MISS for one game is trusted before the store is asked
    # again (see _stats_store_get). Hits are trusted for the
    # life of the process — the write-through refreshes them —
    # so this only bounds how stale a "never landed" answer can
    # be for a game another surface lands in the meantime.
    _STATS_STORE_MISS_TTL = 120
    # Statpad transition (Dec 22, 2026): how long a Statpad
    # miss for one game is trusted before Statpad is asked
    # again. The gap-filler only fires when API-Sports came
    # back empty, and the enrich failure cadence retries the
    # primary every STATS_FAIL_RETRY_S — without this cache a
    # game Statpad cannot describe (no match, no box score)
    # would be re-asked on every retry and burn the free
    # tier's small monthly budget on a drought night. Five
    # minutes bounds the waste; a game that Statpad starts
    # describing mid-drought is picked up within one cache
    # life, and Statpad's own list/box caches absorb the
    # rest (see statpad.py).
    _STATPAD_NEG_TTL = 300
    # A pregame build whose team form was decided while some games
    # were unprobed (failed fetches) is provisional: it is cached
    # for this long, not the full player TTL, so the next look
    # re-checks instead of freezing a partial season on the page.
    DEGRADED_TTL_S = 60
    # The warmer stops spending once a client's request count for
    # the vendor day reaches this ceiling, reserving the rest of
    # the day's quota (DAILY_BUDGET = 7,000 of the vendor's 7,500)
    # for the slate polls and on-demand page builds that keep the
    # boards alive. Added Dec 16, 2026: the warmer is a
    # convenience — a warm click — while the slate is the site;
    # last night the warm crawl plus three deploy restarts ate
    # the day and the boards stood empty the next morning.
    WARM_BUDGET_CEILING = 5500
    # API-Basketball is on the Ultra plan (Dec 16, 2026), so its
    # warmer ceiling scales with the plan: a 100+-game college
    # Saturday needs far more than 5,500 warm requests to fill the
    # boards, and the 70,000-request daily guard still caps the day.
    BASKETBALL_WARM_BUDGET_CEILING = 50000

    def _init_real(self):
        self._clients = {}
        self._slate = None
        self._slate_at = 0.0
        self._meta = {}
        self._enrich_at = {}
        self._player_cache = {}
        self._player_registry = {}
        self._pregame_cache = {}
        self._pregame_ttl = {}      # game id -> cache seconds for the
        #                             stored pregame build (a build
        #                             whose corroboration was degraded
        #                             by failed fetches earns a short
        #                             one — see _fetch_pregame)
        self._pregame_degraded = {}  # game id -> True when the last
        #                             build's team form was decided
        #                             while some games were unprobed
        self._af_form_degraded = {}  # team id -> same, per team form
        self._warm_seen = {}    # game id -> epoch of last warm build
        self._warm_busy = False
        self._finals_warm_busy = False  # the lightweight finals
        #                             stats pass has its own latch
        #                             (Dec 22, 2026 spiral fix —
        #                             see _maybe_warm_finals)
        self._warm_since = 0.0  # when the running warm pass began
        self._warm_latch_log_at = 0.0  # stuck-latch log throttle
        self._warm_lock = threading.Lock()
        self._enrich_inflight = {}   # (game id, part) -> (future, epoch out)
        self._players_inflight = set()  # game ids, props build out
        self._pregame_inflight = set()  # game ids, pregame build out
        self._scoring_cache = {}    # game id -> (epoch, window|None):
        #                             the Hawk's Edge light season
        #                             scoring windows (see
        #                             scoring_window) — built from a
        #                             results-only team form, never
        #                             the full pregame crawl
        self._scoring_ttl = {}      # game id -> cache seconds for
        #                             the stored scoring build
        self._scoring_degraded = {}  # game id -> True when the last
        #                             scoring build's team form was
        #                             decided on unprobed games
        self._scoring_inflight = set()  # game ids, scoring build out
        # Safeguard layer (Dec 22, 2026): game-stats bookkeeping.
        # _stats_ok_at maps a game status ("live" / "final" /
        # "upcoming") to the epoch stats last LANDED for a game
        # of that class in this process — the finals class is
        # tracked apart from live on purpose: on Dec 22 the live
        # path healed minutes after the rate-limit fix while
        # finals pages stood empty, and a single blended stamp
        # would have called the surface healthy. _stats_serve
        # maps a game id to the age (seconds) of the stats data
        # its last fetch was served from when that data was
        # STALE (the client's last-good entry under the
        # degraded-mode rule), else None; _enrich pops it to
        # label the page honestly.
        self._stats_ok_at = {}
        self._stats_serve = {}
        # F3 (Dec 22, 2026): the PAGE-truth landing clock.
        # _stats_ok_at above tracks only the glance grid
        # (_fetch_stats). A game page serves three stats-bearing
        # blocks — the grid, the pregame shell (team scoring
        # windows + player leaders) and the box-score player
        # lines — and on Dec 22 evening the shells and lines
        # were landing while the grid path was spiralling, so
        # health read "empty" for 46 minutes over pages that
        # visibly carried numbers. _page_stats_ok_at stamps a
        # class whenever ANY of the page's stats blocks lands
        # for a game of that class, and health reads it beside
        # the grid clock: grid bare + page blocks landing is
        # degraded, never "empty".
        self._page_stats_ok_at = {}
        # Landing fix (Dec 22, 2026): the SHAPE of the last
        # team-statistics answer per game id — row count, the
        # team ids its rows carry, the flattened stat keys per
        # side, whether the mapper produced labels. Written by
        # _note_stats_shape on every _fetch_stats, read by the
        # admin probe: the instrument that separates "the vendor
        # is answering empty" from "the vendor answers in a
        # shape the (UNVERIFIED) mappers cannot read", the two
        # suspects the Dec 22 evening spiral left standing.
        self._stats_shape = {}
        # Dec 25, 2026 (pipe fix, diagnosis 4e): per-game
        # throttle stamps for the never-landed log line in
        # _enrich — a game whose grid is bare AND which has
        # no durable-store row says so at most once per
        # throttle window, so a bare page can be proven a
        # never-landed game from the log alone.
        self._zero_stats_log_at = {}
        # Persistence layer (Dec 22, 2026): per-game cache of
        # durable-store lookups for team stats — game id ->
        # (row, checked_at), row being stats_store.load()'s
        # (payload, landed_at, is_final) or None. A landed row
        # is cached for the life of the process (the
        # write-through below refreshes it on every landing);
        # a miss is re-checked at most once per
        # _STATS_STORE_MISS_TTL so a game that lands later —
        # here or on another surface — is picked up without a
        # store read on every enrich. The store itself is
        # stats_store.py: additive cover only, and every one
        # of its failures reads as "no row", which is exactly
        # the pre-store behavior.
        self._stats_store_cache = {}
        # Dec 23, 2026 (round 5): game id -> epoch this process
        # first saw the game as final. The durable-store
        # shortcut in _enrich uses it to age a landed-while-live
        # row into final-grade cover (see there).
        self._final_seen_at = {}
        # Statpad transition (Dec 22, 2026): the co-source's
        # bookkeeping. _statpad_neg: game id -> epoch of the
        # last Statpad miss (see _STATPAD_NEG_TTL).
        # _stats_source_pending: game id -> the feed whose
        # landing is in flight ("statpad"), popped by _enrich
        # when the landing is applied so the page can label
        # the source and the write-through can record it.
        # _stats_source_cache: game id -> the source the
        # durable store recorded for its row, so a store serve
        # labels its source too. Sources ride BESIDE the
        # payload, never inside it: the grid's labels are the
        # payload's keys, and a bookkeeping key would render
        # as a bogus stat row.
        self._statpad_neg = {}
        self._stats_source_pending = {}
        self._stats_source_cache = {}
        self._slate_building = False
        self._slate_lock = threading.Lock()
        self._fixtures = {}     # game id -> (game dict, meta) for
        #                             upcoming games, merged from the
        #                             slate builds and the durable
        #                             fixtures store (Tonight board,
        #                             Dec 16, 2026)
        self._fixtures_loaded = False  # durable rows read this process
        self._fixtures_refresh_at = 0.0  # epoch of last fixture crawl

    def _client(self, name, base):
        if name not in self._clients:
            daily_budget = apisports.DAILY_BUDGET
            warm_ceiling = self.WARM_BUDGET_CEILING
            if name == "basketball":
                # Ultra plan (Dec 16, 2026): 75,000 vendor requests
                # a day. The Pro-sized guard and warmer ceiling
                # would starve the basketball boards exactly as if
                # the plan had never been upgraded.
                daily_budget = apisports.BASKETBALL_DAILY_BUDGET
                warm_ceiling = self.BASKETBALL_WARM_BUDGET_CEILING
            self._clients[name] = apisports.ApiSportsClient(
                name, base, self.api_key, daily_budget=daily_budget,
                warm_ceiling=warm_ceiling)
        return self._clients[name]

    # -- hooks, implemented per family --------------------------------
    def _fetch_slate(self, date_iso=None):
        raise NotImplementedError

    def _fetch_stats(self, game, meta):
        return None

    def _fetch_lines(self, game, meta, ttl=TTL_ODDS):
        return None, None

    def _fetch_injuries(self, game, meta):
        return []

    def _fetch_live_players(self, game, meta):
        return None

    def _fetch_players(self, game, meta):
        return []

    # -- slate ---------------------------------------------------------
    def _slate_ttl(self):
        if self._slate:
            live = {g["league"] for g in self._slate
                    if g["status"] == "live"}
            if live:
                return apisports.live_slate_ttl(len(live))
        return TTL_SLATE

    def _prev_live_leagues(self):
        """Leagues with a game in progress in the slate being
        replaced, or None before the first build. _fetch_slate
        runs while self._slate still holds the previous slate."""
        if self._slate is None:
            return None
        return {g["league"] for g in self._slate
                if g["status"] == "live"}

    def _league_ttl(self, league_name):
        """Upstream cache TTL for one league's /games fetch. Only
        a league with a game actually in progress earns the fast
        adaptive live cadence (apisports.live_slate_ttl); a league
        with nothing live rides TTL_SLATE, so idle leagues are
        never polled at live speed. The first build of a process
        has no previous slate to judge by and uses the base live
        TTL once."""
        prev = self._prev_live_leagues()
        if prev is None:
            return TTL_LIVE
        if league_name in prev:
            return apisports.live_slate_ttl(len(prev))
        return TTL_SLATE

    def _ensure_slate(self):
        now = time.time()
        if self._slate is not None:
            if now - self._slate_at < self._slate_ttl():
                return
            # Stale but present: serve the stale slate and rebuild
            # behind the scenes. A click never pays for a rebuild —
            # the serial rebuild chain on the request thread was
            # part of the 25s+ game-page hangs (Dec 13, 2026).
            self._rebuild_slate_async()
            return
        # No slate yet. In the serving app (the warmer opt-in is
        # on), a request thread NEVER builds the slate: kick the
        # build onto a background thread and serve what exists
        # (nothing yet). The keeper (app.py) starts at boot and
        # keeps the build ahead of visitors; this branch is the
        # guarantee for the first hit after a deploy or an idle
        # restart (Dec 15, 2026 — the owner's rule: every page
        # opens in 2 seconds or less, cold or warm).
        if os.environ.get("AOBE_WARM_LIVE") == "1" \
                and self.api_key and not _allow_mock():
            self._rebuild_slate_async()
            return
        # Direct callers (tests, tooling): the first caller builds
        # synchronously — unless a build is already in flight, in
        # which case serve what exists rather than piling a
        # second serial build onto this thread.
        with self._slate_lock:
            if self._slate_building:
                return
            self._slate_building = True
        try:
            self._build_slate(now)
        finally:
            with self._slate_lock:
                self._slate_building = False

    def _rebuild_slate_async(self):
        with self._slate_lock:
            if self._slate_building:
                return
            self._slate_building = True

        def work():
            try:
                self._build_slate(time.time())
            finally:
                with self._slate_lock:
                    self._slate_building = False

        threading.Thread(target=work, daemon=True,
                         name="aobe-slate").start()

    def _build_slate(self, now):
        built = None
        try:
            built = self._fetch_slate()
        except Exception as exc:  # never break the site on a fetch bug
            print(f"[aobe-stats] {self.sport} slate fetch failed: {exc}",
                  flush=True)
            built = None
        if built is None:
            # AOBE Live Sports pipe (Dec 25, 2026): total vendor
            # failure no longer has to mean an empty board. Our
            # own pipe ingests the day's slate + scores into the
            # durable pipe store on its own cadence; when it
            # holds real rows for today, they serve as the slate
            # — real games, real scores, landed by us — with NO
            # vendor meta behind them, so every vendor-bound
            # layer treats them as complete as they are (the
            # _enrich no-meta rule) and their grids stay
            # honestly empty until the vendor returns. The pipe
            # answers only rows it actually stored; an empty
            # store falls through to the empty slate below,
            # exactly as before. The fixture merge / persist
            # steps of the success path are deliberately NOT
            # run for a pipe slate: pipe identities never enter
            # the vendor-keyed fixture store.
            pipe_built = None
            try:
                import pipe as _pipe_mod
                pipe_built = _pipe_mod.fallback_slate(self)
            except Exception:
                pipe_built = None
            if pipe_built is not None:
                old_slate = self._slate
                self._slate, self._meta = pipe_built
                try:
                    self._carry_enrichment(old_slate)
                except Exception:
                    pass
                for g in self._slate:
                    self._apply_snapshots(g)
            # Total fetch failure: serve an EMPTY slate, never the
            # mock games. Fake games on a stats-for-bettors site are
            # worse than no games (Randy's rule, Dec 11, 2026 — a
            # mock Phoenix @ Denver game sat "LIVE" for a day).
            # AOBE_ALLOW_MOCK=1 (local tests only) restores fixtures.
            elif _allow_mock():
                self._slate, self._meta = list(self._mock_games), {}
            else:
                self._slate, self._meta = [], {}
        else:
            old_slate = self._slate
            self._slate, self._meta = built
            self._merge_todays_fixtures()
            # Dec 23, 2026 (round 5): a rebuild installs brand-new
            # game dicts, and until tonight nothing carried the
            # enrichment (stats, live_players) from the old
            # generation into the new one — while the per-game
            # enrich marks that gate re-fetching live on the
            # provider and DID survive. A landing therefore
            # showed for at most one rebuild interval (15–30s
            # while games are live) against a 120s live / 900s
            # final re-fetch cadence: the landing clocks ticked,
            # the durable store filled, and every page and health
            # read sampled the bare majority in between
            # (with_stats 0 all evening beside fresh landings).
            # Carry the enrichment across, and store-serve any
            # live/final dict still bare, before anyone reads
            # this generation.
            try:
                self._carry_enrichment(old_slate)
            except Exception:
                pass
            for g in self._slate:
                self._apply_snapshots(g)
            # AOBE Live Sports pipe (Dec 25, 2026): the pipe
            # polls scores on a shorter cadence than this
            # slate rebuilds, so a fresher pipe row wins for
            # status/scores — never regressing a final, never
            # touching stats or lines, matched on both team
            # names or not at all. The vendor stays the
            # identity source and the fallback; the pipe only
            # freshens what it provably stored. Any surprise
            # in the pipe leaves the vendor slate exactly as
            # built.
            try:
                import pipe as _pipe_mod
                _pipe_mod.overlay_slate(self)
            except Exception:
                pass
            # Tonight board: today's upcoming games join the
            # durable fixtures the moment a slate build lands
            # them, and the throttled crawl behind keeps tomorrow's
            # slate persisted too — so a restart or a spent budget
            # can never blank the home board (Dec 16, 2026).
            self._persist_upcoming(
                [(g, self._meta.get(g["id"])) for g in self._slate
                 if g["status"] == "upcoming"])
            self._refresh_fixtures(now)
        self._slate_at = now
        self._maybe_warm_live()

    def _merge_todays_fixtures(self):
        """Fold today's still-upcoming persisted fixtures into a
        freshly built slate (Dec 24, 2026). The fixture crawl
        persists every upcoming game the vendor reports for
        today and tomorrow; a league whose /games ask later
        fails or is budget-refused — the morning of Dec 24,
        when the API-Sports football budget stood exhausted,
        the NCAAF ask could only be answered by a cache that
        did not hold it, and two bowl games the vendor itself
        had reported the day before vanished from the slate,
        the props due count and every warm queue — must not
        lose games the vendor already told us about. A merged
        fixture is the vendor's own record, never a mock: it
        joins only while its start is still ahead (a started
        game is never relabeled upcoming), only for today's
        Denver date, and only when the fresh build does not
        already carry the game."""
        if not self.api_key or _allow_mock():
            return
        try:
            self._load_fixtures()
        except Exception:
            return
        if not self._fixtures or self._slate is None:
            return
        now = time.time()
        today = apisports.denver_today()
        have = {g.get("id") for g in self._slate}
        slate = list(self._slate)
        meta = dict(self._meta or {})
        merged = []
        for gid, pair in self._fixtures.items():
            if gid in have:
                continue
            try:
                g, m = pair
                ts = float(g.get("start_ts"))
            except (TypeError, ValueError, AttributeError):
                continue
            if m is None or ts <= now:
                continue  # already kicked off: never relabel it
            if datetime.fromtimestamp(
                    ts, tz=apisports.DENVER).date() != today:
                continue  # tomorrow's fixtures wait for their day
            g = dict(g)
            g["status"] = "upcoming"
            slate.append(g)
            meta[gid] = m
            have.add(gid)
            merged.append(gid)
        if merged:
            self._slate, self._meta = slate, meta
            print(f"[aobe-stats] {self.sport} slate: folded "
                  f"{len(merged)} persisted fixture game(s) "
                  f"{merged} into today's slate", flush=True)

    # Keys that ride a carried stats payload: the store marker
    # and stale-age label and the source label must travel with
    # the payload they describe, or the carried grid would read
    # as fresh vendor data.
    _CARRY_STAT_KEYS = ("stats_from_store", "stats_stale_age",
                        "stats_source")

    def _carry_enrichment(self, old_slate):
        """Carry one slate generation's enrichment into the
        generation _build_slate just installed (Dec 23, 2026,
        round 5 — see the call site). For a game whose status
        class is unchanged, a stats payload or player lines the
        old dict carried move to the new dict when the new dict
        lacks them; the enrich marks already say when a fresher
        fetch is due, and that fetch replaces what was carried.
        A dict still bare after the carry — a status change
        (live -> final), or a game this process has never
        enriched — is served from the durable store when a row
        exists, labeled at its true age by the existing store
        serve: last-good cover is the store's whole job, and a
        rebuild must not be able to un-serve it."""
        if not old_slate or not self._slate:
            old_by_id = {}
        else:
            old_by_id = {g.get("id"): g for g in old_slate
                         if isinstance(g, dict)}
        for g in self._slate:
            prev = old_by_id.get(g.get("id"))
            if prev is not None and prev is not g \
                    and prev.get("status") == g.get("status"):
                if not (g.get("stats") or {}).get("away") \
                        and (prev.get("stats") or {}).get("away"):
                    g["stats"] = prev["stats"]
                    for k in self._CARRY_STAT_KEYS:
                        if k in prev:
                            g[k] = prev[k]
                        else:
                            g.pop(k, None)
                if not g.get("live_players") \
                        and prev.get("live_players"):
                    g["live_players"] = prev["live_players"]
                # The summary's scoring plays (soccer
                # scorers, AHL period goals — Dec 30, 2026)
                # ride the same carry as the player lines:
                # a rebuild must not un-serve a landing's
                # scoring block either.
                if not g.get("scoring") \
                        and prev.get("scoring"):
                    g["scoring"] = prev["scoring"]
            if g.get("status") in ("upcoming", "live", "final") \
                    and not (g.get("stats") or {}).get("away"):
                try:
                    row = self._stats_store_get(g["id"])
                except Exception:
                    row = None
                if row is not None:
                    self._serve_stats_from_store(
                        g, row, time.time())

    # -- durable upcoming fixtures (Tonight board) -------------------
    FIXTURE_REFRESH_S = 1800   # the today+tomorrow fixture crawl
    #                            runs at most twice an hour, and only
    #                            while the warmer's budget gate is open

    def _persist_upcoming(self, pairs):
        """Merge (game, meta) pairs into the in-memory fixtures
        and write the whole set through to the durable store.
        Games whose start has passed drop out — a fixture is only
        a promise about a game that has not started."""
        now = time.time()
        changed = False
        for g, m in pairs:
            if g is None or m is None:
                continue
            ts = g.get("start_ts")
            if ts is not None and float(ts) < now - 3600:
                continue
            if self._fixtures.get(g["id"]) != (g, m):
                self._fixtures[g["id"]] = (g, m)
                changed = True
        stale = [gid for gid, (g, _m) in self._fixtures.items()
                 if g.get("start_ts") is not None
                 and float(g["start_ts"]) < now - 86400]
        for gid in stale:
            del self._fixtures[gid]
            changed = True
        if changed:
            apisports.save_fixtures(
                self.sport,
                [{"game": g, "meta": m}
                 for g, m in self._fixtures.values()])

    def _load_fixtures(self):
        """Read the durable fixtures into memory once per process
        (a restart must find tonight's games already here)."""
        if self._fixtures_loaded:
            return
        self._fixtures_loaded = True
        for row in apisports.load_fixtures(self.sport):
            try:
                g, m = row.get("game"), row.get("meta")
            except AttributeError:
                continue
            if g and m and g.get("id") is not None:
                self._fixtures.setdefault(g["id"], (g, m))

    def _refresh_fixtures(self, now):
        """The background fixture crawl: fetch today + tomorrow
        for this family and persist every upcoming game. Serving
        app only (AOBE_WARM_LIVE, like the warmer), throttled, and
        gated by the same daily-budget ceiling as the warmer —
        fixture calls are one /games call per league per day, and
        the client's own budget guard is the hard stop beneath
        that. A failed day (budget spent) simply leaves the last
        persisted fixtures standing."""
        if not self.api_key or _allow_mock():
            return
        if os.environ.get("AOBE_WARM_LIVE") != "1":
            return
        if now - self._fixtures_refresh_at < self.FIXTURE_REFRESH_S:
            return
        if not self._warm_budget_ok():
            return
        self._fixtures_refresh_at = now
        today = apisports.denver_today()
        for offset in (0, 1):
            day = (today + timedelta(days=offset)).isoformat()
            try:
                built = self._fetch_slate(day)
            except Exception as exc:
                print(f"[aobe-stats] {self.sport} fixture fetch "
                      f"failed for {day}: {exc}", flush=True)
                built = None
            if not built:
                continue
            games, meta = built
            self._persist_upcoming(
                [(g, meta.get(g["id"])) for g in games
                 if g["status"] == "upcoming"])

    def upcoming_games(self):
        """Persisted upcoming games for this family (copies, in
        start order) — the Tonight board's source. Pure read of
        memory + the durable store: no fetch, no wait."""
        self._load_fixtures()
        out = [dict(g) for g, _m in self._fixtures.values()
               if g.get("status") == "upcoming"]
        out.sort(key=lambda g: (g.get("start_ts") is None,
                                g.get("start_ts") or 0))
        return out

    # -- live-game detail warmer ------------------------------------
    def _warm_budget_ok(self):
        """True while every API client this provider has opened is
        below the warmer's daily ceiling for that client (its
        warm_ceiling, set at construction; WARM_BUDGET_CEILING when
        the client carries none — basketball's Ultra-plan ceiling
        is BASKETBALL_WARM_BUDGET_CEILING). A client that cannot
        answer counts as fine — the budget guard inside the client
        remains the hard stop."""
        for client in (getattr(self, "_clients", None) or {}).values():
            try:
                ceiling = getattr(client, "warm_ceiling", None)
                if ceiling is None:
                    ceiling = self.WARM_BUDGET_CEILING
                if client.requests_today() >= ceiling:
                    return False
            except Exception:
                pass
        return True

    def _warm_budget_blocker(self):
        """(client name, requests today, warm ceiling) for the
        first client at or over its warm ceiling, or None when
        every client has warm headroom. The naming twin of
        _warm_budget_ok: that one answers the warmer's yes/no,
        this one says WHO is over, so the refusal can be
        logged (Dec 22, 2026 diagnosis — see _maybe_warm_live)."""
        for name, client in (getattr(self, "_clients", None)
                             or {}).items():
            try:
                ceiling = getattr(client, "warm_ceiling", None)
                if ceiling is None:
                    ceiling = self.WARM_BUDGET_CEILING
                used = client.requests_today()
                if used >= ceiling:
                    return (name, used, ceiling)
            except Exception:
                pass
        return None

    # Dec 22, 2026 (diagnosis): per-client throttle stamps
    # for the warm-gate log below.
    _warm_gate_log_at = {}

    def _log_warm_gate(self, blocker):
        name, used, ceiling = blocker
        now = time.time()
        if now - self._warm_gate_log_at.get(name, 0) < 1800:
            return
        self._warm_gate_log_at[name] = now
        print(f"[aobe-stats] PROPS SUPPLY SILENT RISK: warmer "
              f"paused — API-Sports client {name} is at "
              f"{used}/{ceiling} warm requests for the vendor "
              f"day, so prop refreshes and player builds are "
              f"not running; the props board can only refill "
              f"when the vendor day rolls over (00:00 UTC) or "
              f"the ceiling moves", flush=True)

    def _maybe_warm_live(self):
        """Build the game-page detail layers (enrichment, props,
        pre-game windows) for the day's games on a background
        thread, so a click is served from the caches instead of
        paying the cold build on the request thread. Bounded: one
        worker per provider, each game rewarmed at most once per
        its cadence window (the lifetime of the caches the build
        fills), and the build is the very one the first click
        would have paid — the client's daily-budget guard still
        caps the day. Enabled only in the serving app
        (AOBE_WARM_LIVE, set by app.py) so tests and tooling that
        import providers never spawn threads."""
        if not self.api_key or _allow_mock():
            return
        if os.environ.get("AOBE_WARM_LIVE") != "1":
            return
        blocker = self._warm_budget_blocker()
        if blocker is not None:
            # Dec 22, 2026 (diagnosis): this refusal used to
            # be silent, and because the count behind it is
            # DURABLE (apisports._budget_load folds the stored
            # count into every new process) it outlives
            # restarts — the warmer, the ONLY caller of
            # oddsapi.maybe_refresh, could be off for the rest
            # of the vendor day while the slate, home and Edge
            # stayed healthy under the higher daily budget,
            # and nothing anywhere said so. That is the exact
            # shape of the Dec 22 outage: fetches at 08:03,
            # then zero attempts and zero supply lines after
            # the 08:30 restart. The gate still gates — the
            # ceiling is real money discipline — but now it
            # says so, throttled, with the count.
            self._log_warm_gate(blocker)
            return
        now = time.time()
        live = [g for g in (self._slate or [])
                if g["status"] == "live"
                and now - self._warm_seen.get(g["id"], 0) >= TTL_PLAYERS]
        # Upcoming games too (Dec 13, 2026): a first tap on a
        # pre-game page was the coldest click on the site — it is
        # the click a passenger gets shown. Finals too (Dec 15,
        # 2026): their pages are static once built, so one warm
        # build per 6 hours keeps post-game clicks instant.
        upcoming = [g for g in (self._slate or [])
                    if g["status"] == "upcoming"
                    and now - self._warm_seen.get(g["id"], 0) >= 1800]
        # Persistence layer (Dec 22, 2026) + Dec 23, 2026
        # (round 5): a final whose permanent numbers are
        # already in the durable store as a final-flagged row
        # leaves the warm queue entirely — it is warm, from the
        # store, and no pass may spend a vendor call re-buying
        # numbers that cannot change; it takes a full warm
        # stamp so it does not re-enter the due list (and
        # re-pay the store read) every tick. Every OTHER final
        # — no row at all, or a row landed while the game was
        # live that has not aged into final-grade cover (see
        # _enrich) — is due on the 900s enrich cadence, not the
        # old 21600s gate: under the 6h gate a final got a
        # handful of attempts per process lifetime, and on
        # Dec 23 the finals class landed zero times in 82
        # minutes. The spend stays bounded by the same caps as
        # before (at most 6 finals per pass, below) and by the
        # enrich failure cadence inside game().
        finals = []
        for g in (self._slate or []):
            if g["status"] != "final":
                continue
            row = self._stats_store_get(g["id"])
            if row is not None and row[2]:
                self._warm_seen[g["id"]] = now
                continue
            if now - self._warm_seen.get(g["id"], 0) >= 900:
                finals.append(g)
        # Full-slate rotation (Dec 16, 2026): the cycle used to
        # cap itself at 12 upcoming games and 24 total, so on a
        # 66-game slate most games were NEVER warmed — and /props,
        # which reads only the player caches the warmer fills,
        # stood empty all evening while games were live. Every
        # non-final game is now a candidate every cycle: live
        # first (oldest-warmed first), then upcoming by start
        # time, then a few finals. The spend stays honest through
        # the layers underneath — the client's per-minute pacing
        # and daily budget, and the warm ceiling checked above
        # and again inside the worker. The serving app's keeper
        # (app.py) calls this every tick, not only when the slate
        # rebuilds, so the props layer behind /props fills in
        # without a click.
        live.sort(key=lambda g: self._warm_seen.get(g["id"], 0))
        # Dec 19, 2026 (props fix): Odds API leagues (NBA/NFL) lead
        # the upcoming queue. College games (NCAAB/NCAAF) are always
        # empty pregame by design — they have no Odds API props —
        # so letting ~35-40 early college games fill the front of
        # the queue starved NBA/NFL games all morning and
        # oddsapi.maybe_refresh never fired for them.
        upcoming.sort(key=lambda g: (g.get("league") not in oddsapi.LEAGUES,
                                     g.get("start_ts") is None,
                                     g.get("start_ts") or 0,
                                     self._warm_seen.get(g["id"], 0)))
        due = self._cap_warm_due(
            [g["id"] for g in live + upcoming])
        # Dec 22, 2026 (safeguards, finals fix): the finals ride
        # AFTER the cap, not inside it. The combined list used to
        # be capped as one, so on any slate with 20+ live/upcoming
        # games the finals — appended last — never made a single
        # pass, and their pages could only fill from a visitor's
        # own click: the Dec 15 promise ("one warm build per 6
        # hours keeps post-game clicks instant") was silently
        # void on exactly the big slates that produce the most
        # finals. The spend stays bounded by the same gates as
        # before: at most 6 finals per pass, each re-warmed at
        # most once per 6h (the _warm_seen cadence above), their
        # stats riding the hour-long finals cache.
        due += [g["id"] for g in finals[:6]]
        # Dec 22, 2026 (spiral fix): the finals ALSO get their
        # own lightweight pass, fired now, on its own latch. F2
        # put them back inside the rotation, but the rotation is
        # a serial worker that runs the full props crawl for up
        # to 20 live/upcoming games before it ever reaches the
        # finals at the tail — on a busy evening a pass can run
        # for many minutes, and a restart or a fresh slate resets
        # the queue, so the finals' one stats fetch waited behind
        # the heaviest work in the system while their pages stood
        # empty. This pass runs game() only — the enrich, whose
        # stats part is the page's core — so a final's numbers
        # are attempted within moments of the slate landing, not
        # at the end of the longest queue on the site.
        self._maybe_warm_finals(finals)
        if not due:
            return
        with self._warm_lock:
            if self._warm_busy:
                # Dec 22, 2026 (diagnosis 3): this return used to
                # be silent at ANY age, so a warm worker hung on
                # an unbounded call (the durable-store connect
                # carries no timeout) latched the warmer off for
                # the life of the process with nothing in the log
                # — builds simply stopped, indistinguishable from
                # a healthy idle. A pass still running after ten
                # minutes with games due is not a pass, it is a
                # stall: say so, throttled, with the age. The
                # latch itself is unchanged (no second worker is
                # started; spend behavior is identical).
                age = now - self._warm_since \
                    if self._warm_since else 0.0
                if age > 600 and \
                        now - self._warm_latch_log_at >= 1800:
                    self._warm_latch_log_at = now
                    print(f"[aobe-stats] PROPS SUPPLY SILENT "
                          f"RISK: {self.sport} warm worker has "
                          f"held the warm latch for {int(age)}s "
                          f"with {len(due)} game(s) due — builds "
                          f"are not running in this process (a "
                          f"hung vendor or store call is the "
                          f"usual cause)", flush=True)
                return
            self._warm_busy = True
            self._warm_since = now
        threading.Thread(target=self._warm_worker, args=(due,),
                         daemon=True, name="aobe-warm").start()

    def _maybe_warm_finals(self, finals):
        """Start the lightweight finals stats pass (see the call
        site in _maybe_warm_live): game() for at most 6 cadence-
        due finals, on its own thread and latch, so the main
        warm worker's progress can never starve it. The games
        keep their place in the main rotation too — this pass
        only guarantees the stats fetch is ATTEMPTED early; the
        enrich marks it stamps make the rotation's later visit
        a cache read."""
        if not finals:
            return
        with self._warm_lock:
            if self._finals_warm_busy:
                return
            self._finals_warm_busy = True
        threading.Thread(
            target=self._warm_finals_worker,
            args=([g["id"] for g in finals[:6]],),
            daemon=True, name="aobe-warm-finals").start()

    def _warm_finals_worker(self, game_ids):
        try:
            for gid in game_ids:
                if not self._warm_budget_ok():
                    break
                built = None
                try:
                    built = self.game(gid)
                except Exception:
                    pass
                if built is not None and \
                        (built.get("stats") or {}).get("away"):
                    self._warm_seen[gid] = time.time()
                else:
                    # Dec 22, 2026 (landing fix): the stamp used
                    # to be unconditional, so a final whose stats
                    # fetch landed nothing was marked warmed for
                    # the full 6h cadence — the pass had "run",
                    # the grid stayed bare, and nothing retried
                    # the game until the next day-part. A final
                    # that did not land retries on the short
                    # retry cadence instead (the backdate is
                    # against the 900s finals cadence filter in
                    # _maybe_warm_live, round 5).
                    self._warm_seen[gid] = \
                        time.time() - 900 + self.WARM_RETRY_S
        finally:
            with self._warm_lock:
                self._finals_warm_busy = False

    # Dec 18, 2026 (dial-in pass, item 2): warm-rotation cap. One
    # warm pass builds at most this many games; the rest stay due
    # (their _warm_seen is untouched) and lead the NEXT pass, which
    # the keeper starts ~20s later. A rollover storm (midnight,
    # a deploy) now drains in bounded bursts instead of occupying
    # the shared half-CPU in one long pass. Live games sort first,
    # so the cap never starves a live game behind upcoming ones
    # beyond one extra cycle.
    WARM_ROTATION_CAP = 20

    @staticmethod
    def _cap_warm_due(due_ids, cap=None):
        if cap is None:
            cap = RealProviderMixin.WARM_ROTATION_CAP
        return list(due_ids)[:cap]

    # A warm pass whose props build came back empty for a game
    # that is not final (a rate-limited or failed crawl — an
    # upcoming game honestly has no box score yet, but a LIVE
    # game should) earns a retry this soon instead of waiting
    # out the full cadence mark (Dec 16, 2026).
    WARM_RETRY_S = 150

    # Dec 22, 2026 (props supply permanent fix): per-game
    # throttle stamps for the supply-raise log below.
    _supply_raise_at = {}

    def _log_supply_raise(self, game_id, exc):
        now = time.time()
        if now - self._supply_raise_at.get(game_id, 0) < 1800:
            return
        self._supply_raise_at[game_id] = now
        print(f"[aobe-stats] PROPS SUPPLY SILENT RISK: prop "
              f"refresh raised for game {game_id} "
              f"({exc.__class__.__name__}: {exc})", flush=True)

    def _warm_worker(self, game_ids):
        try:
            for gid in game_ids:
                if not self._warm_budget_ok():
                    # The ceiling moved mid-pass (a long full-
                    # slate rotation): stop spending and let the
                    # unbuilt games lead the next cycle — their
                    # warm marks were never touched.
                    break
                players = []
                try:
                    # The Odds API prop refresh rides the warm
                    # pass (Dec 17, 2026): it is the ONLY caller
                    # of oddsapi.maybe_refresh, so a page view can
                    # never trigger a call — the module self-gates
                    # on its key, the league (NBA/NFL), the 24h
                    # window, its 2h cadence and the durable
                    # monthly credit cap, and the props build
                    # below then reads the lines from its cache.
                    warm_game = next(
                        (x for x in (self._slate or [])
                         if x["id"] == gid), None)
                    if warm_game is not None:
                        try:
                            oddsapi.maybe_refresh(warm_game)
                        except Exception as exc:
                            # Dec 22, 2026 (props supply
                            # permanent fix): a raising supply
                            # path used to die right here,
                            # silently, every warm cycle — this
                            # blanket swallow is how the Dec
                            # 20/22 /props outages stayed
                            # invisible for hours. Log it,
                            # throttled per game.
                            self._log_supply_raise(gid, exc)
                    # The props build goes FIRST (Dec 16, 2026):
                    # /props reads only the player caches, and
                    # when it waited behind the enrichment, the
                    # pre-game form crawl and the Edge windows,
                    # a rate-limited pass spent itself before a
                    # single prop landed.
                    players = self.players_for_game(gid) or []
                    self.game(gid)
                    self.pregame(gid)
                    # The Edge board's light windows ride the
                    # same cadence (Dec 15, 2026): they are the
                    # board's night-proof source, and this is
                    # what keeps them warm for the whole slate
                    # instead of only for games someone viewed.
                    self.scoring_window(gid)
                except Exception:
                    pass
                self._warm_seen[gid] = time.time()
                if not players:
                    g = next((x for x in (self._slate or [])
                              if x["id"] == gid), None)
                    # Dec 19, 2026 (props fix): the 150s empty-build
                    # retry backdate applies ONLY to live games or
                    # to Odds API leagues (NBA/NFL). Upcoming
                    # non-prop-league games (NCAAB/NCAAF — always
                    # empty pregame by design) keep the full 1800s
                    # cadence, so they cannot permanently occupy
                    # the front of the warm queue all morning.
                    if g is not None and g["status"] != "final" \
                            and (g["status"] == "live"
                                 or g.get("league") in oddsapi.LEAGUES):
                        cadence = TTL_PLAYERS \
                            if g["status"] == "live" else 1800
                        self._warm_seen[gid] = time.time() - max(
                            0, cadence - self.WARM_RETRY_S)
        finally:
            with self._warm_lock:
                self._warm_busy = False
                self._warm_since = 0.0

    def _apply_snapshots(self, g):
        opened = apisports.line_open_now(g["id"])
        if opened:
            (g["spread_open"], g["total_open"], g["spread_now"],
             g["total_now"], g["line_history"]) = opened

    def todays_games(self):
        if not self.api_key:
            # No key, no games — never mock (Dec 11, 2026;
            # AOBE_ALLOW_MOCK=1 restores fixtures for local tests).
            return super().todays_games() if _allow_mock() else []
        self._ensure_slate()
        return list(self._slate or [])

    # -- game page -----------------------------------------------------
    def game(self, game_id):
        if not self.api_key:
            return super().game(game_id) if _allow_mock() else None
        self._ensure_slate()
        g = next((x for x in (self._slate or []) if x["id"] == game_id),
                 None)
        if g is None:
            # Tonight board links must land: a persisted upcoming
            # fixture (tomorrow's game, or today's game on a day
            # the slate build failed) serves its page from the
            # durable fixtures, with its meta registered so the
            # normal enrichment path describes it.
            self._load_fixtures()
            pair = self._fixtures.get(game_id)
            if pair is None:
                return None
            g, m = dict(pair[0]), pair[1]
            self._meta.setdefault(game_id, m)
            self._apply_snapshots(g)
        self._enrich(g)
        return g

    # -- durable team-stats store (Dec 22, 2026) ----------------
    # The persistence layer's provider side. The store itself
    # (stats_store.py) never raises and answers None for every
    # failure, so everything below degrades to the pre-store
    # behavior on its own; these helpers only add the per-game
    # lookup cache and the serve/write plumbing _enrich and the
    # warmer share.

    def _stats_store_get(self, game_id):
        """The durable store's row for one game —
        (payload, landed_at, is_final) — or None. Cached per
        process (see _init_real): a hit is final until the
        write-through replaces it; a miss is re-checked after
        _STATS_STORE_MISS_TTL."""
        now = time.time()
        hit = self._stats_store_cache.get(game_id)
        if hit is not None:
            row, checked_at = hit
            if row is not None or \
                    now - checked_at < self._STATS_STORE_MISS_TTL:
                return row
        row = stats_store.load(self.sport, game_id)
        self._stats_store_cache[game_id] = (row, now)
        if row is not None \
                and game_id not in self._stats_source_cache:
            # Statpad transition (Dec 22, 2026): remember
            # which feed landed the row, so a store serve can
            # label its source beside its true age. A store
            # that never recorded one answers None and the
            # serve stays unlabeled — the pre-transition
            # behavior.
            src = stats_store.load_source(self.sport, game_id)
            if src:
                self._stats_source_cache[game_id] = src
        return row

    def _stats_store_put(self, game, payload, stale_age,
                         source=None):
        """Write-through for one landing: the payload goes to
        the durable store stamped with the epoch its data
        actually landed — backdated by the serve's stale age
        when the client served the landing from its own
        last-good cache, so a stored row never makes old data
        look new — and the lookup cache takes the same row.
        `source` names the feed that landed it ("apisports" /
        "statpad") and is recorded with the row when given,
        so a later store serve can still say whose numbers
        they are."""
        landed_at = time.time() - (stale_age or 0)
        is_final = game["status"] == "final"
        if stats_store.record(self.sport, game["id"], payload,
                              is_final, landed_at, source=source):
            self._stats_store_cache[game["id"]] = (
                (payload, landed_at, is_final), time.time())
            if source:
                self._stats_source_cache[game["id"]] = source

    def _serve_stats_from_store(self, g, row, now):
        """Put a stored payload on the game dict the way a
        landing is put there — plus the two honest labels: the
        store marker (health counts the grid as serving saved
        numbers, never as a fresh landing) and the stale age
        at its TRUE value, so the page's existing label reads
        "(from N min ago)" with the real N. The landing clocks
        are deliberately NOT stamped: no landing happened.
        A row whose landing feed is known carries that label
        too (stats_source), so saved Statpad numbers still
        say they are Statpad's."""
        payload, landed_at, _is_final = row
        g["stats"] = payload
        g["stats_from_store"] = landed_at
        g["stats_stale_age"] = max(0.0, now - landed_at)
        src = self._stats_source_cache.get(g["id"])
        if src:
            g["stats_source"] = src

    # -- Statpad co-source (Dec 22, 2026) ----------------------
    # The gap-filler. Both real providers' _fetch_stats call
    # this when their API-Sports answer comes back with no
    # usable team stats (and, under STATS_PRIMARY=statpad,
    # before it). The payload it returns is indistinguishable
    # from an API-Sports landing downstream — same labels,
    # same formats — so _enrich applies it through the normal
    # landing path: page render, landing clocks, and the
    # durable store's write-through, which records the source
    # this helper leaves in _stats_source_pending. A miss is
    # negative-cached per game (see _STATPAD_NEG_TTL) and
    # changes nothing: the enrich's store fallback and honest
    # empty proceed exactly as they did before Statpad
    # existed. With no STATPAD_API_KEY set, statpad.enabled()
    # is False and this is a silent no-op.

    def _statpad_gap_fill(self, game, meta):
        """Statpad's glance-grid payload for one game, or
        None. Live and final games only: an upcoming game has
        no box score on any feed, and its grid is the season
        rates the API-Sports path builds — not this seat's
        job."""
        if game["status"] == "upcoming":
            return None
        if not statpad.enabled():
            return None
        gid = game["id"]
        now = time.time()
        neg = self._statpad_neg.get(gid)
        if neg is not None and now - neg < self._STATPAD_NEG_TTL:
            return None
        minutes = None
        if self.sport == "football":
            if game["status"] == "live":
                try:
                    minutes = apisports.af_minutes_elapsed(meta)
                except Exception:
                    minutes = None
            elif game["status"] == "final":
                minutes = 60.0
        try:
            payload = statpad.fetch_team_stats(
                self.sport, game, minutes)
        except Exception as exc:
            # Dec 23, 2026 (round 3): the module's doctrine is
            # never to raise — but a raise must never be able
            # to vanish either. Name it in the module's own
            # miss record and in the log, then take the
            # ordinary miss path below (negative cache, honest
            # empty) exactly as a recorded miss does.
            statpad.note_miss(
                "exception:" + exc.__class__.__name__)
            print(f"[aobe-stats] statpad gap-fill raised "
                  f"{exc.__class__.__name__} for game {gid} "
                  f"({exc})", flush=True)
            payload = None
        if payload:
            self._statpad_neg.pop(gid, None)
            self._stats_source_pending[gid] = "statpad"
            # A fresh landing, not a stale serve: the serve
            # bookkeeping reads exactly as an API-Sports
            # fresh landing's does.
            self._stats_serve[gid] = None
            return payload
        self._statpad_neg[gid] = now
        return None

    def _apply_stats_landing(self, g, stats, at):
        """Apply one landed team-stats payload to its game
        dict, exactly as a landing has always been applied:
        the payload on the dict, the landing clocks stamped
        per status class (the health endpoint's last-good
        ages), the serve's stale age carried for the page's
        label, the landing's source labeled, any stored
        serve replaced, the write-through to the durable
        store, and the enrich mark stamped. Shared by
        _enrich's collect path (the fetch finished inside
        the deadline) and _stats_late_catch (it finished
        after) — a landing is a landing either way, and the
        bookkeeping must not differ by which thread noticed
        first. (Extracted Dec 23, 2026, round 3; the body is
        the collect path's own, unchanged.)"""
        gid = g["id"]
        g["stats"] = stats
        # Safeguards (Dec 22, 2026): stamp the landing
        # per status class (the health endpoint's
        # last-good age for the live and finals
        # sub-surfaces) and carry the serve's stale age
        # onto the game dict, where the page labels it.
        self._stats_ok_at[g["status"]] = at
        self._page_stats_ok_at[g["status"]] = at
        stale_age = self._stats_serve.pop(gid, None)
        if stale_age is not None:
            g["stats_stale_age"] = stale_age
        else:
            g.pop("stats_stale_age", None)
        # Statpad transition (Dec 22, 2026): a landing
        # the gap-filler produced carries its source
        # onto the game dict, where the page labels it;
        # an API-Sports landing clears any source a
        # previous serve left behind. Either way the
        # write-through below records the true source
        # with the stored row.
        source = self._stats_source_pending.pop(gid, None)
        if source:
            g["stats_source"] = source
        else:
            g.pop("stats_source", None)
        # Persistence layer (Dec 22, 2026): fresh data
        # replaces any stored serve on this dict, and
        # the landing is written through to the durable
        # store so the NEXT drought — or the next
        # process — has it to serve.
        g.pop("stats_from_store", None)
        self._stats_store_put(
            g, stats, stale_age,
            source=source or "apisports")
        self._enrich_at.setdefault(gid, {})["stats"] = at

    def _stats_late_catch(self, g, fut):
        """Done-callback for a stats fetch that outran
        _enrich's collect deadline (Dec 23, 2026, round 3).
        The future has finished by the time this runs: a
        payload it carries is applied as the landing it
        always was; an empty result changes nothing (the
        enrich that submitted it already took the honest-
        empty path, and the failure cadence governs the
        retry); an exception is the fetch's own business —
        since round 3 the Statpad module records its own
        exceptions as miss reasons, and the API-Sports
        client logs its refusals, so nothing here needs to
        speak for it. Logged (throttled per provider) so
        the rescue is visible in the site's own record."""
        try:
            payload = fut.result()
        except Exception:
            return
        if not payload:
            return
        last_log = getattr(self, "_late_stats_log_at", 0.0)
        now = time.time()
        if now - last_log >= 300:
            self._late_stats_log_at = now
            print(f"[aobe-stats] {self.sport}: stats for game "
                  f"{g['id']} landed AFTER the enrich deadline "
                  f"and were applied by the late catch "
                  f"(source "
                  f"{self._stats_source_pending.get(g['id']) or 'apisports'})",
                  flush=True)
        # Dec 23, 2026 (round 5): the fetch was submitted
        # against the slate generation current at submit time;
        # a rebuild since then (15–30s cadence while live) has
        # orphaned that dict, and applying to it would stamp
        # the clocks while no page ever saw the numbers — the
        # late catch's share of the round-5 signature. Apply
        # to the CURRENT generation's dict for this game when
        # one exists.
        cur = next((x for x in (self._slate or [])
                    if x.get("id") == g.get("id")), None)
        if cur is not None and cur is not g:
            g = cur
        self._apply_stats_landing(g, payload, now)

    def _enrich(self, g):
        meta = self._meta.get(g["id"])
        if meta is None:
            # Pipe game (cutover, Dec 25, 2026): no vendor meta
            # exists, so no vendor-bound layer runs — but
            # Fix 1's last-word guarantee still applies: a
            # grid the pipe landed in the durable store (the
            # warmer's season grid, the live ingest's in-game
            # grid) serves the page from the store even when
            # this slate dict arrived bare. (Mock-fallback
            # games reach here too in tests; the store simply
            # has no row for them and the dict stands as-is,
            # exactly the old behavior.)
            #
            # Dec 28, 2026: the serve is for a dict that
            # arrived BARE. A dict already carrying the pipe's
            # landing keeps it — this branch used to re-serve
            # the store row unconditionally, so every page view
            # re-stamped a poked grid as saved-numbers cover
            # at the age of its last landing: live grids
            # flickered "saved" between pipe passes, and a
            # settled final — which never lands again — was
            # re-stamped forever, holding the finals surface
            # at degraded all day. The bare-dict guard is the
            # same one the Dec 25 last-word block below uses.
            if not (g.get("stats") or {}).get("away"):
                row = self._stats_store_get(g["id"])
                if row is not None:
                    self._serve_stats_from_store(g, row,
                                                 time.time())
            return
        now = time.time()
        marks = self._enrich_at.setdefault(g["id"], {})
        live = g["status"] == "live"
        # The four enrichment parts are independent upstream calls.
        # The due ones fetch in parallel on the shared pool and the
        # results are applied here, serially, with the same marks
        # semantics as always — fetching them one after another on
        # the request thread was part of the cold game page's wait
        # (Dec 12, 2026). The collection is BOUNDED (Dec 13, 2026):
        # the page waits at most ENRICH_WAIT_S for the whole set. A
        # part that has not landed by the deadline keeps its
        # last-known data and its mark stays old, so the next view
        # retries — by then the finished fetch has usually filled
        # the client cache, so the retry is cheap. A part already
        # being fetched is never submitted twice.
        odds_ttl = TTL_ODDS_LIVE if live else TTL_ODDS
        gid = g["id"]
        futs = {}

        def submit(part, fn, *args):
            key = (gid, part)
            out = self._enrich_inflight.get(key)
            if out is not None:
                ofut, oat = out
                if not ofut.done() and \
                        now - oat <= self.ENRICH_INFLIGHT_EVICT_S:
                    return
                # Finished but not yet swept, or out so long it
                # can only be wedged (round 4: one hung fetch
                # used to silence its game for the life of the
                # process): this build starts fresh. The old
                # future's sweep checks identity, so it cannot
                # evict the replacement when it finally stirs.
                if not ofut.done():
                    print(f"[aobe-stats] {self.sport}: evicting "
                          f"a wedged {part} fetch for game {gid} "
                          f"(out {int(now - oat)}s) and retrying",
                          flush=True)
                self._enrich_inflight.pop(key, None)
            fut = _submit_fetch(fn, *args)
            self._enrich_inflight[key] = (fut, now)

            def _sweep(f, k=key):
                cur = self._enrich_inflight.get(k)
                if cur is not None and cur[0] is f:
                    self._enrich_inflight.pop(k, None)
            fut.add_done_callback(_sweep)
            futs[part] = fut

        stats_cadence = TTL_GAME_STATS if live else 900
        # Persistence layer (Dec 22, 2026): a final whose
        # permanent numbers are already in the durable store is
        # served from the store and the vendor is NEVER asked
        # for them again — the store check happens here, before
        # any submit, so neither a page view nor a warm pass can
        # spend a call re-buying numbers that cannot change.
        # The mark takes the full cadence: the serve is a
        # landing-grade serve, and re-checking sooner would
        # only re-read the same row. A row landed while the
        # game was still live (not final-flagged) does NOT take
        # this shortcut — the true final numbers may still
        # differ by the last plays, so the fetch below runs and
        # this row serves only as the failure fallback.
        store_served_final = False
        if g["status"] == "final":
            first_final = self._final_seen_at.setdefault(gid, now)
            row = self._stats_store_get(gid)
            # Dec 23, 2026 (round 5): a row landed while the
            # game was still live carries is_final=False, so it
            # never qualified for this shortcut and the final
            # had to re-buy its numbers through the full fetch
            # gauntlet — in the Dec 23 process, no final landed
            # once in 82 minutes. Once this process has seen
            # the game final for a full hour, the row's numbers
            # can no longer change in any way that matters (the
            # game has been over at least that long), so the
            # row counts as final-grade cover: serve it, and
            # never re-buy it. Before that hour the fetch below
            # still runs, so a just-finished game gets its true
            # final numbers bought fresh — the shortcut only
            # ages in, it never freezes a live row early.
            if row is not None and (row[2]
                                    or now - first_final >= 3600):
                self._serve_stats_from_store(g, row, now)
                marks["stats"] = now
                store_served_final = True
        if not store_served_final and \
                now - marks.get("stats", 0) > stats_cadence:
            submit("stats", self._fetch_stats, g, meta)
        if now - marks.get("odds", 0) > odds_ttl:
            submit("odds", self._fetch_lines, g, meta, odds_ttl)
        if now - marks.get("inj", 0) > TTL_INJURIES:
            submit("inj", self._fetch_injuries, g, meta)
        if now - marks.get("players", 0) > (TTL_LIVE_PLAYERS if live
                                            else TTL_PLAYERS):
            submit("players", self._fetch_live_players, g, meta)

        deadline = time.time() + self.ENRICH_WAIT_S

        def collect(part):
            """(landed, value) for one part. landed=False means the
            fetch is still running at the deadline: apply nothing,
            mark nothing."""
            fut = futs.get(part)
            if fut is None:
                return False, None
            try:
                return True, fut.result(
                    timeout=max(0.0, deadline - time.time()))
            except TimeoutError:
                return False, None
            except Exception:
                return True, None

        landed, stats = collect("stats")
        if not landed:
            # Dec 23, 2026 (round 3): the stats fetch is still
            # running past the collect deadline. Its result
            # used to die with this call's local futures dict
            # — a completed Statpad fill (the primary's empty
            # answer, the list call, the pacing pause and the
            # box call together run past the 2s page budget)
            # was computed in full and then dropped, attempt
            # after attempt, leaving a recorded match, no
            # miss and no landing. The late catch applies it
            # when it finishes: the page that paid for this
            # build has already rendered honestly, and the
            # landing reaches the slate dict, the landing
            # clocks and the durable store moments later.
            _sfut = futs.get("stats")
            if _sfut is not None:
                _sfut.add_done_callback(
                    lambda f, g=g: self._stats_late_catch(g, f))
        if landed:
            if stats:
                self._apply_stats_landing(g, stats, now)
            else:
                # Landed nothing: retry on the short failure
                # cadence, not the part's full one (see
                # STATS_FAIL_RETRY_S) — a refusal must not
                # freeze a grid for 15 minutes.
                self._stats_serve.pop(gid, None)
                # Persistence layer (Dec 22, 2026): before the
                # honest empty, the durable store gets its say.
                # A game that has EVER landed has a row; serving
                # it — labeled at its true age by the existing
                # stale mechanism — is the whole point of the
                # store. A game with no row keeps the honest
                # empty it has today. Either way the retry
                # cadence is the failure cadence: a stored serve
                # must not suppress the heal attempts.
                row = self._stats_store_get(gid)
                if row is not None:
                    self._serve_stats_from_store(g, row, now)
                marks["stats"] = now - max(
                    0, stats_cadence - self.STATS_FAIL_RETRY_S)
        # Dec 25, 2026 (pipe fix — game-page flap diagnosis
        # 4a/4e): the durable store gets the LAST word before
        # this dict renders or rides a warm pass. Every path
        # above can leave the grid bare while a store row
        # exists: the cadence was not due, so no fetch was
        # submitted at all; the fetch outran the collect
        # deadline and its late catch does nothing for an
        # empty result; the dict came from the fixture
        # fallback after a league-level slate miss; a rebuilt
        # generation's carry missed. The boards never bare
        # because their routes seed from the durable
        # snapshot; the game page takes the same cover from
        # its store. A filled grid is untouched, and the
        # marks are untouched — a stored serve must not
        # suppress the heal attempts. A game with no row
        # keeps the honest empty it has today, and says so
        # (4e): throttled per game, with the last fetch's
        # recorded shape, so a bare page can be proven a
        # never-landed game and not a serve-path regression.
        if not (g.get("stats") or {}).get("away"):
            row = self._stats_store_get(gid)
            if row is not None:
                self._serve_stats_from_store(g, row, now)
            else:
                log_at = self._zero_stats_log_at
                if now - log_at.get(gid, 0) >= 1800:
                    log_at[gid] = now
                    shape = self._stats_shape.get(gid) or {}
                    print(f"[aobe-stats] {self.sport}: game "
                          f"{gid} ({g['status']}) renders "
                          f"with an empty stats grid and no "
                          f"stored row — never landed; last "
                          f"fetch shape rows={shape.get('rows')} "
                          f"mapped={shape.get('mapped')} "
                          f"empty_answer_age_s="
                          f"{shape.get('empty_answer_age_s')}",
                          flush=True)
        # Live lines move fast: a live game's odds re-poll every
        # TTL_ODDS_LIVE (60s) instead of the 5-minute pre-game
        # cadence, so line snapshots land while the game is on.
        landed, lines = collect("odds")
        if landed:
            spread, total = lines if lines else (None, None)
            if spread is not None and total is not None:
                apisports.record_line_snapshot(
                    g["id"], g["league"], spread, total)
            self._apply_snapshots(g)
            if spread is not None:
                g["spread_now"] = spread
            if total is not None:
                g["total_now"] = total
            marks["odds"] = now
        landed, injuries = collect("inj")
        if landed:
            if injuries is not None:
                g["injuries"] = injuries or []
            marks["inj"] = now
        # This game's own box-score lines (Live Player Stats). Live
        # games refresh on the short player TTL so the 15-second page
        # reload shows movement; finals are static, so they check
        # rarely. A failed fetch leaves any earlier lines in place.
        landed, lp = collect("players")
        if landed:
            if lp:
                g["live_players"] = lp
                # F3: the box-score lines are one of the page's
                # stats blocks — their landing is page truth too.
                self._page_stats_ok_at[g["status"]] = now
            marks["players"] = now

    # -- players -------------------------------------------------------
    def players_for_game(self, game_id):
        if not self.api_key:
            # No key, no players — never mock (Dec 11, 2026).
            return super().players_for_game(game_id) \
                if _allow_mock() else []
        self._ensure_slate()
        meta = self._meta.get(game_id)
        g = next((x for x in (self._slate or []) if x["id"] == game_id),
                 None)
        if meta is None and g is None:
            return super().players_for_game(game_id) \
                if _allow_mock() else []
        now = time.time()
        cached = self._player_cache.get(game_id)
        if cached and now - cached[0] < (
                TTL_PLAYERS if cached[1] else self.EMPTY_PLAYER_TTL_S):
            return cached[1]
        if game_id in self._players_inflight:
            # A build is already running and will store its result
            # in the cache when it lands: serve what we have.
            return cached[1] if cached else []
        if g is None:
            return cached[1] if cached else []
        if meta is None:
            # PIPE GAME (cutover, Dec 25, 2026): the build runs
            # off the pipe's ESPN logs + the odds bridge's
            # lines — same cache/inflight/stale-serve contract,
            # different fetch (see _fetch_players_pipe).
            fut = _submit_fetch(self._fetch_players_pipe, g)
        else:
            fut = _submit_fetch(self._fetch_players, g, meta)
        self._players_inflight.add(game_id)

        def _land(f, gid=game_id):
            self._players_inflight.discard(gid)
            try:
                built = f.result() or []
            except Exception:
                built = []
            self._register_players(gid, built)

        fut.add_done_callback(_land)
        if cached:
            # Stale but real: serve it NOW and let _land swap in
            # the refresh when the build lands — a visitor never
            # waits on a rebuild (Dec 15, 2026, the ≤2s rule; the
            # same stale-while-revalidate contract as the slate
            # and the Edge board).
            return cached[1]
        try:
            return fut.result(timeout=self.LAYER_WAIT_S) or []
        except TimeoutError:
            # Too slow today: serve empty now; _land fills the
            # cache when the build finishes.
            return []
        except Exception:
            return []

    def _fetch_players_pipe(self, game):
        """Player build for a pipe game (cutover, Dec 25,
        2026): no vendor meta exists, so identity + history
        come from the pipe's ESPN logs and the lines from
        the odds bridge's cache (oddsapi.merge_props — the
        odds side is untouched by the cutover). The same
        selection law and honesty bars as every other build,
        via the family ESPN twins. One path for upcoming,
        live and final games: the build is a form build over
        the last-10 history, while the current game's own
        lines ride the game dict's live_players, landed by
        the pipe's live ingest."""
        prop_lines = oddsapi.merge_props({}, game)
        if not prop_lines:
            _log_props_build(game, "no-lines", 0, 0, 0, 0)
            return []
        if self.sport == "football":
            return self._fetch_af_pregame_players_espn(
                game, prop_lines)
        return self._fetch_bb_pregame_players_espn(
            game, prop_lines)

    def _register_players(self, game_id, players):
        # Dec 20, 2026 (props outage): never let a prop-less rebuild
        # erase a prop-carrying build. When the prop-line supply
        # fails (vendor down, budget out), player builds keep
        # landing — with no props on them — and each one used to
        # overwrite the last good build in this cache, so /props
        # (which reads only this cache) drained to bare within one
        # TTL and stayed there while the failure lasted. The site's
        # contract everywhere else is stale-but-real over empty:
        # keep the last build that carried real lines, and say so
        # in the log. The kept entry keeps its old stamp, so
        # rebuilds keep being attempted on the normal cadence and
        # the board heals the moment lines flow again.
        # Dec 20, 2026, second outage (~15:28–15:58): this guard
        # held, but the process restarted, wiping the cache, and
        # the prop-line supply path then stayed silent in the new
        # process (vendor log showed ~135 of 1000 daily requests
        # used) until the next restart revived it. This upload is
        # a comment-only restart vehicle for that recovery; the
        # permanent fix belongs in the supply layer's counter/
        # store, which must fail loud instead of going silent.
        if players is not None and not any(
                p.get("props") for p in players):
            existing = self._player_cache.get(game_id)
            if existing and existing[1] and any(
                    p.get("props") for p in existing[1]):
                print(f"[aobe-stats] props: keeping last prop-"
                      f"carrying build for game {game_id} — new "
                      f"build has no prop lines", flush=True)
                return
        for p in players:
            existing = self._player_registry.get(p["slug"])
            if existing is not None and existing["name"] != p["name"]:
                p["slug"] = f"{p['slug']}-{p['team_abbr'].lower()}"
            self._player_registry[p["slug"]] = p
        self._player_cache[game_id] = (time.time(), players)

    def player(self, slug):
        if self.api_key and slug in self._player_registry:
            return self._player_registry[slug]
        # Never a mock player in production (Dec 11, 2026).
        return super().player(slug) if _allow_mock() else None

    # -- pre-game windows ----------------------------------------------
    def _fetch_pregame(self, game, meta):
        return None

    def pregame(self, game_id):
        """Season / Last 10 / Last 5 windows for the game page, built
        from games already played. Cached on the player TTL; any
        failure returns None and the section simply does not render
        — the page never breaks over a pre-game extra."""
        if not self.api_key:
            # No key, no real windows — never mock (Dec 11, 2026).
            return super().pregame(game_id) if _allow_mock() else None
        self._ensure_slate()
        meta = self._meta.get(game_id)
        g = next((x for x in (self._slate or []) if x["id"] == game_id),
                 None)
        if meta is None and g is None:
            # Mock-fallback game (test fixtures): the fixture path.
            return super().pregame(game_id) if _allow_mock() else None
        now = time.time()
        cached = self._pregame_cache.get(game_id)
        if cached and now - cached[0] < self._pregame_ttl.get(
                game_id, TTL_PLAYERS):
            return cached[1]
        if game_id in self._pregame_inflight:
            return cached[1] if cached else None
        if g is None:
            return None
        if meta is None:
            # PIPE GAME (cutover, Dec 25, 2026): the shell is
            # built from the pipe's ESPN bundles — same cache/
            # inflight/stale-serve contract, different fetch
            # (see _fetch_pregame_pipe).
            fut = _submit_fetch(self._fetch_pregame_pipe, g)
        else:
            fut = _submit_fetch(self._fetch_pregame, g, meta)
        self._pregame_inflight.add(game_id)

        def _land(f, gid=game_id, status=g["status"]):
            self._pregame_inflight.discard(gid)
            try:
                built = f.result()
            except Exception as exc:  # never break the page on a bug
                print(f"[aobe-stats] {self.sport} pregame fetch failed: "
                      f"{exc}", flush=True)
                built = None
            if _shell_serves_stats(built):
                # F3: a shell landing is a page-stats landing
                # for the game's class, grid or no grid.
                self._page_stats_ok_at[status] = time.time()
            self._pregame_ttl[gid] = (
                self.DEGRADED_TTL_S
                if self._pregame_degraded.pop(gid, False)
                else TTL_PLAYERS)
            self._pregame_cache[gid] = (time.time(), built)

        fut.add_done_callback(_land)
        if cached:
            # Stale but real: serve it NOW; _land swaps in the
            # refresh when the build lands (Dec 15, 2026 — the
            # ≤2s rule, same contract as players_for_game).
            return cached[1]
        try:
            return fut.result(timeout=self.LAYER_WAIT_S)
        except TimeoutError:
            return None
        except Exception as exc:  # never break the page on a fetch bug
            print(f"[aobe-stats] {self.sport} pregame fetch failed: "
                  f"{exc}", flush=True)
            return None

    def _fetch_pregame_pipe(self, game):
        """The pregame shell for a pipe game (cutover, Dec 25,
        2026): team form + player leaders from the pipe's
        ESPN bundles (pipe.team_bundles_for_game), assembled
        by the same _pregame_shell with the same windows
        math as the vendor build. Leaders rank by the same
        recent-form formulas the vendor shells use. The one
        honest absence: leader windows carry no Season
        window — player_windows is handed season_log=None
        and the site's law omits a Season window it cannot
        source rather than approximating one from the
        recent-games crawl (the vendor sourced it from a
        per-player season endpoint the pipe has not
        replaced; named gap, STAGE.md addendum)."""
        import pipe as _pipe
        try:
            bundles = _pipe.team_bundles_for_game(game)
        except Exception:
            bundles = None
        if not bundles:
            return None
        labels = (FB_LEADER_LABELS if self.sport == "football"
                  else BB_LEADER_LABELS)

        def build_team(side):
            bundle = bundles.get(side) or {}
            results = bundle.get("results") or []
            logs = bundle.get("logs") or {}
            if self.sport == "football":
                def rank(slot):
                    vals = [_af_rank(e["stats"])
                            + 6 * (e["stats"].get("TD") or 0)
                            for e in slot["entries"]]
                    return sum(vals) / len(vals) if vals else 0.0
            else:
                def rank(slot):
                    vals = [(e["stats"].get("Pts", 0)
                             + e["stats"].get("Reb", 0)
                             + e["stats"].get("Ast", 0))
                            for e in slot["entries"]]
                    return sum(vals) / len(vals) if vals else 0.0
            ranked = sorted(logs.values(), key=rank,
                            reverse=True)[:4]
            leaders = []
            for slot in ranked:
                windows = player_windows(slot["entries"], None,
                                         labels)
                leaders.append({
                    "name": slot["name"],
                    "position": slot.get("position") or "",
                    "slug": apisports.slugify(slot["name"]),
                    "windows": windows,
                    "window_rows": window_rows(windows),
                })
            return {"side": side, "team": game[side],
                    "abbr": game[f"{side}_abbr"],
                    "leaders": leaders,
                    "team_windows": team_windows(results)}

        teams = _parallel_map(build_team, ("away", "home"))
        self._pregame_degraded[game["id"]] = False
        return _pregame_shell(game, self.sport, teams)

    # -- Hawk's Edge light scoring windows --------------------------
    # The board's Season scoring source, decoupled from the full
    # pregame shell (Dec 15, 2026, night fix). The shell build is
    # the heaviest build in the system — per team a scoped /games
    # crawl, up to 40 box-score probes and eight player season
    # logs — and under evening load it lands many minutes after
    # the games it describes have tipped, so a board that reads
    # shells has nothing to read for most of the night (verified
    # live Dec 15: at 20:41 the only shells in the system were
    # the two games worked by hand that day, in different
    # leagues, and /edge stood empty with live games on). The
    # board needs only four numbers per game — each side's
    # season points for/against per game — so it gets its own
    # build: the team-form RESULTS half only (the same scoped
    # /games answer the shell build starts from, client-cached
    # and shared with it), no leaders, no season logs. The
    # warmer keeps these warm for the whole slate, and the board
    # build itself only ever reads the cache (see app.py).

    def _fetch_scoring_window(self, game, meta):
        """Per-family hook: (away_pf, away_pa, home_pf, home_pa)
        floats from a results-only team form, or None."""
        return None

    def _submit_scoring_build(self, g, meta):
        game_id = g["id"]
        fut = _submit_fetch(self._fetch_scoring_window, g, meta)
        self._scoring_inflight.add(game_id)

        def _land(f, gid=game_id):
            self._scoring_inflight.discard(gid)
            try:
                built = f.result()
            except Exception as exc:  # a bug here starves one
                # game's window, never the board or the page
                print(f"[aobe-stats] {self.sport} scoring window "
                      f"build failed: {exc}", flush=True)
                built = None
            self._scoring_ttl[gid] = (
                self.DEGRADED_TTL_S
                if self._scoring_degraded.pop(gid, False)
                else TTL_PLAYERS)
            self._scoring_cache[gid] = (time.time(), built)

        fut.add_done_callback(_land)
        return fut

    def scoring_window(self, game_id):
        """The game's light season scoring window, or None. Same
        serve-stale contract as pregame(): a fresh cache entry
        answers at once, a stale one answers while its refresh
        builds behind it, and a first build is waited on for at
        most LAYER_WAIT_S. Used by the warmer; the board build
        itself reads scoring_window_cached and kicks the rest."""
        if not self.api_key:
            return None
        self._ensure_slate()
        meta = self._meta.get(game_id)
        if meta is None:
            return None
        now = time.time()
        cached = self._scoring_cache.get(game_id)
        if cached and now - cached[0] < self._scoring_ttl.get(
                game_id, TTL_PLAYERS):
            return cached[1]
        if game_id in self._scoring_inflight:
            return cached[1] if cached else None
        g = next((x for x in (self._slate or []) if x["id"] == game_id),
                 None)
        if g is None:
            return None
        fut = self._submit_scoring_build(g, meta)
        if cached:
            return cached[1]
        try:
            return fut.result(timeout=self.LAYER_WAIT_S)
        except TimeoutError:
            return None
        except Exception as exc:
            print(f"[aobe-stats] {self.sport} scoring window "
                  f"build failed: {exc}", flush=True)
            return None

    def scoring_window_cached(self, game_id):
        """Cache-only read for the Edge board build: the stored
        window (fresh or stale) or None. Never submits, never
        waits — the board is a ranking served inside the speed
        rule, not a page that can pay a build."""
        entry = self._scoring_cache.get(game_id)
        return entry[1] if entry else None

    def scoring_window_kick(self, game_id):
        """Start the light build if this provider owns the game
        and its window is missing or stale and not already
        building; never waits. The board build calls this for
        every game it could not read, so a cold window starts
        filling without the board paying for it."""
        if not self.api_key or game_id not in self._meta:
            return
        now = time.time()
        cached = self._scoring_cache.get(game_id)
        if cached and now - cached[0] < self._scoring_ttl.get(
                game_id, TTL_PLAYERS):
            return
        if game_id in self._scoring_inflight:
            return
        self._ensure_slate()
        g = next((x for x in (self._slate or []) if x["id"] == game_id),
                 None)
        if g is not None:
            self._submit_scoring_build(g, self._meta[game_id])

    def pregame_cached(self, game_id):
        """Cache-only read of the full pregame shell (fresh or
        stale) or None — the Edge board's preferred window source
        when a shell has landed, since the shell's Season row is
        the game page's own number. Never submits, never waits."""
        entry = self._pregame_cache.get(game_id)
        return entry[1] if entry else None

    def featured_props(self):
        if not self.api_key:
            return super().featured_props() if _allow_mock() else []
        # Real mode: feature only players already built for a game page
        # (building them here would burn the request budget on spec).
        out = []
        for _ts, players in self._player_cache.values():
            for p in players:
                for prop in p["props"]:
                    if prop.get("featured"):
                        out.append({"slug": p["slug"], "name": p["name"],
                                    "team_abbr": p["team_abbr"],
                                    "game_id": p["game_id"],
                                    "matchup": p["matchup"], **prop})
        return out

    def props_board(self, limit=40):
        """The player props hit-rate board (real path): ranked
        from the players already built for game pages — the same
        zero-extra-request rule as featured_props. The board
        fills in as game pages are viewed and the warmer builds
        live games; it never burns budget building players on
        spec, and a player with no real prop behind him is
        simply absent."""
        if not self.api_key:
            return super().props_board(limit) if _allow_mock() else []
        players = []
        for _ts, built in self._player_cache.values():
            players.extend(built)
        return _board_sort(_board_entries(players))[:limit]

    def props_teams(self):
        """Team picker groups (real path): the same already-built
        players as the board, grouped by team — zero extra
        upstream requests, and a team appears only when at least
        one of its built players carries a real prop."""
        if not self.api_key:
            return super().props_teams() if _allow_mock() else []
        players = []
        for _ts, built in self._player_cache.values():
            players.extend(built)
        return [g for g in _team_groups(players)
                if any(p.get("props") for p in g["players"])]

    def team_players(self, league, abbr):
        """One team's props group (real path), or None."""
        if not self.api_key:
            return super().team_players(league, abbr) \
                if _allow_mock() else None
        players = []
        for _ts, built in self._player_cache.values():
            players.extend(built)
        for g in _team_groups(players):
            if g["league"] == league and g["team_abbr"] == abbr:
                return g
        return None

    # -- safeguard read-outs (Dec 22, 2026) ----------------------
    # Plain-data views over this provider's real state, composed
    # by app.py's /admin/health. Read-only and cheap: dict reads
    # and the cache-only board build the /props route itself
    # uses. Nothing here fetches.

    HEALTH_PATHS = ("/games", "/games/statistics/teams",
                    "/teams/statistics", "/games/statistics/players",
                    "/odds")

    def _note_stats_shape(self, game_id, raw, meta, mapped,
                          home_name=None, away_name=None,
                          client=None):
        """Remember the SHAPE of one team-statistics answer for
        the admin probe (see _stats_shape in _init_real): row
        count, the team ids the rows carry, the flattened stat
        keys found for each side, and whether the mapper made
        labels. Schema only — never payload values. Diagnostics
        must never break the fetch they describe: any surprise
        here is swallowed."""
        try:
            rec = {"at": time.time(),
                   "rows": len(raw) if isinstance(raw, list)
                   else None,
                   "mapped": bool(mapped)}
            if client is not None:
                # When nothing came back, say whether the fetch
                # just drew an EMPTY answer (the client's empty
                # clock is fresh) or a refusal / cache refusal
                # (it is not) — the probe's sharpest split.
                _lea = getattr(client, "last_empty_age", None)
                rec["empty_answer_age_s"] = (
                    _lea(apisports.STATS_PATH)
                    if _lea is not None else None)
            if isinstance(raw, list) and raw:
                rec["team_ids"] = [
                    (r.get("team") or {}).get("id")
                    for r in raw[:4] if isinstance(r, dict)]
                sides = apisports._assign_stat_sides(
                    raw, (meta or {}).get("home_id"),
                    (meta or {}).get("away_id"),
                    home_name, away_name)
                rec["flat_keys"] = {
                    side: sorted(flat.keys())[:48]
                    for side, flat in sides.items()}
                rec["sides_joined"] = sorted(sides.keys())
            self._stats_shape[game_id] = rec
        except Exception:
            pass

    def client_health(self, now=None):
        """Per created client: today's spend and, per vendor
        path, the age of the last successful fetch and the
        circuit-breaker state."""
        now = time.time() if now is None else now
        out = {}
        for name, client in self._clients.items():
            paths = {}
            for path in self.HEALTH_PATHS:
                _lea = getattr(client, "last_empty_age", None)
                entry = {
                    "last_ok_age_s": client.last_ok_age(path, now),
                    "last_empty_age_s": _lea(path, now)
                    if _lea is not None else None,
                    "breaker": client.breaker_state(path, now),
                }
                if path == apisports.STATS_PATH:
                    # Dec 22, 2026 (spiral fix): the statistics
                    # breakers are laned — the headline state is
                    # the PAGE lane's (the one game pages ride),
                    # with each lane's state kept alongside so an
                    # aggregation-lane trip reads as what it is
                    # instead of blinding the page surface on
                    # paper too.
                    entry["breaker"] = client.breaker_state(
                        path, now, "page")
                    entry["lanes"] = {
                        lane: client.breaker_state(path, now, lane)
                        for lane in ("page", "aggregate")}
                paths[path] = entry
            out[name] = {"requests_today": client.requests_today(),
                         "daily_budget": client.daily_budget,
                         "paths": paths}
        return out

    def stats_landings(self, now=None):
        """Age (seconds) of the last team-stats landing per game
        status class, or None per class never landed in this
        process. Live and finals stay apart (see _init_real)."""
        now = time.time() if now is None else now
        return {status: (now - at)
                for status, at in self._stats_ok_at.items()}

    def page_stats_landings(self, now=None):
        """F3: age (seconds) of the last PAGE-stats landing per
        game status class — any of the game page's stats blocks
        (glance grid, pregame shell, box-score lines) landing
        for a game of that class — or None per class never
        landed in this process. The grid clock above can read
        "never" while this one is fresh; that split is exactly
        the Dec 22 evening instrument bug."""
        now = time.time() if now is None else now
        return {status: (now - at)
                for status, at in self._page_stats_ok_at.items()}

    def pregame_serves_stats(self, game_id):
        """F3: True when the cached pregame shell for this game
        carries page stats (team form or leaders). Cache-only,
        read-only — the health gather's per-game page-truth
        test for the shell block."""
        entry = self._pregame_cache.get(game_id)
        return bool(entry and _shell_serves_stats(entry[1]))

    def props_supply(self, now=None):
        """The props supply behind this provider's board: how
        many entries the board carries and the age of the
        NEWEST player build that carries real prop lines — the
        board's last-good age. A board served entirely from
        older builds is stale by exactly that age."""
        now = time.time() if now is None else now
        newest = None
        for ts, built in self._player_cache.values():
            if any(p.get("props") for p in built):
                if newest is None or ts > newest:
                    newest = ts
        return {"board_entries": len(self.props_board(40)),
                "newest_prop_build_age_s":
                    (now - newest) if newest is not None else None}


class FootballProvider(RealProviderMixin, SportProvider):
    sport = "football"
    api_base = "https://v1.american-football.api-sports.io"  # API-American-Football

    # League ids per the API-NFL documentation: NFL = 1, NCAA = 2.
    AF_LEAGUES = (("NFL", 1), ("NCAAF", 2))

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._init_real()

    def _af(self):
        return self._client("american-football", self.api_base)

    # -- the merged record's display name -------------------------
    def _apply_snapshots(self, g):
        """Line snapshots first (the mixin's job), then the
        merged record's display-name correction — this runs at
        every slate build and again after each game's odds land
        in _enrich, so a line that appears later in the day still
        corrects the name before the page renders from it."""
        super()._apply_snapshots(g)
        meta = (self._meta or {}).get(g.get("id"))
        if meta:
            self._correct_merged_name(g, meta)

    def _feed_team_name(self, game, meta, side):
        """The name the FEED prints for this side — the join key
        for feed payloads, whose entries can answer under a
        different team id and join only by this name (see
        _assign_stat_sides). Display may correct the merged
        record's name; joins always speak the feed's language."""
        if meta and meta.get(f"{side}_id") == _MERGED_RECORD_ID:
            return _MERGED_FEED_NAME
        return game[side]

    def _join_game(self, game, meta):
        """A copy of the game dict carrying the feed's own team
        names, for _entry_side's name fallback: box entries join
        by id first, and an entry whose id matches neither side
        must still be able to join by the name the feed prints
        on it, which is the feed's name — never the corrected
        display name."""
        join_game = dict(game)
        for side in ("away", "home"):
            join_game[side] = self._feed_team_name(game, meta, side)
        return join_game

    def _correct_merged_name(self, game, meta):
        for side in ("away", "home"):
            if meta.get(f"{side}_id") != _MERGED_RECORD_ID:
                continue
            if game.get(side) != _MERGED_FEED_NAME:
                continue
            if self._is_bulls_game(game, meta):
                game[side] = _MERGED_DISPLAY_NAME

    def _is_bulls_game(self, game, meta):
        """Tier evidence that a game on the merged record is the
        University at Buffalo's, not Buffalo State's: the feed
        hangs a betting line on the FBS game (the mapped
        fixture's line fields, snapshot-applied by the time this
        runs), or the game's box score carries entries joining
        either side of the row — the box filter's own verdict
        machinery, and the Bengals' boxes are empty. No evidence
        keeps the feed's name: an unplayed game with no line yet
        is not proof it is the Bengals'."""
        if any(game.get(k) for k in
               ("spread_now", "total_now",
                "spread_open", "total_open")):
            return True
        if game.get("status") == "upcoming":
            return False
        raw = self._af_box_score(game["id"], TTL_PLAYERS)
        if raw is None:
            return False
        entries = apisports.af_game_player_entries(raw)
        if not entries:
            return False
        join_game = self._join_game(game, meta)
        return any(_entry_side(e, join_game, meta) is not None
                   for e in entries)

    def _fetch_slate(self, date_iso=None):
        client = self._af()
        games, meta = [], {}
        any_success = False
        today = date_iso or apisports.denver_today().isoformat()
        for league_name, league_id in self.AF_LEAGUES:
            raw = None
            for season in (apisports.current_season_year(),
                           apisports.current_season_year() - 1):
                raw = client.get("/games", {
                    "league": league_id, "season": season,
                    "date": today, "timezone": "America/Denver",
                }, ttl=self._league_ttl(league_name))
                if raw:
                    break
            if raw is None:
                # League fetch failed: no games for this league,
                # never mock games (Dec 11, 2026 honesty fix;
                # AOBE_ALLOW_MOCK=1 restores fixtures for tests).
                if _allow_mock():
                    games.extend(g for g in self._mock_games
                                 if g["league"] == league_name)
                continue
            any_success = True
            pairs = [p for p in (apisports.map_af_game(r, league_name)
                                 for r in raw) if p]
            if not pairs and league_name == "NCAAF":
                # An empty success for college is likelier a wrong
                # league id than a gameless day in season; either way
                # the honest slate is empty — never mock games.
                if _allow_mock():
                    games.extend(g for g in self._mock_games
                                 if g["league"] == "NCAAF")
                continue
            for g, m in pairs:
                games.append(g)
                meta[g["id"]] = m
        if not any_success:
            return None
        return games, meta

    def _fetch_stats(self, game, meta):
        if game["status"] == "upcoming":
            # An upcoming game has no box score, so the per-game
            # endpoint can only answer empty — the glance grid's
            # heading promises season rates for these games, and
            # Hawk's Edge pools upcoming games' stats, so fill from
            # each team's season statistics instead. (Dec 15, 2026:
            # before this, EVERY upcoming game page showed an empty
            # grid and the Edge board could never fill before
            # tip-off.)
            return self._fetch_af_season_stats(game, meta)
        # Statpad transition (Dec 22, 2026): under
        # STATS_PRIMARY=statpad the co-source answers first
        # and API-Sports becomes the fallback below. In the
        # default arrangement this block is skipped and
        # Statpad only fills the gaps at the returns.
        if statpad.primary_mode():
            filled = self._statpad_gap_fill(game, meta)
            if filled:
                return filled
        # Dec 22, 2026 (rate-limit fix): a final's team stats can
        # never change again, so they cache for
        # TTL_GAME_STATS_FINAL instead of being re-bought all
        # day; and a refusal is negative-cached for
        # TTL_PLAYER_FAIL, so while the vendor is refusing, the
        # enrich cadence serves the honest empty grid from the
        # failure cache instead of re-buying the refusal.
        stats_ttl = TTL_GAME_STATS_FINAL \
            if game["status"] == "final" else TTL_GAME_STATS
        client = self._af()
        raw = _get_laned(client, "/games/statistics/teams",
                         {"game": game["id"]}, stats_ttl,
                         apisports.TTL_PLAYER_FAIL, "page",
                         apisports.TTL_PLAYER_FAIL)
        served = {"game": game["id"]}
        if not raw and not _twin_refused(
                client, "/games/statistics/teams", "page"):
            # Dec 22, 2026 (landing fix): this call never had
            # the param-spelling fallback the players call got.
            # The players endpoint's documented param is "id";
            # if the teams endpoint wants the same spelling,
            # asking only with "game" draws an empty answer
            # forever and the grid can never land. Try "id"
            # once on failure — twin-guarded exactly like the
            # basketball helper, so under a rate limit it can
            # never double the burn.
            raw = _get_laned(client, "/games/statistics/teams",
                             {"id": game["id"]}, stats_ttl,
                             apisports.TTL_PLAYER_FAIL, "page",
                             apisports.TTL_PLAYER_FAIL)
            served = {"id": game["id"]}
        # Safeguards (Dec 22, 2026): remember whether the answer
        # was served stale, so _enrich can label the page.
        self._stats_serve[game["id"]] = _serve_stale_age(
            client, "/games/statistics/teams", served) \
            if raw is not None else None
        if not raw:
            self._note_stats_shape(game["id"], raw, meta, None,
                                   client=client)
            # Statpad transition (Dec 22, 2026): the primary
            # answered empty — the gap-filler gets the game
            # before the honest empty does.
            return self._statpad_gap_fill(game, meta)
        if game["status"] == "live":
            minutes = apisports.af_minutes_elapsed(meta)
        elif game["status"] == "final":
            minutes = 60.0
        else:
            minutes = None
        mapped = apisports.map_af_team_stats(
            raw, meta["home_id"], meta["away_id"], minutes,
            home_name=self._feed_team_name(game, meta, "home"),
            away_name=self._feed_team_name(game, meta, "away"))
        self._note_stats_shape(
            game["id"], raw, meta, mapped,
            home_name=self._feed_team_name(game, meta, "home"),
            away_name=self._feed_team_name(game, meta, "away"))
        # Statpad transition (Dec 22, 2026): an answer the
        # mapper could not use is an empty grid by another
        # name — the gap-filler gets those games too.
        return mapped or self._statpad_gap_fill(game, meta)

    def _fetch_af_season_stats(self, game, meta):
        """Season-rate glance stats for an upcoming football game:
        /teams/statistics per side, mapped to per-game rates. Both
        sides must answer with usable labels, and only labels both
        carry are kept — the same contract as the per-game mapper.
        A side the endpoint cannot describe stays absent (the whole
        grid hides) rather than showing totals dressed as rates."""
        client = self._af()
        per_side = {}
        for side in ("away", "home"):
            tid = meta[f"{side}_id"]
            # Dec 25, 2026 (pipe fix, diagnosis 4c): the
            # empty-negative TTL the laned team-stats calls
            # already carry. Without it, a vendor 200-with-
            # empty was cached as a success and replaced the
            # last-good season answer for the full TTL —
            # one empty answer poisoned this team's season
            # source for 900s. With it, the empty answer
            # negative-caches briefly and the previous good
            # entry keeps serving, labeled stale.
            raw = client.get(
                "/teams/statistics",
                {"league": meta.get("league_id"),
                 "season": meta["season"], "team": tid},
                ttl=TTL_PLAYERS,
                empty_neg_ttl=apisports.TTL_PLAYER_FAIL)
            labels = apisports.map_af_season_team_stats(
                raw, team_id=tid,
                team_name=self._feed_team_name(game, meta, side))
            if not labels:
                return None
            per_side[side] = labels
        common = [k for k in per_side["away"] if k in per_side["home"]]
        if not common:
            return None
        # Safeguards: the grid is stale when either side's season
        # answer was; its age is the older of the two.
        stale_ages = []
        for side in ("away", "home"):
            age = _serve_stale_age(
                client, "/teams/statistics",
                {"league": meta.get("league_id"),
                 "season": meta["season"],
                 "team": meta[f"{side}_id"]})
            if age is not None:
                stale_ages.append(age)
        self._stats_serve[game["id"]] = \
            max(stale_ages) if stale_ages else None
        return {side: {k: per_side[side][k] for k in common}
                for side in ("away", "home")}

    def _fetch_lines(self, game, meta, ttl=TTL_ODDS):
        raw = self._af().get("/odds", {"game": game["id"]}, ttl=ttl)
        if raw is None:
            return None, None
        return apisports.parse_soccer_style_lines(raw)

    def _fetch_injuries(self, game, meta):
        out = []
        for side, key in (("away", "away_id"), ("home", "home_id")):
            raw = self._af().get(
                "/injuries", {"team": meta[key], "season": meta["season"]},
                ttl=TTL_INJURIES)
            if raw:
                out.extend(apisports.map_af_injuries(
                    raw, game[f"{side}_abbr"]))
        return out

    def _af_box_score(self, game_id, ttl):
        """Raw /games/statistics/players response for one game, or
        None on failure. The documented game parameter is "id"; the
        odds endpoint's "game" spelling is tried once if "id" comes
        back failed, so a wrong guess can never blank the section.
        An empty list is a real answer (no box score yet) and does
        NOT trigger the fallback."""
        client = self._af()
        raw = client.get("/games/statistics/players",
                         {"id": game_id}, ttl=ttl)
        if raw is None and not _twin_refused(
                client, "/games/statistics/players"):
            raw = client.get("/games/statistics/players",
                             {"game": game_id}, ttl=ttl)
        return raw

    def _fetch_live_players(self, game, meta):
        """This game's box-score lines for the game page's Live
        Player Stats section: per team, every player with offensive
        involvement, passers first, with passing / rushing /
        receiving yards front and center. Deliberately independent
        of the props layer — no history or odds required — so a game
        in progress shows its leaders from the first drive on."""
        # Same merged-name correction as _fetch_pregame: the
        # section header prints game[side] copied at build time.
        self._correct_merged_name(game, meta)
        if game["status"] not in ("live", "final"):
            return None
        entries = apisports.af_game_player_entries(
            self._af_box_score(game["id"], TTL_LIVE_PLAYERS))
        if not entries:
            return None
        by_side = {"away": [], "home": []}
        join_game = self._join_game(game, meta)
        for entry in entries:
            line = apisports.af_player_statline(entry)
            if not line:
                continue
            side = _entry_side(entry, join_game, meta)
            if side is None:
                continue
            row = _af_live_row(entry, line)
            if row:
                by_side[side].append(row)
        out = {}
        for side in ("away", "home"):
            rows = by_side[side]
            if not rows:
                continue
            rows.sort(key=lambda r: (0, -r["_pass_yds"]) if r["_pass_att"]
                      else (1, -(r["_rush_yds"] + r["_rec_yds"])))
            out[side] = {"team": game[side],
                         "abbr": game[f"{side}_abbr"],
                         "rows": rows[:10]}
        return out or None

    def _fetch_players(self, game, meta):
        # Same merged-name correction as _fetch_pregame: player
        # dicts carry game[side] copied at build time.
        self._correct_merged_name(game, meta)
        client = self._af()
        entries = apisports.af_game_player_entries(
            self._af_box_score(game["id"], TTL_LIVE_PLAYERS))
        if not entries:
            # No box score yet. An upcoming game can still carry
            # real cached Odds API lines (Dec 17, 2026: the board
            # sat empty all day before kickoff because this return
            # discarded them) — build its players pregame from
            # those lines. Live/final with no box score: unchanged.
            if game.get("status") == "upcoming":
                prop_lines = oddsapi.merge_props({}, game)
                if prop_lines:
                    built = self._fetch_af_pregame_players(
                        game, meta, prop_lines)
                    if not built:
                        # Dec 24, 2026: the API-Sports build
                        # came back empty — its client can be
                        # capped or silent while the lines are
                        # real (Dec 24: the american-football
                        # client sat at its 7000/7000 daily
                        # warm ceiling all day and the board
                        # stood empty over 34 cached lines).
                        # Statpad, the game-stats co-source,
                        # holds the same history: build from
                        # it instead of serving an empty board.
                        built = \
                            self._fetch_af_pregame_players_statpad(
                                game, meta, prop_lines)
                    return built
                # Dec 24, 2026 (round 2): a due game whose
                # lines are not cached yet used to leave NO
                # trace — the pass was indistinguishable from
                # a pass that never ran (the bowl games, the
                # morning NCAAF joined the props leagues).
                # The build logs its empty hand like every
                # other outcome (throttled per game).
                _log_props_build(game, "no-lines", 0, 0, 0, 0)
            return []
        odds_raw = client.get("/odds", {"game": game["id"]}, ttl=TTL_ODDS)
        prop_lines = apisports.parse_player_prop_lines(odds_raw) \
            if odds_raw else {}
        # The Odds API overlay (Dec 17, 2026): cached real-book
        # lines win per (player, stat) over the vendor's fragments.
        prop_lines = oddsapi.merge_props(prop_lines, game)
        by_side = {}
        join_game = self._join_game(game, meta)
        for entry in entries:
            line = apisports.af_player_statline(entry)
            if not line:
                continue
            side = _entry_side(entry, join_game, meta)
            if side is not None:
                by_side.setdefault(side, []).append((entry, line))
        jobs = []
        for side, tid in (("away", meta["away_id"]),
                          ("home", meta["home_id"])):
            ranked = sorted(by_side.get(side, []),
                            key=lambda el: _af_rank(el[1]),
                            reverse=True)[:3]
            for rank, (entry, line) in enumerate(ranked):
                jobs.append((entry, line, side, tid, rank == 0))

        def build(job):
            entry, line, side, tid, featured = job
            return self._build_af_player(entry, line, game, meta, side,
                                         tid, prop_lines,
                                         featured=featured)

        # Independent history chains, in parallel (order preserved).
        return [p for p in _parallel_map(build, jobs) if p]

    def _af_pregame_build(self, game, prop_lines, logs_for,
                          build_one, via):
        """The shared pregame-props build: candidates from one
        history source's per-side player logs, players built by
        build_one. logs_for(side) -> {pid: slot} in
        _af_team_form's slot shape; build_one(slot, side,
        featured) -> a player dict or None. The selection law
        is the one this build has always carried: a cached line
        whose slug matches no real entry on either team is
        dropped, never assigned by guess; a slug matching BOTH
        teams is ambiguous and dropped from both; at most 3
        players per side, ranked by their recent-form line,
        among only the players who actually carry a cached
        line; and a player whose history cannot support a prop
        (>= 3 games for the stat) is left off entirely. The
        slug test accepts the token-reversed alias too (Dec 24,
        2026 — the diagnosis's branch-B fix): cached_props
        indexes lines under both name orders, so a form log
        carrying the other order must not zero the join. Every
        build logs its gate counts (see _log_props_build)."""
        counts = {"form": 0, "hits": 0}

        def candidates(side):
            logs = logs_for(side) or {}
            counts["form"] += len(logs)
            best = {}
            for slot in logs.values():
                slug = apisports.slugify(slot["name"])
                if slug not in prop_lines \
                        and "-".join(reversed(slug.split("-"))) \
                        not in prop_lines:
                    continue
                vals = [_af_rank(e["stats"])
                        + 6 * (e["stats"].get("TD") or 0)
                        for e in slot["entries"]]
                rank = sum(vals) / len(vals) if vals else 0.0
                if slug not in best or rank > best[slug][0]:
                    best[slug] = (rank, slot)
            counts["hits"] += len(best)
            ranked = sorted(best.items(),
                            key=lambda kv: kv[1][0],
                            reverse=True)[:3]
            return side, ranked

        per_side = _parallel_map(candidates, ("away", "home"))
        ambiguous = ({slug for slug, _ in per_side[0][1]}
                     & {slug for slug, _ in per_side[1][1]})
        jobs = []
        for side, ranked in per_side:
            kept = [(slug, slot) for slug, (_rank, slot) in ranked
                    if slug not in ambiguous]
            for rank, (_slug, slot) in enumerate(kept):
                jobs.append((slot, side, rank == 0))

        def build(job):
            slot, side, featured = job
            return build_one(slot, side, featured)

        built = [p for p in _parallel_map(build, jobs)
                 if p and p["props"]]
        _ensure_featured(built)
        _log_props_build(
            game, via,
            sum(len(v) for v in prop_lines.values()),
            counts["form"], counts["hits"], len(built))
        return built

    def _fetch_af_pregame_players(self, game, meta, prop_lines):
        """Player dicts for an upcoming game with cached prop
        lines but no box score of its own yet — the API-Sports
        path: identity and history from _af_team_form's player
        logs (the same TTL-cached box-score crawl the pregame
        shell already runs, foreign-block rules included), each
        survivor built through _build_af_player, so the hit
        rate is the same real last-10 history a live card
        uses."""
        def logs_for(side):
            tid = meta[f"{side}_id"]
            if tid is None:
                return {}
            _results, logs = self._af_team_form(
                tid, meta,
                team_name=self._feed_team_name(game, meta, side))
            return logs

        def build_one(slot, side, featured):
            return self._build_af_player(
                slot["entry0"], slot["line0"], game, meta, side,
                meta[f"{side}_id"], prop_lines, featured=featured)

        return self._af_pregame_build(game, prop_lines, logs_for,
                                      build_one, "apisports")

    def _fetch_af_pregame_players_statpad(self, game, meta,
                                          prop_lines):
        """The Statpad pickup of the pregame build (Dec 24,
        2026): the same selection law and the same player-dict
        shape, with identity and history from Statpad's logs
        (statpad.fetch_player_logs) instead of API-Sports.
        Engaged only when the API-Sports build produced nobody
        — a capped or otherwise silent primary must not leave
        the board empty while a healthy co-source holds the
        same players' real game logs. API-Sports stays the
        primary whenever it answers."""
        if not statpad.enabled():
            return []
        try:
            logs_by_side = statpad.fetch_player_logs(
                "football", game)
        except Exception as exc:
            # Statpad's doctrine is never to raise; if it ever
            # does, the fallback misses honestly and says so in
            # the build log instead of vanishing.
            print(f"[aobe-stats] statpad player-logs raised "
                  f"{exc.__class__.__name__} for game "
                  f"{game.get('id')} ({exc})", flush=True)
            logs_by_side = None
        if not logs_by_side:
            _log_props_build(
                game, "statpad",
                sum(len(v) for v in prop_lines.values()), 0, 0, 0)
            return []

        def logs_for(side):
            return logs_by_side.get(side) or {}

        def build_one(slot, side, featured):
            return self._build_af_player_statpad(
                slot, game, side, prop_lines, featured=featured)

        return self._af_pregame_build(game, prop_lines, logs_for,
                                      build_one, "statpad")

    def _build_af_player_statpad(self, slot, game, side,
                                 prop_lines, featured):
        """One player dict from a Statpad log slot: the build
        twin of _build_af_player, with the history taken from
        the slot's own entries (the team's recent finals on
        Statpad) instead of an API-Sports history chain. The
        honesty bars are identical: fewer than 3 logged games
        builds nobody, and a prop needs >= 3 games of that stat
        behind it. The season averages come from the same
        logged games — exactly the fallback _af_player_history
        itself takes when its season endpoint gives no
        per-game rows (it fills the season series from the
        crawl), never dressed up as anything else."""
        name = slot["name"]
        entries = slot["entries"]
        if len(entries) < 3:
            return None  # not enough history for an honest hit rate
        series = {}
        for e in entries:
            for label, v in e["stats"].items():
                series.setdefault(label, []).append(v)
        season = {label: apisports.fmt_avg(vals)
                  for label, vals in series.items() if vals}
        props = []
        for market, stat, line_ in _prop_lines_for(prop_lines,
                                                   name):
            vals = series.get(stat) or []
            if len(vals) >= 3:
                props.append(apisports.build_prop_view(
                    market, stat, line_, vals[:10],
                    featured=featured and not props))
        return _player_dict(
            apisports.slugify(name), name, game[side],
            game[f"{side}_abbr"], "football", game["league"],
            apisports.af_player_position(slot["line0"],
                                         slot["entry0"]),
            game, season, entries[:10], props,
            apisports.AF_STAT_LABELS)

    def _fetch_af_pregame_players_espn(self, game, prop_lines):
        """The pipe pickup of the pregame build (cutover,
        Dec 25, 2026): the same selection law and the same
        player-dict shape, with identity and history from
        the pipe's ESPN logs (pipe.team_bundles_for_game)
        instead of a vendor. Since the cutover this is the
        ONLY history source in the serving path — the
        API-Sports and Statpad pickups remain in the tree,
        inert behind the vendor cut (apisports.py)."""
        import pipe as _pipe
        try:
            bundles = _pipe.team_bundles_for_game(game)
        except Exception:
            bundles = None
        if not bundles:
            _log_props_build(
                game, "espn-pipe",
                sum(len(v) for v in prop_lines.values()), 0, 0, 0)
            return []

        def logs_for(side):
            return (bundles.get(side) or {}).get("logs") or {}

        def build_one(slot, side, featured):
            return self._build_af_player_espn(
                slot, game, side, prop_lines, featured=featured)

        return self._af_pregame_build(game, prop_lines, logs_for,
                                      build_one, "espn-pipe")

    def _build_af_player_espn(self, slot, game, side,
                              prop_lines, featured):
        """One player dict from a pipe log slot: the build
        twin of _build_af_player_statpad — the same honesty
        bars (fewer than 3 logged games builds nobody; a
        prop needs >= 3 games of that stat behind it) and
        season averages taken from the logged games
        themselves. The one difference is position: it comes
        from the slot (the ESPN summary carries a position
        for basketball athletes; for football it prints none,
        so the slot's is "" and the card shows none — never
        a guessed one)."""
        name = slot["name"]
        entries = slot["entries"]
        if len(entries) < 3:
            return None  # not enough history for an honest hit rate
        series = {}
        for e in entries:
            for label, v in e["stats"].items():
                series.setdefault(label, []).append(v)
        season = {label: apisports.fmt_avg(vals)
                  for label, vals in series.items() if vals}
        props = []
        for market, stat, line_ in _prop_lines_for(prop_lines,
                                                   name):
            vals = series.get(stat) or []
            if len(vals) >= 3:
                props.append(apisports.build_prop_view(
                    market, stat, line_, vals[:10],
                    featured=featured and not props))
        return _player_dict(
            apisports.slugify(name), name, game[side],
            game[f"{side}_abbr"], "football", game["league"],
            slot.get("position") or "",
            game, season, entries[:10], props,
            apisports.AF_STAT_LABELS)

    def _build_af_player(self, entry, line, game, meta, side, team_id,
                         prop_lines, featured):
        player = entry.get("player") or {}
        pid, name = player.get("id"), player.get("name")
        if not pid or not name:
            return None
        log_entries, season_series = self._af_player_history(
            pid, team_id, meta)
        if len(log_entries) < 3:
            return None  # not enough history for an honest hit rate
        series = {}
        for e in log_entries:
            for label, v in e["stats"].items():
                series.setdefault(label, []).append(v)
        season = {label: apisports.fmt_avg(vals)
                  for label, vals in season_series.items() if vals}
        props = []
        for market, stat, line_ in _prop_lines_for(prop_lines,
                                                   name):
            vals = series.get(stat) or []
            if len(vals) >= 3:
                props.append(apisports.build_prop_view(
                    market, stat, line_, vals[:10],
                    featured=featured and not props))
        return _player_dict(
            apisports.slugify(name), name, game[side],
            game[f"{side}_abbr"], "football", game["league"],
            apisports.af_player_position(line, entry), game, season,
            log_entries[:10], props, apisports.AF_STAT_LABELS)

    def _af_player_history(self, pid, team_id, meta):
        """(last-10 log entries, season series) for one AF player.

        Primary source: /players/statistics?player=&season=. Whether
        that endpoint returns per-game entries or season aggregates is
        UNVERIFIED (see apisports.py): per-game entries (they carry a
        "game" ref) become the log directly, newest first by game id.
        Otherwise, crawl the team's last 10 finished games' box scores
        (one call each, cached; expensive on the free tier, and the
        client's budget guard caps the damage).
        """
        client = self._af()
        raw = client.get("/players/statistics",
                         {"player": pid, "season": meta["season"]},
                         ttl=TTL_PLAYERS)
        season_series = {}
        per_game = []
        for e in raw or []:
            st = apisports.af_player_statline(e)
            if not st:
                continue
            for label, v in st.items():
                season_series.setdefault(label, []).append(v)
            gid = (e.get("game") or {}).get("id")
            if gid:
                per_game.append((gid, e, st))
        if len(per_game) >= 3:
            per_game.sort(key=lambda t: t[0], reverse=True)
            entries = [{"date": _af_entry_date(e), "opp": "",
                        "stats": st} for _gid, e, st in per_game[:10]]
            return entries, season_series
        entries = []
        if team_id is not None:
            games_raw = client.get(
                "/games", {"team": team_id, "season": meta["season"]},
                ttl=TTL_PLAYERS)
            cands = []
            for r in games_raw or []:
                short = str(((r.get("game") or {}).get("status") or {})
                            .get("short") or "").upper()
                if short in apisports.AF_FINAL:
                    cands.append(r)
            cands.sort(key=lambda r: (r.get("game") or {}).get("id") or 0,
                       reverse=True)
            # Walk newest-first in chunks until the player's last
            # 10 games are found (30 candidates at most): a blind
            # first-10 window loses the player entirely when the
            # newest registrations carry no box score for him.
            idx = 0
            while len(entries) < 10 and idx < min(len(cands), 30):
                chunk = cands[idx:idx + 10]
                idx += len(chunk)
                boxes = _parallel_map(
                    lambda r: self._af_box_score(
                        (r.get("game") or {}).get("id"), TTL_PLAYERS),
                    chunk)
                for r, raw_box in zip(chunk, boxes):
                    if len(entries) >= 10:
                        break
                    box = apisports.af_game_player_entries(raw_box)
                    for e in box:
                        if (e.get("player") or {}).get("id") == pid:
                            st = apisports.af_player_statline(e)
                            if st:
                                entries.append({
                                    "date": _af_entry_date(r),
                                    "opp": _af_opp(r, team_id),
                                    "stats": st})
                            break
            if entries and not season_series:
                for e in entries:
                    for label, v in e["stats"].items():
                        season_series.setdefault(label, []).append(v)
        return entries, season_series

    # -- pre-game windows ------------------------------------------------
    def _af_finals_groups(self, team_id, season, league_id=None):
        """The team's finished games this season as identity
        groups (see _group_duplicate_finals): one group per real
        game, every registration of it inside, groups ordered most
        recent first by the kept registration's game id. From one
        /games call; duplicate registrations of the same game are
        grouped on the game's real-world identity (day + opponent +
        score) — see _finals_identity. The answer is scoped to
        the fixture's competition when its league is known (see
        _team_games_answer), and a row whose own league stamp
        names another competition is dropped on the row's own
        evidence."""
        def _is_final(r):
            short = str(((r.get("game") or {}).get("status") or {})
                        .get("short") or "").upper()
            return short in apisports.AF_FINAL

        raw = _team_games_answer(self._af(), team_id, season,
                                 league_id, _is_final)
        finals, identities = [], []
        for r in raw or []:
            if not _is_final(r):
                continue
            if not _row_league_matches(r, league_id):
                continue
            stamp = ((r.get("game") or {}).get("date") or {}) \
                .get("timestamp")
            finals.append(r)
            identities.append(_finals_identity(
                r.get("teams"), r.get("scores"), stamp, team_id))
        groups = _group_duplicate_finals(finals, identities)
        groups.sort(
            key=lambda g: (g[0].get("game") or {}).get("id") or 0,
            reverse=True)
        return groups

    def _af_recent_finals(self, team_id, season, league_id=None):
        """The team's finished games this season, most recent
        first, one registration per real game — the kept row of
        each identity group from _af_finals_groups."""
        return [g[0] for g in self._af_finals_groups(
            team_id, season, league_id)]

    def _af_verdicts_active(self):
        """The durable verdict store (apisports.record_af_verdict)
        is a property of the real feed: it is consulted and written
        only when the boxes come from the real API client. Stub
        clients (tests, tooling) bypass it entirely, so a fixture
        can never read or leave a verdict behind."""
        try:
            return isinstance(self._af(), apisports.ApiSportsClient)
        except Exception:
            return False

    def _af_group_probe(self, group, team_id, store=None):
        """(joined entries, box_had_foreign, box_verdict) for one
        real game, probing its registrations in order (a
        registration's box score can be empty while its twin's
        carries the players).
        joined entries: the first registration's box entries that
        join the team, or []. box_had_foreign: some probed box
        score contains a player entry that joins NEITHER side of
        its game row — a player who is in neither team of the
        game the row describes, which is the positive evidence
        that the row is another school's game wearing this team's
        record. An empty box, or a box whose entries all join
        one side or the other, is no such evidence.
        box_verdict is the merged-record evidence (see
        _AF_MAX_PLAUSIBLE_FINALS), kept distinct from the foreign
        rule above: "joined" when some probed box carries an
        entry joining EITHER side of its row; "silent" when every
        probed box fetch ANSWERED and no entry joins either side
        (empty boxes, or boxes carrying only players who belong
        to neither team in the row) — the game left no trace of
        either team it claims to be between; "unknown" when some
        probed fetch returned None (a feed error is no evidence
        about the game) or nothing could be probed at all. The
        fetches are the crawl's own, through the cached client —
        the verdict reads the same boxes the leaders crawl reads,
        never a second fetch.
        A final's box score never changes, so a definitive answer
        is written through to the durable verdict store and read
        back by every later build: a registration already proven
        to hold none of the team's entries is never re-fetched,
        and a game already proven to be the team's can never be
        un-proven by a later burst of failed fetches (Dec 15,
        2026: the first build after a deploy landed in the
        warm-up burst, three of Buffalo's boxes failed, and the
        corroborated-only rule presented the remaining ten games
        as the season — GP 10 — for the life of that build's
        cache). Only answers are stored; a failed fetch proves
        nothing and is never recorded. One stored answer is
        never read back as proof, though: a not-mine verdict
        proven by an EMPTY box — answered, yet no entry joined
        either side and none was foreign, so the box left no
        trace at all. An empty box is the one answer that can
        change (Akron's box answered empty once and the stored
        verdict then excluded Buffalo's real win there for
        good — GP 12), so such a registration is re-probed on
        every build until its box answers with entries; see
        the read-back in the loop below."""
        box_had_foreign = False
        saw_joined = False
        saw_answer = False
        saw_failure = False
        proven_joined = False
        active = self._af_verdicts_active()
        if store is None:
            store = apisports.load_af_verdicts() if active else {}
        for r in group[:3]:
            gid = (r.get("game") or {}).get("id")
            if not gid:
                continue
            key = _af_verdict_key(team_id, r) if active else None
            rec = store.get(key) if key else None
            if rec and rec.get("answered") and not rec.get("mine") \
                    and (rec.get("joined") or rec.get("foreign")):
                # Proven, and this registration holds none of the
                # team's own entries: its answer cannot change,
                # so it is never fetched again. The joined/foreign
                # requirement is the empty-box exception: a verdict
                # proven by a box WITH entries — entries joining a
                # side, or entries joining neither — is positive
                # evidence that cannot change, but a verdict whose
                # box answered EMPTY (answered, yet nothing joined
                # and nothing foreign) is the one answer that can
                # change: the feed can serve an empty box for a
                # game whose real box carries players (Dec 15,
                # 2026: Akron's box answered empty once, the
                # verdict was stored as proven, and Buffalo's real
                # 17-9 win at Akron was excluded from the season
                # for good — GP 12). An empty-box verdict therefore
                # falls through and is re-probed; the fresh answer
                # replaces the record below. This also clears any
                # empty-box verdict already sitting in the
                # production store on the first build after the
                # deploy that carries this rule — the store file
                # itself needs no surgery.
                saw_answer = True
                if rec.get("joined"):
                    saw_joined = True
                if rec.get("foreign"):
                    box_had_foreign = True
                continue
            if rec and rec.get("mine"):
                # Proven ours. The live box is still fetched below
                # for the log entries, but a failure there can no
                # longer un-prove the game.
                proven_joined = True
            raw_box = self._af_box_score(gid, TTL_PLAYERS)
            if raw_box is None:
                if not proven_joined:
                    saw_failure = True
                continue
            saw_answer = True
            entries = apisports.af_game_player_entries(raw_box)
            teams_r = r.get("teams") or {}
            side_ids = ((teams_r.get("home") or {}).get("id"),
                        (teams_r.get("away") or {}).get("id"))
            joined_either = False
            foreign = False
            for e in entries:
                if any(sid is not None and
                       _entry_belongs_to_team(e, teams_r, sid)
                       for sid in side_ids):
                    joined_either = True
                else:
                    foreign = True
            mine = [e for e in entries
                    if _entry_belongs_to_team(
                        e, r.get("teams"), team_id)]
            if joined_either:
                saw_joined = True
            if foreign:
                box_had_foreign = True
            if key:
                # Proven verdicts are monotonic: a box that once
                # carried the teams' players does not lose them.
                new_rec = {"answered": True, "joined": joined_either,
                           "mine": bool(mine), "foreign": foreign}
                if rec and rec.get("joined"):
                    new_rec["joined"] = True
                if rec and rec.get("mine"):
                    new_rec["mine"] = True
                store[key] = new_rec
                apisports.record_af_verdict(key, new_rec)
            if mine:
                return mine, box_had_foreign, "joined"
        if saw_joined or proven_joined:
            verdict = "joined"
        elif saw_failure or not saw_answer:
            verdict = "unknown"
        else:
            verdict = "silent"
        return [], box_had_foreign, verdict

    def _af_team_form(self, team_id, meta, team_name=None):
        """(results, player logs) for one team from its real games.

        results: [(points_for, points_against)] most recent first,
        over the team's real games. A /games answer can carry a
        foreign block of games under this team's record — games
        that are not duplicates of anything (so no dedupe can
        merge them) and whose scores are another school's season
        (Dec 15, 2026, Buffalo: 10 such games sat on top of the
        real 13; the "season" read GP 23 through BOTH dedupe
        fixes, byte-identical, because the rows are distinct
        games that merely share the team record). The evidence
        that separates them is already in the crawl: a real game's
        box score carries this team's players, and a foreign
        game's box score — when the feed has one — carries
        players who join NEITHER side of the row. So a game is
        excluded as foreign only on positive evidence: some
        registration's box score contains a player entry that
        joins neither side of its row, while no registration's
        box yields an entry that joins this team. A game whose
        box scores
        are all empty is no evidence at all and counts, exactly
        as before (a feed with sparse box scores must not lose
        its windows). And the exclusion applies only when at
        least one game in the answer DOES corroborate — if the
        team's own entries join nowhere (a feed-wide keying
        failure), every deduped game counts, as before. The
        crawl itself is scoped to the fixture's competition
        first (see _team_games_answer): a foreign block from
        another competition under the same record — the case
        whose box scores are empty, so the rule above can never
        see it — never enters the groups at all.
        One case survives even that: a foreign block the feed
        stamps with the SAME competition as the fixture's (the
        live Buffalo feed stamps the Bengals' games with the
        Bulls' league id, so the scoped answer holds all 23).
        When the deduped answer is longer than any real season
        can be (> _AF_MAX_PLAUSIBLE_FINALS), the merged-record
        filter arms: a game whose probed box scores are all
        "silent" — every fetch answered, and no entry joins
        either side of its row — is dropped, because a real game
        between the two teams in the row leaves at least one of
        their players in its box score, and the merged school's
        games leave none (verified on the live feed: the Bulls'
        13 boxes join, the Bengals' 10 are empty). A game whose
        box fetch failed (verdict "unknown") is re-probed once
        before any verdict is taken from it — a failed fetch is
        no evidence, and one degraded crawl must not decide the
        season (the live page read GP 15 that way: two foreign
        games kept on failed fetches, inside the plausible
        range, so a not-silent rule let the mix stand). Still
        unprobed after the retry, a game counts only when the
        corroborated ("joined") games are too few to stand as a
        season on their own: whenever the joined games alone
        are a plausible season
        (_AF_MIN_KEPT_FINALS.._AF_MAX_PLAUSIBLE_FINALS games)
        they ARE the season, and neither silent nor unknown
        games join it; when no subset is plausible the
        unfiltered answer stands. And when the filter stands,
        its verdict is the only gate — the legacy foreign
        exclusion below does not re-test the kept games. Below
        the arming count, behavior is exactly as before — an
        all-empty-box team's games all count, and a failed fetch
        there still never drops a game.
        Verdicts proven against the real feed are durable (see
        _af_group_probe): later builds read them back instead of
        re-fetching, so a corroborated season, once proven, cannot
        be un-proven by a later burst of failed fetches. And when
        the filter was armed and some games were still unprobed
        after the retry wave, the build is marked degraded for
        its team (self._af_form_degraded): the season it returns
        is the corroborated one, honestly, but provisional — the
        pregame cache gives it only a short life.
        logs: {player id: {"pid", "name", "entries", "entry0",
        "line0"}} built from the joined entries of the first 10
        corroborated games (the same crawl the props layer's
        history fallback pattern follows)."""
        groups = self._af_finals_groups(team_id, meta["season"],
                                        meta.get("league_id"))
        groups = [g for g in groups
                  if any((r.get("game") or {}).get("id") for r in g)]
        # The durable verdict store, loaded once for the whole
        # crawl: verdicts proven by earlier builds (or earlier
        # processes) are read from it, and new proofs are written
        # through to it by the probe itself.
        store = (apisports.load_af_verdicts()
                 if self._af_verdicts_active() else {})
        # Probe the games newest-first in chunks: every game gets
        # a verdict (bounded at 40 games), not just the first 10
        # the leaders need — the Season window counts games the
        # leaders never reach.
        probes = []
        idx = 0
        while idx < min(len(groups), 40):
            chunk = groups[idx:idx + 10]
            idx += len(chunk)
            probes.extend(_parallel_map(
                lambda g: self._af_group_probe(g, team_id, store),
                chunk))
        probes.extend([([], False, "unknown")]
                      * (len(groups) - len(probes)))
        # The merged-record filter, armed only by an impossible
        # season length (see the docstring). Unprobed games get
        # one retry wave first: a failed fetch is no evidence,
        # and a cold crawl's timeouts must not decide a merged
        # record's season — failed fetches are not cached, so
        # the retry is a genuinely fresh attempt (Dec 15, 2026:
        # the live page read Season GP 15, not the corroborated
        # 13 — foreign games kept on "unknown" verdicts from a
        # degraded first crawl, inside the plausible range, so
        # the old not-silent rule let the mixed season stand).
        # The season is then built from the CORROBORATED games
        # (verdict "joined") whenever they alone are a plausible
        # season — the only subset provably one team's. The
        # uncorroborated ("unknown") games are admitted only
        # when the corroborated set is too thin to stand on its
        # own, and if neither subset is plausible the unfiltered
        # answer stands, exactly as before. When the filter
        # stands, its verdict is the single gate for BOTH the
        # results windows and the leaders logs below: the legacy
        # foreign re-test does not run on the kept games (its
        # name-sensitive join can drop a real game the verdict
        # already corroborated through the other side's entries).
        filter_stood = False
        armed = len(groups) > _AF_MAX_PLAUSIBLE_FINALS
        unknowns_left = 0
        if armed:
            unknown = [i for i, p in enumerate(probes)
                       if p[2] == "unknown"]
            if unknown:
                retried = _parallel_map(
                    lambda i: self._af_group_probe(groups[i],
                                                   team_id, store),
                    unknown)
                for i, p in zip(unknown, retried):
                    if p[2] != "unknown":
                        probes[i] = p
            unknowns_left = sum(1 for p in probes
                                if p[2] == "unknown")
            joined = [(g, p) for g, p in zip(groups, probes)
                      if p[2] == "joined"]
            kept = [(g, p) for g, p in zip(groups, probes)
                    if p[2] != "silent"]
            if _AF_MIN_KEPT_FINALS <= len(joined) \
                    <= _AF_MAX_PLAUSIBLE_FINALS:
                chosen = joined
            elif _AF_MIN_KEPT_FINALS <= len(kept) \
                    <= _AF_MAX_PLAUSIBLE_FINALS:
                chosen = kept
            else:
                chosen = None
            if chosen is not None:
                groups = [g for g, _p in chosen]
                probes = [p for _g, p in chosen]
                filter_stood = True
        # A season decided while some of its games were still
        # unprobed is provisional: the pregame build that carries
        # it earns a short cache life, so the next look re-checks
        # within a minute instead of presenting the partial season
        # as settled for the full player TTL (Dec 15, 2026 — the
        # GP 10 build sat unchanged across two reads twelve
        # minutes apart, inside one cache entry).
        self._af_form_degraded[team_id] = bool(armed and unknowns_left)
        any_verified = any(mine for mine, _had, _v in probes)
        results, logs = [], {}
        gathered = 0
        for group, (mine, box_had_foreign, _verdict) in zip(
                groups, probes):
            foreign = (not filter_stood and any_verified
                       and not mine and box_had_foreign)
            if foreign:
                continue
            score = _finals_group_result(group, team_id, team_name)
            if score is not None:
                results.append(score)
            if not mine or gathered >= 10:
                continue
            gathered += 1
            for e in mine:
                st = apisports.af_player_statline(e)
                if not st:
                    continue
                player = e.get("player") or {}
                pid, name = player.get("id"), player.get("name")
                if pid is None or not name:
                    continue
                slot = logs.get(pid)
                if slot is None:
                    slot = logs[pid] = {
                        "pid": pid, "name": name, "entries": [],
                        "entry0": e, "line0": st}
                slot["entries"].append({"stats": _with_td(st)})
        return results, logs

    def _af_season_log(self, pid, meta):
        """Full-season per-game entries for one player from the
        season-scoped /players/statistics endpoint — the ONLY source
        the Season window is ever built from. Entries without a game
        ref are not per-game data (a season aggregate row cannot be
        averaged into a per-game number) and are skipped; when no
        per-game entries answer, the window is omitted (None)."""
        raw = self._af().get("/players/statistics",
                             {"player": pid, "season": meta["season"]},
                             ttl=TTL_PLAYERS)
        per_game = []
        for e in raw or []:
            gid = (e.get("game") or {}).get("id")
            if not gid:
                continue
            st = apisports.af_player_statline(e)
            if st:
                per_game.append((gid, st))
        if not per_game:
            return None
        per_game.sort(key=lambda t: t[0], reverse=True)
        return [{"stats": _with_td(st)} for _gid, st in per_game]

    def _fetch_pregame(self, game, meta):
        # The leaders header below prints game[side] copied at
        # build time, and this build can run before the slate
        # dict's own correction landed (a first view in a deploy's
        # warm-up, before any odds or snapshot gave the game its
        # tier evidence): the page header re-renders from the live
        # dict and read "Buffalo" while the cached leaders block
        # kept the feed's "Buffalo State" for its whole cache life
        # (Dec 15, 2026). Run the same correction the header path
        # runs — same rule, same function — before any name is
        # copied out of the dict.
        self._correct_merged_name(game, meta)
        degraded = {}

        def build_team(side):
            tid = meta[f"{side}_id"]
            results, logs = (self._af_team_form(
                tid, meta,
                team_name=self._feed_team_name(game, meta, side))
                if tid is not None else ([], {}))
            degraded[side] = bool(
                tid is not None
                and self._af_form_degraded.get(tid))

            def rank(slot):
                vals = [_af_rank(e["stats"])
                        + 6 * (e["stats"].get("TD") or 0)
                        for e in slot["entries"]]
                return sum(vals) / len(vals) if vals else 0.0

            ranked = sorted(logs.values(), key=rank, reverse=True)[:4]
            season_logs = _parallel_map(
                lambda slot: self._af_season_log(slot["pid"], meta),
                ranked)
            leaders = []
            for slot, season_log in zip(ranked, season_logs):
                windows = player_windows(slot["entries"], season_log,
                                         FB_LEADER_LABELS)
                leaders.append({
                    "name": slot["name"],
                    "position": apisports.af_player_position(
                        slot["line0"], slot["entry0"]),
                    "slug": apisports.slugify(slot["name"]),
                    "windows": windows,
                    "window_rows": window_rows(windows),
                })
            return {"side": side, "team": game[side],
                    "abbr": game[f"{side}_abbr"],
                    "leaders": leaders,
                    "team_windows": team_windows(results)}

        # Independent team chains — in parallel, not in sequence.
        teams = _parallel_map(build_team, ("away", "home"))
        self._pregame_degraded[game["id"]] = any(degraded.values())
        return _pregame_shell(game, "football", teams)

    def _fetch_scoring_window(self, game, meta):
        """Season scoring window for the Edge board from the
        results half of _af_team_form — the full merged-record
        machinery (scoped answer, box verdicts, the armed
        filter), exactly as the shell build computes it; only
        the leaders and their season logs are skipped, since
        the board never reads them. A side the form cannot
        describe keeps the whole game out, same as the shell."""
        per_side = {}
        degraded = False
        for side in ("away", "home"):
            tid = meta[f"{side}_id"]
            if tid is None:
                return None
            results, _logs = self._af_team_form(
                tid, meta,
                team_name=self._feed_team_name(game, meta, side))
            degraded = degraded or bool(
                self._af_form_degraded.get(tid))
            season = (team_windows(results) or {}).get("season")
            if not season:
                return None
            pf = _stat_value(season.get("pf"))
            pa = _stat_value(season.get("pa"))
            if pf is None or pa is None:
                return None
            per_side[side] = (pf, pa)
        self._scoring_degraded[game["id"]] = degraded
        return (per_side["away"][0], per_side["away"][1],
                per_side["home"][0], per_side["home"][1])


class BasketballProvider(RealProviderMixin, SportProvider):
    sport = "basketball"
    # API-Basketball v1 carries ALL the site's basketball leagues on
    # the one Pro plan the site already pays for: NBA = league 12,
    # NCAA = 116, WNBA = league 13 (wired Dec 10, 2026 ahead of its
    # May season; see BB_WNBA_LEAGUE_ID for the confirmation note).
    # The standalone API-NBA v2 product (v2.nba.api-sports.io) is
    # deliberately NOT used — it sits on a free plan that refuses the
    # current season and served frozen scores (rewired Dec 10, 2026).
    api_base = "https://v1.basketball.api-sports.io"  # API-Basketball

    BB_NBA_LEAGUE_ID = 12    # confirmed — see apisports.py docstring
    BB_NCAA_LEAGUE_ID = 116  # confirmed live Dec 10, 2026
    # WNBA on API-Basketball v1. The id follows the vendor's league
    # numbering (12 NBA, 13 WNBA) but could NOT be confirmed from
    # this build environment — the API key lives only in the Render
    # env, and the WNBA is dark until its May 2027 season anyway.
    # The wiring is safe if the id is wrong: _fetch_slate treats a
    # failed or empty fetch for one league as that league's failure
    # only, and there are deliberately NO mock WNBA games, so a
    # wrong id degrades to an empty WNBA slate — never an error,
    # never fake games.
    BB_WNBA_LEAGUE_ID = 13   # UNCONFIRMED — verify at May tip-off

    # (league name, API-Basketball league id, abbreviation table).
    # The NBA table covers v1 team objects that omit a "code"; the
    # NCAA passes None and maps exactly as it always has. The WNBA
    # passes None the same way (its payloads carry team codes).
    BB_LEAGUES = (("NBA", BB_NBA_LEAGUE_ID, apisports.NBA_CODES),
                  ("NCAAB", BB_NCAA_LEAGUE_ID, None),
                  ("WNBA", BB_WNBA_LEAGUE_ID, None))

    @staticmethod
    def _bb_seasons(league_name):
        """Season strings to try for one league, best guess first.
        The fall leagues key by span ("2025-2026"); the WNBA is a
        summer league and the vendor keys it by calendar year, so
        its candidates are built from the calendar year instead.
        The fall leagues also carry the bare start year ("2026")
        as a last candidate: a league whose season registration
        uses the other spelling must not stay dark over a string
        (added Dec 13, 2026 — the NBA board sat empty in
        production while the NCAA, on the span spelling, worked;
        see _fetch_slate's date-only fallback for the other half
        of that fix)."""
        if league_name == "WNBA":
            year = apisports.denver_today().year
            return (str(year), apisports.bb_season_span(year - 1),
                    str(year - 1))
        return (apisports.bb_season_span(),
                apisports.bb_season_span(
                    apisports.current_season_year() - 1),
                str(apisports.current_season_year()))

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._init_real()

    def _bb(self):
        return self._client("basketball", self.api_base)

    def _fetch_slate(self, date_iso=None):
        # Both leagues come from API-Basketball v1 on Denver's date
        # (the v1 "date" + "timezone" parameters do the day-slicing
        # server-side, exactly as the NCAA path always worked). Any
        # failure or empty success falls back to that league's mock
        # slate only — never the whole sport.
        games, meta = [], {}
        any_success = False
        today = date_iso or apisports.denver_today().isoformat()
        for league_name, league_id, code_table in self.BB_LEAGUES:
            raw = None
            seasons = self._bb_seasons(league_name)
            for season in seasons:
                raw = self._bb().get("/games", {
                    "league": league_id, "season": season,
                    "date": today, "timezone": "America/Denver",
                }, ttl=self._league_ttl(league_name))
                if raw:
                    break
            if not raw:
                # Date-only fallback (Dec 13, 2026): /games accepts
                # a date with no season at all, and a wrong season
                # string filters a real slate down to nothing —
                # the production NBA board sat empty for days on
                # exactly this failure shape while the NCAA worked
                # on the same key, host and plan. One extra call
                # per league per slate build, only when every
                # season attempt came back failed or empty.
                raw = self._bb().get("/games", {
                    "league": league_id,
                    "date": today, "timezone": "America/Denver",
                }, ttl=self._league_ttl(league_name))
                if not raw:
                    # Say it in the log, by league: an empty board
                    # with no trace is how the NBA outage hid.
                    # (An empty list here is a successful-but-empty
                    # answer; None means every attempt failed —
                    # the client's own lines above name the errors.)
                    print(f"[aobe-stats] basketball: {league_name} "
                          f"(league {league_id}) returned no games "
                          f"for {today} — seasons tried: "
                          f"{', '.join(seasons)}; date-only tried. "
                          f"If the other leagues answer on this key, "
                          f"check the API-Basketball dashboard for "
                          f"this league's coverage and seasons.",
                          flush=True)
            if raw is None:
                # League fetch failed: no games for this league,
                # never mock games (Dec 11, 2026 honesty fix — the
                # mock slate's frozen Phoenix @ Denver game sat
                # "LIVE · Q4 · 3:41" on the NBA board for a day;
                # AOBE_ALLOW_MOCK=1 restores fixtures for tests).
                if _allow_mock():
                    games.extend(g for g in self._mock_games
                                 if g["league"] == league_name)
                continue
            any_success = True
            pairs = [p for p in (apisports.map_bb_game(
                        r, league_name, code_table) for r in raw) if p]
            if not pairs:
                # An empty success is likelier a wrong league id than
                # a gameless day in season; either way the honest
                # slate for this league is empty — never mock games.
                if _allow_mock():
                    games.extend(g for g in self._mock_games
                                 if g["league"] == league_name)
                continue
            for g, m in pairs:
                games.append(g)
                meta[g["id"]] = m
        if not any_success:
            return None
        return games, meta

    def _fetch_stats(self, game, meta):
        # One path for both leagues: API-Basketball v1 team statistics
        # (the mapper derives pace/ratings from the counting stats;
        # for a 48-minute NBA game possessions ≈ pace, so the same
        # derivation lands on the NBA's scale too). The documented
        # game parameter for this endpoint is "id" (the vendor's
        # sample request sends {"id": ...}); "game" — the odds
        # endpoint's spelling — is tried once on failure, the same
        # defensive pattern as _bb_box_score.
        client = self._bb()
        if game["status"] == "upcoming":
            # No box score exists yet for an upcoming game; the
            # glance grid promises season rates, so aggregate each
            # team's own recent finals instead (see football).
            return self._fetch_bb_season_stats(game, meta)
        # Statpad transition (Dec 22, 2026): under
        # STATS_PRIMARY=statpad the co-source answers first
        # and API-Sports becomes the fallback below. In the
        # default arrangement this block is skipped and
        # Statpad only fills the gaps at the returns.
        if statpad.primary_mode():
            filled = self._statpad_gap_fill(game, meta)
            if filled:
                return filled
        # Dec 22, 2026 (rate-limit fix): finals cache for
        # TTL_GAME_STATS_FINAL, as on the football side — a
        # final's numbers never change again.
        stats_ttl = TTL_GAME_STATS_FINAL \
            if game["status"] == "final" else TTL_GAME_STATS
        raw = self._bb_game_team_stats_raw(game["id"], stats_ttl)
        if not raw:
            self._note_stats_shape(game["id"], raw, meta, None,
                                   client=self._bb())
            # Statpad transition (Dec 22, 2026): the primary
            # answered empty — the gap-filler gets the game
            # before the honest empty does.
            return self._statpad_gap_fill(game, meta)
        mapped = apisports.map_bb_team_stats(
            raw, meta["home_id"], meta["away_id"],
            home_name=game["home"], away_name=game["away"])
        self._note_stats_shape(
            game["id"], raw, meta, mapped,
            home_name=game["home"], away_name=game["away"])
        # Statpad transition (Dec 22, 2026): an answer the
        # mapper could not use is an empty grid by another
        # name — the gap-filler gets those games too.
        return mapped or self._statpad_gap_fill(game, meta)

    def _bb_game_team_stats_raw(self, game_id, ttl, lane="page"):
        """Raw /games/statistics/teams response for one game. The
        documented game parameter is "id"; "game" — the odds
        endpoint's spelling — is tried once on failure. Two
        Dec 22, 2026 rate-limit guards: a failure is
        negative-cached for TTL_PLAYER_FAIL (this helper also
        feeds the upcoming-game season aggregation, which fans
        out up to 20 of these calls per game), and the twin
        spelling is skipped when the first call just drew the
        vendor's rate limit — then it could only buy a second
        refusal (see _twin_refused)."""
        client = self._bb()
        raw = _get_laned(client, "/games/statistics/teams",
                         {"id": game_id}, ttl,
                         apisports.TTL_PLAYER_FAIL, lane,
                         apisports.TTL_PLAYER_FAIL)
        served = {"id": game_id}
        if raw is None and not _twin_refused(
                client, "/games/statistics/teams", lane):
            raw = _get_laned(client, "/games/statistics/teams",
                             {"game": game_id}, ttl,
                             apisports.TTL_PLAYER_FAIL, lane,
                             apisports.TTL_PLAYER_FAIL)
            served = {"game": game_id}
        # Safeguards (Dec 22, 2026): record which spelling
        # answered and whether its data was served stale, keyed
        # by the game the stats describe — _fetch_stats (the
        # page game) and _fetch_bb_season_stats (its finals) read
        # it back from _stats_serve.
        self._stats_serve[game_id] = _serve_stale_age(
            client, "/games/statistics/teams", served) \
            if raw is not None else None
        return raw

    def _fetch_bb_season_stats(self, game, meta):
        """Season-rate glance stats for an upcoming basketball game,
        aggregated from each team's recent finals: the counting
        stats of the team's last 10 finished games summed, then the
        same ratings derivation as a single game (ratios hold at
        season scale; Pace divides by games played). A team with no
        usable finals keeps the whole grid absent — never totals
        dressed as rates, never another team's numbers."""
        per_side = {}
        final_ids = []
        for side in ("away", "home"):
            tid = meta[f"{side}_id"]
            finals = self._bb_recent_finals(
                tid, meta["season"], meta.get("league_id"))[:10]
            final_ids.extend(r.get("id") for r in finals)
            totals, played = {}, 0
            raws = _parallel_map(
                lambda r: self._bb_game_team_stats_raw(
                    r.get("id"), TTL_PLAYERS, lane="aggregate"),
                finals)
            for raw in raws:
                flat = apisports.bb_team_flat(raw, tid, game[side])
                if flat is None:
                    continue
                played += 1
                for k, v in flat.items():
                    if isinstance(v, (int, float)):
                        totals[k] = totals.get(k, 0) + v
            if not played:
                return None
            per_side[side] = (apisports._bb_stat_inputs(totals), played)
        # Safeguards: fold the finals' serve records into this
        # game's — the aggregated grid is stale when any final
        # behind it was, at the oldest such age.
        stale_ages = []
        for fid in final_ids:
            age = self._stats_serve.pop(fid, None)
            if age is not None:
                stale_ages.append(age)
        self._stats_serve[game["id"]] = \
            max(stale_ages) if stale_ages else None
        return apisports.bb_labels_pair(
            per_side["home"][0], per_side["away"][0],
            home_games=per_side["home"][1],
            away_games=per_side["away"][1])

    def _fetch_lines(self, game, meta, ttl=TTL_ODDS):
        # Game ids ARE API-Basketball v1 ids now (both leagues), so
        # the v1 odds endpoint answers directly — no cross-product
        # team-name matching, and no call to the v2 host.
        raw = self._bb().get("/odds", {"game": game["id"]},
                             ttl=ttl)
        return apisports.parse_soccer_style_lines(raw) \
            if raw else (None, None)

    def _fetch_injuries(self, game, meta):
        # API-Basketball v1 documents no injuries endpoint; the game
        # page shows "No injuries reported" for real basketball games
        # until a source exists.
        return []

    def _fetch_players(self, game, meta):
        return self._fetch_bb_players(game, meta)

    def _bb_box_score(self, game_id, ttl):
        """Raw /games/statistics/players response for one game, or
        None on failure. The documented game parameter is "id" —
        the vendor's own sample request for this endpoint sends
        {"id": "391053"}; "game" is the ODDS endpoint's parameter.
        (The football build found the same wrong-param disease on
        its host: asking with "game" silently returned nothing and
        the section stayed empty.) The "game" spelling is tried
        once if "id" comes back failed, so a wrong guess can never
        blank the section. An empty list is a real answer (no box
        score yet) and does NOT trigger the fallback. Callers
        normalize the entries through
        apisports.bb_game_player_entries."""
        client = self._bb()
        raw = client.get("/games/statistics/players",
                         {"id": game_id}, ttl=ttl)
        if raw is None and not _twin_refused(
                client, "/games/statistics/players"):
            raw = client.get("/games/statistics/players",
                             {"game": game_id}, ttl=ttl)
        return raw

    def _fetch_live_players(self, game, meta):
        """This game's box-score lines for the game page's Live
        Player Stats section: per team, the players actually
        producing — points / rebounds / assists front and center,
        minutes and shooting in the sub-line. Deliberately
        independent of the props layer (no history or odds
        required), so a game in progress shows its leaders from the
        first quarter on. The mixin refreshes live games on
        TTL_LIVE_PLAYERS, so the lines move with the 15-second page
        reload."""
        if game["status"] not in ("live", "final"):
            return None
        entries = apisports.bb_game_player_entries(
            self._bb_box_score(game["id"], TTL_LIVE_PLAYERS))
        if not entries:
            return None
        by_side = {"away": [], "home": []}
        for entry in entries:
            line = apisports.bb_player_statline(entry)
            if not line:
                continue
            side = _entry_side(entry, game, meta)
            if side is None:
                continue
            row = _bb_live_row(entry, line)
            if row:
                by_side[side].append(row)
        out = {}
        for side in ("away", "home"):
            rows = by_side[side]
            if not rows:
                continue
            rows.sort(key=lambda r: -r["_pts"])
            out[side] = {"team": game[side],
                         "abbr": game[f"{side}_abbr"],
                         "rows": rows[:8]}
        return out or None

    # -- Basketball players (API-Basketball v1) — NBA + NCAAB -----------
    def _fetch_bb_players(self, game, meta):
        client = self._bb()
        entries = apisports.bb_game_player_entries(
            self._bb_box_score(game["id"], TTL_LIVE_PLAYERS))
        if not entries:
            # The basketball twin of the football pregame path
            # above: cached Odds API lines + an upcoming game
            # build pregame; live/final with no box score is
            # unchanged.
            if game.get("status") == "upcoming":
                prop_lines = oddsapi.merge_props({}, game)
                if prop_lines:
                    built = self._fetch_bb_pregame_players(
                        game, meta, prop_lines)
                    if not built:
                        # Dec 24, 2026: the basketball twin of
                        # the football fallback in _fetch_players
                        # — a capped or silent API-Basketball
                        # client must not empty the board while
                        # Statpad holds the same history.
                        built = \
                            self._fetch_bb_pregame_players_statpad(
                                game, meta, prop_lines)
                    return built
                # Dec 24, 2026 (round 2): the no-lines build
                # line, basketball twin of the football one
                # above — a due game's pass must leave a
                # trace even when no lines are cached yet.
                _log_props_build(game, "no-lines", 0, 0, 0, 0)
            return []
        odds_raw = client.get("/odds", {"game": game["id"]}, ttl=TTL_ODDS)
        prop_lines = apisports.parse_player_prop_lines(odds_raw) \
            if odds_raw else {}
        # The Odds API overlay (Dec 17, 2026): the vendor carries
        # no basketball player lines at all, so this is the only
        # source that can fill an NBA card's props.
        prop_lines = oddsapi.merge_props(prop_lines, game)
        by_side = {}
        for entry in entries:
            line = apisports.bb_player_statline(entry)
            if line:
                side = _entry_side(entry, game, meta)
                if side is not None:
                    by_side.setdefault(side, []).append((entry, line))
        jobs = []
        for side, tid in (("away", meta["away_id"]),
                          ("home", meta["home_id"])):
            ranked = sorted(by_side.get(side, []),
                            key=lambda el: el[1].get("Pts", 0),
                            reverse=True)[:3]
            for rank, (entry, _line) in enumerate(ranked):
                jobs.append((entry, side, tid, rank == 0))

        def build(job):
            entry, side, tid, featured = job
            return self._build_bb_player(entry, game, meta, side, tid,
                                         prop_lines, featured=featured)

        # Each build is its own chain of history calls; the chains
        # are independent, so they run in parallel — input order,
        # and with it the featured flags, is preserved.
        return [p for p in _parallel_map(build, jobs) if p]

    def _bb_pregame_build(self, game, prop_lines, logs_for,
                          build_one, via):
        """The basketball twin of _af_pregame_build: candidates
        from one history source's per-side player logs, players
        built by build_one(slot, side, featured). Only players
        carrying a cached line (either name order — see
        _af_pregame_build), at most 3 per side ranked by recent
        Pts+Reb+Ast, ambiguous both-teams slugs dropped, and a
        player whose history cannot support a prop (>= 3 games
        for the stat) left off. Every build logs its gate
        counts (see _log_props_build)."""
        counts = {"form": 0, "hits": 0}

        def candidates(side):
            logs = logs_for(side) or {}
            counts["form"] += len(logs)
            best = {}
            for slot in logs.values():
                slug = apisports.slugify(slot["name"])
                if slug not in prop_lines \
                        and "-".join(reversed(slug.split("-"))) \
                        not in prop_lines:
                    continue
                vals = [(e["stats"].get("Pts", 0)
                         + e["stats"].get("Reb", 0)
                         + e["stats"].get("Ast", 0))
                        for e in slot["entries"]]
                rank = sum(vals) / len(vals) if vals else 0.0
                if slug not in best or rank > best[slug][0]:
                    best[slug] = (rank, slot)
            counts["hits"] += len(best)
            ranked = sorted(best.items(),
                            key=lambda kv: kv[1][0],
                            reverse=True)[:3]
            return side, ranked

        per_side = _parallel_map(candidates, ("away", "home"))
        ambiguous = ({slug for slug, _ in per_side[0][1]}
                     & {slug for slug, _ in per_side[1][1]})
        jobs = []
        for side, ranked in per_side:
            kept = [(slug, slot) for slug, (_rank, slot) in ranked
                    if slug not in ambiguous]
            for rank, (_slug, slot) in enumerate(kept):
                jobs.append((slot, side, rank == 0))

        def build(job):
            slot, side, featured = job
            return build_one(slot, side, featured)

        built = [p for p in _parallel_map(build, jobs)
                 if p and p["props"]]
        _ensure_featured(built)
        _log_props_build(
            game, via,
            sum(len(v) for v in prop_lines.values()),
            counts["form"], counts["hits"], len(built))
        return built

    def _fetch_bb_pregame_players(self, game, meta, prop_lines):
        """The basketball twin of _fetch_af_pregame_players:
        identity from _bb_team_form's recent-finals player logs
        (the pregame shell's own TTL-cached crawl), built
        through _build_bb_player so hit rates are the real
        last-10 history."""
        def logs_for(side):
            tid = meta[f"{side}_id"]
            if tid is None:
                return {}
            _results, logs = self._bb_team_form(
                tid, meta, team_name=game[side])
            return logs

        def build_one(slot, side, featured):
            # _build_bb_player reads only the player identity
            # off the entry; that identity is the real one
            # from the team's recent box scores.
            entry = {"player": {"id": slot["pid"],
                                "name": slot["name"]}}
            return self._build_bb_player(
                entry, game, meta, side, meta[f"{side}_id"],
                prop_lines, featured=featured)

        return self._bb_pregame_build(game, prop_lines, logs_for,
                                      build_one, "apisports")

    def _fetch_bb_pregame_players_statpad(self, game, meta,
                                          prop_lines):
        """The Statpad pickup of the basketball pregame build
        (Dec 24, 2026): the twin of
        _fetch_af_pregame_players_statpad — engaged only when
        the API-Sports build produced nobody, so a capped
        basketball client cannot empty the board while Statpad
        holds the same players' real game logs."""
        if not statpad.enabled():
            return []
        try:
            logs_by_side = statpad.fetch_player_logs(
                "basketball", game)
        except Exception as exc:
            print(f"[aobe-stats] statpad player-logs raised "
                  f"{exc.__class__.__name__} for game "
                  f"{game.get('id')} ({exc})", flush=True)
            logs_by_side = None
        if not logs_by_side:
            _log_props_build(
                game, "statpad",
                sum(len(v) for v in prop_lines.values()), 0, 0, 0)
            return []

        def logs_for(side):
            return logs_by_side.get(side) or {}

        def build_one(slot, side, featured):
            return self._build_bb_player_statpad(
                slot, game, side, prop_lines, featured=featured)

        return self._bb_pregame_build(game, prop_lines, logs_for,
                                      build_one, "statpad")

    def _build_bb_player_statpad(self, slot, game, side,
                                 prop_lines, featured):
        """One player dict from a Statpad log slot: the build
        twin of _build_bb_player, with the history taken from
        the slot's own entries (the team's recent finals on
        Statpad). The honesty bars are identical: no history
        builds nobody, and a prop needs >= 3 games of that
        stat behind it. Season averages come from the same
        logged games — _build_bb_player's own fallback when
        its season series is empty — never dressed up as
        anything else."""
        name = slot["name"]
        entries = slot["entries"]
        if not entries:
            return None  # no history at all -> nothing honest to show
        series = {}
        for e in entries:
            for label, v in e["stats"].items():
                series.setdefault(label, []).append(v)
        season = {label: apisports.fmt_avg(vals)
                  for label, vals in series.items() if vals}
        props = []
        for market, stat, line_ in _prop_lines_for(prop_lines,
                                                   name):
            vals = series.get(stat) or []
            if len(vals) >= 3:
                props.append(apisports.build_prop_view(
                    market, stat, line_, vals[:10],
                    featured=featured and not props))
        return _player_dict(
            apisports.slugify(name), name, game[side],
            game[f"{side}_abbr"], "basketball", game["league"],
            "", game, season, entries[:10], props,
            ("Pts", "Reb", "Ast", "3PT"))

    def _fetch_bb_pregame_players_espn(self, game, prop_lines):
        """The basketball twin of
        _fetch_af_pregame_players_espn (cutover, Dec 25,
        2026): the pipe's ESPN logs feed the shared selection
        law; since the cutover this is the only history
        source in the serving path."""
        import pipe as _pipe
        try:
            bundles = _pipe.team_bundles_for_game(game)
        except Exception:
            bundles = None
        if not bundles:
            _log_props_build(
                game, "espn-pipe",
                sum(len(v) for v in prop_lines.values()), 0, 0, 0)
            return []

        def logs_for(side):
            return (bundles.get(side) or {}).get("logs") or {}

        def build_one(slot, side, featured):
            return self._build_bb_player_espn(
                slot, game, side, prop_lines, featured=featured)

        return self._bb_pregame_build(game, prop_lines, logs_for,
                                      build_one, "espn-pipe")

    def _build_bb_player_espn(self, slot, game, side,
                              prop_lines, featured):
        """One player dict from a pipe log slot: the build
        twin of _build_bb_player_statpad — same bars (no
        history builds nobody; a prop needs >= 3 games of
        that stat), season averages from the logged games.
        Position comes from the slot: the ESPN summary
        carries one for basketball athletes."""
        name = slot["name"]
        entries = slot["entries"]
        if not entries:
            return None  # no history at all -> nothing honest to show
        series = {}
        for e in entries:
            for label, v in e["stats"].items():
                series.setdefault(label, []).append(v)
        season = {label: apisports.fmt_avg(vals)
                  for label, vals in series.items() if vals}
        props = []
        for market, stat, line_ in _prop_lines_for(prop_lines,
                                                   name):
            vals = series.get(stat) or []
            if len(vals) >= 3:
                props.append(apisports.build_prop_view(
                    market, stat, line_, vals[:10],
                    featured=featured and not props))
        return _player_dict(
            apisports.slugify(name), name, game[side],
            game[f"{side}_abbr"], "basketball", game["league"],
            slot.get("position") or "",
            game, season, entries[:10], props,
            ("Pts", "Reb", "Ast", "3PT"))

    def _build_bb_player(self, entry, game, meta, side, team_id,
                         prop_lines, featured):
        player = entry.get("player") or {}
        pid, name = player.get("id"), player.get("name")
        if not pid or not name:
            return None
        log_entries, season_series = self._bb_player_history(
            pid, team_id, meta)
        if not log_entries:
            return None  # no history at all -> nothing honest to show
        series = {}
        for e in log_entries:
            for label, v in e["stats"].items():
                series.setdefault(label, []).append(v)
        if not season_series:
            season_series = series
        season = {label: apisports.fmt_avg(vals)
                  for label, vals in season_series.items() if vals}
        # A prop is only honest with a real series behind it: three
        # or more games for that stat, exactly as the mock computes.
        # A player with a shorter history still gets a page — season
        # averages and the log — just no hit-rate card yet.
        props = []
        for market, stat, line_ in _prop_lines_for(prop_lines,
                                                   name):
            vals = series.get(stat) or []
            if len(vals) >= 3:
                props.append(apisports.build_prop_view(
                    market, stat, line_, vals[:10],
                    featured=featured and not props))
        return _player_dict(
            apisports.slugify(name), name, game[side],
            game[f"{side}_abbr"], "basketball", game["league"],
            "", game, season, log_entries[:10], props,
            ("Pts", "Reb", "Ast", "3PT"))

    def _bb_player_history(self, pid, team_id, meta):
        """(last-10 log entries, season series) for one v1 player.

        Sources, in order — every entry is expected in the CONFIRMED
        /games/statistics/players shape (one entry per game, each
        carrying a "game" ref), and a source answering with fewer
        than 3 games falls through to the next:
        1. /games/statistics/players?id=<player>&season= — the
           docs for this endpoint state it can return "all
           statistics from a player id and a season" (the same "id"
           parameter that names a game for box scores).
        2. /games/statistics/players?player=&season= — the
           cross-product parameter spelling, for safety.
        3. /players/statistics, "id" then "player" spellings —
           UNVERIFIED for v1.
        4. A crawl of the team's last 10 finished games' box scores
           (one /games call + one box-score call per game, all
           TTL-cached) — built only from the confirmed box-score
           shape, so it works whenever the first three do not.
        Entries are normalized (grouped-shape safe) and filtered
        to this player: an "id" the endpoint reads as a GAME id
        returns a whole box score, whose other players must never
        leak into this player's averages — and a single such game
        can never reach the 3-game bar anyway. Season series come
        from sources 1-3 when they answer (every game they
        return); the crawl's series is its last-10 log.
        """
        client = self._bb()
        season = meta["season"]
        attempts = [("/games/statistics/players",
                     {"id": pid, "season": season})]
        params = {"player": pid, "season": season}
        if meta.get("league_id"):
            params["league"] = meta["league_id"]
        attempts.append(("/games/statistics/players", params))
        attempts.append(("/players/statistics",
                         {"id": pid, "season": season}))
        attempts.append(("/players/statistics",
                         {"player": pid, "season": season}))
        for path, params in attempts:
            # neg_ttl (Dec 20, 2026): a failed spelling is
            # negative-cached for TTL_PLAYER_FAIL — under a vendor
            # refusal this loop otherwise re-buys the same four
            # refusals for every player on every rebuild.
            raw = client.get(path, params, ttl=TTL_PLAYERS,
                             neg_ttl=apisports.TTL_PLAYER_FAIL)
            by_game = {}
            season_series = {}
            for e in apisports.bb_game_player_entries(raw):
                ep = e.get("player") or {}
                if ep.get("id") is not None and ep.get("id") != pid:
                    continue  # someone else's line — never ours
                st = apisports.bb_player_statline(e)
                if not st:
                    continue
                for label, v in st.items():
                    season_series.setdefault(label, []).append(v)
                gid = (e.get("game") or {}).get("id")
                if gid:
                    by_game[gid] = st
            if len(by_game) >= 3:
                gids = sorted(by_game, reverse=True)[:10]
                entries = [{"date": "", "opp": "", "stats": by_game[g]}
                           for g in gids]
                return entries, season_series
        entries = []
        if team_id is not None:
            code_table = apisports.NBA_CODES \
                if meta.get("league_id") == self.BB_NBA_LEAGUE_ID \
                else None
            games_raw = client.get(
                "/games", {"team": team_id, "season": season},
                ttl=TTL_PLAYERS)
            cands = []
            for r in games_raw or []:
                short = str((r.get("status") or {}).get("short")
                            or "").upper()
                if short in apisports.BB_FINAL:
                    cands.append(r)
            cands.sort(key=lambda r: r.get("id") or 0, reverse=True)
            # Chunked walk, the basketball twin of the football
            # history crawl: past stat-less registrations until the
            # player's last 10 games are found (30 at most).
            idx = 0
            while len(entries) < 10 and idx < min(len(cands), 30):
                chunk = cands[idx:idx + 10]
                idx += len(chunk)
                boxes = _parallel_map(
                    lambda r: self._bb_box_score(r.get("id"),
                                                  TTL_PLAYERS),
                    chunk)
                for r, raw_box in zip(chunk, boxes):
                    if len(entries) >= 10:
                        break
                    box = apisports.bb_game_player_entries(raw_box)
                    for e in box:
                        if (e.get("player") or {}).get("id") == pid:
                            st = apisports.bb_player_statline(e)
                            if st:
                                entries.append({
                                    "date": _bb_entry_date(r),
                                    "opp": _bb_opp(r, team_id,
                                                   code_table),
                                    "stats": st})
                            break
        return entries, {}

    # -- pre-game windows ------------------------------------------------
    def _bb_finals_groups(self, team_id, season, league_id=None):
        """The basketball twin of _af_finals_groups: the team's
        finished games as identity groups (one per real game,
        every registration inside), most recent first. The answer
        is scoped to the fixture's competition when its league is
        known (see _team_games_answer), and a row whose own
        league stamp names another competition is dropped."""
        def _is_final(r):
            short = str((r.get("status") or {}).get("short")
                        or "").upper()
            return short in apisports.BB_FINAL

        raw = _team_games_answer(self._bb(), team_id, season,
                                 league_id, _is_final)
        finals, identities = [], []
        for r in raw or []:
            if not _is_final(r):
                continue
            if not _row_league_matches(r, league_id):
                continue
            finals.append(r)
            identities.append(_finals_identity(
                r.get("teams"), r.get("scores"), r.get("timestamp"),
                team_id))
        groups = _group_duplicate_finals(finals, identities)
        groups.sort(key=lambda g: g[0].get("id") or 0, reverse=True)
        return groups

    def _bb_recent_finals(self, team_id, season, league_id=None):
        """The team's finished games this season, most recent
        first, one registration per real game — the kept row of
        each identity group from _bb_finals_groups."""
        return [g[0] for g in self._bb_finals_groups(
            team_id, season, league_id)]

    def _bb_group_probe(self, group, team_id):
        """The basketball twin of _af_group_probe: (joined
        entries, box_had_foreign) for one real game — joined
        entries from the first registration whose box score
        yields any that join the team; box_had_foreign when some
        probed box score contains a player entry that joins
        NEITHER side of its game row."""
        box_had_foreign = False
        for r in group[:3]:
            if not r.get("id"):
                continue
            entries = apisports.bb_game_player_entries(
                self._bb_box_score(r.get("id"), TTL_PLAYERS))
            teams_r = r.get("teams") or {}
            side_ids = ((teams_r.get("home") or {}).get("id"),
                        (teams_r.get("away") or {}).get("id"))
            for e in entries:
                if not any(sid is not None and
                           _entry_belongs_to_team(e, teams_r, sid)
                           for sid in side_ids):
                    box_had_foreign = True
                    break
            mine = [e for e in entries
                    if _entry_belongs_to_team(
                        e, r.get("teams"), team_id)]
            if mine:
                return mine, box_had_foreign
        return [], box_had_foreign

    def _bb_team_form(self, team_id, meta, team_name=None):
        """(results, player logs) for one team — the basketball twin
        of _af_team_form, with the same foreign-block rule: a game
        is excluded only on positive evidence (a box score with a
        player entry that joins neither side of its row, and no
        registration yielding an entry that joins this team),
        because a /games answer can carry a foreign block of
        games under this team's record that no dedupe can merge
        (they are distinct games, not duplicates). Games with
        empty box scores count, and if no game in the answer
        corroborates, every deduped game counts, exactly as
        before. Logs come from the joined entries of the first
        10 corroborated games."""
        groups = self._bb_finals_groups(team_id, meta["season"],
                                        meta.get("league_id"))
        groups = [g for g in groups if any(r.get("id") for r in g)]
        probes = []
        idx = 0
        while idx < min(len(groups), 40):
            chunk = groups[idx:idx + 10]
            idx += len(chunk)
            probes.extend(_parallel_map(
                lambda g: self._bb_group_probe(g, team_id), chunk))
        probes.extend([([], False)] * (len(groups) - len(probes)))
        any_verified = any(mine for mine, _had in probes)
        results, logs = [], {}
        gathered = 0
        for group, (mine, box_had_foreign) in zip(groups, probes):
            foreign = (any_verified and not mine and box_had_foreign)
            if foreign:
                continue
            score = _finals_group_result(group, team_id, team_name)
            if score is not None:
                results.append(score)
            if not mine or gathered >= 10:
                continue
            gathered += 1
            for e in mine:
                st = apisports.bb_player_statline(e)
                if not st:
                    continue
                player = e.get("player") or {}
                pid, name = player.get("id"), player.get("name")
                if pid is None or not name:
                    continue
                slot = logs.get(pid)
                if slot is None:
                    slot = logs[pid] = {"pid": pid, "name": name,
                                        "entries": []}
                slot["entries"].append({"stats": st})
        return results, logs

    def _bb_season_log(self, pid, meta):
        """Full-season per-game entries for one player — the ONLY
        source the Season window is built from. Tries the same
        season-scoped endpoint spellings as _bb_player_history
        (minus its box-score crawl: crawl data is recent form, never
        "Season"). A spelling is accepted only when it yields at
        least 2 of the player's games: the "id" spelling can be read
        as a GAME id and answer with one whole box score, and a
        single stray game must never pose as a season."""
        client = self._bb()
        season = meta["season"]
        attempts = [("/games/statistics/players",
                     {"id": pid, "season": season})]
        params = {"player": pid, "season": season}
        if meta.get("league_id"):
            params["league"] = meta["league_id"]
        attempts.append(("/games/statistics/players", params))
        attempts.append(("/players/statistics",
                         {"id": pid, "season": season}))
        attempts.append(("/players/statistics",
                         {"player": pid, "season": season}))
        for path, params in attempts:
            # neg_ttl: same Dec 20, 2026 negative caching as
            # _bb_player_history — a refused spelling is not
            # re-bought per leader per rebuild.
            raw = client.get(path, params, ttl=TTL_PLAYERS,
                             neg_ttl=apisports.TTL_PLAYER_FAIL)
            by_game = {}
            for e in apisports.bb_game_player_entries(raw):
                ep = e.get("player") or {}
                if ep.get("id") is not None and ep.get("id") != pid:
                    continue  # someone else's line — never ours
                st = apisports.bb_player_statline(e)
                if not st:
                    continue
                gid = (e.get("game") or {}).get("id")
                if gid:
                    by_game[gid] = st
            if len(by_game) >= 2:
                return [{"stats": by_game[g]}
                        for g in sorted(by_game, reverse=True)]
        return None

    # A full season's plausible finals count, by league: the NBA
    # plays 82 plus playoffs; a college or WNBA season tops out
    # in the low 40s. A deduped answer longer than this is not a
    # season — it is a merged team record (the football feed's
    # Buffalo case), and a results-only build must refuse it
    # rather than average two schools together; the full shell
    # build's box-probe exclusion is what sorts such a record
    # out, and the board reads the shell when it lands.
    _BB_MAX_PLAUSIBLE_FINALS = {12: 105}
    _BB_MAX_PLAUSIBLE_FINALS_DEFAULT = 45

    def _bb_team_results(self, team_id, meta, team_name=None):
        """Results-only team form for the Edge board's light
        windows: the same scoped, league-stamped finals groups
        _bb_team_form builds from (_bb_finals_groups applies
        _team_games_answer's competition scope and the
        _row_league_matches stamp filter — the separators for a
        foreign block from another competition), scored with
        _finals_group_result, WITHOUT the box-score probes.
        What the probes add in the full build is the exclusion
        of a same-competition foreign block on positive box
        evidence, plus the player logs; the board's season
        scoring does not wait for either, and it prefers the
        full shell's row whenever a shell has landed, so any
        difference resolves toward the game page's own number.
        An impossible season length refuses outright (see the
        plausibility cap above) rather than posing as a rate."""
        groups = self._bb_finals_groups(team_id, meta["season"],
                                        meta.get("league_id"))
        cap = self._BB_MAX_PLAUSIBLE_FINALS.get(
            meta.get("league_id"),
            self._BB_MAX_PLAUSIBLE_FINALS_DEFAULT)
        if len(groups) > cap:
            return []
        results = []
        for group in groups:
            score = _finals_group_result(group, team_id, team_name)
            if score is not None:
                results.append(score)
        return results

    def _fetch_scoring_window(self, game, meta):
        """Season scoring window for the Edge board from
        _bb_team_results — see its docstring for what the light
        path keeps and what it deliberately skips."""
        per_side = {}
        for side in ("away", "home"):
            tid = meta[f"{side}_id"]
            if tid is None:
                return None
            results = self._bb_team_results(
                tid, meta, team_name=game[side])
            season = (team_windows(results) or {}).get("season")
            if not season:
                return None
            pf = _stat_value(season.get("pf"))
            pa = _stat_value(season.get("pa"))
            if pf is None or pa is None:
                return None
            per_side[side] = (pf, pa)
        return (per_side["away"][0], per_side["away"][1],
                per_side["home"][0], per_side["home"][1])

    def _fetch_pregame(self, game, meta):
        def build_team(side):
            tid = meta[f"{side}_id"]
            results, logs = (self._bb_team_form(
                tid, meta, team_name=game[side])
                if tid is not None else ([], {}))

            def rank(slot):
                vals = [(e["stats"].get("Pts", 0)
                         + e["stats"].get("Reb", 0)
                         + e["stats"].get("Ast", 0))
                        for e in slot["entries"]]
                return sum(vals) / len(vals) if vals else 0.0

            ranked = sorted(logs.values(), key=rank, reverse=True)[:4]
            season_logs = _parallel_map(
                lambda slot: self._bb_season_log(slot["pid"], meta),
                ranked)
            leaders = []
            for slot, season_log in zip(ranked, season_logs):
                windows = player_windows(slot["entries"], season_log,
                                         BB_LEADER_LABELS)
                leaders.append({
                    "name": slot["name"], "position": "",
                    "slug": apisports.slugify(slot["name"]),
                    "windows": windows,
                    "window_rows": window_rows(windows),
                })
            return {"side": side, "team": game[side],
                    "abbr": game[f"{side}_abbr"],
                    "leaders": leaders,
                    "team_windows": team_windows(results)}

        # The two teams' forms and their leaders' season logs are
        # independent chains — in parallel, not in sequence.
        teams = _parallel_map(build_team, ("away", "home"))
        return _pregame_shell(game, "basketball", teams)


def _bb_live_row(entry, line):
    """One Live Player Stats row from a normalized box-score line:
    points / rebounds / assists as display strings, with minutes,
    field goals and threes as a small sub-line under the points.
    Returns None for a player with no counting stat at all. The
    _-prefixed key is a sort key only."""
    player = entry.get("player") or {}
    name = player.get("name")
    if not name:
        return None
    if not (line.get("Pts") or line.get("Reb") or line.get("Ast")):
        return None
    bits = []
    minutes = apisports.bb_player_minutes(entry)
    if minutes:
        bits.append(f"{minutes:.0f} min")
    fgm, fga = apisports.bb_field_goals(entry)
    # The FG bit prints only on a real shooting line (attempts > 0).
    # Production served a box-score shape the parse did not match and
    # every row showed a bogus "FG 0/0" under players who had plainly
    # scored; a 0/0 pair is either that same unmatched shape or a
    # player who has not shot yet, and in both cases printing nothing
    # is the honest render — a missing stat beats a wrong one.
    if fgm is not None and fga is not None and fga > 0:
        bits.append(f"FG {_fmt_count(fgm)}/{_fmt_count(fga)}")
    if line.get("3PT"):
        bits.append(f"3PT {_fmt_count(line['3PT'])}")
    return {
        "name": name,
        "position": "Starter" if entry.get("type") == "starters" else "",
        "pts": _fmt_count(line["Pts"]) if "Pts" in line else None,
        "pts_sub": " · ".join(bits),
        "reb": _fmt_count(line["Reb"]) if "Reb" in line else None,
        "reb_sub": "",
        "ast": _fmt_count(line["Ast"]) if "Ast" in line else None,
        "ast_sub": "",
        "_pts": line.get("Pts") or 0,
    }


def _bb_entry_date(raw_game):
    """'Dec 6'-style date from a v1 basketball game object."""
    ts = raw_game.get("timestamp")
    if ts:
        return datetime.fromtimestamp(ts, tz=apisports.DENVER) \
            .strftime("%b %-d")
    return ""


def _bb_opp(raw_game, team_id, code_table=None):
    """"vs XXX" / "@ XXX" for a team in a v1 basketball game payload."""
    teams = raw_game.get("teams") or {}
    home_t, away_t = teams.get("home") or {}, teams.get("away") or {}
    if team_id == home_t.get("id"):
        return f"vs {apisports.team_abbr(away_t, code_table)}"
    if team_id == away_t.get("id"):
        return f"@ {apisports.team_abbr(home_t, code_table)}"
    return ""


class MMAProvider:
    """API-MMA feed for the UFC event page (added Dec 12, 2026).

    Not a games provider: a fight card is not a slate of team games,
    so this deliberately stays out of PROVIDER_SPORT_ORDER and the
    board. It fetches one day's fights plus that day's results and
    fighter statistics through the shared ApiSportsClient (same
    x-apisports-key header, TTL cache, and daily-budget guard as the
    launch families) and returns normalized rows. ANY failure — no
    key, HTTP error, envelope errors, unexpected shape — returns
    empty lists, and the UFC page falls back to its verified card
    with no feed claims. Feed rows are only ever overlaid onto
    exact fighter-pair matches by the caller.
    """

    sport = "mma"
    api_base = "https://v1.mma.api-sports.io"  # API-MMA

    def __init__(self, api_key):
        self.api_key = api_key
        self._client = None

    def _mma_client(self):
        if self._client is None:
            self._client = apisports.ApiSportsClient(
                "mma", self.api_base, self.api_key)
        return self._client

    def fights_for_date(self, date_iso):
        """{'fights': [...], 'results': {fight_id: text},
        'stats': {(fight_id, fighter_id): line}} for one Denver date.
        Empty structures on any failure; never raises."""
        empty = {"fights": [], "results": {}, "stats": {}}
        if not self.api_key:
            return empty
        try:
            client = self._mma_client()
            raw_fights = client.get(
                "/fights",
                {"date": date_iso, "timezone": "America/Denver"},
                ttl=TTL_LIVE)
            if not raw_fights:
                return empty
            fights = [v for v in (apisports.mma_fight_view(r)
                                  for r in raw_fights) if v]
            if not fights:
                return empty
            results = {}
            raw_results = client.get(
                "/fights/results", {"date": date_iso}, ttl=TTL_LIVE)
            for row in raw_results or []:
                if isinstance(row, dict) and row.get("fight_id") is not None:
                    text = apisports.mma_result_text(row)
                    if text:
                        results[row["fight_id"]] = text
            stats = {}
            raw_stats = client.get(
                "/fights/statistics/fighters", {"date": date_iso},
                ttl=TTL_LIVE)
            for row in raw_stats or []:
                if not isinstance(row, dict):
                    continue
                fid, fighter = row.get("fight_id"), row.get("fighter_id")
                if fid is None or fighter is None:
                    continue
                line = apisports.mma_stat_line(row)
                if line:
                    stats[(fid, fighter)] = line
            return {"fights": fights, "results": results, "stats": stats}
        except Exception as exc:  # never break the page on a feed bug
            print(f"[aobe-stats] mma feed failed: {exc}", flush=True)
            return empty


class HockeyProvider(RealProviderMixin, SportProvider):
    sport = "hockey"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._init_real()

    def _fetch_slate(self, date_iso=None):
        # No vendor feed for hockey (Dec 29, 2026): the
        # pipe's NHL ingest (nhl_feed.py, the NHL's own
        # public feed) is this family's only source, so the
        # vendor build answers None on purpose and the slate
        # build takes the pipe fallback — the same seat the
        # launch families occupy while their vendor calls
        # are guarded off. An empty pipe store falls through
        # to the empty slate, exactly as theirs does: real
        # rows or an honest empty board, never mock games.
        return None


class SoccerProvider(RealProviderMixin, SportProvider):
    sport = "soccer"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._init_real()

    def _fetch_slate(self, date_iso=None):
        # No vendor feed for soccer (Dec 30, 2026): the
        # pipe's ESPN ingest (espn_feed's ten soccer
        # leagues) is this family's only source, so the
        # vendor build answers None on purpose and the slate
        # build takes the pipe fallback — the same seat
        # hockey occupies (see HockeyProvider above). An
        # empty pipe store falls through to the empty
        # slate: real rows or an honest empty board, never
        # mock games.
        return None


class BaseballProvider(SportProvider):
    sport = "baseball"
    api_base = "https://v1.baseball.api-sports.io"  # API-Baseball


SPORT_PROVIDER_CLASSES = {
    "football": FootballProvider,
    "basketball": BasketballProvider,
    "hockey": HockeyProvider,
    "soccer": SoccerProvider,
    "baseball": BaseballProvider,
}

SPORT_MOCK_GAMES = {
    "football": MOCK_FOOTBALL,
    "basketball": MOCK_BASKETBALL,
    "hockey": MOCK_HOCKEY,
    "soccer": MOCK_SOCCER,
    "baseball": MOCK_BASEBALL,
}

# The props layer exists for football and basketball today; other sports
# return no players until their player feeds light up.
SPORT_MOCK_PLAYERS = {
    "football": [p for p in PLAYERS if p["sport"] == "football"],
    "basketball": [p for p in PLAYERS if p["sport"] == "basketball"],
}

# Aggregation order for the mixed "All Games" slate.
PROVIDER_SPORT_ORDER = ["football", "basketball", "hockey", "soccer", "baseball"]


class AllSportsProvider:
    """Facade the app talks to: aggregates every sport's provider."""

    name = "all-sports"

    def __init__(self, api_key=None):
        self.providers = {
            sport: SPORT_PROVIDER_CLASSES[sport](
                SPORT_MOCK_GAMES[sport], api_key,
                SPORT_MOCK_PLAYERS.get(sport, []))
            for sport in PROVIDER_SPORT_ORDER
        }
        # MMA rides along for the UFC event page only; it is not a
        # board sport and never contributes games to the slate.
        self.mma = MMAProvider(api_key)

    def ufc_feed(self, date_iso):
        return self.mma.fights_for_date(date_iso)

    def sport_provider(self, sport):
        return self.providers.get(sport)

    def todays_games(self):
        games = []
        for sport in PROVIDER_SPORT_ORDER:
            games.extend(self.providers[sport].todays_games())
        return games

    def upcoming_games(self):
        """Persisted upcoming fixtures across the real families
        (Tonight board) — cache/store reads only, never a fetch."""
        games = []
        for sport in PROVIDER_SPORT_ORDER:
            fn = getattr(self.providers[sport], "upcoming_games",
                         None)
            if fn is not None:
                try:
                    games.extend(fn())
                except Exception:
                    pass
        games.sort(key=lambda g: (g.get("start_ts") is None,
                                  g.get("start_ts") or 0))
        return games

    def game(self, game_id):
        for sport in PROVIDER_SPORT_ORDER:
            g = self.providers[sport].game(game_id)
            if g is not None:
                return g
        return None

    def players_for_game(self, game_id):
        g = self.game(game_id)
        if g is None:
            return []
        return self.providers[g["sport"]].players_for_game(game_id)

    def pregame(self, game_id):
        g = self.game(game_id)
        if g is None:
            return None
        fn = getattr(self.providers[g["sport"]], "pregame", None)
        return fn(game_id) if fn else None

    def _cached_read(self, method, game_id):
        """Cache-only read across the sport providers, for the
        Edge board build: the provider that owns the game (its
        id is in the provider's slate meta) answers first; any
        other provider's cache is only a fallback. Never routes
        through game() — that would pay an enrich wait, which is
        exactly what the board build must not do."""
        fallback = None
        for sport in PROVIDER_SPORT_ORDER:
            sp = self.providers[sport]
            fn = getattr(sp, method, None)
            if fn is None:
                continue
            try:
                value = fn(game_id)
            except Exception:
                value = None
            if value is None:
                continue
            if game_id in (getattr(sp, "_meta", None) or {}):
                return value
            if fallback is None:
                fallback = value
        return fallback

    def pregame_cached(self, game_id):
        """The game's cached pregame shell or None — cache-only,
        no build triggered, no wait (see _cached_read)."""
        return self._cached_read("pregame_cached", game_id)

    def scoring_window_cached(self, game_id):
        """The game's cached light scoring window or None —
        cache-only (see _cached_read)."""
        return self._cached_read("scoring_window_cached", game_id)

    def scoring_window_kick(self, game_id):
        """Ask whichever provider owns the game to start its
        light scoring build if the window is missing; never
        waits. Providers that do not own the game ignore it."""
        for sport in PROVIDER_SPORT_ORDER:
            fn = getattr(self.providers[sport],
                         "scoring_window_kick", None)
            if fn is not None:
                try:
                    fn(game_id)
                except Exception:
                    pass

    def player(self, slug):
        for sport in PROVIDER_SPORT_ORDER:
            p = self.providers[sport].player(slug)
            if p is not None:
                return p
        return None

    def featured_props(self, limit=6):
        out = []
        for sport in ("football", "basketball"):
            out.extend(self.providers[sport].featured_props())
        return out[:limit]

    def props_board(self, limit=40):
        """The hit-rate board across both launch families,
        merged and re-ranked as one board."""
        out = []
        for sport in ("football", "basketball"):
            out.extend(self.providers[sport].props_board(limit))
        return _board_sort(out)[:limit]

    def props_teams(self):
        """Team picker groups across both launch families."""
        out = []
        for sport in ("football", "basketball"):
            out.extend(self.providers[sport].props_teams())
        out.sort(key=lambda g: (g["league"], g["team"]))
        return out

    def team_players(self, league, abbr):
        """One team's props group from whichever family has it."""
        for sport in ("football", "basketball"):
            g = self.providers[sport].team_players(league, abbr)
            if g is not None:
                return g
        return None

    def hawks_edge(self, games, limit=None, windows=None):
        """The daily mismatch board over normalized game dicts
        (see build_hawks_edge)."""
        return build_hawks_edge(games, limit, windows)

    def warm_games(self, game_ids, deadline_s=2.0, players=False):
        """Best-effort parallel warm of game detail layers under
        ONE overall deadline (Dec 13, 2026 — the speed rule for
        the new pages: click to open in ~2 seconds, never a
        serial chain of bounded waits). Every game's enrichment
        (and, when asked, its props layer) is submitted to the
        shared fetch pool at once; the call returns when all have
        landed or the deadline passes, whichever comes first.
        Stragglers keep building in the background and fill the
        caches, so the caller serves what it has — the same
        serve-stale contract as the game page's bounded waits —
        and the next view is warmer. Never raises."""
        ids = [gid for gid in dict.fromkeys(game_ids or [])
               if gid is not None]
        if not ids:
            return
        futs = []
        for gid in ids:
            futs.append(_submit_fetch(self.game, gid))
            if players:
                futs.append(_submit_fetch(
                    self.players_for_game, gid))
        deadline = time.time() + deadline_s
        for f in futs:
            remaining = deadline - time.time()
            if remaining <= 0:
                break
            try:
                f.result(timeout=remaining)
            except Exception:
                pass


def get_provider():
    """The aggregated provider for every sport family.

    The key arrives via the API_SPORTS_KEY environment variable — the
    same key works across the API-Sports sport APIs at api-sports.io,
    though each family is its own plan (see README's what's-left note).
    """
    key = os.environ.get("API_SPORTS_KEY", "").strip()
    return AllSportsProvider(key or None)


def get_sport_provider(sport):
    """Entry point for a single sport family's provider."""
    return get_provider().sport_provider(sport)
