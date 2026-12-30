from types import SimpleNamespace

import pytest

from fleetmanager.extractors.gpsconnector.linking import (
    CONFLICT,
    EXISTING,
    LINK,
    NEW,
    SWAP,
    format_plan,
    plan_links,
)
from fleetmanager.extractors.gpsconnector.parsers import parse_device, parse_org

IMEI_A = "000000000000001"
IMEI_B = "000000000000002"


def car(
    id,
    source="skyhost-v2",
    external_id=None,
    plate=None,
    imei=None,
    deleted=False,
    disabled=False,
    **values,
):
    return SimpleNamespace(
        id=id,
        source=source,
        external_id=external_id,
        plate=plate,
        imei=imei,
        deleted=deleted,
        disabled=disabled,
        **values,
    )


def vehicle(imei=IMEI_A, plate="AB12345", **values):
    return parse_device({"imei": imei, "plate": plate, **values}, {})


def decide_one(v, cars, take_over_from=frozenset({"skyhost-v2"})):
    return plan_links([v], cars, take_over_from)[0]


@pytest.mark.parametrize(
    "vehicle_plate, car_plate", [("AB12345", "ab 12 345"), ("AB12345", None), (None, "AB12345")]
)
def test_vehicle_with_a_gpsconnector_car_is_existing(vehicle_plate, car_plate):
    decision = decide_one(
        vehicle(plate=vehicle_plate),
        [car(1, source="gpsconnector", external_id=IMEI_A, plate=car_plate)],
    )
    assert (decision.action, decision.car_id) == (EXISTING, 1)


def test_tracker_reporting_another_plate_than_its_car_is_a_conflict():
    # the tracker may have moved to another car; the car's roundtrips must not follow it
    decision = decide_one(
        vehicle(plate="CD67890"), [car(1, source="gpsconnector", external_id=IMEI_A, plate="AB12345")]
    )
    assert decision.action == CONFLICT
    assert "car 1 has plate AB12345" in decision.reason


@pytest.mark.parametrize("source", ["skyhost-v2", "morema", "fleetcomplete"])
def test_takes_over_a_car_of_a_listed_source_by_plate(source):
    decision = decide_one(vehicle(), [car(1, source=source, plate="ab 12 345")], {source})
    assert (decision.action, decision.car_id) == (LINK, 1)
    assert "plate" in decision.reason


def test_nothing_is_taken_over_by_default():
    decision = plan_links([vehicle()], [car(1, plate="AB12345")])[0]
    assert decision.action == CONFLICT


@pytest.mark.parametrize(
    "match", [dict(plate="AB12345"), dict(imei=IMEI_A), dict(external_id=IMEI_A)]
)
def test_active_car_of_a_source_not_listed_is_a_conflict(match):
    decision = decide_one(vehicle(), [car(1, source="morema", **match)])
    assert decision.action == CONFLICT
    assert "morema" in decision.reason
    assert "TAKE_OVER_SOURCES" in decision.reason


@pytest.mark.parametrize("source", [None, ""])
def test_a_manual_car_is_taken_over_by_default(source):
    decision = plan_links([vehicle()], [car(1, source=source, plate="AB12345")])[0]
    assert (decision.action, decision.car_id) == (LINK, 1)


@pytest.mark.parametrize("state", [dict(deleted=True), dict(disabled=True)])
def test_an_inactive_manual_car_is_still_linked(state):
    # a deleted car is not pulled again, so the device stays behind it
    decision = plan_links([vehicle()], [car(1, source=None, plate="AB12345", **state)])[0]
    assert (decision.action, decision.car_id) == (LINK, 1)


def test_an_active_manual_car_is_preferred_over_an_inactive_one():
    decision = plan_links(
        [vehicle()],
        [car(1, source=None, plate="AB12345", deleted=True), car(2, source=None, plate="AB12345")],
    )[0]
    assert (decision.action, decision.car_id) == (LINK, 2)


@pytest.mark.parametrize("state", [dict(deleted=True), dict(disabled=True)])
def test_inactive_car_of_a_source_not_listed_is_ignored(state):
    decision = decide_one(vehicle(), [car(1, source="morema", plate="AB12345", **state)])
    assert decision.action == NEW


def test_takes_over_by_imei_when_no_plate_matches():
    decision = decide_one(vehicle(plate=None), [car(1, imei=IMEI_A, plate="AB12345")])
    assert (decision.action, decision.car_id) == (LINK, 1)
    assert "imei" in decision.reason


def test_imei_as_external_id_matches():
    decision = decide_one(vehicle(), [car(1, external_id=IMEI_A)])
    assert (decision.action, decision.car_id) == (LINK, 1)


def test_plate_decides_before_imei():
    decision = decide_one(
        vehicle(), [car(1, plate="AB12345"), car(2, imei=IMEI_B)]
    )
    assert (decision.action, decision.car_id) == (LINK, 1)


def test_a_new_tracker_replaces_one_that_moved_to_another_plate_in_the_same_run():
    # tracker B moved from car 1 (AB12345) to XY99999, and car 1 got tracker A
    decisions = plan_links(
        [vehicle(IMEI_A), vehicle(IMEI_B, plate="XY99999")],
        [car(1, source="gpsconnector", external_id=IMEI_B, plate="AB12345")],
    )
    assert [(d.action, d.car_id) for d in decisions] == [(SWAP, 1), (CONFLICT, None)]


def test_moved_tracker_replacement_waits_when_swaps_are_off():
    decisions = plan_links(
        [vehicle(IMEI_A), vehicle(IMEI_B, plate="XY99999")],
        [car(1, source="gpsconnector", external_id=IMEI_B, plate="AB12345")],
        allow_swaps=False,
    )
    assert [d.action for d in decisions] == [CONFLICT, CONFLICT]


def test_active_car_is_preferred_over_disabled_or_deleted():
    decision = decide_one(
        vehicle(),
        [
            car(1, plate="AB12345", deleted=True),
            car(2, plate="AB12345"),
            car(3, plate="AB12345", disabled=True),
        ],
    )
    assert (decision.action, decision.car_id) == (LINK, 2)


def test_only_inactive_match_is_still_taken_over():
    decision = decide_one(vehicle(), [car(1, plate="AB12345", disabled=True)])
    assert (decision.action, decision.car_id) == (LINK, 1)


def test_several_active_cars_with_the_plate_is_a_conflict():
    decision = decide_one(
        vehicle(),
        [car(1, plate="AB12345"), car(2, plate="AB12345", source="morema")],
        {"skyhost-v2", "morema"},
    )
    assert decision.action == CONFLICT
    assert "1, 2" in decision.reason


def test_plate_and_imei_pointing_at_different_cars_is_a_conflict():
    decision = decide_one(vehicle(), [car(1, plate="AB12345"), car(2, imei=IMEI_A)])
    assert decision.action == CONFLICT


def test_several_cars_with_the_imei_is_a_conflict():
    decision = decide_one(
        vehicle(plate=None), [car(1, imei=IMEI_A), car(2, external_id=IMEI_A)]
    )
    assert decision.action == CONFLICT


def test_imei_match_with_a_different_plate_is_a_conflict():
    decision = decide_one(vehicle(), [car(1, imei=IMEI_A, plate="XY99999")])
    assert decision.action == CONFLICT


def test_car_claimed_by_two_vehicles_is_a_conflict_for_both():
    decisions = plan_links(
        [vehicle(IMEI_A, plate="AB12345"), vehicle(IMEI_B, plate=None)],
        [car(1, plate="AB12345", imei=IMEI_B)],
    )
    assert [d.action for d in decisions] == [CONFLICT, CONFLICT]


def test_no_match_is_new():
    assert decide_one(vehicle(), [car(1, plate="XY99999", imei=IMEI_B)]).action == NEW


def test_format_plan_lists_links_conflicts_new_and_a_summary():
    vehicles = [
        vehicle(IMEI_A, plate="AB12345", fuel_type="el", fuel_usage=150),
        vehicle(IMEI_B, plate="CD67890"),
        vehicle("000000000000003", plate="EF13579"),
    ]
    cars = [
        car(1, plate="AB12345", type=3, fuel=3, wltp_el=160.0, wltp_fossil=None,
            range=None, department=None, forvaltning=None),
        car(2, plate="CD67890"),
        car(3, plate="CD67890", source="morema"),
    ]

    lines = format_plan(
        plan_links(vehicles, cars, {"skyhost-v2", "morema"}), vehicles, cars
    )

    assert lines[0].startswith("LINK")
    assert "car 1 (skyhost-v2) by plate AB12345" in lines[0]
    assert "wltp_el 160.0 -> 150.0" in lines[1]
    assert lines[2].startswith("CONFLICT")
    assert lines[3].startswith("NEW")
    assert lines[-1] == "0 already gpsconnector, 0 tracker swaps, 1 to link, 1 new, 1 conflicts"


def test_format_plan_does_not_list_a_department_as_overwritten():
    cars = [
        car(1, plate="AB12345", type=3, fuel=3, wltp_el=160.0, wltp_fossil=None,
            range=None, department="Typed by a user", forvaltning=None),
    ]
    departments = parse_org(
        {"forvaltninger": [{"name": "Sundhed og Omsorg",
                            "afdelinger": [{"id": "a1", "name": "Hjemmeplejen Nord"}]}]}
    )
    vehicles = [
        parse_device(
            {"imei": IMEI_A, "plate": "AB12345", "fuel_type": "el", "fuel_usage": 150,
             "afdeling_id": "a1"},
            departments,
        )
    ]

    lines = format_plan(plan_links(vehicles, cars, {"skyhost-v2"}), vehicles, cars)

    assert "wltp_el 160.0 -> 150.0" in lines[1]
    assert "department" not in lines[1]
    assert "forvaltning" not in lines[1]


def own(id, imei=IMEI_A, plate="AB12345", **values):
    return car(id, source="gpsconnector", external_id=imei, imei=imei, plate=plate, **values)


def test_new_imei_on_an_own_car_whose_imei_is_gone_is_a_tracker_swap():
    decision = decide_one(vehicle(IMEI_B), [own(1)])
    assert (decision.action, decision.car_id) == (SWAP, 1)
    assert IMEI_A in decision.reason


def test_no_tracker_swap_while_the_old_imei_is_still_listed():
    decisions = plan_links([vehicle(IMEI_A), vehicle(IMEI_B)], [own(1)])
    assert [d.action for d in decisions] == [EXISTING, NEW]


def test_no_tracker_swap_without_a_plate():
    assert decide_one(vehicle(IMEI_B, plate=None), [own(1)]).action == NEW


@pytest.mark.parametrize("state", [{"deleted": True}, {"disabled": True}])
def test_an_inactive_own_car_is_still_swapped(state):
    decision = decide_one(vehicle(IMEI_B), [own(1, **state)])
    assert (decision.action, decision.car_id) == (SWAP, 1)


def test_an_active_own_car_is_swapped_before_an_inactive_one():
    decision = decide_one(
        vehicle("000000000000003"), [own(1, deleted=True), own(2, imei=IMEI_B)]
    )
    assert (decision.action, decision.car_id) == (SWAP, 2)


def test_format_plan_marks_a_deleted_or_disabled_car():
    vehicles = [vehicle(IMEI_A), vehicle(IMEI_B, plate="CD67890")]
    cars = [
        car(1, plate="AB12345", deleted=True, type=None, fuel=None, wltp_el=None,
            wltp_fossil=None, range=None, end_leasing=None),
        own(2, imei="000000000000009", plate="CD67890", disabled=True),
    ]

    lines = format_plan(plan_links(vehicles, cars, {"skyhost-v2"}), vehicles, cars)

    assert "-> car 1 (skyhost-v2, deleted) by plate AB12345" in lines[0]
    assert "-> car 2 (was imei 000000000000009, disabled)" in lines[1]


def test_format_plan_lists_plate_and_lease_end_as_overwritten():
    vehicles = [vehicle(leasing_end_date=1_800_000_000)]
    cars = [
        car(1, plate="AB 12 345", type=None, fuel=None, wltp_el=None,
            wltp_fossil=None, range=None, end_leasing=None),
    ]

    lines = format_plan(plan_links(vehicles, cars, {"skyhost-v2"}), vehicles, cars)

    assert "plate AB 12 345 -> AB12345" in lines[1]
    assert "end_leasing None -> " in lines[1]


def test_plate_on_several_own_cars_whose_imei_is_gone_is_a_conflict():
    decision = decide_one(
        vehicle("000000000000003"), [own(1), own(2, imei=IMEI_B)]
    )
    assert decision.action == CONFLICT
    assert "1, 2" in decision.reason


def test_tracker_swap_comes_before_taking_over_another_source():
    decision = decide_one(vehicle(IMEI_B), [own(1), car(2, plate="AB12345")])
    assert (decision.action, decision.car_id) == (SWAP, 1)


def test_one_car_swapped_by_two_new_imeis_is_a_conflict_for_both():
    decisions = plan_links(
        [vehicle(IMEI_B), vehicle("000000000000003")], [own(1)]
    )
    assert [d.action for d in decisions] == [CONFLICT, CONFLICT]


def test_tracker_swap_waits_when_swaps_are_off():
    decision = plan_links([vehicle(IMEI_B)], [own(1)], allow_swaps=False)[0]
    assert decision.action == CONFLICT
    assert "could not be read" in decision.reason


def test_format_plan_shows_a_plate_change_on_an_existing_car_as_a_conflict():
    vehicles = [vehicle(IMEI_A, plate="CD67890")]
    cars = [own(1, plate="AB12345")]

    lines = format_plan(plan_links(vehicles, cars), vehicles, cars)

    assert lines[0].startswith("CONFLICT  CD67890")
    assert "car 1 has plate AB12345" in lines[0]
    assert lines[-1].endswith("1 conflicts")


def test_format_plan_is_quiet_about_an_existing_car_with_the_same_plate():
    vehicles = [vehicle(IMEI_A, plate="AB12345")]
    cars = [own(1, plate="ab 12 345")]

    assert len(format_plan(plan_links(vehicles, cars), vehicles, cars)) == 1


def test_format_plan_lists_a_tracker_swap():
    vehicles = [vehicle(IMEI_B)]
    cars = [own(1)]

    lines = format_plan(plan_links(vehicles, cars), vehicles, cars)

    assert lines[0].startswith("SWAP")
    assert f"imei {IMEI_B} -> car 1 (was imei {IMEI_A})" in lines[0]
    assert lines[-1] == "0 already gpsconnector, 1 tracker swaps, 0 to link, 0 new, 0 conflicts"
