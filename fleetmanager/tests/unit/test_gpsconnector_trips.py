import random
from datetime import datetime

import pytest

from fleetmanager.extractors.gpsconnector.parsers import Position, positions_to_trips
from fleetmanager.model.roundtripaggregator import calc_distance

T0 = 1_772_521_200  # 2026-03-03T07:00:00Z, 08:00 in Copenhagen
HOME = (56.15, 10.20)
CITIZEN = (56.16, 10.20)
CAR_ID = 7


def at(seconds, point, ignition):
    return Position(T0 + seconds, point[0], point[1], ignition)


def drive(start, origin=HOME, destination=CITIZEN, steps=10, step_seconds=30):
    """Ignition on at origin, moving in a straight line, off at destination."""
    rows = []
    for i in range(steps):
        fraction = i / steps
        point = (
            origin[0] + (destination[0] - origin[0]) * fraction,
            origin[1] + (destination[1] - origin[1]) * fraction,
        )
        rows.append(at(start + i * step_seconds, point, True))
    rows.append(at(start + steps * step_seconds, destination, False))
    return rows


def parked(start, point=HOME):
    return [at(start, point, False)]


def path_km(rows):
    return sum(
        calc_distance((a.latitude, a.longitude), (b.latitude, b.longitude))
        for a, b in zip(rows, rows[1:])
    )


def test_a_drive_between_two_stops_is_one_trip():
    rows = parked(-60) + drive(0)

    (trip,) = positions_to_trips(rows, CAR_ID)

    assert trip == {
        "id": 0,
        "car_id": CAR_ID,
        "distance": pytest.approx(path_km(rows[1:])),
        "start_time": datetime(2026, 3, 3, 8, 0, 0),
        "end_time": datetime(2026, 3, 3, 8, 5, 0),
        "start_latitude": HOME[0],
        "start_longitude": HOME[1],
        "end_latitude": CITIZEN[0],
        "end_longitude": CITIZEN[1],
    }


def test_late_rows_are_sorted_by_device_time():
    rows = parked(-60) + drive(0) + drive(600, CITIZEN, HOME)
    shuffled = rows[:]
    random.Random(1).shuffle(shuffled)

    assert positions_to_trips(shuffled, CAR_ID) == positions_to_trips(rows, CAR_ID)
    assert len(positions_to_trips(rows, CAR_ID)) == 2


def test_duplicate_positions_count_once():
    rows = parked(-60) + drive(0)

    assert positions_to_trips(rows + rows, CAR_ID) == positions_to_trips(rows, CAR_ID)


def test_a_second_row_with_the_same_device_time_is_ignored():
    rows = parked(-60) + drive(0)
    resent = at(rows[3].timestamp - T0, (56.0, 10.0), True)

    assert positions_to_trips(rows + [resent], CAR_ID) == positions_to_trips(rows, CAR_ID)


def test_an_ignition_change_in_the_same_second_as_a_position_is_kept():
    rows = parked(-60) + drive(0)
    stop = at(rows[3].timestamp - T0, (rows[3].latitude, rows[3].longitude), False)

    trips = positions_to_trips(rows + [stop], CAR_ID)

    assert [t["end_time"] for t in trips] == [
        datetime(2026, 3, 3, 8, 1, 0),
        datetime(2026, 3, 3, 8, 5, 0),
    ]


def test_rows_before_the_first_stop_are_dropped():
    mid_drive = [at(-300, (56.10, 10.10), True), at(-240, (56.12, 10.15), True)]
    rows = mid_drive + parked(-60) + drive(0)

    (trip,) = positions_to_trips(rows, CAR_ID)

    assert trip["start_time"] == datetime(2026, 3, 3, 8, 0, 0)


def test_data_starting_mid_drive_gives_no_trip_until_the_next_stop():
    rows = drive(0)

    assert positions_to_trips(rows, CAR_ID) == []


def test_a_trip_still_running_at_the_end_is_left_for_the_next_run():
    rows = parked(-60) + drive(0) + drive(600, CITIZEN, HOME)[:-1]

    trips = positions_to_trips(rows, CAR_ID)

    assert len(trips) == 1
    assert trips[0]["end_time"] == datetime(2026, 3, 3, 8, 5, 0)


def test_one_stop_row_between_two_drives_gives_two_trips():
    rows = parked(-60) + drive(0) + drive(301, CITIZEN, HOME)

    trips = positions_to_trips(rows, CAR_ID)

    assert [(t["start_time"], t["end_time"]) for t in trips] == [
        (datetime(2026, 3, 3, 8, 0, 0), datetime(2026, 3, 3, 8, 5, 0)),
        (datetime(2026, 3, 3, 8, 5, 1), datetime(2026, 3, 3, 8, 10, 1)),
    ]
    assert [t["id"] for t in trips] == [0, 1]


def test_a_bad_fix_is_skipped_in_the_distance():
    rows = parked(-60) + drive(0)
    with_jump = rows[:4] + [at(65, (55.40, 12.50), True)] + rows[4:]

    (trip,) = positions_to_trips(with_jump, CAR_ID)

    assert trip["distance"] == pytest.approx(path_km(rows[1:]))


def test_a_bad_first_fix_does_not_spoil_the_trip():
    rows = parked(-60) + drive(0)
    rows[1] = at(0, (55.40, 12.50), True)  # the first ignition-on fix is far off

    (trip,) = positions_to_trips(rows, CAR_ID)

    assert trip["start_time"] == datetime(2026, 3, 3, 8, 0, 0)
    assert (trip["start_latitude"], trip["start_longitude"]) == HOME
    assert (trip["end_latitude"], trip["end_longitude"]) == CITIZEN
    assert trip["distance"] == pytest.approx(path_km([rows[0]] + rows[2:]))


def no_fix(position):
    return Position(position.timestamp, None, None, position.ignition)


def test_a_stop_without_a_fix_still_ends_the_trip():
    there = drive(0)
    there[-1] = no_fix(there[-1])  # parked in an underground garage
    back = drive(900, CITIZEN, HOME)

    trips = positions_to_trips(parked(-60) + there + back, CAR_ID)

    assert [t["start_time"] for t in trips] == [
        datetime(2026, 3, 3, 8, 0, 0),
        datetime(2026, 3, 3, 8, 15, 0),
    ]
    good = there[-2]
    assert (trips[0]["end_latitude"], trips[0]["end_longitude"]) == (good.latitude, good.longitude)
    assert trips[0]["end_time"] == datetime(2026, 3, 3, 8, 5, 0)


def test_a_start_without_a_fix_starts_where_the_car_was_parked():
    rows = parked(-60) + drive(0)
    rows[1] = no_fix(rows[1])

    (trip,) = positions_to_trips(rows, CAR_ID)

    assert (trip["start_latitude"], trip["start_longitude"]) == HOME
    assert trip["start_time"] == datetime(2026, 3, 3, 8, 0, 0)


def test_a_trip_with_no_fix_at_all_is_left_out():
    rows = [no_fix(p) for p in parked(-60) + drive(0)]
    assert positions_to_trips(rows, CAR_ID) == []


def test_trips_starting_before_emit_from_are_left_out():
    rows = parked(-60) + drive(0) + drive(900, CITIZEN, HOME)

    trips = positions_to_trips(rows, CAR_ID, emit_from=T0 + 600)

    assert [t["start_time"] for t in trips] == [datetime(2026, 3, 3, 8, 15, 0)]


def test_a_bad_fix_at_the_stop_keeps_the_last_good_position():
    rows = parked(-60) + drive(0)
    rows[-1] = at(300, (55.40, 12.50), False)

    (trip,) = positions_to_trips(rows, CAR_ID)

    good = rows[-2]
    assert (trip["end_latitude"], trip["end_longitude"]) == (good.latitude, good.longitude)
    assert trip["end_time"] == datetime(2026, 3, 3, 8, 5, 0)
    assert trip["distance"] == pytest.approx(path_km(rows[1:-1]))


def test_distance_is_close_to_the_great_circle_distance():
    # 0.1 degree of latitude is about 11.12 km
    rows = parked(-60, (56.0, 10.0)) + drive(
        0, (56.0, 10.0), (56.1, 10.0), steps=20, step_seconds=30
    )

    (trip,) = positions_to_trips(rows, CAR_ID)

    assert trip["distance"] == pytest.approx(11.12, abs=0.01)


def test_times_are_local_across_the_switch_to_summer_time():
    # 2026-03-29T00:59:00Z is 01:59 CET, 01:01:00Z is 03:01 CEST
    switch = 1_774_745_940
    rows = [
        Position(switch - 60, *HOME, False),
        Position(switch, *HOME, True),
        Position(switch + 120, *CITIZEN, False),
    ]

    (trip,) = positions_to_trips(rows, CAR_ID)

    assert (trip["start_time"], trip["end_time"]) == (
        datetime(2026, 3, 29, 1, 59),
        datetime(2026, 3, 29, 3, 1),
    )


def test_no_positions_no_trips():
    assert positions_to_trips([], CAR_ID) == []
