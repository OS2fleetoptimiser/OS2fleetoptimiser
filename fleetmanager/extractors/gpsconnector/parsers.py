"""
The GPS-connector omits every /devices field that has no value, so every field but the imei is optional.
"""

import math
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Iterable, NamedTuple

from fleetmanager.extractors.morema.parsers import normalise_plate, utc_to_local_naive
from fleetmanager.model.roundtripaggregator import calc_distance

SOURCE = "gpsconnector"
ARCHIVED_DEPARTMENT_MARKER = "arkiveret"
MAX_SPEED_KMH = 200  # a faster jump between two positions is a bad fix, as in logs_to_trips
IMEI_MAX_LENGTH = 20  # Cars.imei is String(20)
# unix seconds from 2000 to 2100; anything else, such as milliseconds, is not a usable time
EARLIEST_TIMESTAMP = 946_684_800
LATEST_TIMESTAMP = 4_102_444_800

# fuel_type is free text. A plug-in hybrid counts as its combustion fuel.
FUEL_TYPE_TO_FUEL = {
    "benzin": 1,
    "petrol": 1,
    "gasoline": 1,
    "diesel": 2,
    "el": 3,
    "electric": 3,
    "hybrid": 4,
    "plugin hybrid benzin": 5,
    "plug-in hybrid benzin": 5,
    "plugin hybrid diesel": 6,
    "plug-in hybrid diesel": 6,
    "hvo": 11,
}
ELECTRIC_FUELS = frozenset({3})
FOSSIL_FUELS = frozenset({1, 2, 4, 5, 6, 11})
ELBIL = 3
FOSSILBIL = 4
# below these a value is more likely in another unit (L/100 km, kWh/100 km, battery kWh)
TEXT_MAX_LENGTH = 128  # plate, make, model, department, forvaltning and address columns
MIN_LIKELY_KM_PER_L = 8
MIN_LIKELY_WH_PER_KM = 50
MIN_LIKELY_RANGE_KM = 100


@dataclass(frozen=True)
class Department:
    name: str | None
    forvaltning: str | None


class Position(NamedTuple):
    timestamp: int  # device_timestamp, unix seconds UTC
    latitude: float | None  # None when the device had no GPS fix
    longitude: float | None
    ignition: bool


@dataclass
class GpsConnectorVehicle:
    imei: str
    plate: str | None = None
    make: str | None = None
    model: str | None = None
    fuel_type: str | None = None
    vehicle_type_text: str | None = None
    fuel_usage: float | None = None
    capacity: float | None = None
    leasing_end_date: int | None = None
    associated_location: str | None = None
    department: str | None = None
    forvaltning: str | None = None

    @property
    def fuel(self) -> int | None:
        if not self.fuel_type:
            return None
        return FUEL_TYPE_TO_FUEL.get(" ".join(self.fuel_type.lower().split()))

    @property
    def vehicle_type(self) -> int | None:
        if self.fuel in ELECTRIC_FUELS:
            return ELBIL
        if self.fuel in FOSSIL_FUELS:
            return FOSSILBIL
        return None

    @property
    def wltp_el(self) -> float | None:
        # Wh/km for electric vehicles
        if self.fuel in ELECTRIC_FUELS and self.fuel_usage is not None:
            return round(self.fuel_usage, 2)
        return None

    @property
    def wltp_fossil(self) -> float | None:
        # km/L for everything that burns fuel
        if self.fuel in FOSSIL_FUELS and self.fuel_usage is not None:
            return round(self.fuel_usage, 2)
        return None

    @property
    def range(self) -> float | None:
        # km on a full charge, only defined for electric vehicles
        return self.capacity if self.fuel in ELECTRIC_FUELS else None

    @property
    def end_leasing(self) -> datetime | None:
        if self.leasing_end_date is None:
            return None
        return utc_to_local_naive(
            datetime.fromtimestamp(self.leasing_end_date, tz=timezone.utc)
        )

    def unit_doubts(self) -> list[str]:
        """Values that look like they were sent in another unit than the one we store."""
        doubts = []
        if self.wltp_fossil is not None and self.wltp_fossil < MIN_LIKELY_KM_PER_L:
            doubts.append(f"fuel_usage {self.wltp_fossil} km/L looks like L/100 km")
        if self.wltp_el is not None and self.wltp_el < MIN_LIKELY_WH_PER_KM:
            doubts.append(f"fuel_usage {self.wltp_el} Wh/km looks like kWh/100 km")
        if self.range is not None and self.range < MIN_LIKELY_RANGE_KM:
            doubts.append(f"capacity {self.range} km looks like battery kWh")
        return doubts

    def fuel_doubts(self) -> list[str]:
        """A fuel_type we cannot map leaves the car without fuel, and its fuel_usage unused."""
        if self.fuel_type and self.fuel is None:
            return [f"fuel_type '{self.fuel_type}' is unknown, so fuel_usage is not used"]
        return []

    def should_be_disabled(self) -> bool:
        return bool(
            self.department
            and ARCHIVED_DEPARTMENT_MARKER in self.department.lower()
        )

    def car_fields(self) -> dict:
        return {
            "external_id": self.imei,
            "source": SOURCE,
            "imei": self.imei,
            "plate": self.plate,
            "make": self.make,
            "model": self.model,
            "type": self.vehicle_type,
            "fuel": self.fuel,
            "wltp_el": self.wltp_el,
            "wltp_fossil": self.wltp_fossil,
            "range": self.range,
            "end_leasing": self.end_leasing,
            "department": self.department,
            "forvaltning": self.forvaltning,
        }


def _text(value) -> str | None:
    # cut to the column length, as an over-long value would stop the whole save
    if value is None:
        return None
    return str(value).strip()[:TEXT_MAX_LENGTH].strip() or None


def _positive(value) -> float | None:
    number = _number(value)
    return number if number is not None and number > 0 else None


def _id(value) -> str | None:
    # an id that is not text cannot match, and must not crash a dict lookup
    return _text(value) if isinstance(value, (str, int)) and not isinstance(value, bool) else None


def _number(value) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _timestamp(value) -> int | None:
    number = _number(value)
    if number is None or not EARLIEST_TIMESTAMP <= number < LATEST_TIMESTAMP:
        return None
    return int(number)


IGNITION_TEXT = {"0": False, "1": True, "false": False, "true": True}


def _ignition(value) -> bool | None:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return IGNITION_TEXT.get(value.strip().lower())
    number = _number(value)
    return bool(number) if number in (0, 1) else None


def _objects(value) -> list[dict]:
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


def parse_org(org_json: dict | None) -> dict[str, Department]:
    departments = {}
    for forvaltning in _objects((org_json or {}).get("forvaltninger")):
        forvaltning_name = _text(forvaltning.get("name"))
        for afdeling in _objects(forvaltning.get("afdelinger")):
            if afdeling_id := _id(afdeling.get("id")):
                departments[afdeling_id] = Department(
                    _text(afdeling.get("name")), forvaltning_name
                )
    return departments


def device_imei(device: dict) -> str | None:
    imei = _text(device.get("imei"))
    return imei if imei and len(imei) <= IMEI_MAX_LENGTH else None


def parse_device(
    device: dict, departments: dict[str, Department]
) -> GpsConnectorVehicle | None:
    """None for a device without a usable imei, the key of the car."""
    imei = device_imei(device)
    if imei is None:
        return None
    department = departments.get(_id(device.get("afdeling_id"))) or Department(None, None)
    leasing_end = device.get("leasing_end_date")
    return GpsConnectorVehicle(
        imei=imei,
        plate=normalise_plate(_text(device.get("plate"))),
        make=_text(device.get("make")),
        model=_text(device.get("model")),
        fuel_type=_text(device.get("fuel_type")),
        vehicle_type_text=_text(device.get("vehicle_type")),
        fuel_usage=_positive(device.get("fuel_usage")),
        capacity=_positive(device.get("capacity")),
        leasing_end_date=_timestamp(leasing_end),
        associated_location=_text(device.get("associated_location")),
        department=department.name,
        forvaltning=department.forvaltning,
    )


def parse_position(row: dict) -> Position | None:
    """
    None for a row without a usable time or ignition. A row without a GPS fix keeps its time
    and ignition, so an ignition-off in an underground garage still ends the trip.
    """
    timestamp = _timestamp(row.get("device_timestamp"))
    ignition = _ignition(row.get("ignition"))
    if timestamp is None or ignition is None:
        return None
    latitude = _number(row.get("latitude"))
    longitude = _number(row.get("longitude"))
    if latitude is None or longitude is None or (latitude == 0 and longitude == 0):
        latitude = longitude = None
    return Position(timestamp, latitude, longitude, ignition)


def _local(timestamp: int) -> datetime:
    return utc_to_local_naive(datetime.fromtimestamp(timestamp, tz=timezone.utc))


def _distance(a: Position, b: Position) -> float:
    return calc_distance((a.latitude, a.longitude), (b.latitude, b.longitude))


def _too_fast(a: Position, b: Position) -> bool:
    seconds = b.timestamp - a.timestamp
    return seconds > 0 and _distance(a, b) / (seconds / 3600) > MAX_SPEED_KMH


def _good_fixes(positions: list[Position]) -> list[bool]:
    """
    A position is a bad fix when the jump to it from the last good position and the jump on to
    the next position are both too fast. One stray position is dropped, also when it is the
    first of a trip, and a car that really moved is followed from its next position on. Known
    limit: two stray positions in a row close to each other both pass, as each makes the other
    look plausible.
    """
    fixed = [position for position in positions if position.latitude is not None]
    good_timestamps = set()
    anchor = None
    for i, position in enumerate(fixed):
        following = fixed[i + 1] if i + 1 < len(fixed) else None
        if (
            anchor is None
            or not _too_fast(anchor, position)
            or (following is not None and not _too_fast(position, following))
        ):
            good_timestamps.add(position.timestamp)
            anchor = position
    # positions are unique by timestamp; one without a fix is never good
    return [position.timestamp in good_timestamps for position in positions]


def positions_to_trips(
    positions: Iterable[Position], car_id: int, emit_from: int | None = None
) -> list[dict]:
    """
    Splits one car's positions into trips by ignition. A trip runs from the first ignition-on
    position after an ignition-off position to the next ignition-off position. Positions before
    the first ignition-off are dropped (the start of that drive is unknown), and a drive with no
    ignition-off after it is left out (it is read again on the next run). A bad fix or a position
    without a fix still counts for ignition and time, but the trip keeps the last good position.
    Positions before emit_from only tell whether the car was parked: trips that start before it
    are left out.
    """
    ordered = []
    for position in sorted(positions, key=lambda p: p.timestamp):
        if ordered and position.timestamp == ordered[-1].timestamp:
            # same imei and device time is the same position, unless one of the two rows is an
            # ignition change sent in the same second as a regular position: keep the change
            before = ordered[-2] if len(ordered) > 1 else None
            if (
                before is not None
                and ordered[-1].ignition == before.ignition
                and position.ignition != before.ignition
            ):
                ordered[-1] = position
            continue
        ordered.append(position)

    trips = []
    seen_stop = False
    start_timestamp = None
    start = last = anchor = None  # trip start, last good trip position, last good position
    distance = 0.0
    for position, good in zip(ordered, _good_fixes(ordered)):
        if start_timestamp is None:
            if not position.ignition:
                seen_stop = True
            elif seen_stop:
                start_timestamp = position.timestamp
                start = last = position if good else anchor
                distance = 0.0
            if good:
                anchor = position
            continue

        if good:
            if last is None:  # the trip started without a known position
                start = position
            else:
                distance += _distance(last, position)
            last = anchor = position
        if position.ignition:
            continue

        if last is None or (emit_from is not None and start_timestamp < emit_from):
            start_timestamp = start = last = None
            continue
        trips.append(
            {
                "id": len(trips),
                "car_id": car_id,
                "distance": distance,
                "start_time": _local(start_timestamp),
                "end_time": _local(position.timestamp),
                "start_latitude": start.latitude,
                "start_longitude": start.longitude,
                "end_latitude": last.latitude,
                "end_longitude": last.longitude,
            }
        )
        start_timestamp = start = last = None
    return trips
