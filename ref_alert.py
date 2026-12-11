#!/usr/bin/env python3
"""The REF impact alert: what a finished REF run means for each released country, and what changed since the
last alert for the same storm. Sent by watch_tracks.sh after a successful upload (notify_email.py does the sending).

  ref_alert.py advise <run folder> [--track-id ID]
        decide, send, save state. Exit 0 = sent, or nothing was due; 1 = nothing could be delivered;
        anything else = this script broke (watch_tracks.sh then sends its old plain message instead).
  ref_alert.py preview <run folder>... [--out DIR]
        replay the folders in time order against an empty state, as if each had just been uploaded, and write
        each card (JSON), the email text and DIR/preview.html (renders the cards). Sends nothing, saves no state.
  ref_alert.py teams-test <run folder>
        post that folder's card to Teams, marked as a test. State unchanged.

What is shown (from regional-summary.csv): per country, the strongest wind class, peak wind, people and buildings
in the forecast wind areas, in the track uncertainty and in floodplains, exposed schools/health/evacuation
centres, and the most affected regions; a button to the country's dashboard.

DATA SEPARATION: only countries in PUBLISH_COUNTRIES (default "3,5", as push_runs.py) appear, and a row whose
country cannot be recognised is dropped (fails closed). A withheld country is not named, counted or hinted at.

WHEN: the email gets every uploaded run (it is the record). Teams gets a card only when the picture changes
(TEAMS_ONLY_ON_CHANGE=1, the default), compared with the last card for the same storm:
  first      the storm's first alert
  new        a country (or one of its regions) enters the forecast wind areas / track uncertainty
  up / down  a country's strongest wind class changes
  higher / lower   people affected change by at least CHANGE_PCT % (25) and CHANGE_MIN_PEOPLE (50)
  eased      a country is clear for CLEAR_TRACKS (2) tracks in a row, so a one-track blip does not flip it
State: ALERT_STATE_FILE (default .watch_alerts.json here). An alert that is not delivered leaves it unchanged.
"""
import argparse
import csv
import glob
import html
import json
import os
import re
import sys
import tempfile
from datetime import datetime, timedelta, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import notify_email  # noqa: E402

# the live dashboard; a country page is <DASHBOARD>/<slug>. REF_DASHBOARD_URL overrides it.
DASHBOARD = os.environ.get("REF_DASHBOARD_URL", "https://opmthredds.gem.spc.int/partner2").rstrip("/")
# Pacific Disaster API country id -> (name, dashboard slug, UTC offset in hours)
COUNTRIES = {1: ("Fiji", None, 12), 2: ("Vanuatu", "vanuatu", 11), 3: ("Cook Islands", "cook-islands", -10),
             4: ("Tonga", "tonga", 13), 5: ("Samoa", "samoa", 13)}
# REF's Overall_Winds classes, weakest first. 1 = only inside the track uncertainty.
CLASSES = ["Track Uncertainty", "Possible Gale Winds", "Gale Winds", "Possible Storm Winds", "Storm Winds",
           "Hurricane Winds", "Radius of Maximum Winds"]
RANK = {c.lower(): i + 1 for i, c in enumerate(CLASSES)}
LABEL = {0: "Not affected", **{i + 1: c[0] + c[1:].lower() for i, c in enumerate(CLASSES)}}
LABEL[1] = "Track uncertainty only"
# A country's band comes from its modelled peak wind, not REF's class names: "Radius of Maximum Winds" says where
# a region is (near the centre), not how strong the wind is. Coarse on purpose, so a class that flickers between
# neighbours from track to track is not news. 0 not affected, 1 track uncertainty only, then by peak wind.
BAND_LABEL = {0: "not affected", 1: "track uncertainty only", 2: "gale-force winds", 3: "storm-force winds",
              4: "hurricane-force winds"}


def band_of(rank, peak_kt):
    if rank <= 1:
        return rank
    return 4 if peak_kt >= 64 else 3 if peak_kt >= 48 else 2
# banner / label colour by band (Adaptive Cards take named colours only)
STYLE = lambda b: "attention" if b >= 3 else "warning" if b == 2 else "accent" if b == 1 else "good"   # noqa: E731
COLOR = lambda b: "Attention" if b >= 3 else "Warning" if b == 2 else "Accent" if b == 1 else "Good"   # noqa: E731
TAG = {"first": ("FIRST", "Accent"), "new": ("NEW", "Warning"), "up": ("UP", "Attention"), "down": ("DOWN", "Good"),
       "higher": ("HIGHER", "Warning"), "lower": ("LOWER", "Good"), "eased": ("EASED", "Good")}
FOLDER = re.compile(r"^(\d{10})_(.+)_(\d{8}T\d{6}Z)$")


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


def run_info(folder):
    """(storm, cyclone_name, issued UTC datetime) from a folder named <stamp>_<storm>_<issued>."""
    m = FOLDER.match(os.path.basename(os.path.normpath(folder)))
    if not m:
        raise ValueError(f"{folder}: not a REF run folder (<stamp>_<storm>_<YYYYmmddTHHMMSSZ>)")
    issued = datetime.strptime(m.group(3), "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
    return m.group(2), f"{m.group(1)}_{m.group(2)}", issued


def summarise(folder, publish):
    """{country name: summary} for the released countries in the run (all of them, affected or not)."""
    out = {}
    with open(os.path.join(folder, "regional-summary.csv"), encoding="utf-8-sig", newline="") as fh:
        for row in csv.DictReader(fh):
            cid = country_of(row.get("Country"))
            if cid is None or cid not in publish:
                continue                      # withheld or unrecognised: never shown
            name, slug, offset = COUNTRIES[cid]
            c = out.setdefault(name, {"id": cid, "slug": slug, "utc_offset": offset, "rank": 0, "peak_kmph": 0,
                                      "peak_kt": 0, "people": 0, "buildings": 0, "people_cone": 0,
                                      "buildings_cone": 0, "people_flood": 0, "buildings_flood": 0,
                                      "facilities": {"schools": [0, 0], "health facilities": [0, 0],
                                                     "evacuation centres": [0, 0]},
                                      "regions": []})
            cls = (row.get("Overall_Winds") or "").strip()
            rank = RANK.get(cls.lower(), 2 if cls else 0)    # an unknown class counts as wind exposure
            people, cone = num(row.get("Exposed_Population")), num(row.get("Population_in_Track_Uncertainty"))
            c["rank"] = max(c["rank"], rank)
            c["peak_kmph"] = max(c["peak_kmph"], num(row.get("Max_WindSpeed_kmph")))
            c["peak_kt"] = max(c["peak_kt"], num(row.get("Max_WindSpeed_knots")))
            c["people"] += people
            c["buildings"] += num(row.get("Exposed_Buildings"))
            c["people_cone"] += cone
            c["buildings_cone"] += num(row.get("Buildings_In_Track_Uncertainty"))
            c["people_flood"] += num(row.get("Population_in_Floodplains"))
            c["buildings_flood"] += num(row.get("Buildings_in_Floodplains"))
            for key, col in (("schools", "Schools"), ("health facilities", "Health_Facilties"),
                             ("evacuation centres", "Evacuation_Centres")):
                c["facilities"][key][0] += num(row.get(f"Exposed_{col}"))
                c["facilities"][key][1] += num(row.get(f"{col}_in_Track_Uncertainty"))
            if rank:
                c["regions"].append({"name": row.get("Region", "?"), "rank": rank, "people": people,
                                     "people_cone": cone})
    for c in out.values():
        c["band"] = band_of(c["rank"], c["peak_kt"])
        c["regions"].sort(key=lambda r: (-r["rank"], -r["people"], -r["people_cone"]))
    return out


def key_people(c):
    """the number a change is judged on: people in wind areas, or in the cone when that is all there is"""
    return c["people"] if c["band"] >= 2 else c["people_cone"]


# ── what changed ──────────────────────────────────────────────────────────────────────────────────────
def changes(previous, current, streak, env, storm):
    """Compare with the snapshot of the storm's last alert. previous is None before the first one.
    Returns (list of (kind, country or None, text), new clear streak)."""
    clear_tracks = int(env.get("CLEAR_TRACKS", "2"))
    pct, floor = float(env.get("CHANGE_PCT", "25")) / 100, float(env.get("CHANGE_MIN_PEOPLE", "50"))
    affected = {n: c for n, c in current.items() if c["rank"]}
    if previous is None:
        if not affected:
            return [], {}
        return [("first", None, f"First REF alert for TC {storm}")], {}
    out, new_streak = [], {}
    for name, c in sorted(affected.items()):
        b = previous.get(name)
        if not b or not b["rank"]:
            out.append(("new", name, f"{name} is now affected: {BAND_LABEL[c['band']]}"))
            continue
        now_b, was_b = c["band"], b.get("band", b["rank"] and 2)
        if now_b > was_b:
            out.append(("up", name, f"{name} moved up from {BAND_LABEL[was_b]} to {BAND_LABEL[now_b]}"))
        elif now_b < was_b:      # a drop is reported only once it has lasted CLEAR_TRACKS tracks
            key = f"{name}:down"
            new_streak[key] = streak.get(key, 0) + 1
            if new_streak[key] >= clear_tracks:
                del new_streak[key]
                out.append(("down", name, f"{name} moved down from {BAND_LABEL[was_b]} to {BAND_LABEL[now_b]} "
                                          f"({clear_tracks} tracks in a row)"))
        else:
            now, before = key_people(c), b["people"] if now_b >= 2 else b["people_cone"]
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
        if b["rank"] and name not in affected:
            new_streak[name] = streak.get(name, 0) + 1
            if new_streak[name] >= clear_tracks:
                del new_streak[name]
                out.append(("eased", name, f"{name} is no longer affected ({clear_tracks} tracks in a row)"))
    return out, new_streak


def snapshot(current, previous, streak):
    """What the next alert is compared with: the picture now, except that a country whose drop or clearing is
    still being counted (in streak) keeps its earlier entry, so a one-track dip cannot reset the baseline."""
    pending = {k.split(":")[0] for k in streak}
    snap = {n: {"rank": c["rank"], "band": c["band"], "people": c["people"], "people_cone": c["people_cone"],
                "regions": {r["name"]: r["rank"] for r in c["regions"]}}
            for n, c in current.items() if c["rank"] and n not in pending}
    for n in pending:
        if (previous or {}).get(n, {}).get("rank"):
            snap[n] = previous[n]
    return snap


# ── words ─────────────────────────────────────────────────────────────────────────────────────────────
def fmt(n):
    return f"{int(round(n)):,}"


def local(dt, offset):
    return (dt + timedelta(hours=offset)).strftime("%a %d %b %H:%M")


def headline(storm, current):
    affected = {n: c for n, c in current.items() if c["rank"]}
    wind = {n: c for n, c in affected.items() if c["band"] >= 2}
    worst = max((c["band"] for c in affected.values()), default=0)
    if wind:   # lead with the strongest band and where it is: a sum over countries would let a large population
        # under 'possible gale' outweigh a small one under storm-force winds
        top = sorted(n for n, c in wind.items() if c["band"] == worst)
        title = f"TC {storm}: {BAND_LABEL[worst]} forecast for {join(top)}"
    elif affected:
        title = f"TC {storm}: {join(sorted(affected))} inside the track uncertainty only"
    else:
        title = f"TC {storm}: no exposure in the released countries"
    parts = []
    for n, c in sorted(affected.items(), key=lambda kv: (-kv[1]["band"], -key_people(kv[1]))):
        if c["band"] >= 2:
            s = f"{n}: {fmt(c['people'])} people, winds up to {fmt(c['peak_kmph'])} km/h"
            if c["people_cone"]:
                s += f"; {fmt(c['people_cone'])} more in the track uncertainty"
        else:
            s = f"{n}: {fmt(c['people_cone'])} people in the track uncertainty"
        parts.append(s)
    return title, ". ".join(parts) + ("." if parts else ""), worst


def join(names):
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]


def country_facts(c):
    facts = []
    if c["band"] >= 2:
        facts.append(("Strongest winds", f"{BAND_LABEL[c['band']].capitalize()}, up to {fmt(c['peak_kmph'])} km/h ({fmt(c['peak_kt'])} kt)"))
        facts.append(("In wind areas", f"{fmt(c['people'])} people · {fmt(c['buildings'])} buildings"))
    if c["people_cone"] or c["buildings_cone"]:
        facts.append(("In track uncertainty", f"{fmt(c['people_cone'])} people · {fmt(c['buildings_cone'])} buildings"))
    if c["people_flood"] or c["buildings_flood"]:
        facts.append(("In floodplains", f"{fmt(c['people_flood'])} people · {fmt(c['buildings_flood'])} buildings"))
    fac = [(k, v) for k, v in c["facilities"].items() if v[0] or v[1]]
    if fac:
        facts.append(("Facilities", " · ".join(
            f"{k.capitalize()} {fmt(v[0])}" + (f" (+{fmt(v[1])} in track uncertainty)" if v[1] else "")
            for k, v in fac)))
    top = c["regions"][:4]
    if top:
        more = f" + {len(c['regions']) - 4} more" if len(c["regions"]) > 4 else ""
        facts.append(("Most affected", ", ".join(
            f"{r['name']} ({LABEL[r['rank']].lower()}, {fmt(r['people'] or r['people_cone'])})" for r in top) + more))
    return facts


def when_line(issued, track_id, current):
    bits = ([f"Track {track_id}"] if track_id else []) + [f"issued {issued:%d %b %Y %H:%M} UTC"]
    seen = set()
    for n, c in sorted(current.items()):
        if c["rank"] and c["utc_offset"] not in seen:
            seen.add(c["utc_offset"])
            bits.append(f"{n} {local(issued, c['utc_offset'])}")
    return "  ·  ".join(bits)


FOOTER = ("Modelled exposure from the Rapid Exposure Forecast (REF), not observed damage. "
          "Only countries released on the dashboard are shown.")


def tb(text, **kw):
    return {"type": "TextBlock", "text": text, "wrap": True, **kw}


def card(storm, issued, track_id, current, change_list, test=False, since=None):
    title, subtitle, worst = headline(storm, current)
    banner = [tb("PACIFIC  ·  RAPID EXPOSURE FORECAST", size="Small", weight="Bolder", isSubtle=True, spacing="None"),
              tb(title, size="Large", weight="Bolder", spacing="Small")]
    if subtitle:
        banner.append(tb(subtitle, spacing="Small"))
    if test:
        banner.append(tb("Test message: not a new alert", size="Small", weight="Bolder", color="Accent"))
    body = [{"type": "Container", "style": STYLE(worst), "bleed": True, "items": banner},
            tb(when_line(issued, track_id, current), size="Small", isSubtle=True, spacing="Small"),
            tb("WHAT CHANGED", weight="Bolder", size="Small", isSubtle=True, spacing="Large")]
    for kind, _, text in change_list or [("same", None, f"No significant change since {since or 'the last alert'}")]:
        tag, color = TAG.get(kind, ("SAME", "Default"))
        body.append({"type": "ColumnSet", "spacing": "Small", "columns": [
            {"type": "Column", "width": "70px", "items": [tb(tag, size="Small", weight="Bolder", color=color)]},
            {"type": "Column", "width": "stretch", "items": [tb(text)]}]})
    shown = sorted(((n, c) for n, c in current.items() if c["rank"]), key=lambda kv: (-kv[1]["band"], -key_people(kv[1])))
    if shown:
        body.append(tb("COUNTRIES", weight="Bolder", size="Small", isSubtle=True, spacing="Large"))
    for name, c in shown:
        body.append({"type": "Container", "separator": True, "spacing": "Medium", "items": [
            {"type": "ColumnSet", "columns": [
                {"type": "Column", "width": "stretch", "items": [tb(name, size="Medium", weight="Bolder")]},
                {"type": "Column", "width": "auto", "verticalContentAlignment": "Center",
                 "items": [tb(BAND_LABEL[c["band"]].capitalize(), weight="Bolder", color=COLOR(c["band"]))]}]},
            {"type": "FactSet", "spacing": "Small", "facts": [{"title": k, "value": v} for k, v in country_facts(c)]}]})
    body.append(tb(FOOTER, size="Small", isSubtle=True, spacing="Large"))
    actions = [{"type": "Action.OpenUrl", "title": f"{n} dashboard", "url": f"{DASHBOARD}/{c['slug']}"}
               for n, c in shown if c["slug"]][:3]
    return {"$schema": "http://adaptivecards.io/schemas/adaptive-card.json", "type": "AdaptiveCard",
            "version": "1.4", "msteams": {"width": "Full"}, "body": body, "actions": actions}


def email_text(storm, cyclone_name, issued, track_id, current, change_list, since=None, folder=""):
    title, subtitle, _ = headline(storm, current)
    lines = [title, subtitle, "", when_line(issued, track_id, current), "", "What changed:"]
    lines += [f"  {TAG[k][0]:7} {t}" for k, _, t in change_list] or [
        f"  No significant change since {since or 'the last alert'} (no Teams post)"]
    for name, c in sorted(((n, c) for n, c in current.items() if c["rank"]), key=lambda kv: -kv[1]["band"]):
        lines += ["", f"{name}: {BAND_LABEL[c['band']].capitalize()}"] + [f"  {k}: {v}" for k, v in country_facts(c)]
        if c["slug"]:
            lines.append(f"  Dashboard: {DASHBOARD}/{c['slug']}")
    lines += ["", f"Run {cyclone_name}" + (f", outputs in {folder}" if folder else ""), "", FOOTER]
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


def evaluate(folder, state, env, track_id=None):
    """Everything about one run; does not send or change state. storm_state is what to save if delivered."""
    storm, cyclone_name, issued = run_info(folder)
    current = summarise(folder, publish_ids(env))
    st = state.get(storm.lower(), {})
    change_list, streak = changes(st.get("snapshot"), current, st.get("clear_streak", {}), env, storm)
    since = st.get("last_alert")
    title, _, _ = headline(storm, current)
    # every change is posted (an "eased" one too, when nothing is left affected); without a change, only when
    # TEAMS_ONLY_ON_CHANGE=0 and something is affected
    teams_due = bool(change_list) or (env.get("TEAMS_ONLY_ON_CHANGE", "1") != "1"
                                      and any(c["rank"] for c in current.values()))
    new_st = dict(st, clear_streak=streak, last_evaluated=cyclone_name)
    if change_list:
        new_st.update(snapshot=snapshot(current, st.get("snapshot"), streak), last_alert=f"track {track_id or cyclone_name}"
                      f" ({issued:%d %b %H:%MZ})")
    return {"storm": storm, "cyclone_name": cyclone_name, "issued": issued, "current": current,
            "changes": change_list, "since": since, "title": title, "teams_due": teams_due,
            "already": st.get("last_evaluated") == cyclone_name, "storm_state": new_st,
            "card": card(storm, issued, track_id, current, change_list, since=since),
            "text": email_text(storm, cyclone_name, issued, track_id, current, change_list, since, folder)}


def cmd_advise(folder, track_id, env):
    path = state_path(env)
    state = load_state(path)
    ev = evaluate(folder, state, env, track_id)
    if ev["already"]:
        print(f"alert for {ev['cyclone_name']} already handled (a repair upload), nothing sent")
        return 0
    if not any(c["rank"] for c in ev["current"].values()) and not ev["changes"]:
        print(f"{ev['cyclone_name']}: no exposure in the released countries, no alert")
        state[ev["storm"].lower()] = ev["storm_state"]
        save_state(path, state)
        return 0
    subject = ev["title"]
    teams_on = bool(env.get("TEAMS_WEBHOOK_URL", "").strip())
    delivered, teams_ok = False, not (ev["teams_due"] and teams_on)
    if notify_email.recipients(env):
        sent, how = notify_email.send(subject, ev["text"], env)
        print(f"email '{subject}': {'sent via ' if sent else 'NOT sent: '}{how}")
        delivered |= sent
    if ev["teams_due"] and teams_on:
        sent, how = notify_email.send_teams(subject, ev["text"], env, card=ev["card"])
        print(f"teams '{subject}': {'sent via ' if sent else 'NOT sent: '}{how}")
        delivered |= sent
        teams_ok = sent
    elif teams_on:
        print("teams: no significant change since the last alert, not posted")
    if not notify_email.recipients(env) and not teams_on:
        print("NOT sent: neither NOTIFY_EMAIL nor TEAMS_WEBHOOK_URL is set")
        return 0
    if delivered and teams_ok:        # a card that did not reach Teams is retried against the same baseline
        state[ev["storm"].lower()] = ev["storm_state"]
        save_state(path, state)
    return 0 if delivered else 1


PREVIEW_HTML = """<!DOCTYPE html><html><head><meta charset="utf-8"><title>REF alert preview</title>
<script src="https://unpkg.com/adaptivecards@3.0.4/dist/adaptivecards.min.js"></script>
<style>body{font-family:Segoe UI,system-ui,sans-serif;background:#f3f2f1;margin:24px;color:#242424}
.run{display:flex;gap:24px;margin-bottom:40px;align-items:flex-start}.card{width:560px;background:#fff;
border-radius:6px;box-shadow:0 1px 4px #0002;overflow:hidden}.meta{width:520px}pre{white-space:pre-wrap;
font-size:12px;background:#fff;padding:12px;border-radius:6px}h2{font-size:16px;margin:0 0 6px}
.silent{opacity:.55}.tag{font-weight:600}</style></head><body><h1>REF alert preview</h1><p>%INTRO%</p>%RUNS%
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
    def when(f):
        return run_info(f)[2]
    folders = sorted(folders, key=when)
    os.makedirs(out, exist_ok=True)
    state, runs = {}, []
    for i, f in enumerate(folders):
        ev = evaluate(f, state, env)
        has = any(c["rank"] for c in ev["current"].values())
        posts = ev["teams_due"]
        state[ev["storm"].lower()] = ev["storm_state"]
        base = os.path.join(out, ev["cyclone_name"])
        with open(base + ".card.json", "w") as fh:
            json.dump(ev["card"], fh, indent=2, ensure_ascii=False)
        with open(base + ".email.txt", "w") as fh:
            fh.write(ev["text"])
        print(f"{ev['cyclone_name']}: Teams {'POST' if posts else 'silent'}; email {'yes' if has or ev['changes'] else 'no'}"
              + "".join(f"\n    {TAG[k][0]:7} {t}" for k, _, t in ev["changes"]))
        cid = f"c{i}"
        runs.append(f"<div class='run{'' if posts else ' silent'}'><div><h2>{html.escape(ev['cyclone_name'])} — Teams "
                    f"{'posts this card' if posts else 'stays silent (email only)'}</h2><div class='card' id='{cid}'></div>"
                    f"<script type='application/json' data-target='{cid}'>{html.escape(json.dumps(ev['card']), quote=False)}"
                    f"</script></div><div class='meta'><h2>Email</h2><pre>{html.escape(ev['text'])}</pre></div></div>")
    intro = (f"{len(folders)} runs replayed in time order against an empty state, with PUBLISH_COUNTRIES="
             f"{','.join(map(str, sorted(publish_ids(env))))}. Faded cards would not be posted to Teams. Nothing was sent.")
    with open(os.path.join(out, "preview.html"), "w") as fh:
        fh.write(PREVIEW_HTML.replace("%INTRO%", html.escape(intro)).replace("%RUNS%", "\n".join(runs)))
    print(f"wrote {os.path.join(out, 'preview.html')}")
    return 0


def cmd_teams_test(folder, env):
    storm, cyclone_name, issued = run_info(folder)
    current = summarise(folder, publish_ids(env))
    c = card(storm, issued, None, current, [], test=True, since="(test)")
    sent, how = notify_email.send_teams(f"Test: {cyclone_name}", "", env, card=c)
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
