# databased.business · datasets, published as datasheets

> Data, based in reality.

Datasets Julian Elliott collected, cleaned or rebuilt, each with a **datasheet** in the electronics sense:
key specifications, characteristic curves, pinout (schema), absolute maximum ratings (known limits),
a typical application (a query that runs in your browser), provenance, and a revision history.

Built with [Astro 5](https://astro.build), deployed to [Cloudflare Workers](https://workers.cloudflare.com)
as static assets. A `git push` to `main` updates the live site.

Every finding on a released datasheet is a query: it runs on the files each time they're released, and in your browser
when you press Run. A claim that stops being true is marked as such on the page.

## Layout

```
src/content/datasheets/*.json   the datasheets (editorial front: specs, limits, query, revisions)
public/data/ds001/              the release: Parquet files, datapackage.json, report.json, gaps.json, checks.log
scripts/fetch_neso.py           DS-001 pipeline, step 1: build the release from NESO's API
scripts/revisions.py            what NESO changed after DS-001 published it, read back from this repository's history
scripts/check_ds001.py          DS-001 pipeline, step 2: check the release, or stop it
scripts/ds001_tests.toml        every check and claim, as SQL. To add one, add it here
scripts/verify.py               opens the built site and runs every query on the datasheet
tests/                          pipeline tests, against a stand-in for NESO that copies its quirks
src/components/Explorer.astro   DuckDB-WASM query panel; the query never leaves the browser
```

## How a release happens

1. **Raw stays private.** Captures and exports live on Julian's machine, never in this repository. API responses are
   flattened and dropped.
2. **The manifest decides.** `datapackage.json` names every column a release may carry, its type, unit and licence.
3. **Checks can say no.** Duplicates, gaps, ranges, totals and file hashes are checked on the built files. If a blocking
   check fails, nothing is committed and the last good release stays up. Known faults in what NESO serves are published as
   they came, counted, and printed on the datasheet.
4. **Claims are queries.** Each finding in `ds001_tests.toml` is SQL plus a test of whether it still holds.
5. **Files are the release.** Parquet with a revision date. The datasheet is the label on the tin, not the tin.

## DS-001 pipeline

`.github/workflows/data.yml` runs daily at 06:15 UTC: `fetch_neso.py`, then `check_ds001.py`, then a commit whose message
says how far the data goes. Cloudflare deploys the commit.

- **Files.** One per past year (`national/2025.parquet`), one per month of this year (`national/2026-12.parquet`). On
  1 January the months are folded into a year, so read the file list from `datapackage.json` instead of hard-coding it.
- **Refetching.** Every run asks again for the last 31 days, because NESO changes its estimated actuals for about a day
  after publishing them. New values replace old ones; nothing replaces a value with a blank. `revisions.parquet` lists
  every change.
- **New Year.** NESO's regional endpoint cuts off any request that crosses 1 January, with no error, so requests are split
  there.
- **Holes.** Missing half-hours are asked for again every 30 days, listed in `gaps.json`, and never interpolated.

If the data ever outgrows the repository, point the workflow at an R2 bucket and keep the same paths.

## Develop

```sh
npm install
npm run dev                                 # http://localhost:4321
npm run build && npx wrangler dev

pip install -r scripts/requirements.txt
python3 -m pytest                           # about two minutes
python3 scripts/fetch_neso.py --offline     # rebuild the derived files and manifest without calling NESO
python3 scripts/check_ds001.py              # run every check and claim
python3 scripts/verify.py                   # after npm run build; needs playwright
```

Data licence: DS-001 derives from the NESO Carbon Intensity API (https://api.carbonintensity.org.uk), CC BY 4.0.
