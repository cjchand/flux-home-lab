"""Bouncie API client: OAuth refresh (rotating tokens), vehicles, week-windowed trips."""
import json
import logging
import os
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Callable

import httpx

AUTH_URL = "https://auth.bouncie.com/oauth/token"
API_URL = "https://api.bouncie.dev/v1"
WINDOW = timedelta(days=6)  # the API rejects ranges of a week or more
# Bouncie matches a trip only if it starts after `starts-after` AND ends before `ends-before`,
# so a trip straddling a window edge matches neither window unless windows overlap.
OVERLAP = timedelta(hours=12)
_FMT = "%Y-%m-%dT%H:%M:%SZ"
log = logging.getLogger("drivelog.bouncie")


@dataclass
class BouncieSettings:
    client_id: str
    client_secret: str
    redirect_uri: str
    car_id: int = 1000
    imei: str | None = None

    @classmethod
    def from_env(cls) -> "BouncieSettings":
        e = os.environ
        return cls(
            client_id=e["DRIVELOG_BOUNCIE_CLIENT_ID"],
            client_secret=e["DRIVELOG_BOUNCIE_CLIENT_SECRET"],
            redirect_uri=e.get("DRIVELOG_BOUNCIE_REDIRECT_URI", "http://localhost:8080/callback"),
            car_id=int(e.get("DRIVELOG_BOUNCIE_CAR_ID", "1000")),
            imei=e.get("DRIVELOG_BOUNCIE_IMEI") or None,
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
                  gps_format: str = "geojson") -> list[dict]:
        """Raw trip dicts for [start, end), fetched in overlapping windows the API accepts."""
        seen: dict[str, dict] = {}
        cur = start.astimezone(timezone.utc)
        end = end.astimezone(timezone.utc)
        while True:
            nxt = min(cur + WINDOW, end)
            for t in self._get("/trips", {
                "imei": imei, "gps-format": gps_format,
                "starts-after": cur.strftime(_FMT), "ends-before": nxt.strftime(_FMT),
            }):
                seen.setdefault(t["transactionId"], t)
            if nxt >= end:
                return list(seen.values())
            cur = nxt - OVERLAP


@dataclass
class Trip:
    trip_key: str
    start_utc: datetime  # naive UTC, like Teslamate
    end_utc: datetime
    start_lat: float | None
    start_lon: float | None
    start_label: str | None
    end_label: str | None
    car_name: str | None


def _utc_naive(value: str) -> datetime:
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return dt.astimezone(timezone.utc).replace(tzinfo=None) if dt.tzinfo else dt


def _end_points(gps) -> tuple[tuple[float, float] | None, tuple[float, float] | None]:
    """First and last (lat, lon) of a GeoJSON LineString (dict or JSON string), else (None, None)."""
    try:
        geo = json.loads(gps) if isinstance(gps, str) else gps
        coords = geo["coordinates"]
        (lon0, lat0), (lon1, lat1) = coords[0][:2], coords[-1][:2]
        return (float(lat0), float(lon0)), (float(lat1), float(lon1))
    except (TypeError, ValueError, KeyError, IndexError):
        return None, None


def _label(point: tuple[float, float] | None) -> str | None:
    return f"{point[0]:.4f}, {point[1]:.4f}" if point else None


def normalize_trips(payload: list[dict], car_name: str | None) -> list[Trip]:
    """Completed trips only. A trip whose location can't be read is kept without coordinates.

    A trip that can't be normalized at all (missing id, bad timestamp) is logged and
    skipped, so one malformed record can't block every later sync.
    """
    out = []
    for t in payload:
        try:
            if not t.get("endTime"):
                # Still open; a later run picks it up once Bouncie closes it. Id only (IMEI).
                log.info("skipping Bouncie trip %r: still open (no endTime yet)", t.get("transactionId"))
                continue
            first, last = _end_points(t.get("gps"))
            out.append(Trip(
                trip_key=t["transactionId"],
                start_utc=_utc_naive(t["startTime"]),
                end_utc=_utc_naive(t["endTime"]),
                start_lat=first[0] if first else None,
                start_lon=first[1] if first else None,
                start_label=_label(first),
                end_label=_label(last),
                car_name=car_name,
            ))
        except (AttributeError, KeyError, TypeError, ValueError):
            # Log only the trip id: raw trips carry the device IMEI.
            tid = t.get("transactionId") if isinstance(t, dict) else None
            log.warning("skipping malformed Bouncie trip %r", tid)
    return out
