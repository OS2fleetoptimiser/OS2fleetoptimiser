"""
A GPS-connector vehicle without a gpsconnector car takes over a car of another source, so the
car keeps its roundtrips and the values users entered. A new imei on the plate of a gpsconnector
car whose own imei is no longer listed, or now reports another plate, is a replaced tracker, and
moves that car. An imei that now reports another plate than its car is a conflict: the tracker
may have moved to another car, and the car's roundtrips must not move with it. A deleted or
disabled car is matched too: FleetOptimiser never pulls a deleted car again, and a disabled car
keeps its history and can be enabled again.
"""

from collections import Counter
from dataclasses import dataclass

from fleetmanager.extractors.gpsconnector.parsers import SOURCE, GpsConnectorVehicle
from fleetmanager.extractors.morema.linking import is_active
from fleetmanager.extractors.morema.parsers import normalise_plate

EXISTING = "existing"
SWAP = "swap"
LINK = "link"
NEW = "new"
CONFLICT = "conflict"

# department and forvaltning only fill an empty value, so they are never overwritten
OVERWRITTEN_FIELDS = (
    "plate",
    "type",
    "fuel",
    "wltp_el",
    "wltp_fossil",
    "range",
    "end_leasing",
)


@dataclass(frozen=True)
class LinkDecision:
    imei: str
    action: str
    car_id: int | None = None
    reason: str = ""


def car_imeis(car) -> set[str]:
    return {
        str(value).strip()
        for value in (car.imei, car.external_id)
        if value and str(value).strip()
    }


def _prefer_active(cars: list) -> list:
    if len(cars) > 1:
        active = [car for car in cars if is_active(car)]
        if active:
            return active
    return cars


def _ids(cars) -> str:
    return ", ".join(str(car.id) for car in cars)


def decide(
    vehicle: GpsConnectorVehicle,
    cars: list,
    take_over_from: frozenset[str] = frozenset(),
    listed_imeis: frozenset[str] | None = None,
    allow_swaps: bool = True,
) -> LinkDecision:
    """
    listed_imeis are the imeis the GPS-connector lists now that still sit on their car; by
    default only this one. Without allow_swaps (a client could not be read, so an imei may only
    look gone) a swap waits.
    """
    own = [
        car
        for car in cars
        if car.source == SOURCE and str(car.external_id) == vehicle.imei
    ]
    if own:
        car = own[0]
        if old_plate := changed_plate(vehicle, car):
            return LinkDecision(
                vehicle.imei,
                CONFLICT,
                reason=f"car {car.id} has plate {old_plate}, but its tracker now reports {vehicle.plate}; "
                "check whether the tracker moved to another car or the plate was corrected",
            )
        return LinkDecision(vehicle.imei, EXISTING, car.id)

    listed = listed_imeis if listed_imeis is not None else frozenset({vehicle.imei})
    replaced = _prefer_active(
        [
            car
            for car in cars
            if car.source == SOURCE
            and vehicle.plate
            and normalise_plate(car.plate) == vehicle.plate
            and str(car.external_id) not in listed
        ]
    )
    if len(replaced) > 1:
        return LinkDecision(
            vehicle.imei,
            CONFLICT,
            reason=f"plate {vehicle.plate} is on several gpsconnector cars whose imei is gone ({_ids(replaced)})",
        )
    if replaced and not allow_swaps:
        return LinkDecision(
            vehicle.imei,
            CONFLICT,
            reason=f"it may replace the tracker of car {replaced[0].id}, but a GPS-connector client "
            "could not be read, so tracker swaps wait for a run where every client answers",
        )
    if replaced:
        car = replaced[0]
        return LinkDecision(
            vehicle.imei,
            SWAP,
            car.id,
            reason=f"plate {vehicle.plate}, imei {car.external_id} no longer reports it",
        )

    others = [car for car in cars if car.source != SOURCE]
    matches = [
        car
        for car in others
        if (vehicle.plate and normalise_plate(car.plate) == vehicle.plate)
        or vehicle.imei in car_imeis(car)
    ]
    # another extractor may still keep these cars, and would create them again. A manual car
    # (no source) is kept by no extractor, so it is always taken over.
    blocked = [
        car
        for car in matches
        if car.source and car.source not in take_over_from and is_active(car)
    ]
    if blocked:
        return LinkDecision(
            vehicle.imei,
            CONFLICT,
            reason=f"it matches car {_ids(blocked)} of source {', '.join(sorted({str(car.source) for car in blocked}))}, "
            "which is not in TAKE_OVER_SOURCES",
        )
    others = [car for car in others if car.source in take_over_from or not car.source]
    by_plate = _prefer_active(
        [
            car
            for car in others
            if vehicle.plate and normalise_plate(car.plate) == vehicle.plate
        ]
    )
    by_imei = _prefer_active([car for car in others if vehicle.imei in car_imeis(car)])

    if len(by_plate) > 1:
        return LinkDecision(
            vehicle.imei,
            CONFLICT,
            reason=f"plate {vehicle.plate} is on several cars ({_ids(by_plate)})",
        )
    if len(by_plate) == 1:
        car = by_plate[0]
        rest = [other for other in by_imei if other.id != car.id]
        if rest:
            return LinkDecision(
                vehicle.imei,
                CONFLICT,
                reason=f"plate {vehicle.plate} matches car {car.id}, but its imei matches car {_ids(rest)}",
            )
        return LinkDecision(vehicle.imei, LINK, car.id, reason=f"plate {vehicle.plate}")

    if len(by_imei) > 1:
        return LinkDecision(
            vehicle.imei,
            CONFLICT,
            reason=f"its imei matches several cars ({_ids(by_imei)})",
        )
    if len(by_imei) == 1:
        car = by_imei[0]
        car_plate = normalise_plate(car.plate)
        if vehicle.plate and car_plate:
            return LinkDecision(
                vehicle.imei,
                CONFLICT,
                reason=f"its imei matches car {car.id}, but that car's plate {car_plate} is not {vehicle.plate}",
            )
        return LinkDecision(vehicle.imei, LINK, car.id, reason="imei")

    return LinkDecision(vehicle.imei, NEW)


def plan_links(
    vehicles: list[GpsConnectorVehicle],
    cars: list,
    take_over_from: frozenset[str] = frozenset(),
    allow_swaps: bool = True,
) -> list[LinkDecision]:
    own_cars = {}
    for car in cars:
        if car.source == SOURCE:
            own_cars.setdefault(str(car.external_id), car)
    # a tracker that now reports another plate has left its car, which another imei may replace
    listed = frozenset(
        vehicle.imei
        for vehicle in vehicles
        if vehicle.imei not in own_cars or not changed_plate(vehicle, own_cars[vehicle.imei])
    )
    decisions = [
        decide(vehicle, cars, take_over_from, listed, allow_swaps) for vehicle in vehicles
    ]
    claims = {}
    for decision in decisions:
        if decision.action in (LINK, SWAP):
            claims.setdefault(decision.car_id, []).append(decision.imei)
    contested = {car_id for car_id, imeis in claims.items() if len(imeis) > 1}
    return [
        (
            LinkDecision(
                decision.imei,
                CONFLICT,
                reason=f"car {decision.car_id} is matched by several GPS-connector vehicles ({', '.join(claims[decision.car_id])})",
            )
            if decision.action in (LINK, SWAP) and decision.car_id in contested
            else decision
        )
        for decision in decisions
    ]


def overwritten_values(vehicle: GpsConnectorVehicle, car) -> list[str]:
    fields = vehicle.car_fields()
    return [
        f"{name} {getattr(car, name, None)} -> {fields[name]}"
        for name in OVERWRITTEN_FIELDS
        if fields[name] is not None and fields[name] != getattr(car, name, None)
    ]


def changed_plate(vehicle: GpsConnectorVehicle, car) -> str | None:
    """The car's plate when the vehicle brings a different one, e.g. a tracker moved to another car."""
    car_plate = normalise_plate(car.plate)
    if vehicle.plate and car_plate and car_plate != vehicle.plate:
        return car_plate
    return None


def _state(car) -> str:
    if car.deleted:
        return ", deleted"
    if car.disabled:
        return ", disabled"
    return ""


def summarise(decisions: list[LinkDecision]) -> str:
    counts = Counter(decision.action for decision in decisions)
    return (
        f"{counts[EXISTING]} already gpsconnector, {counts[SWAP]} tracker swaps, {counts[LINK]} to link, "
        f"{counts[NEW]} new, {counts[CONFLICT]} conflicts"
    )


def format_plan(
    decisions: list[LinkDecision], vehicles: list[GpsConnectorVehicle], cars: list
) -> list[str]:
    vehicles_by_imei = {vehicle.imei: vehicle for vehicle in vehicles}
    cars_by_id = {car.id: car for car in cars}
    lines = []
    for decision in decisions:
        vehicle = vehicles_by_imei[decision.imei]
        plate = vehicle.plate or "-"
        if decision.action == LINK:
            car = cars_by_id[decision.car_id]
            lines.append(
                f"LINK      {plate:<10} imei {decision.imei} -> car {car.id} ({car.source}{_state(car)}) by {decision.reason}"
            )
            if is_active(car) and (changes := overwritten_values(vehicle, car)):
                lines.append(f"          {'':<10} overwrites {', '.join(changes)}")
        elif decision.action == SWAP:
            car = cars_by_id[decision.car_id]
            lines.append(
                f"SWAP      {plate:<10} imei {decision.imei} -> car {car.id} (was imei {car.external_id}{_state(car)}) by {decision.reason}"
            )
        elif decision.action == CONFLICT:
            lines.append(
                f"CONFLICT  {plate:<10} imei {decision.imei}: {decision.reason}"
            )
        elif decision.action == NEW:
            lines.append(f"NEW       {plate:<10} imei {decision.imei}")
    lines.append(summarise(decisions))
    return lines
