"""Unified cross-domain visit counter for the AOBE sites.

Dec 22, 2026 — Randy: "I want a counter on every single one of my
domains." AOBE Stats is the hub: every other AOBE site carries the
same one-line beacon snippet, which loads

    https://aobestats.com/beacon?d=<hostname>&p=<path>&t=<cache-bust>

as an image. This module serves that endpoint and keeps the counts
in a `domain_visits` table in the SAME durable store the Stats app
already uses for its members and native visits (Turso in
production, local SQLite otherwise) — app.py hands in its own
`_db()` connection factory, so the connection pattern (libsql
wrapper, schema handling, env vars) is exactly the app's, reused,
not reinvented.

Counts only — the same promise the Stats admin page makes in
print: "Counts only — no IPs and no visitor details are stored."
The beacon handler reads ONLY the `d` and `p` query parameters.
It never reads the visitor's IP, user agent, cookies or headers,
and the table has no column to put them in: one row per
(Denver day, domain, page) holding a running count.

Day boundaries are America/Denver, matching the native counter.

Stats' own native visit counter is untouched by this module and
remains the source of truth for aobestats.com itself; if Stats
pages ever carry the beacon too, their beacon row simply appears
in the summary alongside the rest.
"""

import re
import threading
from datetime import datetime
from zoneinfo import ZoneInfo

DENVER = ZoneInfo("America/Denver")

_SCHEMA_SQL = (
    "CREATE TABLE IF NOT EXISTS domain_visits ("
    "day TEXT NOT NULL, domain TEXT NOT NULL, page TEXT NOT NULL, "
    "count INTEGER NOT NULL DEFAULT 0, "
    "PRIMARY KEY (day, domain, page))")

_UPSERT_SQL = (
    "INSERT INTO domain_visits (day, domain, page, count) "
    "VALUES (?, ?, ?, 1) "
    "ON CONFLICT(day, domain, page) "
    "DO UPDATE SET count = count + 1")

# 1x1 transparent GIF (43 bytes) — the classic beacon payload.
GIF_1X1 = bytes.fromhex(
    "47494638396101000100800000000000ffffff21f9040100000000"
    "2c00000000010001000002024401003b")

_DOMAIN_RE = re.compile(r"^[a-z0-9]([a-z0-9.-]*[a-z0-9])?$")

# The AOBE domains the admin section always lists (zeros until a
# site's beacon starts landing). Any other domain that shows up in
# the table is listed too. aobestats.com is deliberately absent:
# Stats counts itself natively, one section up on the same page.
KNOWN_DOMAINS = [
    "therightload.com",
    "aobeserve.com",
    "777thetruth.com",
    "aobepublishing.com",
    "fixmycover.com",
    "aobeinc.com",
    "fixmymerch.com",
    "aobealert.com",
]

_ensure_lock = threading.Lock()
_ensured = {"done": False}


def _ensure_table(conn):
    """Create the table once per process. CREATE TABLE IF NOT
    EXISTS is idempotent, and the once-guard keeps the beacon —
    potentially the busiest endpoint here — from paying a schema
    round trip on every hit after the first."""
    if _ensured["done"]:
        return
    with _ensure_lock:
        if _ensured["done"]:
            return
        conn.execute(_SCHEMA_SQL)
        conn.commit()
        _ensured["done"] = True


def _clean_domain(raw):
    """Normalize a hostname for use as a counter key: lowercase,
    one leading 'www.' folded away (the same site, not two rows),
    and anything that doesn't look like a hostname is refused —
    a beacon can name a page, never inject a row label."""
    d = (raw or "").strip().lower()
    if d.startswith("www."):
        d = d[4:]
    if len(d) > 253 or "." not in d or not _DOMAIN_RE.match(d):
        return None
    return d


def _clean_page(raw):
    p = (raw or "/").strip() or "/"
    if not p.startswith("/"):
        p = "/" + p
    return p[:512]


def record_visit(get_conn, domain, page, now=None):
    """Add one to today's (Denver) count for domain+page.

    `get_conn` is the host app's connection factory (app.py's
    `_db()`), so the write rides the app's own Turso/SQLite
    pattern. `now` is injectable for tests; production callers
    leave it None and get the current Denver instant. Returns
    True when the count landed, False when the domain label was
    refused."""
    d = _clean_domain(domain)
    if d is None:
        return False
    p = _clean_page(page)
    instant = now or datetime.now(DENVER)
    day = instant.astimezone(DENVER).strftime("%Y-%m-%d")
    conn = get_conn()
    try:
        _ensure_table(conn)
        conn.execute(_UPSERT_SQL, (day, d, p))
        conn.commit()
        return True
    finally:
        conn.close()


def summary(get_conn, today=None):
    """Per-domain today + all-time totals for the admin page:
    a list of {"domain", "today", "all_time"} dicts — every
    KNOWN_DOMAINS entry (zeros where nothing has landed yet),
    plus any other domain present in the table."""
    day = (today or datetime.now(DENVER).date()).isoformat()
    conn = get_conn()
    try:
        _ensure_table(conn)
        today_map = {}
        for r in conn.execute(
                "SELECT domain, COALESCE(SUM(count), 0) FROM "
                "domain_visits WHERE day = ? GROUP BY domain",
                (day,)):
            today_map[r[0]] = r[1]
        all_map = {}
        for r in conn.execute(
                "SELECT domain, COALESCE(SUM(count), 0) FROM "
                "domain_visits GROUP BY domain"):
            all_map[r[0]] = r[1]
    finally:
        conn.close()
    domains = list(KNOWN_DOMAINS)
    for d in all_map:
        if d not in domains and d != "aobestats.com":
            domains.append(d)
    return [{"domain": d,
             "today": today_map.get(d, 0),
             "all_time": all_map.get(d, 0)} for d in domains]


def register(app, get_conn):
    """Attach GET /beacon to the host Flask app.

    The handler reads only the `d` (domain) and `p` (page) query
    parameters — never the IP, user agent or any header — and
    always answers with the 1x1 GIF, even if the count fails:
    a counter must never break or slow the page that carries it.
    CORS is wide open on purpose: any AOBE page on any domain may
    fire the beacon, and the response carries no data worth
    protecting (it is the same 43 bytes for everyone)."""
    from flask import make_response, request

    @app.route("/beacon")
    def _domain_beacon():
        try:
            record_visit(get_conn,
                         request.args.get("d", ""),
                         request.args.get("p", ""))
        except Exception:
            pass
        resp = make_response(GIF_1X1)
        resp.headers["Content-Type"] = "image/gif"
        resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"
        resp.headers["Access-Control-Allow-Origin"] = "*"
        return resp

    return app
