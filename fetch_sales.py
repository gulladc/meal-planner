"""
Weekly sale-items pipeline (Stages 1-3 of the design doc).

  1. Sweep the Kroger Products API across a list of cookable ingredients
  2. Keep only items where promo price < regular price
  3. Normalize each product to a plain cooking ingredient
     (Claude if ANTHROPIC_API_KEY is set, otherwise simple keyword rules)
  4. Save to SQLite (meal_planner.db) in the sale_items table

Run:   python fetch_sales.py
Opts:  python fetch_sales.py --terms "chicken breast,salmon"   (sweep only these)
       python fetch_sales.py --no-llm                           (force keyword rules)

No third-party packages needed - standard library only.
"""

import argparse
import base64
import json
import os
import re
import sqlite3
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
# On a hosting service the database must live on its permanent disk: MEAL_PLANNER_DB,
# or the volume Railway attaches (it sets RAILWAY_VOLUME_MOUNT_PATH)
_volume = os.environ.get("RAILWAY_VOLUME_MOUNT_PATH")
DB_PATH = Path(os.environ.get("MEAL_PLANNER_DB")
               or (Path(_volume) / "meal_planner.db" if _volume else HERE / "meal_planner.db"))

KROGER_TOKEN_URL = "https://api.kroger.com/v1/connect/oauth2/token"
KROGER_PRODUCTS_URL = "https://api.kroger.com/v1/products"
ANTHROPIC_URL = "https://api.anthropic.com/v1/messages"

# The ~20 categories from the pipeline design
DEFAULT_TERMS = [
    "chicken breast", "ground beef", "pork chops", "salmon", "shrimp",
    "tilapia", "eggs", "butter", "milk", "cheddar cheese", "broccoli",
    "spinach", "bell pepper", "onion", "tomatoes", "pasta", "rice",
    "canned tomatoes", "olive oil", "bacon",
]

# Meal roles:
#   main   - raw meat / poultry / fish / seafood that anchors a dinner
#   side   - vegetables (fresh, frozen, canned), herbs, pasta, rice, grains
#   staple - dairy, eggs, butter, oils, bacon, condiments: lowers the bill,
#            but doesn't choose the recipe
ROLES = {"main", "side", "staple"}

# Keyword-fallback mapping: search term -> (base ingredient, role)
TERM_INFO = {
    "chicken breast": ("chicken breast", "main"), "ground beef": ("ground beef", "main"),
    "pork chops": ("pork chop", "main"), "salmon": ("salmon", "main"),
    "shrimp": ("shrimp", "main"), "tilapia": ("tilapia", "main"),
    "eggs": ("eggs", "staple"), "butter": ("butter", "staple"), "milk": ("milk", "staple"),
    "cheddar cheese": ("cheddar cheese", "staple"), "broccoli": ("broccoli", "side"),
    "spinach": ("spinach", "side"), "bell pepper": ("bell pepper", "side"),
    "onion": ("onion", "side"), "tomatoes": ("tomato", "side"), "pasta": ("pasta", "side"),
    "rice": ("rice", "side"), "canned tomatoes": ("canned tomatoes", "side"),
    "olive oil": ("olive oil", "staple"), "bacon": ("bacon", "staple"),
}

# Words that mean "not a raw cooking ingredient" for the keyword fallback
EXCLUDE_WORDS = [
    "deli", "lunchmeat", "lunch meat", "rotisserie", "cooked", "precooked",
    "pre-cooked", "fully cooked", "frozen meal", "entree", "nugget", "tender",
    "breaded", "fritter", "patty", "patties", "strips", "snack", "chips",
    "crackers", "soup", "dinner kit", "meal kit", "bowl", "sandwich",
    "pizza", "dog food", "cat food", "treats", "baby food", "sauce",
    "seasoning mix", "dip", "dressing", "flavored", "chocolate milk",
    "salad kit", "jerky", "bites", "cereal", "bar", "spray", "margarine",
    "spread", "battered", "scampi", "microwavable", "microwaveable",
    "ready-to-eat", "ready to eat", "rings", "smoked salmon", "oil sticks",
    "buttery", "butter blend", "i can't believe", "country crock", "blue bonnet",
    "imitation", "burgers", "marinated", "blackened", "seasoned", "cajun",
    "chili lime", "teriyaki", "lemon pepper", "combo pack", "sculptures",
]


# ---------------------------------------------------------------- config

def load_env(path: Path) -> None:
    """Minimal .env loader (KEY=value lines). Does not override real env vars."""
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def require_env(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        sys.exit(f"Missing {name}. Add it to the .env file next to this script.")
    return value


# ---------------------------------------------------------------- HTTP

def http_json(url, method="GET", headers=None, data=None, timeout=30):
    body = None
    if data is not None:
        body = data if isinstance(data, bytes) else json.dumps(data).encode()
    req = urllib.request.Request(url, data=body, method=method, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        detail = e.read().decode(errors="replace")[:500]
        # Spoonacular puts the API key in the URL - never print it
        safe_url = re.sub(r"(?i)(apikey=)[^&]+", r"\1***", url)
        raise RuntimeError(f"{method} {safe_url} -> HTTP {e.code}: {detail}") from None


# ---------------------------------------------------------------- Kroger

def kroger_token(client_id: str, client_secret: str) -> str:
    creds = base64.b64encode(f"{client_id}:{client_secret}".encode()).decode()
    resp = http_json(
        KROGER_TOKEN_URL,
        method="POST",
        headers={
            "Authorization": f"Basic {creds}",
            "Content-Type": "application/x-www-form-urlencoded",
        },
        data=urllib.parse.urlencode(
            {"grant_type": "client_credentials", "scope": "product.compact"}
        ).encode(),
    )
    return resp["access_token"]


def kroger_search(token: str, term: str, location_id: str, limit: int = 50) -> list:
    query = urllib.parse.urlencode({
        "filter.term": term,
        "filter.locationId": location_id,
        "filter.limit": limit,
    })
    resp = http_json(
        f"{KROGER_PRODUCTS_URL}?{query}",
        headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
    )
    return resp.get("data", [])


def extract_sale_items(products: list, term: str, location_id: str) -> list:
    """Stage 1 filter: keep only items with a promo price below regular."""
    out = []
    for p in products:
        for item in p.get("items", []):
            price = item.get("price") or {}
            regular = price.get("regular") or 0
            promo = price.get("promo") or 0
            if not (promo and regular and promo < regular):
                continue
            expires = (price.get("expirationDate") or {}).get("value")
            out.append({
                "product_id": p.get("productId"),
                "description": p.get("description", ""),
                "brand": p.get("brand", ""),
                "categories": ", ".join(p.get("categories", [])),
                "regular_price": regular,
                "promo_price": promo,
                "promo_expires": expires[:10] if expires else None,
                "size": item.get("size", ""),
                "sold_by": item.get("soldBy", ""),
                "search_term": term,
                "location_id": location_id,
            })
    return out


def deliverable_ids(token: str, product_ids: list, delivery_location: str) -> set:
    """Products the delivery location can bring to your door. Delivery hubs (e.g. the
    Birmingham Spoke) report availability but no prices, so prices come from a store in
    the same Kroger region (KROGER_LOCATION_ID) and this check removes what can't be
    delivered - mostly butcher/seafood counter items."""
    out = set()
    for i in range(0, len(product_ids), 50):
        query = urllib.parse.urlencode({"filter.productId": ",".join(product_ids[i:i + 50]),
                                        "filter.locationId": delivery_location})
        resp = http_json(f"{KROGER_PRODUCTS_URL}?{query}",
                         headers={"Authorization": f"Bearer {token}", "Accept": "application/json"})
        for p in resp.get("data", []):
            if any((it.get("fulfillment") or {}).get("delivery") for it in p.get("items", [])):
                out.add(p.get("productId"))
    return out


# ---------------------------------------------------------------- normalization

def is_excluded(description: str) -> bool:
    desc = description.lower()
    return any(re.search(rf"\b{re.escape(w)}\b", desc) for w in EXCLUDE_WORDS)


def call_claude(prompt: str, max_tokens: int = 16000, tools=None) -> str:
    """Send one prompt to Claude, return the reply text.
    max_tokens covers Claude's thinking as well as the answer, so keep it roomy;
    low effort keeps thinking short for these simple mapping jobs.
    tools: optional server tools (e.g. web search) that Anthropic runs for us."""
    messages = [{"role": "user", "content": prompt}]
    data = {
        "model": os.environ.get("ANTHROPIC_MODEL", "claude-haiku-5-5"),
        "max_tokens": max_tokens,
        "output_config": {"effort": "low"},
        "messages": messages,
    }
    if tools:
        data["tools"] = tools
    # Long web-search turns can pause; sending the partial reply back resumes them
    for _ in range(5):
        resp = http_json(
            ANTHROPIC_URL,
            method="POST",
            headers={
                "x-api-key": os.environ["ANTHROPIC_API_KEY"],
                "anthropic-version": "2023-06-01",
                "content-type": "application/json",
            },
            data=data,
            timeout=300,
        )
        if resp.get("stop_reason") != "pause_turn":
            break
        messages.append({"role": "assistant", "content": resp["content"]})
    if resp.get("stop_reason") == "max_tokens":
        print("  ! Claude's reply was cut off (hit max_tokens).")
    return "".join(b.get("text", "") for b in resp.get("content", [])
                   if b.get("type") == "text")


def parse_json_array(text: str):
    match = re.search(r"\[.*\]", text, re.S)
    if not match:
        return None
    try:
        data = json.loads(match.group(0))
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, list) else None


def normalize_with_rules(items: list) -> None:
    """Fallback: ingredient = the search term, unless the description looks
    like a prepared / non-cooking product."""
    for it in items:
        base, role = TERM_INFO.get(it["search_term"], (it["search_term"], "side"))
        if is_excluded(it["description"]):
            it["ingredient_name"] = it["base_ingredient"] = it["role"] = None
        else:
            it["ingredient_name"] = base
            it["base_ingredient"] = base
            it["role"] = role


NORMALIZE_PROMPT = """You map grocery store product names to cooking \
ingredients for a meal-planning app.

For each product return three fields:
- "ingredient": the specific ingredient as a shopping list would say it, \
lowercase (e.g. "penne pasta", "unsalted butter", "diced tomatoes", "salmon fillet").
- "base": the generic ingredient a recipe search would use, lowercase. Collapse \
varieties: every pasta shape -> "pasta"; every milk -> "milk"; salted/unsalted -> \
"butter"; any olive oil -> "olive oil"; diced/crushed/whole canned tomatoes -> \
"canned tomatoes"; tomato paste stays "tomato paste"; fresh tomatoes of any kind -> \
"tomato"; salmon fillet/portion -> "salmon"; large eggs -> "eggs". Keep cuts that \
cook differently apart ("chicken breast", "chicken thigh", "ground beef", "pork chop"). \
Jarred or roasted vegetables keep their own base ("roasted red peppers"), not the \
fresh vegetable's.
- "role": one of
    "main"   - raw meat, poultry, fish or seafood that a dinner is built around \
(not bacon)
    "side"   - vegetables (fresh, frozen or canned), fresh or frozen herbs, pasta, \
rice, grains
    "staple" - dairy, cheese, eggs, butter, oils, bacon, condiments, everything else

Set all three to null when the product is not a raw cooking ingredient: \
deli/lunch meat, rotisserie, smoked or pre-cooked meat and fish, pre-formed burger \
patties, marinated or pre-seasoned meat and fish (cajun, blackened, pesto...), \
mixed combo packs, frozen meals or entrees, breaded or battered items, cooking sprays, margarine and spreads, \
microwaveable/ready-to-eat products, snacks, sauces, soups, kits, pet food.

Reply with ONLY a JSON array of objects \
{{"i": <index>, "ingredient": ..., "base": ..., "role": ...}}, one per product, \
no other text.

Products:
{products}"""


def normalize_with_claude(items: list) -> None:
    batch_size = 60
    for start in range(0, len(items), batch_size):
        batch = items[start:start + batch_size]
        listing = "\n".join(
            f"{i}. {it['description']} (searched: {it['search_term']})"
            for i, it in enumerate(batch)
        )
        rows = parse_json_array(call_claude(NORMALIZE_PROMPT.format(products=listing)))
        try:
            mapping = {row["i"]: row for row in rows or []}
        except (KeyError, TypeError):
            mapping = {}
        if not mapping:
            print("  ! Couldn't parse Claude's reply for a batch; using keyword rules for it.")
            normalize_with_rules(batch)
            continue

        def clean(v):
            return v.strip().lower() if isinstance(v, str) and v.strip() else None

        for i, it in enumerate(batch):
            row = mapping.get(i) or {}
            ing, base, role = clean(row.get("ingredient")), clean(row.get("base")), clean(row.get("role"))
            # Safety net: the keyword exclusions also apply to Claude's answers
            if not ing or is_excluded(it["description"]):
                it["ingredient_name"] = it["base_ingredient"] = it["role"] = None
                continue
            it["ingredient_name"] = ing
            it["base_ingredient"] = base or ing
            it["role"] = role if role in ROLES else "staple"


# ---------------------------------------------------------------- storage

SCHEMA = """
CREATE TABLE IF NOT EXISTS sale_items (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    product_id       TEXT,
    description      TEXT,
    brand            TEXT,
    categories       TEXT,
    ingredient_name  TEXT,          -- specific name, e.g. "penne pasta". NULL = skip
    base_ingredient  TEXT,          -- generic name for recipe search, e.g. "pasta"
    role             TEXT,          -- main / side / staple
    regular_price    REAL,
    promo_price      REAL,
    promo_expires    TEXT,
    size             TEXT,
    sold_by          TEXT,          -- UNIT or WEIGHT
    search_term      TEXT,
    location_id      TEXT,
    fetched_at       TEXT
);
CREATE TABLE IF NOT EXISTS meal_plans (
    plan_id          INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id          TEXT,
    recipes          TEXT,          -- JSON
    shopping_list    TEXT,          -- JSON
    sale_items_used  TEXT,          -- JSON
    created_at       TEXT
);
"""


def save_items(items: list, location_id: str, db_path: Path = DB_PATH) -> None:
    fetched_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    con = sqlite3.connect(db_path)
    with con:
        con.executescript(SCHEMA)
        # Older databases: add columns introduced later
        cols = {row[1] for row in con.execute("PRAGMA table_info(sale_items)")}
        for col in ("base_ingredient", "role"):
            if col not in cols:
                con.execute(f"ALTER TABLE sale_items ADD COLUMN {col} TEXT")
        # sale_items is rebuilt each week for the store
        con.execute("DELETE FROM sale_items WHERE location_id = ?", (location_id,))
        con.executemany(
            """INSERT INTO sale_items (product_id, description, brand, categories,
                   ingredient_name, base_ingredient, role, regular_price, promo_price,
                   promo_expires, size, sold_by, search_term, location_id, fetched_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            [(it["product_id"], it["description"], it["brand"], it["categories"],
              it.get("ingredient_name"), it.get("base_ingredient"), it.get("role"),
              it["regular_price"], it["promo_price"],
              it["promo_expires"], it["size"], it["sold_by"], it["search_term"],
              it["location_id"], fetched_at) for it in items],
        )
    con.close()


# ---------------------------------------------------------------- main

def dedupe(items: list) -> list:
    """The same product can come back under several search terms."""
    seen, out = set(), []
    for it in items:
        key = (it["product_id"], it["size"])
        if key not in seen:
            seen.add(key)
            out.append(it)
    return out


def print_summary(items: list) -> None:
    usable = [it for it in items if it.get("ingredient_name")]
    print(f"\n{len(items)} items on sale, {len(usable)} usable as cooking ingredients.")
    labels = {"main": "MAINS (build dinners around these)", "side": "SIDES",
              "staple": "STAPLES (lower the bill)"}
    for role in ("main", "side", "staple"):
        by_base = {}
        for it in usable:
            if it["role"] == role:
                by_base.setdefault(it["base_ingredient"], []).append(it)
        if not by_base:
            continue
        print(f"\n  {labels[role]}")
        for base in sorted(by_base):
            group = by_base[base]
            pct = max((1 - x["promo_price"] / x["regular_price"]) for x in group) * 100
            kinds = sorted({x["ingredient_name"] for x in group} - {base})
            extra = f"  ({', '.join(kinds)[:50]})" if kinds else ""
            print(f"    {base:<18} {len(group):>2} item(s), up to {pct:>3.0f}% off{extra}")
    skipped = [it for it in items if not it.get("ingredient_name")]
    if skipped:
        print(f"\n  Skipped {len(skipped)} prepared/non-cooking items, e.g.:")
        for it in skipped[:5]:
            print(f"    - {it['description'][:70]}")


def main(argv=None) -> None:
    parser = argparse.ArgumentParser(description="Fetch this week's Kroger sale items.")
    parser.add_argument("--terms", help="Comma-separated search terms (default: built-in list)")
    parser.add_argument("--no-llm", action="store_true", help="Use keyword rules instead of Claude")
    args = parser.parse_args(argv)

    load_env(HERE / ".env")
    client_id = require_env("KROGER_CLIENT_ID")
    client_secret = require_env("KROGER_CLIENT_SECRET")
    location_id = require_env("KROGER_LOCATION_ID")
    terms = [t.strip() for t in args.terms.split(",")] if args.terms else DEFAULT_TERMS

    print("Getting Kroger access token...")
    token = kroger_token(client_id, client_secret)

    items = []
    for term in terms:
        products = kroger_search(token, term, location_id)
        found = extract_sale_items(products, term, location_id)
        print(f"  {term:<18} {len(products):>3} products, {len(found):>2} on sale")
        items.extend(found)
    items = dedupe(items)

    delivery = os.environ.get("KROGER_DELIVERY_LOCATION_ID")
    if delivery:
        ok = deliverable_ids(token, list(dict.fromkeys(i["product_id"] for i in items)), delivery)
        dropped = [i for i in items if i["product_id"] not in ok]
        items = [i for i in items if i["product_id"] in ok]
        print(f"\nDelivery check: {len(dropped)} sale items can't be delivered - dropped, e.g.:")
        for it in dropped[:5]:
            print(f"    - {it['description'][:70]}")

    api_key = os.environ.get("ANTHROPIC_API_KEY")
    if api_key and not args.no_llm:
        model = os.environ.get("ANTHROPIC_MODEL", "claude-haiku-5-5")
        print(f"\nNormalizing {len(items)} items with Claude ({model})...")
        normalize_with_claude(items)
    else:
        print("\nNormalizing with keyword rules (set ANTHROPIC_API_KEY in .env to use Claude)...")
        normalize_with_rules(items)

    save_items(items, location_id)
    print_summary(items)
    print(f"\nSaved to {DB_PATH.name}")


if __name__ == "__main__":
    main()
