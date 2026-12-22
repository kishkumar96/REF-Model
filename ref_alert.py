#!/usr/bin/env python3
"""The REF impact alert: what a finished REF run means for each released country, and what changed since the
last alert for the same storm. Sent by watch_tracks.sh after a successful upload (notify_email.py does the sending).

  ref_alert.py advise <run folder> [--track-id ID]
        decide, send, save state. Exit 0 = done (sent, or nothing was due, or superseded by a newer run);
        1 = a due message was not delivered: state is unchanged and watch_tracks.sh retries it at the next check;
        anything else = this script broke (watch_tracks.sh then sends its old plain message instead).
  ref_alert.py preview <run folder>... [--out DIR]
        replay the folders in time order against an empty state, as if each had just been uploaded, and write
        each card (JSON), the email text and DIR/preview.html (renders the cards). Sends nothing, saves no state.
  ref_alert.py teams-test <run folder>
        post that folder's card to Teams, marked as a test. State unchanged.

WHAT IS SHOWN, per released country:
  * people and buildings in each REF wind class (total-by-windspeed.csv), with REF's certainty kept: "possible
    storm-force" is not "storm-force". The class speeds are thresholds (gale >=34 kt, storm >=48 kt, hurricane
    >=64 kt), shown as such, never as an upper limit. Only the radius of maximum winds carries a real figure, the
    forecast peak, and it is shown as that.
  * people in the track uncertainty and in mapped floodplains (location only: not a flood forecast), exposed
    schools / health facilities / evacuation centres, the most affected regions (regional-summary.csv)
  * the hazard data quality (hazard-intensity-metadata.csv), with a warning when wind-radius data is missing
  * the forecast track's time window (from the API's track record; left out if the API cannot be read)
  * a button to the country's dashboard; optionally (REF_WARNING_LINKS=1, OFF by default) a link to the agency
    whose official warnings apply (WARNINGS below: not confirmed, check before turning it on)

DATA SEPARATION: only countries in PUBLISH_COUNTRIES (default "3,5", as push_runs.py) appear, and a row whose
country cannot be recognised is dropped (fails closed). Saved state is filtered by the same list, so withholding
a country later cannot produce a message about it. A withheld country is not named, counted or hinted at.

WHEN: the email gets every uploaded run (it is the record). Teams gets a card only when the picture changes
(TEAMS_ONLY_ON_CHANGE=1, the default), compared with the last card for the same storm:
  first      the storm's first alert
  new        a country, or a populated region of it, enters the wind areas or the track uncertainty
  up / down  a country's wind band changes (bands: track uncertainty, gale, storm, hurricane; "possible" and
             definite share a band, so the class flickering between neighbours is not news). A rise is reported
             at once, a drop only once it has lasted CLEAR_TRACKS (2) tracks
  higher / lower   people affected change by at least CHANGE_PCT % (25) and CHANGE_MIN_PEOPLE (50)
  outside    no exposure identified in the REF footprints for CLEAR_TRACKS tracks in a row
State: ALERT_STATE_FILE (default .watch_alerts.json here).
"""
import argparse
import csv
import html
import json
import os
import re
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import notify_email  # noqa: E402

# the live dashboard; a country page is <DASHBOARD>/<slug>. REF_DASHBOARD_URL overrides it.
DASHBOARD = os.environ.get("REF_DASHBOARD_URL", "https://opmthredds.gem.spc.int/partner2").rstrip("/")
API = os.environ.get("PARTNER_API_URL", "https://pacific-disaster-api.spc.int/partner_api/v1")
# Pacific Disaster API country id -> (name, dashboard slug, UTC offset in hours)
COUNTRIES = {1: ("Fiji", None, 12), 2: ("Vanuatu", "vanuatu", 11), 3: ("Cook Islands", "cook-islands", -10),
             4: ("Tonga", "tonga", 13), 5: ("Samoa", "samoa", 13)}
# Who issues the official warnings, shown only with REF_WARNING_LINKS=1. NOT CONFIRMED (2026-12-11): Tonga and
# Vanuatu pages answered; met.gov.ck did not and no Samoa site was found, so those two point at RSMC Nadi.
WARNINGS = {2: ("Vanuatu Meteorology and Geo-Hazards Department", "https://www.vmgd.gov.vu"),
            3: ("RSMC Nadi (Fiji Meteorological Service)", "https://www.met.gov.fj"),
            4: ("Tonga Meteorological Services", "https://met.gov.to/index_files/WarningServices.htm"),
            5: ("RSMC Nadi (Fiji Meteorological Service)", "https://www.met.gov.fj")}

# REF's wind classes ("Danger" / "Overall_Winds"), weakest first: (name, band, short label)
# band: 1 track uncertainty, 2 gale, 3 storm, 4 hurricane. The radius of maximum winds gets its band from its
# own wind figure (the forecast peak), see cls_band.
CLASSES = [("Track Uncertainty", 1, "track uncertainty", ""),
           ("Possible Gale Winds", 2, "possible gale-force winds", "≥34 kt"),
           ("Gale Winds", 2, "gale-force winds", "≥34 kt"),
           ("Possible Storm Winds", 3, "possible storm-force winds", "≥48 kt"),
           ("Storm Winds", 3, "storm-force winds", "≥48 kt"),
           ("Possible Hurricane Winds", 4, "possible hurricane-force winds", "≥64 kt"),
           ("Hurricane Winds", 4, "hurricane-force winds", "≥64 kt"),
           ("Radius of Maximum Winds", None, "radius of maximum winds", "")]
RANK = {c[0].lower(): i + 1 for i, c in enumerate(CLASSES)}
RMW = RANK["radius of maximum winds"]
BAND_LABEL = {0: "no exposure identified", 1: "track uncertainty only", 2: "gale-force winds",
              3: "storm-force winds", 4: "hurricane-force winds"}
STYLE = {0: "good", 1: "accent", 2: "warning", 3: "attention", 4: "attention"}
COLOR = {0: "Good", 1: "Accent", 2: "Warning", 3: "Attention", 4: "Attention"}
TAG = {"data": ("DATA", "Attention"), "first": ("FIRST", "Accent"), "new": ("NEW", "Warning"), "up": ("UP", "Attention"), "down": ("DOWN", "Good"),
       "higher": ("HIGHER", "Warning"), "lower": ("LOWER", "Good"), "outside": ("OUTSIDE", "Good")}
FOLDER = re.compile(r"^(\d{10})_(.+)_(\d{8}T\d{6}Z)$")
NEXT_ACTION = ("REF runs again on each new official track (usually every 6 h). For warnings and what to do, "
               "follow the national meteorological service and disaster management office.")
FOOTER = ("Modelled exposure from the Rapid Exposure Forecast (REF), not observed damage. Wind classes are REF's "
          "footprints with their thresholds, not point forecasts. Floodplain counts are who lives in mapped "
          "floodplains, not a flood forecast. Only countries released on the dashboard are shown.")


def rank_of(cls):
    cls = (cls or "").strip().lower()
    return RANK.get(cls, RANK["gale winds"] if cls else 0)    # an unknown class counts as wind exposure


def known_class(cls):
    """False for a class REF reported that this script does not know: it is ranked as gale winds (so it is
    never dropped), but labelled as unrecognised and flagged with a warning, never named as gale-force winds"""
    cls = (cls or "").strip().lower()
    return not cls or cls == "not exposed" or cls in RANK


def entry_label(e, detail=True, kt=True):
    """the label of one class entry (or region): REF's own name in quotes when the class is unrecognised"""
    if e.get("raw"):
        return (f"an unrecognised wind class (\u201c{e['raw']}\u201d)" if detail
                else f"unrecognised wind class \u201c{e['raw']}\u201d")
    return cls_label(e["rank"], e.get("kt", 0) if kt else 0, detail)


def kt_band(kt):
    return 4 if kt >= 64 else 3 if kt >= 48 else 2


def cls_band(rank, kt=0):
    if not rank:
        return 0
    return kt_band(kt) if rank == RMW else CLASSES[rank - 1][1]


def cls_label(rank, kt=0, detail=True):
    """'possible storm-force winds (≥48 kt)'; detail=False leaves out the bracket"""
    if not rank:
        return "no exposure identified"
    if rank == RMW:
        return "radius of maximum winds" + (f" (forecast peak about {fmt(kt)} kt)" if kt else "")
    name, _, label, threshold = CLASSES[rank - 1]
    return label + (f" ({threshold})" if threshold and detail else "")


def country_label(c):
    """a country's state in words, keeping REF's certainty: 'possible storm-force winds'"""
    if not c["band"]:
        return "no exposure identified"
    if c["band"] == 1:
        return "track uncertainty only"
    return entry_label(c["classes"][0], detail=False)


# ── reading a run ─────────────────────────────────────────────────────────────────────────────────────
def publish_ids(env):
    return {int(x) for x in env.get("PUBLISH_COUNTRIES", "3,5").split(",") if x.strip().isdigit()}


def country_of(name):
    """API country id for a Country cell, or None (then the row is dropped). Same matching as push_runs.py."""
    n = (name or "").strip().lower()
    if not n:
        return None
    for cid, (cname, _, _) in COUNTRIES.items():
        k = cname.lower()
        if n == k or n.startswith(k) or k.startswith(n):
            return cid
    return None


def num(v):
    try:
        return float(v or 0)
    except ValueError:
        return 0.0


def read_csv(folder, name):
    with open(os.path.join(folder, name), encoding="utf-8-sig", newline="") as fh:
        return list(csv.DictReader(fh))


def run_info(folder):
    """(storm, cyclone_name, issued UTC datetime) from a folder named <stamp>_<storm>_<issued>."""
    m = FOLDER.match(os.path.basename(os.path.normpath(folder)))
    if not m:
        raise ValueError(f"{folder}: not a REF run folder (<stamp>_<storm>_<YYYYmmddTHHMMSSZ>)")
    issued = datetime.strptime(m.group(3), "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
    return m.group(2), f"{m.group(1)}_{m.group(2)}", issued


def summarise(folder, publish):
    """{country name: summary} for the released countries in the run (all of them, exposed or not)."""
    out = {}

    def country(row):
        cid = country_of(row.get("Country"))
        if cid is None or cid not in publish:
            return None                                   # withheld or unrecognised: never shown
        name, slug, offset = COUNTRIES[cid]
        return out.setdefault(name, {
            "id": cid, "slug": slug, "utc_offset": offset, "classes": [], "rank": 0, "band": 0,
            "people_wind": 0, "people_cone": 0, "people_flood": 0, "buildings_flood": 0,
            "facilities": {"schools": [0, 0], "health facilities": [0, 0], "evacuation centres": [0, 0]},
            "regions": [], "unknown": []})

    for row in read_csv(folder, "total-by-windspeed.csv"):          # people per wind class
        c = country(row)
        rank = rank_of(row.get("Danger")) if (row.get("Danger") or "").lower() != "not exposed" else 0
        people, buildings = num(row.get("Population")), num(row.get("Buildings"))
        if c is None or not rank or not (people or buildings):
            continue
        kt = num(row.get("WindSpeed")) if rank == RMW else 0
        entry = {"rank": rank, "band": cls_band(rank, kt), "kt": kt, "people": people, "buildings": buildings}
        if not known_class(row.get("Danger")):
            entry["raw"] = row["Danger"].strip()
            c["unknown"].append(entry["raw"])
        c["classes"].append(entry)
        if rank == 1:
            c["people_cone"] += people
        else:
            c["people_wind"] += people
    for row in read_csv(folder, "regional-summary.csv"):            # floodplains, facilities, regions
        c = country(row)
        if c is None:
            continue
        c["people_flood"] += num(row.get("Population_in_Floodplains"))
        c["buildings_flood"] += num(row.get("Buildings_in_Floodplains"))
        for key, col in (("schools", "Schools"), ("health facilities", "Health_Facilties"),
                         ("evacuation centres", "Evacuation_Centres")):
            c["facilities"][key][0] += num(row.get(f"Exposed_{col}"))
            c["facilities"][key][1] += num(row.get(f"{col}_in_Track_Uncertainty"))
        rank = rank_of(row.get("Overall_Winds"))
        if rank:
            region = {"name": row.get("Region", "?"), "rank": rank, "people": num(row.get("Exposed_Population")),
                      "people_cone": num(row.get("Population_in_Track_Uncertainty"))}
            if not known_class(row.get("Overall_Winds")):
                region["raw"] = row["Overall_Winds"].strip()
                c["unknown"].append(region["raw"])
            c["regions"].append(region)
    for c in out.values():
        c["classes"].sort(key=lambda k: (-k["band"], -k["rank"]))
        c["regions"].sort(key=lambda r: (-r["rank"], -r["people"], -r["people_cone"]))
        if c["classes"]:
            c["band"], c["rank"] = c["classes"][0]["band"], c["classes"][0]["rank"]
    return out


def quality(folder):
    """The run's hazard data quality: (one-line summary or None, warning or None)."""
    try:
        q = read_csv(folder, "hazard-intensity-metadata.csv")[0]
    except (OSError, IndexError):     # older runs: not known to be incomplete, so a note rather than a warning
        return "Hazard data quality not reported for this run.", None
    pts, gale = int(num(q.get("Forecast_Points"))), num(q.get("Percent_With_Gale_Wind_Data"))
    line = (f"Wind-radius data for {pts} forecast points: gale {fmt(gale)}%, storm "
            f"{fmt(num(q.get('Percent_With_Storm_Wind_Data')))}%, hurricane "
            f"{fmt(num(q.get('Percent_With_Hurricane_Wind_Data')))}%")
    summary = (q.get("Summary") or "").strip()
    if summary.lower().startswith("missing") or gale < 50:
        return line, (f"Hazard data incomplete: {summary or 'little wind-radius data'}. The wind areas, and so the "
                      "exposure, may be understated; do not read a low count as low risk.")
    return line, None


def fetch_track(env, track_id=None, cyclone_name=None):
    """The API's track record (by id, or the newest with that cyclone_name); None if it cannot be read.
    curl, as the rest of the repo: the server blocks Python's own HTTP client. REF_TRACK_LOOKUP=0 turns it off."""
    if env.get("REF_TRACK_LOOKUP", "1") == "0":
        return None

    def get(url):
        r = subprocess.run(["curl", "-s", "-m", "30", url], capture_output=True, text=True)
        return json.loads(r.stdout) if r.returncode == 0 and r.stdout.strip() else None
    try:
        if track_id:
            return get(f"{API}/cyclone_track/{track_id}/?format=json")
        if cyclone_name:
            if "_tracks" not in fetch_track.__dict__:
                d = get(f"{API}/cyclone_track/?format=json")
                fetch_track._tracks = d.get("results", d) if isinstance(d, dict) else (d or [])
            hits = [t for t in fetch_track._tracks if t.get("cyclone_name") == cyclone_name]
            return max(hits, key=lambda t: int(t["id"])) if hits else None
    except (ValueError, KeyError, OSError):
        return None
    return None


def track_window(track):
    """(first, last) forecast time of the track record, or None"""
    try:
        geo = track["geometry"]
        geo = json.loads(geo) if isinstance(geo, str) else geo
        times = sorted(datetime.fromisoformat(f["properties"]["Time"].replace("Z", "+00:00"))
                       for f in geo["features"] if f.get("properties", {}).get("Time"))
        return (times[0], times[-1]) if times else None
    except (TypeError, KeyError, ValueError, AttributeError):
        return None


def key_people(c):
    """the number a change is judged on: people in wind areas, or in the cone when that is all there is"""
    return c["people_wind"] if c["band"] >= 2 else c["people_cone"]


# ── what changed ──────────────────────────────────────────────────────────────────────────────────────
def changes(previous, current, streak, env, storm):
    """Compare with the snapshot of the storm's last alert. previous is None before the first one.
    Returns (list of (kind, country or None, text), new streak)."""
    clear_tracks = int(env.get("CLEAR_TRACKS", "2"))
    pct, floor = float(env.get("CHANGE_PCT", "25")) / 100, float(env.get("CHANGE_MIN_PEOPLE", "50"))
    affected = {n: c for n, c in current.items() if c["band"]}
    if previous is None:
        return ([("first", None, f"First REF alert for TC {storm}")] if affected else []), {}
    out, new_streak = [], {}
    for name, c in sorted(affected.items()):
        b = previous.get(name)
        if not b or not b["band"]:
            out.append(("new", name, f"{name}: exposure identified, {country_label(c)}"))
            continue
        now_b, was_b = c["band"], b["band"]
        if now_b > was_b:
            out.append(("up", name, f"{name} up to {country_label(c)}, from {b.get('label', BAND_LABEL[was_b])}"))
        elif now_b < was_b:      # a drop is reported only once it has lasted CLEAR_TRACKS tracks
            key = f"{name}:down"
            new_streak[key] = streak.get(key, 0) + 1
            if new_streak[key] >= clear_tracks:
                del new_streak[key]
                out.append(("down", name, f"{name} down to {country_label(c)}, from "
                                          f"{b.get('label', BAND_LABEL[was_b])} ({clear_tracks} tracks in a row)"))
        else:
            now, before = key_people(c), b["people_wind"] if now_b >= 2 else b["people_cone"]
            where = "in wind areas" if now_b >= 2 else "in the track uncertainty"
            if now - before >= max(floor, before * pct):
                out.append(("higher", name, f"{name}: {fmt(now)} people {where}, up from {fmt(before)}"))
            elif before - now >= max(floor, before * pct):
                out.append(("lower", name, f"{name}: {fmt(now)} people {where}, down from {fmt(before)}"))
        newly = [r["name"] for r in c["regions"]        # regions without people (uninhabited motu) are not news
                 if r["rank"] >= 2 and r["people"] and b.get("regions", {}).get(r["name"], 0) < 2]
        if newly and f"{name}:down" not in new_streak:
            more = f" and {len(newly) - 3} more" if len(newly) > 3 else ""
            out.append(("new", name, f"{name}: now in the wind areas: {', '.join(newly[:3])}{more}"))
    for name, b in sorted(previous.items()):
        if b["band"] and name not in affected:
            new_streak[name] = streak.get(name, 0) + 1
            if new_streak[name] >= clear_tracks:
                del new_streak[name]
                out.append(("outside", name, f"{name}: no exposure identified in the current REF wind and "
                                             f"track-uncertainty footprints ({clear_tracks} tracks in a row)"))
    return out, new_streak


def snapshot(current, previous, streak):
    """What the next alert is compared with: the picture now, except that a country whose drop or clearing is
    still being counted (in streak) keeps its earlier entry, so a one-track dip cannot reset the baseline."""
    pending = {k.split(":")[0] for k in streak}
    snap = {n: {"band": c["band"], "label": country_label(c), "people_wind": c["people_wind"], "people_cone": c["people_cone"],
                "regions": {r["name"]: r["rank"] for r in c["regions"]}}
            for n, c in current.items() if c["band"] and n not in pending}
    for n in pending:
        if (previous or {}).get(n, {}).get("band"):
            snap[n] = previous[n]
    return snap


def released_only(storm_state, publish):
    """Saved state for released countries only: withholding a country later must not produce a message about it"""
    ok = {COUNTRIES[i][0] for i in publish if i in COUNTRIES}
    snap = storm_state.get("snapshot")
    return (None if snap is None else {n: b for n, b in snap.items() if n in ok},
            {k: v for k, v in storm_state.get("clear_streak", {}).items() if k.split(":")[0] in ok})


# ── words ─────────────────────────────────────────────────────────────────────────────────────────────
def fmt(n):
    return f"{int(round(n)):,}"


def local(dt, offset):
    return (dt + timedelta(hours=offset)).strftime("%a %d %b %H:%M")


def join(names):
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]


def ordered(current):
    return sorted(((n, c) for n, c in current.items() if c["band"]),
                  key=lambda kv: (-kv[1]["band"], -kv[1]["rank"], -key_people(kv[1])))


def headline(storm, current, incomplete=False):
    """(title, subtitle, worst band). The title names the strongest class with its certainty and where it is."""
    shown = ordered(current)
    if not shown:
        return (f"TC {storm}: hazard data incomplete, no exposure could be identified" if incomplete
                else f"TC {storm}: no exposure identified in the released countries"), "", 0
    worst = shown[0][1]
    top = worst["classes"][0]
    same = [n for n, c in shown if c["band"] == worst["band"] and c["rank"] == worst["rank"]]
    if worst["band"] == 1:
        title = f"TC {storm}: {join(same)} inside the track uncertainty only"
    elif top.get("raw"):
        title = f"TC {storm}: {join(same)} exposed in {entry_label(top)}"
    elif top["rank"] == RMW:
        title = f"TC {storm}: {join(same)} within the {cls_label(RMW, top['kt'])}"
    else:
        title = f"TC {storm}: {cls_label(top['rank'])} forecast for {join(same)}"
    parts = []
    for n, c in shown:
        wind = [f"{people(k['people'])} in {'the ' if k['rank'] == RMW and not k.get('raw') else ''}"
                f"{entry_label(k, detail=False, kt=False)}" for k in c["classes"] if k["rank"] > 1 and k["people"]]
        s = f"{n}: " + ("; ".join(wind) if wind else "no people in wind areas")
        if c["people_cone"]:
            s += f"; {people(c['people_cone'])} in the track uncertainty" if wind else \
                 f" ({people(c['people_cone'])} in the track uncertainty)"
        parts.append(s)
    return title, ". ".join(parts) + ".", worst["band"]


def people(n):
    return f"{fmt(n)} {'person' if n == 1 else 'people'}"


def class_lines(c):
    """one line per REF class the country has people or buildings in, strongest first"""
    return [f"{fmt(k['people'])} people · {fmt(k['buildings'])} buildings in {entry_label(k)}"
            for k in c["classes"]]


def country_facts(c, env):
    facts = []
    if c["people_flood"] or c["buildings_flood"]:
        facts.append(("In mapped floodplains", f"{fmt(c['people_flood'])} people · {fmt(c['buildings_flood'])} "
                                               "buildings (where they live, not a flood forecast)"))
    fac = [(k, v) for k, v in c["facilities"].items() if v[0] or v[1]]
    if fac:
        facts.append(("Facilities", " · ".join(
            f"{k.capitalize()} {fmt(v[0])}" + (f" (+{fmt(v[1])} in track uncertainty)" if v[1] else "")
            for k, v in fac)))
    top = c["regions"][:4]
    if top:
        more = f" + {len(c['regions']) - 4} more" if len(c["regions"]) > 4 else ""
        facts.append(("Most affected", ", ".join(
            f"{r['name']} ({entry_label(r, detail=False)}, {fmt(r['people'] or r['people_cone'])})"
            for r in top) + more))
    if env.get("REF_WARNING_LINKS", "0") == "1" and c["id"] in WARNINGS:
        agency, url = WARNINGS[c["id"]]
        facts.append(("Official warnings", f"[{agency}]({url})"))
    return facts


def when_lines(issued, track_id, current, window):
    bits = ([f"Track {track_id}"] if track_id else []) + [f"issued {issued:%d %b %Y %H:%M} UTC"]
    seen = set()
    for n, c in ordered(current):
        if c["utc_offset"] not in seen:
            seen.add(c["utc_offset"])
            bits.append(f"{n} {local(issued, c['utc_offset'])}")
    win = (f"Forecast track {window[0]:%d %b %H:%M} to {window[1]:%d %b %H:%M} UTC" if window
           else "Forecast track window not available")
    return "  ·  ".join(bits), win


def tb(text, **kw):
    return {"type": "TextBlock", "text": text, "wrap": True, **kw}


def card(ev, env, test=False):
    storm, current, change_list = ev["storm"], ev["current"], ev["changes"]
    title, subtitle, worst = headline(storm, current, ev["hazard_incomplete"])
    banner = [tb("PACIFIC  ·  RAPID EXPOSURE FORECAST", size="Small", weight="Bolder", isSubtle=True, spacing="None"),
              tb(title, size="Large", weight="Bolder", spacing="Small")]
    if subtitle:
        banner.append(tb(subtitle, spacing="Small"))
    if test:
        banner.append(tb("Test message: not a new alert", size="Small", weight="Bolder", color="Accent"))
    when, win = when_lines(ev["issued"], ev["track_id"], current, ev["window"])
    style = "warning" if ev["quality_warning"] and worst < 2 else STYLE[worst]   # never green on bad data
    body = [{"type": "Container", "style": style, "bleed": True, "items": banner},
            tb(when, size="Small", isSubtle=True, spacing="Small"),
            tb(win, size="Small", isSubtle=True, spacing="None")]
    if ev["quality_warning"]:
        body.append({"type": "Container", "style": "attention", "spacing": "Medium", "items": [
            tb(ev["quality_warning"], weight="Bolder", size="Small")]})
    body.append(tb("WHAT CHANGED", weight="Bolder", size="Small", isSubtle=True, spacing="Large"))
    for kind, _, text in change_list or [("same", None, f"No significant change since {ev['since'] or 'the last alert'}")]:
        tag, color = TAG.get(kind, ("SAME", "Default"))
        body.append({"type": "ColumnSet", "spacing": "Small", "columns": [
            {"type": "Column", "width": "75px", "items": [tb(tag, size="Small", weight="Bolder", color=color)]},
            {"type": "Column", "width": "stretch", "items": [tb(text)]}]})
    shown = ordered(current)
    if shown:
        body.append(tb("COUNTRIES", weight="Bolder", size="Small", isSubtle=True, spacing="Large"))
    for name, c in shown:
        body.append({"type": "Container", "separator": True, "spacing": "Medium", "items": [
            {"type": "ColumnSet", "columns": [
                {"type": "Column", "width": "stretch", "items": [tb(name, size="Medium", weight="Bolder")]},
                {"type": "Column", "width": "auto", "verticalContentAlignment": "Center",
                 "items": [tb(country_label(c).capitalize(), weight="Bolder", color=COLOR[c["band"]])]}]},
            *[tb(line, spacing="None") for line in class_lines(c)],
            {"type": "FactSet", "spacing": "Small",
             "facts": [{"title": k, "value": v} for k, v in country_facts(c, env)]}]})
    body.append(tb(NEXT_ACTION, size="Small", spacing="Large"))
    if ev["quality_line"]:
        body.append(tb(ev["quality_line"], size="Small", isSubtle=True, spacing="Small"))
    body.append(tb(FOOTER, size="Small", isSubtle=True, spacing="Small"))
    actions = [{"type": "Action.OpenUrl", "title": f"{n} dashboard", "url": f"{DASHBOARD}/{c['slug']}"}
               for n, c in shown if c["slug"]][:3]
    return {"$schema": "http://adaptivecards.io/schemas/adaptive-card.json", "type": "AdaptiveCard",
            "version": "1.4", "msteams": {"width": "Full"}, "body": body, "actions": actions}


def plain(text):
    """a card's markdown link as email text: [name](url) -> name <url>"""
    return re.sub(r"\[(.+?)\]\((.+?)\)", r"\1 <\2>", text)


def email_text(ev, env, folder=""):
    title, subtitle, _ = headline(ev["storm"], ev["current"], ev["hazard_incomplete"])
    when, win = when_lines(ev["issued"], ev["track_id"], ev["current"], ev["window"])
    lines = [title, subtitle, "", when, win]
    if ev["quality_warning"]:
        lines += ["", "WARNING: " + ev["quality_warning"]]
    lines += ["", "What changed:"]
    lines += [f"  {TAG[k][0]:8} {t}" for k, _, t in ev["changes"]] or [
        f"  No significant change since {ev['since'] or 'the last alert'}"
        + ("" if ev.get("teams_due") else " (no Teams post)")]
    for name, c in ordered(ev["current"]):
        lines += ["", f"{name}: {country_label(c).capitalize()}"]
        lines += [f"  {line}" for line in class_lines(c)]
        lines += [f"  {k}: {plain(v)}" for k, v in country_facts(c, env)]
        if c["slug"]:
            lines.append(f"  Dashboard: {DASHBOARD}/{c['slug']}")
    lines += ["", NEXT_ACTION]
    if ev["quality_line"]:
        lines.append(ev["quality_line"])
    lines += [f"Run {ev['cyclone_name']}" + (f", outputs in {folder}" if folder else ""), "", FOOTER]
    return "\n".join(lines)


# ── state and the three commands ──────────────────────────────────────────────────────────────────────
def state_path(env):
    return env.get("ALERT_STATE_FILE") or os.path.join(HERE, ".watch_alerts.json")


def load_state(path):
    try:
        with open(path) as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {}


def save_state(path, state):
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(os.path.abspath(path)), prefix=".alerts.")
    with os.fdopen(fd, "w") as fh:
        json.dump(state, fh, indent=2, sort_keys=True)
    os.replace(tmp, path)


def evaluate(folder, state, env, track_id=None, track=None):
    """Everything about one run; sends nothing and changes no state. storm_state is what to save once delivered."""
    storm, cyclone_name, issued = run_info(folder)
    publish = publish_ids(env)
    current = summarise(folder, publish)
    st = state.get(storm.lower(), {})
    previous, old_streak = released_only(st, publish)
    change_list, streak = changes(previous, current, old_streak, env, storm)
    qline, qwarn = quality(folder)
    unknown = sorted({u for c in current.values() for u in c["unknown"]})
    cwarn = (f"REF reported a wind class this alert does not recognise ({', '.join(unknown)}). It is counted as "
             "wind exposure but its strength is unknown: check the dashboard before relying on this summary."
             if unknown else None)
    if qwarn:   # missing wind data shrinks the footprints: that is no evidence of a drop or a clearing
        change_list = [ch for ch in change_list if ch[0] not in ("down", "lower", "outside")]
        streak = old_streak
    # incomplete hazard data is news in itself: a run without wind radii shows little or no exposure, and silence
    # would read as all clear. Said when it starts and when it ends (and the first alert carries it anyway).
    if qwarn and not st.get("quality_warned"):
        change_list.insert(0, ("data", None, "Hazard data incomplete for this track: exposure may be understated"))
    elif not qwarn and st.get("quality_warned") and previous is not None:
        change_list.insert(0, ("data", None, "Hazard data complete again"))
    since = st.get("last_alert")
    # every change is posted; without one, only when TEAMS_ONLY_ON_CHANGE=0 and something is exposed
    teams_due = bool(change_list) or (env.get("TEAMS_ONLY_ON_CHANGE", "1") != "1"
                                      and any(c["band"] for c in current.values()))
    new_st = dict(st, clear_streak=streak, last_evaluated=cyclone_name, last_issued=issued.isoformat(),
                  quality_warned=bool(qwarn))
    # the baseline the next alert is compared with: moves only with a delivered change from complete data
    if change_list and (previous is None or not qwarn):
        new_st["snapshot"] = snapshot(current, previous, streak)
    elif previous is not None:
        new_st["snapshot"] = previous          # kept, filtered to the released countries
    if change_list:
        new_st["last_alert"] = f"track {track_id or cyclone_name} ({issued:%d %b %H:%MZ})"
    ev = {"storm": storm, "cyclone_name": cyclone_name, "issued": issued, "track_id": track_id,
          "current": current, "changes": change_list, "since": since, "teams_due": teams_due,
          "window": track_window(track) if track else None, "quality_line": qline,
          "quality_warning": " ".join(w for w in (qwarn, cwarn) if w) or None,
          "hazard_incomplete": bool(qwarn),
          "storm_state": new_st, "already": st.get("last_evaluated") == cyclone_name,
          "superseded": bool(st.get("last_issued")) and issued.isoformat() < st["last_issued"]}
    ev["title"] = headline(storm, current, bool(qwarn))[0]
    ev["card"] = card(ev, env)
    ev["text"] = email_text(ev, env, folder)
    return ev


def cmd_advise(folder, track_id, env):
    path = state_path(env)
    state = load_state(path)
    ev = evaluate(folder, state, env, track_id, fetch_track(env, track_id=track_id))
    key = ev["storm"].lower()
    if ev["already"]:
        print(f"alert for {ev['cyclone_name']} already handled (a repair upload), nothing sent")
        return 0
    if ev["superseded"]:
        print(f"alert for {ev['cyclone_name']} superseded by a newer run of TC {ev['storm']}, not sent")
        return 0
    email_on = bool(notify_email.recipients(env))
    teams_on = bool(env.get("TEAMS_WEBHOOK_URL", "").strip())
    if not email_on and not teams_on:
        print("NOT sent: neither NOTIFY_EMAIL nor TEAMS_WEBHOOK_URL is set")
        return 0
    exposed = any(c["band"] for c in ev["current"].values())
    email_due = email_on and (exposed or bool(ev["changes"]) or bool(ev["quality_warning"]))
    teams_due = teams_on and ev["teams_due"]
    if not email_due and not teams_due:     # deliberately quiet: done, and the state moves on
        print(f"{ev['cyclone_name']}: " + ("no significant change since the last alert, nothing due"
                                           if exposed else "no exposure identified in the released countries"))
        state[key] = ev["storm_state"]
        save_state(path, state)
        return 0
    email_ok = teams_ok = None
    if email_due:
        email_ok, how = notify_email.send(ev["title"], ev["text"], env)
        print(f"email '{ev['title']}': {'sent via ' if email_ok else 'NOT sent: '}{how}")
    if teams_due:
        teams_ok, how = notify_email.send_teams(ev["title"], ev["text"], env, card=ev["card"])
        print(f"teams '{ev['title']}': {'sent via ' if teams_ok else 'NOT sent: '}{how}")
    elif teams_on:
        print("teams: no significant change since the last alert, not posted")
    # retry while the card (or, without one, the email) is undelivered; a failed email beside a posted card is
    # not retried, or the card would be posted twice
    if teams_ok is False or (teams_ok is None and email_ok is False):
        return 1
    if email_ok is False:
        print("email failed but the Teams card was posted; the email is not retried")
    state[key] = ev["storm_state"]
    save_state(path, state)
    return 0


PREVIEW_HTML = """<!DOCTYPE html><html><head><meta charset="utf-8"><title>REF alert preview</title>
<script src="https://unpkg.com/adaptivecards@3.0.4/dist/adaptivecards.min.js"></script>
<style>body{font-family:Segoe UI,system-ui,sans-serif;background:#f3f2f1;margin:24px;color:#242424}
.run{display:flex;gap:24px;margin-bottom:40px;align-items:flex-start}.card{width:560px;background:#fff;
border-radius:6px;box-shadow:0 1px 4px #0002;overflow:hidden}.meta{width:520px}pre{white-space:pre-wrap;
font-size:12px;background:#fff;padding:12px;border-radius:6px}h2{font-size:16px;margin:0 0 6px}
.silent{opacity:.55}</style></head><body><h1>REF alert preview</h1><p>%INTRO%</p>%RUNS%
<script>const hc=new AdaptiveCards.HostConfig({fontFamily:"Segoe UI, system-ui, sans-serif",containerStyles:{
default:{backgroundColor:"#FFFFFF",foregroundColors:{default:{default:"#242424",subtle:"#616161"},attention:
{default:"#C4314B"},warning:{default:"#835C00"},good:{default:"#237B4B"},accent:{default:"#5B5FC7"}}},
attention:{backgroundColor:"#FDE7E9",foregroundColors:{default:{default:"#242424",subtle:"#616161"}}},
warning:{backgroundColor:"#FFF4CE",foregroundColors:{default:{default:"#242424",subtle:"#616161"}}},
good:{backgroundColor:"#DFF6DD",foregroundColors:{default:{default:"#242424",subtle:"#616161"}}},
accent:{backgroundColor:"#E8EBFA",foregroundColors:{default:{default:"#242424",subtle:"#616161"}}}}});
document.querySelectorAll("script[type='application/json']").forEach(s=>{const c=new AdaptiveCards.AdaptiveCard();
c.hostConfig=hc;c.parse(JSON.parse(s.textContent));document.getElementById(s.dataset.target).appendChild(c.render());});
</script></body></html>"""


def cmd_preview(folders, out, env):
    folders = sorted(folders, key=lambda f: run_info(f)[2])
    os.makedirs(out, exist_ok=True)
    state, runs = {}, []
    for i, f in enumerate(folders):
        ev = evaluate(f, state, env, track=fetch_track(env, cyclone_name=run_info(f)[1]))
        exposed = any(c["band"] for c in ev["current"].values())
        state[ev["storm"].lower()] = ev["storm_state"]
        base = os.path.join(out, ev["cyclone_name"])
        with open(base + ".card.json", "w") as fh:
            json.dump(ev["card"], fh, indent=2, ensure_ascii=False)
        with open(base + ".email.txt", "w") as fh:
            fh.write(ev["text"])
        print(f"{ev['cyclone_name']}: Teams {'POST' if ev['teams_due'] else 'silent'}; "
              f"email {'yes' if exposed or ev['changes'] or ev['quality_warning'] else 'no'}"
              + (" ; QUALITY WARNING" if ev["quality_warning"] else "")
              + "".join(f"\n    {TAG[k][0]:8} {t}" for k, _, t in ev["changes"]))
        cid = f"c{i}"
        runs.append(f"<div class='run{'' if ev['teams_due'] else ' silent'}'><div><h2>{html.escape(ev['cyclone_name'])}"
                    f" — Teams {'posts this card' if ev['teams_due'] else 'stays silent (email only)'}</h2>"
                    f"<div class='card' id='{cid}'></div><script type='application/json' data-target='{cid}'>"
                    f"{html.escape(json.dumps(ev['card']), quote=False)}</script></div><div class='meta'><h2>Email"
                    f"</h2><pre>{html.escape(ev['text'])}</pre></div></div>")
    intro = (f"{len(folders)} runs replayed in time order against an empty state, with PUBLISH_COUNTRIES="
             f"{','.join(map(str, sorted(publish_ids(env))))}. Faded cards would not be posted to Teams. Nothing was sent.")
    with open(os.path.join(out, "preview.html"), "w") as fh:
        fh.write(PREVIEW_HTML.replace("%INTRO%", html.escape(intro)).replace("%RUNS%", "\n".join(runs)))
    print(f"wrote {os.path.join(out, 'preview.html')}")
    return 0


def cmd_teams_test(folder, env):
    ev = evaluate(folder, {}, env, track=fetch_track(env, cyclone_name=run_info(folder)[1]))
    ev["changes"], ev["since"] = [], "(test)"
    sent, how = notify_email.send_teams(f"Test: {ev['cyclone_name']}", "", env, card=card(ev, env, test=True))
    print(f"teams test: {'sent via ' if sent else 'NOT sent: '}{how}")
    return 0 if sent else 1


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("advise"); a.add_argument("folder"); a.add_argument("--track-id")
    p = sub.add_parser("preview"); p.add_argument("folders", nargs="+")
    p.add_argument("--out", default=os.path.join(tempfile.gettempdir(), "ref_alert_preview"))
    t = sub.add_parser("teams-test"); t.add_argument("folder")
    args = ap.parse_args(argv)
    env = dict(os.environ)
    if args.cmd == "advise":
        return cmd_advise(args.folder, args.track_id, env)
    if args.cmd == "preview":
        return cmd_preview([f for f in args.folders if FOLDER.match(os.path.basename(os.path.normpath(f)))], args.out, env)
    return cmd_teams_test(args.folder, env)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except SystemExit:
        raise
    except Exception as exc:                       # noqa: BLE001 - the watcher falls back to its plain message
        print(f"ref_alert.py failed: {type(exc).__name__}: {exc}")
        sys.exit(3)
