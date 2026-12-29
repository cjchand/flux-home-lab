# Drivelog Bouncie Source Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Pull Toby's Bouncie trips hourly into drivelog so they show up, auto-tagged to him, beside Teslamate drives.

**Architecture:** A new CronJob runs `python -m drivelog.sync_bouncie` from the existing image. It upserts trips into `drivelog.bouncie_trips`. `db.fetch_drives` and the lifetime query `UNION ALL` Teslamate drives with those trips, so `service.py`, totals and the template keep working. Tags become keyed by `(source, drive_id)`.

**Tech Stack:** Python 3.12, FastAPI, psycopg3, httpx (new runtime dependency), pytest, Kubernetes CronJob, Sealed Secrets.

**Spec:** `docs/superpowers/specs/2026-12-29-drivelog-bouncie-source-design.md`

## Global Constraints

- Work on branch `feat/drivelog-bouncie`, merge by PR. No pushes to main.
- Never commit a plaintext secret. Seal with `kubeseal` (see CLAUDE.md).
- Never commit real trip data. The repo is public and the data is a minor's location trace. Fixtures use invented coordinates.
- Teslamate tables stay read-only. All writes go to the `drivelog` schema.
- Timestamps are stored as naive UTC, like Teslamate's.
- Existing Teslamate drives, tags and totals must not change behavior. Existing `tests/` keep passing unmodified, except where a task says otherwise.
- Bouncie trips are tagged `student` only when first inserted. The sync never overwrites or re-creates a tag afterwards.
- One Bouncie vehicle is supported. Its `car_id` is the constant `1000`, which cannot collide with Teslamate's small ids.
- Bouncie API shape is unverified (docs did not render). Task 1 settles it before Tasks 4-5 are written to the real shape.

## Review Focus

1. A Teslamate drive and a Bouncie trip with the same numeric id must not share a tag or a daily-cap allocation. (Tasks 2, 3)
2. A trip re-tagged "me" or "none" in the UI stays that way after the next sync. (Task 4)
3. The same trip returned twice, or by overlapping windows, never duplicates. (Task 4)
4. A trip with no start coordinates still gets a day/night split, from the home fallback. (Task 3)
5. A Bouncie 401, 5xx or malformed response exits non-zero and leaves already-stored trips and tags untouched. (Task 5)
6. Filtering to a Teslamate car hides Bouncie trips, and filtering to his car hides Teslamate drives. (Tasks 2, 3)

---

### Task 1: Verify the Bouncie API (needs the user)

**Files:**
- Modify: `docs/superpowers/specs/2026-12-29-drivelog-bouncie-source-design.md` (replace the "Unknowns" section with findings)
- Create: `apps-src/drivelog/tests/fixtures/bouncie_trips.json` (hand-written, invented coordinates, real field names)

**Interfaces:**
- Produces: the recorded answers every later task needs: trips endpoint and query params, trip field names (id, start/end time and zone, start coordinates, distance), auth flow, token lifetime, whether the refresh token rotates, history limit, vehicle name field.

- [ ] **Step 1:** `git switch -c feat/drivelog-bouncie`.
- [ ] **Step 2:** Ask the user to register an app at the Bouncie developer portal and give you the client id, client secret and authorization code (or access token) in the session. Never write them into the repo.
- [ ] **Step 3:** In the scratchpad directory, write a throwaway script that authenticates and prints one raw trips response with coordinates redacted. Record the findings from Step 2 in the spec's Unknowns section.
- [ ] **Step 4:** Write `bouncie_trips.json` with the real field names and invented values. Include one trip that crosses local midnight, one with no coordinates, and one in progress (no end time).
- [ ] **Step 5:** Commit the spec update and fixture. Stop and tell the user if the findings contradict the spec, for example if there is no per-trip start location, or the token never refreshes.

### Task 2: Schema and data layer

**Files:**
- Modify: `apps-src/drivelog/drivelog/sql/bootstrap.sql`, `apps-src/drivelog/drivelog/db.py`
- Test: `apps-src/drivelog/tests/test_db.py` (needs `DRIVELOG_TEST_DSN`, see that file's docstring)

**Interfaces:**
- Produces:
  - Table `drivelog.bouncie_trips(id bigserial PK, trip_key text UNIQUE NOT NULL, car_id integer NOT NULL, car_name text, start_date timestamp NOT NULL, end_date timestamp NOT NULL, start_lat float8, start_lon float8, start_label text, end_label text)`.
  - `drive_tags` gains `source text NOT NULL DEFAULT 'teslamate'`, primary key `(source, teslamate_drive_id)`. The column keeps its old name.
  - `db.DriveRow` gains a final field `source: str = "teslamate"`.
  - `db.fetch_drives` (signature unchanged) returns both sources, ordered by start.
  - `db.list_cars` includes `(1000, car_name)` when trips exist.
  - `db.set_tag(conn, source: str, drive_id: int, driver_id: int | None) -> None`
  - `db.get_tags(conn, source: str, drive_ids) -> dict[int, int]`

- [ ] **Step 1: Write failing tests** in `test_db.py`:
  - `test_bootstrap_migrates_old_drive_tags`: build the old table shape with a row, run `bootstrap`, assert the row has `source='teslamate'`, the primary key includes `source`, and a second `bootstrap` call is a no-op.
  - `test_fetch_drives_unions_bouncie`: insert one trip, assert `fetch_drives` returns it with `source == "bouncie"`, and that the existing Teslamate fixture rows still come back.
  - `test_same_id_different_source_tags_are_independent`: `set_tag` the same id under both sources with different drivers, assert both read back separately, then clear one.
  - `test_car_filter_separates_sources`: `car_id=1000` returns only Bouncie, `car_id=1` returns only Teslamate.
  - `test_list_cars_includes_bouncie_car`.
- [ ] **Step 2:** Run `cd apps-src/drivelog && python -m pytest tests/test_db.py -q`. Expected: the new tests FAIL.
- [ ] **Step 3: Implement.** The bootstrap migration must be idempotent: add the column with `IF NOT EXISTS`, and swap the primary key only if it doesn't yet include `source`. Wrap the existing `_FETCH_SQL` and `drivelog.drive_tags` join so the tag join matches on `(source, id)`. Use `UNION ALL` with the Bouncie select. Apply the same car filter to both halves.
- [ ] **Step 4:** Run the same command with a scratch Postgres. Expected: all PASS.
- [ ] **Step 5:** Commit `feat(drivelog): bouncie_trips table and source-keyed tags`.

### Task 3: Plumb `source` through service, app and template

**Files:**
- Modify: `apps-src/drivelog/drivelog/service.py`, `apps-src/drivelog/drivelog/app.py`, `apps-src/drivelog/drivelog/templates/index.html`
- Test: `apps-src/drivelog/tests/test_app.py`, and `tests/test_db.py` for the lifetime query

**Interfaces:**
- Consumes: Task 2's `DriveRow.source`, `db.set_tag(conn, source, drive_id, driver_id)`.
- Produces: `POST /tag` accepts a `source` form field (default `"teslamate"`, so old forms still work). `service.fetch_student_drives` returns Bouncie trips too.

- [ ] **Step 1: Write failing tests:**
  - `test_tag_post_passes_source`: post `source=bouncie` and assert `set_tag` received `("bouncie", id, 7)`. A post with no `source` gets `"teslamate"`.
  - `test_same_id_across_sources_not_conflated`: two student-tagged drives with equal `row.id` but different `source`, same day, assert each gets its own `counts_min` and the daily cap applies to their sum. This pins the `first_min` dictionary, which is currently keyed by `row.id` alone.
  - `test_bouncie_drive_without_coords_uses_home_fallback`: a Bouncie `DriveRow` with `start_lat=None` still produces a day/night split.
  - `test_lifetime_includes_bouncie` (DB-gated): a student-tagged Bouncie trip counts in `lifetime_totals`.
- [ ] **Step 2:** Run `python -m pytest tests -q`. Expected: the new tests FAIL.
- [ ] **Step 3: Implement.** Key `first_min` by `(source, id)`. The template's per-row form gets a hidden `source` input. Add a small source label next to the car name (for example "Bouncie") only when `source != "teslamate"`. Extend `_LIFETIME_SQL` with a `UNION ALL` over Bouncie trips joined to tags with `source='bouncie'`.
- [ ] **Step 4:** Run `python -m pytest tests -q`. Expected: all PASS. Fix any older test that built `DriveRow` positionally. The new default keeps them working.
- [ ] **Step 5:** Commit `feat(drivelog): carry drive source through service, tag form and totals`.

### Task 4: Bouncie client and trip normalization

**Files:**
- Create: `apps-src/drivelog/drivelog/bouncie.py`
- Modify: `apps-src/drivelog/pyproject.toml` (add `httpx` to runtime dependencies)
- Test: `apps-src/drivelog/tests/test_bouncie.py`

**Interfaces:**
- Consumes: the Task 1 findings and `tests/fixtures/bouncie_trips.json`.
- Produces:
  - `@dataclass Trip(trip_key: str, start_utc: datetime, end_utc: datetime, start_lat: float | None, start_lon: float | None, start_label: str | None, end_label: str | None, car_name: str | None)`. Datetimes are naive UTC.
  - `normalize_trips(payload: list[dict]) -> list[Trip]`: skips trips with no end time, converts to UTC, and tolerates missing coordinates.
  - `class BouncieClient: __init__(self, settings: BouncieSettings, transport: httpx.BaseTransport | None = None)`, and `fetch_trips(self, since: datetime, until: datetime) -> list[Trip]` which handles auth, pagination and date-range limits as found in Task 1.
  - `@dataclass BouncieSettings`, with `from_env()` reading the `DRIVELOG_BOUNCIE_*` variables Task 1 shows are needed.

- [ ] **Step 1: Write failing tests** against the fixture and `httpx.MockTransport`:
  - `test_normalize_skips_in_progress_trip`
  - `test_normalize_converts_to_naive_utc`
  - `test_normalize_missing_coordinates_gives_none`
  - `test_midnight_crossing_trip_preserved_whole`
  - `test_fetch_trips_splits_window_if_api_limits_range`, if Task 1 found a range limit
  - `test_fetch_trips_raises_on_401_and_on_5xx`
- [ ] **Step 2:** Run `python -m pytest tests/test_bouncie.py -q`. Expected: FAIL (module missing).
- [ ] **Step 3: Implement** to the signatures above. Auth follows Task 1. If the refresh token rotates, `BouncieClient` takes the token from `drivelog.settings` key `bouncie_refresh_token` (falling back to the env seed) and writes back the rotated one. If it doesn't rotate, use the sealed value directly and skip persistence.
- [ ] **Step 4:** Run the tests. Expected: PASS.
- [ ] **Step 5:** Commit `feat(drivelog): Bouncie API client and trip normalization`.

### Task 5: Sync entrypoint with auto-tagging

**Files:**
- Create: `apps-src/drivelog/drivelog/sync_bouncie.py`
- Modify: `apps-src/drivelog/drivelog/db.py` (add `upsert_bouncie_trips`)
- Test: `apps-src/drivelog/tests/test_sync_bouncie.py` (DB-gated)

**Interfaces:**
- Consumes: Task 2 schema, Task 4 `Trip` and `BouncieClient`.
- Produces:
  - `db.upsert_bouncie_trips(conn, trips: list[Trip], car_id: int, student_id: int) -> int`. It upserts on `trip_key`, inserts a `student` tag only for rows that were newly inserted (detect with `RETURNING (xmax = 0)`), and returns the number of new trips.
  - `sync_bouncie.run(conn, client, settings, now: datetime) -> int` (new trip count). The window is the last 7 days, or all available history when the table is empty.
  - `sync_bouncie.main() -> int` for `python -m drivelog.sync_bouncie`: connects, calls `db.bootstrap`, runs, and returns a non-zero exit code on any exception.

- [ ] **Step 1: Write failing tests:**
  - `test_first_sync_inserts_and_tags_student`
  - `test_resync_same_trips_is_idempotent` (count unchanged, no duplicate tags)
  - `test_overlapping_windows_do_not_duplicate`
  - `test_retag_none_survives_next_sync`: after `db.set_tag(..., None)` the next sync leaves the tag absent
  - `test_retag_me_survives_next_sync`
  - `test_client_error_leaves_existing_data_untouched`: a fake client raising on the second page keeps what was stored before the run, and `main()` returns non-zero
- [ ] **Step 2:** Run `python -m pytest tests/test_sync_bouncie.py -q` against the scratch DB. Expected: FAIL.
- [ ] **Step 3: Implement.** Do all writes for one run in a single transaction, so a mid-run failure leaves no partial state. Log one line per run: new trips and total fetched.
- [ ] **Step 4:** Run the whole suite. Expected: PASS.
- [ ] **Step 5:** Commit `feat(drivelog): hourly Bouncie sync entrypoint`.

### Task 6: CronJob, secret and docs

**Files:**
- Create: `clusters/dev/apps/drivelog/cronjob-bouncie-sync.yaml`, `clusters/dev/apps/drivelog/sealed-secret-bouncie.yaml`
- Modify: `clusters/dev/apps/drivelog/kustomization.yaml`, the drivelog section of `docs/`

**Interfaces:**
- Consumes: Task 4's `BouncieSettings` environment variable names and Task 5's entrypoint.

- [ ] **Step 1:** Write the CronJob in namespace `teslamate`: image `ghcr.io/cjchand/drivelog:latest`, `imagePullPolicy: Always`, command `["python","-m","drivelog.sync_bouncie"]`, schedule `7 * * * *`, `concurrencyPolicy: Forbid`, `successfulJobsHistoryLimit: 1`, `failedJobsHistoryLimit: 3`, `restartPolicy: Never`, `backoffLimit: 0`. Copy the DB and tz/home env block from `deployment.yaml`. Read the Bouncie variables from secret `drivelog-bouncie`. Resources as small as the Deployment's.
- [ ] **Step 2:** With the user's values, build the plain Secret in the scratchpad, seal it with the CLAUDE.md `kubeseal` commands, write `sealed-secret-bouncie.yaml`, and delete the plain file.
- [ ] **Step 3:** Add both files to `kustomization.yaml`. Validate with `kubectl kustomize clusters/dev/apps/drivelog`. Expected: renders with no errors and contains the CronJob.
- [ ] **Step 4:** Document the one-time Bouncie authorization and the runbook (re-authorize, trigger a manual run with `kubectl create job --from=cronjob/...`) in the existing drivelog docs.
- [ ] **Step 5:** Commit `feat(drivelog): hourly Bouncie sync CronJob`. Open a PR with `gh pr create`, using the attribution lines from the session.
- [ ] **Step 6:** After merge and the image build, create a job from the CronJob and read its logs. Expected: a new-trips count and exit 0. Open the app and check that his trips appear tagged to Toby.

---

**Rollout note:** the PR builds the image and Flux applies the manifests at about the same time. The first CronJob run could pull the old image and fail with "No module named drivelog.sync_bouncie". The next hourly run recovers, so this is harmless. The new pod's `bootstrap` migrates `drive_tags` while the old pod still runs for a few seconds. Tagging in the old pod fails during that window only.
