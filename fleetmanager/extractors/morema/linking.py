from collections import Counter
from dataclasses import dataclass

from fleetmanager.extractors.morema.parsers import (
    SOURCE,
    MoremaVehicle,
    normalise_plate,
)

SKYHOST_SOURCES = ("skyhost-v1", "skyhost-v2")

EXISTING = "existing"
LINK = "link"
NEW = "new"
CONFLICT = "conflict"

OVERWRITTEN_FIELDS = ("type", "fuel", "wltp_el", "wltp_fossil", "range", "km_aar")


@dataclass(frozen=True)
class LinkDecision:
    vehicle_id: str
    action: str
    car_id: int | None = None
    reason: str = ""


def is_active(car) -> bool:
    return not car.deleted and not car.disabled


def skyhost_imeis(car) -> set[str]:
    imeis = {car.imei}
    if car.source == "skyhost-v2":
        imeis.add(car.external_id)
    return {str(imei).strip() for imei in imeis if imei and str(imei).strip()}


def _prefer_active(cars: list) -> list:
    if len(cars) > 1:
        active = [car for car in cars if is_active(car)]
        if active:
            return active
    return cars


def _ids(cars) -> str:
    return ", ".join(str(car.id) for car in cars)


def decide(vehicle: MoremaVehicle, cars: list) -> LinkDecision:
    own = [
        car
        for car in cars
        if car.source == SOURCE and str(car.external_id) == vehicle.id
    ]
    if own:
        return LinkDecision(vehicle.id, EXISTING, own[0].id)

    # Morema's own Skyhost migration matched trackers to vehicles by plate, so the plate
    # decides first and the tracker IMEI second
    skyhost = [car for car in cars if car.source in SKYHOST_SOURCES]
    by_plate = _prefer_active(
        [
            car
            for car in skyhost
            if vehicle.plate and normalise_plate(car.plate) == vehicle.plate
        ]
    )
    by_imei = _prefer_active(
        [car for car in skyhost if skyhost_imeis(car) & vehicle.tracker_identifiers]
    )

    if len(by_plate) > 1:
        return LinkDecision(
            vehicle.id,
            CONFLICT,
            reason=f"plate {vehicle.plate} is on several skyhost cars ({_ids(by_plate)})",
        )
    if len(by_plate) == 1:
        car = by_plate[0]
        others = [other for other in by_imei if other.id != car.id]
        if others:
            return LinkDecision(
                vehicle.id,
                CONFLICT,
                reason=f"plate {vehicle.plate} matches car {car.id}, but its tracker matches car {_ids(others)}",
            )
        return LinkDecision(vehicle.id, LINK, car.id, reason=f"plate {vehicle.plate}")

    if len(by_imei) > 1:
        return LinkDecision(
            vehicle.id,
            CONFLICT,
            reason=f"its tracker matches several skyhost cars ({_ids(by_imei)})",
        )
    if len(by_imei) == 1:
        car = by_imei[0]
        car_plate = normalise_plate(car.plate)
        if vehicle.plate and car_plate:
            return LinkDecision(
                vehicle.id,
                CONFLICT,
                reason=f"its tracker matches car {car.id}, but that car's plate {car_plate} is not {vehicle.plate}",
            )
        return LinkDecision(vehicle.id, LINK, car.id, reason="tracker imei")

    return LinkDecision(vehicle.id, NEW)


def plan_links(vehicles: list[MoremaVehicle], cars: list) -> list[LinkDecision]:
    decisions = [decide(vehicle, cars) for vehicle in vehicles]
    claims = {}
    for decision in decisions:
        if decision.action == LINK:
            claims.setdefault(decision.car_id, []).append(decision.vehicle_id)
    contested = {
        car_id for car_id, vehicle_ids in claims.items() if len(vehicle_ids) > 1
    }
    return [
        (
            LinkDecision(
                decision.vehicle_id,
                CONFLICT,
                reason=f"car {decision.car_id} is matched by several Morema vehicles ({', '.join(claims[decision.car_id])})",
            )
            if decision.action == LINK and decision.car_id in contested
            else decision
        )
        for decision in decisions
    ]


def unmatched_skyhost_cars(decisions: list[LinkDecision], cars: list) -> list:
    linked = {decision.car_id for decision in decisions if decision.action == LINK}
    return [
        car
        for car in cars
        if car.source in SKYHOST_SOURCES and is_active(car) and car.id not in linked
    ]


def imeis_moved_to_morema(cars) -> set[str]:
    return {str(car.imei).strip() for car in cars if car.source == SOURCE and car.imei}


def overwritten_values(vehicle: MoremaVehicle, car) -> list[str]:
    fields = vehicle.car_fields()
    return [
        f"{name} {getattr(car, name)} -> {fields[name]}"
        for name in OVERWRITTEN_FIELDS
        if fields[name] is not None and fields[name] != getattr(car, name)
    ]


def summarise(decisions: list[LinkDecision], unmatched: list) -> str:
    counts = Counter(decision.action for decision in decisions)
    return (
        f"{counts[EXISTING]} already morema, {counts[LINK]} to link, {counts[NEW]} new, "
        f"{counts[CONFLICT]} conflicts, {len(unmatched)} active skyhost cars without a Morema vehicle"
    )


def format_plan(
    decisions: list[LinkDecision], vehicles: list[MoremaVehicle], cars: list
) -> list[str]:
    vehicles_by_id = {vehicle.id: vehicle for vehicle in vehicles}
    cars_by_id = {car.id: car for car in cars}
    lines = []
    for decision in decisions:
        vehicle = vehicles_by_id[decision.vehicle_id]
        plate = vehicle.plate or "-"
        if decision.action == LINK:
            car = cars_by_id[decision.car_id]
            lines.append(
                f"LINK      {plate:<10} morema {decision.vehicle_id} -> car {car.id} ({car.source}) by {decision.reason}"
            )
            if is_active(car) and (changes := overwritten_values(vehicle, car)):
                lines.append(f"          {'':<10} overwrites {', '.join(changes)}")
        elif decision.action == CONFLICT:
            lines.append(
                f"CONFLICT  {plate:<10} morema {decision.vehicle_id}: {decision.reason}"
            )
        elif decision.action == NEW:
            lines.append(f"NEW       {plate:<10} morema {decision.vehicle_id}")
    unmatched = unmatched_skyhost_cars(decisions, cars)
    for car in unmatched:
        lines.append(
            f"UNMATCHED {car.plate or '-':<10} car {car.id} ({car.source}) has no Morema vehicle"
        )
    lines.append(summarise(decisions, unmatched))
    return lines
