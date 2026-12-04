#!/usr/bin/env python3
"""Create a PDIE (post-disaster) Model run + its Risk information entries on the Pacific Disaster API
from a RiskScape Cyclone-PDIE run folder (the unzipped model-run-<id>.zip from the Platform).

  python3 push_pdie.py --dry-run  ~/xavier-pdie-results/model-run-21765 --cyclone Xavier --track 239
  PARTNER_API_TOKEN=<token> python3 push_pdie.py --confirm-publish ~/xavier-pdie-results/model-run-21765 \
        --cyclone Xavier --track 239 [--create-events]

SAFE BY DEFAULT
  * --dry-run reads the API (public GETs) and the run folder, converts and checks every file, prints what WOULD be
    created, and writes NOTHING.
  * Without --dry-run the script still refuses to publish unless --confirm-publish is also given. API reads are
    public, so an upload is a publication.
  * A run is only ever created for Cook Islands (country 3): PDIE was run with country='cook_islands'. Fail closed:
    every area name in the regional table must be a Cook Islands island and every feature must lie inside the Cook
    Islands bounding box, otherwise the script stops and uploads nothing.
  * The run, its title and every entry say PROVISIONAL.
  * Re-running is safe: a run with the same name is never duplicated.

Uses curl for every request (the server blocks Python's own HTTP client).
"""
import csv, json, os, re, shutil, subprocess, sys, tempfile

P = os.environ.get("PARTNER_API_URL", "https://pacific-disaster-api.spc.int/partner_api/v1")
TOKEN = os.environ.get("PARTNER_API_TOKEN", "")
COUNTRY = 3          # Cook Islands on the Pacific Disaster API
MODEL_ID = 3         # "Post Disaster Impact Exposure Assessment"
EVENT_TYPE_REF = 1   # "Tropical Cyclone - REF"  (forecast events: never touched by this script)
EVENT_TYPE_PDIE = 3  # "Tropical Cyclone - PDIE" (post-disaster events, like "Cyclone Meena")
TAG = "PROVISIONAL"

# Cook Islands islands as they appear in the PDIE regional table (admin1 areas)
CK_AREAS = {"aitutaki", "atiu", "mangaia", "manihiki", "mauke", "mitiaro", "motu tou", "nassau",
            "palmerston", "penrhyn", "pukapuka", "rakahanga", "rarotonga", "suwarrow", "takutea", "manuae"}
# generous Cook Islands box (lon, lat), covers the whole group incl. Suwarrow and Palmerston
BBOX = (-166.6, -23.5, -156.4, -7.5)

# 2026 PDIE output file -> (entry label, risk_category as on the Meena PDIE run)
FILES = [
    ("event-loss-building-map.gpkg", "damaged buildings", 1),
    ("event-loss-road-map.gpkg", "damaged roads", 2),
    ("event-loss-table.csv", "national summary", 6),
    ("event-loss-admin1-area-map.gpkg", "regional impacts", 7),
    ("event-loss-admin1-area-table.csv", "regional summary", 9),
]
# in the folder but deliberately NOT uploaded (no matching category on the API, or too big / not needed)
NOT_UPLOADED = {
    "event-loss-admin2-area-table.csv": "no category for admin2 on the API",
    "event-loss-admin2-area-map.gpkg": "no category for admin2 on the API",
    "event-exposure-population-table.csv": "no category for population on the API",
    "event-exposure-population-area-map.gpkg": "no category for population on the API",
    "event-loss-features-map.gpkg": "every feature the model touched; the building and road maps hold the damaged ones",
}

dry = False
FAILS = []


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


def as_list(r):
    return r.get("results", r) if isinstance(r, dict) else r


def auth():
    return ["-H", f"Authorization: Token {TOKEN}"]


def stop(msg):
    sys.exit(f"STOP (nothing uploaded): {msg}")


def coords(geom):
    """every (lon, lat) in a GeoJSON geometry"""
    if not geom:
        return
    t = geom.get("type")
    if t == "GeometryCollection":
        for g in geom.get("geometries", []):
            yield from coords(g)
        return
    def walk(c):
        if c and isinstance(c[0], (int, float)):
            yield c[0], c[1]
        else:
            for x in c:
                yield from walk(x)
    yield from walk(geom.get("coordinates", []))


def check_features(name, feats):
    """fail closed: every feature must have geometry and sit inside the Cook Islands box"""
    lo, la, hi, ha = BBOX
    minx = miny = 1e9; maxx = maxy = -1e9
    for i, ft in enumerate(feats):
        pts = list(coords(ft.get("geometry")))
        if not pts:
            stop(f"{name}: feature {i} has no geometry, cannot verify it is Cook Islands")
        for x, y in pts:
            if not (lo <= x <= hi and la <= y <= ha):
                stop(f"{name}: feature {i} has a point at lon {x:.3f}, lat {y:.3f}, outside the Cook Islands box")
            minx, maxx, miny, maxy = min(minx, x), max(maxx, x), min(miny, y), max(maxy, y)
    return (minx, miny, maxx, maxy) if feats else None


def check_areas(folder):
    """every area in the regional table must be a Cook Islands island"""
    path = f"{folder}/event-loss-admin1-area-table.csv"
    with open(path, encoding="utf-8-sig", newline="") as f:
        rows = list(csv.DictReader(f))
    if not rows or "Area" not in rows[0]:
        stop("event-loss-admin1-area-table.csv has no Area column")
    bad = sorted({r["Area"] for r in rows if r["Area"].strip().lower() not in CK_AREAS})
    if bad:
        stop(f"areas that are not Cook Islands islands: {bad}")
    return len(rows)


def to_geojson(src, dst):
    r = subprocess.run(["ogr2ogr", "-f", "GeoJSON", "-t_srs", "EPSG:4326", dst, src],
                       capture_output=True, text=True)
    if r.returncode != 0 or not os.path.isfile(dst):
        stop(f"could not convert {os.path.basename(src)} to GeoJSON: {r.stderr[:200]}")


def prepare(folder, tmp):
    """returns [(source file, upload path, label, category, summary text)], checked"""
    items = []
    for fname, label, cat in FILES:
        src = f"{folder}/{fname}"
        if not os.path.isfile(src):
            stop(f"{fname} is missing from {folder}")
        if fname.endswith(".gpkg"):
            dst = f"{tmp}/{fname[:-5]}.geojson"
            to_geojson(src, dst)
            with open(dst, encoding="utf-8") as f:
                d = json.load(f)
            feats = d.get("features", [])
            bb = check_features(fname, feats)
            what = f"{len(feats)} features" + (f", bbox lon {bb[0]:.2f}..{bb[2]:.2f} lat {bb[1]:.2f}..{bb[3]:.2f}" if bb else "")
        else:
            dst = f"{tmp}/{fname}"
            shutil.copyfile(src, dst)
            with open(src, encoding="utf-8-sig", newline="") as f:
                n = sum(1 for _ in csv.reader(f)) - 1
            what = f"{n} row(s)"
        items.append((fname, dst, label, cat, what))
    return items


def main():
    global dry
    args = sys.argv[1:]
    dry = "--dry-run" in args
    confirm = "--confirm-publish" in args
    create_events = "--create-events" in args

    def opt(name):
        return args[args.index(name) + 1] if name in args and args.index(name) + 1 < len(args) else None
    cyc, track_id = opt("--cyclone"), opt("--track")
    skip = {a for a in (cyc, track_id) if a}
    folders = [a for a in args if not a.startswith("--") and a not in skip]
    if len(folders) != 1 or not cyc or not track_id:
        sys.exit(__doc__)
    folder = folders[0].rstrip("/")
    if not dry and not confirm:
        stop("this would publish to a public API. Re-run with --dry-run to preview, or add --confirm-publish")
    if not dry and not TOKEN:
        stop("PARTNER_API_TOKEN is not set")

    print(f"PDIE run folder : {folder}")
    n_areas = check_areas(folder)
    print(f"country check   : {n_areas} areas, all Cook Islands islands  [ok]")

    countries = {c["id"]: c["long_name"].strip() for c in as_list(get(f"{P}/country/?format=json"))}
    if COUNTRY not in countries:
        stop("country 3 is not on the API's country list")
    track = get(f"{P}/cyclone_track/{track_id}/?format=json")
    if cyc.lower() not in str(track.get("cyclone_name", "")).lower():
        stop(f"track {track_id} is '{track.get('cyclone_name')}', not {cyc}")
    stamp = track["issued_time"][:13].replace("-", "").replace("T", "")      # 2026111818
    run_name = f"Post Disaster Impact Exposure Assessment - TC {cyc} {stamp} {TAG}"
    existing = {r["name"]: r for r in get(f"{P}/model_run/?format=json")}
    events = as_list(get(f"{P}/event/?format=json&page_size=100"))
    # the dashboard sorts events by TYPE: a post-disaster run goes in a PDIE-type event of its own (as Meena's does),
    # never into the forecast (REF) event, which would mix it with the forecast runs
    event = [e for e in events if e["country"] == COUNTRY and e.get("event_type") == EVENT_TYPE_PDIE
             and cyc.lower() in e["title"].lower()]
    ref_event = [e for e in events if e["country"] == COUNTRY and e.get("event_type") == EVENT_TYPE_REF
                 and cyc.lower() in e["title"].lower()]
    event_dt = ref_event[0]["event_datetime"] if ref_event else track["issued_time"]

    print(f"country         : {COUNTRY} = {countries[COUNTRY]}")
    print(f"model           : {MODEL_ID}")
    print(f"track           : {track_id} '{track['cyclone_name']}' issued {track['issued_time']} (type {track.get('cyclone_track_type')})")
    print(f"run name        : {run_name}")
    if ref_event:
        print(f"forecast event  : {ref_event[0]['id']} '{ref_event[0]['title']}' (type {EVENT_TYPE_REF}, {len(ref_event[0]['model_runs'])} runs): NOT touched")
    if event:
        print(f"PDIE event      : {event[0]['id']} '{event[0]['title']}' (type {EVENT_TYPE_PDIE}), now {len(event[0]['model_runs'])} runs: run would be added")
    else:
        print(f"PDIE event      : none for {cyc} in {countries[COUNTRY]}; " + (f"WOULD CREATE 'Tropical Cyclone {cyc}' (type {EVENT_TYPE_PDIE}, country {COUNTRY}, event date {event_dt})" if create_events else "run would be left unlinked (add --create-events)"))
    if run_name in existing:
        print(f"\nA run named '{run_name}' already exists (id {existing[run_name]['id']}). Nothing to do.")
        return 0

    tmp = tempfile.mkdtemp(prefix="pdie_upload_")
    try:
        items = prepare(folder, tmp)
        print("\nentries that would be created:")
        for fname, path, label, cat, what in items:
            kb = os.path.getsize(path) / 1024
            title = f"TC {cyc} {stamp} {TAG} - {label}"
            print(f"  cat {cat}  {title:<58} {os.path.basename(path):<36} {kb:8.1f} KB  {what}")
        print("\nnot uploaded:")
        for f, why in NOT_UPLOADED.items():
            if os.path.isfile(f"{folder}/{f}"):
                print(f"  {f}  ({why})")
        if dry:
            print("\nDRY RUN: nothing was written to the API.")
            return 0

        # ---- real upload (only with --confirm-publish and a token) ----
        body = json.dumps({"name": run_name, "model_run_time": track["issued_time"],
                           "model_run_completed": True, "tc_track": track["id"], "models": [MODEL_ID]})
        code, resp = curl(auth() + ["-H", "Content-Type: application/json", "-X", "POST", "-d", body, f"{P}/model_run/"])
        if code != 201:
            stop(f"model run refused: HTTP {code} {resp[:300]}")
        run_id = json.loads(resp)["id"]
        print(f"\nmodel run {run_id} created")
        ids = []
        for fname, path, label, cat, what in items:
            a = auth() + ["-F", f"title=TC {cyc} {stamp} {TAG} - {label}", "-F", f"country={COUNTRY}",
                          "-F", f"model_run={run_id}", "-F", f"risk_category={cat}", "-F", f"upload=@{path}",
                          f"{P}/risk_information/"]
            c, b = curl(a)
            print(f"  {label}: HTTP {c}" + ("" if c == 201 else f" {b[:200]}"))
            if c == 201:
                ids.append(json.loads(b)["id"])
            else:
                FAILS.append(f"entry {label} {c}")
        c, b = curl(auth() + ["-H", "Content-Type: application/json", "-X", "PATCH",
                              "-d", json.dumps({"risks": sorted(set(ids))}), f"{P}/model_run/{run_id}/"])
        print(f"  linked {len(set(ids))} risks to run {run_id}: HTTP {c}")
        if c != 200 or len(set(ids)) != len(items):
            FAILS.append(f"risks link {c} ({len(set(ids))}/{len(items)})")
        if event:
            ev = event[0]
            c, b = curl(auth() + ["-H", "Content-Type: application/json", "-X", "PATCH",
                                  "-d", json.dumps({"model_runs": sorted(set(ev["model_runs"]) | {run_id})}),
                                  f"{P}/event/{ev['id']}/"])
            print(f"  added run {run_id} to event {ev['id']}: HTTP {c}")
            if c != 200: FAILS.append(f"event PATCH {c}")
        elif create_events:
            c, b = curl(auth() + ["-H", "Content-Type: application/json", "-X", "POST",
                                  "-d", json.dumps({"title": f"Tropical Cyclone {cyc}", "event_datetime": event_dt,
                                                    "event_type": EVENT_TYPE_PDIE, "country": COUNTRY, "model_runs": [run_id]}),
                                  f"{P}/event/"])
            print(f"  created event: HTTP {c}")
            if c != 201: FAILS.append(f"event create {c}")
        return 1 if FAILS else 0
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
