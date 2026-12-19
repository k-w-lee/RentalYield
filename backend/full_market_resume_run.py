#!/usr/bin/env python3
"""Operational driver: resume full-market collection after access is restored.

Uses the normal cloudscraper path and the existing checkpoint.  The only config
overrides are scraping-depth/pace settings required for a real full-market run:
keyword fallback pages 500 (not an absolute 5-page cap), reference pages 1000
per invocation, and a slower 5-second sale delay.  Financial/qualification
thresholds are unchanged and paid AI stays disabled.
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
    config = copy.deepcopy(scraper.load_config())
    config["scraper"]["max_keyword_pages"] = 500
    config["scraper"]["request_delay_seconds"] = 5
    config["scraper"]["rent_request_delay_seconds"] = 1.0
    config["market_reference"]["max_pages_per_area"] = 1000
    config.setdefault("verification", {}).setdefault("detail", {})[
        "request_delay_seconds"
    ] = 1.0
    scraper.load_config = lambda: copy.deepcopy(config)
    scraper.run_scraper(
        resume=True,
        scrape_reference=True,
        request_budget=20000,
        reference_max_pages=1000,
        disable_ai=True,
        browser_fetch=False,
    )


if __name__ == "__main__":
    main()
