#!/usr/bin/env python3
"""DS-001 pipeline, step 2 of 2: prove the release, or stop it.

Runs every check and claim in ds001_tests.toml against the files just built, plus three checks SQL can't do, and
writes report.json, which the datasheet prints. Exits 1 if a blocking check fails: the workflow then stops before
the commit, so the last good release stays up.

  python3 scripts/check_ds001.py
"""
import argparse, datetime as dt, hashlib, io, json, os, pathlib, sys, tomllib
import duckdb
import pyarrow.parquet as pq
import revisions

UTC = dt.timezone.utc
TESTS = pathlib.Path(__file__).with_name("ds001_tests.toml")
TABLES = {"national": "national/*.parquet", "regional": "regional/*.parquet", "south_wales": "south_wales/*.parquet",
          "revisions": "revisions.parquet"}
LATE = dt.timedelta(hours=30)  # the 06:15 run normally holds everything up to midnight
DAILY = """
SELECT "from"::DATE AS d, round(avg(coalesce(intensity_actual, intensity_forecast)))::INT AS v
FROM   national
WHERE  coalesce(intensity_actual, intensity_forecast) BETWEEN 1 AND 600
GROUP  BY 1 HAVING count(*) >= 46 ORDER BY 1 DESC LIMIT 365
"""


def connect(out):
    """The same tables the browser builds: timestamps as plain UTC, so dates never shift with the reader's clock."""
    con = duckdb.connect()
    for name, glob in TABLES.items():
        src = f"read_parquet('{out / glob}')"
        stamps = [c for c, t, *_ in con.execute(f"DESCRIBE SELECT * FROM {src}").fetchall() if t == "TIMESTAMP WITH TIME ZONE"]
        cast = ", ".join(f'make_timestamp(epoch_us("{c}")) AS "{c}"' for c in stamps)
        con.execute(f"CREATE VIEW {name} AS SELECT * REPLACE ({cast}) FROM {src}")
    return con


def list_table(out, glob):
    """What the page needs to load a table or offer it for download."""
    paths = sorted(out.glob(glob))
    return {"rows": sum(pq.read_metadata(p).num_rows for p in paths), "bytes": sum(p.stat().st_size for p in paths),
            "files": [{"path": p.relative_to(out).as_posix(), "bytes": p.stat().st_size} for p in paths]}


def rows_of(cursor):
    names = [d[0] for d in cursor.description]
    return [dict(zip(names, r)) for r in cursor.fetchall()]


def one(cursor, what):
    rows = rows_of(cursor)
    if len(rows) != 1:
        raise ValueError(f"{what}: expected one row, got {len(rows)}")
    return rows[0]


def run_check(con, c):
    row = one(con.execute(c["sql"]), c["id"])
    status = "pass" if row["ok"] is True else "fail" if c["blocks"] else "known"
    return {"id": c["id"], "label": c["label"], "status": status, "text": c["text"].format(**row), "sql": c["sql"].strip()}


def run_claim(con, c):
    con.execute(f"CREATE OR REPLACE TEMP TABLE result AS {c['sql']}")
    row = one(con.execute(c["test"]), c["id"])
    return {"id": c["id"], "title": c["title"], "status": "holds" if row["holds"] is True else "fails",
            "text": c["text"].format(**row), "note": c["note"], "sql": c["sql"].strip(), "rows": rows_of(con.execute("FROM result"))}


def check_layout(out):
    """Each half-hour sits in the file named after its year or month, and no year has both kinds of file."""
    wrong = 0
    for kind in ("national", "regional", "south_wales"):
        names = {f.stem for f in (out / kind).glob("*.parquet")}
        wrong += len({n[:4] for n in names if "-" in n} & names)
        for f in (out / kind).glob("*.parquet"):
            moments = pq.read_table(f, columns=["from"]).column("from").unique().to_pylist()
            wrong += sum(not f"{t:%Y-%m}".startswith(f.stem) for t in moments)
    return {"id": "right-file", "label": "Every row in the right file", "status": "fail" if wrong else "pass",
            "text": f"{wrong} rows or files out of place"}


def check_manifest(out):
    """datapackage.json lists every Parquet file, with the right size, row count, columns and hash."""
    listed = {r["path"]: r for r in json.loads((out / "datapackage.json").read_text())["resources"]}
    held = {f.relative_to(out).as_posix(): f for f in out.rglob("*.parquet")}
    wrong = sorted(listed.keys() ^ held.keys())
    for path in listed.keys() & held.keys():
        f, r, meta = held[path], listed[path], pq.read_metadata(held[path])
        same = (r.get("bytes") == f.stat().st_size and r.get("rows") == meta.num_rows
                and r.get("hash") == "sha256:" + hashlib.sha256(f.read_bytes()).hexdigest()
                and [x["name"] for x in r["schema"]["fields"]] == meta.schema.to_arrow_schema().names)
        if not same:
            wrong.append(path)
    return {"id": "manifest", "label": "Manifest matches the files", "status": "fail" if wrong else "pass",
            "text": f"{len(held)} files, {len(wrong)} that don’t match" + (f": {', '.join(wrong[:3])}" if wrong else "")}


def readings(sources, kind):
    """What a release holds: one entry per value for GB, one per region per half-hour for the regions."""
    columns = ["from", "intensity_forecast", "intensity_actual"] if kind == "national" else ["from", "regionid"]
    found = set()
    for source in sources:
        t = pq.read_table(io.BytesIO(source) if isinstance(source, bytes) else source, columns=columns).to_pydict()
        if kind == "regional":
            found.update(zip(t["from"], t["regionid"]))
        else:
            found.update((when, c) for c in columns[1:] for when, value in zip(t["from"], t[c]) if value is not None)
    return found


def check_nothing_lost(out):
    """Compared reading by reading with the last commit, so a day's new rows can't hide a lost one."""
    lost = 0
    for kind in ("national", "regional"):
        changed = revisions.changed_since_release(out, kind)
        if changed is None:
            return {"id": "nothing-lost", "label": "Nothing lost since the last release", "status": "pass", "text": "no earlier release to compare with"}
        before, after = changed
        lost += len(readings(before, kind) - readings(after, kind))
    return {"id": "nothing-lost", "label": "Nothing lost since the last release", "status": "fail" if lost else "pass",
            "text": f"{lost:,} readings lost"}


def check_fresh(data_to, now):
    late = now - data_to > LATE
    end = f"{data_to:%H:%M} UTC on {data_to:%-d %B %Y}"
    return {"id": "fresh", "label": "Freshness", "status": "known" if late else "pass",
            "text": f"nothing new from NESO since {end}" if late else f"data runs to {end}"}


def headline(report, last):
    """The commit message. It says how far the data goes, never just today's date."""
    end = report["data_to"][:16].replace("T", " ")
    if not last or last["data_to"] != report["data_to"]:
        return f"DS-001: data to {end} UTC (NESO, CC BY 4.0)"
    filled = sum(report["tables"][t]["rows"] - last["tables"][t]["rows"] for t in ("national", "regional"))
    return f"DS-001: {f'{filled:,} missing rows filled' if filled else 'checked'}, nothing new from NESO since {end} UTC"


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", type=pathlib.Path, default=pathlib.Path("public/data/ds001"))
    args = ap.parse_args(argv)
    out, now = args.out, dt.datetime.now(UTC).replace(microsecond=0)
    path = out / "report.json"
    last = json.loads(path.read_text()) if path.exists() else None
    tests = tomllib.loads(TESTS.read_text())
    con = connect(out)

    tables = {name: list_table(out, glob) for name, glob in TABLES.items()}
    data_to = con.execute('SELECT max("to") FROM national').fetchone()[0].replace(tzinfo=UTC)
    checks = [run_check(con, c) for c in tests["check"]]
    checks += [check_layout(out), check_manifest(out), check_nothing_lost(out), check_fresh(data_to, now)]
    checks.sort(key=lambda c: c["status"] == "known")  # known issues last, otherwise in file order
    report = {
        "run": now.isoformat().replace("+00:00", "Z"), "data_to": data_to.isoformat().replace("+00:00", "Z"), "tables": tables,
        "checks": checks, "claims": [run_claim(con, c) for c in tests["claim"]],
        "gaps": json.loads((out / "gaps.json").read_text()) if (out / "gaps.json").exists() else {},
        "daily": rows_of(con.execute(DAILY))[::-1],
    }

    count = lambda items, s: sum(i["status"] == s for i in items)  # noqa: E731
    summary = [f"run {report['run']} · data to {report['data_to']}"]
    summary += [f"{c['status']:<6} {c['label']}: {c['text']}" for c in checks]
    summary += [f"{c['status']:<6} {c['title']} {c['text']}" for c in report["claims"]]
    print("\n".join(summary))
    failed = count(checks, "fail")
    if failed:
        print(f"\n{failed} blocking check{'s' if failed > 1 else ''} failed: nothing is published.", file=sys.stderr)
        return 1

    path.write_text(json.dumps(report, indent=1, ensure_ascii=False, default=lambda v: v.isoformat()) + "\n")
    logfile = out / "checks.log"
    previous = logfile.read_text() if logfile.exists() else ""
    logfile.write_text("\n".join(summary) + "\n---\n" + previous)
    if os.environ.get("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a") as f:
            f.write(f"message={headline(report, last)}\n")
    print("\n" + headline(report, last))
    return 0


if __name__ == "__main__":
    sys.exit(main())
