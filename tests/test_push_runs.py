"""Three-country end-to-end test of push_runs.py against a fake Pacific Disaster API.

Nothing here talks to the network or needs the outputs/ folders: the run folders are written into a temp
directory, and the fake API records every request and keeps its state between pushes, so a second push sees
what the first left behind (an interrupted upload, a missing event link, ...).

  python3 -m unittest discover -s tests -v
"""
import csv
import io
import json
import os
import contextlib
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
with open(os.path.join(ROOT, "push_runs.py"), encoding="utf-8") as _f:
    SOURCE = _f.read()

COUNTRIES = [{"id": 3, "long_name": "Cook Island"}, {"id": 4, "long_name": "Tonga"},
             {"id": 5, "long_name": "Samoa"}, {"id": 2, "long_name": "Vanuatu"}]
NAMES = {3: "Cook Islands", 4: "Tonga", 5: "Samoa", 2: "Vanuatu"}
FILES = ["cyclone-track.geojson", "exposure-by-cluster.geojson", "regional-impacts.geojson",
         "regional-summary.csv", "total-by-track-distance.csv", "total-by-windspeed.csv",
         "total-exposed-by-country.csv", "track-distance.geojson", "wind-swaths.geojson"]


def write_run_folder(parent, stamp, rows_by_country):
    """A REF run folder (2026111612_Xavier_20261116T120000Z) with `n` rows per country in every country file."""
    folder = os.path.join(parent, f"{stamp}_Xavier_{stamp[:8]}T{stamp[8:]}0000Z")
    os.makedirs(folder)
    hazard = {"type": "FeatureCollection", "features": [
        {"type": "Feature", "properties": {"Danger": "Gale"}, "geometry": {"type": "Point", "coordinates": [-165, -12]}}]}
    def write_json(name, data):
        with open(os.path.join(folder, name), "w") as f:
            json.dump(data, f)

    for name in ("cyclone-track.geojson", "track-distance.geojson", "wind-swaths.geojson"):
        write_json(name, hazard)
    cluster, impacts = [], []
    for cid, n in rows_by_country.items():
        for i in range(n):
            cluster.append({"type": "Feature", "properties": {"Country": NAMES[cid], "Region": f"R{i}"},
                            "geometry": {"type": "Point", "coordinates": [-165, -12]}})
            impacts.append({"type": "Feature", "properties": {"Region.Country": NAMES[cid], "Region.Region": f"R{i}"},
                            "geometry": {"type": "Point", "coordinates": [-165, -12]}})
    write_json("exposure-by-cluster.geojson", {"type": "FeatureCollection", "features": cluster})
    write_json("regional-impacts.geojson", {"type": "FeatureCollection", "features": impacts})

    def write_csv(name, header, rows):
        with open(os.path.join(folder, name), "w", encoding="utf-8-sig", newline="") as f:
            w = csv.writer(f); w.writerow(header); w.writerows(rows)

    per = lambda: [(NAMES[cid], i) for cid, n in rows_by_country.items() for i in range(n)]
    write_csv("regional-summary.csv", ["Country", "Region"], [[c, f"R{i}"] for c, i in per()])
    write_csv("total-by-track-distance.csv", ["Track_distance", "km", "Country"], [["a", 1, c] for c, _ in per()])
    write_csv("total-by-windspeed.csv", ["WindSpeed", "Danger", "Country"], [[1, "Gale", c] for c, _ in per()])
    write_csv("total-exposed-by-country.csv", ["Region", "Overall_Winds"], [[NAMES[cid], "Gale"] for cid in rows_by_country])
    return folder


class FakeApi:
    """Just enough of the Pacific Disaster API for push_runs.py; state persists between pushes."""

    def __init__(self, stamps):
        self.tracks = [{"id": 228 + i, "cyclone_name": f"{s}_Xavier",
                        "issued_time": f"{s[:4]}-{s[4:6]}-{s[6:8]}T{s[8:]}:00:00Z"} for i, s in enumerate(stamps)]
        self.runs, self.risks, self.events, self.entries = [], {}, [], []
        self.next_id = 100
        self.fail_titles = set()      # an entry whose title contains one of these is refused with HTTP 500
        self.writes = []

    def _id(self):
        self.next_id += 1
        return self.next_id

    def get(self, url):
        if "/country/" in url: return COUNTRIES
        if "/cyclone_track/" in url: return self.tracks
        if "/model_run/" in url: return json.loads(json.dumps(self.runs))
        if "/event/" in url: return {"results": json.loads(json.dumps(self.events))}
        if "/risk_information/" in url:
            rid = int(url.split("/risk_information/")[1].split("/")[0])
            return {"id": rid, "title": self.risks[rid]["title"]}
        raise AssertionError(f"unexpected GET {url}")

    def curl(self, args):
        joined = " ".join(args)
        body = lambda: json.loads(args[args.index("-d") + 1])
        if "-X PATCH" in joined and "/model_run/" in joined:
            run = next(r for r in self.runs if r["id"] == int(joined.split("/model_run/")[1].split("/")[0]))
            run["risks"] = body()["risks"]; self.writes.append("PATCH run"); return 200, "{}"
        if "-X PATCH" in joined and "/event/" in joined:
            ev = next(e for e in self.events if e["id"] == int(joined.split("/event/")[1].split("/")[0]))
            ev["model_runs"] = body()["model_runs"]; self.writes.append("PATCH event"); return 200, "{}"
        if "-X POST" in joined and joined.rstrip().endswith("/model_run/"):
            run = {"id": self._id(), "name": body()["name"], "risks": []}
            self.runs.append(run); self.writes.append("POST run"); return 201, json.dumps({"id": run["id"]})
        if "-X POST" in joined and joined.rstrip().endswith("/event/"):
            b = body(); self.events.append({"id": self._id(), "title": b["title"], "country": b["country"],
                                            "model_runs": b["model_runs"]})
            self.writes.append("POST event"); return 201, "{}"
        if "/risk_information/" in joined:
            field = lambda k: next(a[len(k) + 1:] for a in args if a.startswith(k + "="))
            title = field("title")
            if any(t in title for t in self.fail_titles): return 500, "refused"
            path = field("upload")[1:]                       # "@/tmp/.../file"
            rid = self._id()
            with open(path, encoding="utf-8-sig") as f:
                content = f.read()
            self.risks[rid] = {"title": title, "country": int(field("country")), "model_run": int(field("model_run")),
                               "content": content}
            self.entries.append(rid); self.writes.append("POST entry")
            return 201, json.dumps({"id": rid})
        raise AssertionError(f"unexpected request {joined}")

    def push(self, folders, publish="3,4,5", create_events=True):
        os.environ["PUBLISH_COUNTRIES"] = publish
        g = {"__name__": "push_runs_under_test"}
        exec(compile(SOURCE, "push_runs.py", "exec"), g)
        g.update(get=self.get, curl=self.curl, TOKEN="x", create_events=create_events)
        self.writes.clear()
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = g["run"](folders)
        return rc, out.getvalue()

    def run_named(self, fragment):
        return next(r for r in self.runs if fragment in r["name"])

    def entries_of(self, run):
        return [self.risks[rid] for rid in run["risks"]]


class ThreeCountryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.folder = write_run_folder(self.tmp.name, "2026111612", {3: 3, 5: 2, 4: 2})
        self.api = FakeApi(["2026111612"])

    def test_each_country_gets_its_own_run_with_only_its_own_rows(self):
        rc, _ = self.api.push([self.folder])
        self.assertEqual(rc, 0)
        self.assertEqual(len(self.api.runs), 3)
        for fragment, country_id, others in (("TC Xavier 2026111612", 3, ("Samoa", "Tonga")),
                                             ("(Samoa)", 5, ("Cook Islands", "Tonga")),
                                             ("(Tonga)", 4, ("Cook Islands", "Samoa"))):
            run = self.api.run_named(fragment) if fragment != "TC Xavier 2026111612" else self.api.runs[0]
            entries = self.api.entries_of(run)
            self.assertEqual(len(entries), 9, run["name"])
            self.assertEqual({e["country"] for e in entries}, {country_id})
            for e in entries:                                   # nothing of another country in any file
                for other in others:
                    self.assertNotIn(other, e["content"], f"{run['name']} / {e['title']}")
        # and each run sits in its own country's event
        self.assertEqual({e["country"] for e in self.api.events}, {3, 4, 5})
        for ev in self.api.events:
            self.assertEqual(len(ev["model_runs"]), 1)

    def test_a_push_that_is_already_complete_writes_nothing(self):
        self.api.push([self.folder])
        rc, out = self.api.push([self.folder])
        self.assertEqual(rc, 0)
        self.assertEqual(self.api.writes, [])
        self.assertIn("all 9 entries", out)

    def test_an_interrupted_upload_is_finished_by_the_next_push_and_then_left_alone(self):
        self.api.fail_titles = {" - wind swaths (Samoa)", " - track distance (Samoa)"}   # exact: not "total by track distance"
        rc, _ = self.api.push([self.folder])
        self.assertEqual(rc, 1)                                              # the failure is reported
        samoa = self.api.run_named("(Samoa)")
        self.assertEqual(len(samoa["risks"]), 7)                             # stopped short, but the rest is there
        self.api.fail_titles = set()                                        # the retry works
        rc, out = self.api.push([self.folder])
        self.assertEqual(rc, 0)
        self.assertIn("completing", out)
        self.assertEqual(len(self.api.run_named("(Samoa)")["risks"]), 9)
        self.assertEqual(len(self.api.entries_of(self.api.run_named("(Samoa)"))), 9)
        self.assertEqual(len(self.api.runs), 3)                              # no second Samoa run
        rc, _ = self.api.push([self.folder])
        self.assertEqual((rc, self.api.writes), (0, []))

    def test_one_countrys_failure_does_not_hide_the_others_missing_work(self):
        # Tonga's model run is refused outright; Cook Islands and Samoa still get theirs, and the next push
        # creates Tonga's without touching the other two
        original = self.api.curl
        refuse = {"on": True}

        def curl(args):
            joined = " ".join(args)
            if refuse["on"] and "-X POST" in joined and joined.rstrip().endswith("/model_run/") and "(Tonga)" in joined:
                return 500, "refused"
            return original(args)
        self.api.curl = curl
        rc, _ = self.api.push([self.folder])
        self.assertEqual(rc, 1)
        self.assertEqual(sorted(r["name"].split("(")[-1] if "(" in r["name"] else "CK" for r in self.api.runs),
                         ["CK", "Samoa)"])
        refuse["on"] = False
        rc, _ = self.api.push([self.folder])
        self.assertEqual(rc, 0)
        self.assertEqual(len(self.api.runs), 3)

    def test_a_complete_run_that_missed_its_event_is_linked(self):
        self.api.push([self.folder])
        for ev in self.api.events:
            if ev["country"] == 5: ev["model_runs"] = []         # the link was lost
        rc, out = self.api.push([self.folder])
        self.assertEqual(rc, 0)
        self.assertEqual(self.api.writes, ["PATCH event"])
        self.assertEqual(len([e for e in self.api.events if e["country"] == 5 and e["model_runs"]]), 1)

    def test_a_country_with_no_rows_gets_no_run(self):
        only_ck = write_run_folder(self.tmp.name, "2026111700", {3: 2})
        api = FakeApi(["2026111700"])
        rc, _ = api.push([only_ck], publish="2,3,4,5")
        self.assertEqual(rc, 0)
        self.assertEqual([r["name"] for r in api.runs], ["Rapid Exposure Forecast - TC Xavier 2026111700"])
        self.assertEqual({e["country"] for e in api.events}, {3})

    def test_a_storm_that_touches_no_published_country_uploads_nothing(self):
        only_vu = write_run_folder(self.tmp.name, "2026111706", {2: 2})
        api = FakeApi(["2026111706"])
        rc, out = api.push([only_vu], publish="3,4,5")
        self.assertEqual(rc, 0)
        self.assertEqual(api.writes, [])
        self.assertIn("no published country", out)
        self.assertIn("Vanuatu", out)                                   # named as withheld, not uploaded

    def test_a_country_that_is_not_published_never_leaves_the_machine(self):
        rc, out = self.api.push([self.folder], publish="3,5")        # Tonga not allowed
        self.assertEqual(rc, 0)
        self.assertEqual(len(self.api.runs), 2)
        self.assertTrue(all("Tonga" not in e["content"] for e in self.api.risks.values()))
        self.assertIn("withheld", out)

    def test_a_new_advisory_gets_its_own_runs_and_joins_the_existing_events(self):
        second = write_run_folder(self.tmp.name, "2026111618", {3: 3, 5: 2})
        api = FakeApi(["2026111612", "2026111618"])
        api.push([self.folder])
        events_before = len(api.events)
        rc, _ = api.push([self.folder, second])
        self.assertEqual(rc, 0)
        self.assertEqual(len(api.runs), 3 + 2)                         # Cook Islands + Samoa for the new advisory
        self.assertEqual(len(api.events), events_before)               # same events, not new ones
        ck_event = next(e for e in api.events if e["country"] == 3)
        self.assertEqual(len(ck_event["model_runs"]), 2)

    def test_a_storm_that_exposes_no_one_uploads_nothing_and_is_not_a_failure(self):
        empty = write_run_folder(self.tmp.name, "2026122006", {})       # header-only CSVs (a weak depression)
        api = FakeApi(["2026122006"])
        rc, out = api.push([empty])
        self.assertEqual(rc, 0)
        self.assertEqual(api.writes, [])
        self.assertIn("no published country", out)

    def test_rows_that_are_all_of_unknown_countries_are_a_failure(self):
        odd = write_run_folder(self.tmp.name, "2026122012", {})
        with open(os.path.join(odd, "regional-summary.csv"), "a", encoding="utf-8") as f:
            f.write("Atlantis,R9\n")
        api = FakeApi(["2026122012"])
        rc, out = api.push([odd])
        self.assertEqual(rc, 1)
        self.assertEqual(api.writes, [])
        self.assertIn("no recognisable country", out)

    def test_an_unreadable_summary_is_a_failure_not_a_silent_skip(self):
        os.remove(os.path.join(self.folder, "regional-summary.csv"))
        rc, out = self.api.push([self.folder])
        self.assertEqual(rc, 1)
        self.assertEqual(self.api.writes, [])


if __name__ == "__main__":
    unittest.main()
