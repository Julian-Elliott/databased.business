"""A stand-in for NESO's API that copies the behaviour the pipeline has to survive.

Copied from the real one, checked on 21 December 2026:
  - a response includes the half-hour just before the start of the request
  - a regional request that crosses New Year stops at 31 December 23:00, with no error
  - a request starting at 1 January 00:00 also returns 31 December 23:30
  - half-hours NESO has lost come back as nothing at all
  - the estimated actual can change until the half-hour is about a day old
"""
import datetime as dt, re

UTC = dt.timezone.utc
HALF_HOUR = dt.timedelta(minutes=30)
FUELS = ["biomass", "coal", "imports", "gas", "nuclear", "other", "hydro", "solar", "wind"]


class FakeNESO:
    def __init__(self):
        self.now = None
        self.stops_at = None      # an outage: nothing at or after this moment
        self.lost = set()         # (kind, half-hour) that NESO doesn't have
        self.no_actual = set()    # half-hours NESO never scored
        self.calls = 0

    @staticmethod
    def level(t):
        return 100 + (t.hour * 7 + t.day) % 90

    def actual(self, t):
        if t in self.no_actual:
            return None
        provisional = self.now - t < dt.timedelta(hours=24)
        return self.level(t) + (1 if provisional and t.hour % 2 else 0)

    def periods(self, kind, a, b):
        t = a - HALF_HOUR
        while t < b:
            crosses = kind == "regional" and (t + HALF_HOUR).year > a.year
            stopped = self.stops_at and t >= self.stops_at
            if not crosses and not stopped and t < self.now and (kind, t) not in self.lost:
                yield t
            t += HALF_HOUR

    def get(self, url, tries=5):
        self.calls += 1
        kind = "regional" if "/regional/" in url else "national"
        a, b = (dt.datetime.strptime(s, "%Y-%m-%dT%H:%MZ").replace(tzinfo=UTC) for s in re.findall(r"\d{4}-\d\d-\d\dT\d\d:\d\dZ", url))
        assert b - a <= dt.timedelta(days=14 if kind == "national" else 7), "NESO rejects longer requests"
        data = []
        for t in self.periods(kind, a, b):
            p = {"from": f"{t:%Y-%m-%dT%H:%MZ}", "to": f"{t + HALF_HOUR:%Y-%m-%dT%H:%MZ}"}
            if kind == "national":
                p["intensity"] = {"forecast": self.level(t) + 5, "actual": self.actual(t), "index": "moderate"}
            else:
                p["regions"] = [{"regionid": i, "shortname": f"Region {i}", "dnoregion": f"Operator {i}",
                                 "intensity": {"forecast": self.level(t) + i, "index": "low"},
                                 "generationmix": [{"fuel": f, "perc": 20 if f in ("gas", "wind", "solar", "nuclear", "imports") else 0} for f in FUELS]}
                                for i in range(1, 19)]
            data.append(p)
        return {"data": data}
