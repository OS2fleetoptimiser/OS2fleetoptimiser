from datetime import datetime

import pytest
import sqlalchemy as sa
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from fleetmanager.data_access.db_engine import create_defaults
from fleetmanager.data_access.dbschema import AllowedStarts, Base, Cars, RoundTrips
from fleetmanager.extractors.morema.linking import (
    CONFLICT,
    LINK,
    NEW,
    imeis_moved_to_morema,
)
from fleetmanager.extractors.morema.parsers import parse_vehicle
from fleetmanager.extractors.morema.updatedb import (
    fetch_vehicles,
    sync_allowed_starts,
    sync_vehicles,
)

IMEI = "350000000000001"
MOREMA_ID = "6f1c2a4e-0000-4000-8000-000000000001"
ADDRESS = "Eksempelvej 1, 8000 Aarhus C"


@pytest.fixture
def session():
    engine = sa.create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    create_defaults(engine)
    s = sessionmaker(bind=engine)()
    yield s
    s.close()


def insert(session, table, **values) -> int:
    result = session.execute(sa.insert(table).values(**values))
    session.commit()
    return result.inserted_primary_key[0]


def node(
    id=MOREMA_ID,
    plate="AB 12 345",
    imei=IMEI,
    group="Hjemmeplejen Nord",
    status="REGISTERED",
    **properties,
):
    return {
        "id": id,
        "owningGroup": {
            "id": "g-1",
            "name": group,
            "address": {
                "text": ADDRESS,
                "location": {"coordinates": [10.2039, 56.1629]},
            },
        },
        "lease": None,
        "properties": {
            "registrationNumber": plate,
            "brand": "Volkswagen",
            "model": "ID.3",
            "kind": "CAR",
            "fuelType": "ELECTRIC",
            "electricityEfficiency": 154.0,
            "electricRange": 425_000,
            "co2": 0,
            "vehicleStatus": status,
            "displayName": "Bil 12",
            **properties,
        },
        "sensorRelations": {
            "nodes": [
                {
                    "sensorId": "s-1",
                    "startedAt": "2025-01-01T00:00:00Z",
                    "endedAt": None,
                    "sensor": {"identifier": imei},
                }
            ]
        },
    }


class DmrLookup:
    """Stands in for get_plate_info_from_api, which calls tjekbil.dk."""

    def __init__(self, result=None):
        self.result = result or {}
        self.plates = []

    def __call__(self, plate):
        self.plates.append(plate)
        return self.result


def run(session, *nodes, dmr=None, **kwargs):
    return sync_vehicles(
        session,
        [parse_vehicle(n) for n in nodes],
        plate_lookup=dmr or DmrLookup(),
        pause=lambda _: None,
        **kwargs,
    )


def skyhost_car(session, **values) -> int:
    defaults = dict(
        external_id=IMEI,
        source="skyhost-v2",
        imei=IMEI,
        plate="AB12345",
        make="VW",
        model="ID3",
        type=3,
        fuel=3,
        wltp_el=160.0,
        omkostning_aar=40_000.0,
        department="Hjemmeplejen Nord",
    )
    return insert(session, Cars, **{**defaults, **values})


def test_new_vehicle_is_created_with_morema_data(session):
    decisions = run(session, node(), description_fields=["displayName"])

    assert decisions[0].action == NEW
    car = session.query(Cars).one()
    assert (car.source, car.external_id) == ("morema", MOREMA_ID)
    assert car.imei == IMEI
    assert car.plate == "AB12345"
    assert (car.make, car.model) == ("Volkswagen", "ID.3")
    assert (car.fuel, car.type) == (3, 3)
    assert (car.wltp_el, car.range) == (154.0, 425.0)
    assert car.description == "Bil 12"


def test_skyhost_car_is_taken_over_with_its_history(session):
    location = insert(
        session, AllowedStarts, address=ADDRESS, latitude=56.16, longitude=10.20
    )
    car_id = skyhost_car(session, location=location)
    roundtrip = insert(
        session,
        RoundTrips,
        car_id=car_id,
        start_time=datetime(2025, 1, 1, 8),
        end_time=datetime(2025, 1, 1, 9),
    )

    decisions = run(session, node())

    assert (decisions[0].action, decisions[0].car_id) == (LINK, car_id)
    car = session.query(Cars).one()
    assert car.id == car_id
    assert (car.source, car.external_id) == ("morema", MOREMA_ID)
    assert (car.omkostning_aar, car.location) == (40_000.0, location)
    assert session.get(RoundTrips, roundtrip).car_id == car_id


def test_existing_values_for_make_model_and_co2_are_kept(session):
    car_id = skyhost_car(session, co2_pr_km=5.0)

    run(session, node())

    car = session.get(Cars, car_id)
    assert (car.make, car.model, car.co2_pr_km) == ("VW", "ID3", 5.0)
    assert car.wltp_el == 154.0


def test_running_twice_changes_nothing_more(session):
    run(session, node())
    first = session.query(Cars).one().id

    decisions = run(session, node())

    assert decisions[0].action == "existing"
    assert [car.id for car in session.query(Cars).all()] == [first]


def test_conflict_writes_nothing(session):
    by_plate = skyhost_car(session, imei="999", external_id="999")
    by_tracker = skyhost_car(session, plate=None)

    decisions = run(session, node())

    assert decisions[0].action == CONFLICT
    assert session.query(Cars).count() == 2
    assert {car.source for car in session.query(Cars).all()} == {"skyhost-v2"}
    assert {by_plate, by_tracker} == {car.id for car in session.query(Cars).all()}


def test_disabled_skyhost_car_is_linked_but_not_updated(session):
    car_id = skyhost_car(session, disabled=True, wltp_el=160.0)

    run(session, node())

    car = session.get(Cars, car_id)
    assert car.source == "morema"
    assert car.disabled
    assert car.wltp_el == 160.0


@pytest.mark.parametrize(
    "group, status", [("Teknik - Arkiveret", "REGISTERED"), ("Teknik", "SCRAPPED")]
)
def test_archived_or_scrapped_vehicle_is_disabled(session, group, status):
    car_id = skyhost_car(session)

    run(session, node(group=group, status=status))

    assert session.get(Cars, car_id).disabled


def test_location_is_set_from_the_group_address_only_when_asked(session):
    location = insert(
        session, AllowedStarts, address=ADDRESS, latitude=56.16, longitude=10.20
    )

    run(session, node(), update_vehicle_location=False)
    assert session.query(Cars).one().location is None

    run(session, node(), update_vehicle_location=True)
    car = session.query(Cars).one()
    assert (car.location, car.department) == (location, "Hjemmeplejen Nord")


def test_dmr_is_asked_only_when_data_is_missing(session):
    dmr = DmrLookup({"drivkraft": "el", "make": "DMR make"})
    run(session, node(), dmr=dmr)
    assert dmr.plates == ["AB12345"]

    run(session, node(), dmr=dmr)
    assert dmr.plates == ["AB12345"]
    assert session.query(Cars).one().make == "Volkswagen"


def test_skyhost_guard_sees_the_taken_over_imei(session):
    skyhost_car(session)

    run(session, node())

    assert imeis_moved_to_morema(session.query(Cars).all()) == {IMEI}


def test_skyhost_guard_ignores_skyhost_cars(session):
    skyhost_car(session)
    assert imeis_moved_to_morema(session.query(Cars).all()) == set()


def test_allowed_starts_are_created_once_per_group_address(session):
    no_coordinates = node(id="m-2")
    no_coordinates["owningGroup"] = {
        "id": "g-2",
        "name": "Uden",
        "address": {"text": "Andetsted 2", "location": None},
    }

    vehicles = [parse_vehicle(n) for n in (node(), node(id="m-3"), no_coordinates)]

    assert sync_allowed_starts(session, vehicles) == 1
    assert sync_allowed_starts(session, [parse_vehicle(node())]) == 0

    start = session.query(AllowedStarts).one()
    assert (start.address, start.latitude, start.longitude) == (
        ADDRESS,
        56.1629,
        10.2039,
    )


class ListingClient:
    def __init__(self, *nodes):
        self.nodes = nodes

    def paginate(self, query, connection, variables=None):
        yield from self.nodes


def test_vehicle_two_clients_can_read_is_taken_over_once(session):
    car_id = skyhost_car(session)
    vehicles = fetch_vehicles([ListingClient(node()), ListingClient(node())])

    decisions = run_vehicles(session, vehicles)

    assert [(d.action, d.car_id) for d in decisions] == [(LINK, car_id)]
    assert session.get(Cars, car_id).source == "morema"


def test_stored_plate_is_used_for_dmr_when_morema_has_none(session):
    skyhost_car(session, make=None)
    dmr = DmrLookup()

    run(session, node(plate=None), dmr=dmr)

    assert dmr.plates == ["AB12345"]


def run_vehicles(session, vehicles):
    return sync_vehicles(
        session, vehicles, plate_lookup=DmrLookup(), pause=lambda _: None
    )
