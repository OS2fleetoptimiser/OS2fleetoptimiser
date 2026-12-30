from datetime import datetime

import pytest
import requests
import sqlalchemy as sa
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from fleetmanager.data_access.db_engine import create_defaults
from fleetmanager.data_access.dbschema import AllowedStarts, Base, Cars, RoundTrips
from fleetmanager.extractors.gpsconnector.api_util import GpsConnectorAuthError
from fleetmanager.extractors.gpsconnector.linking import (
    CONFLICT,
    EXISTING,
    LINK,
    NEW,
    SWAP,
)
from fleetmanager.extractors.gpsconnector.updatedb import (
    dry_run_lines,
    fetch_vehicles,
    sync_allowed_starts,
    sync_vehicles,
    vehicles_to_sync,
)

IMEI = "000000000000001"
AFDELING = "0000000000000a01"
ARCHIVED = "0000000000000a02"
ADDRESS = "Eksempelvej 1, 8000 Aarhus C"

ORG = {
    "forvaltninger": [
        {
            "id": "00000000000000f1",
            "name": "Sundhed og Omsorg",
            "afdelinger": [
                {"id": AFDELING, "name": "Hjemmeplejen Nord"},
                {"id": ARCHIVED, "name": "Arkiveret"},
            ],
        }
    ]
}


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


def device(imei=IMEI, plate="AB 12 345", **values):
    return {
        "imei": imei,
        "plate": plate,
        "make": "Volkswagen",
        "model": "ID.3",
        "fuel_type": "el",
        "vehicle_type": "personbil",
        "fuel_usage": 154.0,
        "capacity": 425,
        "cost": 250_000,
        "associated_location": ADDRESS,
        "afdeling_id": AFDELING,
        **values,
    }


class FakeClient:
    def __init__(self, *devices, org=ORG):
        self.devices = list(devices)
        self.org = org

    def get_org(self):
        return self.org

    def get_devices(self):
        return self.devices


class DmrLookup:
    """Stands in for get_plate_info_from_api, which calls tjekbil.dk."""

    def __init__(self, result=None):
        self.result = result or {}
        self.plates = []

    def __call__(self, plate):
        self.plates.append(plate)
        return self.result


def vehicles(*devices):
    return fetch_vehicles([FakeClient(*devices)])


def run(session, *devices, dmr=None, **kwargs):
    return sync_vehicles(
        session,
        vehicles(*devices),
        plate_lookup=dmr or DmrLookup(),
        pause=lambda _: None,
        **kwargs,
    )


def other_car(session, **values) -> int:
    defaults = dict(
        external_id="350000000000009",
        source="skyhost-v2",
        imei="350000000000009",
        plate="AB12345",
        make="VW",
        model="ID3",
        type=3,
        fuel=3,
        wltp_el=160.0,
        omkostning_aar=40_000.0,
        department="Typed by a user",
    )
    return insert(session, Cars, **{**defaults, **values})


def test_new_vehicle_is_created(session):
    decisions = run(session, device())

    assert decisions[0].action == NEW
    car = session.query(Cars).one()
    assert (car.source, car.external_id, car.imei) == ("gpsconnector", IMEI, IMEI)
    assert car.plate == "AB12345"
    assert (car.make, car.model) == ("Volkswagen", "ID.3")
    assert (car.fuel, car.type) == (3, 3)
    assert (car.wltp_el, car.wltp_fossil, car.range) == (154.0, None, 425.0)
    assert (car.department, car.forvaltning) == ("Hjemmeplejen Nord", "Sundhed og Omsorg")
    assert car.omkostning_aar is None
    assert not car.disabled


def test_existing_car_is_updated(session):
    run(session, device())
    car_id = session.query(Cars).one().id

    decisions = run(session, device(fuel_usage=170.0, afdeling_id=None))

    assert (decisions[0].action, decisions[0].car_id) == (EXISTING, car_id)
    car = session.query(Cars).one()
    assert car.wltp_el == 170.0
    assert car.department == "Hjemmeplejen Nord"


def test_department_from_the_api_only_fills_what_is_empty(session):
    car_id = other_car(session, imei=IMEI, external_id=IMEI)

    run(session, device(), take_over_from={"skyhost-v2"})

    car = session.get(Cars, car_id)
    assert (car.department, car.forvaltning) == ("Typed by a user", "Sundhed og Omsorg")


def test_a_department_typed_later_is_not_overwritten(session):
    run(session, device())
    car = session.query(Cars).one()
    car.department = "Hjemmeplejen Syd"
    session.commit()

    run(session, device())

    session.expire_all()
    assert session.query(Cars).one().department == "Hjemmeplejen Syd"


def test_existing_car_without_department_gets_it(session):
    run(session, device(afdeling_id=None))
    assert session.query(Cars).one().department is None

    run(session, device())

    session.expire_all()
    car = session.query(Cars).one()
    assert (car.department, car.forvaltning) == ("Hjemmeplejen Nord", "Sundhed og Omsorg")


def test_vehicle_without_department_keeps_the_typed_one(session):
    car_id = other_car(session)

    run(session, device(afdeling_id=None))

    assert session.get(Cars, car_id).department == "Typed by a user"


def test_archived_department_disables_the_car(session):
    run(session, device(afdeling_id=ARCHIVED))

    assert session.query(Cars).one().disabled


def test_disabled_car_is_not_updated(session):
    run(session, device(afdeling_id=ARCHIVED))

    run(session, device(fuel_usage=999.0))

    car = session.query(Cars).one()
    assert car.disabled
    assert car.wltp_el == 154.0


def test_car_of_another_source_is_taken_over_by_plate_with_its_history(session):
    location = insert(
        session, AllowedStarts, address=ADDRESS, latitude=56.16, longitude=10.20
    )
    car_id = other_car(session, location=location)
    roundtrip = insert(
        session,
        RoundTrips,
        car_id=car_id,
        start_time=datetime(2026, 1, 1, 8),
        end_time=datetime(2026, 1, 1, 9),
    )

    decisions = run(session, device(), take_over_from={"skyhost-v2"})

    assert (decisions[0].action, decisions[0].car_id) == (LINK, car_id)
    car = session.query(Cars).one()
    assert car.id == car_id
    assert (car.source, car.external_id, car.imei) == ("gpsconnector", IMEI, IMEI)
    assert (car.omkostning_aar, car.location) == (40_000.0, location)
    assert (car.make, car.model) == ("VW", "ID3")
    assert car.wltp_el == 154.0
    assert session.get(RoundTrips, roundtrip).car_id == car_id


def test_car_of_another_source_is_taken_over_by_imei(session):
    car_id = other_car(session, source="morema", external_id="m-1", imei=IMEI, plate=None)

    decisions = run(session, device(plate=None), take_over_from={"morema"})

    assert (decisions[0].action, decisions[0].car_id) == (LINK, car_id)
    assert session.get(Cars, car_id).source == "gpsconnector"


def test_car_of_a_source_not_listed_is_left_alone(session):
    car_id = other_car(session)

    decisions = run(session, device())

    assert decisions[0].action == CONFLICT
    assert [(c.id, c.source) for c in session.query(Cars).all()] == [(car_id, "skyhost-v2")]


def test_tracker_swap_moves_the_car_with_its_history(session):
    location = insert(
        session, AllowedStarts, address=ADDRESS, latitude=56.16, longitude=10.20
    )
    run(session, device())
    car = session.query(Cars).one()
    car.omkostning_aar, car.location = 40_000.0, location
    session.commit()
    car_id = car.id
    roundtrip = insert(
        session,
        RoundTrips,
        car_id=car_id,
        start_time=datetime(2026, 1, 1, 8),
        end_time=datetime(2026, 1, 1, 9),
    )

    decisions = run(session, device(imei="000000000000002"))

    assert (decisions[0].action, decisions[0].car_id) == (SWAP, car_id)
    session.expire_all()
    car = session.query(Cars).one()
    assert car.id == car_id
    assert (car.source, car.external_id, car.imei) == (
        "gpsconnector",
        "000000000000002",
        "000000000000002",
    )
    assert (car.omkostning_aar, car.location) == (40_000.0, location)
    assert session.get(RoundTrips, roundtrip).car_id == car_id


def test_no_tracker_swap_while_the_old_imei_is_still_listed(session):
    run(session, device())
    car_id = session.query(Cars).one().id

    decisions = run(session, device(), device(imei="000000000000002"))

    assert [d.action for d in decisions] == [EXISTING, NEW]
    session.expire_all()
    assert session.get(Cars, car_id).external_id == IMEI


def test_a_tracker_reporting_another_plate_leaves_its_car_alone(session):
    run(session, device())
    car_id = session.query(Cars).one().id
    roundtrip = insert(
        session,
        RoundTrips,
        car_id=car_id,
        start_time=datetime(2026, 1, 1, 8),
        end_time=datetime(2026, 1, 1, 9),
    )

    decisions = run(session, device(plate="CD 67 890"))

    assert decisions[0].action == CONFLICT
    session.expire_all()
    car = session.query(Cars).one()
    assert (car.id, car.plate, car.external_id) == (car_id, "AB12345", IMEI)
    assert session.get(RoundTrips, roundtrip).car_id == car_id


def test_a_deleted_manual_car_keeps_the_device_and_stays_deleted(session):
    car_id = other_car(session, source=None, external_id=None, imei=None, deleted=True)

    decisions = run(session, device())

    assert (decisions[0].action, decisions[0].car_id) == (LINK, car_id)
    car = session.query(Cars).one()
    assert (car.id, car.source, car.external_id, car.imei) == (
        car_id,
        "gpsconnector",
        IMEI,
        IMEI,
    )
    assert car.deleted


def test_conflict_writes_nothing(session):
    other_car(session)
    other_car(session, source="morema", external_id="m-1")

    decisions = run(session, device(), take_over_from={"skyhost-v2", "morema"})

    assert decisions[0].action == CONFLICT
    assert {car.source for car in session.query(Cars).all()} == {"skyhost-v2", "morema"}


def test_ignored_vehicle_types_are_left_out():
    clients = [
        FakeClient(
            device(),
            device(imei="000000000000002", vehicle_type="Trailer"),
            device(imei="000000000000003", vehicle_type=None),
        )
    ]

    kept = vehicles_to_sync(clients, ignore_vehicles="trailer, tractor")

    assert [v.imei for v in kept] == [IMEI, "000000000000003"]


class BrokenClient:
    def get_org(self):
        raise GpsConnectorAuthError("the client secret has expired")

    def get_devices(self):
        raise GpsConnectorAuthError("the client secret has expired")


def test_a_failing_client_does_not_stop_the_others():
    assert [v.imei for v in fetch_vehicles([BrokenClient(), FakeClient(device())])] == [IMEI]


def test_failing_clients_are_reported():
    failed = []
    vehicles_to_sync([BrokenClient(), FakeClient(device())], failed=failed)
    assert len(failed) == 1


def test_no_tracker_swap_when_a_client_failed(session):
    run(session, device())
    car_id = session.query(Cars).one().id

    decisions = run(session, device(imei="000000000000002"), allow_swaps=False)

    assert decisions[0].action == CONFLICT
    session.expire_all()
    assert [(c.id, c.external_id) for c in session.query(Cars).all()] == [(car_id, IMEI)]


def test_vehicles_fail_when_no_client_could_be_read():
    with pytest.raises(GpsConnectorAuthError):
        fetch_vehicles([BrokenClient()])


def test_a_device_without_an_imei_is_skipped():
    kept = fetch_vehicles([FakeClient({"plate": "XY99999"}, device(imei=" "), device())])
    assert [v.imei for v in kept] == [IMEI]


def test_vehicle_two_clients_can_read_is_kept_once(caplog):
    caplog.set_level("WARNING")
    assert len(fetch_vehicles([FakeClient(device()), FakeClient(device())])) == 1
    assert f"imei {IMEI} is listed by more than one GPS-connector client" in caplog.text


def test_dry_run_shows_an_unknown_fuel_type(session):
    lines = dry_run_lines(session, vehicles(device(fuel_type="elbil")))

    assert lines[0].startswith("FUEL")
    assert "'elbil'" in lines[0]


def test_dmr_is_asked_only_when_data_is_missing(session):
    dmr = DmrLookup({"drivkraft": "el", "make": "DMR make"})
    run(session, device(), dmr=dmr)
    assert dmr.plates == ["AB12345"]

    run(session, device(), dmr=dmr)
    assert dmr.plates == ["AB12345"]
    assert session.query(Cars).one().make == "Volkswagen"


def test_dmr_fills_what_the_api_does_not_know(session):
    dmr = DmrLookup({"drivkraft": "diesel", "make": "Ford", "model": "Transit", "kml": 14.2})

    run(session, device(fuel_type=None, make=None, model=None, fuel_usage=None), dmr=dmr)

    car = session.query(Cars).one()
    assert (car.make, car.model, car.fuel, car.type, car.wltp_fossil) == (
        "Ford",
        "Transit",
        2,
        4,
        14.2,
    )


def test_location_is_set_from_an_exact_address_match_only_when_asked(session):
    location = insert(
        session, AllowedStarts, address=ADDRESS, latitude=56.16, longitude=10.20
    )

    run(session, device(), update_vehicle_location=False)
    assert session.query(Cars).one().location is None

    run(session, device(associated_location="Eksempelvej 1"), update_vehicle_location=True)
    assert session.query(Cars).one().location is None

    run(session, device(), update_vehicle_location=True)
    assert session.query(Cars).one().location == location


def test_dry_run_prints_the_plan_and_writes_nothing(session):
    car_id = other_car(session)

    lines = dry_run_lines(
        session,
        vehicles(device(), device(imei="000000000000002", plate="XY99999")),
        take_over_from={"skyhost-v2"},
    )

    assert lines[0].startswith("LINK")
    assert lines[-1] == "0 already gpsconnector, 0 tracker swaps, 1 to link, 1 new, 0 conflicts"
    session.expire_all()
    assert [(c.id, c.source) for c in session.query(Cars).all()] == [(car_id, "skyhost-v2")]


def test_dry_run_shows_values_in_a_likely_wrong_unit(session):
    lines = dry_run_lines(session, vehicles(device(fuel_type="diesel", fuel_usage=5.2)))

    assert lines[0].startswith("UNIT")
    assert "L/100 km" in lines[0]


class Geocoder:
    def __init__(self, results, failing=()):
        self.results = results
        self.failing = set(failing)
        self.addresses = []

    def __call__(self, address):
        self.addresses.append(address)
        if address in self.failing:
            raise requests.ConnectionError("reset")
        return self.results.get(address, (None, None))


def test_a_failing_geocode_does_not_stop_the_others(session):
    geocode = Geocoder({"Andenvej 2": (56.1, 10.1)}, failing={ADDRESS})

    added = sync_allowed_starts(
        session,
        vehicles(device(), device(imei="000000000000002", associated_location="Andenvej 2")),
        geocode=geocode,
        pause=lambda _: None,
    )

    assert added == 1
    assert [s.address for s in session.query(AllowedStarts).all()] == ["Andenvej 2"]


def test_allowed_starts_are_geocoded_once_per_new_address(session):
    insert(session, AllowedStarts, address="Kendtvej 2", latitude=56.0, longitude=10.0)
    geocode = Geocoder({ADDRESS: (56.1629, 10.2039)})
    found = vehicles(
        device(),
        device(imei="000000000000002"),
        device(imei="000000000000003", associated_location="Kendtvej 2"),
        device(imei="000000000000004", associated_location="Ukendt sted 9"),
        device(imei="000000000000005", associated_location=None),
    )

    added = sync_allowed_starts(session, found, geocode=geocode, pause=lambda _: None)

    assert added == 1
    assert sorted(geocode.addresses) == [ADDRESS, "Ukendt sted 9"]
    start = session.query(AllowedStarts).filter(AllowedStarts.address == ADDRESS).one()
    assert (start.latitude, start.longitude) == (56.1629, 10.2039)
    assert session.query(AllowedStarts).count() == 2
