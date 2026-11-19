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
from fetch_sales import DB_PATH, HERE, load_env, require_env
from make_plan import (find_dinners, load_sales, make_shopping_list, price_str,
                       save_plan, savings, write_markdown)

PORT = 8765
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
            con = connect()
            with con:
                con.execute("INSERT INTO dinner_options VALUES (?, ?, ?)",
                            (w["version"], json.dumps(options), now()))
            con.close()
        print(f"Found {len(options)} options.\n")
        this_week()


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
    return v


def save_visitor(v: dict) -> None:
    con = connect()
    with con:
        con.execute("INSERT OR REPLACE INTO visitors VALUES (?,?,?,?,?,?,?,?,?)",
                    (v["sid"], v["role"], json.dumps(sorted(v["picked"])), v["servings"],
                     json.dumps(v["result"]) if v["result"] else None,
                     v["builds_day"], v["builds"], v["created_at"], now()))
    con.close()


def new_visitor() -> dict:
    # With no passcodes set (just you, at home) everyone is the admin
    return {"sid": secrets.token_urlsafe(24), "role": None if passcodes() else "admin",
            "picked": set(), "servings": 4, "result": None, "builds_day": None,
            "builds": 0, "created_at": now()}


# ---------------------------------------------------------------- HTML

def esc(x) -> str:
    return html.escape(str(x), quote=True)


def link(url) -> str:
    """Only real web links go into href/src."""
    return esc(url) if str(url).startswith(("http://", "https://")) else ""


def source_line(rec: dict) -> str:
    url = rec.get("sourceUrl") or rec.get("spoonacularSourceUrl") or ""
    site = rec.get("sourceName") or urllib.parse.urlparse(url).netloc or "recipe"
    mins = rec.get("readyInMinutes")
    # Foodista reports 45 min for nearly everything, so don't show it
    time = f"{esc(mins)} min · " if mins and "foodista" not in url.lower() else ""
    return f'{time}<a href="{link(url)}" target="_blank" rel="noopener">{esc(site)}</a>'


def image_tag(rec: dict, cls: str) -> str:
    src = link(rec.get("image") or "")
    if not src:
        return f'<div class="{cls} noimg"></div>'
    return (f'<img class="{cls}" src="{src}" alt="" loading="lazy" '
            f'referrerpolicy="no-referrer">')


STYLE = """
:root {
  --bg: #f7f5f0; --card: #ffffff; --text: #23211c; --muted: #6d685d; --line: #e4e0d6;
  --accent: #2f7d4f; --accent-soft: #e3f1e8; --sale: #b4441f; --shadow: 0 1px 3px rgba(0,0,0,.08);
}
@media (prefers-color-scheme: dark) {
  :root {
    --bg: #1b1a17; --card: #26241f; --text: #ece8de; --muted: #a39e91; --line: #3a372f;
    --accent: #5cbf83; --accent-soft: #23382a; --sale: #ef8a62; --shadow: none;
  }
}
* { box-sizing: border-box; }
body { margin: 0; background: var(--bg); color: var(--text);
       font: 16px/1.45 system-ui, -apple-system, "Segoe UI", sans-serif; }
main { max-width: 1100px; margin: 0 auto; padding: 24px 16px 120px; }
h1 { font-size: 1.7rem; margin: 0 0 4px; }
h2 { font-size: 1.2rem; margin: 32px 0 12px; }
h3 { font-size: 1rem; margin: 22px 0 8px; color: var(--muted); text-transform: uppercase;
     letter-spacing: .04em; }
a { color: var(--accent); }
.sub { color: var(--muted); margin: 0 0 20px; }
.grid { display: grid; gap: 16px; grid-template-columns: repeat(auto-fill, minmax(240px, 1fr)); }
.card { position: relative; display: block; background: var(--card); border-radius: 12px;
        overflow: hidden; box-shadow: var(--shadow); border: 2px solid transparent;
        cursor: pointer; transition: border-color .15s; }
.card:has(input:checked) { border-color: var(--accent); }
.card input { position: absolute; top: 10px; left: 10px; width: 22px; height: 22px;
              accent-color: var(--accent); }
.photo { display: block; width: 100%; aspect-ratio: 4 / 3; object-fit: cover; background: var(--line); }
.card .body { padding: 10px 12px 12px; }
.card .title { font-weight: 600; }
.meta { color: var(--muted); font-size: .9rem; margin-top: 4px; }
.bar { position: fixed; left: 0; right: 0; bottom: 0; background: var(--card);
       border-top: 1px solid var(--line); padding: 12px 16px; }
.bar .inner { max-width: 1100px; margin: 0 auto; display: flex; gap: 12px; align-items: center;
              flex-wrap: wrap; }
.bar label { color: var(--muted); }
.bar input[type=number] { width: 4em; font: inherit; padding: 4px; }
.spacer { flex: 1; }
button, .btn { font: inherit; border-radius: 8px; padding: 9px 16px; border: 1px solid var(--line);
               background: var(--card); color: var(--text); cursor: pointer; text-decoration: none;
               display: inline-block; }
button.primary { background: var(--accent); border-color: var(--accent); color: #fff; font-weight: 600; }
button:disabled { opacity: .45; cursor: default; }
.save { background: var(--accent-soft); border-radius: 12px; padding: 14px 18px; margin: 16px 0; }
.save b { font-size: 1.3rem; }
.chosen { display: grid; gap: 10px; grid-template-columns: repeat(auto-fill, minmax(300px, 1fr)); }
.chosen .row { display: flex; gap: 12px; align-items: center; background: var(--card);
               border-radius: 10px; padding: 8px; box-shadow: var(--shadow); }
.thumb { width: 72px; height: 72px; border-radius: 8px; object-fit: cover; flex: none;
         background: var(--line); }
ul.list { list-style: none; padding: 0; margin: 0; background: var(--card); border-radius: 10px;
          box-shadow: var(--shadow); }
ul.list li { padding: 9px 12px; border-top: 1px solid var(--line); }
ul.list li:first-child { border-top: 0; }
ul.list label { display: flex; gap: 10px; align-items: baseline; cursor: pointer; }
ul.list input { accent-color: var(--accent); }
ul.list input:checked + span { text-decoration: line-through; color: var(--muted); }
.qty { color: var(--muted); }
.deal { color: var(--muted); font-size: .88rem; margin-left: 30px; }
.saved { color: var(--sale); font-weight: 600; white-space: nowrap; }
.actions { display: flex; gap: 10px; flex-wrap: wrap; margin-top: 16px; }
#busy { display: none; position: fixed; inset: 0; background: rgba(0,0,0,.45);
        align-items: center; justify-content: center; z-index: 10; }
#busy div { background: var(--card); padding: 20px 26px; border-radius: 12px; max-width: 340px;
            text-align: center; }
.empty, .panel { background: var(--card); padding: 20px; border-radius: 12px; box-shadow: var(--shadow); }
.panel { max-width: 420px; margin: 40px auto; }
.panel input[type=password], textarea, .fb input { width: 100%; font: inherit; padding: 8px;
  border: 1px solid var(--line); border-radius: 8px; background: var(--bg); color: var(--text); }
.error { color: var(--sale); }
.note { background: var(--accent-soft); border-radius: 8px; padding: 8px 12px; margin: 12px 0; }
details.fb { margin-top: 40px; max-width: 560px; }
details.fb summary { cursor: pointer; color: var(--muted); }
details.fb form { display: grid; gap: 8px; margin-top: 10px; }
table { border-collapse: collapse; width: 100%; background: var(--card); }
td, th { text-align: left; padding: 8px; border-top: 1px solid var(--line); vertical-align: top; }
@media print {
  .bar, .actions, #busy, .noprint, details.fb { display: none !important; }
  body { background: #fff; color: #000; }
  ul.list, .chosen .row { box-shadow: none; border: 1px solid #ccc; }
}
"""

BUSY_JS = """
document.querySelectorAll('form[data-busy]').forEach(f => f.addEventListener('submit', () => {
  document.querySelector('#busy p').textContent = f.dataset.busy;
  document.getElementById('busy').style.display = 'flex';
}));
"""


def page(title: str, body: str, script: str = "") -> bytes:
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{esc(title)}</title><style>{STYLE}</style></head>
<body><main>{body}</main>
<div id="busy"><div><b>Working on it…</b><p></p></div></div>
<script>{BUSY_JS}{script}</script></body></html>""".encode("utf-8")


def feedback_box(page_name: str, thanks: bool) -> str:
    if thanks:
        return '<p class="note noprint">Thanks for the feedback!</p>'
    return f"""<details class="fb noprint"><summary>Something look wrong? Send feedback</summary>
<form method="post" action="/feedback">
  <input type="hidden" name="page" value="{esc(page_name)}">
  <input name="name" maxlength="60" placeholder="Your name (optional)">
  <textarea name="message" rows="4" maxlength="2000" required
    placeholder="e.g. the chicken recipe was a side dish, the list said 3 onions but needed 1..."></textarea>
  <div><button type="submit">Send</button></div>
</form></details>"""


def login_page(error: str = "") -> bytes:
    err = f'<p class="error">{esc(error)}</p>' if error else ""
    return page("Dinner planner", f"""<div class="panel">
<h1>Dinner planner</h1>
<p class="sub">This week's dinners from what's on sale at Kroger.</p>{err}
<form method="post" action="/login" style="display:grid;gap:10px">
  <label>Passcode <input type="password" name="code" autofocus required></label>
  <button class="primary" type="submit">Come in</button>
</form></div>""")


def options_page(v: dict, thanks: bool) -> bytes:
    opts = this_week()["options"]
    if not opts:
        grid = ('<p class="empty">No dinner options yet this week - check back soon.</p>'
                if v["role"] != "admin" else
                '<p class="empty">No dinner options yet. Click <b>Find new options</b> '
                'to search for recipes.</p>')
    else:
        cards = []
        for rec in opts:
            checked = " checked" if str(rec["id"]) in v["picked"] else ""
            cards.append(f"""<label class="card">
  <input type="checkbox" name="pick" value="{esc(rec["id"])}" form="build"{checked}>
  {image_tag(rec, "photo")}
  <div class="body"><div class="title">{esc(rec.get("title") or "")}</div>
  <div class="meta">{source_line(rec)}</div></div></label>""")
        grid = f'<div class="grid">{"".join(cards)}</div>'
    buttons = []
    if v["result"]:
        buttons.append('<a class="btn" href="/list">See my last list</a>')
    if v["role"] == "admin":
        buttons.append('<form method="post" action="/refresh" data-busy="Searching recipe '
                       'sites for new options for everyone. This takes a minute or two.">'
                       '<button type="submit">Find new options</button></form>')
        buttons.append('<a class="btn" href="/feedback">Read feedback</a>')
    actions = f'<div class="actions noprint">{"".join(buttons)}</div>' if buttons else ""
    body = f"""<h1>This week's dinners</h1>
<p class="sub">Built from what's on sale at Kroger. Tick the ones you want.</p>
{grid}{actions}{feedback_box("options", thanks)}
<form id="build" method="post" action="/build" data-busy="Building your shopping list. This takes about 30 seconds.">
<div class="bar"><div class="inner">
  <span id="count"></span><span class="spacer"></span>
  <label>Servings each <input type="number" name="servings" min="1" max="12" value="{esc(v['servings'])}"></label>
  <button class="primary" id="go" type="submit">Build my list</button>
</div></div></form>"""
    script = """
const boxes = document.querySelectorAll('input[name=pick]');
function update() {
  const n = [...boxes].filter(b => b.checked).length;
  document.getElementById('count').textContent =
    n ? n + (n === 1 ? ' dinner' : ' dinners') + ' picked' : 'Pick at least one dinner';
  document.getElementById('go').disabled = !n;
}
boxes.forEach(b => b.addEventListener('change', update)); update();
"""
    return page("Pick dinners", body, script)


def list_page(v: dict, thanks: bool) -> bytes:
    plan, shopping, servings = v["result"]
    saved, cost = savings(shopping)
    rows = "".join(f"""<div class="row">{image_tag(rec, "thumb")}<div>
  <div class="title">{esc(rec.get("title") or "")}</div><div class="meta">{source_line(rec)}</div>
  </div></div>""" for rec in plan)

    def item(s, extra=""):
        return (f'<li><label><input type="checkbox"><span><b>{esc(s["name"])}</b> '
                f'<span class="qty">- {esc(s["quantity"])}</span>{extra}</span></label>')

    parts = []
    on_sale = [s for s in shopping if s["sale"]]
    if on_sale:
        lis = []
        for s in on_sale:
            sale = s["sale"]
            gain = (f' <span class="saved">save ${sale["saved"]:.2f}</span>'
                    if sale["saved"] >= 0.01 else "")
            ends = f', sale ends {esc(sale["expires"])}' if sale["expires"] else ""
            lis.append(item(s, gain) + f'<div class="deal">{esc(sale["product"])}: '
                       f'{esc(price_str(sale))}{ends}</div></li>')
        parts.append(f'<h3>On sale this week</h3><ul class="list">{"".join(lis)}</ul>')
    aisles = {}
    for s in shopping:
        if not s["sale"] and not s.get("pantry"):
            aisles.setdefault(s["aisle"], []).append(s)
    for aisle, items in aisles.items():
        lis = "".join(item(s) + "</li>" for s in items)
        parts.append(f'<h3>{esc(aisle)}</h3><ul class="list">{lis}</ul>')
    pantry = [s for s in shopping if s.get("pantry")]
    if pantry:
        lis = "".join(item(s) + "</li>" for s in pantry)
        parts.append(f'<h3>Check your pantry first</h3><ul class="list">{lis}</ul>')

    banner = (f'<div class="save"><b>You save about ${saved:.2f}</b><br>'
              f'${cost:.2f} at sale price instead of ${cost + saved:.2f}, '
              f'across {len(on_sale)} sale items.</div>' if saved else "")
    body = f"""<h1>Your shopping list</h1>
<p class="sub">{len(plan)} {"dinner" if len(plan) == 1 else "dinners"}, {esc(servings)} servings each · {len(shopping)} items</p>
{banner}
<div class="actions"><a class="btn" href="/">← Change dinners</a>
<button type="button" onclick="window.print()">Print</button></div>
<h2>Dinners</h2><div class="chosen">{rows}</div>
<h2>Shopping list</h2>{"".join(parts)}{feedback_box("list", thanks)}"""
    return page("Shopping list", body)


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
<div class="actions"><a class="btn" href="/">← Back</a></div><h2>{len(rows)} messages</h2>{table}""")


def error_page(message: str) -> bytes:
    return page("Something went wrong", f"""<h1>Something went wrong</h1>
<p class="empty">{esc(message)}</p><p><a class="btn" href="/">← Back</a></p>""")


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
        thanks = "thanks=1" in query
        if path == "/favicon.ico":
            self.send_response(404)
            return self.end_headers()
        v = self.identify()
        if not v["role"]:
            return self.send_page(login_page())
        if path == "/":
            self.send_page(options_page(v, thanks))
        elif path == "/list" and v["result"]:
            self.send_page(list_page(v, thanks))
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
        options = {str(rec["id"]): rec for rec in this_week()["options"]}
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
        save_plan(plan, shopping, v["sid"][:8])
        if v["role"] == "admin":
            write_markdown(plan, shopping, servings, HERE / "meal_plan.md")
        saved, _ = savings(shopping)
        print(f"Done: {len(shopping)} items, saves about ${saved:.2f}\n")
        v.update(picked=set(picked), servings=servings, result=[plan, shopping, servings],
                 builds=v["builds"] + 1)
        save_visitor(v)
        self.go_to("/list")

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
