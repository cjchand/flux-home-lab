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


def test_trips_raw_walks_week_sized_windows():
    windows = []

    def handler(req):
        if req.url.path == "/oauth/token":
            return token_reply(1)
        q = req.url.params
        assert q["imei"] == "123"
        start = datetime.strptime(q["starts-after"], "%Y-%m-%dT%H:%M:%SZ")
        end = datetime.strptime(q["ends-before"], "%Y-%m-%dT%H:%M:%SZ")
        assert end - start < timedelta(days=7)
        windows.append((start, end))
        return httpx.Response(200, json=[{"transactionId": f"t{len(windows)}"}])

    client, _ = make_client(handler)
    start = datetime(2026, 12, 1, tzinfo=timezone.utc)
    end = start + timedelta(days=20)
    out = client.trips_raw("123", start, end)
    assert len(windows) == 4 and len(out) == 4
    assert windows[0][0] == start.replace(tzinfo=None) and windows[-1][1] == end.replace(tzinfo=None)
    for (_, e), (s, _) in zip(windows, windows[1:]):
        assert e == s  # contiguous, no gaps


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
