from types import SimpleNamespace

import pytest

from fleetmanager.extractors.morema.linking import (
    CONFLICT,
    EXISTING,
    LINK,
    NEW,
    format_plan,
    plan_links,
    skyhost_imeis,
    unmatched_skyhost_cars,
)
from fleetmanager.extractors.morema.parsers import parse_vehicle

IMEI_A = "350000000000001"
IMEI_B = "350000000000002"


def car(
    id,
    source="skyhost-v2",
    external_id=None,
    plate=None,
    imei=None,
    deleted=False,
    disabled=False,
):
    if external_id is None and source == "skyhost-v2":
        external_id = imei
    return SimpleNamespace(
        id=id,
        source=source,
        external_id=external_id,
        plate=plate,
        imei=imei,
        deleted=deleted,
        disabled=disabled,
    )


def vehicle(id="m-1", plate="AB12345", imeis=(IMEI_A,)):
    relations = [
        {
            "sensorId": f"s-{imei}",
            "startedAt": "2025-01-01T00:00:00Z",
            "endedAt": None,
            "sensor": {"identifier": imei},
        }
        for imei in imeis
    ]
    return parse_vehicle(
        {
            "id": id,
            "properties": {"registrationNumber": plate},
            "sensorRelations": {"nodes": relations},
        }
    )


def decide_one(v, cars):
    return plan_links([v], cars)[0]


def test_vehicle_with_a_morema_row_is_existing():
    decision = decide_one(
        vehicle(), [car(1, source="morema", external_id="m-1", plate="AB12345")]
    )
    assert (decision.action, decision.car_id) == (EXISTING, 1)


def test_links_skyhost_v2_car_by_plate():
    decision = decide_one(vehicle(), [car(1, plate="AB12345", imei=IMEI_A)])
    assert (decision.action, decision.car_id) == (LINK, 1)
    assert "plate" in decision.reason


@pytest.mark.parametrize("stored_plate", ["AB 12 345", "ab12345", " AB12345 "])
def test_plate_match_ignores_spaces_and_case(stored_plate):
    decision = decide_one(vehicle(imeis=()), [car(1, plate=stored_plate, imei=IMEI_A)])
    assert (decision.action, decision.car_id) == (LINK, 1)


def test_links_skyhost_v1_car_too():
    decision = decide_one(
        vehicle(), [car(1, source="skyhost-v1", external_id="4711", plate="AB12345")]
    )
    assert (decision.action, decision.car_id) == (LINK, 1)


def test_links_by_tracker_imei_when_the_skyhost_car_has_no_plate():
    decision = decide_one(vehicle(), [car(1, plate=None, imei=IMEI_A)])
    assert (decision.action, decision.car_id) == (LINK, 1)
    assert "imei" in decision.reason


def test_links_by_tracker_imei_when_morema_has_no_plate():
    # a client without read access to registrationNumber gets null
    decision = decide_one(vehicle(plate=None), [car(1, plate="AB12345", imei=IMEI_A)])
    assert (decision.action, decision.car_id) == (LINK, 1)


def test_skyhost_v2_imei_is_also_found_in_external_id():
    decision = decide_one(vehicle(plate=None), [car(1, external_id=IMEI_A, imei=None)])
    assert (decision.action, decision.car_id) == (LINK, 1)


def test_plate_and_tracker_pointing_at_different_cars_is_a_conflict():
    cars = [car(1, plate="AB12345", imei=IMEI_B), car(2, plate=None, imei=IMEI_A)]
    decision = decide_one(vehicle(), cars)
    assert decision.action == CONFLICT
    assert decision.car_id is None


def test_tracker_match_with_a_different_plate_is_a_conflict():
    decision = decide_one(vehicle(), [car(1, plate="XY99999", imei=IMEI_A)])
    assert decision.action == CONFLICT


def test_plate_on_two_active_skyhost_cars_is_a_conflict():
    decision = decide_one(
        vehicle(imeis=()), [car(1, plate="AB12345"), car(2, plate="AB12345")]
    )
    assert decision.action == CONFLICT


def test_active_car_is_preferred_over_an_old_disabled_one():
    cars = [
        car(1, source="skyhost-v1", external_id="4711", plate="AB12345", disabled=True),
        car(2, plate="AB12345"),
    ]
    decision = decide_one(vehicle(imeis=()), cars)
    assert (decision.action, decision.car_id) == (LINK, 2)


def test_only_disabled_match_is_still_linked_to_keep_its_history():
    decision = decide_one(vehicle(imeis=()), [car(1, plate="AB12345", disabled=True)])
    assert (decision.action, decision.car_id) == (LINK, 1)


def test_rows_of_other_sources_are_left_alone_like_skyhost_does():
    cars = [
        car(1, source="puma", external_id="9", plate="AB12345"),
        car(2, source=None, plate="AB12345"),
    ]
    decision = decide_one(vehicle(imeis=()), cars)
    assert decision.action == NEW


def test_no_match_is_new():
    assert decide_one(vehicle(), [car(1, plate="XY99999", imei=IMEI_B)]).action == NEW


def test_skyhost_car_matched_by_two_morema_vehicles_is_linked_to_neither():
    vehicles = [
        vehicle("m-1", plate="AB12345", imeis=()),
        vehicle("m-2", plate=None, imeis=(IMEI_A,)),
    ]
    decisions = plan_links(vehicles, [car(1, plate="AB12345", imei=IMEI_A)])
    assert [d.action for d in decisions] == [CONFLICT, CONFLICT]


def test_skyhost_imeis_reads_both_columns():
    assert skyhost_imeis(car(1, external_id=IMEI_A, imei=IMEI_B)) == {IMEI_A, IMEI_B}
    assert skyhost_imeis(
        car(1, source="skyhost-v1", external_id="4711", imei=IMEI_A)
    ) == {IMEI_A}


def test_unmatched_lists_active_skyhost_cars_that_no_vehicle_takes_over():
    cars = [
        car(1, plate="AB12345"),
        car(2, plate="CD11111"),
        car(3, plate="EF22222", deleted=True),
    ]
    decisions = plan_links([vehicle(imeis=())], cars)
    assert [c.id for c in unmatched_skyhost_cars(decisions, cars)] == [2]


def test_format_plan_shows_the_values_a_link_overwrites():
    linked = car(1, plate="AB12345")
    vars(linked).update(
        type=3, fuel=3, wltp_el=160.0, wltp_fossil=None, range=300.0, km_aar=None
    )
    morema = parse_vehicle(
        {
            "id": "m-1",
            "properties": {
                "registrationNumber": "AB12345",
                "fuelType": "ELECTRIC",
                "electricityEfficiency": 154.0,
                "electricRange": 425_000,
            },
        }
    )

    lines = format_plan(plan_links([morema], [linked]), [morema], [linked])

    assert lines[1].split("overwrites ")[1] == (
        "wltp_el 160.0 -> 154.0, range 300.0 -> 425.0"
    )


def test_format_plan_reports_every_outcome():
    cars = [
        car(1, plate="AB12345"),
        car(2, plate="CD11111"),
        car(5, source="morema", external_id="m-3"),
    ]
    vehicles = [
        vehicle("m-1", imeis=()),
        vehicle("m-2", plate="ZZ00000", imeis=()),
        vehicle("m-3", imeis=()),
    ]

    lines = format_plan(plan_links(vehicles, cars), vehicles, cars)

    assert lines[0].startswith("LINK") and "car 1" in lines[0]
    assert lines[1].startswith("NEW") and "ZZ00000" in lines[1]
    assert lines[2].startswith("UNMATCHED") and "car 2" in lines[2]
    assert lines[-1] == (
        "1 already morema, 1 to link, 1 new, 0 conflicts, 1 active skyhost cars without a Morema vehicle"
    )
