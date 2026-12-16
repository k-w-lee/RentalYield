# Runtime notes / debugging

## Resolved 2026-12-16: "Bangsar has 141 listings but not everything was scraped"

**Root cause:** the search URL used `_freetextDisplay` without `freetext`. In
PropertyGuru's current search backend the display parameter does not filter.
A December 2026 test of "Sentul" returned:

- `_freetextDisplay=Sentul` only → 237,554 sale results nationwide
- `freetext=Sentul` → 1,733 sale results (all first-page listings in Sentul)

The keyword path therefore either produced a huge national result set behind
the five-page cap, or yielded nothing for narrower areas. At the same time the
district discovery return value was ignored (`load_district_cache()` always
returned `{}`), so the district-code path was never used. Only 47 of 147 unique
area names had sale data.

**Fix:** `backend/pg_common.py::build_search_url` always uses `freetext` when no
district code is present; discovery results are wired into the sale scraper;
district and keyword modes are mutually exclusive. See
`docs/MARKET_DATA_2026-12.md`.

## Known gotchas

- Tests: `python -m unittest discover -s backend/tests -v` (from project root).
- A full sale scrape is intentionally slow (polite 2-second delay). Use
  `--max-areas` or `--area` when testing layout/parsing.
- The checked-in sale snapshot is from May 2026; check `sale_scraped_at` and
  `output/run_metadata.json` before acting on a shortlist.
- The legacy rent cache (v1) contained cross-project and sale-price
  contamination. It is backed up and reset automatically, not migrated.
