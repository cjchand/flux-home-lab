# TeslaMate

**Purpose**: Tesla vehicle data logging and visualization

TeslaMate is a comprehensive Tesla vehicle data logging and visualization platform. It collects data from Tesla's APIs and provides detailed insights into vehicle usage, efficiency, and performance.

## Features

- **Real-time data collection**: Continuously monitors vehicle status and location
- **Efficiency tracking**: Detailed analysis of energy consumption and efficiency
- **Trip logging**: Automatic recording of all trips with detailed statistics
- **Charging analysis**: Monitor charging sessions and costs
- **Geofencing**: Automatic location-based actions and notifications
- **Grafana dashboards**: Beautiful visualizations of all collected data

## Architecture

TeslaMate includes a complete monitoring stack with PostgreSQL database and Grafana for visualization:

![Teslamate Namespace](../assets/images/teslamate-namespace.png)

## Deployment Overview

The TeslaMate deployment includes a complete monitoring stack:

![teslamate-deployment](../assets/images/home-lab-teslamate-logical.png)

## Components

- **TeslaMate**: Main application for data collection and web interface
- **PostgreSQL**: Database for storing vehicle data
- **Grafana**: Visualization and dashboard platform
- **Nginx**: Reverse proxy and SSL termination 
## Drivelog (Texas driving-hours log)

`drivelog` (`https://drivelog.internal`, source in `apps-src/drivelog/`) tags drives as Toby's and totals
his behind-the-wheel hours toward the Texas 30 h / 10 night requirement. It reads two sources:

- **Teslamate** drives (the two Teslas), read straight from the Teslamate database.
- **Bouncie** trips (Toby's own car), pulled hourly by the `drivelog-bouncie-sync` CronJob
  (`python -m drivelog.sync_bouncie`, `:07` past each hour) into `drivelog.bouncie_trips`.
  New Bouncie trips are tagged as Toby's automatically. Re-tagging a trip to "Me" or "none"
  in the UI sticks; the sync never touches an existing tag decision.

**Bouncie credentials** live in the sealed secret `drivelog-bouncie` (`client-id`, `client-secret`,
`refresh-token`). Bouncie **rotates the refresh token on every refresh** and expires unused ones, so the
sealed `refresh-token` is only a seed: the live token is kept in `drivelog.settings`
(`bouncie_refresh_token`). The job writes it on its own connection the moment it is issued.

**Re-authorize Bouncie** (token lost or expired, or the app credentials changed):

1. Open `https://auth.bouncie.com/dialog/authorize?response_type=code&client_id=drivelog&redirect_uri=http://localhost:8080/callback`,
   sign in and approve. The browser lands on a `localhost:8080/callback?code=...` page that fails to load;
   copy the `code`.
2. `POST https://auth.bouncie.com/oauth/token` (JSON) with `client_id`, `client_secret`,
   `grant_type=authorization_code`, `code`, `redirect_uri` (the same one). Use the **client secret**, not the API key.
3. Reseal the returned `refresh_token` as `refresh-token` in `sealed-secret-bouncie.yaml`. The job sees the
   changed seed and uses it instead of the stored token.

**First rollout order (matters once):** the CronJob is committed with `suspend: true`. Its first run migrates
`drivelog.drive_tags` to a `(source, id)` key, which the previous app image cannot work with. So: (1) merge and let
the `drivelog` image build finish, (2) `kubectl -n teslamate rollout restart deploy/drivelog` and wait for the
**second** pod (Flux restarts it twice), (3) confirm `https://drivelog.internal` loads and a tag click works,
(4) open a PR setting `suspend: false`.

**Run a sync now:** `kubectl -n teslamate create job --from=cronjob/drivelog-bouncie-sync bouncie-manual`,
then `kubectl -n teslamate logs job/bouncie-manual`. A run that fails exits non-zero; the next hourly
run catches up (each run re-reads from the latest stored trip, at most 30 days back).
