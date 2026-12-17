#!/usr/bin/env python3
"""Operational driver: resume the full configured market through Chrome.

The portal serves a JS challenge to the plain HTTP client on this machine even
though normal Chrome can open the same pages.  This driver uses the optional
headful-Chrome fetcher (``--browser-fetch``) and the existing ``--resume``
checkpoint.  It changes only scraping page caps needed for full coverage:

* ``max_keyword_pages``: 500 per invocation (the old 5-page absolute cap would
  leave keyword-only areas permanently CAPPED);
* ``market_reference.max_pages_per_area``: 1000 (now a per-invocation budget);
* a hard request budget of 20,000 for this invocation;
* paid AI disabled; no qualification/financial threshold is changed.

The database write path and resume logic are otherwise the normal pipeline.
"""
from __future__ import annotations

import copy
import logging
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import scraper  # noqa: E402


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%H:%M:%S",
    )
    base = scraper.load_config()
    config = copy.deepcopy(base)
    config["scraper"]["max_keyword_pages"] = 500
    config["market_reference"]["max_pages_per_area"] = 1000
    scraper.load_config = lambda: copy.deepcopy(config)
    scraper.run_scraper(
        resume=True,
        scrape_reference=True,
        request_budget=20000,
        reference_max_pages=1000,
        disable_ai=True,
        browser_fetch=True,
    )


if __name__ == "__main__":
    main()
