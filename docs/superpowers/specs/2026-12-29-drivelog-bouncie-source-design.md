# Drivelog: Bouncie as a second drive source

Date: 2026-12-29. Status: awaiting approval.

## Intent
Toby now has his own car, fitted with a Bouncie tracker. His driving there
must count toward the Texas 30 h / 10 night log, as the Teslamate drives do.
Teslamate only sees the Teslas, so drivelog needs a second drive source.

## Goals
- Bouncie trips appear in the weekly view next to Teslamate drives, with his
  car in the car filter.
- They get the same day/night split, 1 h/day cap and running totals.
- Zero routine effort: no manual import, no per-drive tagging.

## Non-goals / anti-goals
- Not real-time. Hourly freshness is enough.
- No public ingress and no webhooks. drivelog stays internal-only.
- No Bark integration (no public API found).
- Must not change how existing Teslamate drives, tags or totals behave.

## Approaches considered
- **A. Poll the Bouncie API into drivelog (chosen).** Robust to missed runs
  because each poll backfills.
- B. Bouncie webhooks. Rejected: needs internet-reachable endpoint, loses
  trips during any outage.
- C. Manual export/import. Rejected: easy to forget.

## Design (my calls unless marked "decided")
- **Decided:** an hourly Kubernetes CronJob pulls trips from Bouncie. Same
  image as the app, a second entrypoint (`python -m drivelog.sync_bouncie`).
- **Decided:** Bouncie trips are Toby's by default. On first ingest the job
  writes a student tag. Later manual re-tags (me / none) are kept, and the job
  never overwrites an existing tag.
- Storage: new table `drivelog.bouncie_trips` (trip id, vehicle, start/end UTC,
  start lat/lon if the API gives them, labels), upserted by trip id.
- Tag key: `drive_tags` gains a `source` column (`teslamate` | `bouncie`),
  primary key becomes (source, drive id). Existing rows migrate as `teslamate`.
  The migration is idempotent and lives in `bootstrap.sql`.
- Reads: `fetch_drives` unions Teslamate drives and Bouncie trips into the
  existing `DriveRow`. The lifetime query unions the same way. Tag form posts
  gain a `source` field.
- Missing coordinates: fall back to the existing home-coordinate default for
  the day/night split.
- Auth: Bouncie OAuth app registered by the user. One manual authorization
  yields the first refresh token, stored as a Sealed Secret seed. The refresh token
  rotates, so each run reads the current one from `drivelog.settings`
  (`bouncie_refresh_token`, falling back to the seed) and writes the new one back.
- Backfill: first run pulls as much history as the API allows. Later runs pull
  a rolling window (about 7 days) and upsert.
- Failure handling: a failed run logs and exits non-zero. The next hourly run
  catches up. No alerting in v1.
- Tests: pure-function tests for trip normalization and the tag migration, plus
  a fake-Bouncie sync test, matching the existing pytest style.

## Verified against the live API (2026-12-29)
- Auth: OAuth authorization-code flow. `POST https://auth.bouncie.com/oauth/token`
  with JSON `{client_id, client_secret, grant_type, code, redirect_uri}`. The portal's
  **Client secret** goes in `client_secret` (the "API key" is not a bearer token: 401).
  Redirect URI `http://localhost:8080/callback` is accepted; nothing serves it.
- Response: `access_token` (1 h, `expires_in: 3600`), `refresh_token`, `token_type`.
- Refresh: same endpoint, `grant_type=refresh_token`. **The refresh token rotates on
  every refresh**, so each run must persist the new one (in `drivelog.settings`).
- API calls: `Authorization: <access_token>` with **no** `Bearer` prefix.
- `GET https://api.bouncie.dev/v1/vehicles` -> list of `{model{make,name,year}, nickName,
  standardEngine, vin, imei, stats{...}}`.
- `GET https://api.bouncie.dev/v1/trips`: `imei` required; `gps-format`, `starts-after`,
  `ends-before` (ISO-8601 UTC) optional; start/end must be **within one week of each
  other** (400 otherwise), so backfill walks week-sized windows.

## From the Bouncie API spec (docs, not yet seen on a real trip)
- Trip fields: `transactionId` (unique key), `startTime`/`endTime` (ISO UTC), `timeZone`,
  `distance` (miles), `gps` (encoded as `gps-format` = `geojson` | `polyline`), `imei`.
  There are no separate start coordinates: we request `geojson` and read the first point.
- History goes back to 2020-05-21. Refresh tokens expire if unused (hourly sync keeps ours alive).
- Initial backfill: 30 days (the car is new), not "all history".

## Still unverified (first real trip)
- Exact GeoJSON shape of `gps` (assumed LineString, coordinates `[lon, lat]`; a string or an
  object are both handled; anything unparseable falls back to home coordinates).

## Left to the builder
Module layout, CronJob manifest details (schedule, concurrencyPolicy: Forbid),
refresh-token persistence mechanism, UI label for the source.

## Delivery
Branch plus PR (no direct pushes to main). New image tag via the existing
drivelog image workflow; CronJob manifest added under
`clusters/dev/apps/drivelog/`.
