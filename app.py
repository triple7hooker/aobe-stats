"""
AOBE Stats — live sports statistics for bettors.
Educated bets, not educated guesses.

A stats platform only: AOBE Stats is not a sportsbook, takes no wagers,
and carries no sportsbook affiliate links.

Run it:
    venv/bin/python app.py          (or: python3 app.py inside the venv)
Then open http://127.0.0.1:5057

Data comes from provider.py — mock games until API_SPORTS_KEY is set.
"""

import os

from flask import Flask, abort, render_template_string, request, url_for

from provider import get_provider

app = Flask(__name__)
provider = get_provider()

# ---------------------------------------------------------------------------
# Sport / league taxonomy for the two-level switcher.
# Level 1: sports. Level 2: leagues inside the selected sport.
# A league is in DATA_LEAGUES when it has a real (mock) slate today;
# sports and leagues not in it open a coming-soon page instead.
# ---------------------------------------------------------------------------

SPORT_ORDER = ["football", "basketball", "baseball", "hockey", "soccer",
               "mma", "golf", "tennis", "racing", "more"]
SPORT_NAMES = {
    "football": "Football",
    "basketball": "Basketball",
    "baseball": "Baseball",
    "hockey": "Hockey",
    "soccer": "Soccer",
    "mma": "MMA",
    "golf": "Golf",
    "tennis": "Tennis",
    "racing": "Racing",
    "more": "More Sports",
}
SPORT_LEAGUES = {
    "football": ["NFL", "NCAAF"],
    "basketball": ["NBA", "NCAAB", "WNBA"],
    "baseball": ["MLB"],
    "hockey": ["NHL"],
    "soccer": ["EPL", "MLS"],
    "mma": [],
    "golf": [],
    "tennis": [],
    "racing": [],
    "more": [],
}
LEAGUE_SPORT = {lg: sport for sport, lgs in SPORT_LEAGUES.items() for lg in lgs}
DATA_LEAGUES = ["NFL", "NCAAF", "NBA", "NCAAB", "NHL", "EPL", "MLS", "MLB"]

LEAGUE_ORDER = ["NFL", "NCAAF", "NBA", "NCAAB", "NHL", "EPL", "MLS", "MLB"]
LEAGUE_NAMES = {
    "NFL": "NFL",
    "NCAAF": "College Football",
    "NBA": "NBA",
    "NCAAB": "College Basketball",
    "WNBA": "WNBA",
    "NHL": "NHL",
    "EPL": "Premier League",
    "MLS": "MLS",
    "MLB": "MLB",
}

# Extra sports listed on the More Sports coming-soon page.
MORE_SPORTS = ["Rugby", "Volleyball", "Handball", "Cricket", "Esports"]

# ---------------------------------------------------------------------------
# Small formatting helpers
# ---------------------------------------------------------------------------

def fmt_spread(game, value):
    """Spread is stored from the home team's perspective (-3.5 = home -3.5)."""
    if value == 0:
        return "PK"
    if value < 0:
        return f"{game['home_abbr']} {value:g}"
    return f"{game['away_abbr']} -{value:g}"


def spread_favorite(game, value):
    if value < 0:
        return game["home"]
    if value > 0:
        return game["away"]
    return "even"


def movement(game):
    """Build the line-movement view model: opening vs current, with marker
    positions (percent along a track) for the visual meter."""
    s_open, s_now = game["spread_open"], game["spread_now"]
    t_open, t_now = game["total_open"], game["total_now"]

    def pct(value, lo, hi):
        p = (value - lo) / (hi - lo) * 100
        return max(2.0, min(98.0, p))

    s_delta = s_now - s_open
    if s_delta < 0:
        s_text = f"Moved {abs(s_delta):g} toward {game['home_abbr']}"
    elif s_delta > 0:
        s_text = f"Moved {s_delta:g} toward {game['away_abbr']}"
    else:
        s_text = "No movement since open"

    t_delta = t_now - t_open
    if t_delta > 0:
        t_text = f"Total bet up {t_delta:g} point{'s' if abs(t_delta) != 1 else ''}"
    elif t_delta < 0:
        t_text = f"Total bet down {abs(t_delta):g} point{'s' if abs(t_delta) != 1 else ''}"
    else:
        t_text = "Total unchanged since open"

    return {
        "spread": {
            "open_label": fmt_spread(game, s_open),
            "now_label": fmt_spread(game, s_now),
            "open_pct": pct(s_open, -12, 12),
            "now_pct": pct(s_now, -12, 12),
            "text": s_text,
        },
        "total": {
            "open_label": f"O/U {t_open:g}",
            "now_label": f"O/U {t_now:g}",
            "open_pct": pct(t_open, t_open - 10, t_open + 10),
            "now_pct": pct(t_now, t_open - 10, t_open + 10),
            "text": t_text,
        },
    }


def card_line(game):
    return f"{fmt_spread(game, game['spread_now'])} · O/U {game['total_now']:g}"


# ---------------------------------------------------------------------------
# Templates
#
# Design (owner direction, Dec 10 2026): bright and inviting — soft warm
# off-white page, dark readable text, electric blue + gold accents from
# the logo. The logo art has a black background baked in, so it sits in a
# dark header band. Big type, big tap targets, stats readable at a glance.
# ---------------------------------------------------------------------------

BASE_CSS = """
* { box-sizing: border-box; margin: 0; padding: 0; }
body { background:#fffdf7; color:#16283f; font-size:17px; line-height:1.45;
  font-family:"Segoe UI", Roboto, "Helvetica Neue", Arial, sans-serif;
  -webkit-font-smoothing:antialiased; }
a { color: inherit; text-decoration: none; }
.wrap { max-width: 660px; margin: 0 auto; padding: 0 14px 28px; }

/* Dark brand band — the logo art is gold/blue on black, so the band makes
   it look intentional while the rest of the page stays bright. */
.brandband { background:#05070c; text-align:center; padding: 20px 12px 16px;
  border-bottom: 4px solid; border-image: linear-gradient(90deg,#b97e00,#ffc933,#fff0a8,#ffc933,#b97e00) 1; }
.brandband img { width: min(340px, 84vw); height: auto; }
.tagline { font-weight:800; letter-spacing:.12em;
  text-transform:uppercase; font-size: clamp(14px, 3.8vw, 17px); margin-top: 4px;
  background: linear-gradient(180deg,#fff3ae 0%,#ffc933 48%,#f5a300 55%,#ffd94d 100%);
  -webkit-background-clip: text; background-clip: text; color: transparent; }
.sub { color:#b9d2ee; font-size: 15px; margin-top: 6px; }

/* League switcher — big tappable tabs, sticky so it is always one tap away. */
.leaguenav { position: sticky; top: 0; z-index: 10; background:#fffdf7;
  border-bottom: 2px solid #e7dfca; padding: 10px 8px;
  display:flex; gap: 8px; justify-content:flex-start; overflow-x:auto; }
.leaguenav .tab { flex: 0 0 auto; display:inline-flex; align-items:center;
  min-height: 50px; padding: 10px 18px; border-radius: 999px;
  background:#ffffff; border: 2px solid #16283f; color:#16283f;
  font-size: 16px; font-weight: 800; white-space: nowrap; }
.leaguenav .tab.on { background: linear-gradient(180deg,#ffe066 0%,#ffc933 45%,#f5a300 100%);
  border-color:#d98f00; color:#16283f; box-shadow: 0 2px 8px rgba(245,163,0,.45); }

h2.league { color:#16283f; font-size: 21px; font-weight: 900;
  letter-spacing:.06em; text-transform: uppercase; margin: 26px 2px 12px;
  border-bottom: 3px solid; border-image: linear-gradient(90deg,#f5a300,#ffe066,#ffc933) 1;
  padding-bottom: 6px; }
.card { display:block; background:#ffffff; border:1px solid #e3dcc8;
  border-top: 4px solid #ffc933;
  border-radius: 16px; padding: 16px 18px; margin-bottom: 14px;
  box-shadow: 0 2px 8px rgba(22,40,63,.07); }
.card:active { border-color:#0a7cff; }
.row { display:flex; justify-content:space-between; align-items:center; gap:10px; }
.team { font-size: 20px; font-weight: 800; }
.score { font-size: 26px; font-weight: 900; color:#0a7cff;
  min-width: 40px; text-align:right; }
.meta { color:#44586e; font-size: 15px; font-weight: 600; margin-top: 10px;
  display:flex; justify-content:space-between; gap:10px; flex-wrap:wrap; }
.live-dot { color:#d92c2c; font-weight:900; letter-spacing:.06em; }
.line { color:#0a7cff; font-weight:800; }

footer.disclaimer { margin-top: 34px; border-top: 2px solid #e7dfca;
  padding: 18px 4px 8px; color:#44586e; font-size: 14px; line-height: 1.6; }

.gamenav { display:flex; gap:10px; flex-wrap:wrap; margin: 16px 0 4px; }
.back { display:inline-flex; align-items:center; min-height: 50px;
  padding: 10px 18px; background:#ffffff; border: 2px solid #16283f;
  border-radius: 999px; color:#0a7cff; font-weight: 800; font-size: 16px; }

.hero { text-align:center; background:#ffffff; border:1px solid #e3dcc8;
  border-radius: 16px; padding: 20px 14px; margin-top: 14px;
  box-shadow: 0 2px 8px rgba(22,40,63,.07); }
.hero .lg { color:#0a7cff; letter-spacing:.2em; font-size: 14px;
  text-transform: uppercase; font-weight: 900; }
.hero .clock { color:#d92c2c; font-weight: 900; margin-top: 8px; font-size: 19px; }
.hero .clock.up { color:#a86e00; }
.hero .matchup { display:flex; justify-content:space-around; align-items:center;
  margin-top: 14px; gap: 8px; }
.hero .side { flex: 1; }
.hero .abbr { font-size: 15px; color:#44586e; font-weight:800; letter-spacing:.1em; }
.hero .name { font-size: 18px; font-weight: 800; margin-top: 2px; }
.hero .big { font-size: 58px; font-weight: 900; color:#16283f; line-height: 1.05; }
.hero .vs { color:#8a97a8; font-weight: 900; font-size: 20px; }

h3.block { color:#16283f; font-size: 19px; font-weight: 900;
  letter-spacing:.1em; text-transform: uppercase; margin: 28px 2px 12px;
  border-bottom: 3px solid; border-image: linear-gradient(90deg,#f5a300,#ffe066,#ffc933) 1;
  padding-bottom: 6px; }

/* Glanceable stat cards: one big number per team, one short label. */
.statgrid { display:grid; grid-template-columns: 1fr 1fr; gap: 12px; }
.statcard { background:#ffffff; border:1px solid #e3dcc8; border-top: 4px solid #0a7cff;
  border-radius: 16px;
  padding: 14px 12px 12px; text-align:center;
  box-shadow: 0 2px 8px rgba(22,40,63,.07); }
.statlab { color:#44586e; font-size: 14px; font-weight: 800;
  letter-spacing:.1em; text-transform: uppercase; margin-bottom: 8px; }
.statrow { display:flex; justify-content:space-around; align-items:flex-start; gap:6px; }
.statside { flex: 1; min-width: 0; }
.statnum { font-size: clamp(21px, 6.2vw, 29px); font-weight: 900;
  color:#16283f; line-height: 1.15; }
.statteam { color:#0a7cff; font-size: 13px; font-weight: 900;
  letter-spacing:.1em; margin-top: 3px; }

.move { background:#ffffff; border:1px solid #e3dcc8; border-radius: 16px;
  padding: 16px 18px; margin-bottom: 14px;
  box-shadow: 0 2px 8px rgba(22,40,63,.07); }
.move .ttl { font-weight: 900; font-size: 18px; }
.move .vals { display:flex; justify-content:space-between; margin-top: 8px;
  font-size: 16px; color:#33475e; }
.move .vals b { color:#16283f; font-size: 18px; }
.track { position: relative; height: 12px; background:#dfe8f3;
  border-radius: 6px; margin: 16px 2px 8px; }
.track .zero { position:absolute; left:50%; top:-3px; width:2px; height:18px;
  background:#9db4cc; }
.marker { position:absolute; top: 50%; width: 16px; height: 16px;
  border-radius: 50%; transform: translate(-50%, -50%); border: 2px solid #ffffff;
  box-shadow: 0 0 0 1px rgba(22,40,63,.35); }
.marker.open { background:#0a7cff; }
.marker.now { background: radial-gradient(circle at 35% 35%, #ffec9e, #ffc933 55%, #f0a500); }
.legend { display:flex; gap:18px; font-size:14px; font-weight: 600;
  color:#44586e; margin-top: 6px; }
.dot { display:inline-block; width:10px; height:10px; border-radius:50%;
  margin-right:6px; vertical-align: 0; }
.dot.b { background:#0a7cff; } .dot.g { background:#ffc933; }
.move .note { color:#a86e00; font-size: 16px; font-weight: 800; margin-top: 10px; }

.inj { background:#ffffff; border:1px solid #e3dcc8; border-radius: 16px;
  padding: 8px 18px; box-shadow: 0 2px 8px rgba(22,40,63,.07); }
.inj .item { padding: 12px 0; }
.inj .item + .item { border-top: 1px solid #eee7d3; }
.inj .who { font-weight: 800; font-size: 17px; }
.inj .st { font-weight: 900; font-size: 14px; letter-spacing:.06em;
  text-transform: uppercase; margin-left: 8px; }
.st.out { color:#c62828; } .st.questionable { color:#a86e00; } .st.probable { color:#2e7d4f; }
.inj .note { color:#33475e; font-size: 15px; margin-top: 3px; }

/* Second nav row (leagues) sticks just under the sport row; its active
   tab is electric blue so the two levels read differently at a glance. */
.leaguenav.row2 { top: 72px; z-index: 9; }
.leaguenav.lg .tab.on { background: linear-gradient(180deg,#4da3ff 0%,#0a7cff 55%,#0063d6 100%);
  border-color:#0063d6; color:#ffffff; box-shadow: 0 2px 8px rgba(10,124,255,.4); }

/* Coming-soon card for sports / leagues not on the board yet. */
.soon { text-align:center; background:#ffffff; border:1px solid #e3dcc8;
  border-top: 4px solid #ffc933; border-radius: 16px;
  padding: 30px 18px 26px; margin-top: 22px;
  box-shadow: 0 2px 8px rgba(22,40,63,.07); }
.soonlogo { display:inline-block; background:#05070c; border-radius:14px;
  padding: 10px 16px; }
.soonlogo img { width: 132px; height: auto; display:block; }
.soonname { font-size: 27px; font-weight: 900; letter-spacing:.06em;
  text-transform: uppercase; margin-top: 16px; }
.soonbig { font-size: 20px; font-weight: 800; color:#0a7cff; margin-top: 6px; }
.soonsub { color:#44586e; font-size: 16px; margin-top: 10px; }
.chips { display:flex; flex-wrap:wrap; gap:8px; justify-content:center;
  margin-top: 18px; }
.chip { border:2px solid #16283f; border-radius:999px; padding: 8px 16px;
  font-weight:800; font-size: 15px; background:#ffffff; }

/* Player props — game-page cards, one per player, whole card taps through
   to the player page. Hit bars are 10 segments: filled = overs. */
.propteam { font-size: 17px; font-weight: 900; letter-spacing:.05em;
  margin: 20px 2px 10px; color:#16283f; }
.propcard { display:block; background:#ffffff; border:1px solid #e3dcc8;
  border-left: 5px solid #ffc933; border-radius: 16px;
  padding: 14px 16px; margin-bottom: 12px;
  box-shadow: 0 2px 8px rgba(22,40,63,.07); }
.propcard:active { border-color:#0a7cff; }
.proprow { display:flex; justify-content:space-between; align-items:baseline;
  gap:10px; flex-wrap:wrap; }
.pname { font-size: 19px; font-weight: 900; }
.ppos { color:#0a7cff; font-weight: 800; font-size: 14px; letter-spacing:.06em; }
.propblock + .propblock { border-top: 1px solid #eee7d3;
  margin-top: 12px; padding-top: 10px; }
.propmain { display:flex; justify-content:space-between; align-items:baseline;
  gap:10px; flex-wrap:wrap; margin-top: 10px; }
.propblock:first-of-type .propmain { margin-top: 8px; }
.pline { font-size: 18px; font-weight: 900; color:#16283f; }
.pl10 { color:#44586e; font-weight: 700; font-size: 15px; }
.hitbar { display:flex; gap:3px; margin-top: 8px; }
.hitbar .seg { flex:1; height: 12px; border-radius: 3px; background:#e3ebf5; }
.hitbar .seg.on { background: linear-gradient(180deg,#4da3ff,#0a7cff 60%,#0063d6);
  box-shadow: inset 0 0 0 1px rgba(0,80,180,.35); }
.hitbar.lg .seg { height: 16px; }
.hittext { margin-top: 6px; font-size: 15px; font-weight: 800; color:#a86e00; }
.tapmore { margin-top: 12px; font-size: 14px; font-weight: 800; color:#0a7cff;
  letter-spacing:.04em; }
.factnote { color:#44586e; font-size: 15px; margin-top: 4px; }

/* Home page: Top Player Props Today strip. */
.propstrip { display:flex; gap: 10px; overflow-x:auto; padding: 4px 2px 12px; }
.featcard { flex: 0 0 auto; width: 216px; background:#ffffff;
  border:1px solid #e3dcc8; border-top: 4px solid #0a7cff; border-radius: 16px;
  padding: 12px 14px; box-shadow: 0 2px 8px rgba(22,40,63,.07); }
.featcard:active { border-color:#0a7cff; }
.featcard .fname { font-size: 17px; font-weight: 900; }
.featcard .fteam { color:#0a7cff; font-weight: 800; font-size: 13px;
  letter-spacing:.06em; margin-top: 2px; }
.featcard .fline { font-size: 16px; font-weight: 900; margin-top: 8px; }
.featcard .fmeta { color:#44586e; font-weight: 700; font-size: 13px; margin-top: 6px; }

/* Player page. */
.phead { text-align:center; background:#ffffff; border:1px solid #e3dcc8;
  border-top: 4px solid #ffc933; border-radius: 16px;
  padding: 20px 14px 16px; margin-top: 14px;
  box-shadow: 0 2px 8px rgba(22,40,63,.07); }
.phead .pmeta { color:#0a7cff; letter-spacing:.18em; font-size: 14px;
  text-transform: uppercase; font-weight: 900; }
.phead .pname2 { font-size: 31px; font-weight: 900; margin-top: 6px; line-height: 1.1; }
.phead .ppos2 { color:#44586e; font-weight: 800; font-size: 16px; margin-top: 4px; }
.seasonrow { display:flex; flex-wrap:wrap; gap: 8px; justify-content:center;
  margin-top: 16px; }
.seasonchip { background:#fffdf7; border:2px solid #e7dfca; border-radius: 12px;
  padding: 8px 10px; text-align:center; min-width: 74px; }
.seasonchip .v { font-size: 20px; font-weight: 900; color:#16283f; }
.seasonchip .k { font-size: 12px; font-weight: 800; letter-spacing:.08em;
  color:#44586e; text-transform: uppercase; margin-top: 2px; }
.seaslab { color:#44586e; font-size: 13px; font-weight: 800; letter-spacing:.12em;
  text-transform: uppercase; margin-top: 10px; }
.logwrap { background:#ffffff; border:1px solid #e3dcc8; border-radius: 16px;
  overflow:hidden; box-shadow: 0 2px 8px rgba(22,40,63,.07); }
table.log { width:100%; border-collapse: collapse; }
table.log th { background:#16283f; color:#ffffff; font-size: 13px;
  letter-spacing:.08em; text-transform: uppercase; padding: 10px 8px;
  text-align: right; }
table.log th:first-child, table.log th:nth-child(2) { text-align: left; }
table.log td { padding: 10px 8px; text-align: right; font-weight: 700;
  font-size: 16px; border-top: 1px solid #eee7d3; }
table.log td:first-child { font-weight: 800; text-align: left; white-space: nowrap; }
table.log td:nth-child(2) { text-align: left; }
table.log tr:nth-child(even) td { background:#fffdf7; }
"""

HEADER = """
<div class="brandband">
  <img src="{{ url_for('static', filename='logo.png') }}" alt="AOBE Stats">
  <div class="tagline">Educated bets, not educated guesses.</div>
  <div class="sub">Hawks don't guess. They see.</div>
  <div class="sub">Hawk vision: every stat that decides the game, in one glance.</div>
  <div class="sub">Live stats across every sport — football, basketball, baseball, hockey, soccer and more</div>
</div>
"""

SPORT_NAV = """
<nav class="leaguenav">
  {% for it in sport_items %}
  <a class="tab {{ 'on' if it.on else '' }}" href="{{ it.url }}">{{ it.name }}</a>
  {% endfor %}
</nav>
"""

LEAGUE_NAV = """
{% if league_items %}
<nav class="leaguenav lg row2">
  {% for it in league_items %}
  <a class="tab {{ 'on' if it.on else '' }}" href="{{ it.url }}">{{ it.name }}</a>
  {% endfor %}
</nav>
{% endif %}
"""

FOOTER = """
<footer class="disclaimer">
  <p style="text-align:center; font-weight:800; letter-spacing:.08em; color:#0a7cff; margin-bottom:10px;">HAWKS DON'T GUESS. THEY SEE.</p>
  <p><b>For information only.</b> The statistics shown here are facts about
  games already played or in progress, published for information and
  entertainment. No statistic, line, or trend on this site is a guarantee
  of any betting outcome, and nothing here is gambling advice.</p>
  <p style="margin-top:8px">AOBE Stats is not a sportsbook and takes no
  wagers. If gambling stops being fun, help is free and confidential:
  call or text 1-800-GAMBLER.</p>
</footer>
"""

HOME = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>AOBE Stats — Educated bets, not educated guesses.</title>
<style>""" + BASE_CSS + """</style></head>
<body>
""" + HEADER + SPORT_NAV + LEAGUE_NAV + """
<div class="wrap">
{% if featured %}
  <h2 class="league">Top Player Props Today</h2>
  <div class="propstrip">
  {% for f in featured %}
  <a class="featcard" href="{{ url_for('player_page', slug=f.slug) }}">
    <div class="fname">{{ f.name }}</div>
    <div class="fteam">{{ f.team_abbr }} · {{ f.matchup }}</div>
    <div class="fline">O/U {{ f.line }} {{ f.stat }}</div>
    <div class="hitbar">{% for i in range(f.of) %}<span class="seg {{ 'on' if i < f.hits }}"></span>{% endfor %}</div>
    <div class="fmeta">L10 avg {{ f.l10_avg }} · over in {{ f.hits }}/{{ f.of }}</div>
  </a>
  {% endfor %}
  </div>
{% endif %}
{% for league in leagues %}
  <h2 class="league">{{ league_names[league] }}</h2>
  {% for g in games if g.league == league %}
  <a class="card" href="{{ url_for('game_page', game_id=g.id) }}">
    <div class="row"><span class="team">{{ g.away }}</span>
      <span class="score">{{ g.away_score if g.away_score is not none else '' }}</span></div>
    <div class="row"><span class="team">{{ g.home }}</span>
      <span class="score">{{ g.home_score if g.home_score is not none else '' }}</span></div>
    <div class="meta">
      <span>{% if g.status == 'live' %}<span class="live-dot">● LIVE</span> · {% endif %}{{ g.detail }}</span>
      <span class="line">{{ g.card_line }}</span>
    </div>
  </a>
  {% endfor %}
{% endfor %}
""" + FOOTER + """
</div></body></html>
"""

SOON = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{{ soon.title }} — AOBE Stats</title>
<style>""" + BASE_CSS + """</style></head>
<body>
""" + HEADER + SPORT_NAV + LEAGUE_NAV + """
<div class="wrap">
<div class="soon">
  <div class="soonlogo"><img src="{{ url_for('static', filename='logo.png') }}" alt="AOBE Stats"></div>
  <div class="soonname">{{ soon.title }}</div>
  <div class="soonbig">Coming soon — the Hawk is watching.</div>
  <p class="soonsub">{{ soon.line }}</p>
  {% if soon.more_list %}
  <div class="chips">
    {% for s in soon.more_list %}<span class="chip">{{ s }}</span>{% endfor %}
  </div>
  <p class="soonsub">Each one joins the board in its turn.</p>
  {% endif %}
</div>
""" + FOOTER + """
</div></body></html>
"""

GAME = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{{ g.away }} vs {{ g.home }} — AOBE Stats</title>
{% if g.status == 'live' %}<meta http-equiv="refresh" content="45">{% endif %}
<style>""" + BASE_CSS + """</style></head>
<body>
""" + HEADER + """
<div class="wrap">
<div class="gamenav">
  <a class="back" href="{{ url_for('home') }}">← All games</a>
  <a class="back" href="{{ url_for('home') }}?sport={{ g.sport }}&league={{ g.league }}">More {{ league_name }} →</a>
</div>
<div class="hero">
  <div class="lg">{{ league_name }}</div>
  <div class="clock {{ '' if g.status == 'live' else 'up' }}">
    {% if g.status == 'live' %}● LIVE · {% endif %}{{ g.detail }}</div>
  <div class="matchup">
    <div class="side">
      <div class="abbr">{{ g.away_abbr }}</div>
      <div class="name">{{ g.away }}</div>
      <div class="big">{{ g.away_score if g.away_score is not none else '–' }}</div>
    </div>
    <div class="vs">@</div>
    <div class="side">
      <div class="abbr">{{ g.home_abbr }}</div>
      <div class="name">{{ g.home }}</div>
      <div class="big">{{ g.home_score if g.home_score is not none else '–' }}</div>
    </div>
  </div>
</div>

{% if g.pitchers %}
<h3 class="block">Probable pitchers</h3>
<div class="move">
  <div class="vals"><span>{{ g.away_abbr }} · <b>{{ g.pitchers.away }}</b></span>
    <span>{{ g.home_abbr }} · <b>{{ g.pitchers.home }}</b></span></div>
</div>
{% endif %}

<h3 class="block">The numbers that matter{% if g.status != 'live' %} · season rates{% endif %}</h3>
<div class="statgrid">
  {% for label in stat_labels %}
  <div class="statcard">
    <div class="statlab">{{ label }}</div>
    <div class="statrow">
      <div class="statside">
        <div class="statnum">{{ g.stats.away[label] }}</div>
        <div class="statteam">{{ g.away_abbr }}</div>
      </div>
      <div class="statside">
        <div class="statnum">{{ g.stats.home[label] }}</div>
        <div class="statteam">{{ g.home_abbr }}</div>
      </div>
    </div>
  </div>
  {% endfor %}
</div>

{% if prop_groups %}
<h3 class="block">Player Props</h3>
{% for grp in prop_groups %}
<div class="propteam">{{ grp.team }} · {{ grp.abbr }}</div>
{% for p in grp.players %}
<a class="propcard" href="{{ url_for('player_page', slug=p.slug) }}">
  <div class="proprow"><span class="pname">{{ p.name }}</span>
    <span class="ppos">{{ p.position }} · {{ p.team_abbr }}</span></div>
  {% for prop in p.props %}
  <div class="propblock">
    <div class="propmain"><span class="pline">O/U {{ prop.line }} {{ prop.stat }}</span>
      <span class="pl10">L10 avg {{ prop.l10_avg }}</span></div>
    <div class="hitbar">{% for i in range(prop.of) %}<span class="seg {{ 'on' if i < prop.hits }}"></span>{% endfor %}</div>
    <div class="hittext">Hit the over in {{ prop.hits }} of last {{ prop.of }}</div>
  </div>
  {% endfor %}
  <div class="tapmore">Tap for full player page →</div>
</a>
{% endfor %}
{% endfor %}
{% endif %}

<h3 class="block">Line movement</h3>
<div class="move">
  <div class="ttl">Spread</div>
  <div class="vals"><span>Opened <b>{{ mv.spread.open_label }}</b></span>
    <span>Now <b>{{ mv.spread.now_label }}</b></span></div>
  <div class="track"><div class="zero"></div>
    <div class="marker open" style="left: {{ mv.spread.open_pct }}%"></div>
    <div class="marker now" style="left: {{ mv.spread.now_pct }}%"></div>
  </div>
  <div class="legend"><span><span class="dot b"></span>Opening</span>
    <span><span class="dot g"></span>Current</span></div>
  <div class="note">{{ mv.spread.text }}</div>
</div>
<div class="move">
  <div class="ttl">Total (Over/Under)</div>
  <div class="vals"><span>Opened <b>{{ mv.total.open_label }}</b></span>
    <span>Now <b>{{ mv.total.now_label }}</b></span></div>
  <div class="track"><div class="zero"></div>
    <div class="marker open" style="left: {{ mv.total.open_pct }}%"></div>
    <div class="marker now" style="left: {{ mv.total.now_pct }}%"></div>
  </div>
  <div class="legend"><span><span class="dot b"></span>Opening</span>
    <span><span class="dot g"></span>Current</span></div>
  <div class="note">{{ mv.total.text }}</div>
</div>

<h3 class="block">Injuries</h3>
<div class="inj">
  {% for inj in g.injuries %}
  <div class="item">
    <span class="who">{{ inj.team }} · {{ inj.player }}</span>
    <span class="st {{ inj.status|lower }}">{{ inj.status }}</span>
    <div class="note">{{ inj.note }}</div>
  </div>
  {% else %}
  <div class="item"><span class="who">No injuries reported.</span></div>
  {% endfor %}
</div>
""" + FOOTER + """
</div></body></html>
"""


PLAYER = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{{ p.name }} — AOBE Stats</title>
<style>""" + BASE_CSS + """</style></head>
<body>
""" + HEADER + """
<div class="wrap">
<div class="gamenav">
  <a class="back" href="{{ url_for('home') }}">← All games</a>
  {% if g %}<a class="back" href="{{ url_for('game_page', game_id=g.id) }}">← {{ g.away_abbr }} @ {{ g.home_abbr }}</a>{% endif %}
</div>
<div class="phead">
  <div class="pmeta">{{ league_name }} · {{ p.team }}</div>
  <div class="pname2">{{ p.name }}</div>
  <div class="ppos2">{{ p.position }} · {{ p.team_abbr }}</div>
  <div class="seasonrow">
    {% for k, v in p.season.items() %}
    <div class="seasonchip"><div class="v">{{ v }}</div><div class="k">{{ k }}</div></div>
    {% endfor %}
  </div>
  <div class="seaslab">Season averages</div>
</div>

<h3 class="block">Prop hit rates</h3>
{% for prop in p.props %}
<div class="move">
  <div class="ttl">{{ prop.market }}</div>
  <div class="vals"><span>Line <b>O/U {{ prop.line }}</b></span>
    <span>Last 10 avg <b>{{ prop.l10_avg }}</b></span></div>
  <div class="hitbar lg">{% for i in range(prop.of) %}<span class="seg {{ 'on' if i < prop.hits }}"></span>{% endfor %}</div>
  <div class="hittext">Hit the over in {{ prop.hits }} of last {{ prop.of }}</div>
</div>
{% endfor %}
<p class="factnote">Hit rates are past results — facts from the last 10 games,
not a prediction of the next one.</p>

<h3 class="block">Last 10 games</h3>
<div class="logwrap">
<table class="log">
  <tr><th>Date</th><th>Opp</th>{% for c in p.log_columns %}<th>{{ c }}</th>{% endfor %}</tr>
  {% for row in p.log %}
  <tr><td>{{ row.date }}</td><td>{{ row.opp }}</td>{% for c in p.log_columns %}<td>{{ row.stats[c] }}</td>{% endfor %}</tr>
  {% endfor %}
</table>
</div>
""" + FOOTER + """
</div></body></html>
"""


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

@app.route("/")
def home():
    games = provider.todays_games()
    for g in games:
        g["card_line"] = card_line(g)

    sport = request.args.get("sport", "")
    if sport not in SPORT_NAMES:
        sport = ""
    league = request.args.get("league", "")
    if league:
        owner = LEAGUE_SPORT.get(league)
        if owner is None:
            league = ""
        else:
            sport = owner  # a league link always lands in its own sport
    if sport and league and league not in SPORT_LEAGUES.get(sport, []):
        league = ""

    base = url_for("home")
    sport_items = [{"name": "All Sports", "url": base, "on": not sport}]
    for code in SPORT_ORDER:
        sport_items.append({
            "name": SPORT_NAMES[code],
            "url": f"{base}?sport={code}",
            "on": sport == code,
        })

    league_items = []
    if sport and SPORT_LEAGUES.get(sport):
        league_items.append({
            "name": f"All {SPORT_NAMES[sport]}",
            "url": f"{base}?sport={sport}",
            "on": not league,
        })
        for lg in SPORT_LEAGUES[sport]:
            league_items.append({
                "name": LEAGUE_NAMES[lg],
                "url": f"{base}?sport={sport}&league={lg}",
                "on": league == lg,
            })

    # Coming soon: a sport with no leagues on the board yet, or a league
    # (e.g. WNBA) whose data has not lit up. No fake stats, ever.
    soon = None
    if sport and not SPORT_LEAGUES.get(sport):
        soon = {
            "title": SPORT_NAMES[sport],
            "line": f"{SPORT_NAMES[sport]} joins the board soon — the stats, "
                    "the lines, the injuries, all of it, the moment the Hawk lands.",
        }
        if sport == "more":
            soon["more_list"] = MORE_SPORTS
    elif league and league not in DATA_LEAGUES:
        soon = {
            "title": LEAGUE_NAMES[league],
            "line": f"The {LEAGUE_NAMES[league]} joins the board soon — the stats, "
                    "the lines, the injuries, all of it, the moment the Hawk lands.",
        }
    if soon is not None:
        return render_template_string(
            SOON, soon=soon, sport_items=sport_items, league_items=league_items,
        )

    if league:
        view = [g for g in games if g["league"] == league]
        leagues = [league] if view else []
    elif sport:
        view = [g for g in games if g["sport"] == sport]
        leagues = [lg for lg in LEAGUE_ORDER if any(g["league"] == lg for g in view)]
    else:
        view = games
        leagues = [lg for lg in LEAGUE_ORDER if any(g["league"] == lg for g in view)]
    # The featured-props strip belongs to the full All Sports board only.
    featured = provider.featured_props() if not sport and not league else []
    return render_template_string(
        HOME,
        games=view,
        leagues=leagues,
        league_names=LEAGUE_NAMES,
        sport_items=sport_items,
        league_items=league_items,
        featured=featured,
    )


@app.route("/game/<int:game_id>")
def game_page(game_id):
    g = provider.game(game_id)
    if g is None:
        abort(404)
    labels = list(g["stats"]["away"].keys())
    players = provider.players_for_game(game_id)
    prop_groups = []
    for abbr, team in ((g["away_abbr"], g["away"]), (g["home_abbr"], g["home"])):
        ps = [p for p in players if p["team_abbr"] == abbr]
        if ps:
            prop_groups.append({"team": team, "abbr": abbr, "players": ps})
    return render_template_string(
        GAME, g=g, mv=movement(g), stat_labels=labels,
        league_name=LEAGUE_NAMES.get(g["league"], g["league"]),
        prop_groups=prop_groups,
    )


@app.route("/player/<slug>")
def player_page(slug):
    p = provider.player(slug)
    if p is None:
        abort(404)
    return render_template_string(
        PLAYER, p=p, g=provider.game(p["game_id"]),
        league_name=LEAGUE_NAMES.get(p["league"], p["league"]),
    )


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "5057"))
    app.run(host="0.0.0.0", port=port)
