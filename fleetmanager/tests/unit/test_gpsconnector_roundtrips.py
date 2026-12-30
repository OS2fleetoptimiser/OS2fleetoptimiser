from datetime import datetime, timedelta

import pytest
import requests
import sqlalchemy as sa
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from fleetmanager.api.location.schemas import AllowedStart as AllowedStartSchema
from fleetmanager.data_access.db_engine import create_defaults
from fleetmanager.data_access.dbschema import AllowedStarts, Base, Cars, RoundTrips
from fleetmanager.extractors.gpsconnector.api_util import (
    GpsConnectorAuthError,
    GpsConnectorRequestError,
    to_api_time,
)
from fleetmanager.extractors.gpsconnector.updatedb import (
    fetch_trips,
    location_precision_test,
    read_positions,
    preview_lines,
    remove_duplicate_and_expired_roundtrips,
    sync_roundtrips,
)
from fleetmanager.extractors.morema.parsers import local_naive_to_utc, parse_utc
from fleetmanager.model.roundtripaggregator import calc_distance

HOME = (56.15, 10.20)
CITIZEN = (56.20, 10.25)
IMEI = "000000000000001"
NOW = datetime(2026, 3, 10)


@pytest.fixture
def engine():
    engine = sa.create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    create_defaults(engine)
    return engine


@pytest.fixture
def session(engine):
    s = sessionmaker(bind=engine)()
    yield s
    s.close()


def insert(session, table, **values) -> int:
    result = session.execute(sa.insert(table).values(**values))
    session.commit()
    return result.inserted_primary_key[0]


def epoch(local: datetime) -> int:
    return int(local_naive_to_utc(local).timestamp())


def row(local: datetime, point, ignition, arrives: datetime | None = None):
    return {
        "imei": IMEI,
        "time_index": to_api_time(arrives or local),
        "device_timestamp": epoch(local),
        "latitude": point[0],
        "longitude": point[1],
        "speed": 30.0,
        "ignition": ignition,
        "moving": ignition,
        "plate": None,
    }


def drive(start: datetime, origin, destination, minutes=15, arrives_after=None):
    """Parked a minute before, a position every minute while driving, then the stop."""
    late = arrives_after or timedelta(0)
    rows = [row(start - timedelta(minutes=1), origin, 0, start - timedelta(minutes=1) + late)]
    for i in range(minutes):
        fraction = i / minutes
        point = (
            origin[0] + (destination[0] - origin[0]) * fraction,
            origin[1] + (destination[1] - origin[1]) * fraction,
        )
        at = start + timedelta(minutes=i)
        rows.append(row(at, point, 1, at + late))
    end = start + timedelta(minutes=minutes)
    rows.append(row(end, destination, 0, end + late))
    return rows


def working_day(day, **kwargs):
    return drive(datetime(2026, 3, day, 8), HOME, CITIZEN, **kwargs) + drive(
        datetime(2026, 3, day, 10), CITIZEN, HOME, **kwargs
    )


POSITIONS = working_day(3) + working_day(4) + working_day(5)
ONE_WAY_KM = calc_distance(HOME, CITIZEN)


class FakeClient:
    def __init__(self, positions_by_imei, failing=(), error=None):
        self.positions_by_imei = positions_by_imei
        self.failing = set(failing)
        self.error = error or GpsConnectorRequestError("partial response")
        self.requests = []

    def get_devices(self):
        return [{"imei": imei} for imei in self.positions_by_imei]

    def iter_positions(self, imei, start, end):
        self.requests.append((imei, start, end))
        if imei in self.failing:
            yield self.positions_by_imei[imei][0]
            raise self.error
        start_utc, end_utc = local_naive_to_utc(start), local_naive_to_utc(end)
        for position in self.positions_by_imei[imei]:
            if start_utc <= parse_utc(position["time_index"]) < end_utc:
                yield position


def home(session) -> int:
    return insert(
        session,
        AllowedStarts,
        address="Eksempelvej 1",
        latitude=HOME[0],
        longitude=HOME[1],
    )


def car(session, location, imei=IMEI, source="gpsconnector", **values) -> int:
    defaults = dict(
        external_id=imei,
        imei=imei,
        source=source,
        plate="AB12345",
        location=location,
        omkostning_aar=40_000.0,
        wltp_el=150.0,
        type=3,
        fuel=3,
    )
    return insert(session, Cars, **{**defaults, **values})


def run(session, client, now=NOW, max_date=datetime(2026, 3, 1)):
    sync_roundtrips(session, [client], max_date=max_date, now=now)


def test_positions_become_roundtrips_in_local_time(session):
    car_id = car(session, home(session))

    run(session, FakeClient({IMEI: POSITIONS}))

    roundtrips = session.query(RoundTrips).order_by(RoundTrips.start_time).all()
    assert len(roundtrips) >= 2
    assert {rt.car_id for rt in roundtrips} == {car_id}
    assert (roundtrips[0].start_time, roundtrips[0].end_time) == (
        datetime(2026, 3, 3, 8),
        datetime(2026, 3, 3, 10, 15),
    )
    assert roundtrips[0].distance == pytest.approx(2 * ONE_WAY_KM, rel=0.01)


def test_first_run_reads_from_max_date_one_day_at_a_time_until_now(session):
    car(session, home(session))
    client = FakeClient({IMEI: POSITIONS})

    run(session, client)

    windows = [(start, end) for _, start, end in client.requests]
    assert windows[0][0] == datetime(2026, 2, 28, 23)
    assert all(end - start <= timedelta(days=1) for start, end in windows)
    assert all(a[1] == b[0] for a, b in zip(windows, windows[1:]))
    assert windows[-1][1] == NOW
    assert len(windows) == 10


def test_first_run_reads_at_most_90_days_back(session):
    car(session, home(session))
    client = FakeClient({IMEI: []})

    run(session, client, max_date=datetime(2025, 1, 1))

    assert client.requests[0][1] == NOW - timedelta(days=90)


def test_next_run_continues_from_the_newest_roundtrip(session):
    car(session, home(session))
    client = FakeClient({IMEI: list(POSITIONS)})
    run(session, client)
    newest = session.query(sa.func.max(RoundTrips.end_time)).scalar()
    count = session.query(RoundTrips).count()
    client.positions_by_imei[IMEI] += working_day(6)
    client.requests.clear()

    run(session, client, now=datetime(2026, 3, 11))

    assert client.requests[0][1] == newest - timedelta(hours=1)
    starts = [rt.start_time for rt in session.query(RoundTrips)]
    assert len(starts) == len(set(starts))
    assert session.query(RoundTrips).count() > count


def test_car_taken_over_continues_its_history(session):
    car_id = car(session, home(session))
    insert(
        session,
        RoundTrips,
        car_id=car_id,
        start_time=datetime(2026, 3, 2, 9),
        end_time=datetime(2026, 3, 2, 12),
        distance=20.0,
    )
    client = FakeClient({IMEI: POSITIONS})

    run(session, client)

    assert client.requests[0][1] == datetime(2026, 3, 2, 11)
    assert session.query(RoundTrips).filter(RoundTrips.car_id == car_id).count() > 1


def test_positions_from_before_the_start_are_dropped():
    client = FakeClient(
        {
            IMEI: drive(datetime(2026, 3, 3, 10), CITIZEN, HOME, arrives_after=timedelta(hours=2))
            + drive(datetime(2026, 3, 3, 13), HOME, CITIZEN)
        }
    )

    trips = fetch_trips(client, IMEI, datetime(2026, 3, 3, 11), datetime(2026, 3, 4), 1)

    assert [t["start_time"] for t in trips] == [datetime(2026, 3, 3, 13)]


def test_the_hour_before_the_start_shows_the_car_was_parked():
    # the last roundtrip ended at 12:00, a minute after the ignition-off it was built from
    rows = [row(datetime(2026, 3, 3, 11, 59), HOME, 0)] + drive(
        datetime(2026, 3, 3, 14), HOME, CITIZEN
    )[1:]
    client = FakeClient({IMEI: rows})

    trips = fetch_trips(client, IMEI, datetime(2026, 3, 3, 12), NOW, 1)

    assert [t["start_time"] for t in trips] == [datetime(2026, 3, 3, 14)]


def test_positions_dated_before_the_read_are_dropped():
    # a wrong device clock dates a position in 2007; it arrives within the read
    stale = {**row(datetime(2026, 3, 3, 13), CITIZEN, 0), "device_timestamp": 1_180_000_000}
    rows = [stale] + drive(datetime(2026, 3, 3, 14), HOME, CITIZEN)
    start = datetime(2026, 3, 3, 12)

    positions = read_positions(FakeClient({IMEI: rows}), IMEI, start, NOW)

    assert len(positions) == len(rows) - 1
    assert min(p.timestamp for p in positions) >= epoch(start - timedelta(hours=1))


def test_positions_dated_in_the_future_are_dropped():
    # a wrong device clock dates a drive 400 days ahead; it arrives an hour ago
    later = NOW + timedelta(days=400, hours=8)
    future = drive(later, HOME, CITIZEN) + drive(later + timedelta(hours=2), CITIZEN, HOME)
    rows = POSITIONS + [
        {**r, "time_index": to_api_time(NOW - timedelta(hours=1))} for r in future
    ]

    trips = fetch_trips(FakeClient({IMEI: rows}), IMEI, datetime(2026, 3, 1), NOW, 1)

    assert trips and max(t["end_time"] for t in trips) <= NOW


def test_late_positions_are_caught_in_a_later_day(session):
    car(session, home(session))
    late = working_day(3, arrives_after=timedelta(days=1)) + working_day(4) + working_day(5)

    run(session, FakeClient({IMEI: late}))

    first = session.query(RoundTrips).order_by(RoundTrips.start_time).first()
    assert first.start_time == datetime(2026, 3, 3, 8)


def test_only_gpsconnector_cars_that_can_be_simulated_are_read(session):
    location = home(session)
    car(session, location, imei="000000000000002", source="skyhost-v2")
    car(session, location, imei="000000000000003", omkostning_aar=None)
    car(session, None, imei="000000000000004")
    car(session, location, imei="000000000000005", disabled=True)
    car(session, location, imei="000000000000006", wltp_el=None)
    client = FakeClient(
        {imei: POSITIONS for imei in (f"00000000000000{i}" for i in range(2, 7))}
    )

    run(session, client)

    assert client.requests == []
    assert session.query(RoundTrips).count() == 0


@pytest.mark.parametrize(
    "error", [GpsConnectorRequestError("partial"), requests.ConnectionError("reset")]
)
def test_a_failing_car_does_not_stop_the_others(session, error):
    location = home(session)
    car(session, location, imei="000000000000009", plate="XY99999")
    good = car(session, location)
    client = FakeClient(
        {"000000000000009": POSITIONS, IMEI: POSITIONS},
        failing={"000000000000009"},
        error=error,
    )

    run(session, client)

    assert {rt.car_id for rt in session.query(RoundTrips).all()} == {good}


def test_the_run_fails_when_no_car_could_be_read(session):
    car(session, home(session))
    client = FakeClient({IMEI: POSITIONS}, failing={IMEI})

    with pytest.raises(GpsConnectorRequestError):
        run(session, client)
    assert session.query(RoundTrips).count() == 0


class BrokenClient:
    def get_devices(self):
        raise GpsConnectorAuthError("the client secret has expired")

    def iter_positions(self, imei, start, end):
        raise AssertionError("a broken client is never asked for positions")


def test_a_failing_client_does_not_stop_the_others(session):
    car_id = car(session, home(session))

    sync_roundtrips(
        session, [BrokenClient(), FakeClient({IMEI: POSITIONS})],
        max_date=datetime(2026, 3, 1), now=NOW,
    )

    assert {rt.car_id for rt in session.query(RoundTrips).all()} == {car_id}


def test_the_run_fails_when_no_client_could_be_read(session):
    car(session, home(session))

    with pytest.raises(GpsConnectorAuthError):
        sync_roundtrips(session, [BrokenClient()], max_date=datetime(2026, 3, 1), now=NOW)


def test_a_device_without_an_imei_does_not_stop_the_run(session):
    car_id = car(session, home(session))

    class ClientWithABadDevice(FakeClient):
        def get_devices(self):
            return [{"plate": "XY99999"}] + super().get_devices()

    run(session, ClientWithABadDevice({IMEI: POSITIONS}))

    assert {rt.car_id for rt in session.query(RoundTrips).all()} == {car_id}


def test_car_no_client_can_read_is_skipped(session):
    car(session, home(session))
    client = FakeClient({})

    run(session, client)

    assert client.requests == []


def test_clean_removes_duplicate_roundtrips(engine, session):
    car_id = car(session, home(session))
    for _ in range(2):
        insert(
            session,
            RoundTrips,
            car_id=car_id,
            start_time=datetime(2026, 3, 3, 9),
            end_time=datetime(2026, 3, 3, 11),
        )

    remove_duplicate_and_expired_roundtrips(engine, sessionmaker(bind=engine))

    session.expire_all()
    assert session.query(RoundTrips).count() == 1


def test_preview_lists_trips_and_totals():
    client = FakeClient({IMEI: working_day(3)})

    lines = preview_lines(
        [client], IMEI, datetime(2026, 3, 3), datetime(2026, 3, 4)
    )

    assert len(lines) == 3
    assert lines[0].startswith("2026-03-03 08:00:00 -> 2026-03-03 08:15:00")
    assert lines[-1].startswith("2 trips")


def test_preview_shows_what_the_nightly_run_would_save():
    evening = drive(datetime(2026, 3, 2, 23, 30), HOME, CITIZEN)
    client = FakeClient({IMEI: evening + working_day(3)})

    lines = preview_lines([client], IMEI, datetime(2026, 3, 3), datetime(2026, 3, 4))

    assert lines[0].startswith("2026-03-03 08:00:00")
    assert lines[-1].startswith("2 trips")
    assert f"from {len(working_day(3))} positions" in lines[-1]


def test_preview_of_an_unknown_imei_says_so():
    lines = preview_lines([FakeClient({})], IMEI, datetime(2026, 3, 3), datetime(2026, 3, 4))
    assert lines == [f"No GPS-connector client can read {IMEI}"]


def parking_spot(latitude, longitude, location=None):
    return AllowedStartSchema(
        id=location,
        address="Testvej 1",
        latitude=latitude,
        longitude=longitude,
        additional_starts=None,
        car_count=None,
        addition_date=None,
    )


def precision(session, cars, start, client):
    return list(
        location_precision_test(
            session,
            keys=[],
            location=1,
            cars=cars,
            test_specific_start=start,
            start_date=datetime(2026, 3, 1),
            clients=[client],
            now=NOW,
        )
    )


def test_precision_at_the_right_parking_spot_is_full(session):
    car_id = car(session, home(session))

    results = precision(
        session, session.query(Cars).all(), parking_spot(*HOME), FakeClient({IMEI: POSITIONS})
    )

    assert [(r["car_id"], r["precision"]) for r in results] == [(car_id, 1.0)]
    assert results[0]["kilometers"] > 0
    assert session.query(RoundTrips).count() == 0


def test_precision_at_a_wrong_parking_spot_is_zero(session):
    car(session, home(session))

    results = precision(
        session, session.query(Cars).all(), parking_spot(55.40, 10.40), FakeClient({IMEI: POSITIONS})
    )

    assert results[0]["precision"] == 0


def test_precision_of_a_car_without_positions_is_zero(session):
    car_id = car(session, home(session))

    results = precision(
        session, session.query(Cars).all(), parking_spot(*HOME), FakeClient({IMEI: []})
    )

    assert results == [{"car_id": car_id, "precision": 0, "kilometers": 0}]


def test_precision_skips_a_car_whose_positions_cannot_be_read(session):
    location = home(session)
    car(session, location, imei="000000000000009", plate="XY99999")
    good = car(session, location)
    client = FakeClient(
        {"000000000000009": POSITIONS, IMEI: POSITIONS}, failing={"000000000000009"}
    )

    results = precision(session, session.query(Cars).all(), parking_spot(*HOME), client)

    assert [r["car_id"] for r in results] == [good]


def precision_from_keys(session, keys):
    return list(
        location_precision_test(
            session, keys, 1, [], parking_spot(*HOME), datetime(2026, 3, 1)
        )
    )


def test_precision_with_unpaired_keys_tests_nothing(session, monkeypatch):
    # the location test also covers other sources, so bad keys must not stop it
    monkeypatch.setenv("GPS_CONNECTOR_TOKEN_URL", "https://auth.example.test/token")
    monkeypatch.setenv("GPS_CONNECTOR_API_URL", "https://gps.example.test/api")

    assert precision_from_keys(session, ["cli_1", "sec_1", "cli_2"]) == []


class UnreadableClient(FakeClient):
    def get_devices(self):
        raise GpsConnectorAuthError("the client secret has expired")


def test_precision_tests_nothing_when_no_client_can_be_read(session):
    car(session, home(session))

    results = precision(
        session, session.query(Cars).all(), parking_spot(*HOME), UnreadableClient({IMEI: POSITIONS})
    )

    assert results == []


def test_precision_without_the_urls_tests_nothing(session, monkeypatch):
    monkeypatch.delenv("GPS_CONNECTOR_TOKEN_URL", raising=False)
    monkeypatch.delenv("GPS_CONNECTOR_API_URL", raising=False)

    assert precision_from_keys(session, ["cli_1", "sec_1"]) == []


def test_location_module_offers_the_gpsconnector_precision_test():
    from fleetmanager.location import util as location_util

    assert location_util.precision_test_gpsconnector is location_precision_test
