"""
Weekly refresh for the shared planner: sweep this week's Kroger sales, then find new
dinner options for everyone. Kroger's weekly sales start on Wednesdays, so schedule it
for Wednesday morning (the hosting service's "cron" / scheduled task setting):

    python weekly_update.py

The running planner_app.py picks up the new options by itself - no restart needed.
"""

import fetch_sales
import planner_app


def main() -> None:
    fetch_sales.main([])  # default search terms
    planner_app.setup_db()
    planner_app.search_options()


if __name__ == "__main__":
    main()
