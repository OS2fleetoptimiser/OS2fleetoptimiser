"""
Morema returns null for every field the api client may not read, so every field is optional.
"""

from dataclasses import dataclass, field
from datetime import date, datetime, time, timezone
from zoneinfo import ZoneInfo

from fleetmanager.logging import logging

logger = logging.getLogger(__name__)

SOURCE = "morema"
LOCAL_TZ = ZoneInfo("Europe/Copenhagen")
DESCRIPTION_MAX_LENGTH = 128
IMEI_MAX_LENGTH = 20

# Morema's other fuel types (PETROLEUM, HYDROGEN, F_GAS, N_GAS) have no FleetOptimiser fuel.
# Morema has no plug-in hybrid fuel type; a plug-in hybrid reports its combustion fuel.
FUEL_TYPE_TO_FUEL = {"GASOLINE": 1, "DIESEL": 2, "ELECTRIC": 3}
FUEL_TYPE_TO_VEHICLE_TYPE = {"GASOLINE": 4, "DIESEL": 4, "ELECTRIC": 3}
# Morema also gives electric vehicles a petrol-equivalent fuelEfficiency, so like skyhost
# each efficiency is only read for the fuel types it belongs to
ELECTRIC_FUEL_TYPES = frozenset({"ELECTRIC"})
FOSSIL_FUEL_TYPES = frozenset({"GASOLINE", "DIESEL"})
OPERATIONAL_LEASING = 1

DISABLING_STATUSES = frozenset({"SCRAPPED", "CANCELLED", "EXPORTED", "DELETED"})
ARCHIVED_GROUP_MARKER = "arkiveret"


@dataclass(frozen=True)
class Installation:
    identifier: str | None
    started_at: datetime
    ended_at: datetime | None


@dataclass(frozen=True)
class Group:
    name: str | None
    address: str | None
    latitude: float | None
    longitude: float | None


@dataclass(frozen=True)
class Lease:
    starts_on: date | None
    ends_on: date | None
    distance_included_km: float | None

    @property
    def km_per_year(self) -> int | None:
        if not (self.starts_on and self.ends_on and self.distance_included_km):
            return None
        years = (self.ends_on - self.starts_on).days / 365
        if years <= 0:
            return None
        return round(self.distance_included_km / years)


@dataclass
class MoremaVehicle:
    id: str
    plate: str | None
    make: str | None
    model: str | None
    kind: str | None
    fuel_type: str | None
    vehicle_status: str | None
    co2: float | None
    wltp_el: float | None
    wltp_fossil: float | None
    range: float | None
    group: Group | None
    lease: Lease | None
    properties: dict = field(default_factory=dict)
    installations: list[Installation] = field(default_factory=list)
    more_installations: bool = False

    @property
    def group_name(self) -> str | None:
        return self.group.name if self.group else None

    @property
    def fuel(self) -> int | None:
        return FUEL_TYPE_TO_FUEL.get(self.fuel_type)

    @property
    def vehicle_type(self) -> int | None:
        return FUEL_TYPE_TO_VEHICLE_TYPE.get(self.fuel_type)

    @property
    def tracker_identifiers(self) -> set[str]:
        return {i.identifier for i in self.installations if i.identifier}

    @property
    def current_identifier(self) -> str | None:
        current = [i for i in self.installations if i.ended_at is None and i.identifier]
        if not current:
            return None
        identifier = max(current, key=lambda i: i.started_at).identifier
        return identifier if len(identifier) <= IMEI_MAX_LENGTH else None

    def should_be_disabled(self) -> bool:
        if self.vehicle_status in DISABLING_STATUSES:
            return True
        return bool(
            self.group_name and ARCHIVED_GROUP_MARKER in self.group_name.lower()
        )

    def description(self, description_fields: list[str]) -> str:
        text = " ".join(
            str(value)
            for name in description_fields
            if (value := self.properties.get(name))
        )
        return text[:DESCRIPTION_MAX_LENGTH]

    def car_fields(self, description_fields: list[str] | None = None) -> dict:
        lease = self.lease
        return {
            "external_id": self.id,
            "source": SOURCE,
            "plate": self.plate,
            "make": self.make,
            "model": self.model,
            "type": self.vehicle_type,
            "fuel": self.fuel,
            "wltp_el": self.wltp_el,
            "wltp_fossil": self.wltp_fossil,
            "range": self.range,
            "co2_pr_km": self.co2,
            "description": self.description(description_fields or []),
            "km_aar": lease.km_per_year if lease else None,
            "start_leasing": _start_of_day(lease.starts_on) if lease else None,
            "end_leasing": _start_of_day(lease.ends_on) if lease else None,
            "leasing_type": OPERATIONAL_LEASING if lease and lease.ends_on else None,
        }


def normalise_plate(registration_number: str | None) -> str | None:
    if not registration_number:
        return None
    plate = "".join(registration_number.split()).upper()
    return plate or None


def parse_utc(value: str | None) -> datetime | None:
    # Morema documents a timestamp without an offset as UTC
    if not value:
        return None
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def utc_to_local_naive(value: datetime) -> datetime:
    return value.astimezone(LOCAL_TZ).replace(tzinfo=None)


def local_naive_to_utc(value: datetime) -> datetime:
    if value.tzinfo is not None:
        return value.astimezone(timezone.utc)
    return value.replace(tzinfo=LOCAL_TZ).astimezone(timezone.utc)


def to_api_datetime(value: datetime) -> str:
    return local_naive_to_utc(value).isoformat().replace("+00:00", "Z")


def _start_of_day(value: date | None) -> datetime | None:
    return None if value is None else datetime.combine(value, time())


def _parse_date(value: str | None) -> date | None:
    return date.fromisoformat(value) if value else None


def _positive(value) -> float | None:
    if value is None:
        return None
    value = float(value)
    return value if value > 0 else None


def _lat_lon(geojson: dict | None) -> tuple[float, float] | None:
    # Morema sends GeoJSON coordinates, [longitude, latitude]
    coordinates = (geojson or {}).get("coordinates") or []
    if len(coordinates) < 2 or coordinates[0] is None or coordinates[1] is None:
        return None
    return float(coordinates[1]), float(coordinates[0])


def parse_installations(vehicle_node: dict) -> list[Installation]:
    installations = []
    relations = (vehicle_node.get("sensorRelations") or {}).get("nodes") or []
    for relation in relations:
        started_at = parse_utc(relation.get("startedAt"))
        if started_at is None:
            continue
        installations.append(
            Installation(
                identifier=(relation.get("sensor") or {}).get("identifier"),
                started_at=started_at,
                ended_at=parse_utc(relation.get("endedAt")),
            )
        )
    return installations


def parse_group(node: dict | None) -> Group | None:
    if not node:
        return None
    address = node.get("address") or {}
    position = _lat_lon(address.get("location"))
    return Group(
        name=(node.get("name") or "").strip() or None,
        address=(address.get("text") or "").strip() or None,
        latitude=position[0] if position else None,
        longitude=position[1] if position else None,
    )


def parse_lease(node: dict | None) -> Lease | None:
    if not node:
        return None
    distance = node.get("distanceIncluded")
    return Lease(
        starts_on=_parse_date(node.get("startsOn")),
        ends_on=_parse_date(node.get("endsOn")),
        distance_included_km=None if distance is None else float(distance) / 1000,
    )


def parse_vehicle(node: dict) -> MoremaVehicle:
    properties = node.get("properties") or {}
    model = " ".join(
        filter(None, [properties.get("model"), properties.get("variant")])
    ).strip()
    fuel_type = properties.get("fuelType")
    wh_per_km = (
        _positive(properties.get("electricityEfficiency"))
        if fuel_type in ELECTRIC_FUEL_TYPES
        else None
    )
    litres_per_100_km = (
        _positive(properties.get("fuelEfficiency"))
        if fuel_type in FOSSIL_FUEL_TYPES
        else None
    )
    range_m = _positive(properties.get("electricRange"))
    return MoremaVehicle(
        id=node["id"],
        plate=normalise_plate(properties.get("registrationNumber")),
        make=properties.get("brand"),
        model=model or None,
        kind=properties.get("kind"),
        fuel_type=fuel_type,
        vehicle_status=properties.get("vehicleStatus"),
        co2=properties.get("co2"),
        wltp_el=None if wh_per_km is None else round(wh_per_km, 2),
        wltp_fossil=(
            None if litres_per_100_km is None else round(100 / litres_per_100_km, 2)
        ),
        range=None if range_m is None else round(range_m / 1000, 2),
        group=parse_group(node.get("owningGroup")),
        lease=parse_lease(node.get("lease")),
        properties=properties,
        installations=parse_installations(node),
        more_installations=bool(
            ((node.get("sensorRelations") or {}).get("pageInfo") or {}).get(
                "hasNextPage"
            )
        ),
    )


def parse_trip(node: dict, trip_id: int, car_id: int) -> dict | None:
    period = node.get("period") or {}
    start = parse_utc(period.get("from"))
    end = parse_utc(period.get("to"))
    origin = _lat_lon(node.get("origin"))
    destination = _lat_lon(node.get("destination"))
    length_m = node.get("length")
    if (
        start is None
        or end is None
        or origin is None
        or destination is None
        or length_m is None
    ):
        return None
    return {
        "id": trip_id,
        "car_id": car_id,
        "distance": float(length_m) / 1000,
        "start_time": utc_to_local_naive(start),
        "end_time": utc_to_local_naive(end),
        "start_latitude": origin[0],
        "start_longitude": origin[1],
        "end_latitude": destination[0],
        "end_longitude": destination[1],
    }


def parse_trips(nodes, car_id: int) -> list[dict]:
    trips, ongoing, incomplete = [], 0, 0
    for node in nodes:
        trip = parse_trip(node, trip_id=len(trips), car_id=car_id)
        if trip is not None:
            trips.append(trip)
        elif (node.get("period") or {}).get("to") is None:
            ongoing += 1
        else:
            incomplete += 1
    if ongoing:
        logger.info(f"Skipped {ongoing} ongoing Morema trips for car {car_id}")
    if incomplete:
        logger.warning(
            f"Skipped {incomplete} Morema trips without a start position, end position "
            f"or length for car {car_id}"
        )
    return trips
