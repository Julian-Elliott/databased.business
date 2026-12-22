#!/usr/bin/env python3
"""DS-001 pipeline: list every national value NESO changed after DS-001 first published it.

NESO's API only serves its latest figure. Each DS-001 release is a git commit, so the earlier figures survive in
this repository's history. This compares each release with the one before it and writes revisions.parquet, one
row per change. fetch_neso.py calls update() on every run; delete the file to rebuild it from the start.
"""
import datetime as dt, io, pathlib, subprocess
import pyarrow as pa, pyarrow.parquet as pq

UTC = dt.timezone.utc
FIELDS = ("intensity_forecast", "intensity_actual")
STAMP = pa.timestamp("s", tz="UTC")
SCHEMA = pa.schema([
    ("from", STAMP), ("field", pa.string()), ("before", pa.int32()), ("before_seen", STAMP), ("after", pa.int32()), ("after_seen", STAMP),
])


def git(root, *args):
    return subprocess.run(["git", "-C", str(root), *args], capture_output=True, check=True).stdout


def commit_time(root, sha):
    return dt.datetime.fromisoformat(git(root, "show", "-s", "--format=%aI", sha).decode().strip()).astimezone(UTC)


def published(root, sha, folder):
    """{file name: blob id} for the national partitions in one release."""
    lines = git(root, "ls-tree", sha, f"{folder}/").decode().splitlines()
    return {line.split("\t")[1].rsplit("/", 1)[-1]: line.split()[2] for line in lines}


def changed_since_release(out, kind):
    """The partitions of one kind that differ from the last commit: the old ones' contents, and the new ones' paths.

    Returns None if there's no commit to compare with.
    """
    out = pathlib.Path(out).resolve()
    try:
        root = pathlib.Path(git(out, "rev-parse", "--show-toplevel").decode().strip())
        old = published(root, "HEAD", (out / kind).relative_to(root).as_posix())
    except subprocess.CalledProcessError:
        return None
    new = {f.name: git(root, "hash-object", str(f)).decode().strip() for f in (out / kind).glob("*.parquet")}
    changed = {name for name in old.keys() | new.keys() if old.get(name) != new.get(name)}
    return [git(root, "cat-file", "blob", old[n]) for n in changed & old.keys()], [out / kind / n for n in changed & new.keys()]


def rows_in(data):
    return {r["from"]: r for r in pq.read_table(io.BytesIO(data), columns=["from", *FIELDS]).to_pylist()}


def changes(before, before_seen, after, after_seen):
    """Values present in both releases that differ. A blank being filled in is not a revision."""
    return [{"from": t, "field": f, "before": before[t][f], "before_seen": before_seen, "after": after[t][f], "after_seen": after_seen}
            for t in sorted(before.keys() & after.keys()) for f in FIELDS
            if before[t][f] is not None and after[t][f] is not None and before[t][f] != after[t][f]]


def compare(old, new, load_old, load_new):
    """Rows of the files that differ between two releases, before and after."""
    before, after = {}, {}
    for name in old.keys() | new.keys():
        if old.get(name) != new.get(name):
            before |= rows_in(load_old(name)) if name in old else {}
            after |= rows_in(load_new(name)) if name in new else {}
    return before, after


def update(out, now):
    out = pathlib.Path(out).resolve()
    path = out / "revisions.parquet"
    try:
        root = pathlib.Path(git(out, "rev-parse", "--show-toplevel").decode().strip())
        folder = (out / "national").relative_to(root).as_posix()
        releases = git(root, "log", "--first-parent", "--reverse", "--format=%H", "--", folder).decode().split()
    except subprocess.CalledProcessError:
        return None  # no repository, or nothing committed yet, so there's no history to compare
    if not releases:
        return None

    rows, start = [], 0
    if path.exists():
        table = pq.read_table(path)
        state = {k.decode(): v.decode() for k, v in (table.schema.metadata or {}).items()}
        through = state.get("through", "")
        if through not in releases:
            raise RuntimeError(f"release {through or '?'} isn't in the git history: check out the full history (fetch-depth: 0)")
        start = releases.index(through)
        rows = table.to_pylist()[:int(state["settled"])]  # the rest came from a build not yet released: redone below

    blob = lambda files: lambda name: git(root, "cat-file", "blob", files[name])  # noqa: E731
    seen = {sha: (commit_time(root, sha), published(root, sha, folder)) for sha in releases[start:]}
    for a, b in zip(releases[start:], releases[start + 1:]):
        (ta, fa), (tb, fb) = seen[a], seen[b]
        before, after = compare(fa, fb, blob(fa), blob(fb))
        rows += changes(before, ta, after, tb)

    settled = len(rows)

    # and the files just built, against the last release
    ta, fa = seen[releases[-1]]
    built = {f.name: git(root, "hash-object", str(f)).decode().strip() for f in (out / "national").glob("*.parquet")}
    before, after = compare(fa, built, blob(fa), lambda name: (out / "national" / name).read_bytes())
    rows += changes(before, ta, after, now.replace(microsecond=0))

    table = pa.Table.from_pylist(rows, schema=SCHEMA.with_metadata({"through": releases[-1], "settled": str(settled)}))
    if not (path.exists() and pq.read_table(path).equals(table, check_metadata=True)):
        pq.write_table(table, path, compression="zstd")
    return len(rows)


if __name__ == "__main__":
    print(update("public/data/ds001", dt.datetime.now(UTC)), "revisions")
