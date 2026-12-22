"""DS-001 pipeline tests. Run with: python3 -m pytest"""
import datetime as dt, json, pathlib, re, shutil, subprocess, sys, tomllib

import duckdb
import pyarrow as pa, pyarrow.parquet as pq
import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "scripts"), str(ROOT / "tests")]
import check_ds001, fetch_neso, revisions  # noqa: E402
from fake_neso import HALF_HOUR, FakeNESO  # noqa: E402

UTC = dt.timezone.utc
SECONDS = dt.timedelta(seconds=15)
RELEASE = ROOT / "public/data/ds001"


def at(text):
    return dt.datetime.fromisoformat(text).replace(tzinfo=UTC)


@pytest.fixture
def neso(monkeypatch):
    fake = FakeNESO()
    monkeypatch.setattr(fetch_neso, "get", fake.get)
    monkeypatch.setattr(fetch_neso, "utcnow", lambda: fake.now)
    monkeypatch.setattr(fetch_neso.time, "sleep", lambda s: None)
    return fake


def run(neso, out, now, since=None):
    neso.now = at(now)
    fetch_neso.main(["--out", str(out)] + (["--since", since] if since else []))


def periods(out, kind, region=None):
    """Every half-hour in the files, duplicates included."""
    rows = [r for f in sorted((out / kind).glob("*.parquet")) for r in pq.read_table(f).to_pylist()]
    return [r["from"] for r in rows if region is None or r["regionid"] == region]


def every_half_hour(a, b):
    t, end, result = at(a), at(b), []
    while t < end:
        result.append(t)
        t += HALF_HOUR
    return result


# ---------- the bugs release v1 shipped with ----------

def test_a_fetch_across_new_year_loses_nothing(neso, tmp_path):
    """v1 lost 1,104 regional half-hours: NESO cuts off any regional request that crosses 1 January."""
    run(neso, tmp_path, "2026-01-20 06:15", since="2025-12-25")
    expected = every_half_hour("2025-12-24 23:30", "2026-01-20")
    assert periods(tmp_path, "national") == expected
    assert periods(tmp_path, "regional", region=7) == expected


def test_new_year_does_not_duplicate_december(neso, tmp_path):
    """v1 would have written December 2026 twice on 1 January 2027, and its checks would have passed."""
    run(neso, tmp_path, "2026-12-31 06:15", since="2026-11-20")
    for day in ("2027-01-01 06:15", "2027-01-02 06:15", "2027-01-03 06:15"):
        run(neso, tmp_path, day)
        held = periods(tmp_path, "national")
        assert held == every_half_hour("2026-11-19 23:30", day[:10])
        assert periods(tmp_path, "regional", region=1) == held
    assert sorted(f.name for f in (tmp_path / "national").iterdir()) == ["2026.parquet", "2027-01.parquet"]


def test_the_yearly_chart_covers_a_year():
    """v1 drew "the last 12 months" from three monthly files, so it showed 79 days."""
    assert len(json.loads((RELEASE / "report.json").read_text())["daily"]) == 365


def test_v1_files_left_by_the_new_year_bug_are_repaired(neso, tmp_path):
    """If v1 runs on 1 January first, December is in two files. The next run puts that right."""
    run(neso, tmp_path, "2026-12-31 06:15", since="2026-11-20")
    shutil.copy(tmp_path / "national/2026-12.parquet", tmp_path / "national/2026.parquet")
    run(neso, tmp_path, "2027-01-02 06:15")
    held = periods(tmp_path, "national")
    assert len(held) == len(set(held))


# ---------- holes, outages, revisions ----------

def test_holes_are_filled_or_confirmed(neso, tmp_path):
    run(neso, tmp_path, "2026-06-20 06:15", since="2026-06-01")
    path = tmp_path / "regional/2026-06.parquet"
    table = pq.read_table(path)
    dropped = [at("2026-06-05 10:00"), at("2026-06-09 12:00")]
    keep = [t not in dropped for t in table.column("from").to_pylist()]
    pq.write_table(table.filter(pa.array(keep)), path)
    neso.lost.add(("regional", at("2026-06-09 12:00")))

    run(neso, tmp_path, "2026-08-01 06:15")  # the hole is now older than the 31-day refetch
    assert at("2026-06-05 10:00") in periods(tmp_path, "regional", region=3)
    assert json.loads((tmp_path / "gaps.json").read_text()) == {"national": [], "regional": [
        {"from": "2026-06-09T12:00:00+00:00", "to": "2026-06-09T12:30:00+00:00", "half_hours": 1, "asked": "2026-08-01"}]}


def test_a_confirmed_hole_is_not_asked_about_every_day(neso, tmp_path):
    neso.lost.add(("national", at("2026-06-02 12:00")))
    run(neso, tmp_path, "2026-08-01 06:15", since="2026-06-01")
    before = neso.calls
    run(neso, tmp_path, "2026-08-02 06:15")
    quiet = neso.calls - before
    before = neso.calls
    run(neso, tmp_path, "2026-09-05 06:15")
    assert neso.calls - before > quiet
    assert json.loads((tmp_path / "gaps.json").read_text())["national"][0]["asked"] == "2026-09-05"


def test_an_outage_keeps_what_we_have(neso, tmp_path):
    run(neso, tmp_path, "2026-06-20 06:15", since="2026-06-01")
    neso.stops_at = at("2026-06-20 17:30")
    run(neso, tmp_path, "2026-06-21 06:15")
    held = periods(tmp_path, "national")
    run(neso, tmp_path, "2026-06-22 06:15")
    assert periods(tmp_path, "national") == held and held[-1] == at("2026-06-20 17:00")
    neso.stops_at = None
    run(neso, tmp_path, "2026-06-23 06:15")
    held = periods(tmp_path, "national")
    assert held == every_half_hour(f"{held[0]:%Y-%m-%d %H:%M}", "2026-06-23")


def test_a_value_is_never_replaced_by_nothing(neso, tmp_path):
    moment = at("2026-06-15 12:00")
    run(neso, tmp_path, "2026-06-20 06:15", since="2026-06-01")
    neso.no_actual.add(moment)
    run(neso, tmp_path, "2026-06-21 06:15")
    rows = {r["from"]: r for r in pq.read_table(tmp_path / "national/2026-06.parquet").to_pylist()}
    assert rows[moment]["intensity_actual"] == neso.level(moment)


def git(folder, *args):
    subprocess.run(["git", "-C", str(folder), "-c", "user.name=t", "-c", "user.email=t@t", *args], check=True, capture_output=True)


def test_revisions_are_read_back_from_git(neso, tmp_path):
    git(tmp_path, "init", "-q")
    out = tmp_path / "data"
    run(neso, out, "2026-06-03 06:15", since="2026-06-01")
    git(tmp_path, "add", "."), git(tmp_path, "commit", "-qm", "one")
    run(neso, out, "2026-06-04 06:15")
    git(tmp_path, "add", "."), git(tmp_path, "commit", "-qm", "two")
    run(neso, out, "2026-06-05 06:15")
    log = pq.read_table(out / "revisions.parquet").to_pylist()
    # odd hours read 1 g high until a day old, so 07:00 to 23:30 on 2 and 3 June each change once
    assert len(log) == 2 * 18 and {r["before"] - r["after"] for r in log} == {1}
    (out / "revisions.parquet").unlink()
    assert revisions.update(out, neso.now) == len(log), "rebuilding from history gives the same log"


# ---------- the gate ----------

@pytest.fixture(scope="module")
def published(tmp_path_factory):
    """Today's release, committed to a repository of its own, so there's a last release to compare with."""
    root = tmp_path_factory.mktemp("published")
    shutil.copytree(RELEASE, root / "ds001")
    fetch_neso.main(["--out", str(root / "ds001"), "--offline"])
    git(root, "init", "-q"), git(root, "add", "."), git(root, "commit", "-qm", "release")
    return root


@pytest.fixture
def release(published, tmp_path):
    shutil.copytree(published, tmp_path / "copy")
    return tmp_path / "copy/ds001"


def edit(path, change):
    table = pq.read_table(path)
    pq.write_table(pa.Table.from_pylist(change(table.to_pylist()), schema=table.schema), path)


def failures(out, capsys):
    before = (out / "report.json").read_text()
    code = check_ds001.main(["--out", str(out)])
    if code:
        assert (out / "report.json").read_text() == before, "a failed run must not touch the published report"
    return code, re.findall(r"^fail   ([^:]+):", capsys.readouterr().out, re.M)


def latest(out, kind):
    """The newest partition: this month's, or on 1 January last year's."""
    return max((out / kind).glob("*.parquet"), key=lambda f: f.stem)


def later(rows, regions=1):
    """The half-hour after the last one, as a new day would add it."""
    return [{**r, "from": r["from"] + HALF_HOUR, "to": r["to"] + HALF_HOUR} for r in rows[-regions:]]


def test_the_current_release_passes(release, capsys):
    assert failures(release, capsys) == (0, [])


@pytest.mark.parametrize("kind, change, caught_by", [
    ("national", lambda rows: rows + rows[-3:], "One national row per half-hour"),
    ("regional", lambda rows: rows + rows[-18:], "One row per region per half-hour"),
    ("regional", lambda rows: rows[:-1], "All 18 regions in every half-hour"),
    ("regional", lambda rows: rows[:-1] + [{**rows[-1], "mix_gas": 250.0}], "Generation mix adds up to 100%"),
    ("national", lambda rows: rows[:-1] + [{**rows[-1], "to": rows[-1]["to"] + HALF_HOUR}], "Every period is a clean half-hour"),
    ("national", lambda rows: rows[:-1] + [{**rows[-1], "from": rows[-1]["from"] + SECONDS, "to": rows[-1]["to"] + SECONDS}], "Every period is a clean half-hour"),
    ("national", lambda rows: rows[:-1] + [{**rows[-1], "to": None}], "Every period is a clean half-hour"),
    ("national", lambda rows: rows[:-40] + [{**r, "intensity_forecast": 9999} for r in rows[-40:]], "Latest week isn’t corrupted"),
    ("national", lambda rows: rows[:100], "Nothing lost since the last release"),
    ("national", lambda rows: rows[:5] + rows[6:] + later(rows), "Nothing lost since the last release"),  # same number of rows
    ("national", lambda rows: [{**rows[0], "intensity_actual": None}] + rows[1:], "Nothing lost since the last release"),
    ("regional", lambda rows: rows[18:] + later(rows, 18), "Nothing lost since the last release"),
    ("south_wales", lambda rows: rows[:-1] + [{**rows[-1], "intensity_forecast": 1}], "South Wales file matches region 7"),
    ("south_wales", lambda rows: rows[:-1] + [{**rows[-1], "mix_solar": rows[-1]["mix_solar"] + 1}], "South Wales file matches region 7"),
    ("south_wales", lambda rows: rows[:-1] + [{**rows[-1], "mix_solar": None}], "South Wales file matches region 7"),
    ("national", lambda rows: rows + [{**rows[0], "from": at("2020-01-01"), "to": at("2020-01-01 00:30")}], "Every row in the right file"),
])
def test_bad_data_is_stopped(release, capsys, kind, change, caught_by):
    edit(latest(release, kind), change)
    fetch_neso.write_manifest(release, dt.datetime.now(UTC))
    code, failed = failures(release, capsys)
    assert code == 1 and caught_by in failed


def test_a_file_changed_behind_the_manifest_is_stopped(release, capsys):
    edit(latest(release, "national"), lambda rows: rows[:-1] + [{**rows[-1], "intensity_forecast": 101}])
    code, failed = failures(release, capsys)
    assert code == 1 and "Manifest matches the files" in failed


@pytest.mark.parametrize("field", ["intensity_forecast", "intensity_actual"])
def test_one_bad_value_from_neso_is_published_and_counted(release, capsys, field):
    """v1 promised values as served. One spike is NESO's to fix, so it's listed rather than hidden."""
    count = lambda: json.loads((release / "report.json").read_text())["checks"]  # noqa: E731
    known = lambda: next(c["text"] for c in count() if c["id"] == "impossible-values")  # noqa: E731
    was = known()
    edit(latest(release, "national"), lambda rows: rows[:-1] + [{**rows[-1], field: 99999}])
    fetch_neso.write_manifest(release, dt.datetime.now(UTC))
    assert failures(release, capsys)[0] == 0
    assert known() != was and "99,999" in known()


def test_the_commit_message_says_how_far_the_data_goes():
    was = {"data_to": "2026-12-19T18:00:00Z", "tables": {"national": {"rows": 100}, "regional": {"rows": 1800}}}
    now = {**was, "tables": {"national": {"rows": 100}, "regional": {"rows": 1818}}}
    assert check_ds001.headline(was, None) == "DS-001: data to 2026-12-19 18:00 UTC (NESO, CC BY 4.0)"
    assert check_ds001.headline(was, was) == "DS-001: checked, nothing new from NESO since 2026-12-19 18:00 UTC"
    assert check_ds001.headline(now, was) == "DS-001: 18 missing rows filled, nothing new from NESO since 2026-12-19 18:00 UTC"


# ---------- the datasheet only says what the files support ----------

def synthetic(evening, until):
    """A national table where late morning is always 100 g and the evening is whatever the test says."""
    con = duckdb.connect()
    con.execute(f"""
        CREATE TABLE national AS
        SELECT t AS "from", CASE WHEN hour(t) BETWEEN 16 AND 19 THEN {evening} ELSE 100 END AS intensity_actual
        FROM   (SELECT unnest(range(TIMESTAMP '2018-05-11', TIMESTAMP '{until}', INTERVAL 30 MINUTE)) AS t)""")
    return con


def claim(name):
    return next(c for c in tomllib.loads(check_ds001.TESTS.read_text())["claim"] if c["id"] == name)


@pytest.mark.parametrize("evening, status", [
    ("100 + 6 * (year(t) - 2018)", "holds"),  # the gap grows every year
    ("120", "fails"),                         # a gap, but the same one every year
    ("100", "fails"),                         # no gap at all
])
def test_a_claim_that_stops_being_true_says_so(evening, status):
    assert check_ds001.run_claim(synthetic(evening, "2026-12-19"), claim("timing"))["status"] == status


@pytest.mark.parametrize("until", ["2026-12-19", "2027-01-01", "2027-01-02", "2028-03-01"])
@pytest.mark.parametrize("name", ["timing", "cleaner-then-flat"])
def test_every_point_on_the_chart_ends_on_the_same_date(name, until):
    """Counting back in 365-day steps drifts at leap years: around New Year the chart would have shown 2024 twice."""
    ends = [r["year_to"] for r in check_ds001.run_claim(synthetic("150", until), claim(name))["rows"]]
    assert [d.year for d in ends] == list(range(ends[0].year, ends[-1].year + 1))
    assert len({(d.month, min(d.day, 28)) for d in ends}) == 1


def test_datasheets_have_no_placeholders():
    for f in (ROOT / "src/content/datasheets").glob("*.json"):
        assert not re.findall(r"\[[^\]\"]{1,40}\](?!\()", " ".join(strings(json.loads(f.read_text())))), f.name


def strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        yield from (s for v in value.values() for s in strings(v))
    elif isinstance(value, list):
        yield from (s for v in value for s in strings(v))


@pytest.mark.parametrize("sheet, tables", [("ds-001", ("national", "regional", "revisions")), ("ds-002", ("south_wales",))])
def test_the_pinout_matches_the_files(sheet, tables):
    """Every column on the datasheet exists in a file, and every column in a file is on the datasheet."""
    described = " ".join(f["field"] for f in json.loads((ROOT / f"src/content/datasheets/{sheet}.json").read_text())["schema"])
    names = set(re.findall(r"[a-z_]+", described))
    if "…" in described:  # "mix_biomass … mix_wind"
        names |= {n for n, _ in fetch_neso.MIX}
    held = {c for t in tables for f in RELEASE.glob(check_ds001.TABLES[t]) for c in pq.read_schema(f).names}
    assert names == held
