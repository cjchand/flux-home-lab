"""Bouncie API client: OAuth refresh (rotating tokens), vehicles, week-windowed trips."""
import os
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Callable

import httpx

AUTH_URL = "https://auth.bouncie.com/oauth/token"
API_URL = "https://api.bouncie.dev/v1"
WINDOW = timedelta(days=6)  # the API rejects ranges of a week or more
_FMT = "%Y-%m-%dT%H:%M:%SZ"


@dataclass
class BouncieSettings:
    client_id: str
    client_secret: str
    redirect_uri: str
    car_id: int = 1000

    @classmethod
    def from_env(cls) -> "BouncieSettings":
        e = os.environ
        return cls(
            client_id=e["DRIVELOG_BOUNCIE_CLIENT_ID"],
            client_secret=e["DRIVELOG_BOUNCIE_CLIENT_SECRET"],
            redirect_uri=e.get("DRIVELOG_BOUNCIE_REDIRECT_URI", "http://localhost:8080/callback"),
            car_id=int(e.get("DRIVELOG_BOUNCIE_CAR_ID", "1000")),
        )


class BouncieClient:
    """``on_rotate`` receives each new refresh token the moment it is issued.

    Bouncie rotates the refresh token on every refresh, so the caller must save it
    durably (and independently of any later transaction) before the run continues.
    """

    def __init__(self, settings: BouncieSettings, refresh_token: str,
                 on_rotate: Callable[[str], None], transport: httpx.BaseTransport | None = None):
        self._s = settings
        self._refresh_token = refresh_token
        self._on_rotate = on_rotate
        self._http = httpx.Client(transport=transport, timeout=30)
        self._access: str | None = None

    def _access_token(self) -> str:
        if self._access is None:
            r = self._http.post(AUTH_URL, json={
                "client_id": self._s.client_id, "client_secret": self._s.client_secret,
                "grant_type": "refresh_token", "refresh_token": self._refresh_token,
            })
            r.raise_for_status()
            body = r.json()
            self._refresh_token = body["refresh_token"]
            self._on_rotate(self._refresh_token)
            self._access = body["access_token"]
        return self._access

    def _get(self, path: str, params: dict | None = None):
        r = self._http.get(f"{API_URL}{path}", params=params,
                           headers={"Authorization": self._access_token()})  # no "Bearer " prefix
        r.raise_for_status()
        return r.json()

    def vehicles(self) -> list[dict]:
        return self._get("/vehicles")

    def trips_raw(self, imei: str, start: datetime, end: datetime,
                  gps_format: str = "polyline") -> list[dict]:
        """Raw trip dicts for [start, end), fetched in windows the API accepts."""
        out: list[dict] = []
        cur = start.astimezone(timezone.utc)
        end = end.astimezone(timezone.utc)
        while cur < end:
            nxt = min(cur + WINDOW, end)
            out.extend(self._get("/trips", {
                "imei": imei, "gps-format": gps_format,
                "starts-after": cur.strftime(_FMT), "ends-before": nxt.strftime(_FMT),
            }))
            cur = nxt
        return out
