"""
Pick-your-dinners page: a small web page on top of make_plan.py, for you and the
friends/family you share it with.

  1. Shows this week's dinner options (about 8, up to 2 per on-sale main). They're saved
     in meal_planner.db and shared by everyone; weekly_update.py (or the first start
     after fetch_sales.py) finds new ones.
  2. Each visitor ticks the dinners they want and clicks "Build my list".
  3. They get their own shopping list and savings. Everyone's picks and lists are kept
     separately (a cookie identifies each browser).

Sharing settings (in .env, or the hosting service's settings):
  PLANNER_PASSCODE        passcode for friends/family (no passcode = open, fine at home)
  PLANNER_ADMIN_PASSCODE  your passcode: also lets you search new options and read feedback
  PLANNER_DAILY_BUILDS    lists one person can build per day (default 15; admin unlimited)
  PLANNER_AUTO_UPDATE=1   refresh sales + options by itself each week (for hosting)
  HOST / PORT             set HOST=0.0.0.0 on a hosting service; PORT is usually given
On Railway, HOST, PLANNER_AUTO_UPDATE and the database location (its volume) are set
automatically.

Run:   python planner_app.py            (opens http://localhost:8765 in your browser)
Opts:  python planner_app.py --options 10 --no-browser
Stop:  Ctrl+C in the terminal window.
"""

import argparse
import time
import hmac
import html
import json
import os
import secrets
import sqlite3
import sys
import threading
import traceback
import urllib.parse
import webbrowser
from datetime import datetime, timedelta, timezone
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import fetch_sales
import kroger_cart
from fetch_sales import DB_PATH, HERE, load_env, require_env
from concurrent.futures import ThreadPoolExecutor

from make_plan import (AVOID_GROUPS, MIN_DINNER_SAVINGS, PROTEIN_GROUPS,
                       build_shopping_list, build_shopping_list_claude, find_dinners,
                       load_sales, main_order, make_shopping_list, price_str,
                       protein_group, save_plan, savings, write_markdown)

PORT = 8765
ESTIMATE_SERVINGS = 4   # the "Save $X" on each dinner card is for this many servings
COOKIE = "mp_visitor"
COOKIE_DAYS = 90

# This week's sales and the shared dinner options; reloaded when the database has newer ones
week = {"version": None, "options_at": None, "sales": [], "options": [], "fresh": False,
        "count": 8}
week_lock = threading.Lock()
search_lock = threading.Lock()

# Wrong passcode tries per connection, so a bot can't guess its way in
MAX_TRIES, TRY_WINDOW = 10, 15 * 60
failed_logins = {}
login_lock = threading.Lock()


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def connect():
    return sqlite3.connect(DB_PATH, timeout=30)


def setup_db() -> None:
    con = connect()
    with con:
        con.execute("CREATE TABLE IF NOT EXISTS dinner_options"
                    " (sales_fetched_at TEXT, recipes TEXT, created_at TEXT)")
        con.execute("""CREATE TABLE IF NOT EXISTS visitors (
            sid TEXT PRIMARY KEY, role TEXT, picked TEXT, servings INTEGER, result TEXT,
            builds_day TEXT, builds INTEGER, created_at TEXT, seen_at TEXT)""")
        # Added later: a visitor's own options (after "Find new options") and search count
        cols = {r[1] for r in con.execute("PRAGMA table_info(visitors)")}
        for col, kind in (("options", "TEXT"), ("options_week", "TEXT"),
                          ("searches_day", "TEXT"), ("searches", "INTEGER"),
                          # Kroger cart: their sign-in tokens and when this list went in
                          ("kroger_access", "TEXT"), ("kroger_refresh", "TEXT"),
                          ("kroger_expires", "REAL"), ("kroger_state", "TEXT"),
                          ("cart_added", "TEXT"),
                          # dinner filters: savings, proteins, time, foods to avoid
                          ("prefs", "TEXT")):
            if col not in cols:
                con.execute(f"ALTER TABLE visitors ADD COLUMN {col} {kind}")
        con.execute("""CREATE TABLE IF NOT EXISTS feedback (
            id INTEGER PRIMARY KEY AUTOINCREMENT, sid TEXT, name TEXT, page TEXT,
            message TEXT, created_at TEXT)""")
    con.close()


# ---------------------------------------------------------------- this week's options

def this_week() -> dict:
    """Sales + shared options for the newest sales sweep. Cheap to call per request:
    it only reloads when fetch_sales.py or a new search has written something newer."""
    location = require_env("KROGER_LOCATION_ID")
    con = connect()
    try:
        version = con.execute("SELECT max(fetched_at) FROM sale_items WHERE location_id = ?",
                              (location,)).fetchone()[0]
    except sqlite3.OperationalError:  # no sales sweep has run on this database yet
        version = None
    # Newest options for these sales; until they exist, last week's keep showing
    row = con.execute("SELECT recipes, created_at, sales_fetched_at = ? FROM dinner_options"
                      " ORDER BY sales_fetched_at = ? DESC, created_at DESC LIMIT 1",
                      (version, version)).fetchone()
    con.close()
    with week_lock:
        if version and version != week["version"]:
            week.update(version=version, sales=load_sales(location), options_at=None)
        if row and row[1] != week["options_at"]:
            week.update(options=json.loads(row[0]), options_at=row[1], fresh=bool(row[2]))
    return week


def search_options() -> None:
    """New options for everyone. Only one search runs at a time."""
    with search_lock:
        w = this_week()
        print(f"\nLooking for {w['count']} dinner options...")
        options = find_dinners(w["sales"], w["count"], per_main=2)
        if options:
            add_savings(options, w["sales"])
            worth = [r for r in options if (r.get("saves") or 0) >= MIN_DINNER_SAVINGS]
            if len(worth) < len(options):
                print(f"  Dropped {len(options) - len(worth)} dinner(s) saving under"
                      f" ${MIN_DINNER_SAVINGS:.2f}.")
            options = worth or options
            con = connect()
            with con:
                con.execute("INSERT INTO dinner_options VALUES (?, ?, ?)",
                            (w["version"], json.dumps(options), now()))
            con.close()
        print(f"Found {len(options)} options.\n")
        this_week()


def add_savings(options: list, sales: list) -> None:
    """Each dinner's own sale savings ("saves"), shown on its card: one small shopping
    list per dinner, a few at a time. Runs once a week and is shared by everyone."""
    print(f"Working out the savings for each of the {len(options)} dinners...")

    def one(rec):
        try:
            shopping = (build_shopping_list_claude([rec], sales, ESTIMATE_SERVINGS)
                        or build_shopping_list([rec], sales, ESTIMATE_SERVINGS))
            rec["saves"] = savings(shopping)[0]
        except Exception as e:  # a card without a number is fine
            print(f"  ! Couldn't work out savings for {rec.get('title')}: {e}")
            rec["saves"] = None
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(one, options))


def fill_missing_savings() -> None:
    """Options found before per-dinner savings existed get their numbers added."""
    with search_lock:
        w = this_week()
        if not w["options"] or all("saves" in r for r in w["options"]):
            return
        add_savings(w["options"], w["sales"])
        con = connect()
        with con:
            con.execute("UPDATE dinner_options SET recipes = ? WHERE created_at = ?",
                        (json.dumps(w["options"]), w["options_at"]))
        con.close()


def week_start() -> datetime:
    """Most recent Wednesday 10:00 UTC (early morning US time), when Kroger's weekly
    sales have started."""
    t = datetime.now(timezone.utc)
    start = (t - timedelta(days=(t.weekday() - 2) % 7)).replace(
        hour=10, minute=0, second=0, microsecond=0)
    return start if start <= t else start - timedelta(days=7)


def auto_update() -> None:
    """Background loop for a hosted planner: once a week (and on the very first start,
    when the database is empty), new sales then new options."""
    while True:
        wait = 3600
        try:
            this_week()
            if (week["version"] or "") < week_start().isoformat():
                print("New Kroger week - refreshing sales...")
                fetch_sales.main([])
                search_options()
            elif not week["fresh"]:
                search_options()
            fill_missing_savings()
        except BaseException as e:  # fetch_sales exits on config problems; keep serving
            if isinstance(e, KeyboardInterrupt):
                raise
            print(f"  ! Weekly update failed: {e!r} - trying again in 15 minutes")
            traceback.print_exc()
            wait = 900
        time.sleep(wait)


# ---------------------------------------------------------------- visitors

def passcodes() -> dict:
    out = {}
    if os.environ.get("PLANNER_PASSCODE"):
        out["guest"] = os.environ["PLANNER_PASSCODE"]
    if os.environ.get("PLANNER_ADMIN_PASSCODE"):
        out["admin"] = os.environ["PLANNER_ADMIN_PASSCODE"]
    return out


def daily_searches() -> int:
    try:
        return int(os.environ.get("PLANNER_DAILY_SEARCHES") or 3)
    except ValueError:
        return 3


def daily_builds() -> int:
    try:
        return int(os.environ.get("PLANNER_DAILY_BUILDS") or 15)
    except ValueError:
        return 15


def load_visitor(sid: str):
    con = connect()
    con.row_factory = sqlite3.Row
    row = con.execute("SELECT * FROM visitors WHERE sid = ?", (sid,)).fetchone()
    con.close()
    if not row:
        return None
    v = dict(row)
    v["picked"] = set(json.loads(v["picked"] or "[]"))
    v["result"] = json.loads(v["result"]) if v["result"] else None
    v["options"] = json.loads(v["options"]) if v.get("options") else None
    v["searches"] = v.get("searches") or 0
    for col in ("kroger_state", "cart_added"):
        v[col] = json.loads(v[col]) if v.get(col) else None
    v["prefs"] = json.loads(v["prefs"]) if v.get("prefs") else {}
    return v


VISITOR_COLUMNS = ("sid", "role", "picked", "servings", "result", "builds_day", "builds",
                   "created_at", "seen_at", "options", "options_week", "searches_day",
                   "searches", "kroger_access", "kroger_refresh", "kroger_expires",
                   "kroger_state", "cart_added", "prefs")


def save_visitor(v: dict) -> None:
    row = dict(v, picked=json.dumps(sorted(v["picked"])), seen_at=now(),
               searches=v.get("searches") or 0)
    for col in ("result", "options", "kroger_state", "cart_added", "prefs"):
        row[col] = json.dumps(v[col]) if v.get(col) else None
    con = connect()
    with con:
        con.execute(f"INSERT OR REPLACE INTO visitors ({', '.join(VISITOR_COLUMNS)})"
                    f" VALUES ({', '.join('?' * len(VISITOR_COLUMNS))})",
                    [row.get(c) for c in VISITOR_COLUMNS])
    con.close()


def new_visitor() -> dict:
    # With no passcodes set (just you, at home) everyone is the admin
    return {"sid": secrets.token_urlsafe(24), "role": None if passcodes() else "admin",
            "picked": set(), "servings": 4, "result": None, "builds_day": None,
            "builds": 0, "created_at": now(), "options": None, "options_week": None,
            "searches_day": None, "searches": 0, "kroger_access": None,
            "kroger_refresh": None, "kroger_expires": None, "kroger_state": None,
            "cart_added": None, "prefs": {}}


def options_for(v: dict) -> list:
    """The visitor's own options if they searched this week, else everyone's."""
    w = this_week()
    if v.get("options") and v.get("options_week") == w["version"]:
        return v["options"]
    return w["options"]


SAVE_STEPS = (0, 2, 4)       # "Save at least" choices, dollars
TIME_STEPS = (0, 30, 45)     # "Ready in" choices, minutes (0 = any)
GROUP_ORDER = [g for g, _ in PROTEIN_GROUPS] + ["Other"]


def read_prefs(form: dict) -> dict:
    """The filter bar's settings, from a submitted form, kept to the allowed choices."""
    def number(name, allowed):
        try:
            x = int((form.get(name) or ["0"])[0])
        except ValueError:
            return 0
        return x if x in allowed else 0
    return {"min_save": number("min_save", SAVE_STEPS),
            "max_time": number("max_time", TIME_STEPS),
            "proteins": [g for g in GROUP_ORDER if g in form.get("protein", [])],
            "avoid": " ".join((form.get("avoid") or [""])[0].split())[:120]}


def searches_left(v: dict) -> int:
    """New-option searches this visitor has left today (admin: unlimited)."""
    if v["role"] == "admin":
        return 99
    used = v["searches"] if v.get("searches_day") == datetime.now().strftime("%Y-%m-%d") else 0
    return max(0, daily_searches() - used)


# ---------------------------------------------------------------- HTML

def esc(x) -> str:
    return html.escape(str(x), quote=True)


def link(url) -> str:
    """Only real web links go into href/src."""
    return esc(url) if str(url).startswith(("http://", "https://")) else ""


def nice_date(iso) -> str:
    """'2026-11-27' -> 'Nov 27'"""
    try:
        d = datetime.strptime(str(iso)[:10], "%Y-%m-%d")
    except ValueError:
        return str(iso or "")
    return f"{d:%b} {d.day}"


ICON_CLOCK = ('<svg viewBox="0 0 24 24" aria-hidden="true"><circle cx="12" cy="12" r="9"/>'
              '<path d="M12 7v5l3 2"/></svg>')
ICON_REFRESH = ('<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M20 11a8 8 0 0 0-14.9-3.9L4 8'
                'M4 3.5V8h4.5M4 13a8 8 0 0 0 14.9 3.9L20 16m0 4.5V16h-4.5"/></svg>')
ICON_FILTER = ('<svg class="ficon" viewBox="0 0 24 24" aria-hidden="true">'
               '<path d="M4 6h16M7 12h10M10 18h4"/></svg>')
ICON_CHECK = '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M5 12.5l4.5 4.5L19 7.5"/></svg>'
LOGO = ('<svg class="logo" viewBox="0 0 32 32" aria-hidden="true"><circle cx="16" cy="16" r="15"/>'
        '<path d="M11 8v7a2 2 0 0 0 2 2v7M11 8v5M13 8v5M15 8v7a2 2 0 0 1-2 2M20 24V8c2 1 3 3.5 3 7h-3"/>'
        '</svg>')


def source_line(rec: dict) -> str:
    url = rec.get("sourceUrl") or rec.get("spoonacularSourceUrl") or ""
    site = rec.get("sourceName") or urllib.parse.urlparse(url).netloc or "recipe"
    mins = rec.get("readyInMinutes")
    # Foodista reports 45 min for nearly everything, so don't show it
    when = (f'<span class="mins">{ICON_CLOCK}{esc(mins)} min</span>'
            if mins and "foodista" not in url.lower() else "")
    return f'{when}<a href="{link(url)}" target="_blank" rel="noopener">{esc(site)}</a>'


def image_tag(rec: dict, cls: str) -> str:
    src = link(rec.get("image") or "")
    if not src:
        return f'<div class="{cls} noimg"></div>'
    return (f'<img class="{cls}" src="{src}" alt="" loading="lazy" '
            f'referrerpolicy="no-referrer">')


FONTS = ('<link rel="preconnect" href="https://fonts.googleapis.com">'
         '<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>'
         '<link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=Fraunces:opsz,wght@'
         '9..144,600;9..144,700&family=Inter:wght@400;500;600;700&display=swap">')

DARK = """
    --bg: #151714; --card: #1f221e; --text: #eef0ea; --muted: #a3a89f; --line: #30342e;
    --accent: #6fcf97; --accent-ink: #0f1a13; --accent-soft: #1d3326; --sale: #fb923c;
    --sale-soft: #3a2416; --scrim: rgba(0, 0, 0, .6); --shadow: 0 1px 2px rgba(0,0,0,.3);
"""

STYLE = """
:root {
  --bg: #faf7f2; --card: #ffffff; --text: #1f2a24; --muted: #6b7069; --line: #ebe5da;
  --accent: #2e7d4f; --accent-ink: #ffffff; --accent-soft: #e6f2ea; --sale: #c2410c;
  --sale-soft: #fdeee4; --scrim: rgba(20, 24, 20, .5);
  --shadow: 0 1px 2px rgba(31,42,36,.06), 0 6px 20px rgba(31,42,36,.07);
  --display: "Fraunces", Georgia, serif;
  --body: "Inter", system-ui, -apple-system, "Segoe UI", sans-serif;
}
@media (prefers-color-scheme: dark) {
  :root:not([data-theme="light"]) { DARK }
  :root:not([data-theme="light"]) .theme .sun { display: block; }
  :root:not([data-theme="light"]) .theme .moon { display: none; }
}
:root[data-theme="dark"] { DARK }
:root[data-theme="dark"] .theme .sun { display: block; }
:root[data-theme="dark"] .theme .moon { display: none; }
.theme { width: 38px; height: 38px; padding: 0; border-radius: 50%; flex: none; }
.theme svg { width: 18px; height: 18px; }
.theme .sun { display: none; }
.top .right { display: flex; align-items: center; gap: 10px; }
.corner { position: fixed; top: 16px; right: 16px; }
* { box-sizing: border-box; }
body { margin: 0; background: var(--bg); color: var(--text); font: 16px/1.5 var(--body);
       -webkit-font-smoothing: antialiased; }
main { max-width: 1120px; margin: 0 auto; padding: 0 16px 140px; }
a { color: var(--accent); }
svg { fill: none; stroke: currentColor; stroke-width: 2; stroke-linecap: round; stroke-linejoin: round; }

/* header */
.top { display: flex; align-items: center; justify-content: space-between; gap: 12px;
       padding: 18px 0; flex-wrap: wrap; }
.brand { display: flex; align-items: center; gap: 10px; font-weight: 700; letter-spacing: -.01em; }
.logo { width: 32px; height: 32px; color: var(--accent); stroke-width: 1.6; }
.logo circle { fill: var(--accent-soft); stroke: none; }
.week { font-size: .85rem; color: var(--muted); background: var(--card); border: 1px solid var(--line);
        padding: 5px 12px; border-radius: 999px; }
h1 { font-family: var(--display); font-weight: 700; font-size: clamp(1.9rem, 5vw, 2.6rem);
     line-height: 1.1; letter-spacing: -.02em; margin: 18px 0 8px; }
h2 { font-family: var(--display); font-size: 1.35rem; margin: 36px 0 14px; }
h3 { font-size: .78rem; font-weight: 700; color: var(--muted); text-transform: uppercase;
     letter-spacing: .08em; margin: 26px 0 10px; }
.sub { color: var(--muted); margin: 0 0 26px; max-width: 62ch; }

/* dinner cards */
.grid { display: grid; gap: 18px; grid-template-columns: repeat(auto-fill, minmax(250px, 1fr)); }
.card { position: relative; display: flex; flex-direction: column; background: var(--card);
        border-radius: 16px; overflow: hidden; box-shadow: var(--shadow); cursor: pointer;
        outline: 2px solid transparent; outline-offset: 0; transition: transform .15s, outline-color .15s; }
.card:hover { transform: translateY(-2px); }
.card input { position: absolute; opacity: 0; pointer-events: none; }
.card:has(input:checked) { outline-color: var(--accent); }
.card:has(input:focus-visible) { outline-color: var(--accent); outline-style: dashed; }
.tick { position: absolute; top: 12px; right: 12px; width: 32px; height: 32px; border-radius: 50%;
        background: rgba(0,0,0,.28); border: 2px solid #fff; display: grid;
        place-items: center; color: transparent; box-shadow: 0 1px 6px rgba(0,0,0,.35);
        transition: background .15s; }
.tick svg { width: 18px; height: 18px; stroke-width: 3; }
.card input:checked ~ .tick { background: var(--accent); border-color: var(--accent); color: var(--accent-ink); }
.saves { position: absolute; top: 12px; left: 12px; background: var(--card); color: var(--sale);
         font-weight: 700; font-size: .85rem; padding: 4px 11px; border-radius: 999px;
         box-shadow: 0 1px 6px rgba(0,0,0,.25); }
.filters { background: var(--card); border: 1px solid var(--line); border-radius: 16px;
           margin: 0 0 14px; box-shadow: var(--shadow); }
.filters summary { display: flex; align-items: center; gap: 12px; padding: 14px 18px;
                   cursor: pointer; list-style: none; user-select: none; }
.filters summary::-webkit-details-marker { display: none; }
.filters summary:focus-visible { outline: 2px solid var(--accent); outline-offset: -2px;
                                 border-radius: 16px; }
.ficon { flex: none; width: 20px; height: 20px; fill: none; stroke: var(--accent);
         stroke-width: 2.4; stroke-linecap: round; }
.fhead { flex: 1; min-width: 0; display: flex; flex-direction: column; gap: 1px; }
.fsum { color: var(--muted); font-size: .88rem; }
.fsum.on { color: var(--accent); font-weight: 600; }
.fopen { flex: none; display: flex; align-items: center; gap: 6px; color: var(--accent);
         font-weight: 600; font-size: .9rem; padding: 6px 12px; border-radius: 999px;
         border: 1px solid var(--line); }
.fopen::after { content: ""; width: 7px; height: 7px; border: solid currentColor;
                border-width: 0 2px 2px 0; transform: translateY(-2px) rotate(45deg);
                transition: transform .15s; }
.filters[open] .fopen::after { transform: translateY(1px) rotate(-135deg); }
.filters summary:hover .fopen { border-color: var(--accent); }
.fbody { display: grid; gap: 10px; padding: 4px 18px 16px; border-top: 1px solid var(--line);
         padding-top: 14px; }
.frow { display: flex; align-items: center; gap: 8px 14px; flex-wrap: wrap; }
.flabel { flex: 0 0 104px; color: var(--muted); font-size: .85rem; font-weight: 600; }
.chips { display: flex; gap: 6px; flex-wrap: wrap; }
.chip { position: relative; padding: 5px 12px; border-radius: 999px; border: 1px solid var(--line);
        font-size: .88rem; font-weight: 500; cursor: pointer; user-select: none; }
.chip input { position: absolute; opacity: 0; pointer-events: none; }
.chip:has(input:checked) { background: var(--accent-soft); border-color: var(--accent);
                           color: var(--accent); font-weight: 600; }
.chip:has(input:focus-visible) { outline: 2px solid var(--accent); outline-offset: 2px; }
.filters .avoid { flex: 1 1 220px; max-width: 360px; font: inherit; font-size: .9rem;
                  padding: 6px 12px; border-radius: 999px; border: 1px solid var(--line);
                  background: var(--bg); color: var(--text); }
.shown { color: var(--muted); font-size: .9rem; margin: -6px 0 14px; min-height: 0; }
.shown:empty { display: none; }
.shown a { color: var(--accent); font-weight: 600; }
.card.gone { display: none; }
@media (max-width: 560px) { .flabel { flex-basis: 100%; } }
.toolbar { display: flex; align-items: center; justify-content: space-between; gap: 12px 20px;
           flex-wrap: wrap; background: var(--card); border: 1px solid var(--line);
           border-radius: 16px; padding: 14px 16px 14px 20px; margin: 0 0 20px; box-shadow: var(--shadow); }
.toolbar .hint { color: var(--muted); flex: 1 1 280px; }
.toolbar .hint b { color: var(--text); }
.toolbar .do { display: flex; align-items: center; gap: 14px; flex-wrap: wrap; }
.toolbar .left { color: var(--muted); font-size: .85rem; }
button.cta { background: var(--accent-soft); color: var(--accent); border: 2px solid var(--accent);
             font-weight: 700; padding: 10px 20px; }
button.cta svg { width: 18px; height: 18px; stroke-width: 2.4; }
button.cta:hover:not(:disabled) { background: var(--accent); color: var(--accent-ink); }
@media (max-width: 560px) { .toolbar .do, button.cta { width: 100%; } }
.photo { display: block; width: 100%; aspect-ratio: 4 / 3; object-fit: cover; background: var(--line); }
.card .body { padding: 14px 16px 16px; display: flex; flex-direction: column; gap: 6px; flex: 1; }
.title { font-weight: 600; font-size: 1.05rem; line-height: 1.3; }
.meta { display: flex; align-items: center; gap: 12px; color: var(--muted); font-size: .88rem;
        margin-top: auto; min-width: 0; }
.meta a { color: var(--muted); text-decoration: none; min-width: 0; overflow: hidden;
          text-overflow: ellipsis; white-space: nowrap; }
.meta a:hover { color: var(--accent); text-decoration: underline; }
.mins { display: inline-flex; align-items: center; gap: 4px; flex: none; }
.mins svg { width: 15px; height: 15px; }

/* bottom bar */
.bar { position: fixed; left: 0; right: 0; bottom: 0; background: var(--card); z-index: 5;
       border-top: 1px solid var(--line); padding: 12px 16px calc(12px + env(safe-area-inset-bottom));
       box-shadow: 0 -6px 20px rgba(0,0,0,.06); }
.bar .inner { max-width: 1120px; margin: 0 auto; display: flex; gap: 12px 18px; align-items: center;
              flex-wrap: wrap; }
#count { font-weight: 600; }
.spacer { flex: 1; }
.stepper { display: inline-flex; align-items: center; gap: 8px; color: var(--muted); font-size: .92rem; }
.stepper .ctl { display: inline-flex; align-items: center; border: 1px solid var(--line);
                border-radius: 999px; overflow: hidden; background: var(--bg); }
.stepper button { border: 0; background: none; width: 36px; height: 36px; padding: 0; border-radius: 0;
                  font-size: 1.2rem; color: var(--text); }
.stepper input { width: 2.2em; text-align: center; border: 0; background: none; font: inherit;
                 font-weight: 600; color: var(--text); -moz-appearance: textfield; }
.stepper input::-webkit-inner-spin-button { -webkit-appearance: none; }
@media (max-width: 560px) {
  .bar .spacer { display: none; }
  #count { flex: 1; }
  .bar .primary { flex: 1 0 100%; }
}

/* buttons */
button, .btn { font: inherit; font-weight: 500; border-radius: 999px; padding: 10px 18px;
               border: 1px solid var(--line); background: var(--card); color: var(--text);
               cursor: pointer; text-decoration: none; display: inline-flex; align-items: center;
               justify-content: center; gap: 6px; }
button:hover, .btn:hover { border-color: var(--muted); }
button.primary { background: var(--accent); border-color: var(--accent); color: var(--accent-ink);
                 font-weight: 600; padding: 12px 24px; }
button.primary:hover { filter: brightness(1.06); }
button:disabled { opacity: .4; cursor: default; filter: none; }
.actions { display: flex; gap: 10px; flex-wrap: wrap; margin: 18px 0 0; }

/* list page */
.save { display: flex; align-items: center; gap: 18px; flex-wrap: wrap; background: var(--accent-soft);
        border-radius: 18px; padding: 20px 24px; margin: 6px 0 4px; }
.save .amount { font-family: var(--display); font-size: 2.6rem; font-weight: 700; line-height: 1;
                color: var(--accent); }
.save .label { font-weight: 600; }
.save .detail { color: var(--muted); font-size: .92rem; }
.chosen { display: grid; gap: 12px; grid-template-columns: repeat(auto-fill, minmax(280px, 1fr)); }
.chosen .row { display: flex; gap: 14px; align-items: center; background: var(--card);
               border-radius: 14px; padding: 10px; box-shadow: var(--shadow); }
.chosen .meta { margin-top: 4px; }
.chosen .row > div { min-width: 0; }
.thumb { width: 76px; height: 76px; border-radius: 10px; object-fit: cover; flex: none; background: var(--line); }
ul.list { list-style: none; padding: 0; margin: 0; background: var(--card); border-radius: 14px;
          box-shadow: var(--shadow); overflow: hidden; }
ul.list li + li { border-top: 1px solid var(--line); }
.item { display: flex; gap: 12px; align-items: flex-start; padding: 12px 16px; cursor: pointer; }
.item input { position: absolute; opacity: 0; pointer-events: none; }
.box { flex: none; width: 22px; height: 22px; margin-top: 1px; border-radius: 50%;
       border: 2px solid var(--line); display: grid; place-items: center; color: transparent; }
.box svg { width: 14px; height: 14px; stroke-width: 3.2; }
.item input:checked ~ .box { background: var(--accent); border-color: var(--accent); color: var(--accent-ink); }
.item input:focus-visible ~ .box { outline: 2px solid var(--accent); outline-offset: 2px; }
.what { flex: 1; min-width: 0; }
.name { font-weight: 600; }
.qty { color: var(--muted); }
.deal { display: block; color: var(--muted); font-size: .85rem; margin-top: 2px; }
.item input:checked ~ .what { opacity: .45; }
.item input:checked ~ .what .name { text-decoration: line-through; }
/* Kroger cart on: the tick means "buy this" - ticked reads normally, unticked fades */
.buy .item input:checked ~ .what { opacity: 1; }
.buy .item input:checked ~ .what .name { text-decoration: none; }
.buy .item input:not(:checked) ~ .what, .buy .item input:not(:checked) ~ .pill { opacity: .45; }
.item.off { cursor: default; } .item.off .box { visibility: hidden; }
.pill { flex: none; background: var(--sale-soft); color: var(--sale); font-weight: 700;
        font-size: .8rem; padding: 3px 10px; border-radius: 999px; white-space: nowrap; }

/* misc */
#busy { display: none; position: fixed; inset: 0; background: var(--scrim); z-index: 10;
        align-items: center; justify-content: center; padding: 16px; }
#busy > div { background: var(--card); padding: 26px 28px; border-radius: 18px; max-width: 340px;
              text-align: center; box-shadow: var(--shadow); }
#busy p { color: var(--muted); margin: 6px 0 0; }
.spinner { width: 34px; height: 34px; margin: 0 auto 12px; border-radius: 50%;
           border: 3px solid var(--accent-soft); border-top-color: var(--accent);
           animation: spin .9s linear infinite; }
@keyframes spin { to { transform: rotate(360deg); } }
.empty { background: var(--card); padding: 22px; border-radius: 14px; box-shadow: var(--shadow);
         color: var(--muted); }
.login { min-height: 100vh; display: grid; place-items: center; padding: 16px; }
.panel { width: 100%; max-width: 400px; background: var(--card); border-radius: 20px; padding: 32px 28px;
         box-shadow: var(--shadow); }
.panel .logo { width: 44px; height: 44px; }
.panel h1 { margin-top: 14px; }
.panel form { display: grid; gap: 12px; }
.panel label { font-weight: 600; font-size: .9rem; display: grid; gap: 6px; }
input[type=password], textarea, .fb input { width: 100%; font: inherit; padding: 11px 14px;
  border: 1px solid var(--line); border-radius: 12px; background: var(--bg); color: var(--text); }
input[type=password]:focus, textarea:focus, .fb input:focus { outline: 2px solid var(--accent); border-color: transparent; }
.error { color: var(--sale); background: var(--sale-soft); padding: 8px 12px; border-radius: 10px; }
.note { background: var(--accent-soft); border-radius: 12px; padding: 10px 14px; margin: 28px 0 0; }
.cart { display: flex; align-items: center; gap: 14px 18px; flex-wrap: wrap; margin: 18px 0 0;
        padding: 16px 18px; border: 1px solid var(--line); border-radius: 16px; background: var(--card); }
.cart .say { flex: 1 1 260px; color: var(--muted); font-size: .92rem; }
.cart .say b { color: var(--text); display: flex; align-items: center; gap: 6px; font-size: 1rem;
               margin-bottom: 2px; }
.cart .say b svg { width: 18px; height: 18px; fill: none; stroke: var(--accent); stroke-width: 2.6; }
.cart .say a { color: var(--accent); font-weight: 600; }
.cart form { margin: 0; }
.cart .error { flex-basis: 100%; margin: 0; }
.cart .say .error { margin-top: 8px; } .cart .say .error ul { margin: 4px 0 0; padding-left: 18px; }
@media (max-width: 560px) { .cart form, .cart button { width: 100%; } }
footer { margin-top: 48px; padding-top: 18px; border-top: 1px solid var(--line); display: flex;
         gap: 10px 22px; flex-wrap: wrap; align-items: flex-start; color: var(--muted); font-size: .92rem; }
footer .admin { display: flex; gap: 16px; flex-wrap: wrap; align-items: center; }
footer .admin button, footer .admin a { background: none; border: 0; padding: 0; color: var(--muted);
  text-decoration: underline; font-weight: 500; }
details.fb { flex: 1 1 320px; max-width: 560px; }
details.fb summary { cursor: pointer; }
details.fb form { display: grid; gap: 10px; margin-top: 12px; }
table { border-collapse: collapse; width: 100%; background: var(--card); border-radius: 14px;
        overflow: hidden; box-shadow: var(--shadow); }
td, th { text-align: left; padding: 10px 12px; border-top: 1px solid var(--line); vertical-align: top; }
th { border-top: 0; font-size: .8rem; color: var(--muted); text-transform: uppercase; letter-spacing: .06em; }
@media print {
  .bar, .actions, #busy, .noprint, footer, .top .week { display: none !important; }
  body { background: #fff; color: #000; }
  ul.list, .chosen .row, .save { box-shadow: none; border: 1px solid #ccc; }
  .chosen .row { break-inside: avoid; }
}
"""

STYLE = STYLE.replace("DARK", DARK.strip())

# The visitor's light/dark choice is kept in their browser only; without it the
# page follows the device's setting
THEME_HEAD = """<script>
try { const t = localStorage.getItem('mp-theme'); if (t) document.documentElement.dataset.theme = t; }
catch (e) {}
</script>"""
THEME_BUTTON = ('<button class="theme" type="button" onclick="toggleTheme()" '
                'aria-label="Switch between light and dark" title="Light / dark">'
                '<svg class="moon" viewBox="0 0 24 24" aria-hidden="true">'
                '<path d="M20 14.5A8 8 0 0 1 9.5 4a8 8 0 1 0 10.5 10.5z"/></svg>'
                '<svg class="sun" viewBox="0 0 24 24" aria-hidden="true"><circle cx="12" cy="12" r="4"/>'
                '<path d="M12 2v2M12 20v2M4.9 4.9l1.4 1.4M17.7 17.7l1.4 1.4M2 12h2M20 12h2'
                'M4.9 19.1l1.4-1.4M17.7 6.3l1.4-1.4"/></svg></button>')

BUSY_JS = """
function toggleTheme() {
  const root = document.documentElement;
  const dark = root.dataset.theme ? root.dataset.theme === 'dark'
                                  : matchMedia('(prefers-color-scheme: dark)').matches;
  root.dataset.theme = dark ? 'light' : 'dark';
  try { localStorage.setItem('mp-theme', root.dataset.theme); } catch (e) {}
}
document.querySelectorAll('form[data-busy]').forEach(f => f.addEventListener('submit', e => {
  document.querySelector('#busy p').textContent =
    (e.submitter && e.submitter.dataset.busy) || f.dataset.busy;
  document.getElementById('busy').style.display = 'flex';
}));
// Coming back with the Back button (e.g. from Kroger's sign-in): don't leave "working" up
addEventListener('pageshow', () => { document.getElementById('busy').style.display = 'none'; });
"""


def week_label() -> str:
    d = week_start()
    return f"Sales week of {d:%b} {d.day}"


def header() -> str:
    return (f'<header class="top"><div class="brand">{LOGO}Dinner planner</div>'
            f'<div class="right"><div class="week">{esc(week_label())}</div>{THEME_BUTTON}</div>'
            f'</header>')


def page(title: str, body: str, script: str = "", bare: bool = False) -> bytes:
    content = body if bare else f"{header()}{body}"
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<title>{esc(title)}</title>{THEME_HEAD}{FONTS}<style>{STYLE}</style></head>
<body><main>{content}</main>
<div id="busy"><div><div class="spinner"></div><b>Working on it…</b><p></p></div></div>
<script>{BUSY_JS}{script}</script></body></html>""".encode("utf-8")


def footer(v: dict, page_name: str, thanks: bool) -> str:
    admin = ""
    if v["role"] == "admin":
        admin = ('<div class="admin"><form method="post" action="/refresh" data-busy="Searching '
                 'recipe sites for new options for everyone. This takes a minute or two.">'
                 '<button type="submit">Refresh everyone&#39;s options</button></form>'
                 '<a href="/feedback">Read feedback</a></div>')
    if thanks:
        fb = '<p class="note">Thanks for the feedback!</p>'
    else:
        fb = f"""<details class="fb"><summary>Something look wrong? Send feedback</summary>
<form method="post" action="/feedback">
  <input type="hidden" name="page" value="{esc(page_name)}">
  <input name="name" maxlength="60" placeholder="Your name (optional)">
  <textarea name="message" rows="4" maxlength="2000" required
    placeholder="e.g. the chicken recipe was a side dish, the list said 3 onions but needed 1..."></textarea>
  <div><button type="submit">Send feedback</button></div>
</form></details>"""
    return f'<footer class="noprint">{fb}{admin}</footer>'


def login_page(error: str = "") -> bytes:
    err = f'<p class="error">{esc(error)}</p>' if error else ""
    return page("Dinner planner", f"""<div class="corner">{THEME_BUTTON}</div>
<div class="login"><div class="panel">
{LOGO}
<h1>Dinner planner</h1>
<p class="sub">Pick this week's dinners from what's on sale at Kroger, and get one shopping list.</p>{err}
<form method="post" action="/login">
  <label>Passcode <input type="password" name="code" autofocus required autocomplete="current-password"></label>
  <button class="primary" type="submit">Come in</button>
</form></div></div>""", bare=True)


def saves_badge(rec: dict) -> str:
    saved = rec.get("saves")
    return f'<span class="saves">Save ${saved:.2f}</span>' if saved and saved >= 0.5 else ""


def toolbar(v: dict, count: int) -> str:
    """The "find new options" call to action above the cards."""
    if not count:
        return ""
    left = searches_left(v)
    if left:
        note = "" if v["role"] == "admin" else (
            f'<span class="left">{left} new {"search" if left == 1 else "searches"} left today</span>')
        button = (f'<button class="cta" id="more" type="submit" form="build" formaction="/more" '
                  f'data-busy="Finding new dinners for you. This takes a minute or two.">'
                  f'{ICON_REFRESH}<span id="more-label">Find new options</span></button>')
    else:
        note = '<span class="left">No new searches left today</span>'
        button = f'<button class="cta" type="button" disabled>{ICON_REFRESH}Find new options</button>'
    return (f'<div class="toolbar noprint"><div class="hint"><b>Not feeling these?</b> Tick the '
            f'ones you like and swap out the rest for new dinners.</div>'
            f'<div class="do">{note}{button}</div></div>')


def filter_bar(v: dict, opts: list) -> str:
    """Save at least / protein / time / avoid. Filtering happens in the page; the choices
    are remembered for the visitor and steer "Find more like this"."""
    prefs = v.get("prefs") or {}
    sales = this_week()["sales"]
    groups = {protein_group(m) for m in (main_order(sales) if sales else [])}
    groups |= {protein_group(r.get("main") or "") for r in opts if r.get("main")}

    def chip(kind, name, value, label, on):
        return (f'<label class="chip"><input type="{kind}" name="{name}" value="{esc(value)}" '
                f'form="build"{" checked" if on else ""}>{esc(label)}</label>')
    save = "".join(chip("radio", "min_save", x, f"${x}+" if x else "Any",
                        x == prefs.get("min_save", 0)) for x in SAVE_STEPS)
    time_ = "".join(chip("radio", "max_time", x, f"{x} min or less" if x else "Any",
                         x == prefs.get("max_time", 0)) for x in TIME_STEPS)
    prot = "".join(chip("checkbox", "protein", g, g, g in prefs.get("proteins", []))
                   for g in GROUP_ORDER if g in groups)
    # Folded up to start; the summary line says what's on (filled in by FILTER_JS)
    return f"""<details class="filters noprint"><summary>{ICON_FILTER}
  <span class="fhead"><b>Filter dinners</b><span class="fsum" id="fsum">By savings, protein,
  cooking time or foods to avoid</span></span><span class="fopen">Show</span></summary>
<div class="fbody">
  <div class="frow"><span class="flabel">Save at least</span><div class="chips">{save}</div></div>
  <div class="frow"><span class="flabel">Protein</span><div class="chips">{prot}</div></div>
  <div class="frow"><span class="flabel">Ready in</span><div class="chips">{time_}</div></div>
  <div class="frow"><span class="flabel">Avoid</span><input class="avoid" name="avoid"
    form="build" maxlength="120" value="{esc(prefs.get("avoid", ""))}"
    placeholder="e.g. mushrooms, dairy, pork" aria-label="Foods to avoid"></div>
</div></details>"""


def card_data(rec: dict) -> str:
    """What the filter bar looks at, on each dinner card."""
    lines = [i.get("original") or i.get("name") or "" for i in rec.get("extendedIngredients", [])]
    text = " ".join([rec.get("title") or ""] + lines).lower()
    return (f'data-save="{rec.get("saves") or 0:.2f}" '
            f'data-group="{esc(protein_group(rec.get("main") or ""))}" '
            f'data-time="{int(rec.get("readyInMinutes") or 0)}" data-text="{esc(text)}"')


def options_page(v: dict, thanks: bool, note: str = "") -> bytes:
    opts = options_for(v)
    if not opts:
        grid = ('<p class="empty">This week\'s dinners are still being picked - check back in a '
                'few minutes.</p>' if v["role"] != "admin" else
                '<p class="empty">No dinner options yet. Use <b>Find new options</b> below to '
                'search for recipes.</p>')
    else:
        cards = []
        # Biggest savings first (the order they were found in doesn't mean anything)
        for rec in sorted(opts, key=lambda r: -(r.get("saves") or 0)):
            checked = " checked" if str(rec["id"]) in v["picked"] else ""
            cards.append(f"""<label class="card" {card_data(rec)}>
  <input type="checkbox" name="pick" value="{esc(rec["id"])}" form="build"{checked}>
  {image_tag(rec, "photo")}<span class="tick">{ICON_CHECK}</span>{saves_badge(rec)}
  <div class="body"><div class="title">{esc(rec.get("title") or "")}</div>
  <div class="meta">{source_line(rec)}</div></div></label>""")
        grid = f'<div class="grid">{"".join(cards)}</div>'
    last = ('<div class="actions"><a class="btn" href="/list">See my last list →</a></div>'
            if v["result"] else "")
    body = f"""<h1>This week's dinners</h1>
<p class="sub">Every dinner is built around something on sale at Kroger. Pick the ones you
want and we'll make one shopping list for all of them. Savings shown are for
{ESTIMATE_SERVINGS} servings of each dinner.</p>
{filter_bar(v, opts) if opts else ""}{toolbar(v, len(opts))}
<p class="shown noprint" id="shown">{esc(FILTER_NOTES.get(note, ""))}</p>
{grid}{last}{footer(v, "options", thanks)}
<form id="build" method="post" action="/build" data-busy="Building your shopping list. This takes under a minute.">
<div class="bar"><div class="inner">
  <span id="count"></span><span class="spacer"></span>
  <span class="stepper">Servings
    <span class="ctl"><button type="button" data-step="-1" aria-label="Fewer servings">−</button>
    <input type="number" name="servings" min="1" max="12" value="{esc(v['servings'])}" aria-label="Servings per dinner">
    <button type="button" data-step="1" aria-label="More servings">+</button></span></span>
  <button class="primary" id="go" type="submit">Build my list</button>
</div></div></form>"""
    script = """
const boxes = document.querySelectorAll('input[name=pick]');
function update() {
  const n = [...boxes].filter(b => b.checked).length;
  document.getElementById('count').textContent =
    n ? n + (n === 1 ? ' dinner' : ' dinners') + ' picked' : 'Pick your dinners';
  document.getElementById('go').disabled = !n;
  const more = document.getElementById('more');
  if (more) {
    const total = boxes.length, like = filtersActive();
    document.getElementById('more-label').textContent =
      n ? 'Keep ' + n + ', find ' + (total - n) + (like ? ' more like this' : ' new')
        : (like ? 'Find more like this' : 'Find new options');
    more.disabled = n >= total;
  }
}
boxes.forEach(b => b.addEventListener('change', update));
""" + FILTER_JS.replace("GROUPS_JSON", json.dumps(AVOID_GROUPS)) + """
const servings = document.querySelector('input[name=servings]');
document.querySelectorAll('[data-step]').forEach(b => b.addEventListener('click', () => {
  servings.value = Math.min(12, Math.max(1, (+servings.value || 4) + +b.dataset.step));
}));
"""
    return page("Pick dinners", body, script)


FILTER_NOTES = {"none": "No dinners on sale this week fit those filters - try loosening them."}

# Filters the cards in the page (same rules as make_plan.fits) and remembers the choices
FILTER_JS = r"""
const GROUPS = GROUPS_JSON;
const cards = [...document.querySelectorAll('.card')];
const q = s => document.querySelector(s), qa = s => [...document.querySelectorAll(s)];
function avoidWords(text) {
  const out = [];
  for (let t of text.toLowerCase().split(/[,;\n]+/)) {
    t = t.trim();
    if (!t) continue;
    const key = GROUPS[t.replace(/s+$/, '')] ? t.replace(/s+$/, '') : t;
    for (let w of (GROUPS[key] || [t])) {
      if (w.endsWith('s') && w.length > 3 && !GROUPS[w]) w = w.slice(0, -1);
      out.push(w);
    }
  }
  return out;
}
const escRe = w => w.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
function filters() {
  const pick = n => +((q('input[name=' + n + ']:checked') || {}).value || 0);
  return {min: pick('min_save'), time: pick('max_time'),
          prot: qa('input[name=protein]:checked').map(b => b.value),
          words: avoidWords(q('input[name=avoid]') ? q('input[name=avoid]').value : '')};
}
function filtersActive() {
  const f = filters();
  return !!(f.min || f.time || f.prot.length || f.words.length);
}
function applyFilters() {
  const f = filters(), res = f.words.map(w => new RegExp('\\b' + escRe(w) + '(e?s)?\\b'));
  let hidden = 0;
  cards.forEach(c => {
    const d = c.dataset, picked = c.querySelector('input[name=pick]').checked;
    const out = !picked && (+d.save < f.min || (f.prot.length && !f.prot.includes(d.group)) ||
      (f.time && +d.time > f.time) || res.some(r => r.test(d.text)));
    c.classList.toggle('gone', out);
    if (out) hidden++;
  });
  const shown = q('#shown');
  if (filtersActive()) {
    shown.innerHTML = 'Showing ' + (cards.length - hidden) + ' of ' + cards.length + ' dinners' +
      (hidden ? ' · ' + hidden + ' hidden by your filters' : '') +
      ' · <a href="#" id="clear">Clear filters</a>';
    q('#clear').onclick = e => {
      e.preventDefault();
      qa('.filters input').forEach(i => {
        if (i.type === 'text') i.value = '';
        else i.checked = i.type === 'radio' && i.value === '0';
      });
      changed();
    };
  } else if (!shown.dataset.note) shown.textContent = '';
  // The folded-up header says what's on, so filters are never on without anyone seeing
  const sum = q('#fsum'), parts = [];
  if (f.min) parts.push('Save $' + f.min + '+');
  if (f.prot.length) parts.push(f.prot.join(', '));
  if (f.time) parts.push(f.time + ' min or less');
  const avoid = q('input[name=avoid]') ? q('input[name=avoid]').value.trim() : '';
  if (avoid) parts.push('No ' + avoid);
  if (sum) {
    sum.textContent = parts.length ? parts.join(' · ')
                                   : 'By savings, protein, cooking time or foods to avoid';
    sum.classList.toggle('on', parts.length > 0);
  }
  update();
}
const fold = q('.filters');
const foldLabel = () => { q('.fopen').textContent = fold.open ? 'Hide' : 'Show'; };
if (fold) { fold.addEventListener('toggle', foldLabel); foldLabel(); }
let saveTimer;
function changed() {
  applyFilters();
  clearTimeout(saveTimer);
  saveTimer = setTimeout(() => {
    const data = new URLSearchParams();
    qa('.filters input').forEach(i => {
      if (i.type === 'text' || i.checked) data.append(i.name, i.value);
    });
    fetch('/prefs', {method: 'POST', body: data}).catch(() => {});
  }, 500);
}
if (q('#shown').textContent) q('#shown').dataset.note = '1';
qa('.filters input').forEach(i => i.addEventListener(i.type === 'text' ? 'input' : 'change', changed));
boxes.forEach(b => b.addEventListener('change', applyFilters));
applyFilters();
"""


CART_NOTES = {
    "declined": "Kroger sign-in was cancelled, so nothing was added.",
    "expired": "That Kroger sign-in link expired - please try again.",
}


def cart_panel(v: dict, items: int, note: str) -> str:
    """The "add to my Kroger cart" box on the list page. The ticks on the list choose
    what goes in (all on to start, except pantry items)."""
    if not items or not kroger_cart.enabled():
        return ""
    things = f"{items} {'item' if items == 1 else 'items'}"
    err = f'<p class="error">{esc(CART_NOTES[note])}</p>' if note in CART_NOTES else ""
    added = v.get("cart_added")
    if added:
        n = added["count"]
        say = (f'<b>{ICON_CHECK} Added {n} {"item" if n == 1 else "items"} to your Kroger cart on'
               f' {esc(nice_date(added["at"]))}</b>Open <a href="https://www.kroger.com/cart" '
               f'target="_blank" rel="noopener">your Kroger cart</a> to check amounts, pick a '
               f'delivery time and check out.')
        if added.get("failed"):
            names = "".join(f"<li>{esc(x)}</li>" for x in added["failed"])
            say += (f'<div class="error">Kroger wouldn&#39;t take {"this one" if len(added["failed"]) == 1 else "these"}'
                    f' - add {"it" if len(added["failed"]) == 1 else "them"} on kroger.com:'
                    f'<ul>{names}</ul></div>')
        button = '<button type="submit" id="cart-go" data-again>Add them again</button>'
    else:
        say = ('<b>Order it from Kroger</b>Untick anything you already have, and we&#39;ll '
               'add the rest to your Kroger cart. You check out on kroger.com.')
        button = (f'<button class="cta" type="submit" id="cart-go">'
                  f'Add {things} to my Kroger cart</button>')
    return (f'<div class="cart noprint">{err}<div class="say">{say}</div>'
            f'<form id="cartform" method="post" action="/cart" '
            f'data-busy="Adding items to your Kroger cart...">{button}</form></div>')


CART_JS = """
const adds = document.querySelectorAll('input[name=add]'), go = document.getElementById('cart-go');
function cartCount() {
  const n = [...adds].filter(b => b.checked).length, things = n + (n === 1 ? ' item' : ' items');
  go.disabled = !n;
  go.textContent = 'again' in go.dataset ? 'Add ' + things + ' again'
                                         : 'Add ' + things + ' to my Kroger cart';
}
if (go) { adds.forEach(b => b.addEventListener('change', cartCount)); cartCount(); }
const again = document.querySelector('[data-again]');
if (again) again.addEventListener('click', e => {
  if (!confirm('Add these items to your Kroger cart again? They would go on top of the ones already there.'))
    e.preventDefault();
});
"""


def list_page(v: dict, thanks: bool, cart_note: str = "") -> bytes:
    plan, shopping, servings = v["result"]
    saved, cost = savings(shopping)
    rows = "".join(f"""<div class="row">{image_tag(rec, "thumb")}<div>
  <div class="title">{esc(rec.get("title") or "")}</div><div class="meta">{source_line(rec)}</div>
  </div></div>""" for rec in plan)

    # With the Kroger cart on, each row's tick means "add this to my cart"; otherwise
    # it's a plain checklist for shopping in the store
    cart_on = kroger_cart.enabled() and any(x["sale"] or x.get("match") for x in shopping)
    ul = '<ul class="list buy">' if cart_on else '<ul class="list">'

    def item(s, deal="", pill="", pick=None):
        """pick: (position in the list, ticked?) in cart mode; "none" = no Kroger product."""
        what = (f'<span class="what"><span class="name">{esc(s["name"])}</span> '
                f'<span class="qty">· {esc(s["quantity"])}</span>{deal}</span>{pill}')
        if pick == "none":
            return f'<li><div class="item off"><span class="box"></span>{what}</div></li>'
        box = '<input type="checkbox">'
        if pick:
            box = (f'<input type="checkbox" name="add" value="{pick[0]}" form="cartform"'
                   f'{" checked" if pick[1] else ""}>')
        return f'<li><label class="item">{box}<span class="box">{ICON_CHECK}</span>{what}</label></li>'

    parts = []
    on_sale = [s for s in shopping if s["sale"]]
    if on_sale:
        lis = []
        for i, s in enumerate(shopping):
            if not s["sale"]:
                continue
            sale = s["sale"]
            pill = (f'<span class="pill">save ${sale["saved"]:.2f}</span>'
                    if sale["saved"] >= 0.01 else "")
            ends = f' · ends {esc(nice_date(sale["expires"]))}' if sale["expires"] else ""
            deal = (f'<span class="deal">{esc(sale["product"])} · {esc(price_str(sale))}'
                    f'{ends}</span>')
            lis.append(item(s, deal, pill, (i, True) if cart_on else None))
        parts.append(f'<h3>On sale this week</h3>{ul}{"".join(lis)}</ul>')
    def other(i, s):
        """A non-sale line, with the Kroger product picked for it (if the list has picks)."""
        if not cart_on:
            return item(s)
        m = s.get("match")
        if not m:
            return item(s, '<span class="deal">Not at Kroger - get it separately</span>', "", "none")
        per_lb = "/lb" if m.get("sold_by") == "WEIGHT" else ""
        times = f'{m["quantity"]} × ' if m["quantity"] > 1 else ""
        deal = (f'<span class="deal">{times}{esc(m["product"])} · {esc(m["size"])} · '
                f'${m["price"]:.2f}{per_lb}</span>')
        return item(s, deal, "", (i, not s.get("pantry")))

    aisles = {}
    for i, s in enumerate(shopping):
        if not s["sale"] and not s.get("pantry"):
            aisles.setdefault(s["aisle"], []).append((i, s))
    for aisle, items in aisles.items():
        parts.append(f'<h3>{esc(aisle)}</h3>{ul}{"".join(other(i, s) for i, s in items)}</ul>')
    pantry = [(i, s) for i, s in enumerate(shopping) if s.get("pantry")]
    if pantry:
        parts.append(f'<h3>Check your pantry first</h3>{ul}'
                     f'{"".join(other(i, s) for i, s in pantry)}</ul>')
    addable = len(on_sale) + sum(1 for s in shopping if not s["sale"] and s.get("match"))

    banner = (f'<div class="save"><div class="amount">${saved:.2f}</div><div>'
              f'<div class="label">saved with this week\'s sales</div>'
              f'<div class="detail">${cost:.2f} at sale price instead of ${cost + saved:.2f}, '
              f'across {len(on_sale)} sale items</div></div></div>' if saved else "")
    n = len(plan)
    body = f"""<h1>Your shopping list</h1>
<p class="sub">{n} {"dinner" if n == 1 else "dinners"}, {esc(servings)} servings each · {len(shopping)} items</p>
{banner}{cart_panel(v, addable, cart_note)}
<div class="actions"><a class="btn" href="/">← Change dinners</a>
<button type="button" onclick="window.print()">Print</button></div>
<h2>Dinners</h2><div class="chosen">{rows}</div>
<h2>Shopping list</h2>{"".join(parts)}{footer(v, "list", thanks)}"""
    return page("Shopping list", body, CART_JS)


def feedback_list_page() -> bytes:
    con = connect()
    rows = con.execute("SELECT created_at, name, page, message FROM feedback"
                       " ORDER BY id DESC LIMIT 200").fetchall()
    con.close()
    trs = "".join(f"<tr><td>{esc(r[0][:16].replace('T', ' '))}</td><td>{esc(r[1] or '')}</td>"
                  f"<td>{esc(r[2])}</td><td>{esc(r[3])}</td></tr>" for r in rows)
    table = (f"<table><tr><th>When (UTC)</th><th>Who</th><th>Page</th><th>Message</th></tr>"
             f"{trs}</table>" if rows else '<p class="empty">No feedback yet.</p>')
    return page("Feedback", f"""<h1>Feedback</h1>
<p class="sub">{len(rows)} {"message" if len(rows) == 1 else "messages"} from testers.</p>
{table}<div class="actions"><a class="btn" href="/">← Back</a></div>""")


def error_page(message: str) -> bytes:
    return page("Something went wrong", f"""<h1>Something went wrong</h1>
<p class="empty">{esc(message)}</p><div class="actions"><a class="btn" href="/">← Back</a></div>""")


# ---------------------------------------------------------------- web server

class Handler(BaseHTTPRequestHandler):
    visitor = None
    new_cookie = False

    # -- plumbing

    def identify(self) -> dict:
        cookie = SimpleCookie(self.headers.get("Cookie") or "")
        sid = cookie[COOKIE].value if COOKIE in cookie else ""
        v = load_visitor(sid) if sid else None
        if not v:
            v = new_visitor()
            save_visitor(v)
            self.new_cookie = True
        self.visitor = v
        return v

    def finish_headers(self) -> None:
        if self.new_cookie:
            secure = "; Secure" if self.headers.get("X-Forwarded-Proto") == "https" else ""
            self.send_header("Set-Cookie", f"{COOKIE}={self.visitor['sid']}; Path=/; HttpOnly;"
                             f" SameSite=Lax; Max-Age={COOKIE_DAYS * 86400}{secure}")
        self.end_headers()

    def send_page(self, content: bytes, code: int = 200) -> None:
        self.send_response(code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-store")
        self.finish_headers()
        self.wfile.write(content)

    def go_to(self, path: str) -> None:
        self.send_response(303)
        self.send_header("Location", path)
        self.finish_headers()

    def run(self, action) -> None:
        try:
            action()
        except SystemExit as e:  # make_plan's "nothing to do" messages
            self.send_page(error_page(str(e)), 500)
        except Exception as e:
            traceback.print_exc()
            self.send_page(error_page(f"{type(e).__name__}: {e}"), 500)

    # -- routes

    def do_GET(self):
        self.run(self.get)

    def do_POST(self):
        self.run(self.post)

    def get(self):
        path, _, query = self.path.partition("?")
        params = urllib.parse.parse_qs(query)
        thanks = "thanks=1" in query
        if path == "/favicon.ico":
            self.send_response(404)
            return self.end_headers()
        v = self.identify()
        if not v["role"]:
            return self.send_page(login_page())
        if path == "/":
            self.send_page(options_page(v, thanks, (params.get("note") or [""])[0]))
        elif path == "/list" and v["result"]:
            self.send_page(list_page(v, thanks, (params.get("cart") or [""])[0]))
        elif path == "/kroger/callback":
            self.kroger_callback(params)
        elif path == "/list":
            self.go_to("/")
        elif path == "/feedback" and v["role"] == "admin":
            self.send_page(feedback_list_page())
        else:
            self.send_page(error_page("Page not found."), 404)

    def post(self):
        length = min(int(self.headers.get("Content-Length") or 0), 100_000)
        form = urllib.parse.parse_qs(self.rfile.read(length).decode("utf-8", "replace"))
        v = self.identify()
        if self.path == "/login":
            return self.login(form)
        if not v["role"]:
            return self.send_page(login_page(), 403)
        if self.path == "/build":
            self.build(form)
        elif self.path == "/feedback":
            self.feedback(form)
        elif self.path == "/more":
            self.more(form)
        elif self.path == "/prefs":
            v["prefs"] = read_prefs(form)
            save_visitor(v)
            self.send_response(204)
            self.finish_headers()
        elif self.path == "/cart" and v["result"] and kroger_cart.enabled():
            self.cart(form)
        elif self.path == "/refresh" and v["role"] == "admin":
            search_options()
            self.go_to("/")
        else:
            self.send_page(error_page("Page not found."), 404)

    def client_ip(self) -> str:
        # Behind a hosting service's proxy the visitor's address is in X-Forwarded-For.
        # Use the last entry - the one the proxy added; earlier ones can be faked.
        forwarded = (self.headers.get("X-Forwarded-For") or "").split(",")[-1].strip()
        return forwarded or self.client_address[0]

    def login(self, form: dict) -> None:
        ip, t = self.client_ip(), time.time()
        with login_lock:
            tries = [x for x in failed_logins.get(ip, []) if t - x < TRY_WINDOW]
            failed_logins[ip] = tries
        if len(tries) >= MAX_TRIES:
            return self.send_page(login_page("Too many wrong tries - wait 15 minutes."), 429)
        code = (form.get("code") or [""])[0].strip()
        for role in ("admin", "guest"):
            expected = passcodes().get(role)
            if expected and hmac.compare_digest(code.encode(), expected.encode()):
                # Fresh visitor id on sign-in, so an id handed out before sign-in is useless
                v = dict(self.visitor, sid=secrets.token_urlsafe(24), role=role)
                save_visitor(v)
                self.visitor, self.new_cookie = v, True
                return self.go_to("/")
        with login_lock:
            failed_logins.setdefault(ip, []).append(t)
        print(f"Wrong passcode try from {ip}")
        self.send_page(login_page("That passcode didn't work."), 403)

    def build(self, form: dict) -> None:
        v = self.visitor
        options = {str(rec["id"]): rec for rec in options_for(v)}
        picked = [x for x in dict.fromkeys(form.get("pick", [])) if x in options]
        if not picked:
            return self.go_to("/")
        today = datetime.now().strftime("%Y-%m-%d")
        if v["builds_day"] != today:
            v["builds_day"], v["builds"] = today, 0
        if v["role"] != "admin" and v["builds"] >= daily_builds():
            return self.send_page(error_page(
                "You've built the most lists allowed for today - try again tomorrow."), 429)
        try:
            servings = max(1, min(12, int(form.get("servings", ["4"])[0])))
        except ValueError:
            servings = 4
        plan = [options[x] for x in picked]
        print(f"Building a list for: {', '.join(r['title'] for r in plan)}")
        shopping = make_shopping_list(plan, this_week()["sales"], servings)
        if kroger_cart.enabled():
            try:  # a Kroger product for each non-sale item, for the cart button
                kroger_cart.match_products(shopping)
            except Exception as e:  # the list still works without them
                print(f"  ! Couldn't match items to Kroger products: {e}")
        save_plan(plan, shopping, v["sid"][:8])
        if v["role"] == "admin":
            write_markdown(plan, shopping, servings, HERE / "meal_plan.md")
        saved, _ = savings(shopping)
        print(f"Done: {len(shopping)} items, saves about ${saved:.2f}\n")
        v.update(picked=set(picked), servings=servings, result=[plan, shopping, servings],
                 builds=v["builds"] + 1, cart_added=None)
        save_visitor(v)
        self.go_to("/list")

    def more(self, form: dict) -> None:
        """Keep the dinners the visitor ticked, replace the rest with new ones (theirs only)."""
        v, w = self.visitor, this_week()
        v["prefs"] = prefs = read_prefs(form)
        shown = options_for(v)
        ids = set(form.get("pick", []))
        keep = [r for r in shown if str(r["id"]) in ids]
        wanted = w["count"] - len(keep)
        try:
            v["servings"] = max(1, min(12, int(form.get("servings", ["4"])[0])))
        except ValueError:
            pass
        if wanted <= 0:
            v["picked"] = {str(r["id"]) for r in keep}
            save_visitor(v)
            return self.go_to("/")
        if not searches_left(v):
            return self.send_page(error_page(
                "You've used today's new-option searches - try again tomorrow."), 429)
        if not main_order(w["sales"], prefs):  # nothing on sale fits - don't spend a search
            save_visitor(v)
            return self.go_to("/?note=none")
        today = datetime.now().strftime("%Y-%m-%d")
        if v.get("searches_day") != today:
            v["searches_day"], v["searches"] = today, 0
        v["searches"] += 1
        save_visitor(v)  # count the search even if it fails part-way
        print(f"Finding {wanted} new options (keeping {len(keep)}) for {prefs}...")
        new = find_dinners(w["sales"], wanted, per_main=2, avoid=shown, prefs=prefs)
        if new:
            add_savings(new, w["sales"])
        # A short search keeps some of the old ones, so the page never empties out
        rest = [r for r in shown if r not in keep][:max(0, wanted - len(new))]
        v.update(options=keep + new + rest, options_week=w["version"],
                 picked={str(r["id"]) for r in keep})
        save_visitor(v)
        print(f"Done: {len(new)} new options.")
        self.go_to("/")

    # -- Kroger cart

    def kroger_sign_in(self, picks: list) -> None:
        """Send the visitor to Kroger to allow adding to their cart; back at /kroger/callback."""
        v = self.visitor
        redirect = kroger_cart.redirect_uri()
        v["kroger_state"] = {"state": secrets.token_urlsafe(24), "redirect": redirect,
                             "picks": picks}
        save_visitor(v)
        self.go_to(kroger_cart.authorize_url(redirect, v["kroger_state"]["state"]))

    def kroger_token(self):
        """A working access token for this visitor, renewing it if needed; None = sign in."""
        v = self.visitor
        if v.get("kroger_access") and time.time() < (v.get("kroger_expires") or 0):
            return v["kroger_access"]
        if v.get("kroger_refresh"):
            try:
                tok = kroger_cart.refresh(v["kroger_refresh"])
            except kroger_cart.NeedsSignIn:
                return None
            v.update(kroger_access=tok["access"], kroger_refresh=tok["refresh"],
                     kroger_expires=tok["expires"])
            save_visitor(v)
            return tok["access"]
        return None

    def add_list_to_cart(self, token: str, picks: list) -> None:
        """picks: positions in the shopping list of the sale items the visitor left ticked."""
        v = self.visitor
        shopping = v["result"][1]
        chosen = [shopping[i] for i in picks if 0 <= i < len(shopping)]
        items = kroger_cart.cart_items(chosen, this_week()["sales"])
        if not items:
            return self.go_to("/list")
        failed = kroger_cart.add_to_cart(token, items)
        print(f"Added {len(items) - len(failed)} of {len(items)} items to a Kroger cart.")
        v["cart_added"] = {"at": now(), "count": len(items) - len(failed),
                           "failed": [i["name"] for i in failed]}
        save_visitor(v)
        self.go_to("/list")

    def cart(self, form: dict) -> None:
        picks = sorted({int(x) for x in form.get("add", []) if x.isdigit()})
        if not picks:
            return self.go_to("/list")
        token = self.kroger_token()
        if not token:
            return self.kroger_sign_in(picks)
        try:
            self.add_list_to_cart(token, picks)
        except kroger_cart.NeedsSignIn:  # Kroger no longer accepts it - sign in again
            self.visitor.update(kroger_access=None, kroger_refresh=None, kroger_expires=None)
            self.kroger_sign_in(picks)

    def kroger_callback(self, params: dict) -> None:
        v = self.visitor
        pending = v.get("kroger_state") or {}
        state = (params.get("state") or [""])[0]
        if not pending or not hmac.compare_digest(state.encode(), pending["state"].encode()):
            return self.go_to("/list?cart=expired" if v["result"] else "/")
        v["kroger_state"] = None
        if params.get("error") or not params.get("code"):
            save_visitor(v)
            return self.go_to("/list?cart=declined")
        tok = kroger_cart.exchange_code(params["code"][0], pending["redirect"])
        v.update(kroger_access=tok["access"], kroger_refresh=tok["refresh"],
                 kroger_expires=tok["expires"])
        save_visitor(v)
        if v["result"]:
            self.add_list_to_cart(tok["access"], pending.get("picks") or [])
        else:
            self.go_to("/")

    def feedback(self, form: dict) -> None:
        message = (form.get("message") or [""])[0].strip()[:2000]
        page_name = (form.get("page") or ["options"])[0]
        if message:
            con = connect()
            with con:
                con.execute("INSERT INTO feedback (sid, name, page, message, created_at)"
                            " VALUES (?,?,?,?,?)",
                            (self.visitor["sid"][:8], (form.get("name") or [""])[0].strip()[:60],
                             page_name[:20], message, now()))
            con.close()
            print(f"Feedback received on the {page_name[:20]} page.")
        self.go_to(("/list" if page_name == "list" else "/") + "?thanks=1")

    def log_message(self, *args):  # keep the terminal quiet
        pass


def main() -> None:
    parser = argparse.ArgumentParser(description="Pick this week's dinners in your browser.")
    parser.add_argument("--options", type=int, default=8, help="How many dinners to offer")
    parser.add_argument("--port", type=int, default=None)
    parser.add_argument("--no-browser", action="store_true", help="Don't open the browser")
    args = parser.parse_args()

    load_env(HERE / ".env")
    # Railway sets these for every app it runs
    hosted = bool(os.environ.get("RAILWAY_ENVIRONMENT") or os.environ.get("RAILWAY_PROJECT_ID"))
    host = os.environ.get("HOST") or ("0.0.0.0" if hosted else "127.0.0.1")
    port = args.port or int(os.environ.get("PORT") or PORT)
    week["count"] = args.options
    auto = os.environ.get("PLANNER_AUTO_UPDATE", "1" if hosted else "") == "1"
    print(f"Database: {DB_PATH}")
    if hosted and not os.environ.get("RAILWAY_VOLUME_MOUNT_PATH")             and not os.environ.get("MEAL_PLANNER_DB"):
        print("  ! No volume attached - everyone's lists will be lost on each restart."
              " Add a volume to this service (mount path /data).")
    setup_db()
    w = this_week()
    if auto:
        # Hosted: open the page right away; sales and options arrive in the background
        threading.Thread(target=auto_update, daemon=True).start()
    elif not w["version"]:
        sys.exit("No sales yet - run  python fetch_sales.py  first.")
    elif w["fresh"]:
        print(f"Using the {len(w['options'])} dinner options already found for this week's sales.")
        fill_missing_savings()
    else:
        search_options()
    if not passcodes():
        print("No passcode set - fine on your own computer, but set PLANNER_PASSCODE and"
              " PLANNER_ADMIN_PASSCODE before sharing a link.")

    try:
        server = ThreadingHTTPServer((host, port), Handler)
    except OSError:
        sys.exit(f"Port {port} is busy - is the planner already open in another window?"
                 f" Or try:  python planner_app.py --port {port + 1}")
    url = f"http://localhost:{port}/"
    print(f"Open {url} in your browser. Ctrl+C here to stop.")
    if not args.no_browser and host in ("127.0.0.1", "localhost"):
        threading.Timer(0.5, webbrowser.open, args=(url,)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")


if __name__ == "__main__":
    main()
