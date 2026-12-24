"""ESPN UFC source for the /ufc pages.

Dec 22, 2026 — Randy's order: build the UFC page so the
sports-bar banner (which lists UFC as live) tells the truth.
The source is ESPN's free, unofficial MMA API — no key, no
account, $0 — verified live on Dec 22, 2026 before a line of
this was written:

  * Scoreboard (site API):
    GET https://site.api.espn.com/apis/site/v2/sports/mma/ufc/scoreboard?dates=YYYYMMDD-YYYYMMDD
    One window call returned 7 real events (Dec 5, 2026 –
    Feb 13, 2027): each with name, date, venues[] (arena +
    city/state), and competitions[] — the bouts. Each bout
    carries its weight class (type.abbreviation), status,
    and two competitors with the athlete id, name, country
    flag, winner flag (finals), and the overall record
    summary ("16-10-0"). A final's play-by-play details name
    the method ("Unofficial Winner Decision" / "Kotko" /
    "Submission"), and status carries the closing round and
    clock (period / displayClock).

  * Athlete (core API):
    GET https://sports.core.api.espn.com/v2/sports/mma/leagues/ufc/athletes/{id}
    Carries the FULL tale of the tape Randy's spec demands:
    displayHeight ("5' 10\\""), displayWeight ("155.5 lbs"),
    displayReach ("74\\""), stance.text ("Orthodox"), age,
    dateOfBirth. Verified on real fighters (Oliveira, Lopes,
    Kowalkiewicz) — every field above was in the payload.

  * The site API's summary endpoint was tried and 404s for
    MMA events, scheduled and final alike — it is NOT used.
    Judges' linescores ride in the scoreboard payload in a
    shape whose meaning is not plain (per-round vs per-judge
    is ambiguous), so scorecards are NOT rendered: better
    absent than misread.

HONEST-EMPTY LAW (the site's standing rule): no sample or
placeholder fights, ever. Any transport failure, bad JSON,
or shape surprise answers empty/None — the page then says
plainly that there are no UFC events to show right now.
Nothing in this module invents a field: a tape row exists
only when ESPN's payload carried the value for that fighter.

SPEED LAW: responses cache in-process — the events window
for 15 minutes (cards change slowly), an athlete's tape for
a day (a man's height does not change overnight), a failed
athlete lookup for 15 minutes so a hiccup is not a day-long
blank. A list render costs at most one ESPN call; an event
render adds one call per fighter the first time only.
"""

import json
import threading
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

SITE_SCOREBOARD = (
    "https://site.api.espn.com/apis/site/v2/sports/mma/ufc/scoreboard")
CORE_ATHLETE = (
    "https://sports.core.api.espn.com/v2/sports/mma/leagues/ufc"
    "/athletes/")

WINDOW_TTL_S = 900        # events list: 15 minutes
ATHLETE_TTL_S = 86400     # tale of the tape: a day
ATHLETE_FAIL_TTL_S = 900  # a failed tape lookup: 15 minutes
TIMEOUT_S = 8
PAST_DAYS = 45            # recent events reach
FUTURE_DAYS = 75          # upcoming events reach

_DENVER = ZoneInfo("America/Denver")

_lock = threading.Lock()
_window_cache = {"at": 0.0, "events": None}
_athlete_cache = {}       # athlete id -> (fetched_at, tape|None)


def _get_json(url):
    """The one transport seam. Tests replace this function;
    the module never fetches any other way. Raises on any
    failure — callers convert that to honest empty."""
    req = urllib.request.Request(
        url, headers={"User-Agent":
                      "AOBEStats/1.0 (+https://aobestats.com)"})
    with urllib.request.urlopen(req, timeout=TIMEOUT_S) as resp:
        return json.loads(resp.read().decode("utf-8"))


# ---------------------------------------------------------------------------
# Mapping — payload -> page model. Every field below was seen
# in a real Dec 22, 2026 payload before it was mapped.
# ---------------------------------------------------------------------------

def _parse_dt(raw):
    if not raw:
        return None
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except (ValueError, AttributeError):
        return None


def _date_label(dt):
    if dt is None:
        return ""
    local = dt.astimezone(_DENVER)
    return (f"{local:%a, %b} {local.day}, {local:%Y} · "
            f"{local:%I:%M %p} {local:%Z}")


def _venue_line(event):
    venues = event.get("venues") or []
    if not venues:
        return ""
    v = venues[0] or {}
    addr = v.get("address") or {}
    place = ", ".join(x for x in (addr.get("city"), addr.get("state"))
                      if x)
    name = v.get("fullName") or ""
    return f"{name} · {place}" if name and place else name


def _state_of(status):
    t = (status or {}).get("type") or {}
    if t.get("state") == "in":
        return "live"
    if t.get("completed") or t.get("state") == "post":
        return "final"
    return "scheduled"


def _fighter(competitor):
    a = competitor.get("athlete") or {}
    record = ""
    for r in competitor.get("records") or []:
        if r.get("name") == "overall" or r.get("type") == "total":
            record = r.get("summary") or ""
            break
    return {
        "id": competitor.get("id"),
        "name": a.get("displayName") or a.get("fullName") or "",
        "record": record,
        "winner": bool(competitor.get("winner")),
        "country": ((a.get("flag") or {}).get("alt") or ""),
    }


_METHODS = {"kotko": "KO/TKO", "submission": "Submission",
            "decision": "Decision"}


def _method_of(comp):
    """The finish, from the bout's own play-by-play details:
    ESPN marks the winner entry "Unofficial Winner Decision"
    / "Kotko" / "Submission". Only those three observed words
    map; anything else stays absent rather than guessed."""
    for det in comp.get("details") or []:
        text = ((det.get("type") or {}).get("text") or "")
        if text.startswith("Unofficial Winner "):
            tail = text[len("Unofficial Winner "):].strip().lower()
            return _METHODS.get(tail, "")
    return ""


def _bout(comp):
    fighters = [_fighter(cc) for cc in comp.get("competitors") or []]
    status = comp.get("status") or {}
    state = _state_of(status)
    bout = {
        "id": comp.get("id"),
        "division": (comp.get("type") or {}).get("abbreviation") or "",
        "fighters": fighters,
        "state": state,
        "result": "",
        "method": "",
        "end": "",
    }
    if state == "final" and len(fighters) == 2:
        bout["method"] = _method_of(comp)
        winner = next((f for f in fighters if f["winner"]), None)
        loser = next((f for f in fighters if not f["winner"]), None)
        if winner and loser:
            bout["result"] = f"{winner['name']} def. {loser['name']}"
            if bout["method"]:
                bout["result"] += f" · {bout['method']}"
        period, clock = status.get("period"), status.get("displayClock")
        if period:
            bout["end"] = f"R{period}" + (f" · {clock}" if clock else "")
    return bout


def _event(event, with_bouts=False):
    dt = _parse_dt(event.get("date"))
    out = {
        "id": str(event.get("id") or ""),
        "name": event.get("name") or "",
        "date_label": _date_label(dt),
        "venue": _venue_line(event),
        "state": _state_of(event.get("status")),
        "url": f"/ufc/event/{event.get('id')}",
        "bouts_count": len(event.get("competitions") or []),
    }
    if with_bouts:
        # A bout is two fighters; a payload row with anything
        # else is a shape surprise and is left off the card
        # rather than rendered half-formed.
        out["bouts"] = [b for b in
                        (_bout(c) for c in event.get("competitions") or [])
                        if len(b["fighters"]) == 2]
    out["_dt"] = dt
    return out


# ---------------------------------------------------------------------------
# Fetches (cached) — every failure is honest empty, never a raise.
# ---------------------------------------------------------------------------

def _events_raw():
    now = time.time()
    with _lock:
        if _window_cache["events"] is not None and \
                now - _window_cache["at"] < WINDOW_TTL_S:
            return _window_cache["events"]
    today = datetime.now(timezone.utc)
    lo = (today - timedelta(days=PAST_DAYS)).strftime("%Y%m%d")
    hi = (today + timedelta(days=FUTURE_DAYS)).strftime("%Y%m%d")
    try:
        data = _get_json(f"{SITE_SCOREBOARD}?dates={lo}-{hi}")
        events = data.get("events")
        if not isinstance(events, list):
            events = []
    except Exception:
        events = []
    with _lock:
        _window_cache["at"] = now
        _window_cache["events"] = events
    return events


def athlete_tape(athlete_id):
    """One fighter's tale of the tape from the core athlete
    payload — only the fields ESPN actually carries for him.
    None on any failure (cached briefly), {} when the payload
    answered but carried none of the tape fields."""
    if athlete_id is None:
        return None
    key = str(athlete_id)
    now = time.time()
    with _lock:
        hit = _athlete_cache.get(key)
    if hit is not None:
        at, tape = hit
        ttl = ATHLETE_TTL_S if tape is not None else ATHLETE_FAIL_TTL_S
        if now - at < ttl:
            return tape
    try:
        d = _get_json(CORE_ATHLETE + key)
        if not isinstance(d, dict):
            raise ValueError("athlete payload not an object")
        tape = {}
        if d.get("age") is not None:
            tape["age"] = d["age"]
        if d.get("displayHeight"):
            tape["height"] = d["displayHeight"]
        if d.get("displayWeight"):
            tape["weight"] = d["displayWeight"]
        if d.get("displayReach"):
            tape["reach"] = d["displayReach"]
        stance = (d.get("stance") or {}).get("text")
        if stance:
            tape["stance"] = stance
    except Exception:
        tape = None
    with _lock:
        _athlete_cache[key] = (now, tape)
    return tape


def _tape_rows(fa, fb):
    """Tale-of-the-tape rows for one bout: a row exists only
    when at least one fighter has the value; a missing side is
    an empty cell — absent, never a placeholder."""
    rows = []

    def add(label, va, vb):
        if va or vb:
            rows.append({"label": label, "a": va or "", "b": vb or ""})

    fa, fb = fa or {}, fb or {}
    add("Age",
        str(fa["age"]) if fa.get("age") is not None else "",
        str(fb["age"]) if fb.get("age") is not None else "")
    add("Height", fa.get("height"), fb.get("height"))
    add("Weight", fa.get("weight"), fb.get("weight"))
    add("Reach", fa.get("reach"), fb.get("reach"))
    add("Stance", fa.get("stance"), fb.get("stance"))
    add("Record", fa.get("record"), fb.get("record"))
    return rows


# ---------------------------------------------------------------------------
# Page models — what app.py renders.
# ---------------------------------------------------------------------------

def events_view():
    """The /ufc list model: upcoming (live first, then by
    date) and recent finals (newest first). Both lists empty
    is the honest-empty state — the template says so."""
    mapped = [_event(e) for e in _events_raw()]
    upcoming = sorted(
        (e for e in mapped if e["state"] != "final"),
        key=lambda e: (e["state"] != "live", e["_dt"] is None,
                       e["_dt"] or datetime.max.replace(
                           tzinfo=timezone.utc)))
    recent = sorted(
        (e for e in mapped if e["state"] == "final"),
        key=lambda e: e["_dt"] or datetime.min.replace(
            tzinfo=timezone.utc),
        reverse=True)
    for e in mapped:
        e.pop("_dt", None)
    return {"upcoming": upcoming, "recent": recent}


def event_view(event_id):
    """One event's full card, or None when the id is not in
    the window (the route 404s). Each bout gains its tale of
    the tape: ESPN's athlete payload merged with the record
    the scoreboard itself printed for the bout."""
    want = str(event_id or "")
    for raw in _events_raw():
        if str(raw.get("id") or "") != want:
            continue
        detail = _event(raw, with_bouts=True)
        detail.pop("_dt", None)
        for bout in detail["bouts"]:
            tapes = []
            for f in bout["fighters"]:
                tape = athlete_tape(f["id"]) or {}
                if f.get("record"):
                    tape["record"] = f["record"]
                tapes.append(tape)
            while len(tapes) < 2:
                tapes.append({})
            bout["tape"] = _tape_rows(tapes[0], tapes[1])
        return detail
    return None
