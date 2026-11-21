# Meal Planner - project notes for Claude

Side project: weekly dinner plans built from what's on sale at the user's Kroger
(prices from the Auburn store 01100260 - Kroger prices the Atlanta region the same,
verified 204/204 identical vs the Atlanta Shed; the user actually orders Kroger delivery
to 35209, served by the Birmingham Spoke 540FC242, which reports availability but no prices), with a combined shopping list. Original design
notes live in the Google Doc "On sale recipes app".

## Files
- `fetch_sales.py` - Stages 1-3. Sweeps the Kroger Products API across ~20 ingredient
  terms, keeps items where promo < regular, normalizes each product with Claude
  (specific name / base name / role: main, side, staple), saves to `meal_planner.db`.
  If KROGER_DELIVERY_LOCATION_ID is set, sale items the hub can't deliver (butcher/seafood
  counter items) are dropped. Keyword exclusions (EXCLUDE_WORDS) also run after Claude as a safety net.
- `make_plan.py` - Stages 4-6. Default `--source web`: Claude (web_search server tool)
  picks N dinners with different on-sale mains and returns 4 recipe URLs each; we fetch
  each page with an honest User-Agent and read its schema.org Recipe JSON-LD (image,
  time, servings, ingredients). Sites that 403 are stored in the `blocked_sites` table
  and passed to Claude next time; unfilled mains get one more search round, then
  Spoonacular fills any gap. `--source spoonacular` is the old path (complexSearch +
  informationBulk; its recipes are almost all Foodista). Then Claude turns ingredients
  into a store-quantity shopping list matched to sale products. Writes `meal_plan.md`
  with recipe photos.
- `planner_app.py` - shared web page (stdlib ThreadingHTTPServer). Weekly dinner options
  (~8, `find_dinners(per_main=2)`) live in `dinner_options`, shared by everyone; last
  week's keep showing until new ones exist. Visitors get a random cookie id -> `visitors`
  table (role guest/admin, picks, servings, last list, daily build count). Passcodes:
  PLANNER_PASSCODE (guest) / PLANNER_ADMIN_PASSCODE (admin: search + read `feedback`);
  none set = everyone admin (local use). "Sign out" (POST /logout, in the header) just clears
  the role; the next passcode keeps the visitor's lists/filters/Kroger sign-in (admin <-> family). PLANNER_AUTO_UPDATE=1 runs a background loop:
  after Wednesday 10:00 UTC, fetch_sales.main([]) then a new search.
- Per-visitor options: "Find new options" (POST /more) keeps the ticked dinners and
  searches only for the rest (`find_dinners(avoid=shown)`); the result is stored on the
  visitor (`options`, `options_week` = sales version) and resets with the next sales week.
  Limited by PLANNER_DAILY_SEARCHES (default 3, admin unlimited). The admin footer link
  "Refresh everyone's options" (POST /refresh) still replaces the shared set.
- Filters (options page, a <details> folded up by default; its header lists what's on): Save at least / Protein / Ready in / Avoid, applied in the page
  (FILTER_JS, same rules as make_plan.fits) and saved per visitor (`prefs`, POST /prefs).
  They steer "Find more like this": main_order(sales, prefs) keeps only those proteins and
  dinner savings, the prompt gets the time limit and foods to avoid, and fits() rejects
  pages that break them. No on-sale main fits -> /?note=none without spending a search.
- Cards are shown biggest `saves` first. main_order: mains ranked by dinner_savings (about 1.5 lb / 4 servings); mains under
  MIN_DINNER_SAVINGS ($1) are skipped, and the shared set drops dinners saving under $1.
- Each option carries `saves` (its own sale savings at 4 servings, one small Claude list
  per dinner, computed when options are found; `fill_missing_savings` backfills).
- `kroger_cart.py` - "Add to my Kroger cart" on the list page (POST /cart): each visitor
  signs in at Kroger once (OAuth code flow, scope cart.basic:write, state checked at
  /kroger/callback); tokens live on the visitor row and refresh themselves. Non-sale
  items: when a list is built, `match_products` searches Kroger with the "search" term
  Claude wrote for each line, drops what the delivery hub can't bring, and one Claude
  call picks a plain product (or null) -> `match` on the line. With the cart on, each
  row's one tick means "buy this" (pantry starts unticked, unticked rows fade; rows with
  no product have no tick); without it the ticks are a plain in-store checklist.
  Only ticked lines go in (form field `add` = position in the
  shopping list, carried through sign-in in kroger_state; upc = sale product_id,
  quantity = ceil(units), DELIVERY).
  The Cart API can only add, so `cart_added` shows "Added on ..." + an add-again confirm.
  Hidden until KROGER_REDIRECT_URI is set (it must be registered in Kroger's portal).
- `weekly_update.py` - same weekly refresh, run by hand or a scheduler.
- `Procfile` / `requirements.txt` - for hosting services; requirements is intentionally empty.
- `.env` - KROGER_CLIENT_ID / SECRET / LOCATION_ID / DELIVERY_LOCATION_ID, PLANNER_*, SPOONACULAR_API_KEY,
  ANTHROPIC_API_KEY, ANTHROPIC_MODEL, KROGER_REDIRECT_URI. Never print or commit these.

## Conventions
- Standard library only (no pip installs) - the user isn't an engineer; keep setup trivial.
- Windows machine. Run with `python fetch_sales.py` then `python make_plan.py`.
- Spoonacular free tier = 50 points/day (the API's 402 says so); a spoonacular run is
  roughly 10-15. Web runs use none unless a slot falls back.
- Don't try to get past sites that block automated reading (no browser-spoofing
  headers) - skip and remember them instead.

## Where we left off (Nov 13, 2026)
Both scripts run end-to-end on real data and produce a usable plan. Fixes from the
first real run:
1. Claude replies were truncated (Haiku 5.5 thinks by default and used up max_tokens),
   so whole batches silently fell back to keyword rules. `call_claude` now sends
   effort "low", max_tokens 16000, and warns if a reply hits the cap.
2. Burger patties, marinated/seasoned fish (cajun, blackened, pesto), combo packs and
   jarred roasted peppers were counted as plain mains/sides - and as the cheapest package
   they won sale matches. Excluded in the prompt and EXCLUDE_WORDS.
3. Shopping-list prompt: plain item names, broth/pesto are not "pantry", and labeled
   swaps for pasta shape / canned-tomato style so they get the sale price.

4. Recipes now come from the web (see Files) because Spoonacular's catalog is
   ~90% Foodista with a fake 45-min time on everything. Edamam was considered and
   rejected: no free plan, no caching allowed, attribution required.

5. Savings total (sale_units from Claude) on the list, and `planner_app.py` for choosing
   dinners. Repo is under git (.env, *.db, meal_plan.md ignored).
6. Unit prices: `package_size`/`unit_price` in make_plan.py read Kroger sizes ("14 onz",
   "1/2 gal", "4 sticks / 16 oz") into oz / fl oz / ct. Claude sees them in the sale list
   and picks the lowest unit price without buying more than ~2x what's needed.

Known rough edges: some dinners are a protein only (garlic shrimp, baked salmon) with
no side dish; dinners change every run since Claude re-searches.

## Backlog
- Favorite / hidden recipe sites, "simple" (few ingredients), strict diets (gluten-free)
- Side dishes for protein-only dinners (user deferred)
