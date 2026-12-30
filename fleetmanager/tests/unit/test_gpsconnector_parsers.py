from datetime import datetime

import pytest

from fleetmanager.extractors.gpsconnector.parsers import (
    SOURCE,
    Department,
    Position,
    parse_device,
    parse_org,
    parse_position,
)

IMEI = "000000000000001"
AFDELING_ID = "0000000000000a01"

ORG = {
    "forvaltninger": [
        {
            "id": "00000000000000f1",
            "name": "Teknik og Miljø",
            "afdelinger": [
                {"id": AFDELING_ID, "name": "Vej og Park "},
                {"id": "0000000000000a02", "name": "Gammel afdeling - ARKIVERET"},
            ],
        },
        {"id": "00000000000000f2", "name": "Sundhed", "afdelinger": None},
    ]
}

DEVICE = {
    "imei": IMEI,
    "device_type": "teltonika",
    "latitude": 56.15,
    "longitude": 10.2,
    "device_timestamp": 1_780_000_000,
    "ignition": 0,
    "moving": 0,
    "plate": "ab 12 345",
    "vehicle_id": "BIL-01",
    "make": "Volkswagen",
    "model": "ID.3",
    "cost": 250_000,
    "associated_location": "Eksempelvej 1, 8000 Aarhus C",
    "fuel_type": "El",
    "vehicle_type": "personbil",
    "fuel_usage": 154.456,
    "capacity": 425,
    "leasing_end_date": 1_830_297_600,  # 2028-01-01T00:00:00Z
    "afdeling_id": AFDELING_ID,
}


def device(**values):
    return parse_device({**DEVICE, **values}, parse_org(ORG))


def test_long_text_is_cut_to_the_column_length():
    vehicle = device(make="M" * 200, model="X" * 129, associated_location="A" * 300)
    assert (len(vehicle.make), len(vehicle.model), len(vehicle.associated_location)) == (
        128,
        128,
        128,
    )


def test_a_long_department_name_is_cut_to_the_column_length():
    org = {"forvaltninger": [{"name": "F" * 200, "afdelinger": [{"id": "a1", "name": "D" * 200}]}]}
    assert parse_org(org)["a1"] == Department("D" * 128, "F" * 128)


def test_an_unknown_fuel_type_is_reported():
    assert device(fuel_type="elbil", fuel_usage=150).fuel_doubts() == [
        "fuel_type 'elbil' is unknown, so fuel_usage is not used"
    ]


@pytest.mark.parametrize("fuel_type", ["diesel", None])
def test_a_known_or_missing_fuel_type_is_not_reported(fuel_type):
    assert device(fuel_type=fuel_type).fuel_doubts() == []


def test_org_maps_afdeling_ids_to_department_and_forvaltning():
    assert parse_org(ORG) == {
        AFDELING_ID: Department("Vej og Park", "Teknik og Miljø"),
        "0000000000000a02": Department("Gammel afdeling - ARKIVERET", "Teknik og Miljø"),
    }


def test_empty_org_is_an_empty_map():
    assert parse_org({"forvaltninger": []}) == {}
    assert parse_org({}) == {}


def test_device_becomes_car_fields():
    assert device().car_fields() == {
        "external_id": IMEI,
        "source": SOURCE,
        "imei": IMEI,
        "plate": "AB12345",
        "make": "Volkswagen",
        "model": "ID.3",
        "type": 3,
        "fuel": 3,
        "wltp_el": 154.46,
        "wltp_fossil": None,
        "range": 425.0,
        "end_leasing": datetime(2028, 1, 1, 1, 0),
        "department": "Vej og Park",
        "forvaltning": "Teknik og Miljø",
    }


def test_cost_is_not_read():
    assert "omkostning_aar" not in device().car_fields()


def test_only_the_imei_is_required():
    fields = parse_device({"imei": IMEI}, {}).car_fields()
    assert fields["external_id"] == IMEI
    assert all(
        fields[key] is None
        for key in fields
        if key not in ("external_id", "source", "imei")
    )


@pytest.mark.parametrize(
    "values", [{"imei": None}, {"imei": "  "}, {"imei": "1" * 21}, {}]
)
def test_a_device_without_a_usable_imei_is_left_out(values):
    assert parse_device({"plate": "AB12345", **values}, {}) is None


def test_a_numeric_plate_is_read_as_text():
    assert device(plate=1234567).plate == "1234567"


def test_org_entries_that_are_not_objects_are_skipped():
    org = {
        "forvaltninger": [
            "Teknik",
            {"name": "Sundhed", "afdelinger": ["Nord", {"id": "a1", "name": "Syd"}]},
        ]
    }
    assert parse_org(org) == {"a1": Department("Syd", "Sundhed")}
    assert parse_org({"forvaltninger": {"name": "Teknik"}}) == {}


def test_a_leasing_end_in_milliseconds_is_left_out():
    assert device(leasing_end_date=1_767_225_600_000).end_leasing is None


@pytest.mark.parametrize("afdeling_id", [["a1"], {"id": "a1"}])
def test_an_afdeling_id_that_is_not_text_leaves_department_empty(afdeling_id):
    fields = device(afdeling_id=afdeling_id).car_fields()
    assert (fields["department"], fields["forvaltning"]) == (None, None)


def test_org_skips_an_afdeling_id_that_is_not_text():
    org = {
        "forvaltninger": [
            {"name": "Sundhed", "afdelinger": [{"id": ["a1"], "name": "Syd"}, {"id": "a2", "name": "Nord"}]}
        ]
    }
    assert parse_org(org) == {"a2": Department("Nord", "Sundhed")}


def test_unknown_afdeling_leaves_department_empty():
    fields = device(afdeling_id="ffffffffffffffff").car_fields()
    assert (fields["department"], fields["forvaltning"]) == (None, None)


@pytest.mark.parametrize(
    "fuel_type, fuel, vehicle_type",
    [
        ("diesel", 2, 4),
        (" Diesel ", 2, 4),
        ("benzin", 1, 4),
        ("Petrol", 1, 4),
        ("gasoline", 1, 4),
        ("el", 3, 3),
        ("Electric", 3, 3),
        ("hybrid", 4, 4),
        ("HVO", 11, 4),
        ("plugin hybrid benzin", 5, 4),
        ("Plug-in hybrid benzin", 5, 4),
        ("plugin hybrid diesel", 6, 4),
        ("plug-in  hybrid diesel", 6, 4),
        ("brint", None, None),
        ("", None, None),
        (None, None, None),
    ],
)
def test_fuel_type_maps_to_fuel_and_vehicle_type(fuel_type, fuel, vehicle_type):
    vehicle = device(fuel_type=fuel_type)
    assert (vehicle.fuel, vehicle.vehicle_type) == (fuel, vehicle_type)


def test_vehicle_type_text_does_not_decide_the_type():
    assert device(fuel_type="diesel", vehicle_type="elbil").vehicle_type == 4


@pytest.mark.parametrize(
    "fuel_type, wltp_el, wltp_fossil",
    [
        ("el", 20.5, None),
        ("diesel", None, 20.5),
        ("hybrid", None, 20.5),
        ("plugin hybrid benzin", None, 20.5),
        ("hvo", None, 20.5),
        ("brint", None, None),
    ],
)
def test_fuel_usage_unit_follows_the_fuel(fuel_type, wltp_el, wltp_fossil):
    vehicle = device(fuel_type=fuel_type, fuel_usage=20.5)
    assert (vehicle.wltp_el, vehicle.wltp_fossil) == (wltp_el, wltp_fossil)


@pytest.mark.parametrize("usage", [0, -3, None, float("inf"), True, "abc"])
def test_fuel_usage_must_be_positive(usage):
    vehicle = device(fuel_usage=usage)
    assert (vehicle.wltp_el, vehicle.wltp_fossil) == (None, None)


@pytest.mark.parametrize(
    "capacity, expected",
    [(425, 425.0), (0, None), (None, None), (float("inf"), None), (True, None)],
)
def test_capacity_is_the_range(capacity, expected):
    assert device(capacity=capacity).range == expected


@pytest.mark.parametrize(
    "fuel_type, expected",
    [("el", 425.0), ("diesel", None), ("plugin hybrid benzin", None), (None, None)],
)
def test_capacity_is_only_a_range_for_electric_vehicles(fuel_type, expected):
    assert device(fuel_type=fuel_type, capacity=425).range == expected


@pytest.mark.parametrize(
    "values, doubt",
    [
        (dict(fuel_type="diesel", fuel_usage=5.2), "L/100 km"),
        (dict(fuel_type="el", fuel_usage=16.5, capacity=425), "kWh/100 km"),
        (dict(fuel_type="el", fuel_usage=154, capacity=77), "battery kWh"),
    ],
)
def test_a_value_in_a_likely_wrong_unit_is_doubted(values, doubt):
    [message] = device(**values).unit_doubts()
    assert doubt in message


@pytest.mark.parametrize(
    "values",
    [
        dict(fuel_type="diesel", fuel_usage=20.5),
        dict(fuel_type="el", fuel_usage=154, capacity=425),
        dict(fuel_type=None, fuel_usage=5, capacity=50),
    ],
)
def test_plausible_values_are_not_doubted(values):
    assert device(**values).unit_doubts() == []


def test_leasing_end_is_local_time():
    # 2028-07-01T00:00:00Z is 02:00 in Copenhagen summer time
    assert device(leasing_end_date=1_846_022_400).end_leasing == datetime(2028, 7, 1, 2)


@pytest.mark.parametrize(
    "afdeling_id, disabled",
    [(AFDELING_ID, False), ("0000000000000a02", True), (None, False)],
)
def test_archived_department_disables_the_vehicle(afdeling_id, disabled):
    assert device(afdeling_id=afdeling_id).should_be_disabled() is disabled


def test_associated_location_is_kept_as_written():
    assert device().associated_location == "Eksempelvej 1, 8000 Aarhus C"
    assert device(associated_location="  ").associated_location is None


def row(**values):
    return {
        "imei": IMEI,
        "time_index": "2026-05-06T09:00:03Z",
        "device_timestamp": 1_780_000_000,
        "latitude": 56.15,
        "longitude": 10.2,
        "speed": 42.5,
        "ignition": 1,
        "moving": 1,
        "plate": None,
        **values,
    }


def test_position_keeps_utc_time_coordinates_and_ignition():
    assert parse_position(row()) == Position(1_780_000_000, 56.15, 10.2, True)
    assert parse_position(row(ignition=0)).ignition is False


@pytest.mark.parametrize(
    "values",
    [
        {"device_timestamp": None},
        {"ignition": None},
        {"device_timestamp": "2026-05-06T09:00:00Z"},
        {"device_timestamp": 1_780_000_000_000},
        {"ignition": "maybe"},
        {"ignition": 2},
    ],
)
def test_unusable_positions_are_dropped(values):
    assert parse_position(row(**values)) is None


@pytest.mark.parametrize(
    "values",
    [{"latitude": None}, {"longitude": None}, {"latitude": 0, "longitude": 0},
     {"latitude": "north"}],
)
def test_a_position_without_a_fix_keeps_its_time_and_ignition(values):
    assert parse_position(row(ignition=0, **values)) == Position(
        1_780_000_000, None, None, False
    )


@pytest.mark.parametrize(
    "ignition, expected",
    [(0, False), (1, True), ("0", False), ("1", True), ("false", False), ("true", True),
     (False, False), (True, True)],
)
def test_ignition_is_read_strictly(ignition, expected):
    assert parse_position(row(ignition=ignition)).ignition is expected


def test_a_leasing_end_that_is_not_a_timestamp_is_left_out():
    assert device(leasing_end_date="2027-01-01").end_leasing is None


def test_missing_fields_are_dropped():
    assert parse_position({"imei": IMEI}) is None
