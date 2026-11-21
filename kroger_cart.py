"""
Add a shopping list's sale items to a visitor's own kroger.com cart (Kroger Cart API).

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

from fetch_sales import KROGER_TOKEN_URL, require_env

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


def cart_items(shopping: list, sales: list) -> list:
    """[{upc, quantity, name}] for the sale items on a shopping list."""
    by_name = {s["description"]: s["product_id"] for s in sales}
    out = []
    for s in shopping:
        sale = s.get("sale")
        if not sale:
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
