#!/usr/bin/env bash
# watch_tracks.sh - run REF for any new cyclone track, then push the run to the Pacific Disaster API.
#
#   ./watch_tracks.sh              check once; run + push anything new
#   ./watch_tracks.sh --dry-run    show what it would do, change nothing
#
# A track is "new" if it was issued in the last MAX_AGE_H hours (default 48) and the server has
# no model run named "Rapid Exposure Forecast - TC <name> <stamp>" yet. The server is the record,
# so there is no state file. A track whose run keeps failing is retried MAX_TRIES times, then left.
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
MAX_PUSH_TRIES="${MAX_PUSH_TRIES:-12}"   # failed uploads are retried every check, for about 3 hours
export PATH="/usr/bin:$PATH"
mkdir -p .watch_failed .watch_done .watch_pushfail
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

# notify "<subject>" "<message>" ["<chat text>" ["<icon>"]]: email NOTIFY_EMAIL (comma-separated) and/or post to Teams (TEAMS_WEBHOOK_URL).
# First the same route forecast_watchdog.py uses (SendGrid, then the SPC relay: see notify_email.py), which
# does not depend on the Pacific API, so an upload failure can still be reported when the API is the problem.
# Only if nothing was delivered and NOTIFY_EMAIL is set, the Pacific API's own mailer. Does nothing if neither
# NOTIFY_EMAIL nor TEAMS_WEBHOOK_URL is set; never stops the watcher.
notify() {
  [ -n "${NOTIFY_EMAIL:-}" ] || [ -n "${TEAMS_WEBHOOK_URL:-}" ] || return 0
  [ "$DRY" = 1 ] && return 0
  local result
  if result="$(python3 -I "$(dirname "$0")/notify_email.py" "$1" "$2" "${3:-}" "${4:-}" 2>&1)"; then log "  $result"; return 0; fi
  [ -n "${NOTIFY_EMAIL:-}" ] || { log "  $result"; return 0; }   # Teams only: the API mailer is email
  log "  $result; trying the Pacific API mailer"
  local tok; tok="$(get_token)"; [ -n "$tok" ] || { log "  no token for the API mailer either: email not sent"; return 0; }
  local body; body=$(python3 -I -c 'import json,sys; print(json.dumps({"recipients": [a.strip() for a in sys.argv[1].split(",") if a.strip()], "subject": sys.argv[2], "message": sys.argv[3]}))' "$NOTIFY_EMAIL" "$1" "$2")
  local code; code=$(curl -s -m 30 -o /dev/null -w '%{http_code}' -X POST -H "Authorization: Token $tok" -H "Content-Type: application/json" -d "$body" "$P/mailer/send/")
  log "  email '$1' via the API mailer: HTTP $code"
}

# new tracks, oldest first: "<id> <cyclone_name> <issued_time>"
NEW=$(python3 -I - "$MAX_AGE_H" "$P" "${OUTPUT_DIR:-outputs}" <<'PY'
import json, subprocess, sys
from datetime import datetime, timezone, timedelta
max_age, P, out_dir = float(sys.argv[1]), sys.argv[2], sys.argv[3]
def get(u): return json.loads(subprocess.run(["curl", "-s", "-m", "120", u], capture_output=True, text=True).stdout)
tracks = get(f"{P}/cyclone_track/?format=json")
tracks = tracks.get("results", tracks) if isinstance(tracks, dict) else tracks
runs = {r["name"] for r in get(f"{P}/model_run/?format=json")}
import os
now = datetime.now(timezone.utc)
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
    print(t["id"], t["cyclone_name"], t["issued_time"])
PY
) || { log "could not read the track list, will try again next time"; exit 1; }

if [ -z "$NEW" ]; then log "no new tracks"; exit 0; fi

echo "$NEW" | while read -r id name issued; do
  tries=$(cat ".watch_failed/$id" 2>/dev/null || echo 0)
  if [ "$tries" -ge "$MAX_TRIES" ]; then log "track $id ($name): failed $tries times, giving up (delete .watch_failed/$id to retry)"; continue; fi
  dir="${OUTPUT_DIR:-outputs}/${name}_$(date -u -d "$issued" +%Y%m%dT%H%M%SZ)"
  pushfails=$(cat ".watch_pushfail/$id" 2>/dev/null || echo 0)
  if [ "$pushfails" -ge "$MAX_PUSH_TRIES" ]; then log "track $id ($name): upload failed $pushfails times, giving up (delete .watch_pushfail/$id to retry)"; continue; fi
  if [ -f "$dir/regional-summary.csv" ]; then FRESH=0; log "track $id ($name, issued $issued): unfinished, checking the upload"; else FRESH=1; log "track $id ($name, issued $issued): new"; fi
  # NOTIFY_ON_START: email (default: the email list hears a run has started, the Teams channel only gets the impact
  # card), all (Teams too), off
  if [ "$tries" = 0 ] && [ "$FRESH" = 1 ] && [ "${NOTIFY_ON_START:-email}" != off ]; then
    if [ "${NOTIFY_ON_START:-email}" = all ]; then
      notify "New cyclone track: $name" "A new track $name (id $id, issued $issued) is available. REF is starting now; you will get another message when the run is on the dashboard." "Track id $id, issued $issued. REF is starting now." "🌀"
    else
      TEAMS_WEBHOOK_URL= notify "New cyclone track: $name" "A new track $name (id $id, issued $issued) is available. REF is starting now; you will get another message when the run is on the dashboard."
    fi
  fi
  if [ "$DRY" = 1 ]; then log "  dry run: would run REF.sh then push $dir"; continue; fi

  if [ -f "$dir/regional-summary.csv" ]; then
    log "  outputs already in $dir, skipping the REF run"
  else
    TRACK_ID="$id" ./REF.sh
  fi
  if [ ! -f "$dir/regional-summary.csv" ]; then
    echo $((tries + 1)) > ".watch_failed/$id"
    log "  REF run failed or produced no outputs (attempt $((tries + 1))/$MAX_TRIES)"
    [ $((tries + 1)) -ge "$MAX_TRIES" ] && notify "REF run FAILED: $name" "The REF run for track $name (id $id) failed $MAX_TRIES times and will not be retried. See watch.log on the server. Delete .watch_failed/$id to retry." "The REF run for $name (track $id) failed $MAX_TRIES times and will not be retried. Someone needs to look at the watcher on the server." "❌"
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
      # the impact alert (ref_alert.py): every run by email, a Teams card only when the picture changed. If it
      # cannot deliver, or breaks, the plain message below goes out instead (it can also use the API mailer).
      if ALERT="$(python3 -I ref_alert.py advise "$dir" --track-id "$id" 2>&1)"; then
        echo "$ALERT" | while IFS= read -r l; do log "  $l"; done
      else
        echo "$ALERT" | while IFS= read -r l; do log "  $l"; done
        log "  impact alert not delivered; sending the plain upload message"
        notify "REF run uploaded: $name" "The REF run for $name (track $id) finished and is on the Pacific Disaster API. $(echo "$OUT" | grep -E 'model run .* created|completing|added run|created event' | tr '\n' ' ')" "The REF run for $name (track $id) is on the Pacific Disaster API." "✅"
      fi
    elif echo "$OUT" | grep -q "affects no published country"; then
      log "  nothing to upload: the storm affects no published country"
    else
      log "  already complete on the API"
    fi
  else
    pushfails=$((pushfails + 1)); echo "$pushfails" > ".watch_pushfail/$id"
    log "  push failed (attempt $pushfails/$MAX_PUSH_TRIES); it is retried at the next check, and finishes what was left undone"
    if [ "$pushfails" = 1 ] || [ "$pushfails" -ge "$MAX_PUSH_TRIES" ]; then
      notify "REF upload FAILED: $name" "The REF run for $name (track $id) finished but the upload did not complete (attempt $pushfails of $MAX_PUSH_TRIES; token expired?). Outputs are in $dir. It is retried automatically; see watch.log." "The REF run for $name (track $id) finished but the upload did not complete (attempt $pushfails of $MAX_PUSH_TRIES). It is retried automatically." "⚠️"
    fi
  fi
  rm -f ".watch_failed/$id"
done
