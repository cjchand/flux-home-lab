"""Hourly job: pull Toby's Bouncie trips into drivelog. Run: python -m drivelog.sync_bouncie"""
import logging
import os
from datetime import datetime, timedelta, timezone

from drivelog import db, service
from drivelog.bouncie import BouncieClient, BouncieSettings, normalize_trips
from drivelog.config import Settings

log = logging.getLogger("drivelog.sync_bouncie")
BACKFILL = timedelta(days=30)
TOKEN_KEY, SEED_KEY = "bouncie_refresh_token", "bouncie_refresh_seed"


def resolve_refresh_token(conn, seed: str) -> str:
    """The stored (rotated) token, unless the sealed seed changed (re-authorized) since."""
    stored, stored_seed = db.get_setting(conn, TOKEN_KEY), db.get_setting(conn, SEED_KEY)
    return stored if stored and stored_seed == seed else seed


def save_refresh_token(conn, token: str, seed: str) -> None:
    db.set_settings(conn, {TOKEN_KEY: token, SEED_KEY: seed})  # one commit: never token without seed


def _since(conn, now: datetime) -> datetime:
    floor = now - BACKFILL
    latest = db.latest_bouncie_end(conn)
    return max(latest - timedelta(days=1), floor) if latest else floor


def _pick_vehicle(vehicles: list[dict], imei: str | None) -> dict:
    if imei:
        for v in vehicles:
            if v["imei"] == imei:
                return v
        raise RuntimeError(f"Bouncie vehicle with imei {imei} not found")
    if len(vehicles) != 1:
        raise RuntimeError(f"expected exactly one Bouncie vehicle, found {len(vehicles)}; set DRIVELOG_BOUNCIE_IMEI")
    return vehicles[0]


def run(conn, client, settings: BouncieSettings, now: datetime) -> int:
    """Fetch everything first, then write in one transaction. Returns the number of new trips."""
    vehicle = _pick_vehicle(client.vehicles(), settings.imei)
    car_name = vehicle.get("nickName") or " ".join(
        str(vehicle.get("model", {}).get(k, "")) for k in ("year", "make", "name")).strip() or None
    raw = client.trips_raw(vehicle["imei"], _since(conn, now), now)
    trips = normalize_trips(raw, car_name)
    student_id = service.get_driver_ids(conn)["student"]
    try:
        new = db.upsert_bouncie_trips(conn, trips, settings.car_id, student_id)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    log.info("bouncie sync: fetched %d trips, %d new", len(trips), new)
    return new


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)  # its INFO lines include the device IMEI
    try:
        settings, bouncie = Settings.from_env(), BouncieSettings.from_env()
        seed = os.environ["DRIVELOG_BOUNCIE_REFRESH_TOKEN"]
        conn = db.connect(settings)
        db.bootstrap(conn, student_name=settings.student_name)

        def on_rotate(token: str) -> None:
            # Own connection + commit: Bouncie invalidates the old token the moment it
            # issues this one, so it must survive even if the run's transaction rolls back.
            c = db.connect(settings)
            try:
                save_refresh_token(c, token, seed)
            finally:
                c.close()

        client = BouncieClient(bouncie, resolve_refresh_token(conn, seed), on_rotate)
        run(conn, client, bouncie, datetime.now(timezone.utc))
        return 0
    except Exception:
        log.exception("bouncie sync failed")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
