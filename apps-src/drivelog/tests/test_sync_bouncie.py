"""Sync tests. Need a scratch Postgres, see test_db.py."""
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from drivelog import db, service, sync_bouncie
from drivelog.bouncie import BouncieSettings
from test_db import _driver_id, conn  # noqa: F401  (fixture)
from test_db import pytestmark  # noqa: F401  (skip without DSN)

FIXTURE = json.load(open(Path(__file__).parent / "fixtures" / "bouncie_trips.json"))
BS = BouncieSettings("drivelog", "s", "http://localhost:8080/callback", 1000)
NOW = datetime(2026, 1, 5, 12, 0, tzinfo=timezone.utc)


class FakeClient:
    def __init__(self, trips=None, vehicles=None, fail=False):
        self.trips = FIXTURE if trips is None else trips
        self._vehicles = vehicles or [{"imei": "000000000000001", "nickName": "Toby car"}]
        self.fail = fail
        self.windows = []

    def vehicles(self):
        return self._vehicles

    def trips_raw(self, imei, start, end, gps_format="geojson"):
        self.windows.append((start, end))
        if self.fail:
            raise RuntimeError("bouncie down")
        return self.trips


def _count(conn, sql):
    with conn.cursor() as cur:
        cur.execute(sql)
        return cur.fetchone()[0]


def test_first_sync_inserts_and_tags_student(conn):
    assert sync_bouncie.run(conn, FakeClient(), BS, NOW) == 3  # the in-progress trip is skipped
    toby = _driver_id(conn, "Toby")
    with conn.cursor() as cur:
        cur.execute("SELECT car_id, car_name FROM drivelog.bouncie_trips LIMIT 1")
        assert cur.fetchone() == (1000, "Toby car")
        cur.execute("SELECT DISTINCT source, driver_id FROM drivelog.drive_tags")
        assert cur.fetchall() == [("bouncie", toby)]


def test_resync_same_trips_is_idempotent(conn):
    sync_bouncie.run(conn, FakeClient(), BS, NOW)
    assert sync_bouncie.run(conn, FakeClient(), BS, NOW) == 0
    assert _count(conn, "SELECT count(*) FROM drivelog.bouncie_trips") == 3
    assert _count(conn, "SELECT count(*) FROM drivelog.drive_tags") == 3


def test_duplicate_trips_in_one_payload_do_not_duplicate(conn):
    sync_bouncie.run(conn, FakeClient(trips=FIXTURE + FIXTURE), BS, NOW)
    assert _count(conn, "SELECT count(*) FROM drivelog.bouncie_trips") == 3


def test_retag_none_survives_next_sync(conn):
    sync_bouncie.run(conn, FakeClient(), BS, NOW)
    with conn.cursor() as cur:
        cur.execute("SELECT id FROM drivelog.bouncie_trips ORDER BY id LIMIT 1")
        tid = cur.fetchone()[0]
    db.set_tag(conn, "bouncie", tid, None)
    sync_bouncie.run(conn, FakeClient(), BS, NOW)
    assert db.get_tags(conn, "bouncie", [tid]) == {}


def test_retag_me_survives_next_sync(conn):
    sync_bouncie.run(conn, FakeClient(), BS, NOW)
    me = _driver_id(conn, "me")
    with conn.cursor() as cur:
        cur.execute("SELECT id FROM drivelog.bouncie_trips ORDER BY id LIMIT 1")
        tid = cur.fetchone()[0]
    db.set_tag(conn, "bouncie", tid, me)
    sync_bouncie.run(conn, FakeClient(), BS, NOW)
    assert db.get_tags(conn, "bouncie", [tid]) == {tid: me}


def test_client_error_leaves_existing_data_untouched(conn):
    sync_bouncie.run(conn, FakeClient(), BS, NOW)
    with pytest.raises(RuntimeError):
        sync_bouncie.run(conn, FakeClient(fail=True), BS, NOW + timedelta(hours=1))
    assert _count(conn, "SELECT count(*) FROM drivelog.bouncie_trips") == 3
    assert _count(conn, "SELECT count(*) FROM drivelog.drive_tags") == 3


def test_first_run_backfills_30_days_then_resumes_from_last_trip(conn):
    c1 = FakeClient()
    sync_bouncie.run(conn, c1, BS, NOW)
    assert c1.windows[0][0] == NOW - timedelta(days=30)
    c2 = FakeClient()
    sync_bouncie.run(conn, c2, BS, NOW)
    latest_end = datetime(2026, 1, 3, 14, 10, tzinfo=timezone.utc)
    assert c2.windows[0][0] == latest_end - timedelta(days=1)


def test_resume_is_capped_at_30_days(conn):
    sync_bouncie.run(conn, FakeClient(), BS, NOW)
    c = FakeClient()
    sync_bouncie.run(conn, c, BS, NOW + timedelta(days=90))
    assert c.windows[0][0] == NOW + timedelta(days=60)


def test_refresh_token_prefers_stored_unless_seed_changed(conn):
    assert sync_bouncie.resolve_refresh_token(conn, "seed1") == "seed1"
    sync_bouncie.save_refresh_token(conn, "rotated", "seed1")
    assert sync_bouncie.resolve_refresh_token(conn, "seed1") == "rotated"
    assert sync_bouncie.resolve_refresh_token(conn, "seed2") == "seed2"  # re-authorized


def test_requires_exactly_one_vehicle_unless_imei_chosen(conn):
    two = [{"imei": "a", "nickName": "A"}, {"imei": "b", "nickName": "B"}]
    with pytest.raises(RuntimeError):
        sync_bouncie.run(conn, FakeClient(vehicles=two), BS, NOW)
    chosen = BouncieSettings("drivelog", "s", "http://localhost:8080/callback", 1000, imei="b")
    sync_bouncie.run(conn, FakeClient(vehicles=two), chosen, NOW)
    assert _count(conn, "SELECT count(*) FROM drivelog.bouncie_trips WHERE car_name = 'B'") == 3


class CountingConn:
    """Proxy that counts commits, to prove the token and its seed are saved atomically."""

    def __init__(self, conn):
        self._conn, self.commits = conn, 0

    def commit(self):
        self.commits += 1
        self._conn.commit()

    def __getattr__(self, name):
        return getattr(self._conn, name)


def test_refresh_token_and_seed_are_saved_in_one_commit(conn):
    counting = CountingConn(conn)
    sync_bouncie.save_refresh_token(counting, "rotated", "seed1")
    assert counting.commits == 1
    assert sync_bouncie.resolve_refresh_token(conn, "seed1") == "rotated"
