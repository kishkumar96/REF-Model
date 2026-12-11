# Rapid Exposure Forecast (REF)

Runs the REF model on RiskScape for a cyclone track from the SPC API, waits for it to finish and downloads the outputs.

## Setup

Put your RiskScape API key in `.env`:

```bash
cp .env.example .env
```

Then edit the top of `REF.sh`:

- `TRACK_ID` - SPC cyclone track id
- `DOWNLOAD_OUTPUTS` - `true` / `false`

List track ids:

```bash
curl -s 'https://pacific-disaster-api.spc.int/partner_api/v1/cyclone_track/?format=json'
```

## Run

```bash
chmod +x REF.sh
./REF.sh
```

Outputs are saved to `outputs/<cyclone>_<issue time>/`.

## Alerts

`watch_tracks.sh` (cron, every 15 minutes) runs REF for each new track and uploads it. After an upload,
`ref_alert.py` sends the impact alert:

- **Email** (`NOTIFY_EMAIL`): every uploaded run, as the record.
- **Teams** (`TEAMS_WEBHOOK_URL`): a card only when the picture changes since the last card for the storm: first
  alert; a country or a populated region newly exposed; a country's wind band going up; people affected changing by
  25 % and at least 50; a drop, or no exposure identified, lasting 2 tracks in a row; hazard data becoming
  incomplete or complete again.
- **Wind classes** keep REF's certainty ("possible storm-force" is not "storm-force") and show their thresholds
  (gale ≥34 kt, storm ≥48 kt, hurricane ≥64 kt), never as "winds up to". Only the radius of maximum winds carries a
  real figure, the forecast peak. Per-class counts come from `total-by-windspeed.csv`.
- **Hazard data quality** (`hazard-intensity-metadata.csv`): a run with missing wind radii gets a warning and is
  always sent, and it does not count towards a drop or a clearing.
- **Withheld countries:** only countries in `PUBLISH_COUNTRIES` are shown, and saved state is filtered by the same
  list, so withholding a country never produces a message about it.
- **Delivery:** a quiet run (nothing due) is done. An undelivered alert is retried at each check
  (`.watch_alertpending/`, up to `MAX_ALERT_TRIES`, then the old plain message). A newer run of the same storm
  supersedes it. If `ref_alert.py` breaks, the plain message goes out at once.
- **Warning links** (`REF_WARNING_LINKS=1`, off by default): each country gets a link to the agency whose official
  warnings apply (`WARNINGS` in `ref_alert.py`). These are not confirmed: Tonga and Vanuatu link their met
  services; Cook Islands and Samoa link RSMC Nadi. Check them before turning this on.

Check a card before it goes out (nothing is sent, no state is saved):

```bash
PUBLISH_COUNTRIES=3,4,5,2 python3 ref_alert.py preview outputs/2026*Xavier* --out /tmp/xavier_preview
# open /tmp/xavier_preview/preview.html
python3 ref_alert.py teams-test outputs/<run folder>    # posts one card to Teams, marked as a test
```

Settings (in `.env`): `TEAMS_ONLY_ON_CHANGE` (1), `CLEAR_TRACKS` (2), `CHANGE_PCT` (25), `CHANGE_MIN_PEOPLE` (50),
`MAX_ALERT_TRIES` (12), `NOTIFY_ON_START` (`email`: the "new track" message goes by email only; `all`; `off`),
`REF_WARNING_LINKS` (0), `REF_DASHBOARD_URL`, `REF_TRACK_LOOKUP` (1: read the track's forecast window from the
API), `ALERT_STATE_FILE` (`.watch_alerts.json`).
