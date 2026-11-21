"""
Add a shopping list's items to a visitor's own kroger.com cart (Kroger Cart API).

Sale items already are Kroger products. For everything else, match_products() searches
Kroger for each item (using the search term Claude wrote with the list), drops what the
delivery hub can't bring, and has Claude pick the plain, sensibly sized product - or
none, when nothing fits. The visitor sees each pick on the list before adding it.

Each visitor signs in on Kroger's own page once and approves "add to your cart"; Kroger
sends them back to /kroger/callback with a code we trade for tokens. We never see their
password, and the cart permission can only add items - it can't read or empty a cart.

Kroger developer portal setup (one time): the app needs the Cart API (public), and its
redirect URI list must include this app's  .../kroger/callback  address exactly, e.g.
  https://web-production-dca4d827.up.railway.app/kroger/callback
  http://localhost:8765/kroger/callback
Then set KROGER_REDIRECT_URI to that same address; the cart button stays hidden until then.
"""

import base64
import json
import math
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor

from fetch_sales import (KROGER_TOKEN_URL, call_claude, deliverable_ids, kroger_search,
                         kroger_token, parse_json_array, require_env)

AUTHORIZE_URL = "https://api.kroger.com/v1/connect/oauth2/authorize"
CART_URL = "https://api.kroger.com/v1/cart/add"
SCOPE = "cart.basic:write"
MODALITY = "DELIVERY"


class NeedsSignIn(Exception):
    """Kroger refused the visitor's token - they need to sign in again."""


def enabled() -> bool:
    """The cart button shows once KROGER_REDIRECT_URI is set (after registering it)."""
    return bool(os.environ.get("KROGER_REDIRECT_URI"))


def redirect_uri() -> str:
    return os.environ["KROGER_REDIRECT_URI"]


def authorize_url(redirect: str, state: str) -> str:
    return AUTHORIZE_URL + "?" + urllib.parse.urlencode({
        "scope": SCOPE, "response_type": "code", "client_id": require_env("KROGER_CLIENT_ID"),
        "redirect_uri": redirect, "state": state})


def _token_request(fields: dict) -> dict:
    creds = base64.b64encode(f"{require_env('KROGER_CLIENT_ID')}:"
                             f"{require_env('KROGER_CLIENT_SECRET')}".encode()).decode()
    req = urllib.request.Request(
        KROGER_TOKEN_URL, data=urllib.parse.urlencode(fields).encode(), method="POST",
        headers={"Authorization": f"Basic {creds}",
                 "Content-Type": "application/x-www-form-urlencoded"})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            tok = json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        detail = e.read().decode(errors="replace")[:300]
        if e.code in (400, 401):
            raise NeedsSignIn(detail) from None
        raise RuntimeError(f"Kroger sign-in -> HTTP {e.code}: {detail}") from None
    return {"access": tok["access_token"], "refresh": tok.get("refresh_token"),
            # renew a minute early so a token never runs out mid-request
            "expires": time.time() + int(tok.get("expires_in") or 1800) - 60}


def exchange_code(code: str, redirect: str) -> dict:
    return _token_request({"grant_type": "authorization_code", "code": code,
                           "redirect_uri": redirect})


def refresh(refresh_token: str) -> dict:
    tok = _token_request({"grant_type": "refresh_token", "refresh_token": refresh_token})
    tok["refresh"] = tok["refresh"] or refresh_token
    return tok


MATCH_PROMPT = """For each grocery-list item below, pick the Kroger product to buy from \
that item's candidates (kroger.com search results).

Rules:
- The product must BE that ingredient in its plain form: fresh broccoli for "broccoli \
head", not soup or a frozen meal; a jar of dried oregano, not a seasoning blend; plain \
olive oil, not a spray or infused oil.
- Prefer the store brand (Kroger) or the cheapest plain option. Skip organic, premium \
and specialty versions unless the item asks for them or nothing else fits.
- Size: enough for the amount needed, without buying more than about twice that. For \
spices, oils and condiments a standard small package is fine.
- "quantity": how many of that product to buy (a whole number, usually 1).
- "pick": null if no candidate really is that item.

ITEMS:
{items}

Reply with ONLY a JSON array of objects {{"item": "I1", "pick": "c2" or null, \
"quantity": 1}}, one per item, no other text."""

CANDIDATES = 8   # per item, after dropping what can't be delivered


def _price(product: dict):
    """(item, price now) for a product's first priced item, or (None, None)."""
    for it in product.get("items") or []:
        price = it.get("price") or {}
        regular, promo = price.get("regular") or 0, price.get("promo") or 0
        if regular:
            return it, (promo if 0 < promo < regular else regular)
    return None, None


def match_products(shopping: list) -> None:
    """Give each non-sale item a "match": {upc, product, size, price, quantity}, or None
    when no Kroger product fits. Changes the list in place."""
    todo = [s for s in shopping if not s.get("sale")]
    if not todo:
        return
    token = kroger_token(require_env("KROGER_CLIENT_ID"), require_env("KROGER_CLIENT_SECRET"))
    location = require_env("KROGER_LOCATION_ID")

    def search(s):
        try:
            return kroger_search(token, s.get("search") or s["name"], location, 15)
        except RuntimeError as e:
            print(f"  ! Kroger search failed for {s['name']}: {e}")
            return []
    with ThreadPoolExecutor(max_workers=6) as pool:
        found = list(pool.map(search, todo))

    delivery = os.environ.get("KROGER_DELIVERY_LOCATION_ID")
    ok = None
    if delivery:
        ids = list(dict.fromkeys(p["productId"] for ps in found for p in ps))
        ok = deliverable_ids(token, ids, delivery)
    lines, options = [], []
    for n, (s, products) in enumerate(zip(todo, found), 1):
        cands = []
        for p in products:
            item, price = _price(p)
            if item and (ok is None or p["productId"] in ok):
                cands.append({"upc": p["productId"], "product": p.get("description", ""),
                              "size": item.get("size", ""), "price": price,
                              "sold_by": item.get("soldBy", "")})
        cands = cands[:CANDIDATES]
        options.append(cands)
        lines.append(f"I{n}: {s['name']} - need: {s['quantity'] or 'some'}")
        lines += [f"  c{i}: {c['product']} | {c['size']} | ${c['price']:.2f}"
                  f"{' per lb' if c['sold_by'] == 'WEIGHT' else ''}"
                  for i, c in enumerate(cands, 1)] or ["  (no candidates)"]

    rows = parse_json_array(call_claude(MATCH_PROMPT.format(items="\n".join(lines)))) or []
    picks = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        try:
            n = int(str(row.get("item", "")).lstrip("Ii"))
            c = int(str(row.get("pick") or "").lstrip("Cc"))
            qty = max(1, min(12, int(row.get("quantity") or 1)))
        except ValueError:
            continue
        if 1 <= n <= len(todo) and 1 <= c <= len(options[n - 1]):
            picks[n] = dict(options[n - 1][c - 1], quantity=qty)
    for n, s in enumerate(todo, 1):
        s["match"] = picks.get(n)
    print(f"  Matched {len(picks)} of {len(todo)} other items to Kroger products.")


def cart_items(shopping: list, sales: list) -> list:
    """[{upc, quantity, name}] for the chosen shopping-list lines: sale items, and other
    items that were matched to a Kroger product."""
    by_name = {s["description"]: s["product_id"] for s in sales}
    out = []
    for s in shopping:
        sale = s.get("sale")
        if not sale:
            if s.get("match"):
                out.append({"upc": s["match"]["upc"], "quantity": s["match"]["quantity"],
                            "name": s["match"]["product"]})
            continue
        # Lists built before the cart feature don't carry the product id - look it up
        upc = sale.get("upc") or by_name.get(sale["product"])
        if not upc:
            print(f"  ! No Kroger product id for {sale['product']} - skipped")
            continue
        # Packages: how many to buy. Per-lb items: Kroger counts them by the item, so
        # round the pounds up (1.5 lb of chicken -> 2); the visitor can adjust in the cart.
        out.append({"upc": upc, "quantity": max(1, math.ceil(sale.get("units") or 1)),
                    "name": sale["product"]})
    return out


def _put(access_token: str, items: list, modality=MODALITY) -> None:
    body = json.dumps({"items": [dict({"upc": i["upc"], "quantity": i["quantity"]},
                                      **({"modality": modality} if modality else {}))
                                 for i in items]}).encode()
    req = urllib.request.Request(CART_URL, data=body, method="PUT", headers={
        "Authorization": f"Bearer {access_token}", "Content-Type": "application/json",
        "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=30):
            pass
    except urllib.error.HTTPError as e:
        detail = e.read().decode(errors="replace")[:300]
        if e.code == 401:
            raise NeedsSignIn(detail) from None
        raise RuntimeError(f"Kroger cart -> HTTP {e.code}: {detail}") from None


def add_to_cart(access_token: str, items: list) -> list:
    """Add the items; returns the ones Kroger wouldn't take. One bad item makes Kroger
    refuse the whole batch, so after a failure each item is tried on its own."""
    try:
        _put(access_token, items)
        return []
    except RuntimeError as e:
        print(f"  ! Cart batch of {len(items)} failed: {e}")
    failed = []
    for i in items:
        what = f"{i['name'][:50]} (upc {i['upc']}, qty {i['quantity']})"
        try:
            _put(access_token, [i])
            print(f"    ok: {what}")
            continue
        except RuntimeError as e:
            print(f"    failed: {what}: {e}")
        try:  # maybe the delivery setting is the problem: let Kroger use the cart's own
            _put(access_token, [i], modality=None)
            print(f"    ok without modality: {what}")
        except RuntimeError as e:
            print(f"    failed without modality too: {e}")
            failed.append(i)
    if len(failed) == len(items):
        raise RuntimeError("Kroger wouldn't add any of these items to your cart right now.")
    return failed
