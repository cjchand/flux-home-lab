from datetime import datetime
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient

from drivelog import app as appmod, db, service
from drivelog.config import Settings

SETTINGS = Settings("h", 5432, "d", "u", "p", ZoneInfo("America/Chicago"), "Toby",
                    30, 10, 30.27, -97.74)


def drive(id, start, end, driver_id=None, lat=30.27):
    return db.DriveRow(id, start, end, int((end - start).total_seconds() // 60), 1, "Sparky",
                       lat, -97.74, "Home", "Costco", driver_id)


# 10:00-11:30 local (CST = UTC-6) -> 16:00-17:30 UTC, daytime, 90 min, tagged student (id 7)
D1 = drive(1, datetime(2026, 11, 11, 16, 0), datetime(2026, 11, 11, 17, 30), driver_id=7)
# untagged, NULL coords -> home fallback
D2 = drive(2, datetime(2026, 11, 12, 16, 0), datetime(2026, 11, 12, 16, 20), lat=None)


# lifetime student drives (start, end, lat, lon): includes one in an earlier week (2 h -> 1 h cap)
LIFETIME = [
    (D1.start_utc, D1.end_utc, 30.27, -97.74),
    (datetime(2026, 10, 20, 16, 0), datetime(2026, 10, 20, 18, 0), 30.27, -97.74),
]


class FakeConn:
    def rollback(self): pass
    def commit(self): pass


@pytest.fixture
def client(monkeypatch):
    calls = []
    monkeypatch.setattr(db, "fetch_drives", lambda c, s, e, car: [D1, D2])
    monkeypatch.setattr(service, "fetch_student_drives", lambda c, sid: LIFETIME)
    monkeypatch.setattr(db, "list_cars", lambda c: [(1, "Sparky")])
    monkeypatch.setattr(db, "set_tag", lambda c, s, d, v: calls.append((s, d, v)))
    monkeypatch.setattr(service, "get_driver_ids",
                        lambda c: {"none": None, "student": 7, "me": 8})
    appmod.app.dependency_overrides[appmod.get_conn] = lambda: FakeConn()
    appmod.app.dependency_overrides[appmod.get_settings] = lambda: SETTINGS
    c = TestClient(appmod.app, follow_redirects=False)
    c.calls = calls
    yield c
    appmod.app.dependency_overrides.clear()


def test_healthz_ok():
    # no dependency overrides: must not touch the DB or env settings
    assert TestClient(appmod.app).get("/healthz").json() == {"status": "ok"}


def test_index_renders_week(client):
    r = client.get("/?week=2026-11-08")
    assert r.status_code == 200
    assert 'data-drive="1"' in r.text and 'data-drive="2"' in r.text
    # cards are cumulative: 90 min (capped 1 h) this week + 2 h (capped 1 h) in Oct = 2.0 h, 2 days
    total_card = r.text.split('id="card-total"')[1].split("</div>")[1]
    assert '<span class="val">2.0</span>' in total_card
    assert 'Home &rarr; Costco' in r.text
    assert "Home &rarr; Costco" in r.text


def test_tag_persists_and_redirects(client):
    r = client.post("/tag", data={"drive_id": "2", "driver": "student",
                                  "week": "2026-11-08", "car": "", "view_driver": "all"})
    assert r.status_code == 303
    assert r.headers["location"].startswith("/?week=2026-11-08")
    assert client.calls == [("teslamate", 2, 7)]
    client.post("/tag", data={"drive_id": "2", "driver": "none", "week": "2026-11-08"})
    assert client.calls[-1] == ("teslamate", 2, None)


def test_driver_control_replaces_counts_me_button(client):
    r = client.get("/?week=2026-11-08")
    assert r.status_code == 200
    # the old stray "me" toggle that used to live in the Counts column is gone
    assert "Mark as driven by me" not in r.text
    # each drive now carries a single 3-state driver control
    d1 = r.text.split('data-drive="1"')[1].split("</tr>")[0]
    assert 'name="driver" value="student"' in d1
    assert 'name="driver" value="me"' in d1
    assert 'name="driver" value="none"' in d1
    # D1 is student-tagged -> the Toby segment is the active one
    assert 'value="student" class="seg active"' in d1
    # untagged D2 -> the "none" segment is active
    d2 = r.text.split('data-drive="2"')[1].split("</tr>")[0]
    assert 'value="none" class="seg active"' in d2


def test_counts_column_is_minutes_only(client):
    r = client.get("/?week=2026-11-08")
    d1 = r.text.split('data-drive="1"')[1].split("</tr>")[0]
    counts = d1.split("</td>")[5]  # 6th cell: Driver,Date,Start,Duration,Day/Night,Counts
    # student drive shows capped minutes, and the Counts cell has no tag button
    assert '<span class="count">1 h</span>' in d1
    assert "<button" not in counts


def test_untagged_filter(client):
    r = client.get("/?week=2026-11-08&driver=none")
    assert 'data-drive="2"' in r.text and 'data-drive="1"' not in r.text


def test_cards_are_cumulative_across_weeks(client):
    # viewing a week with no drives at all: lifetime (1 h + 1 h capped) still shows
    r = client.get("/?week=2026-11-22")
    total_card = r.text.split('id="card-total"')[1].split("</div>")[1]
    assert '<span class="val">2.0</span>' in total_card
    assert '<span class="val">2</span>' in r.text.split('id="card-days"')[1]


def test_missing_driver_rows_fail_loudly():
    class Cur:
        def __enter__(self): return self
        def __exit__(self, *a): pass
        def execute(self, *a): pass
        def fetchall(self): return [(7, "Toby", True)]  # no "me"

    class C(FakeConn):
        def cursor(self): return Cur()

    with pytest.raises(LookupError):
        service.get_driver_ids(C())


def test_null_coords_use_home_fallback(monkeypatch):
    # 20:00-21:00 CST Nov 12 = after dusk at home -> all night
    d3 = drive(3, datetime(2026, 11, 13, 2, 0), datetime(2026, 11, 13, 3, 0), driver_id=7, lat=None)
    monkeypatch.setattr(db, "fetch_drives", lambda c, s, e, car: [d3])
    monkeypatch.setattr(db, "list_cars", lambda c: [])
    monkeypatch.setattr(service, "fetch_student_drives", lambda c, sid: [])
    monkeypatch.setattr(service, "get_driver_ids", lambda c: {"none": None, "student": 7, "me": 8})
    from datetime import date
    v = service.week_view(FakeConn(), SETTINGS, date(2026, 11, 8), None)
    x = v.days[0].drives[0]
    assert (x.day_min, x.night_min) == (0, 60)


def test_redirect_is_urlencoded(client):
    r = client.post("/tag", data={"drive_id": "1", "driver": "me", "week": "2026-11-08",
                                  "car": "1&x=2", "view_driver": "all"})
    assert "car=1%262" in r.headers["location"] or "car=1%26x%3D2" in r.headers["location"]


def test_midnight_spanning_drive_counts_on_both_dates(monkeypatch):
    from datetime import date
    # 11:00pm -> 12:30am CST (UTC-6) Nov 12/13, 90 min all night, one student drive
    d = drive(4, datetime(2026, 11, 13, 5, 0), datetime(2026, 11, 13, 6, 30), driver_id=7)
    monkeypatch.setattr(db, "fetch_drives", lambda c, s, e, car: [d])
    monkeypatch.setattr(db, "list_cars", lambda c: [])
    monkeypatch.setattr(service, "fetch_student_drives",
                        lambda c, sid: [(d.start_utc, d.end_utc, 30.27, -97.74)])
    monkeypatch.setattr(service, "get_driver_ids", lambda c: {"none": None, "student": 7, "me": 8})
    assert service._day_pieces(d.start_utc, d.end_utc, 30.27, -97.74, SETTINGS) == [
        (date(2026, 11, 12), 0, 60), (date(2026, 11, 13), 0, 30)]
    v = service.week_view(FakeConn(), SETTINGS, date(2026, 11, 8), None)
    assert v.totals.counted_total_min == 90  # 60 + 30, not capped to 60
    assert v.totals.days_logged == 2
    assert v.week_totals.counted_total_min == 90


def test_tag_post_passes_source(client):
    client.post("/tag", data={"drive_id": "9", "driver": "student", "source": "bouncie",
                              "week": "2026-11-08"})
    assert client.calls == [("bouncie", 9, 7)]


def test_tag_post_rejects_unknown_source(client):
    r = client.post("/tag", data={"drive_id": "9", "driver": "student", "source": "nope"})
    assert r.status_code == 422 and client.calls == []


def test_row_form_carries_source(client):
    r = client.get("/?week=2026-11-08")
    d1 = r.text.split('data-drive="1"')[1].split("</tr>")[0]
    assert 'name="source" value="teslamate"' in d1


def test_same_id_across_sources_not_conflated(monkeypatch):
    # equal row.id, different source, same day: 45 + 30 min -> 75 raw, cap 60
    a = drive(1, datetime(2026, 11, 11, 16, 0), datetime(2026, 11, 11, 16, 45), driver_id=7)
    b = db.DriveRow(1, datetime(2026, 11, 11, 17, 0), datetime(2026, 11, 11, 17, 30), 30, 1000,
                    "Toby car", 30.27, -97.74, "Home", "School", 7, "bouncie")
    monkeypatch.setattr(db, "fetch_drives", lambda c, s, e, car: [a, b])
    monkeypatch.setattr(db, "list_cars", lambda c: [])
    monkeypatch.setattr(service, "fetch_student_drives", lambda c, sid: [])
    monkeypatch.setattr(service, "get_driver_ids", lambda c: {"none": None, "student": 7, "me": 8})
    from datetime import date
    v = service.week_view(FakeConn(), SETTINGS, date(2026, 11, 8), None)
    counts = [(x.row.source, x.counts_min) for x in v.days[0].drives]
    assert counts == [("teslamate", 45), ("bouncie", 15)]
    assert v.days[0].counted_min == 60


def test_bouncie_drive_without_coords_uses_home_fallback(monkeypatch):
    # 20:00-21:00 CST = after dusk at home -> all night, even with no start coordinates
    d = db.DriveRow(4, datetime(2026, 11, 13, 2, 0), datetime(2026, 11, 13, 3, 0), 60, 1000,
                    "Toby car", None, None, "Unknown", "Unknown", 7, "bouncie")
    monkeypatch.setattr(db, "fetch_drives", lambda c, s, e, car: [d])
    monkeypatch.setattr(db, "list_cars", lambda c: [])
    monkeypatch.setattr(service, "fetch_student_drives", lambda c, sid: [])
    monkeypatch.setattr(service, "get_driver_ids", lambda c: {"none": None, "student": 7, "me": 8})
    from datetime import date
    v = service.week_view(FakeConn(), SETTINGS, date(2026, 11, 8), None)
    x = v.days[0].drives[0]
    assert (x.day_min, x.night_min) == (0, 60)


def test_counts_column_gives_night_priority_over_earlier_day_driving(monkeypatch):
    from datetime import date
    # 2026-11-11 CST: 12:00-13:00 day (60 min), then 20:00-20:30 night (30 min)
    day = drive(1, datetime(2026, 11, 11, 18, 0), datetime(2026, 11, 11, 19, 0), driver_id=7)
    night = drive(2, datetime(2026, 11, 12, 2, 0), datetime(2026, 11, 12, 2, 30), driver_id=7)
    monkeypatch.setattr(db, "fetch_drives", lambda c, s, e, car: [day, night])
    monkeypatch.setattr(db, "list_cars", lambda c: [])
    monkeypatch.setattr(service, "get_driver_ids",
                        lambda c: {"none": None, "student": 7, "me": 8})
    monkeypatch.setattr(service, "fetch_student_drives", lambda c, sid: [])
    v = service.week_view(FakeConn(), SETTINGS, date(2026, 11, 8), None)
    assert [(x.row.id, x.counts_min) for x in v.days[0].drives] == [(1, 30), (2, 30)]
