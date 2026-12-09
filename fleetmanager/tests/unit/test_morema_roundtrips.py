from datetime import datetime

import pytest
import sqlalchemy as sa
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from fleetmanager.api.location.schemas import AllowedStart as AllowedStartSchema
from fleetmanager.data_access.db_engine import create_defaults
from fleetmanager.data_access.dbschema import AllowedStarts, Base, Cars, RoundTrips
from fleetmanager.extractors.morema.api_util import (
    MoremaGraphQLError,
    MoremaRequestError,
)
from fleetmanager.extractors.morema.parsers import parse_utc, parse_vehicle
from fleetmanager.extractors.morema.queries import VEHICLE_IDS, VEHICLE_TRIPS
from fleetmanager.extractors.morema.updatedb import (
    RoundtripComparison,
    build_roundtrip_comparisons,
    format_comparison,
    location_precision_test,
    remove_duplicate_and_expired_roundtrips,
    sync_roundtrips,
)
from fleetmanager.model.roundtripaggregator import calc_distance

UNAUTHORIZED = MoremaGraphQLError(
    [{"message": "no installation", "extensions": {"code": "UNAUTHORIZED"}}]
)

HOME = (56.15, 10.20)
CITIZEN = (56.20, 10.25)
VEHICLE_ID = "6f1c2a4e-0000-4000-8000-000000000001"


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


def trip(start, end, origin, destination, metres=6_500):
    # Morema sends UTC times and [longitude, latitude]
    return {
        "id": f"t-{start}",
        "period": {"from": start, "to": end},
        "length": metres,
        "origin": {"coordinates": [origin[1], origin[0]]},
        "destination": {"coordinates": [destination[1], destination[0]]},
    }


def working_day(day):
    return [
        trip(
            f"2025-03-{day:02d}T08:00:00Z",
            f"2025-03-{day:02d}T08:15:00Z",
            HOME,
            CITIZEN,
        ),
        trip(
            f"2025-03-{day:02d}T10:00:00Z",
            f"2025-03-{day:02d}T10:15:00Z",
            CITIZEN,
            HOME,
        ),
    ]


TRIPS = working_day(3) + working_day(4) + working_day(5)


class FakeClient:
    def __init__(self, trips_by_vehicle, failing=(), error=UNAUTHORIZED):
        self.trips_by_vehicle = trips_by_vehicle
        self.failing = set(failing)
        self.error = error
        self.trip_requests = []

    def paginate(self, query, connection, variables=None):
        if query == VEHICLE_IDS:
            yield from ({"id": vehicle_id} for vehicle_id in self.trips_by_vehicle)
            return
        assert query == VEHICLE_TRIPS
        self.trip_requests.append(variables)
        if variables["resourceId"] in self.failing:
            raise self.error
        start, end = parse_utc(variables["from"]), parse_utc(variables["to"])
        for node in self.trips_by_vehicle[variables["resourceId"]]:
            if start <= parse_utc(node["period"]["from"]) < end:
                yield node


def home(session) -> int:
    return insert(
        session,
        AllowedStarts,
        address="Eksempelvej 1",
        latitude=HOME[0],
        longitude=HOME[1],
    )


def car(session, location, external_id=VEHICLE_ID, source="morema", **values) -> int:
    defaults = dict(
        external_id=external_id,
        source=source,
        plate="AB12345",
        location=location,
        omkostning_aar=40_000.0,
        wltp_el=150.0,
        type=3,
        fuel=3,
    )
    return insert(session, Cars, **{**defaults, **values})


def run(session, client, now=datetime(2025, 3, 10)):
    sync_roundtrips(session, [client], max_date=datetime(2025, 3, 1), now=now)


def test_trips_become_roundtrips_in_local_time(session):
    car_id = car(session, home(session))

    run(session, FakeClient({VEHICLE_ID: TRIPS}))

    roundtrips = session.query(RoundTrips).order_by(RoundTrips.start_time).all()
    assert len(roundtrips) == 2
    assert {rt.car_id for rt in roundtrips} == {car_id}
    assert (roundtrips[0].start_time, roundtrips[0].end_time) == (
        datetime(2025, 3, 3, 9),
        datetime(2025, 3, 3, 11, 15),
    )
    assert roundtrips[0].distance == pytest.approx(13.0)


def test_first_run_starts_at_max_date_and_runs_to_now(session):
    car(session, home(session))
    client = FakeClient({VEHICLE_ID: TRIPS})

    run(session, client)

    assert client.trip_requests[0]["from"] == "2025-02-28T23:00:00Z"
    assert client.trip_requests[0]["to"] == "2025-03-09T23:00:00Z"


def test_next_run_continues_from_the_newest_roundtrip(session):
    car(session, home(session))
    client = FakeClient({VEHICLE_ID: list(TRIPS)})
    run(session, client)
    client.trips_by_vehicle[VEHICLE_ID] += working_day(6)

    run(session, client, now=datetime(2025, 3, 11))

    assert client.trip_requests[-1]["from"] == "2025-03-04T10:15:00Z"
    starts = [
        rt.start_time
        for rt in session.query(RoundTrips).order_by(RoundTrips.start_time)
    ]
    assert starts == [datetime(2025, 3, day, 9) for day in (3, 4, 5)]


def test_car_taken_over_from_skyhost_continues_its_history(session):
    location = home(session)
    car_id = car(session, location)
    insert(
        session,
        RoundTrips,
        car_id=car_id,
        start_time=datetime(2025, 3, 2, 9),
        end_time=datetime(2025, 3, 2, 12),
        distance=20.0,
    )
    client = FakeClient({VEHICLE_ID: TRIPS})

    run(session, client)

    assert client.trip_requests[0]["from"] == "2025-03-02T11:00:00Z"
    assert session.query(RoundTrips).filter(RoundTrips.car_id == car_id).count() == 3


def test_only_morema_cars_that_can_be_simulated_are_read(session):
    location = home(session)
    car(session, location, external_id="350000000000001", source="skyhost-v2")
    car(session, location, external_id="m-no-cost", omkostning_aar=None)
    car(session, None, external_id="m-no-location")
    car(session, location, external_id="m-disabled", disabled=True)
    client = FakeClient(
        {"m-no-cost": TRIPS, "m-no-location": TRIPS, "m-disabled": TRIPS}
    )

    run(session, client)

    assert client.trip_requests == []
    assert session.query(RoundTrips).count() == 0


@pytest.mark.parametrize("error", [UNAUTHORIZED, MoremaRequestError("503 five times")])
def test_a_failing_vehicle_does_not_stop_the_others(session, error):
    location = home(session)
    car(session, location, external_id="m-broken", plate="XY99999")
    good = car(session, location)
    client = FakeClient(
        {"m-broken": TRIPS, VEHICLE_ID: TRIPS}, failing={"m-broken"}, error=error
    )

    run(session, client)

    assert {rt.car_id for rt in session.query(RoundTrips).all()} == {good}


def test_the_run_fails_when_no_car_could_be_read(session):
    car(session, home(session))
    client = FakeClient({VEHICLE_ID: TRIPS}, failing={VEHICLE_ID})

    with pytest.raises(MoremaRequestError):
        run(session, client)


def test_car_no_client_can_read_is_skipped(session):
    car(session, home(session))
    client = FakeClient({})

    run(session, client)

    assert client.trip_requests == []


def test_clean_removes_duplicate_roundtrips(engine, session):
    car_id = car(session, home(session))
    for _ in range(2):
        insert(
            session,
            RoundTrips,
            car_id=car_id,
            start_time=datetime(2025, 3, 3, 9),
            end_time=datetime(2025, 3, 3, 11),
        )

    remove_duplicate_and_expired_roundtrips(engine, sessionmaker(bind=engine))

    session.expire_all()
    assert session.query(RoundTrips).count() == 1


def skyhost_node(plate="AB 12 345"):
    return parse_vehicle(
        {"id": VEHICLE_ID, "properties": {"registrationNumber": plate}}
    )


def test_compare_puts_skyhost_roundtrips_next_to_moremas_and_writes_nothing(session):
    car_id = car(
        session, home(session), external_id="350000000000001", source="skyhost-v2"
    )
    for day in (3, 4):
        insert(
            session,
            RoundTrips,
            car_id=car_id,
            start_time=datetime(2025, 3, day, 9),
            end_time=datetime(2025, 3, day, 11, 15),
            distance=13.0,
        )
    client = FakeClient({VEHICLE_ID: TRIPS})

    comparisons = build_roundtrip_comparisons(
        session,
        [skyhost_node()],
        {VEHICLE_ID: client},
        datetime(2025, 3, 1),
        datetime(2025, 3, 5),
        now=datetime(2025, 3, 20),
    )

    assert comparisons == [
        RoundtripComparison(
            car_id, "AB12345", 2, 26.0, 2, pytest.approx(26.0), morema_trips=4
        )
    ]
    assert comparisons[0].matches
    session.rollback()
    assert session.query(RoundTrips).count() == 2
    assert session.get(Cars, car_id).source == "skyhost-v2"


def test_compare_skips_cars_without_roundtrips_in_the_period(session):
    car(session, home(session), external_id="350000000000001", source="skyhost-v2")
    client = FakeClient({VEHICLE_ID: TRIPS})

    assert (
        build_roundtrip_comparisons(
            session,
            [skyhost_node()],
            {VEHICLE_ID: client},
            datetime(2025, 3, 1),
            datetime(2025, 3, 10),
        )
        == []
    )


def skyhost_car_with_roundtrips(session, distance=13.0) -> int:
    car_id = car(
        session, home(session), external_id="350000000000001", source="skyhost-v2"
    )
    for day in (3, 4):
        insert(
            session,
            RoundTrips,
            car_id=car_id,
            start_time=datetime(2025, 3, day, 9),
            end_time=datetime(2025, 3, day, 11, 15),
            distance=distance,
        )
    return car_id


def compare(session, owners):
    return build_roundtrip_comparisons(
        session,
        [skyhost_node()],
        owners,
        datetime(2025, 3, 1),
        datetime(2025, 3, 5),
        now=datetime(2025, 3, 20),
    )


def test_compare_marks_a_car_no_client_can_read(session):
    skyhost_car_with_roundtrips(session)

    comparisons = compare(session, {})

    assert comparisons[0].unreadable == "no Morema client can read it"


def test_compare_marks_a_car_whose_trips_could_not_be_read(session):
    skyhost_car_with_roundtrips(session)
    client = FakeClient({VEHICLE_ID: TRIPS}, failing={VEHICLE_ID})

    comparisons = compare(session, {VEHICLE_ID: client})

    assert comparisons[0].unreadable == "could not read its trips"


def test_compare_uses_the_distances_the_roundtrips_get(session, monkeypatch):
    monkeypatch.setenv("BIRD_FLIGHT", "true")
    bird_flight = 2 * calc_distance(HOME, CITIZEN)
    skyhost_car_with_roundtrips(session, distance=bird_flight)

    comparisons = compare(session, {VEHICLE_ID: FakeClient({VEHICLE_ID: TRIPS})})

    assert comparisons[0].morema_km == pytest.approx(2 * bird_flight)
    assert comparisons[0].matches


def test_compare_counts_morema_trips_that_form_no_roundtrip(session):
    skyhost_car_with_roundtrips(session)
    away = [
        trip("2025-03-03T08:00:00Z", "2025-03-03T08:15:00Z", CITIZEN, CITIZEN),
        trip("2025-03-04T08:00:00Z", "2025-03-04T08:15:00Z", CITIZEN, CITIZEN),
    ]

    comparisons = compare(session, {VEHICLE_ID: FakeClient({VEHICLE_ID: away})})

    assert (comparisons[0].morema_count, comparisons[0].morema_trips) == (0, 2)


def test_format_comparison():
    lines = format_comparison(
        [
            RoundtripComparison(1, "AB12345", 42, 1230.0, 42, 1228.0, morema_trips=97),
            RoundtripComparison(2, None, 30, 880.0, 21, 610.0),
            RoundtripComparison(
                3, None, 5, 90.0, unreadable="could not read its trips"
            ),
        ]
    )
    assert "from   97 trips" in lines[0]
    assert lines[0].endswith("ok")
    assert lines[1].endswith("DIFFERS")
    assert lines[2].endswith("could not read its trips")
    assert lines[-1] == "3 cars compared, 1 differ, 1 unreadable"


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
            start_date=datetime(2025, 3, 1),
            clients=[client],
            now=datetime(2025, 3, 10),
        )
    )


def test_precision_at_the_right_parking_spot_is_full(session):
    car_id = car(session, home(session))
    cars = session.query(Cars).all()

    results = precision(
        session, cars, parking_spot(*HOME), FakeClient({VEHICLE_ID: TRIPS})
    )

    assert results == [
        {"car_id": car_id, "precision": 1.0, "kilometers": pytest.approx(26.0)}
    ]
    assert session.query(RoundTrips).count() == 0


def test_precision_at_a_wrong_parking_spot_is_zero(session):
    car(session, home(session))
    cars = session.query(Cars).all()

    results = precision(
        session, cars, parking_spot(55.40, 10.40), FakeClient({VEHICLE_ID: TRIPS})
    )

    assert results[0]["precision"] == 0


def test_precision_of_a_car_without_trips_is_zero(session):
    car_id = car(session, home(session))

    results = precision(
        session,
        session.query(Cars).all(),
        parking_spot(*HOME),
        FakeClient({VEHICLE_ID: []}),
    )

    assert results == [{"car_id": car_id, "precision": 0, "kilometers": 0}]


def test_precision_skips_a_car_no_client_can_read(session):
    car(session, home(session))

    assert (
        precision(
            session, session.query(Cars).all(), parking_spot(*HOME), FakeClient({})
        )
        == []
    )


def precision_from_keys(session, keys):
    return list(
        location_precision_test(
            session, keys, 1, [], parking_spot(*HOME), datetime(2025, 3, 1)
        )
    )


def test_precision_needs_client_ids_and_secrets_in_pairs(session, monkeypatch):
    monkeypatch.setenv("MOREMA_TOKEN_URL", "https://auth.example.test/token")
    monkeypatch.setenv("MOREMA_GRAPHQL_URL", "https://api.example.test/graphql")

    with pytest.raises(ValueError):
        precision_from_keys(session, ["cli_1", "sec_1", "cli_2"])


def test_precision_without_the_morema_urls_tests_nothing(session, monkeypatch):
    monkeypatch.delenv("MOREMA_TOKEN_URL", raising=False)
    monkeypatch.delenv("MOREMA_GRAPHQL_URL", raising=False)

    assert precision_from_keys(session, ["cli_1", "sec_1"]) == []


def test_location_module_offers_the_morema_precision_test():
    from fleetmanager.location import util as location_util

    assert location_util.precision_test_morema is location_precision_test
