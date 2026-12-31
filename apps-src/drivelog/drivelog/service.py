"""Glue: fetch drives -> day/night split -> tags -> capped totals."""
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone

from drivelog import db, nighttime, totals
from drivelog.config import Settings

CAP_MIN = 60


@dataclass
class DriveView:
    row: db.DriveRow
    local_start: datetime
    day_min: int
    night_min: int
    tag: str  # "student" | "me" | "none"
    counts_min: int = 0  # minutes this drive contributes after the daily cap

    @property
    def total_min(self) -> int:
        return self.day_min + self.night_min


@dataclass
class DayView:
    local_date: date
    drives: list[DriveView] = field(default_factory=list)
    counted_min: int = 0
    raw_min: int = 0  # student-tagged minutes before the cap


@dataclass
class WeekView:
    week_start: date
    week_end: date
    days: list[DayView]
    totals: totals.Totals  # cumulative (lifetime) -- feeds the progress cards
    week_totals: totals.Totals
    goal_total_min: int
    goal_night_min: int
    student_name: str
    cars: list[tuple[int, str]]
    driver_filter: str
    car_id: int | None

    @property
    def total_pct(self) -> int:
        return _pct(self.totals.counted_total_min, self.goal_total_min)

    @property
    def days_pct(self) -> int:
        return _pct(self.totals.days_logged * 60, self.goal_total_min)

    @property
    def night_pct(self) -> int:
        return _pct(self.totals.counted_night_min, self.goal_night_min)


def _pct(v: int, goal: int) -> int:
    return min(100, round(100 * v / goal)) if goal else 0


def week_sunday(d: date) -> date:
    return d - timedelta(days=(d.weekday() + 1) % 7)


def get_driver_ids(conn) -> dict[str, int | None]:
    """Map UI choices to seeded driver ids: student -> is_student row, me -> 'me'."""
    with conn.cursor() as cur:
        cur.execute("SELECT id, name, is_student FROM drivelog.drivers")
        rows = cur.fetchall()
    conn.commit()
    ids: dict[str, int | None] = {"none": None}
    for did, name, is_student in rows:
        if is_student:
            ids["student"] = did
        elif name == "me":
            ids["me"] = did
    missing = {"student", "me"} - ids.keys()
    if missing:
        raise LookupError(f"drivelog.drivers is missing seeded driver(s): {sorted(missing)}")
    return ids


_LIFETIME_SQL = """
SELECT d.start_date, d.end_date, sp.latitude::float8, sp.longitude::float8
FROM drivelog.drive_tags t
JOIN public.drives d ON d.id = t.teslamate_drive_id
LEFT JOIN public.positions sp ON sp.id = d.start_position_id
WHERE t.source = 'teslamate' AND t.driver_id = %s AND d.end_date IS NOT NULL
UNION ALL
SELECT b.start_date, b.end_date, b.start_lat, b.start_lon
FROM drivelog.drive_tags t
JOIN drivelog.bouncie_trips b ON b.id = t.teslamate_drive_id
WHERE t.source = 'bouncie' AND t.driver_id = %s
"""


def fetch_student_drives(conn, student_id: int) -> list[tuple]:
    """All student-tagged drives (all cars, no date window): (start, end, lat, lon)."""
    with conn.cursor() as cur:
        cur.execute(_LIFETIME_SQL, (student_id, student_id))
        rows = cur.fetchall()
    conn.commit()
    return rows


def _split(start, end, lat, lon, settings):
    lat = lat if lat is not None else settings.home_lat
    lon = lon if lon is not None else settings.home_lon
    return nighttime.split_day_night(start, end, lat, lon, settings.tz)


def _day_pieces(start, end, lat, lon, settings) -> list[tuple[date, int, int]]:
    """Split a drive at local midnights: [(local_date, day_min, night_min), ...]."""
    tz = settings.tz
    s_utc = start.replace(tzinfo=timezone.utc) if start.tzinfo is None else start
    e_utc = end.replace(tzinfo=timezone.utc) if end.tzinfo is None else end
    out = []
    cur = s_utc
    while cur < e_utc:
        local = cur.astimezone(tz)
        midnight = datetime.combine(local.date() + timedelta(days=1), time.min, tzinfo=tz)
        piece_end = min(e_utc, midnight.astimezone(timezone.utc))
        dm, nm = _split(cur, piece_end, lat, lon, settings)
        out.append((local.date(), dm, nm))
        cur = piece_end
    return out or [(s_utc.astimezone(tz).date(), 0, 0)]


def _add(buckets: dict[date, list[int]], pieces) -> None:
    for d, dm, nm in pieces:
        acc = buckets.setdefault(d, [0, 0])
        acc[0] += dm
        acc[1] += nm


def _summarize(buckets: dict[date, list[int]]) -> totals.Totals:
    return totals.summarize([totals.DayMinutes(d, a, b) for d, (a, b) in buckets.items()], CAP_MIN)


def lifetime_totals(conn, settings: Settings, student_id: int) -> totals.Totals:
    buckets: dict[date, list[int]] = {}
    for start, end, lat, lon in fetch_student_drives(conn, student_id):
        _add(buckets, _day_pieces(start, end, lat, lon, settings))
    return _summarize(buckets)


def week_view(conn, settings: Settings, week_start: date, car_id: int | None,
              driver_filter: str = "all") -> WeekView:
    tz = settings.tz
    start_local = datetime.combine(week_start, time.min, tzinfo=tz)
    end_local = datetime.combine(week_start + timedelta(days=7), time.min, tzinfo=tz)
    start_utc = start_local.astimezone(timezone.utc).replace(tzinfo=None)
    end_utc = end_local.astimezone(timezone.utc).replace(tzinfo=None)

    try:
        rows = db.fetch_drives(conn, start_utc, end_utc, car_id)
        ids = get_driver_ids(conn)
        cars = db.list_cars(conn)
    except Exception:
        conn.rollback()
        raise
    tag_by_id = {v: k for k, v in ids.items() if v is not None}

    by_day: dict[date, DayView] = {}
    buckets: dict[date, list[int]] = {}
    first_split: dict[tuple[str, int], tuple[int, int]] = {}  # (source, id) -> (day, night) on start date
    for r in rows:
        day_m, night_m = _split(r.start_utc, r.end_utc, r.start_lat, r.start_lon, settings)
        local_start = r.start_utc.replace(tzinfo=timezone.utc).astimezone(tz)
        dv = DriveView(r, local_start, day_m, night_m, tag_by_id.get(r.driver_id, "none"))
        by_day.setdefault(local_start.date(), DayView(local_start.date())).drives.append(dv)
        if dv.tag == "student":
            pieces = _day_pieces(r.start_utc, r.end_utc, r.start_lat, r.start_lon, settings)
            _add(buckets, pieces)
            first_split[(r.source, r.id)] = pieces[0][1:]

    for d in by_day.values():
        dm, nm = buckets.get(d.local_date, (0, 0))
        cd, cn = totals.cap_one_day(dm, nm, CAP_MIN)
        d.counted_min, d.raw_min = cd + cn, dm + nm
        day_left, night_left = cd, cn  # night goes to night driving, whenever it happened
        for x in d.drives:  # within each kind, allocate chronologically
            if x.tag == "student":
                day_m, night_m = first_split[(x.row.source, x.row.id)]
                day_used, night_used = min(day_m, day_left), min(night_m, night_left)
                x.counts_min = day_used + night_used
                day_left -= day_used
                night_left -= night_used
    # Progress cards are cumulative over all cars/weeks; the table stays week-scoped.
    summary = lifetime_totals(conn, settings, ids["student"])
    week_summary = _summarize(buckets)

    days = sorted(by_day.values(), key=lambda d: d.local_date, reverse=True)
    if driver_filter in ("student", "me", "none"):
        for d in days:
            d.drives = [x for x in d.drives if x.tag == driver_filter]
        days = [d for d in days if d.drives]

    return WeekView(
        week_start=week_start, week_end=week_start + timedelta(days=6), days=days,
        totals=summary, week_totals=week_summary, goal_total_min=round(settings.goal_total_h * 60),
        goal_night_min=round(settings.goal_night_h * 60), student_name=settings.student_name,
        cars=cars, driver_filter=driver_filter, car_id=car_id,
    )
