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
  yields a refresh token, stored as a Sealed Secret. The job refreshes the
  access token each run and persists any rotated refresh token (location of
  that persistence is for the builder, since a sealed secret is read-only).
- Backfill: first run pulls as much history as the API allows. Later runs pull
  a rolling window (about 7 days) and upsert.
- Failure handling: a failed run logs and exits non-zero. The next hourly run
  catches up. No alerting in v1.
- Tests: pure-function tests for trip normalization and the tag migration, plus
  a fake-Bouncie sync test, matching the existing pytest style.

## Unknowns to verify (Bouncie docs did not render during research)
- Exact trips endpoint, date-range limit, fields (start coords, timezone).
- Token lifetime and whether the refresh token rotates.
- How far back history goes.

## Left to the builder
Module layout, CronJob manifest details (schedule, concurrencyPolicy: Forbid),
refresh-token persistence mechanism, UI label for the source.

## Delivery
Branch plus PR (no direct pushes to main). New image tag via the existing
drivelog image workflow; CronJob manifest added under
`clusters/dev/apps/drivelog/`.
