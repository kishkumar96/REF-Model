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
  alert, a country or a populated region newly affected, a country's wind band going up, people affected changing by
  25 % and at least 50, or a drop or clearing that has lasted 2 tracks in a row.
- Bands come from the modelled peak wind (gale 34-47 kt, storm 48-63 kt, hurricane 64+ kt), not from REF's class
  names, because "Radius of Maximum Winds" says where a region is, not how strong the wind is.
- Only countries in `PUBLISH_COUNTRIES` are shown. A withheld country is never named.

Check a card before it goes out (nothing is sent, no state is saved):

```bash
PUBLISH_COUNTRIES=3,4,5,2 python3 ref_alert.py preview outputs/2026*Xavier* --out /tmp/xavier_preview
# open /tmp/xavier_preview/preview.html
python3 ref_alert.py teams-test outputs/<run folder>    # posts one card to Teams, marked as a test
```

Settings (in `.env`): `TEAMS_ONLY_ON_CHANGE` (1), `CLEAR_TRACKS` (2), `CHANGE_PCT` (25), `CHANGE_MIN_PEOPLE` (50),
`NOTIFY_ON_START` (`email`: the "new track" message goes by email only; `all`; `off`), `ALERT_STATE_FILE`
(`.watch_alerts.json`). If the impact alert cannot be delivered, the watcher sends its old plain upload message.
