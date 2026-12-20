#!/usr/bin/env python3
"""Create a Model run (+ its 9 Risk information entries) on the Pacific Disaster API
for each run folder given. Mirrors how the existing Wati runs are built.

  PARTNER_API_TOKEN=<token> python3 push_runs.py --dry-run outputs/2026111700_Xavier_20261117T000000Z
  PARTNER_API_TOKEN=<token> python3 push_runs.py outputs/2026111700_Xavier_20261117T000000Z

Uses curl for every request (the server blocks Python's own HTTP client).
Tokens expire after 2 days. COUNTRY_ID defaults to 3 (CK).

DATA SEPARATION: REF is one regional model, so its exposure files mix every country the storm touches.
Each country gets its OWN model run + entries holding only that country's rows (filtered before upload, failing
closed: a row or feature that cannot be tied to the country is dropped). The home country's name style (COUNTRY_ID, default
3 = Cook Islands) keeps the plain run name "Rapid Exposure Forecast - TC <name> <stamp>"; any other country's run is
named "... (<country>)". A country gets a run ONLY if it is in PUBLISH_COUNTRIES (default "3,5") AND the storm has rows
there. A storm that affects no published country uploads nothing. Countries not listed are withheld and never leave
this machine. Exit code is 1 if any upload step failed.
The hazard files (track, wind swaths, track distance) are not country data and go into every run whole.

REPAIR: running it again is safe and finishes unfinished work, country by country. A run that has fewer than all
its entries (an earlier upload stopped partway) gets the missing ones; a run that is not in its event is added.
Runs that are complete and linked are left alone.
  --create-events   create the cyclone's event for a country that has none (or CREATE_EVENTS=1)
  --link-only       for runs already on the server, only (re)do the event linking
"""
import csv, json, os, re, shutil, subprocess, sys, tempfile

P = os.environ.get("PARTNER_API_URL", "https://pacific-disaster-api.spc.int/partner_api/v1")
TOKEN = os.environ.get("PARTNER_API_TOKEN", "")
COUNTRY = int(os.environ.get("COUNTRY_ID", "3"))  # 3 = CK on the Pacific Disaster API
MODEL_ID = 2                                      # Rapid Exposure Forecast
PUBLISH = [int(x) for x in os.environ.get("PUBLISH_COUNTRIES", "3,5").split(",") if x.strip()]
FAILS = []   # every failed upload step is recorded here; the exit code reflects it
# file -> (title suffix, risk_category); categories copied from the Wati runs
FILES = [
    ("cyclone-track.geojson", "cyclone track", None),
    ("exposure-by-cluster.geojson", "exposure by cluster", 3),
    ("regional-impacts.geojson", "regional impacts", 7),
    ("regional-summary.csv", "regional summary", 9),
    ("total-by-track-distance.csv", "total by track distance", None),
    ("total-by-windspeed.csv", "total by windspeed", None),
    ("total-exposed-by-country.csv", "total exposed by country", None),
    ("track-distance.geojson", "track distance", None),
    ("wind-swaths.geojson", "wind swaths", None),
]

dry = False
create_events = False
link_only = False
COUNTRY_BY_NAME = {}
NAME_BY_ID = {}
_events = None


def curl(args):
    out = subprocess.run(["curl", "-s", "-m", "300", "-w", "\n%{http_code}"] + args,
                         capture_output=True, text=True).stdout
    body, code = out.rsplit("\n", 1)
    return int(code), body


def get(url):
    code, body = curl([url])
    if code != 200:
        sys.exit(f"GET {url} failed: HTTP {code}")
    return json.loads(body)


def auth():
    return ["-H", f"Authorization: Token {TOKEN}"]


def as_list(r):
    return r.get("results", r) if isinstance(r, dict) else r


def country_id(name):
    n = name.strip().lower()
    for k, v in COUNTRY_BY_NAME.items():
        if n == k or n.startswith(k) or k.startswith(n):
            return v
    return None


def folder_countries(folder):
    """{country id: number of rows} for the countries in the run's regional-summary.csv, or None when the file
    cannot be read. A storm that exposes no one gives a file with only its header: {} and no error."""
    counts = {}
    try:
        with open(f"{folder}/regional-summary.csv", encoding="utf-8-sig") as f:
            for row in csv.DictReader(f):
                cid = country_id(row.get("Country", ""))
                if cid:
                    counts[cid] = counts.get(cid, 0) + 1
                else:
                    print(f"   (country '{row.get('Country') or ''}' is not on the API's country list, ignored)")
                    counts[None] = counts.get(None, 0) + 1
    except OSError:
        return None
    return counts


# files whose rows/features are per country (everything else is hazard-only)
FILTERED = {"exposure-by-cluster.geojson", "regional-impacts.geojson", "regional-summary.csv",
            "total-by-track-distance.csv", "total-by-windspeed.csv", "total-exposed-by-country.csv"}


def filter_file(src, dst, name, keep):
    """write only the rows/features of country id `keep`; returns (kept, dropped). Fails closed."""
    if name.endswith(".csv"):
        with open(src, encoding="utf-8-sig", newline="") as f:
            rd = csv.DictReader(f); cols = rd.fieldnames or []; rows = list(rd)
        col = "Country" if "Country" in cols else ("Region" if name == "total-exposed-by-country.csv" else None)
        if col is None:
            sys.exit(f"{name}: no Country column, refusing to upload it")
        out = [r for r in rows if country_id(r.get(col) or "") == keep]
        with open(dst, "w", encoding="utf-8-sig", newline="") as f:
            w = csv.DictWriter(f, fieldnames=cols); w.writeheader(); w.writerows(out)
        return len(out), len(rows) - len(out)
    with open(src, encoding="utf-8") as f:
        d = json.load(f)
    feats = d.get("features", [])

    def fcountry(ft):
        p = ft.get("properties") or {}
        for k in ("Country", "Region.Country", "country"):
            if k in p:
                return country_id(str(p[k] or ""))
        return None
    out = [ft for ft in feats if fcountry(ft) == keep]
    d["features"] = out
    with open(dst, "w", encoding="utf-8") as f:
        json.dump(d, f)
    return len(out), len(feats) - len(out)


def make_upload_set(folder, keep, tmp):
    """copy the files to upload into tmp, filtering the per-country ones; returns {file: path}, report lines"""
    paths, report = {}, []
    for fname, _, _ in FILES:
        src = f"{folder}/{fname}"
        if fname in FILTERED:
            dst = f"{tmp}/{fname}"
            kept, dropped = filter_file(src, dst, fname, keep)
            report.append(f"{fname}: kept {kept}, withheld {dropped}")
            paths[fname] = dst
        else:
            paths[fname] = src
    return paths, report


def events():
    """the API's events, read once and re-read after any change to them"""
    global _events
    if _events is None:
        _events = as_list(get(f"{P}/event/?format=json&page_size=100"))
    return _events


def link_events(run_id, cyc, issued, cids):
    """add the run to the cyclone's event in each affected country (matched by name + country)"""
    global _events
    for cid in cids:
        cname = NAME_BY_ID.get(cid, cid)
        # only REF (forecast, type 1) events: a post-disaster (type 3, PDIE) event of the same storm must never take REF runs
        match = [e for e in events() if cyc.lower() in e["title"].lower() and e["country"] == cid
                 and e.get("event_type", 1) == 1]
        if match:
            ev = match[0]
            if run_id in ev["model_runs"]:
                print(f"   run {run_id} already in event {ev['id']} '{ev['title']}' ({cname})"); continue
            if dry:
                print(f"   would add run {run_id} to event {ev['id']} '{ev['title']}' ({cname})"); continue
            c, b = curl(auth() + ["-H", "Content-Type: application/json", "-X", "PATCH",
                                  "-d", json.dumps({"model_runs": sorted(set(ev["model_runs"]) | {run_id})}),
                                  f"{P}/event/{ev['id']}/"])
            _events = None
            print(f"   added run {run_id} to event {ev['id']} '{ev['title']}' ({cname}): HTTP {c}")
            if c != 200: FAILS.append(f"event {ev['id']} PATCH {c}")
        elif create_events:
            if dry:
                print(f"   would create event 'Tropical Cyclone {cyc}' for {cname} with run {run_id}"); continue
            c, b = curl(auth() + ["-H", "Content-Type: application/json", "-X", "POST",
                                  "-d", json.dumps({"title": f"Tropical Cyclone {cyc}", "event_datetime": issued,
                                                    "event_type": 1, "country": cid, "model_runs": [run_id]}),
                                  f"{P}/event/"])
            _events = None
            print(f"   created event 'Tropical Cyclone {cyc}' for {cname} with run {run_id}: HTTP {c}"
                  + ("" if c == 201 else f" {b[:200]}"))
            if c != 201: FAILS.append(f"event create {c}")
        else:
            print(f"   no event for {cyc} in {cname}: re-run with --create-events, or create one and add run {run_id}")


def entry_title(cyc, stamp, label, tsuffix):
    return f"TC {cyc} {stamp} - {label}{tsuffix}"


def upload_entries(run_id, cyc, stamp, tsuffix, entry_country, upload_paths, only_labels=None):
    """upload the run's entries (all, or just `only_labels`); returns the ids of those created"""
    ids = []
    for fname, label, cat in FILES:
        if only_labels is not None and label not in only_labels:
            continue
        args = auth() + ["-F", f"title={entry_title(cyc, stamp, label, tsuffix)}", "-F", f"country={entry_country}",
                         "-F", f"model_run={run_id}"]
        if cat:
            args += ["-F", f"risk_category={cat}"]
        args += ["-F", f"upload=@{upload_paths[fname]}", f"{P}/risk_information/"]
        c, b = curl(args)
        print(f"   {fname}: HTTP {c}" + ("" if c == 201 else f" {b[:200]}"))
        if c == 201:
            ids.append(json.loads(b)["id"])
        else:
            FAILS.append(f"entry {fname} {c}")
    return ids


def link_risks(run_id, risk_ids):
    """the run's own risks list is separate from each entry's model_run: set it so the dashboard shows them"""
    c, b = curl(auth() + ["-H", "Content-Type: application/json", "-X", "PATCH",
                          "-d", json.dumps({"risks": sorted(set(risk_ids))}), f"{P}/model_run/{run_id}/"])
    print(f"   linked {len(set(risk_ids))} risks to run {run_id}: HTTP {c}")
    if c != 200 or len(set(risk_ids)) != len(FILES):
        FAILS.append(f"run {run_id} risks link {c} ({len(set(risk_ids))}/{len(FILES)})")


def create_run(folder, base, cyc, stamp, run_name, t, entry_country, upload_paths, cids, tsuffix=""):
    body = json.dumps({"name": run_name, "model_run_time": t["issued_time"],
                       "model_run_completed": True, "tc_track": t["id"], "models": [MODEL_ID]})
    code, resp = curl(auth() + ["-H", "Content-Type: application/json", "-X", "POST", "-d", body, f"{P}/model_run/"])
    if code != 201:
        print(f"{base}: model run refused HTTP {code} {resp[:300]}"); FAILS.append(f"model run {code}"); return
    run_id = json.loads(resp)["id"]
    print(f"{base}: model run {run_id} created ({run_name}, track {t['id']})")
    risk_ids = upload_entries(run_id, cyc, stamp, tsuffix, entry_country, upload_paths)
    link_risks(run_id, risk_ids)
    link_events(run_id, cyc, t["issued_time"], cids)


def missing_labels(have_titles, cyc, stamp, tsuffix):
    """the labels of the entries a run should have but does not, given the titles it has"""
    have = set(have_titles)
    return [label for _, label, _ in FILES if entry_title(cyc, stamp, label, tsuffix) not in have]


def complete_run(run, tag, cyc, stamp, tsuffix, entry_country, upload_paths):
    """an earlier upload stopped partway: upload the entries the run lacks and link them all"""
    have_ids = list(run["risks"])
    titles = [get(f"{P}/risk_information/{rid}/?format=json")["title"] for rid in have_ids]
    lacking = missing_labels(titles, cyc, stamp, tsuffix)
    if not lacking:
        return
    print(f"{tag}: run {run['id']} has {len(have_ids)} of {len(FILES)} entries; completing: {', '.join(lacking)}")
    if dry:
        print(f"   would upload {len(lacking)} entries"); return
    new_ids = upload_entries(run["id"], cyc, stamp, tsuffix, entry_country, upload_paths, only_labels=set(lacking))
    link_risks(run["id"], have_ids + new_ids)


def process_folder(folder, tracks, existing):
    folder = folder.rstrip("/")
    base = os.path.basename(folder)
    name = re.sub(r"_\d{8}T\d{6}Z$", "", base)          # 2026111700_Xavier
    t = tracks.get(name)
    if not t:
        print(f"{base}: no SPC track named {name}, skipped"); return
    stamp, cyc = name.split("_", 1)
    base_run = f"Rapid Exposure Forecast - TC {cyc} {stamp}"
    counts = folder_countries(folder)
    missing = [f for f, _, _ in FILES if not os.path.isfile(f"{folder}/{f}")]
    if missing and not link_only:
        print(f"{base}: missing {missing}, skipped"); FAILS.append(f"{base} missing files"); return
    if counts is None or (counts and set(counts) == {None}):
        # unreadable, or rows but none with a known country: a fault to look at, not a storm that missed everyone
        print(f"{base}: regional-summary.csv is unreadable or has rows with no recognisable country, nothing uploaded")
        FAILS.append(f"{base} no countries"); return
    counts.pop(None, None)                                   # the odd unknown row is reported above and ignored
    targets = [c for c in PUBLISH if counts.get(c)]
    withheld = ", ".join(f"{NAME_BY_ID.get(c, c)} ({n} rows)" for c, n in sorted(counts.items()) if c not in targets)
    if not targets:
        print(f"{base}: the storm affects no published country, nothing to upload"
              + (f" (withheld: {withheld})" if withheld else ""))
        return
    for cid in targets:
        cname = str(NAME_BY_ID.get(cid, cid))
        run_name = base_run if cid == COUNTRY else f"{base_run} ({cname})"
        tsuffix = "" if cid == COUNTRY else f" ({cname})"
        tag = f"{base} [{cname}]"
        run = existing.get(run_name)
        if run and link_only:
            print(f"{tag}: run {run['id']} already on the server; linking its event")
            link_events(run["id"], cyc, t["issued_time"], [cid])
            continue
        if not run and link_only:
            print(f"{tag}: not on the server, skipped (--link-only)"); continue
        tmp = tempfile.mkdtemp(prefix="ref_upload_")
        try:
            upload_paths, report = make_upload_set(folder, cid, tmp)
            if run:
                if len(run["risks"]) < len(FILES):
                    complete_run(run, tag, cyc, stamp, tsuffix, cid, upload_paths)
                else:
                    print(f"{tag}: '{run_name}' is on the server with all {len(FILES)} entries")
                link_events(run["id"], cyc, t["issued_time"], [cid])    # also repairs a missed event link
                continue
            if dry:
                print(f"{tag}: would create model run '{run_name}' (track {t['id']}) + {len(FILES)} risk entries")
                for line in report: print(f"   {line}")
                link_events(0, cyc, t["issued_time"], [cid])
                continue
            for line in report: print(f"   {line}")
            create_run(folder, base, cyc, stamp, run_name, t, cid, upload_paths, [cid], tsuffix)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
    if withheld:
        print(f"{base}: withheld (not in PUBLISH_COUNTRIES): {withheld}")


def run(folders):
    """read the API's reference data once, then process each folder; returns the exit code"""
    countries = as_list(get(f"{P}/country/?format=json"))
    COUNTRY_BY_NAME.clear(); COUNTRY_BY_NAME.update({c["long_name"].strip().lower(): c["id"] for c in countries})
    NAME_BY_ID.clear(); NAME_BY_ID.update({c["id"]: c["long_name"].strip() for c in countries})
    tracks = {t["cyclone_name"]: t for t in as_list(get(f"{P}/cyclone_track/?format=json"))}
    existing = {r["name"]: r for r in get(f"{P}/model_run/?format=json")}
    for folder in folders:
        process_folder(folder, tracks, existing)
    return 1 if FAILS else 0


def main():
    global dry, create_events, link_only
    dry = "--dry-run" in sys.argv
    create_events = "--create-events" in sys.argv or os.environ.get("CREATE_EVENTS") == "1"
    link_only = "--link-only" in sys.argv
    folders = [a for a in sys.argv[1:] if not a.startswith("--")]
    if not folders:
        sys.exit(__doc__)
    if not TOKEN and not dry:
        sys.exit("PARTNER_API_TOKEN is not set")
    sys.exit(run(folders))


if __name__ == "__main__":
    main()
