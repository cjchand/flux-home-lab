"""PostgreSQL data layer.

Reads Teslamate's ``public`` tables (SELECT only) and reads/writes tags in the
app-owned ``drivelog`` schema.
"""
from dataclasses import dataclass
from datetime import datetime, timezone
from importlib import resources
from typing import Iterable

import psycopg

from drivelog.config import Settings


@dataclass
class DriveRow:
    id: int
    start_utc: datetime
    end_utc: datetime
    duration_min: int | None
    car_id: int | None
    car_name: str | None
    start_lat: float | None
    start_lon: float | None
    start_label: str
    end_label: str
    driver_id: int | None
    source: str = "teslamate"


def connect(settings: Settings) -> psycopg.Connection:
    return psycopg.connect(
        host=settings.db_host,
        port=settings.db_port,
        dbname=settings.db_name,
        user=settings.db_user,
        password=settings.db_password,
    )


def bootstrap(conn: psycopg.Connection, student_name: str = "Toby") -> None:
    """Create the drivelog schema/tables and seed drivers. Idempotent."""
    sql = resources.files("drivelog").joinpath("sql/bootstrap.sql").read_text()
    with conn.cursor() as cur:
        cur.execute(sql)
        cur.execute(
            "INSERT INTO drivelog.drivers (name, is_student) VALUES (%s, true) "
            "ON CONFLICT (name) DO NOTHING",
            (student_name,),
        )
        cur.execute(
            "INSERT INTO drivelog.drivers (name, is_student) VALUES ('me', false) "
            "ON CONFLICT (name) DO NOTHING"
        )
    conn.commit()


def _naive_utc(dt: datetime) -> datetime:
    # Teslamate stores naive UTC timestamps.
    if dt.tzinfo is not None:
        return dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


_FETCH_SQL = """
SELECT * FROM (
    SELECT d.id::bigint AS id,
           d.start_date,
           d.end_date,
           d.duration_min::int AS duration_min,
           d.car_id::int AS car_id,
           c.name AS car_name,
           sp.latitude::float8 AS start_lat,
           sp.longitude::float8 AS start_lon,
           COALESCE(sg.name, sa.display_name, sa.name, sa.city,
                    CASE WHEN sp.id IS NOT NULL
                         THEN sp.latitude::text || ', ' || sp.longitude::text END,
                    'Unknown') AS start_label,
           COALESCE(eg.name, ea.display_name, ea.name, ea.city,
                    CASE WHEN ep.id IS NOT NULL
                         THEN ep.latitude::text || ', ' || ep.longitude::text END,
                    'Unknown') AS end_label,
           t.driver_id,
           'teslamate'::text AS source
    FROM public.drives d
    LEFT JOIN public.cars c ON c.id = d.car_id
    LEFT JOIN public.positions sp ON sp.id = d.start_position_id
    LEFT JOIN public.positions ep ON ep.id = d.end_position_id
    LEFT JOIN public.geofences sg ON sg.id = d.start_geofence_id
    LEFT JOIN public.geofences eg ON eg.id = d.end_geofence_id
    LEFT JOIN public.addresses sa ON sa.id = d.start_address_id
    LEFT JOIN public.addresses ea ON ea.id = d.end_address_id
    LEFT JOIN drivelog.drive_tags t ON t.source = 'teslamate' AND t.teslamate_drive_id = d.id
    WHERE d.end_date IS NOT NULL
    UNION ALL
    SELECT b.id,
           b.start_date,
           b.end_date,
           round(extract(epoch FROM b.end_date - b.start_date) / 60)::int,
           b.car_id,
           b.car_name,
           b.start_lat,
           b.start_lon,
           COALESCE(b.start_label, 'Unknown'),
           COALESCE(b.end_label, 'Unknown'),
           t.driver_id,
           'bouncie'::text
    FROM drivelog.bouncie_trips b
    LEFT JOIN drivelog.drive_tags t ON t.source = 'bouncie' AND t.teslamate_drive_id = b.id
) u
WHERE u.start_date >= %(start)s
  AND u.start_date < %(end)s
  AND (%(car_id)s::int IS NULL OR u.car_id = %(car_id)s::int)
ORDER BY u.start_date, u.source, u.id
"""


def fetch_drives(
    conn: psycopg.Connection,
    start_utc: datetime,
    end_utc: datetime,
    car_id: int | None,
) -> list[DriveRow]:
    params = {"start": _naive_utc(start_utc), "end": _naive_utc(end_utc), "car_id": car_id}
    with conn.cursor() as cur:
        cur.execute(_FETCH_SQL, params)
        rows = cur.fetchall()
    conn.commit()  # end the read transaction; don't hold it open
    return [DriveRow(*r) for r in rows]


def list_cars(conn: psycopg.Connection) -> list[tuple[int, str]]:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT id::int, COALESCE(name, 'Car ' || id) FROM public.cars "
            "UNION ALL "
            "SELECT car_id, COALESCE(max(car_name), 'Car ' || car_id) "
            "FROM drivelog.bouncie_trips GROUP BY car_id "
            "ORDER BY 1"
        )
        rows = cur.fetchall()
    conn.commit()
    return [(int(i), n) for i, n in rows]


def set_tag(conn: psycopg.Connection, source: str, drive_id: int, driver_id: int | None) -> None:
    with conn.cursor() as cur:
        if driver_id is None:
            cur.execute(
                "DELETE FROM drivelog.drive_tags WHERE source = %s AND teslamate_drive_id = %s",
                (source, drive_id),
            )
        else:
            cur.execute(
                "INSERT INTO drivelog.drive_tags (source, teslamate_drive_id, driver_id) "
                "VALUES (%s, %s, %s) ON CONFLICT (source, teslamate_drive_id) "
                "DO UPDATE SET driver_id = EXCLUDED.driver_id, tagged_at = now()",
                (source, drive_id, driver_id),
            )
    conn.commit()


def get_tags(conn: psycopg.Connection, source: str, drive_ids: Iterable[int]) -> dict[int, int]:
    ids = list(drive_ids)
    if not ids:
        return {}
    with conn.cursor() as cur:
        cur.execute(
            "SELECT teslamate_drive_id, driver_id FROM drivelog.drive_tags "
            "WHERE source = %s AND teslamate_drive_id = ANY(%s) AND driver_id IS NOT NULL",
            (source, ids),
        )
        rows = cur.fetchall()
    conn.commit()
    return {int(d): int(v) for d, v in rows}
