#!/usr/bin/env bash
# watch_tracks.sh - run REF for any new cyclone track, then push the run to the Pacific Disaster API.
#
#   ./watch_tracks.sh              check once; run + push anything new
#   ./watch_tracks.sh --dry-run    show what it would do, change nothing
#
# A track is "new" if it was issued in the last MAX_AGE_H hours (default 48) and the server has
# no model run named "Rapid Exposure Forecast - TC <name> <stamp>" yet. The server is the record,
# so there is no state file. A track whose run keeps failing is retried MAX_TRIES times, then left.
# The retries wait RETRY_WAIT_MIN minutes after each failure (default "30 120": the 2nd try 30 min after
# the 1st, the 3rd 2 h after the 2nd), so a short RiskScape outage does not use them all up. A failed
# track is not retried once a newer track of the same storm exists, and its last failure then goes by
# email only, not to Teams: the newer run replaces it. After a failure card in Teams, the next good run
# of that storm posts an all-clear card, so the chat sees the problem was fixed.
#
# .env needs API_KEY (RiskScape) and either
#   PARTNER_USERNAME + PARTNER_PASSWORD   (a fresh token is fetched every check; best, tokens expire in 2 days)
# or PARTNER_API_TOKEN (will stop working after 2 days).
#
# Schedule it (every 15 minutes):  crontab -e  and add
#   */15 * * * * /home/kishank/REF-Model/watch_tracks.sh >> /home/kishank/REF-Model/watch.log 2>&1

set -u
cd "$(dirname "$0")"
exec 9>.watch.lock
flock -n 9 || { echo "$(date -u +%FT%TZ) another check is still running, skipping"; exit 0; }

DRY=0; [ "${1:-}" = "--dry-run" ] && DRY=1
[ -f .env ] || { echo "$(date -u +%FT%TZ) ERROR: .env is missing in $(pwd)"; exit 1; }
set -a; . ./.env; set +a
[ -n "${API_KEY:-}" ] || { echo "$(date -u +%FT%TZ) ERROR: API_KEY is empty in .env"; exit 1; }
CAN_PUSH=1
if [ -z "${PARTNER_API_TOKEN:-}" ] && { [ -z "${PARTNER_USERNAME:-}" ] || [ -z "${PARTNER_PASSWORD:-}" ]; }; then
  CAN_PUSH=0
  echo "$(date -u +%FT%TZ) WARNING: no Pacific API login or token in .env: will run REF and keep the outputs, but not upload"
fi
BASE=https://pacific-disaster-api.spc.int/partner_api
P=$BASE/v1
MAX_AGE_H="${MAX_AGE_H:-48}"
MAX_TRIES="${MAX_TRIES:-3}"
RETRY_WAIT_MIN="${RETRY_WAIT_MIN:-30 120}"   # minutes to wait after the 1st, 2nd, ... failure (the last value repeats)
MAX_PUSH_TRIES="${MAX_PUSH_TRIES:-12}"   # failed uploads are retried every check, for about 3 hours
export PATH="/usr/bin:$PATH"
MAX_ALERT_TRIES="${MAX_ALERT_TRIES:-12}"   # an undelivered impact alert is retried every check, for about 3 hours
mkdir -p .watch_failed .watch_done .watch_pushfail .watch_alertpending .watch_alarm
log() { echo "$(date -u +%FT%TZ) $*"; }

get_token() {
  if [ -n "${PARTNER_USERNAME:-}" ] && [ -n "${PARTNER_PASSWORD:-}" ]; then
    curl -s -m 30 -X POST "$BASE/api-token-auth/" \
      --data-urlencode "username=$PARTNER_USERNAME" --data-urlencode "password=$PARTNER_PASSWORD" \
      | python3 -I -c 'import json,sys; print(json.load(sys.stdin).get("token",""))' 2>/dev/null
  else
    echo "${PARTNER_API_TOKEN:-}"
  fi
}

# notify "<subject>" "<message>" ["<chat text>" ["<icon>" ["<chat title>"]]]: email NOTIFY_EMAIL (comma-separated) and/or post to Teams (TEAMS_WEBHOOK_URL).
# First the same route forecast_watchdog.py uses (SendGrid, then the SPC relay: see notify_email.py), which
# does not depend on the Pacific API, so an upload failure can still be reported when the API is the problem.
# Only if nothing was delivered and NOTIFY_EMAIL is set, the Pacific API's own mailer. Does nothing if neither
# NOTIFY_EMAIL nor TEAMS_WEBHOOK_URL is set; never stops the watcher.
notify() {
  [ -n "${NOTIFY_EMAIL:-}" ] || [ -n "${TEAMS_WEBHOOK_URL:-}" ] || return 0
  [ "$DRY" = 1 ] && return 0
  local result
  if result="$(python3 -I "$(dirname "$0")/notify_email.py" "$1" "$2" "${3:-}" "${4:-}" "${5:-}" 2>&1)"; then log "  $result"; return 0; fi
  [ -n "${NOTIFY_EMAIL:-}" ] || { log "  $result"; return 0; }   # Teams only: the API mailer is email
  log "  $result; trying the Pacific API mailer"
  local tok; tok="$(get_token)"; [ -n "$tok" ] || { log "  no token for the API mailer either: email not sent"; return 0; }
  local body; body=$(python3 -I -c 'import json,sys; print(json.dumps({"recipients": [a.strip() for a in sys.argv[1].split(",") if a.strip()], "subject": sys.argv[2], "message": sys.argv[3]}))' "$NOTIFY_EMAIL" "$1" "$2")
  local code; code=$(curl -s -m 30 -o /dev/null -w '%{http_code}' -X POST -H "Authorization: Token $tok" -H "Content-Type: application/json" -d "$body" "$P/mailer/send/")
  log "  email '$1' via the API mailer: HTTP $code"
}

# Words for the chat, which has readers outside the team: "TC Zita" from 2026122206_Zita (a depression such as
# TD04F keeps its code), and "22 Dec 06:00 UTC" from an issue time.
storm_label() { local s="${1#*_}"; case "$s" in TD[0-9]*) echo "$s" ;; *) echo "TC $s" ;; esac; }
adv_time() { date -u -d "$1" '+%-d %b %H:%M UTC' 2>/dev/null || echo "$1"; }
# issue time from a track name such as 2026122206_Zita (for the all-clear, which only has the name)
name_time() { local t="${1%%_*}"; adv_time "${t:0:4}-${t:4:2}-${t:6:2}T${t:8:2}:00:00Z"; }

# failure_cause <REF.sh output>: one plain sentence on why the run did not produce results
failure_cause() {
  local code; code=$(echo "$1" | grep -o 'Error code:[A-Z_]*' | head -1 | cut -d: -f2)
  case "$code" in
    PROJECT_FAILED_TO_BUILD) echo "The RiskScape Platform could not load the model (project failed to build)."; return ;;
    ?*) echo "The RiskScape Platform reported an error (${code})."; return ;;
  esac
  if echo "$1" | grep -q "timed out"; then echo "The RiskScape Platform did not finish the run in time."
  elif echo "$1" | grep -q "Model run not created"; then echo "The RiskScape Platform did not accept the run."
  elif echo "$1" | grep -q "status request failed"; then echo "The RiskScape Platform stopped answering during the run."
  elif echo "$1" | grep -q "FAILED (state"; then echo "The model run failed on the RiskScape Platform."
  else echo "The run finished without producing results."; fi
}

# raise_alarm <name>: a failure card about this storm went to Teams, so its next good run posts an all-clear
raise_alarm() { [ "$DRY" = 1 ] || echo "$1" > ".watch_alarm/${1#*_}"; }

# all_clear <name>: after a good run, the all-clear for an earlier failure card of the same storm (if within 7 days)
all_clear() {
  local f=".watch_alarm/${1#*_}" failed age
  [ -f "$f" ] || return 0
  failed=$(cat "$f"); age=$(( $(date +%s) - $(stat -c %Y "$f") )); rm -f "$f"
  [ "$age" -lt 604800 ] || return 0    # a stale marker (the storm ended long ago, or a reused name): drop it
  notify "REF back to normal: $1" "The REF run for $1 finished and was handled, after the earlier failure for $failed. Forecasts for this storm are running again." \
    "The exposure forecast for the $(name_time "$1") advisory ran. Forecasts for this storm are running again." "✅" \
    "$(storm_label "$1"): exposure forecasts are running again"
}

# plain_uploaded <id> <name> <dir>: the old upload message, used when the impact alert cannot be sent
plain_uploaded() {
  notify "REF run uploaded: $2" "The REF run for $2 (track $1) finished and is on the Pacific Disaster API. Outputs are in $3." "The exposure forecast for the $(name_time "$2") advisory is on the Pacific Disaster API." "✅" "$(storm_label "$2"): exposure forecast is on the dashboard"
}

# send_alert <id> <name> <dir>: the impact alert (ref_alert.py). Returns 0 when done (sent, nothing due, or the
# script broke and the plain message went instead), 1 when it should be retried at the next check.
send_alert() {
  local out rc; out="$(python3 -I ref_alert.py advise "$3" --track-id "$1" 2>&1)"; rc=$?
  echo "$out" | while IFS= read -r l; do log "  $l"; done
  [ "$rc" = 0 ] && return 0
  [ "$rc" = 1 ] && return 1
  log "  ref_alert.py broke (exit $rc); sending the plain upload message"
  plain_uploaded "$1" "$2" "$3"
  return 0
}

# impact alerts that were not delivered, retried before anything new (a newer run of the same storm then
# supersedes them, which ref_alert.py knows). The marker holds "<attempts> <dir> <name>".
if [ "$DRY" = 0 ]; then
  for f in .watch_alertpending/*; do
    [ -f "$f" ] || continue
    aid=$(basename "$f"); read -r n adir aname < "$f"
    log "track $aid ($aname): retrying the impact alert (attempt $((n + 1))/$MAX_ALERT_TRIES)"
    if send_alert "$aid" "$aname" "$adir"; then rm -f "$f"
    elif [ $((n + 1)) -ge "$MAX_ALERT_TRIES" ]; then
      rm -f "$f"; log "  impact alert for track $aid not delivered after $MAX_ALERT_TRIES tries; sending the plain message"
      plain_uploaded "$aid" "$aname" "$adir"
    else echo "$((n + 1)) $adir $aname" > "$f"; fi
  done
fi

# retry_wait <failures>: minutes to wait before the next try, from RETRY_WAIT_MIN
retry_wait() {
  local w last=0 i=0
  for w in $RETRY_WAIT_MIN; do i=$((i + 1)); last=$w; [ "$i" -ge "$1" ] && break; done
  echo "$last"
}

# new tracks, oldest first: "<id> <cyclone_name> <issued_time> <superseded> <last good>", superseded = 1 when
# the API has a later-issued track of the same storm (the part of the name after the stamp), last good = the
# issue time of the latest earlier track of that storm handled here (.watch_done), or "-"
NEW=$(python3 -I - "$MAX_AGE_H" "$P" "${OUTPUT_DIR:-outputs}" <<'PY'
import json, os, subprocess, sys
from datetime import datetime, timezone, timedelta
max_age, P, out_dir = float(sys.argv[1]), sys.argv[2], sys.argv[3]
def get(u): return json.loads(subprocess.run(["curl", "-s", "-m", "120", u], capture_output=True, text=True).stdout)
tracks = get(f"{P}/cyclone_track/?format=json")
tracks = tracks.get("results", tracks) if isinstance(tracks, dict) else tracks
runs = {r["name"] for r in get(f"{P}/model_run/?format=json")}
now = datetime.now(timezone.utc)
latest = {}   # storm -> its last issue time
done = {}     # storm -> [(issue time, issued_time text)] of tracks handled here
for t in tracks:
    if not t.get("issued_time") or "_" not in t["cyclone_name"]: continue
    cyc = t["cyclone_name"].partition("_")[2]
    issued = datetime.fromisoformat(t["issued_time"].replace("Z", "+00:00"))
    latest[cyc] = max(latest.get(cyc, issued), issued)
    if os.path.exists(f".watch_done/{t['id']}"): done.setdefault(cyc, []).append((issued, t["issued_time"]))
for t in sorted(tracks, key=lambda t: t["id"]):
    if not t.get("issued_time") or "_" not in t["cyclone_name"]: continue
    issued = datetime.fromisoformat(t["issued_time"].replace("Z", "+00:00"))
    if now - issued > timedelta(hours=max_age): continue
    stamp, _, cyc = t["cyclone_name"].partition("_")
    base = f"Rapid Exposure Forecast - TC {cyc} {stamp}"
    # Handled for good only when a push finished with no failed step (the marker). One country's run
    # existing is NOT enough: another country's upload may have failed or stopped partway, and the
    # push repairs that country by country.
    if os.path.exists(f".watch_done/{t['id']}"): continue
    has_run = any(n == base or n.startswith(base + " (") for n in runs)
    has_outputs = os.path.exists(f"{out_dir}/{t['cyclone_name']}_{issued.strftime('%Y%m%dT%H%M%SZ')}/regional-summary.csv")
    # Runs but no outputs here: it was handled before this check existed and there is nothing to repair from
    if has_run and not has_outputs: continue
    good = max((d for d in done.get(cyc, []) if d[0] < issued), default=(None, "-"))[1]
    print(t["id"], t["cyclone_name"], t["issued_time"], int(latest[cyc] > issued), good)
PY
) || { log "could not read the track list, will try again next time"; exit 1; }

if [ -z "$NEW" ]; then log "no new tracks"; exit 0; fi

echo "$NEW" | while read -r id name issued superseded lastgood; do
  storm=$(storm_label "$name"); when=$(adv_time "$issued"); REFOUT=""
  if [ "$lastgood" = - ]; then shown="No earlier forecast for this storm has run."
  else shown="The last forecast that ran for $storm was for the $(adv_time "$lastgood") advisory."; fi
  tries=$(cat ".watch_failed/$id" 2>/dev/null || echo 0)
  if [ "$tries" -ge "$MAX_TRIES" ]; then log "track $id ($name): failed $tries times, giving up (delete .watch_failed/$id to retry)"; continue; fi
  if [ "$tries" -gt 0 ] && [ "$superseded" = 1 ]; then
    # a newer track of this storm replaces it: stop retrying, and tell email only (the newer run is what counts)
    log "track $id ($name): failed $tries times and a newer track of this storm exists, not retried"
    [ "$DRY" = 1 ] && continue
    echo "$MAX_TRIES" > ".watch_failed/$id"
    TEAMS_WEBHOOK_URL= notify "REF run skipped: $name" "The REF run for track $name (id $id) failed $tries times and was not retried, because a newer track of the same storm is available. See watch.log on the server."
    continue
  fi
  if [ "$tries" -gt 0 ]; then
    wait_min=$(retry_wait "$tries")
    age_min=$(( ($(date +%s) - $(stat -c %Y ".watch_failed/$id")) / 60 ))
    if [ "$age_min" -lt "$wait_min" ]; then log "track $id ($name): failed $tries times, next try in $((wait_min - age_min)) min"; continue; fi
  fi
  dir="${OUTPUT_DIR:-outputs}/${name}_$(date -u -d "$issued" +%Y%m%dT%H%M%SZ)"
  pushfails=$(cat ".watch_pushfail/$id" 2>/dev/null || echo 0)
  if [ "$pushfails" -ge "$MAX_PUSH_TRIES" ]; then log "track $id ($name): upload failed $pushfails times, giving up (delete .watch_pushfail/$id to retry)"; continue; fi
  if [ -f "$dir/regional-summary.csv" ]; then FRESH=0; log "track $id ($name, issued $issued): unfinished, checking the upload"; else FRESH=1; log "track $id ($name, issued $issued): new"; fi
  # NOTIFY_ON_START: email (default: the email list hears a run has started, the Teams channel only gets the impact
  # card), all (Teams too), off
  if [ "$tries" = 0 ] && [ "$FRESH" = 1 ] && [ "${NOTIFY_ON_START:-email}" != off ]; then
    if [ "${NOTIFY_ON_START:-email}" = all ]; then
      notify "New cyclone track: $name" "A new track $name (id $id, issued $issued) is available. REF is starting now; you will get another message when the run is on the dashboard." "The exposure forecast is starting now. You'll get another message when it is on the dashboard." "🌀" "$storm: new advisory issued $when"
    else
      TEAMS_WEBHOOK_URL= notify "New cyclone track: $name" "A new track $name (id $id, issued $issued) is available. REF is starting now; you will get another message when the run is on the dashboard."
    fi
  fi
  if [ "$DRY" = 1 ]; then log "  dry run: would run REF.sh then push $dir"; continue; fi

  if [ -f "$dir/regional-summary.csv" ]; then
    log "  outputs already in $dir, skipping the REF run"
  else
    REFOUT="$(TRACK_ID="$id" ./REF.sh 2>&1)"; echo "$REFOUT"
  fi
  if [ ! -f "$dir/regional-summary.csv" ]; then
    echo $((tries + 1)) > ".watch_failed/$id"
    cause=$(failure_cause "${REFOUT:-}")
    log "  REF run failed or produced no outputs (attempt $((tries + 1))/$MAX_TRIES): $cause"
    if [ $((tries + 1)) -ge "$MAX_TRIES" ] && [ "$superseded" = 1 ]; then
      TEAMS_WEBHOOK_URL= notify "REF run FAILED: $name" "The REF run for track $name (id $id) failed $MAX_TRIES times and will not be retried. Last try: $cause A newer track of the same storm is available. See watch.log on the server. Delete .watch_failed/$id to retry."
    elif [ $((tries + 1)) -ge "$MAX_TRIES" ]; then
      notify "REF run FAILED: $name" "The REF run for track $name (id $id) failed $MAX_TRIES times and will not be retried. Last try: $cause See watch.log on the server. Delete .watch_failed/$id to retry." \
        "$cause It was tried $MAX_TRIES times. $shown You'll get a message here when forecasts for this storm are running again." "❌" \
        "$storm: exposure forecast for the $when advisory did not run"
      raise_alarm "$name"
    else log "  next try in $(retry_wait $((tries + 1))) min at the earliest"
    fi
    continue
  fi
  if [ "$CAN_PUSH" = 0 ]; then log "  outputs saved in $dir, not uploaded (no Pacific login)"; continue; fi
  TOKEN="$(get_token)"
  if [ -z "$TOKEN" ]; then log "  could not get a Partner API token, outputs are in $dir; push later"; continue; fi
  OUT="$(PARTNER_API_TOKEN="$TOKEN" python3 -I push_runs.py "$dir" 2>&1)"; RC=$?; echo "$OUT"
  if [ "$RC" = 0 ]; then
    touch ".watch_done/$id"      # every country is complete, or none is published for this storm
    rm -f ".watch_pushfail/$id"
    if echo "$OUT" | grep -qE "created|completing|added run"; then
      # the impact alert: every run by email, a Teams card only when the picture changed. The track is done
      # (.watch_done), so an undelivered alert gets its own marker and is retried at the next checks.
      if ! send_alert "$id" "$name" "$dir"; then
        echo "1 $dir $name" > ".watch_alertpending/$id"
        log "  impact alert not delivered; retried at the next check"
      fi
    elif echo "$OUT" | grep -q "affects no published country"; then
      log "  nothing to upload: the storm affects no published country"
    else
      log "  already complete on the API"
    fi
    all_clear "$name"
  else
    pushfails=$((pushfails + 1)); echo "$pushfails" > ".watch_pushfail/$id"
    log "  push failed (attempt $pushfails/$MAX_PUSH_TRIES); it is retried at the next check, and finishes what was left undone"
    if [ "$pushfails" -ge "$MAX_PUSH_TRIES" ] && [ "$superseded" = 1 ]; then
      TEAMS_WEBHOOK_URL= notify "REF upload GAVE UP: $name" "The REF run for $name (track $id) finished but the upload failed $pushfails times and will not be retried. A newer track of the same storm is available. Outputs are in $dir. See watch.log; delete .watch_pushfail/$id to retry."
    elif [ "$pushfails" -ge "$MAX_PUSH_TRIES" ]; then
      notify "REF upload GAVE UP: $name" "The REF run for $name (track $id) finished but the upload failed $pushfails times and will not be retried. Outputs are in $dir. See watch.log; delete .watch_pushfail/$id to retry." \
        "The forecast ran, but it could not be put on the Pacific Disaster API after $pushfails tries, so the dashboard does not show it. $shown You'll get a message here when forecasts for this storm are running again." "❌" \
        "$storm: exposure forecast for the $when advisory is not on the dashboard"
      raise_alarm "$name"
    elif [ "$pushfails" = 1 ]; then
      # email only: the upload is retried at each check and nearly always completes, so the chat is not told
      TEAMS_WEBHOOK_URL= notify "REF upload FAILED: $name" "The REF run for $name (track $id) finished but the upload did not complete (attempt 1 of $MAX_PUSH_TRIES; token expired?). Outputs are in $dir. It is retried at each check; see watch.log."
    fi
  fi
  rm -f ".watch_failed/$id"
done
