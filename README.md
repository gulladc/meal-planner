# Meal Planner

Weekly meal plans built from what's on sale at your Kroger.

## Status

- [x] Validate Kroger API (promo vs. regular price)
- [x] Validate Spoonacular `findByIngredients`
- [x] Pipeline design (see Google Doc "On sale recipes app")
- [x] **Stages 1-3:** `fetch_sales.py` sweeps Kroger, keeps sale items, normalizes, saves to SQLite
- [x] Claude normalization: specific name (shopping list) + base name (recipe search) + role (main/side/staple)
- [x] **Stages 4-6:** `make_plan.py` picks dinners (web recipes via Claude, Spoonacular fallback), builds the shopping list -> `meal_plan.md`
- [x] Compare sale prices per unit (unit price shown on the list; best value per oz/lb, max ~2x the amount needed)
- [x] Dinner filters: savings, protein, time, foods to avoid (remembered per person)
- [ ] Household settings (default servings, favorite sites)
- [x] Basic UI: `planner_app.py` - pick dinners in your browser, get the list + savings
- [x] Ready to share: passcodes, per-person lists, weekly auto-refresh, feedback box
- [x] Host it online (Railway)
- [x] Add the list's sale items to your own Kroger cart
- [x] Add the non-sale items to the cart too (matched Kroger products)

## Setup (Windows)

1. Install Python 3.10+ from python.org (tick **"Add python.exe to PATH"** in the installer).
2. Check your keys in `.env` (this folder). No packages to install - standard library only.

## Run

Open a terminal in this folder (in File Explorer, click the address bar, type `cmd`, press Enter):

```
python fetch_sales.py
```

Options:

```
python fetch_sales.py --terms "chicken breast,salmon"   # sweep just these
python fetch_sales.py --no-llm                           # keyword rules even if a Claude key is set
```

Output goes to `meal_planner.db` (tables `sale_items`, `meal_plans`). Rows with an
empty `ingredient_name` are prepared/non-cooking products to skip during recipe matching.
To browse it, use DB Browser for SQLite (sqlitebrowser.org).

Then pick your dinners in the browser (recommended):

```
python planner_app.py              # opens http://localhost:8765
python planner_app.py --options 10
```

It shows about 8 dinner options with photos (up to 2 per on-sale main). Tick the ones
you want, set servings, click **Build my list**: you get the shopping list and how much
the sales save you, with a Print button. Options are saved and reused until you run
`fetch_sales.py` again; **Find new options** searches again (a few cents). Close it with
Ctrl+C in the terminal.

### Sharing with friends and family

Everyone sees the same weekly dinner options, but each person's picks and shopping list
are their own (the browser remembers them for 90 days). Settings, in `.env` or the
hosting service's settings:

| Setting | What it does |
|---|---|
| `PLANNER_PASSCODE` | Passcode you give friends/family |
| `PLANNER_ADMIN_PASSCODE` | Your passcode - also shows **Find new options** and **Read feedback** |
| `PLANNER_DAILY_SEARCHES` | "Find new options" searches per person per day (default 3; you're unlimited) |
| `PLANNER_DAILY_BUILDS` | Lists one person can build per day (default 15; you're unlimited) |
| `PLANNER_AUTO_UPDATE=1` | Refresh sales and options by itself every Wednesday (automatic on Railway) |
| `HOST=0.0.0.0` | Needed on a hosting service (automatic on Railway) |
| `KROGER_REDIRECT_URI` | Turns on **Add to my Kroger cart**: this site's address + `/kroger/callback`, also registered on your app at developer.kroger.com |
| `MEAL_PLANNER_DB` | Where the database lives (on Railway: the attached volume, automatically) |

Without passcodes the page is open to anyone who can reach it - fine at home, not for
a shared link. Each list costs about 1-2 cents of Claude; the weekly search about 10-20
cents, once for everyone. Testers can send feedback from a box at the bottom of each page.

Hosting: the start command is `python planner_app.py --no-browser` (also in `Procfile`).
No packages to install. `weekly_update.py` does the weekly refresh by hand.


```
python make_plan.py                          # 5 dinners, 4 servings
python make_plan.py --dinners 4 --servings 2
python make_plan.py --source spoonacular     # old recipe source
```

It writes `meal_plan.md` (dinners with photos and links, then the shopping list, sale
items first) and saves the plan in `meal_plans`. Open it in VS Code's Markdown preview
(Ctrl+Shift+V) to see the pictures.

How dinners are chosen: Claude looks at the on-sale **mains** (raw meat/fish, best deals
first) and **sides**, picks one dinner per main, and web-searches real recipe pages
(Allrecipes, Serious Eats, food blogs...). The script reads each page's recipe card for
the photo, cooking time and ingredients; pages that won't load, or that use pre-cooked
or canned versions of the main, are skipped for a backup. Sites that block automated
reading are remembered and avoided next time. Costs a few cents of Claude web search
per run. If a dinner still can't be found, Spoonacular fills the gap (~10-15 points;
free tier: 50/day).

## Normalization

- **Keyword rules (default):** ingredient = the search term, unless the description contains
  words like deli, rotisserie, breaded, sauce, soup. Fast, free, a bit coarse.
- **Claude (optional):** set `ANTHROPIC_API_KEY` in `.env`. Gives finer names
  ("penne pasta" vs. "pasta") and better filtering. ~1-2 calls per weekly run.
