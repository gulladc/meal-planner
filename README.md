# Dinner Planner

**Weekly dinners built around what's actually on sale at Kroger, with one combined shopping list and a one-tap add to your Kroger cart.**

A personal side project I built and run for my family and a few friends. The live app is passcode-protected, so this page walks through what it does and how it works.

<p align="center">
  <img src="docs/screenshots/1-pick-dinners.jpg" width="24%" alt="This week's dinners: filters and swapping options">
  <img src="docs/screenshots/2-dinner-options.jpg" width="24%" alt="Dinner option cards showing how much each one saves">
  <img src="docs/screenshots/3-shopping-list.jpg" width="24%" alt="Shopping list with total savings and Add to Kroger cart">
  <img src="docs/screenshots/4-list-details.jpg" width="24%" alt="Chosen dinners and on-sale items with sale and regular prices">
</p>

---

## The problem

Meal planning and saving money on groceries are usually separate chores. You pick recipes and then hope something is on sale, or you browse the weekly ad and then try to work out what to cook. I wanted to start from the sales: look at what's discounted this week, suggest real dinners built around those items, and hand back a shopping list that's ready to order.

## What it does

- **Suggests dinners built around this week's sales.** Each option is built around an on-sale main (chicken, salmon, shrimp and so on) and uses a real recipe from a food site, with its photo, cooking time and source.
- **Shows what each dinner saves.** Every card shows its sale savings for 4 servings, and the best deals appear first.
- **Filters to fit the household.** You can filter by minimum savings, protein, cooking time and foods to avoid. Filters are remembered for each person.
- **Swaps out dinners you don't want.** Tick the ones you like, and *Find new options* searches again for the rest.
- **Builds one combined shopping list.** The ingredients from every chosen dinner are merged into store quantities and matched to actual Kroger products. On-sale items come first, with sale price, regular price, unit price and end date.
- **Adds the list to your Kroger cart.** Untick anything already in the pantry and the rest goes into your Kroger cart for delivery. You check out on kroger.com.
- **Refreshes itself every week.** Kroger's weekly sales start on Wednesday, so the app pulls the new sales and finds new dinners on its own.

## How it works

```
Kroger Products API ──► 1. Sweep & normalize ──► SQLite ──► 2. Find dinners ──► 3. Build the list ──► Kroger Cart API
   (sale vs. regular)      (Claude)                          (Claude + web       (Claude)
                                                              search + recipe
                                                              pages)
```

**1. Find what's on sale.** `fetch_sales.py` searches the Kroger Products API across about 20 ingredient terms and keeps only items whose promo price is below the regular price. It also drops anything the local delivery hub can't bring. Claude then normalizes each product into three things: a specific name for the shopping list ("boneless skinless chicken thighs"), a base ingredient for recipe search ("chicken thighs"), and a role (main, side or staple). Pre-made items like rotisserie chicken, marinated fish and sauces are filtered out. Everything is saved to SQLite.

**2. Find real dinners.** `make_plan.py` ranks the on-sale mains by how much a typical dinner would save. Claude, using its web search tool, then finds actual recipe pages that use each main. The app reads each page's structured recipe data (schema.org JSON-LD) to get the photo, time, servings and ingredients. It skips recipes that break the household's filters or swap in a canned or pre-cooked version of the main. Sites that block automated reading are respected: the app skips them and remembers to avoid them next time. If a slot still can't be filled, Spoonacular is the backup source.

**3. Build the list.** Claude merges the ingredients from all chosen dinners into a store-quantity shopping list. It matches each line to a sale product, choosing the lowest unit price without buying more than about 2x what's needed. Items that aren't on sale are matched to plain Kroger products, so the whole list can go into the cart.

**4. Order it.** Each person signs in to Kroger once (OAuth). After that, the ticked lines go straight into their Kroger cart for delivery.

### The web app

`planner_app.py` is a small web app that runs on [Railway](https://railway.app):

- **Shared and personal.** Everyone sees the same weekly dinner options, but each person's picks, filters, shopping list and Kroger sign-in belong to them.
- **Access control.** There are separate passcodes for family and for the admin, daily limits on searches and list builds, and a feedback box on every page.
- **Weekly refresh.** A background job picks up the new sales every Wednesday and finds new dinners. No restart is needed.

## Design choices

- **Standard library only.** No packages to install: the web server, HTTP calls and SQLite all use Python's standard library. Setup stays trivial and there's almost nothing to break or keep updated.
- **The LLM handles the fuzzy parts.** Claude does what rules can't do well: naming products, choosing recipes and merging ingredient lists. Plain code handles prices, unit math, filters and the cart.
- **Cheap to run.** A shopping list costs about 1–2 cents of Claude usage. The weekly dinner search costs about 10–20 cents, once for everyone.
- **Real recipes over a recipe database.** I started with Spoonacular, but its catalog came almost entirely from one source and showed the same placeholder cooking time on every recipe. Finding real recipe pages on the web gave much better dinners.
- **Built around a real household.** It was built and tested on my family's actual weekly shopping, and friends who use it send feedback.

## Tech stack

Python (standard library) · SQLite · Claude API (Haiku, with web search) · Kroger Products, Locations and Cart APIs (OAuth 2.0) · Spoonacular (fallback) · Railway

Built with [Claude Code](https://www.anthropic.com/claude-code) as my engineering partner. I handled the product direction, specs and testing.

## Running it yourself

See [docs/SETUP.md](docs/SETUP.md) for setup, configuration and commands. You'll need your own Kroger developer app and API keys.
