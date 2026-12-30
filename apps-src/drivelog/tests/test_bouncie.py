import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from drivelog.bouncie import BouncieClient, BouncieSettings

SETTINGS = BouncieSettings(client_id="drivelog", client_secret="s3cret",
                           redirect_uri="http://localhost:8080/callback", car_id=1000)


def make_client(handler, refresh_token="r0", rotated=None):
    rotated = rotated if rotated is not None else []
    return BouncieClient(SETTINGS, refresh_token, rotated.append,
                         transport=httpx.MockTransport(handler)), rotated


def token_reply(n):
    return httpx.Response(200, json={"access_token": f"a{n}", "refresh_token": f"r{n}",
                                     "expires_in": 3600, "token_type": "Bearer"})


def test_refresh_rotates_and_persists_before_use():
    seen = []

    def handler(req):
        if req.url.path == "/oauth/token":
            body = json.loads(req.content)
            seen.append(("token", body))
            return token_reply(1)
        seen.append(("api", req.headers["authorization"]))
        return httpx.Response(200, json=[{"imei": "123"}])

    client, rotated = make_client(handler)
    assert client.vehicles() == [{"imei": "123"}]
    assert seen[0] == ("token", {"client_id": "drivelog", "client_secret": "s3cret",
                                 "grant_type": "refresh_token", "refresh_token": "r0"})
    assert seen[1] == ("api", "a1")  # raw token, no "Bearer " prefix
    assert rotated == ["r1"]


def test_access_token_reused_within_a_run():
    calls = {"token": 0}

    def handler(req):
        if req.url.path == "/oauth/token":
            calls["token"] += 1
            return token_reply(calls["token"])
        return httpx.Response(200, json=[])

    client, rotated = make_client(handler)
    client.vehicles()
    client.vehicles()
    assert calls["token"] == 1 and rotated == ["r1"]


def test_trips_raw_walks_week_sized_overlapping_windows():
    windows = []

    def handler(req):
        if req.url.path == "/oauth/token":
            return token_reply(1)
        q = req.url.params
        start = datetime.strptime(q["starts-after"], "%Y-%m-%dT%H:%M:%SZ")
        end = datetime.strptime(q["ends-before"], "%Y-%m-%dT%H:%M:%SZ")
        assert end - start < timedelta(days=7)
        windows.append((start, end))
        return httpx.Response(200, json=[])

    client, _ = make_client(handler)
    start = datetime(2026, 12, 1, tzinfo=timezone.utc)
    end = start + timedelta(days=20)
    client.trips_raw("123", start, end)
    assert windows[0][0] == start.replace(tzinfo=None) and windows[-1][1] == end.replace(tzinfo=None)
    for (_, e), (s, _) in zip(windows, windows[1:]):
        assert e - s >= timedelta(hours=12)  # consecutive windows overlap


def test_trip_crossing_a_window_boundary_is_found_once():
    start = datetime(2026, 12, 1, tzinfo=timezone.utc)
    # starts 5 min before the first nominal 6-day boundary, ends 25 min after it
    trip = {"transactionId": "crosser", "startTime": "2026-12-06T23:55:00.000Z",
            "endTime": "2026-12-07T00:25:00.000Z"}

    def handler(req):
        if req.url.path == "/oauth/token":
            return token_reply(1)
        q = req.url.params
        lo = datetime.strptime(q["starts-after"], "%Y-%m-%dT%H:%M:%SZ")
        hi = datetime.strptime(q["ends-before"], "%Y-%m-%dT%H:%M:%SZ")
        t0 = datetime.strptime(trip["startTime"], "%Y-%m-%dT%H:%M:%S.000Z")
        t1 = datetime.strptime(trip["endTime"], "%Y-%m-%dT%H:%M:%S.000Z")
        # Bouncie matches a trip only if it starts after AND ends before the window
        return httpx.Response(200, json=[trip] if lo < t0 and t1 < hi else [])

    client, _ = make_client(handler)
    got = client.trips_raw("123", start, start + timedelta(days=20))
    assert [t["transactionId"] for t in got] == ["crosser"]


def test_api_errors_raise():
    def handler(req):
        if req.url.path == "/oauth/token":
            return token_reply(1)
        return httpx.Response(401, json={"message": "nope"})

    client, _ = make_client(handler)
    with pytest.raises(httpx.HTTPStatusError):
        client.vehicles()


def test_token_endpoint_failure_raises_and_does_not_rotate():
    client, rotated = make_client(lambda req: httpx.Response(400, json={"error": "invalid_grant"}))
    with pytest.raises(httpx.HTTPStatusError):
        client.vehicles()
    assert rotated == []


FIXTURE = json.load(open(__import__("pathlib").Path(__file__).parent / "fixtures" / "bouncie_trips.json"))


def test_normalize_skips_in_progress_trip():
    from drivelog.bouncie import normalize_trips
    keys = [t.trip_key for t in normalize_trips(FIXTURE, "Toby car")]
    assert keys == [FIXTURE[0]["transactionId"], FIXTURE[1]["transactionId"], FIXTURE[2]["transactionId"]]


def test_normalize_converts_to_naive_utc_and_reads_first_point():
    from drivelog.bouncie import normalize_trips
    t = normalize_trips(FIXTURE, "Toby car")[0]
    assert t.start_utc == datetime(2026, 1, 1, 14, 0) and t.end_utc == datetime(2026, 1, 1, 14, 30)
    assert t.start_utc.tzinfo is None
    assert (t.start_lat, t.start_lon) == (33.1, -96.5)  # geojson is [lon, lat]
    assert (t.start_label, t.end_label) == ("33.1000, -96.5000", "33.3000, -96.7000")
    assert t.car_name == "Toby car"


def test_normalize_accepts_geojson_as_string():
    from drivelog.bouncie import normalize_trips
    t = normalize_trips(FIXTURE, None)[1]
    assert (t.start_lat, t.start_lon) == (33.1, -96.5)


def test_normalize_missing_coordinates_gives_none():
    from drivelog.bouncie import normalize_trips
    t = normalize_trips(FIXTURE, None)[2]
    assert (t.start_lat, t.start_lon, t.start_label, t.end_label) == (None, None, None, None)


def test_normalize_keeps_midnight_crossing_trip_whole():
    from drivelog.bouncie import normalize_trips
    # 2026-01-02 05:40-06:20 UTC = Jan 1 23:40 CST -> Jan 2 00:20 CST
    t = normalize_trips(FIXTURE, None)[1]
    assert (t.end_utc - t.start_utc) == timedelta(minutes=40)


def test_normalize_unparseable_gps_does_not_drop_trip():
    from drivelog.bouncie import normalize_trips
    bad = [{**FIXTURE[0], "gps": "_p~iF~ps|U_ulLnnqC_mqN"}]  # polyline, not geojson
    t = normalize_trips(bad, None)[0]
    assert t.start_lat is None and t.trip_key == FIXTURE[0]["transactionId"]


def test_normalize_skips_malformed_trip_and_keeps_the_rest():
    good = FIXTURE[0]
    bad = [
        {"endTime": "2026-01-01T10:00:00.000Z", "startTime": "2026-01-01T09:00:00.000Z"},  # no id
        {"transactionId": "x", "startTime": "not a date", "endTime": "2026-01-01T10:00:00.000Z"},
        {"transactionId": "y", "endTime": "2026-01-01T10:00:00.000Z"},  # no startTime
        "garbage",
    ]
    from drivelog.bouncie import normalize_trips
    assert [t.trip_key for t in normalize_trips(bad + [good], None)] == [good["transactionId"]]


def test_normalize_logs_open_trip_that_is_skipped(caplog):
    from drivelog.bouncie import normalize_trips
    open_trip = {**FIXTURE[0], "transactionId": "open-1", "endTime": None}
    with caplog.at_level("INFO", logger="drivelog.bouncie"):
        assert normalize_trips([open_trip], None) == []
    msgs = [r.getMessage() for r in caplog.records]
    assert any("open-1" in m and "still open" in m for m in msgs)
    assert not any(open_trip["imei"] in m for m in msgs)  # never log the device IMEI
