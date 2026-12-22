#!/usr/bin/env python3
"""DS-001 pipeline, step 1 of 2: build the release from NESO's Carbon Intensity API.

  python3 scripts/fetch_neso.py                    resume: refetch the last 31 days, fill holes, write the manifest
  python3 scripts/fetch_neso.py --since 2018-05-11 full backfill (about 900 API calls)

Step 2 is scripts/check_ds001.py, which decides whether the result may be published.

Files written under --out:
  national/     one row per half-hour: forecast, NESO's estimated actual, index band
  regional/     one row per region per half-hour: forecast, index band, generation mix, 18 regions
  south_wales/  the region 7 rows of regional/, which is all DS-002 needs
  revisions.parquet  national values NESO changed after DS-001 published them (see revisions.py)
  gaps.json     half-hours NESO doesn't have, and when it was last asked
  datapackage.json

Past years are one file each (2025.parquet). The current year is one file a month (2026-12.parquet), folded
into a yearly file on the first run of the next year.

Source: NESO Carbon Intensity API, https://api.carbonintensity.org.uk, CC BY 4.0. Raw responses are never stored.
"""
import argparse, collections, datetime as dt, hashlib, json, pathlib, sys, time, urllib.request
import pyarrow as pa, pyarrow.parquet as pq
import revisions

API = "https://api.carbonintensity.org.uk"
UTC = dt.timezone.utc
HALF_HOUR = dt.timedelta(minutes=30)
FIRST = dt.datetime(2018, 5, 11, tzinfo=UTC)  # earliest day the API serves
WINDOW = dt.timedelta(days=7)     # the regional endpoint rejects 14-day requests
LOOKBACK = dt.timedelta(days=31)  # refetched every run, so late and revised values are picked up
RECHECK = dt.timedelta(days=30)   # how long to wait before asking NESO about the same hole again
SOUTH_WALES = 7
FUELS = ["biomass", "coal", "imports", "gas", "nuclear", "other", "hydro", "solar", "wind"]

STAMP = pa.timestamp("s", tz="UTC")
MIX = [(f"mix_{f}", pa.float32()) for f in FUELS]
SCHEMAS = {
    "national": pa.schema([("from", STAMP), ("to", STAMP), ("intensity_forecast", pa.int32()),
                           ("intensity_actual", pa.int32()), ("intensity_index", pa.string())]),
    "regional": pa.schema([("from", STAMP), ("to", STAMP), ("regionid", pa.int16()), ("shortname", pa.string()),
                           ("dnoregion", pa.string()), ("intensity_forecast", pa.int32()),
                           ("intensity_index", pa.string())] + MIX),
    "south_wales": pa.schema([("from", STAMP), ("to", STAMP), ("intensity_forecast", pa.int32()),
                              ("intensity_index", pa.string())] + MIX),
}
FETCHED = ("national", "regional")  # south_wales is derived, never fetched


def log(msg):
    print(msg, file=sys.stderr, flush=True)


def utcnow():
    return dt.datetime.now(UTC)


# ---------- NESO ----------

def get(url, tries=5):
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": "databased.business DS-001 pipeline"})
            with urllib.request.urlopen(req, timeout=120) as r:
                return json.load(r)
        except Exception as e:  # noqa: BLE001
            wait = 2 ** i
            log(f"  retry {i + 1}/{tries} after {wait}s: {url} ({e})")
            time.sleep(wait)
    raise RuntimeError(f"gave up on {url}")


def windows(a, b):
    """Requests that cover [a, b): at most 7 days each, never crossing 1 January.

    A regional request that crosses New Year comes back cut off at 23:00 on 31 December, with no error. Release v1
    lost 1,104 half-hours that way. Only a request starting at 00:00 on 1 January returns the 23:30 before it, so
    this runs half an hour past b to be sure of getting one. Callers drop what they didn't ask for.
    """
    b += HALF_HOUR
    while a < b:
        end = min(a + WINDOW, b, dt.datetime(a.year + 1, 1, 1, tzinfo=UTC))
        yield a, end
        a = end


def stamp(s):
    return dt.datetime.strptime(s, "%Y-%m-%dT%H:%MZ").replace(tzinfo=UTC)


def fetch(kind, a, b):
    """Rows for [a, b), plus the half-hour just before a, which the API always includes."""
    span = f"{a:%Y-%m-%dT%H:%MZ}/{b:%Y-%m-%dT%H:%MZ}"
    path = "intensity" if kind == "national" else "regional/intensity"
    periods = get(f"{API}/{path}/{span}").get("data", [])
    time.sleep(0.4)
    rows = []
    for p in periods:
        base = {"from": stamp(p["from"]), "to": stamp(p["to"])}
        if kind == "national":
            i = p.get("intensity", {})
            rows.append({**base, "intensity_forecast": i.get("forecast"), "intensity_actual": i.get("actual"),
                         "intensity_index": i.get("index")})
            continue
        for r in p.get("regions", []):
            mix = {f"mix_{m['fuel']}": float(m["perc"]) for m in r.get("generationmix", []) if m.get("fuel") in FUELS}
            rows.append({**base, "regionid": r["regionid"], "shortname": r.get("shortname"), "dnoregion": r.get("dnoregion"),
                         "intensity_forecast": r.get("intensity", {}).get("forecast"),
                         "intensity_index": r.get("intensity", {}).get("index"),
                         **{f"mix_{f}": mix.get(f"mix_{f}") for f in FUELS}})
    return rows


# ---------- partitions ----------

def partition(moment, year):
    """The file a half-hour belongs in, given the current year."""
    return f"{moment:%Y-%m}" if moment.year == year else f"{moment:%Y}"


def files(out, kind):
    return sorted((out / kind).glob("*.parquet"))


def read(path):
    return pq.read_table(path).to_pylist() if path.exists() else []


def row_key(r):
    return r["from"], r.get("regionid", 0)


def merge(old, new):
    """New values win, but a value already published is never replaced by nothing."""
    rows = {row_key(r): r for r in old}
    for r in new:
        held = rows.get(row_key(r), {})
        rows[row_key(r)] = {c: held.get(c) if v is None else v for c, v in r.items()}
    return [rows[k] for k in sorted(rows)]


def write(path, rows, schema):
    """Write only when something changed, so a quiet day doesn't rewrite files."""
    table = pa.Table.from_pylist(rows, schema=schema)
    if path.exists() and pq.read_table(path).cast(schema).equals(table):  # Parquet stores seconds as milliseconds
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    pq.write_table(table, path, compression="zstd")
    log(f"  wrote {path.parent.name}/{path.name}: {table.num_rows} rows")
    return True


def store(out, kind, rows, year):
    by_file = collections.defaultdict(list)
    for r in rows:
        by_file[partition(r["from"], year)].append(r)
    for name, part in sorted(by_file.items()):
        path = out / kind / f"{name}.parquet"
        write(path, merge(read(path), part), SCHEMAS[kind])


def roll_up(out, year):
    """Fold past years' monthly files into one yearly file. Safe to run twice, or after a crash halfway."""
    for kind in FETCHED:
        months = collections.defaultdict(list)
        for f in files(out, kind):
            if "-" in f.stem and int(f.stem[:4]) < year:
                months[f.stem[:4]].append(f)
        for past, parts in months.items():
            path = out / kind / f"{past}.parquet"
            log(f"rolling up {kind} {past} from {len(parts)} monthly files")
            write(path, merge(read(path), [r for f in parts for r in read(f)]), SCHEMAS[kind])
            for f in parts:
                f.unlink()


def derive_south_wales(out):
    """Keep south_wales/ an exact copy of the region 7 rows in regional/."""
    wanted = set()
    for f in files(out, "regional"):
        table = pq.read_table(f, filters=[("regionid", "=", SOUTH_WALES)])
        path = out / "south_wales" / f.name
        write(path, table.select(SCHEMAS["south_wales"].names).to_pylist(), SCHEMAS["south_wales"])
        wanted.add(path)
    for f in set(files(out, "south_wales")) - wanted:
        f.unlink()


# ---------- fetching ----------

def held_periods(out, kind):
    return sorted({t for f in files(out, kind) for t in pq.read_table(f, columns=["from"]).column("from").to_pylist()})


def refresh(out, since, until, year):
    """Fetch [since, until) in both kinds. Progress is kept if a request fails; the next run resumes."""
    held = {kind: [] for kind in FETCHED}
    try:
        for a, b in windows(since, until):
            for kind in FETCHED:
                rows = fetch(kind, a, b)
                held[kind] += [r for r in rows if FIRST - HALF_HOUR <= r["from"] < until]
                log(f"{a:%Y-%m-%d} → {b:%Y-%m-%d} {kind}: {len(rows)} rows")
            if (b.month, b.day) == (1, 1):  # one year in memory at a time
                for kind in FETCHED:
                    store(out, kind, held[kind], year)
                    held[kind] = []
    finally:
        for kind in FETCHED:
            store(out, kind, held[kind], year)


def find_gaps(periods):
    """Holes as (first missing half-hour, first half-hour held again)."""
    return [(p + HALF_HOUR, q) for p, q in zip(periods, periods[1:]) if q - p > HALF_HOUR]


def repair(out, now):
    """Ask NESO again for every hole. Fill what it has; record what it doesn't, with the date it was asked."""
    path = out / "gaps.json"
    known = json.loads(path.read_text()) if path.exists() else {}
    result = {}
    for kind in FETCHED:
        asked = {(g["from"], g["to"]): g["asked"] for g in known.get(kind, [])}
        for a, b in find_gaps(held_periods(out, kind)):
            last = asked.get((a.isoformat(), b.isoformat()))
            if last and now.date() - dt.date.fromisoformat(last) < RECHECK:
                continue
            found = [r for wa, wb in windows(a, b) for r in fetch(kind, wa, wb) if a <= r["from"] < b]
            log(f"hole in {kind} {a:%Y-%m-%d %H:%M} → {b:%Y-%m-%d %H:%M}: NESO returned {len(found)} rows")
            store(out, kind, found, now.year)
            asked[(a.isoformat(), b.isoformat())] = None  # re-dated below if any of it is still missing
        result[kind] = []
        for a, b in find_gaps(held_periods(out, kind)):
            last = asked.get((a.isoformat(), b.isoformat()))
            result[kind].append({"from": a.isoformat(), "to": b.isoformat(), "half_hours": int((b - a) / HALF_HOUR),
                                 "asked": last or now.date().isoformat()})
    path.write_text(json.dumps(result, indent=1) + "\n")


# ---------- manifest ----------

FIELD_TYPES = {"timestamp[s, tz=UTC]": "datetime", "int32": "integer", "int16": "integer", "string": "string", "float": "number"}
FIELD_NOTES = {
    "from": "Start of the half-hour, UTC", "to": "End of the half-hour, UTC",
    "intensity_forecast": "NESO forecast, gCO2/kWh, as served",
    "intensity_actual": "NESO's estimated actual, gCO2/kWh, as served; null where not published",
    "intensity_index": "NESO band; the thresholds change each year",
    "regionid": "1-14 distribution regions, 15 England, 16 Scotland, 17 Wales, 18 GB", "shortname": "Region name; changes over time, so join on regionid",
    "dnoregion": "Network operator's name for the region",
    "field": "Which value changed", "before": "gCO2/kWh, as first published", "before_seen": "Release that last carried the old value, UTC",
    "after": "gCO2/kWh, after the change", "after_seen": "Release that first carried the new value, UTC",
}
DESCRIPTIONS = {
    "national": "Great Britain, half-hourly: forecast, NESO's estimated actual where published, and index band.",
    "regional": "18 regions, half-hourly: forecast, index band and forecast generation mix. 15 to 18 repeat 1 to 14.",
    "south_wales": "Region 7 of the regional files, without the region columns. This is DS-002.",
    "revisions": "National values NESO changed after DS-001 first published them.",
}


def describe(path, name, kind, schema):
    return {"name": name, "path": str(path), "format": "parquet", "mediatype": "application/vnd.apache.parquet",
            "description": DESCRIPTIONS[kind], "schema": {"fields": [
                {"name": f.name, "type": FIELD_TYPES[str(f.type)],
                 "description": FIELD_NOTES.get(f.name, f"Share of generation from {f.name[4:]}, percent")} for f in schema]}}


def write_manifest(out, now):
    path = out / "datapackage.json"
    dp = json.loads(path.read_text()) if path.exists() else {"name": "ds-001-gb-electricity-carbon-intensity"}
    ours = tuple(f"{k}/" for k in SCHEMAS)
    kept = [r for r in dp.get("resources", []) if not r["path"].startswith(ours) and r["name"] != "revisions"]
    built = [describe(f"{kind}/{f.name}", f"{kind}_{f.stem}", kind, schema) for kind, schema in SCHEMAS.items() for f in files(out, kind)]
    if (out / "revisions.parquet").exists():
        built.append(describe("revisions.parquet", "revisions", "revisions", revisions.SCHEMA))
    for r in kept + built:
        f = out / r["path"]
        r["bytes"] = f.stat().st_size
        r["rows"] = pq.read_metadata(f).num_rows
        r["hash"] = "sha256:" + hashlib.sha256(f.read_bytes()).hexdigest()
    dp.pop("checks", None)  # results live in report.json
    dp.update(version="1.1.0", updated=now.strftime("%Y-%m-%dT%H:%M:%SZ"), resources=kept + built)
    path.write_text(json.dumps(dp, indent=2) + "\n")


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", type=pathlib.Path, default=pathlib.Path("public/data/ds001"))
    ap.add_argument("--since", help="YYYY-MM-DD; default: 31 days before the last half-hour held")
    ap.add_argument("--offline", action="store_true", help="rebuild derived files and the manifest without calling NESO")
    args = ap.parse_args(argv)
    now, out = utcnow(), args.out
    until = now.replace(hour=0, minute=0, second=0, microsecond=0)  # yesterday is the last full day

    roll_up(out, now.year)
    if not args.offline:
        held = held_periods(out, "national")
        if args.since:
            since = dt.datetime.fromisoformat(args.since).replace(tzinfo=UTC)
        else:
            since = max(FIRST, held[-1].replace(hour=0, minute=0) - LOOKBACK) if held else FIRST
        log(f"DS-001 fetch {since:%Y-%m-%d} → {until:%Y-%m-%d}")
        refresh(out, since, until, now.year)
        repair(out, now)
    derive_south_wales(out)
    revisions.update(out, now)
    write_manifest(out, now)


if __name__ == "__main__":
    main()
