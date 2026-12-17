from datetime import date, datetime, timezone

import pytest

from fleetmanager.extractors.morema.parsers import (
    Lease,
    local_naive_to_utc,
    normalise_plate,
    parse_lease,
    parse_trip,
    parse_trips,
    parse_utc,
    parse_vehicle,
    to_api_datetime,
)


def utc(*args):
    return datetime(*args, tzinfo=timezone.utc)


VEHICLE_NODE = {
    "id": "6f1c2a4e-0000-4000-8000-000000000001",
    "owningGroup": {
        "id": "g-1",
        "name": "Hjemmeplejen Nord ",
        "address": {
            "text": "Eksempelvej 1, 8000 Aarhus C",
            "location": {"coordinates": [10.2039, 56.1629]},
        },
    },
    "lease": {
        "kind": "LEASE",
        "startsOn": "2024-01-01",
        "endsOn": "2027-01-01",
        "distanceIncluded": 90_000_000,
    },
    "properties": {
        "displayName": "Bil 12",
        "brand": "Volkswagen",
        "model": "ID.3",
        "variant": "Pro",
        "color": "Hvid",
        "description": None,
        "registrationNumber": "ab 12 345",
        "vin": "WVWZZZ00000000001",
        "kind": "CAR",
        "fuelType": "ELECTRIC",
        "firstRegistrationDate": "2022-03-01",
        "co2": 0,
        "electricityEfficiency": 154.0,
        "fuelEfficiency": None,
        "electricRange": 425_000,
        "euronorm": "NO_NORM",
        "vehicleStatus": "REGISTERED",
    },
    "sensorRelations": {
        "pageInfo": {"hasNextPage": False},
        "nodes": [
            {
                "sensorId": "s-new",
                "startedAt": "2025-06-01T08:00:00Z",
                "endedAt": None,
                "sensor": {"identifier": "350000000000002"},
            },
            {
                "sensorId": "s-old",
                "startedAt": "2023-01-01T00:00:00Z",
                "endedAt": "2025-06-01T07:00:00Z",
                "sensor": {"identifier": "350000000000001"},
            },
        ],
    },
}


def vehicle_with(**properties):
    return parse_vehicle({"id": "x", "properties": properties})


def test_parse_vehicle_maps_registry_fields():
    vehicle = parse_vehicle(VEHICLE_NODE)

    assert vehicle.id == VEHICLE_NODE["id"]
    assert vehicle.plate == "AB12345"
    assert vehicle.make == "Volkswagen"
    assert vehicle.model == "ID.3 Pro"
    assert vehicle.fuel == 3
    assert vehicle.vehicle_type == 3
    assert vehicle.wltp_el == 154.0
    assert vehicle.wltp_fossil is None
    assert vehicle.range == 425.0
    assert vehicle.tracker_identifiers == {"350000000000001", "350000000000002"}
    assert vehicle.more_installations is False
    assert vehicle.should_be_disabled() is False
    assert vehicle.current_identifier == "350000000000002"


def test_parse_vehicle_reads_group_name_address_and_coordinates():
    group = parse_vehicle(VEHICLE_NODE).group

    assert group.name == "Hjemmeplejen Nord"
    assert group.address == "Eksempelvej 1, 8000 Aarhus C"
    assert (group.latitude, group.longitude) == (
        56.1629,
        10.2039,
    )


def test_parse_vehicle_tolerates_all_null_fields():
    # a client lacking read access gets nulls everywhere, not errors
    vehicle = parse_vehicle(
        {
            "id": "x",
            "owningGroup": None,
            "lease": None,
            "properties": None,
            "sensorRelations": None,
        }
    )

    assert vehicle.plate is None
    assert vehicle.model is None
    assert vehicle.fuel is None
    assert vehicle.vehicle_type is None
    assert vehicle.group is None
    assert vehicle.lease is None
    assert vehicle.installations == []
    assert vehicle.should_be_disabled() is False
    assert vehicle.car_fields()["km_aar"] is None


@pytest.mark.parametrize(
    "fuel_type, fuel, vehicle_type",
    [
        ("GASOLINE", 1, 4),
        ("DIESEL", 2, 4),
        ("ELECTRIC", 3, 3),
        ("HYDROGEN", None, None),
        ("PETROLEUM", None, None),
        ("F_GAS", None, None),
        ("N_GAS", None, None),
        (None, None, None),
    ],
)
def test_fuel_type_mapping(fuel_type, fuel, vehicle_type):
    vehicle = vehicle_with(fuelType=fuel_type)
    assert (vehicle.fuel, vehicle.vehicle_type) == (fuel, vehicle_type)


def test_plugin_hybrid_is_saved_as_its_combustion_fuel_like_skyhost():
    # Morema reports a plug-in hybrid's combustion fuel
    vehicle = vehicle_with(fuelType="GASOLINE", pluginHybrid=True)
    assert (vehicle.fuel, vehicle.vehicle_type) == (1, 4)


def test_units_are_converted_to_fleetoptimiser_units():
    electric = vehicle_with(
        fuelType="ELECTRIC", electricityEfficiency=180.456, electricRange=52_500
    )
    petrol = vehicle_with(fuelType="GASOLINE", fuelEfficiency=5.0, co2=118)

    assert electric.wltp_el == 180.46
    assert electric.range == 52.5  # metres -> km
    assert petrol.wltp_fossil == 20.0  # 5 l/100 km -> 20 km/l
    assert petrol.co2 == 118


@pytest.mark.parametrize(
    "fuel_type, wltp_el, wltp_fossil",
    [
        ("ELECTRIC", 133.0, None),
        ("GASOLINE", None, 20.0),
        ("DIESEL", None, 20.0),
        ("PETROLEUM", None, None),
        (None, None, None),
    ],
)
def test_efficiency_is_only_read_for_its_fuel_types_like_skyhost(
    fuel_type, wltp_el, wltp_fossil
):
    vehicle = vehicle_with(
        fuelType=fuel_type, electricityEfficiency=133.0, fuelEfficiency=5.0
    )
    assert (vehicle.wltp_el, vehicle.wltp_fossil) == (wltp_el, wltp_fossil)


@pytest.mark.parametrize("value", [None, 0, -1])
def test_missing_or_zero_efficiency_is_unknown(value):
    electric = vehicle_with(
        fuelType="ELECTRIC", electricityEfficiency=value, electricRange=value
    )
    petrol = vehicle_with(fuelType="GASOLINE", fuelEfficiency=value)
    assert (electric.wltp_el, electric.range, petrol.wltp_fossil) == (None, None, None)


def test_lease_gives_leasing_period_and_km_per_year():
    fields = parse_vehicle(VEHICLE_NODE).car_fields()

    assert fields["start_leasing"] == datetime(2024, 1, 1)
    assert fields["end_leasing"] == datetime(2027, 1, 1)
    assert fields["km_aar"] == 29_973
    assert fields["leasing_type"] == 1


def test_rental_is_read_like_a_lease():
    lease = parse_lease(
        {"kind": "RENTAL", "startsOn": "2025-01-01", "endsOn": "2025-02-01"}
    )
    assert (lease.starts_on, lease.ends_on) == (date(2025, 1, 1), date(2025, 2, 1))


@pytest.mark.parametrize(
    "lease",
    [
        Lease(date(2024, 1, 1), None, 90_000),
        Lease(date(2024, 1, 1), date(2027, 1, 1), None),
        Lease(date(2027, 1, 1), date(2024, 1, 1), 90_000),
    ],
)
def test_km_per_year_needs_a_whole_contract(lease):
    assert lease.km_per_year is None


def test_car_fields_are_keyed_for_save_vehicle():
    fields = parse_vehicle(VEHICLE_NODE).car_fields(["displayName", "color"])

    assert fields["external_id"] == VEHICLE_NODE["id"]
    assert fields["source"] == "morema"
    assert fields["plate"] == "AB12345"
    assert fields["co2_pr_km"] == 0
    assert fields["description"] == "Bil 12 Hvid"


def test_no_current_identifier_without_an_open_installation():
    node = {
        **VEHICLE_NODE,
        "sensorRelations": {"nodes": [VEHICLE_NODE["sensorRelations"]["nodes"][1]]},
    }
    assert parse_vehicle(node).current_identifier is None


def test_identifier_longer_than_the_imei_column_is_not_stored():
    relation = {
        **VEHICLE_NODE["sensorRelations"]["nodes"][0],
        "sensor": {"identifier": "x" * 21},
    }
    node = {**VEHICLE_NODE, "sensorRelations": {"nodes": [relation]}}
    assert parse_vehicle(node).current_identifier is None


@pytest.mark.parametrize(
    "status, group, disabled",
    [
        ("REGISTERED", "Teknik", False),
        ("SCRAPPED", "Teknik", True),
        ("CANCELLED", "Teknik", True),
        ("EXPORTED", "Teknik", True),
        ("DELETED", "Teknik", True),
        ("REGISTERED", "Teknik - Arkiveret", True),
    ],
)
def test_should_be_disabled(status, group, disabled):
    node = {
        "id": "x",
        "owningGroup": {"name": group},
        "properties": {"vehicleStatus": status},
    }
    assert parse_vehicle(node).should_be_disabled() is disabled


def test_description_joins_fields_and_truncates_to_column_length():
    vehicle = parse_vehicle(VEHICLE_NODE)
    assert vehicle.description(["displayName", "color", "missing"]) == "Bil 12 Hvid"

    vehicle.properties["displayName"] = "x" * 200
    assert len(vehicle.description(["displayName"])) == 128


def test_more_than_twenty_installations_is_flagged():
    node = {
        "id": "x",
        "sensorRelations": {"pageInfo": {"hasNextPage": True}, "nodes": []},
    }
    assert parse_vehicle(node).more_installations is True


@pytest.mark.parametrize(
    "raw, plate",
    [("AB 12 345", "AB12345"), ("ab12345", "AB12345"), ("", None), (None, None)],
)
def test_normalise_plate(raw, plate):
    assert normalise_plate(raw) == plate


def test_parse_utc_handles_z_and_offsets():
    assert parse_utc("2025-01-01T10:00:00Z") == utc(2025, 1, 1, 10)
    assert parse_utc("2025-01-01T11:00:00+01:00") == utc(2025, 1, 1, 10)
    assert parse_utc(None) is None


def test_local_time_conversion_respects_daylight_saving():
    assert local_naive_to_utc(datetime(2025, 1, 15, 12)) == utc(2025, 1, 15, 11)
    assert local_naive_to_utc(datetime(2025, 7, 15, 12)) == utc(2025, 7, 15, 10)
    assert to_api_datetime(datetime(2025, 7, 15, 12)) == "2025-07-15T10:00:00Z"


def trip_node(
    start="2025-07-01T06:00:00Z",
    end="2025-07-01T06:20:00Z",
    length=12_340,
    origin=(12.5683, 55.6761),
    destination=(12.60, 55.70),
):
    return {
        "id": "t-1",
        "period": {"from": start, "to": end},
        "length": length,
        "origin": None if origin is None else {"coordinates": list(origin)},
        "destination": (
            None if destination is None else {"coordinates": list(destination)}
        ),
    }


def test_trip_is_shaped_like_skyhost_v2_trips():
    trip = parse_trip(trip_node(), trip_id=0, car_id=7)

    assert trip == {
        "id": 0,
        "car_id": 7,
        "distance": pytest.approx(12.34),  # metres -> km
        "start_time": datetime(2025, 7, 1, 8, 0),
        "end_time": datetime(2025, 7, 1, 8, 20),
        "start_latitude": 55.6761,  # morema sends [lon, lat]
        "start_longitude": 12.5683,
        "end_latitude": 55.70,
        "end_longitude": 12.60,
    }


def test_trip_in_winter_uses_utc_plus_one():
    trip = parse_trip(
        trip_node(start="2025-01-15T06:00:00Z", end="2025-01-15T06:20:00Z"), 0, 7
    )
    assert trip["start_time"] == datetime(2025, 1, 15, 7, 0)


@pytest.mark.parametrize(
    "node",
    [
        trip_node(end=None),
        trip_node(origin=None),
        trip_node(destination=None),
        trip_node(length=None),
    ],
)
def test_unusable_trips_are_skipped(node):
    assert parse_trip(node, 0, 7) is None


def test_trips_without_a_position_are_a_warning_and_ongoing_trips_are_not(caplog):
    caplog.set_level("INFO")
    parse_trips([trip_node(end=None), trip_node(origin=None)], car_id=7)

    levels = {record.message: record.levelname for record in caplog.records}
    assert levels["Skipped 1 ongoing Morema trips for car 7"] == "INFO"
    assert [m for m, level in levels.items() if level == "WARNING"] == [
        "Skipped 1 Morema trips without a start position, end position or length for car 7"
    ]


def test_parse_trips_numbers_kept_trips_consecutively():
    trips = parse_trips(
        [
            trip_node(),
            trip_node(end=None),
            trip_node(start="2025-07-01T07:00:00Z", end="2025-07-01T07:10:00Z"),
        ],
        car_id=7,
    )
    assert [trip["id"] for trip in trips] == [0, 1]
