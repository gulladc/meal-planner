"""
Meal plan generator (Stages 4-6 of the design doc).

  4. Read this week's sale items from meal_planner.db (run fetch_sales.py first)
  5. Pick N dinners with different on-sale MAINS (chicken, salmon, ...):
     - web (default): Claude picks the dinners and web-searches real recipe pages
       (Allrecipes, Serious Eats, ...); we read each page's recipe card for the
       photo, time, servings and ingredients
     - spoonacular: main-course recipes that include the main, scored by how many
       ingredients are on sale. Also fills any slot the web search couldn't.
  6. Build one combined shopping list in store quantities (Claude if
     ANTHROPIC_API_KEY is set, simple merge otherwise), marking what's on sale

Run:   python make_plan.py
Opts:  python make_plan.py --dinners 4 --servings 2
       python make_plan.py --source spoonacular

Writes meal_plan.md next to this script and saves the plan in the meal_plans table.
Spoonacular cost: roughly 10-15 points per spoonacular run (free tier = 50/day).
Web search cost: about 1 cent per search, ~5-10 searches per run.
"""

import argparse
import html
import json
import math
import os
import re
import sqlite3
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

from fetch_sales import (DB_PATH, HERE, call_claude, http_json, load_env,
                         parse_json_array, require_env)

SPOON = "https://api.spoonacular.com"

# Things nobody needs on a shopping list
SKIP_ON_LIST = {"salt", "pepper", "black pepper", "kosher salt", "sea salt", "water",
                "ice", "salt and pepper", "table salt", "ground pepper"}

# If the recipe ingredient has one of these words and the sale item doesn't,
# they're different products ("tomato" vs "tomato sauce", "butter" vs "peanut butter")
DIFFERENT_PRODUCT_WORDS = {"sauce", "paste", "soup", "juice", "powder", "broth", "stock",
                           "bouillon", "extract", "seasoning", "peanut", "almond", "coconut",
                           "vinegar", "wine", "flour", "noodles", "condensed", "evaporated",
                           "cream"}

PRECOOKED = re.compile(
    r"\b(pre-?cooked|cooked|leftover|rotisserie|canned|cans?|tinned|pouch|smoked|deli)\b")


# ---------------------------------------------------------------- matching helpers

def tokens(name: str) -> set:
    words = re.findall(r"[a-z]+", name.lower())
    out = set()
    for w in words:
        if w.endswith("ies"):
            w = w[:-3] + "y"
        elif w.endswith("oes"):
            w = w[:-2]
        elif w.endswith("s") and not w.endswith("ss"):
            w = w[:-1]
        out.add(w)
    return out


def same_ingredient(recipe_name: str, sale_name: str) -> bool:
    r, s = tokens(recipe_name), tokens(sale_name)
    if not r or not s or not s <= r:
        return False
    return not ((r - s) & DIFFERENT_PRODUCT_WORDS)


def find_sale_match(recipe_name: str, sales: list):
    """Cheapest sale item whose specific or base name matches the recipe ingredient,
    preferring a specific-name match ("penne pasta") over a base match ("pasta")."""
    specific = [s for s in sales if same_ingredient(recipe_name, s["ingredient_name"])]
    pool = specific or [s for s in sales if same_ingredient(recipe_name, s["base_ingredient"])]
    return min(pool, key=lambda s: s["promo_price"]) if pool else None


# ---------------------------------------------------------------- data

def load_sales(location_id: str) -> list:
    if not DB_PATH.exists():
        sys.exit("No meal_planner.db yet - run  python fetch_sales.py  first.")
    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    cols = {row[1] for row in con.execute("PRAGMA table_info(sale_items)")}
    if "role" not in cols:
        sys.exit("Database is from an older version - run  python fetch_sales.py  again.")
    rows = [dict(r) for r in con.execute(
        "SELECT * FROM sale_items WHERE location_id = ? AND ingredient_name IS NOT NULL",
        (location_id,))]
    con.close()
    if not rows:
        sys.exit("No usable sale items for this store - run  python fetch_sales.py  first.")
    return rows


def discount(item) -> float:
    return 1 - item["promo_price"] / item["regular_price"]


# Kroger sizes look like "16 oz", "12oz", "14 onz", "1/2 gal", "5 lbr", "750 ml",
# "4 sticks / 16 oz". Everything becomes oz (weight), fl oz (liquid) or ct (count).
SIZE_UNITS = {"lb": ("oz", 16), "lbs": ("oz", 16), "lbr": ("oz", 16), "pound": ("oz", 16),
              "pounds": ("oz", 16), "oz": ("oz", 1), "onz": ("oz", 1), "ounce": ("oz", 1),
              "ounces": ("oz", 1), "fl oz": ("fl oz", 1), "gal": ("fl oz", 128),
              "gallon": ("fl oz", 128), "ml": ("fl oz", 1 / 29.5735), "l": ("fl oz", 33.814),
              "liter": ("fl oz", 33.814), "ct": ("ct", 1), "count": ("ct", 1)}
SIZE_RE = re.compile(r"(\d+(?:\.\d+)?(?:/\d+)?)\s*(fl\.?\s*oz|lbs?|lbr|pounds?|onz|oz|ounces?"
                     r"|gal(?:lon)?|ml|l|liter|ct|count)\b", re.I)


def package_size(size: str):
    """(amount, unit) with unit oz / fl oz / ct, or None if the size can't be read."""
    found = {}
    for num, unit in SIZE_RE.findall(size or ""):
        unit = re.sub(r"fl\.?\s*oz", "fl oz", unit.lower())
        base, factor = SIZE_UNITS[unit]
        top, _, bottom = num.partition("/")
        amount = float(top) / float(bottom or 1) * factor
        if amount > 0:
            found.setdefault(base, amount)
    for base in ("oz", "fl oz", "ct"):  # "4 sticks / 16 oz" -> weight wins
        if base in found:
            return found[base], base
    return None


def unit_price(sale) -> str:
    """Shelf-tag style unit price: '$6.50/lb' for meat and fish, '$0.08/oz', '$0.12/fl oz',
    '$0.33 each'. Empty if the size can't be read."""
    price = sale["promo_price"]
    if sale["sold_by"] == "WEIGHT":
        return f"${price:.2f}/lb"
    size = package_size(sale["size"])
    if not size:
        return ""
    amount, unit = size
    if unit == "ct":
        return f"${price / amount:.2f} each" if amount > 1 else ""
    if unit == "oz" and sale.get("role") == "main":
        return f"${price / amount * 16:.2f}/lb"
    return f"${price / amount:.2f}/{unit}"


# ---------------------------------------------------------------- Spoonacular

def spoon_get(path: str, params: dict, api_key: str):
    params = dict(params, apiKey=api_key)
    return http_json(f"{SPOON}{path}?{urllib.parse.urlencode(params)}")


def candidate_recipes(main: str, sales: list, api_key: str) -> list:
    """Main-course recipes that must include `main`, scored by how many of their
    ingredients are on sale this week."""
    data = spoon_get("/recipes/complexSearch", {
        "includeIngredients": main,
        "type": "main course",
        "instructionsRequired": "true",
        "fillIngredients": "true",       # returns each recipe's ingredient list
        "ignorePantry": "true",
        "sort": "max-used-ingredients",
        "number": 20,
    }, api_key)
    results = data.get("results", []) if isinstance(data, dict) else []

    out = []
    for r in results:
        used = r.get("usedIngredients", [])
        missed = r.get("missedIngredients", [])
        main_hits = [u for u in used + missed if same_ingredient(u["name"], main)]
        if not main_hits:
            continue
        # Skip recipes that expect pre-cooked / canned versions of the main
        if any(PRECOOKED.search(u.get("original", "").lower().replace("uncooked", ""))
               for u in main_hits):
            continue
        everything = used + missed
        on_sale = [i for i in everything if find_sale_match(i["name"], sales)]
        not_on_sale = len(everything) - len(on_sale)
        score = 2 * len(on_sale) - 0.5 * not_on_sale + min(r.get("likes", 0), 100) / 100
        out.append({"id": r["id"], "title": r["title"], "main": main, "score": score,
                    "sale_count": len(on_sale), "other_count": not_on_sale})
    return sorted(out, key=lambda c: c["score"], reverse=True)


def recipe_details(ids: list, api_key: str) -> dict:
    data = spoon_get("/recipes/informationBulk",
                     {"ids": ",".join(map(str, ids)), "includeNutrition": "false"}, api_key)
    return {d["id"]: d for d in data}


# ---------------------------------------------------------------- web recipes

WEB_PROMPT = """You're planning weeknight family dinners from what's on sale at \
Kroger this week.

On-sale mains, best deals first: {mains}
On-sale sides and produce: {sides}
On-sale staples: {staples}

Pick {n} dinners, {pick_rule}. Each must be a complete, well-liked \
dinner a home cook would make on a weeknight - a real main course, not an appetizer, \
dip, soup starter or snack. Prefer recipes that also use the on-sale sides, and keep \
the week varied (different cuisines and cooking methods). The main must be bought raw \
(no recipes built on rotisserie, canned or leftover meat).{avoid}

For each dinner, use web search to find specific recipe pages on well-known recipe \
sites or food blogs (Allrecipes, Serious Eats, Budget Bytes, Simply Recipes, Food \
Network, Bon Appetit, Delish and the like). Avoid foodista.com, paywalled sites \
(NYT Cooking), Pinterest, YouTube, and roundup/list pages. These sites block our \
recipe reader, so skip them too: {blocked}. Give the best recipe URL plus 3 backups \
for the same kind of dish on other sites, in case one won't load. Only use URLs that \
appeared in your search results - never guess a URL.

Reply with ONLY a JSON array, no other text:
[{{"main": <exactly as written in the mains list>, "dish": <short name>, \
"urls": [<best>, <backup>, <backup>, <backup>]}}]"""

# Identify honestly; sites that refuse automated readers are skipped and remembered
PAGE_HEADERS = {
    "User-Agent": "meal-planner/1.0 (personal weekly dinner planner; reads recipe cards)",
    "Accept": "text/html,application/xhtml+xml",
}


def load_blocked_sites() -> set:
    con = sqlite3.connect(DB_PATH)
    with con:
        con.execute("CREATE TABLE IF NOT EXISTS blocked_sites"
                    " (domain TEXT PRIMARY KEY, seen_at TEXT)")
        out = {r[0] for r in con.execute("SELECT domain FROM blocked_sites")}
    con.close()
    return out


def remember_blocked_site(domain: str) -> None:
    con = sqlite3.connect(DB_PATH)
    with con:
        con.execute("INSERT OR REPLACE INTO blocked_sites VALUES (?, ?)",
                    (domain, datetime.now(timezone.utc).isoformat(timespec="seconds")))
    con.close()


def site_of(url: str) -> str:
    return urllib.parse.urlparse(url).netloc.lower().removeprefix("www.")


def fetch_page(url: str) -> str:
    req = urllib.request.Request(url, headers=PAGE_HEADERS)
    with urllib.request.urlopen(req, timeout=20) as resp:
        charset = resp.headers.get_content_charset() or "utf-8"
        return resp.read().decode(charset, errors="replace")


def find_recipe_json(node):
    """Recipe sites embed a schema.org Recipe card (the thing Google shows in search).
    It can be nested in lists or an @graph, so walk the whole structure."""
    if isinstance(node, list):
        for x in node:
            found = find_recipe_json(x)
            if found:
                return found
    elif isinstance(node, dict):
        kind = node.get("@type")
        if kind == "Recipe" or (isinstance(kind, list) and "Recipe" in kind):
            return node
        for x in node.values():
            if isinstance(x, (list, dict)):
                found = find_recipe_json(x)
                if found:
                    return found
    return None


def iso_minutes(text) -> int:
    """'PT1H30M' -> 90"""
    m = re.fullmatch(r"P(?:\d+D)?T?(?:(\d+)H)?(?:(\d+)M)?(?:\d+S)?", str(text or "").strip())
    return (int(m.group(1) or 0) * 60 + int(m.group(2) or 0)) if m else 0


def first_number(value) -> int:
    if isinstance(value, list):
        value = value[0] if value else ""
    m = re.search(r"\d+", str(value or ""))
    return int(m.group(0)) if m else 0


def image_url(value) -> str:
    if isinstance(value, list):
        value = value[0] if value else ""
    if isinstance(value, dict):
        value = value.get("url") or ""
    return value if isinstance(value, str) else ""


def clean_text(s) -> str:
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", str(s)))).strip()


def read_recipe_page(url: str):
    """(recipe, problem): recipe in the same shape as Spoonacular's details, or None
    and a short reason when the page can't be used."""
    try:
        page = fetch_page(url)
    except urllib.error.HTTPError as e:
        return None, f"site blocked us (HTTP {e.code})" if e.code in (401, 403, 429) \
            else f"HTTP {e.code}"
    except Exception as e:
        return None, f"couldn't load ({type(e).__name__})"
    for block in re.findall(
            r'<script[^>]*type=["\']application/ld\+json["\'][^>]*>(.*?)</script>',
            page, re.S | re.I):
        try:
            recipe = find_recipe_json(json.loads(block.strip(), strict=False))
        except json.JSONDecodeError:
            continue
        if not recipe:
            continue
        lines = [clean_text(x) for x in recipe.get("recipeIngredient") or [] if str(x).strip()]
        if not lines:
            return None, "recipe card has no ingredients"
        minutes = (iso_minutes(recipe.get("totalTime"))
                   or iso_minutes(recipe.get("prepTime")) + iso_minutes(recipe.get("cookTime")))
        # "Ground Beef Pasta Recipe" / "Chicken with Peppers (Easy & Juicy Recipe)"
        title = re.sub(r"\s*\([^)]*\)$", "", clean_text(recipe.get("name") or ""))
        title = re.sub(r"\s+recipe$", "", title, flags=re.I)
        return {
            "id": url,
            "title": title,
            "sourceUrl": url,
            "sourceName": site_of(url),
            "image": image_url(recipe.get("image")),
            "readyInMinutes": minutes or None,
            "servings": first_number(recipe.get("recipeYield")) or None,
            "extendedIngredients": [{"original": x, "name": x} for x in lines],
        }, None
    return None, "no recipe card on the page"


def uses_raw_main(recipe: dict, main: str) -> bool:
    lines = [i["original"] for i in recipe["extendedIngredients"]]
    hits = [x for x in lines if same_ingredient(x, main)]
    return bool(hits) and not any(
        PRECOOKED.search(x.lower().replace("uncooked", "")) for x in hits)


def pick_dinners_web(sales: list, n: int, per_main: int = 1, avoid=(), prefs=None) -> list:
    """Claude picks the dinners and finds recipe pages; we keep the first URL per
    dinner whose recipe card loads and really uses the raw main. Mains that end up
    with no usable page get one more search round. per_main: dinners allowed per main
    (2 when offering extra options to choose from). avoid: recipes already shown, so
    the new ones are different dishes. prefs: a visitor's filters (proteins, savings,
    time, foods to avoid)."""
    avoid_text = (" These dinners are already on offer, so pick clearly different dishes: "
                  + "; ".join(r["title"] for r in avoid) + "." if avoid else "")
    if prefs and prefs.get("max_time"):
        avoid_text += (f" Only dinners that are ready in about {prefs['max_time']} minutes "
                       f"or less, start to finish.")
    if prefs and prefs.get("avoid"):
        avoid_text += (f" This household doesn't eat: {prefs['avoid']} - no recipes that "
                       f"use any of those.")
    all_mains = main_order(sales, prefs)
    if not all_mains:
        return []
    # Few mains fit the filters: allow more dinners per main so there are enough
    per_main = max(per_main, min(4, math.ceil(n / len(all_mains))))
    def bases(role):
        return ", ".join(sorted({s["base_ingredient"] for s in sales if s["role"] == role}))

    def uses(main):
        return sum(1 for p in picks if p["main"] == main)
    blocked = load_blocked_sites()
    print(f"Mains on sale: {', '.join(all_mains)}")
    pick_rule = (
        "each built around a DIFFERENT main from the list (go in list order; skip a main "
        "only if you can't find a good recipe)" if per_main == 1 else
        f"using the mains from the list, at most {per_main} per main (use every main once "
        "before doubling up, best deals first); dinners on the same main must be clearly "
        "different dishes")

    picks = []
    for round_ in range(2):
        mains = [m for m in all_mains if uses(m) < per_main]
        wanted = n - len(picks)
        if wanted <= 0 or not mains:
            break
        prompt = WEB_PROMPT.format(mains=", ".join(mains), sides=bases("side") or "none",
                                   staples=bases("staple") or "none", n=wanted,
                                   pick_rule=pick_rule, avoid=avoid_text,
                                   blocked=", ".join(sorted(blocked)) or "none yet")
        print("Asking Claude to find recipes on the web..." if round_ == 0 else
              f"Searching again for {wanted} more dinner(s)...")
        tools = [{"type": "web_search_20250305", "name": "web_search",
                  "max_uses": 2 * wanted + 4}]
        try:
            reply = call_claude(prompt, tools=tools)
            rows = parse_json_array(reply) or []
            if not rows:
                print(f"  ! Couldn't read dinners from Claude's reply: {reply[-300:]!r}")
        except RuntimeError as e:
            print(f"  ! Web search failed ({e})")
            rows = []

        # Claude sometimes writes "Ground Beef" for "ground beef" - match either way
        by_name = {m.lower(): m for m in mains}
        for row in rows:
            main = by_name.get(str(row.get("main") or "").strip().lower()) \
                if isinstance(row, dict) else None
            if not main:
                print(f"  ! Skipped a dinner for an unknown main: {str(row)[:80]}")
                continue
            if len(picks) >= n or uses(main) >= per_main:
                continue
            for url in row.get("urls") or []:
                if (not isinstance(url, str) or "foodista.com" in url
                        or site_of(url) in blocked
                        or any(p["id"] == url for p in list(picks) + list(avoid))):
                    continue
                recipe, problem = read_recipe_page(url)
                if recipe and not uses_raw_main(recipe, main):
                    recipe, problem = None, f"doesn't use raw {main}"
                if recipe and fits(recipe, prefs):
                    recipe, problem = None, fits(recipe, prefs)
                if recipe:
                    recipe["title"] = recipe["title"] or row.get("dish") or main
                    lines = [i["original"] for i in recipe["extendedIngredients"]]
                    recipe.update(main=main, sale_count=sum(
                        1 for x in lines if find_sale_match(x, sales)))
                    picks.append(recipe)
                    print(f"  {main:<16} {recipe['title']}  ({recipe['sourceName']})")
                    break
                if problem.startswith("site blocked us"):
                    blocked.add(site_of(url))
                    remember_blocked_site(site_of(url))
                print(f"  {main:<16} skipped {url[:60]} ({problem})")
    return picks


# ---------------------------------------------------------------- shopping list

def fmt_amount(x: float) -> str:
    if x >= 10:
        return str(round(x))
    return f"{round(x, 2):g}"


SHOP_PROMPT = """You turn recipe ingredient lists into one grocery shopping list.

Target: every recipe scaled to {servings} servings.

RECIPES (ingredient lines as written; each recipe's own servings in brackets):
{recipes}

ON SALE THIS WEEK at the store (id: product - price PER LB or PER PACKAGE (size; unit price)):
{sales}

Build the list:
- Combine the same ingredient across recipes into ONE line, scaled to the target servings.
- Give "buy" as a quantity you'd pick up in a store: "3", "1 bunch", "2 lb", \
"1 (14.5 oz) can", "8 oz block" - not "0.38 cups + 24 oz".
- "item": the plain name you'd look for in the store ("tilapia fillets", "whole \
canned tomatoes") - no prep notes like "cut into chunks" or "minced", no sizes.
- Leave out salt, black pepper and water.
- Set "pantry": true ONLY for spices, dried herbs, oils, vinegars, sugar, flour, baking \
items and small-use condiments (soy sauce, Worcestershire, capers, breadcrumbs) - things \
most kitchens already have. Broth, stock, pesto, pasta sauce and anything a recipe is \
built on are NOT pantry.
- "sale": the id of a sale product ONLY if it really is that ingredient in the right \
form (canned vs fresh, raw vs cooked, butter vs margarine, salted vs unsalted); \
otherwise null. \
Exception - common swaps a home cook would happily make: any dried pasta shape for \
another, one canned-tomato style for another (diced/crushed/whole), and fresh pre-cut \
produce for the whole vegetable (broccoli florets for a head). When you use such a \
swap, name the sale product in "item" and add the original in brackets, e.g. \
"penne pasta (instead of farfalle)". Only add brackets for a real swap to a different \
kind of product - not for a color, brand or "penne" vs "penne rigate". Pick plain \
versions over flavored ones.
- When several sale products fit, compare their unit prices and pick \
the lowest unit price among packages that cover the amount needed without buying more \
than about twice that amount (an 8 lb bag is not a deal for a recipe that needs 1 lb). \
Frozen fish and shrimp are fine. Then give "buy" in that product's packages ("1 dozen" \
eggs, not "3").
- "sale_units": for a sale item, how much of that sale product you're buying as a \
plain number: pounds for PER LB items, number of packages for PER PACKAGE items (a \
2 lb bag priced per package is 1, not 2). null when "sale" is null.
- "aisle": a short store section such as Produce, Meat & Seafood, Dairy, Pasta & Rice, \
Canned Goods, Spices, Condiments, Frozen, Bakery.
- "recipes": the recipe numbers that use it.
- "search": for items NOT on sale, a short kroger.com search term (1-3 words) that finds \
the plain product, e.g. "fresh broccoli", "extra virgin olive oil", "green onions", \
"dried oregano". null for sale items.

Reply with ONLY a JSON array of objects \
{{"item": ..., "buy": ..., "aisle": ..., "pantry": true|false, "sale": <id or null>, \
"sale_units": <number or null>, "recipes": [..], "search": <text or null>}}, no other text."""


def sale_info(sale, units=1) -> dict:
    """units: packages bought, or pounds for items priced per lb."""
    try:
        units = float(units) if units else 1.0
    except (TypeError, ValueError):
        units = 1.0
    if units <= 0:
        units = 1.0
    return {"product": sale["description"], "upc": sale["product_id"],
            "price": sale["promo_price"],
            "was": sale["regular_price"], "sold_by": sale["sold_by"],
            "size": sale["size"], "unit_price": unit_price(sale),
            "expires": sale["promo_expires"], "units": units,
            "cost": round(sale["promo_price"] * units, 2),
            "saved": round((sale["regular_price"] - sale["promo_price"]) * units, 2)}


def savings(shopping: list) -> tuple:
    """(saved, cost at sale price) across the sale items on the list."""
    on_sale = [s["sale"] for s in shopping if s["sale"]]
    return (round(sum(x["saved"] for x in on_sale), 2),
            round(sum(x["cost"] for x in on_sale), 2))


def build_shopping_list_claude(recipes: list, sales: list, servings: int):
    """Returns the list, or None if Claude isn't configured or the reply can't be used."""
    if not os.environ.get("ANTHROPIC_API_KEY"):
        return None
    rec_text = []
    for n, rec in enumerate(recipes, 1):
        lines = [f"  - {i.get('original') or i.get('name')}"
                 for i in rec.get("extendedIngredients", [])]
        rec_text.append(f"{n}. {rec['title']} [{rec.get('servings') or '?'} servings]\n"
                        + "\n".join(lines))
    # Say plainly how each item is priced: a package price with a "/lb" unit price next
    # to it was read as priced by the pound, doubling the savings on a 2 lb bag
    def sale_line(i, s):
        if s["sold_by"] == "WEIGHT":
            return f"S{i}: {s['description']} - ${s['promo_price']:.2f} PER LB"
        per = unit_price(s)
        return (f"S{i}: {s['description']} - ${s['promo_price']:.2f} PER PACKAGE "
                f"({s['size']}{'; works out to ' + per if per else ''})")
    sale_text = "\n".join(sale_line(i, s) for i, s in enumerate(sales))
    prompt = SHOP_PROMPT.format(servings=servings, recipes="\n".join(rec_text), sales=sale_text)
    try:
        rows = parse_json_array(call_claude(prompt))
    except RuntimeError as e:
        print(f"  ! Claude shopping-list call failed ({e}); using simple merge instead.")
        return None
    if not rows:
        print("  ! Couldn't parse Claude's shopping list; using simple merge instead.")
        return None

    titles = [r["title"] for r in recipes]
    out = []
    for row in rows:
        if not isinstance(row, dict) or not row.get("item"):
            continue
        sale = None
        sid = row.get("sale")
        if isinstance(sid, str) and sid.upper().startswith("S"):
            sid = sid[1:]
        try:
            sale = sales[int(sid)] if sid is not None else None
        except (ValueError, IndexError, TypeError):
            sale = None
        out.append({
            "name": str(row["item"]).lower(),
            "quantity": str(row.get("buy") or ""),
            "aisle": str(row.get("aisle") or "Other"),
            "pantry": bool(row.get("pantry")) and sale is None,
            "recipes": [titles[n - 1] for n in row.get("recipes", [])
                        if isinstance(n, int) and 1 <= n <= len(titles)],
            "sale": sale_info(sale, row.get("sale_units")) if sale else None,
            "search": str(row.get("search") or "").strip()[:60] or None,
        })
    if not out:
        print("  ! Claude's shopping list came back empty; using simple merge instead.")
        return None
    return sorted(out, key=lambda x: (x["sale"] is None, x["pantry"], x["aisle"], x["name"]))


def build_shopping_list(recipes: list, sales: list, servings: int) -> list:
    """Fallback without Claude: merge by sale product or by ingredient words."""
    merged = {}
    for rec in recipes:
        factor = servings / (rec.get("servings") or servings)
        for ing in rec.get("extendedIngredients", []):
            name = (ing.get("nameClean") or ing.get("name") or "").lower()
            if not name or name in SKIP_ON_LIST:
                continue
            us = (ing.get("measures") or {}).get("us") or {}
            amount = (us.get("amount") or ing.get("amount") or 0) * factor
            unit = (us.get("unitShort") or ing.get("unit") or "").strip()
            sale = find_sale_match(name, sales)
            # Same sale product or same ingredient words -> one line
            key = ("sale", sale["product_id"]) if sale else frozenset(tokens(name))
            entry = merged.setdefault(key, {"name": name, "aisle": ing.get("aisle") or "Other",
                                            "amounts": {}, "recipes": [], "sale": sale})
            entry["amounts"][unit] = entry["amounts"].get(unit, 0) + amount
            if rec["title"] not in entry["recipes"]:
                entry["recipes"].append(rec["title"])

    out = []
    for entry in merged.values():
        # Whole items (no unit) round up: you can't buy 1.67 onions
        qty = " + ".join(
            (str(math.ceil(a - 0.01)) if not u else f"{fmt_amount(a)} {u}")
            for u, a in entry["amounts"].items() if a)
        sale = entry["sale"]
        out.append({
            "name": entry["name"], "quantity": qty, "aisle": entry["aisle"],
            "recipes": entry["recipes"], "pantry": False,
            "sale": sale_info(sale) if sale else None,
        })
    return sorted(out, key=lambda x: (x["sale"] is None, x["aisle"], x["name"]))


# ---------------------------------------------------------------- output

def price_str(sale) -> str:
    unit = "/lb" if sale["sold_by"] == "WEIGHT" else ""
    # Items sold by the pound already show their unit price
    per = f" · {sale['unit_price']}" if sale.get("unit_price") and not unit else ""
    return f"${sale['price']:.2f}{unit} (was ${sale['was']:.2f}){per}"


def write_markdown(plan: list, shopping: list, servings: int, path: Path) -> None:
    saved, cost = savings(shopping)
    lines = [f"# Meal plan - week of {datetime.now():%b %d, %Y}", "",
             f"{len(plan)} dinners, scaled to {servings} servings each.", ""]
    if saved:
        lines += [f"**You save about ${saved:.2f}** on this week's sale items "
                  f"(${cost:.2f} at sale price instead of ${cost + saved:.2f}).", ""]
    lines += ["## Dinners", ""]
    for i, rec in enumerate(plan, 1):
        url = rec.get("sourceUrl") or rec.get("spoonacularSourceUrl", "")
        source = rec.get("sourceName") or urllib.parse.urlparse(url).netloc or "recipe"
        mins = rec.get("readyInMinutes")
        # Foodista reports 45 min for nearly everything, so don't show it
        show_mins = mins and "foodista" not in url.lower()
        lines.append(f"### {i}. {rec['title']}")
        lines.append("")
        if rec.get("image"):
            lines += [f'<a href="{url}"><img src="{rec["image"]}" width="320"></a>', ""]
        lines.append(f"{f'{mins} min · ' if show_mins else ''}[{source}]({url})")
        lines.append("")
    on_sale = [s for s in shopping if s["sale"]]
    lines += ["", f"## Shopping list ({len(on_sale)} of {len(shopping)} items on sale)", "",
              "### On sale this week", ""]
    for s in on_sale:
        exp = f", sale ends {s['sale']['expires']}" if s["sale"]["expires"] else ""
        save = f" - save ${s['sale']['saved']:.2f}" if s["sale"]["saved"] >= 0.01 else ""
        lines.append(f"- [ ] **{s['name']}** - {s['quantity']}{save}  ")
        lines.append(f"  {s['sale']['product']}: {price_str(s['sale'])}{exp}")
    current = None
    for s in shopping:
        if s["sale"] or s.get("pantry"):
            continue
        if s["aisle"] != current:
            current = s["aisle"]
            lines += ["", f"### {current}", ""]
        lines.append(f"- [ ] {s['name']} - {s['quantity']}")
    pantry = [s for s in shopping if s.get("pantry")]
    if pantry:
        lines += ["", "### Check your pantry first", ""]
        lines += [f"- [ ] {s['name']} - {s['quantity']}" for s in pantry]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def save_plan(plan: list, shopping: list, user_id: str = "local") -> None:
    con = sqlite3.connect(DB_PATH)
    with con:
        con.execute(
            "INSERT INTO meal_plans (user_id, recipes, shopping_list, sale_items_used, created_at)"
            " VALUES (?,?,?,?,?)",
            (user_id,
             json.dumps([{k: r.get(k) for k in ("id", "title", "main", "servings",
                                                "readyInMinutes", "sourceUrl")} for r in plan]),
             json.dumps(shopping),
             json.dumps([s["sale"] for s in shopping if s["sale"]]),
             datetime.now(timezone.utc).isoformat(timespec="seconds")))
    con.close()


# ---------------------------------------------------------------- main

MIN_DINNER_SAVINGS = 1.00   # skip mains that save less than this on one dinner
DINNER_OZ = 24              # about 1.5 lb of protein feeds 4


def dinner_savings(sale) -> float:
    """Roughly what this sale saves on one 4-serving dinner: 1.5 lb of a per-lb item, or
    the packages needed for 1.5 lb (a bag over twice that isn't bought for one dinner)."""
    off = sale["regular_price"] - sale["promo_price"]
    if sale["sold_by"] == "WEIGHT":
        return off * DINNER_OZ / 16
    size = package_size(sale["size"])
    if not size or size[1] != "oz":
        return off
    if size[0] > 2 * DINNER_OZ:
        return 0.0
    return off * math.ceil(DINNER_OZ / size[0])


PROTEIN_GROUPS = (   # first match wins: "chicken sausage" is chicken
    ("Chicken", ("chicken",)),
    ("Turkey", ("turkey",)),
    ("Seafood", ("salmon", "tilapia", "shrimp", "cod", "fish", "tuna", "scallop", "crab",
                 "catfish", "swai", "mahi", "trout", "halibut", "pollock", "flounder",
                 "haddock", "lobster", "mussel", "clam")),
    ("Pork", ("pork", "bacon", "ham", "sausage", "chorizo", "bratwurst")),
    ("Beef", ("beef", "steak", "chuck", "sirloin", "brisket", "ribeye", "veal")),
)


def protein_group(main: str) -> str:
    words = set(re.findall(r"[a-z]+", main.lower()))
    for group, keys in PROTEIN_GROUPS:
        if words & set(keys):
            return group
    return "Other"


# "Avoid" words that stand for a whole family of ingredients
AVOID_GROUPS = {
    "dairy": ["milk", "cheese", "butter", "cream", "yogurt", "parmesan", "mozzarella",
              "cheddar", "ricotta", "feta", "buttermilk", "half-and-half"],
    "pork": ["pork", "bacon", "ham", "sausage", "prosciutto", "pancetta", "chorizo"],
    "nuts": ["almond", "peanut", "walnut", "pecan", "cashew", "pistachio", "hazelnut",
             "pine nut"],
    "shellfish": ["shrimp", "crab", "lobster", "scallop", "clam", "mussel", "oyster"],
    "seafood": ["fish", "salmon", "tilapia", "cod", "tuna", "shrimp", "crab", "lobster",
                "scallop", "clam", "mussel", "oyster", "anchovy", "anchovies"],
    "eggs": ["egg"],
    "spicy": ["jalapeno", "jalapeño", "chipotle", "cayenne", "habanero", "sriracha",
              "chili flakes", "red pepper flakes", "hot sauce"],
}


def avoid_words(text: str) -> list:
    """"mushrooms, dairy" -> every word to look for in a recipe's ingredients."""
    out = []
    for term in re.split(r"[,;\n]+", (text or "").lower()):
        term = term.strip()
        if not term:
            continue
        key = term.rstrip("s") if term.rstrip("s") in AVOID_GROUPS else term
        for w in AVOID_GROUPS.get(key, [term]):
            w = w[:-1] if w.endswith("s") and len(w) > 3 and w not in AVOID_GROUPS else w
            out.append(w)
    return list(dict.fromkeys(out))


def avoid_hit(lines: list, words: list):
    """The first avoided word found in these ingredient lines, or None."""
    text = " ".join(lines).lower()
    for w in words:
        if re.search(rf"\b{re.escape(w)}(e?s)?\b", text):
            return w
    return None


def fits(recipe: dict, prefs: dict) -> str:
    """Why a found recipe doesn't suit these preferences ("" = it does)."""
    if not prefs:
        return ""
    limit = prefs.get("max_time") or 0
    minutes = recipe.get("readyInMinutes") or 0
    if limit and minutes and minutes > limit * 1.25:
        return f"takes {minutes} min"
    lines = [i.get("original") or i.get("name") or "" for i in recipe.get("extendedIngredients", [])]
    hit = avoid_hit(lines + [recipe.get("title") or ""], avoid_words(prefs.get("avoid", "")))
    return f"has {hit}" if hit else ""


def main_order(sales: list, prefs=None) -> list:
    """On-sale mains worth building a dinner around, biggest dinner savings first.
    prefs: a visitor's filters - only their proteins, and at least their savings."""
    mains = {}
    for s in sales:
        if s["role"] == "main":
            mains.setdefault(s["base_ingredient"], []).append(s)
    if not mains:
        sys.exit("No main proteins on sale this week - nothing to build dinners around.")
    best = {m: max(dinner_savings(x) for x in items) for m, items in mains.items()}
    floor = max(MIN_DINNER_SAVINGS, float((prefs or {}).get("min_save") or 0))
    groups = set((prefs or {}).get("proteins") or [])
    keep = [m for m in best if best[m] >= floor and (not groups or protein_group(m) in groups)]
    if not keep and not prefs:  # a thin week: better small savings than no dinners
        keep = list(best)
    return sorted(keep, key=lambda m: best[m], reverse=True)


def pick_dinners(sales: list, n: int, api_key: str, skip=(), prefs=None) -> list:
    """Spoonacular picks. skip: mains that already have a dinner (prefer the others)."""
    order = main_order(sales, prefs)
    main_order_ = [m for m in order if m not in skip] or order

    side_bases = sorted({s["base_ingredient"] for s in sales if s["role"] == "side"})[:8]

    print(f"Mains on sale: {', '.join(main_order_)}")
    print(f"Sides on sale: {', '.join(side_bases) or 'none'}\n")

    candidates = {}
    for main in main_order_[:8]:
        found = candidate_recipes(main, sales, api_key)
        print(f"  {main:<16} {len(found)} usable recipe(s)")
        candidates[main] = found

    # One recipe per main first; if we run out of mains, take seconds
    picks, used_ids = [], set()
    for round_ in range(3):
        for main in main_order_:
            if len(picks) >= n:
                break
            if round_ == 0 and any(p["main"] == main for p in picks):
                continue
            for c in candidates.get(main, []):
                if c["id"] not in used_ids:
                    picks.append(c)
                    used_ids.add(c["id"])
                    break
        if len(picks) >= n:
            break
    return picks


def find_dinners(sales: list, n: int, source: str = "web", per_main: int = 1,
                 avoid=(), prefs=None) -> list:
    """Web recipes first (if Claude is set up), Spoonacular for any gap.
    avoid: recipes already shown - the new ones won't repeat them.
    prefs: a visitor's filters; the search sticks to them."""
    if prefs and not main_order(sales, prefs):
        print("No on-sale mains fit these filters.")
        return []
    plan = []
    if source == "web":
        if os.environ.get("ANTHROPIC_API_KEY"):
            plan = pick_dinners_web(sales, n, per_main, avoid, prefs)
        else:
            print("No ANTHROPIC_API_KEY - using Spoonacular for recipes.")

    if len(plan) < n:
        if plan:
            print(f"\nFilling {n - len(plan)} more dinner(s) from Spoonacular...")
        api_key = require_env("SPOONACULAR_API_KEY")
        try:
            picks = pick_dinners(sales, n - len(plan), api_key,
                                 skip={p["main"] for p in plan}, prefs=prefs)
            if picks:
                details = recipe_details([p["id"] for p in picks], api_key)
                plan += [dict(details.get(p["id"], {}), **p) for p in picks]
        except RuntimeError as e:
            # Usually the daily points limit; go ahead with the dinners we have
            print(f"  ! Spoonacular unavailable: {e}")
    shown = {str(r["id"]) for r in avoid}
    return [r for r in plan if str(r["id"]) not in shown and not fits(r, prefs)]


def make_shopping_list(plan: list, sales: list, servings: int) -> list:
    print("\nBuilding shopping list...")
    shopping = build_shopping_list_claude(plan, sales, servings)
    if shopping is None:
        shopping = build_shopping_list(plan, sales, servings)
    return shopping


def main() -> None:
    parser = argparse.ArgumentParser(description="Build a meal plan from this week's sales.")
    parser.add_argument("--dinners", type=int, default=5)
    parser.add_argument("--servings", type=int, default=4)
    parser.add_argument("--source", choices=["web", "spoonacular"], default="web",
                        help="Where recipes come from (web needs ANTHROPIC_API_KEY)")
    args = parser.parse_args()

    load_env(HERE / ".env")
    location_id = require_env("KROGER_LOCATION_ID")
    sales = load_sales(location_id)

    plan = find_dinners(sales, args.dinners, args.source)
    if not plan:
        sys.exit("Couldn't find usable recipes for this week's mains.")
    shopping = make_shopping_list(plan, sales, args.servings)

    out_path = HERE / "meal_plan.md"
    write_markdown(plan, shopping, args.servings, out_path)
    save_plan(plan, shopping)

    print(f"\nThis week's {len(plan)} dinners:")
    for i, rec in enumerate(plan, 1):
        print(f"  {i}. {rec['title']}  [{rec['main']}; {rec['sale_count']} ingredients on sale]")
    on_sale = sum(1 for s in shopping if s["sale"])
    saved, cost = savings(shopping)
    print(f"\nShopping list: {len(shopping)} items, {on_sale} on sale"
          f" - you save about ${saved:.2f}.")
    print(f"Full plan written to {out_path.name}")


if __name__ == "__main__":
    main()
