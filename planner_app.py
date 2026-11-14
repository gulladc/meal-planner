"""
Pick-your-dinners page: a small local web page on top of make_plan.py.

  1. Finds about 8 dinner options from this week's sales (up to 2 per on-sale main).
     The options are saved in meal_planner.db and reused until fetch_sales.py runs
     again, so reopening the page costs nothing. "Find new options" searches again.
  2. You tick the dinners you want and click "Build my list".
  3. It builds the shopping list and savings for just those dinners (also written to
     meal_plan.md and saved in the meal_plans table, like make_plan.py does).

Run:   python planner_app.py            (opens http://localhost:8765 in your browser)
Opts:  python planner_app.py --options 10
Stop:  Ctrl+C in the terminal window.
"""

import argparse
import html
import json
import sqlite3
import sys
import threading
import traceback
import urllib.parse
import webbrowser
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer

from fetch_sales import DB_PATH, HERE, load_env, require_env
from make_plan import (find_dinners, load_sales, make_shopping_list, price_str,
                       save_plan, savings, write_markdown)

PORT = 8765

# What the page shows; filled in at startup and by the buttons
state = {"sales": [], "options": [], "picked": set(), "servings": 4, "result": None,
         "count": 8}


# ---------------------------------------------------------------- options (cached)

def sales_version(sales: list) -> str:
    """When fetch_sales.py last ran - options are reused until it runs again."""
    return max((s.get("fetched_at") or "") for s in sales)


def load_saved_options(sales: list):
    con = sqlite3.connect(DB_PATH)
    with con:
        con.execute("CREATE TABLE IF NOT EXISTS dinner_options"
                    " (sales_fetched_at TEXT, recipes TEXT, created_at TEXT)")
        row = con.execute("SELECT recipes FROM dinner_options WHERE sales_fetched_at = ?"
                          " ORDER BY created_at DESC LIMIT 1",
                          (sales_version(sales),)).fetchone()
    con.close()
    return json.loads(row[0]) if row else None


def save_options(sales: list, options: list) -> None:
    con = sqlite3.connect(DB_PATH)
    with con:
        con.execute("INSERT INTO dinner_options VALUES (?, ?, ?)",
                    (sales_version(sales), json.dumps(options),
                     datetime.now(timezone.utc).isoformat(timespec="seconds")))
    con.close()


def search_options() -> None:
    print(f"\nLooking for {state['count']} dinner options...")
    options = find_dinners(state["sales"], state["count"], per_main=2)
    if options:
        save_options(state["sales"], options)
        state["options"], state["picked"] = options, set()
    print(f"Found {len(options)} options.\n")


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
               background: var(--card); color: var(--text); cursor: pointer; text-decoration: none; }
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
.actions { display: flex; gap: 10px; flex-wrap: wrap; margin-top: 8px; }
#busy { display: none; position: fixed; inset: 0; background: rgba(0,0,0,.45);
        align-items: center; justify-content: center; z-index: 10; }
#busy div { background: var(--card); padding: 20px 26px; border-radius: 12px; max-width: 340px;
            text-align: center; }
.empty { background: var(--card); padding: 20px; border-radius: 12px; }
@media print {
  .bar, .actions, #busy, .noprint { display: none !important; }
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


def options_page() -> bytes:
    opts = state["options"]
    if not opts:
        grid = ('<p class="empty">No dinner options yet. Click <b>Find new options</b> '
                'to search for recipes.</p>')
    else:
        cards = []
        for i, rec in enumerate(opts):
            checked = " checked" if i in state["picked"] else ""
            cards.append(f"""<label class="card">
  <input type="checkbox" name="pick" value="{i}" form="build"{checked}>
  {image_tag(rec, "photo")}
  <div class="body"><div class="title">{esc(rec.get("title") or "")}</div>
  <div class="meta">{source_line(rec)}</div></div></label>""")
        grid = f'<div class="grid">{"".join(cards)}</div>'
    last = ('<a class="btn" href="/list">See my last list</a>' if state["result"] else "")
    body = f"""<h1>This week's dinners</h1>
<p class="sub">Built from what's on sale at your Kroger. Tick the ones you want.</p>
{grid}
<form method="post" action="/refresh" data-busy="Searching recipe sites for new options. This takes a minute or two." class="actions noprint">
  <button type="submit">Find new options</button>{last}
</form>
<form id="build" method="post" action="/build" data-busy="Building your shopping list. This takes about a minute.">
<div class="bar"><div class="inner">
  <span id="count"></span><span class="spacer"></span>
  <label>Servings each <input type="number" name="servings" min="1" max="12" value="{state['servings']}"></label>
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


def list_page() -> bytes:
    plan, shopping, servings = state["result"]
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
<p class="sub">{len(plan)} {"dinner" if len(plan) == 1 else "dinners"}, {servings} servings each · {len(shopping)} items</p>
{banner}
<div class="actions"><a class="btn" href="/">← Change dinners</a>
<button type="button" onclick="window.print()">Print</button></div>
<h2>Dinners</h2><div class="chosen">{rows}</div>
<h2>Shopping list</h2>{"".join(parts)}"""
    return page("Shopping list", body)


def error_page(message: str) -> bytes:
    return page("Something went wrong", f"""<h1>Something went wrong</h1>
<p class="empty">{esc(message)}</p><p><a class="btn" href="/">← Back</a></p>""")


# ---------------------------------------------------------------- web server

class Handler(BaseHTTPRequestHandler):
    def send_page(self, content: bytes, code: int = 200) -> None:
        self.send_response(code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(content)))
        self.end_headers()
        self.wfile.write(content)

    def go_to(self, path: str) -> None:
        self.send_response(303)
        self.send_header("Location", path)
        self.end_headers()

    def do_GET(self):
        if self.path == "/":
            self.send_page(options_page())
        elif self.path == "/list" and state["result"]:
            self.send_page(list_page())
        elif self.path == "/list":
            self.go_to("/")
        else:
            self.send_page(error_page("Page not found."), 404)

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        form = urllib.parse.parse_qs(self.rfile.read(length).decode("utf-8"))
        try:
            if self.path == "/build":
                self.build(form)
            elif self.path == "/refresh":
                search_options()
                self.go_to("/")
            else:
                self.send_page(error_page("Page not found."), 404)
        except SystemExit as e:  # make_plan's "nothing to do" messages
            self.send_page(error_page(str(e)), 500)
        except Exception as e:
            traceback.print_exc()
            self.send_page(error_page(f"{type(e).__name__}: {e}"), 500)

    def build(self, form: dict) -> None:
        picked = sorted({int(x) for x in form.get("pick", []) if x.isdigit()
                         and int(x) < len(state["options"])})
        if not picked:
            return self.go_to("/")
        try:
            servings = max(1, min(12, int(form.get("servings", ["4"])[0])))
        except ValueError:
            servings = 4
        plan = [state["options"][i] for i in picked]
        print(f"Building a list for: {', '.join(r['title'] for r in plan)}")
        shopping = make_shopping_list(plan, state["sales"], servings)
        write_markdown(plan, shopping, servings, HERE / "meal_plan.md")
        save_plan(plan, shopping)
        saved, _ = savings(shopping)
        print(f"Done: {len(shopping)} items, you save about ${saved:.2f}"
              " (also written to meal_plan.md)\n")
        state.update(picked=set(picked), servings=servings, result=(plan, shopping, servings))
        self.go_to("/list")

    def log_message(self, *args):  # keep the terminal quiet
        pass


def main() -> None:
    parser = argparse.ArgumentParser(description="Pick this week's dinners in your browser.")
    parser.add_argument("--options", type=int, default=8, help="How many dinners to offer")
    parser.add_argument("--port", type=int, default=PORT)
    parser.add_argument("--no-browser", action="store_true", help="Don't open the browser")
    args = parser.parse_args()

    load_env(HERE / ".env")
    state["sales"] = load_sales(require_env("KROGER_LOCATION_ID"))
    state["count"] = args.options
    saved_options = load_saved_options(state["sales"])
    if saved_options:
        state["options"] = saved_options
        print(f"Using the {len(saved_options)} dinner options found earlier for this"
              " week's sales (click 'Find new options' on the page to search again).")
    else:
        search_options()

    try:
        server = HTTPServer(("127.0.0.1", args.port), Handler)
    except OSError:
        sys.exit(f"Port {args.port} is busy - is the planner already open in another window?"
                 f" Or try:  python planner_app.py --port {args.port + 1}")
    url = f"http://localhost:{args.port}/"
    print(f"Open {url} in your browser (it should open by itself). Ctrl+C here to stop.")
    if not args.no_browser:
        threading.Timer(0.5, webbrowser.open, args=(url,)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")


if __name__ == "__main__":
    main()
