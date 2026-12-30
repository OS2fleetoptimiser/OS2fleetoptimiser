#!/usr/bin/env python3
import os
import time
from datetime import date, datetime, timedelta

import click
import requests
from sqlalchemy import and_, create_engine, func, or_
from sqlalchemy.orm import Session, sessionmaker

from fleetmanager.api.location.schemas import AllowedStart as AllowedStartSchema
from fleetmanager.data_access import AllowedStarts, Cars, RoundTrips
from fleetmanager.extractors.gpsconnector.api_util import (
    GpsConnectorAuthError,
    GpsConnectorClient,
    GpsConnectorRequestError,
    clients_from_env_lists,
    clients_from_pairs,
)
from fleetmanager.extractors.gpsconnector.linking import (
    CONFLICT,
    LINK,
    SWAP,
    LinkDecision,
    format_plan,
    plan_links,
    summarise,
)
from fleetmanager.extractors.gpsconnector.parsers import (
    SOURCE,
    GpsConnectorVehicle,
    Position,
    device_imei,
    parse_device,
    parse_org,
    parse_position,
    positions_to_trips,
)
from fleetmanager.extractors.morema.api_util import split_list
from fleetmanager.extractors.morema.parsers import local_naive_to_utc
from fleetmanager.extractors.morema.updatedb import (
    aggregate_trips,
    remove_duplicate_and_expired_roundtrips,
)
from fleetmanager.extractors.util import (
    apply_dmr_data,
    get_allowed_starts_with_additions,
    get_latlon_address,
    get_plate_info_from_api,
    is_car_valid,
    save_vehicle,
    vehicle_needs_dmr_data,
)
from fleetmanager.logging import logging

logger = logging.getLogger(__name__)

# the api only fills these when empty, so a value a user typed in FleetOptimiser stays
FILL_ONLY_FIELDS = ["make", "model", "department", "forvaltning"]
TRIP_READ_ERRORS = (GpsConnectorRequestError, requests.RequestException)
CLIENT_ERRORS = (GpsConnectorAuthError,) + TRIP_READ_ERRORS
RETENTION = timedelta(days=90)  # /positions keeps the last 90 days
READ_SLACK = timedelta(hours=1)
READ_CHUNK = timedelta(days=1)
FUTURE_TOLERANCE = timedelta(minutes=5)  # device clocks run a little ahead
GEOCODE_ERRORS = (requests.RequestException, ValueError)


@click.group()
@click.option("-db", "--db-name", envvar="DB_NAME", required=True)
@click.option("-pw", "--password", envvar="DB_PASSWORD", required=True)
@click.option("-u", "--db-user", envvar="DB_USER", required=True)
@click.option("-l", "--db-url", envvar="DB_URL", required=True)
@click.option("-dbs", "--db-server", envvar="DB_SERVER", required=True)
@click.option("-cid", "--client-ids", envvar="CLIENT_IDS", required=True)
@click.option("-csec", "--client-secrets", envvar="CLIENT_SECRETS", required=True)
@click.option("-turl", "--token-url", envvar="GPS_CONNECTOR_TOKEN_URL", required=True)
@click.option("-aurl", "--api-url", envvar="GPS_CONNECTOR_API_URL", required=True)
@click.option(
    "-vl",
    "--update-vehicle-location",
    envvar="UPDATE_VEHICLE_LOCATION",
    type=bool,
    default=False,
)
@click.pass_context
def cli(
    ctx,
    db_name=None,
    password=None,
    db_user=None,
    db_url=None,
    db_server=None,
    client_ids=None,
    client_secrets=None,
    token_url=None,
    api_url=None,
    update_vehicle_location=False,
):
    """
    Preserves the context for the remaining functions
    """
    ctx.ensure_object(dict)
    engine = create_engine(f"{db_server}://{db_user}:{password}@{db_url}/{db_name}")
    ctx.obj["engine"] = engine
    ctx.obj["Session"] = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    ctx.obj["clients"] = clients_from_env_lists(
        client_ids, client_secrets, token_url, api_url
    )
    ctx.obj["update_vehicle_location"] = update_vehicle_location


def read_each_client(
    clients: list[GpsConnectorClient], read, failed: list | None = None
) -> list:
    """
    Calls read(client) for every client. A client that fails is logged, added to failed and
    skipped, so one expired secret does not stop the others; the call fails only when every
    client fails.
    """
    results, errors = [], []
    for client in clients:
        try:
            results.append((client, read(client)))
        except CLIENT_ERRORS as e:
            errors.append(e)
            if failed is not None:
                failed.append(client)
            logger.warning(f"Could not read GPS-connector client {client!r}: {e}")
    if errors and not results:
        raise errors[-1]
    return results


def fetch_vehicles(
    clients: list[GpsConnectorClient], failed: list | None = None
) -> list[GpsConnectorVehicle]:
    def read(client):
        departments = parse_org(client.get_org())
        vehicles = []
        for device in client.get_devices():
            vehicle = parse_device(device, departments)
            if vehicle is None:
                logger.warning(
                    f"Skipping a GPS-connector device without a usable imei (plate {device.get('plate')})"
                )
                continue
            vehicles.append(vehicle)
        return vehicles

    vehicles_by_imei = {}
    for _, vehicles in read_each_client(clients, read, failed):
        for vehicle in vehicles:
            if vehicle.imei in vehicles_by_imei:
                logger.warning(
                    f"imei {vehicle.imei} is listed by more than one GPS-connector client; the first is used"
                )
                continue
            vehicles_by_imei[vehicle.imei] = vehicle
    return list(vehicles_by_imei.values())


def vehicles_to_sync(
    clients: list[GpsConnectorClient],
    ignore_vehicles: str | None = None,
    failed: list | None = None,
) -> list[GpsConnectorVehicle]:
    ignored_types = {vehicle_type.lower() for vehicle_type in split_list(ignore_vehicles)}
    vehicles = []
    for vehicle in fetch_vehicles(clients, failed):
        vehicle_type = (vehicle.vehicle_type_text or "").lower()
        if vehicle_type in ignored_types:
            logger.info(
                f"Ignoring GPS-connector vehicle {vehicle.imei} of type {vehicle.vehicle_type_text}"
            )
            continue
        vehicles.append(vehicle)
    return vehicles


def get_location_id(address: str | None, session: Session) -> int | None:
    if not address:
        return None
    location = (
        session.query(AllowedStarts).filter(AllowedStarts.address == address).first()
    )
    return location.id if location else None


def link_car(
    car: Cars, vehicle: GpsConnectorVehicle, decision: LinkDecision, session: Session
):
    """Points a taken-over car, or a car whose tracker was replaced, at the vehicle's imei."""
    verb = "Moving" if decision.action == SWAP else "Linking"
    logger.info(
        f"{verb} car {car.id} ({car.source} {car.external_id}) to GPS-connector imei {vehicle.imei} by {decision.reason}"
    )
    car.source = SOURCE
    car.external_id = vehicle.imei
    car.imei = vehicle.imei  # a deleted or disabled car is not updated further
    session.commit()


def sync_vehicles(
    session: Session,
    vehicles: list[GpsConnectorVehicle],
    update_vehicle_location: bool = False,
    plate_lookup=get_plate_info_from_api,
    pause=time.sleep,
    take_over_from: frozenset[str] = frozenset(),
    allow_swaps: bool = True,
) -> list[LinkDecision]:
    cars_in_db = session.query(Cars).all()
    cars_by_id = {car.id: car for car in cars_in_db}
    decisions = plan_links(vehicles, cars_in_db, frozenset(take_over_from), allow_swaps)

    for vehicle, decision in zip(vehicles, decisions):
        if decision.action == CONFLICT:
            logger.warning(
                f"Skipping GPS-connector vehicle {vehicle.imei} ({vehicle.plate}): {decision.reason}"
            )
            continue

        saved_car = cars_by_id.get(decision.car_id)
        if decision.action in (LINK, SWAP):
            link_car(saved_car, vehicle, decision, session)
        if saved_car is not None and (saved_car.deleted or saved_car.disabled):
            continue

        for doubt in vehicle.unit_doubts() + vehicle.fuel_doubts():
            logger.warning(f"GPS-connector vehicle {vehicle.imei} ({vehicle.plate}): {doubt}")

        car = vehicle.car_fields()
        if car["plate"] is None and saved_car is not None:
            car["plate"] = saved_car.plate

        vehicle_dmr_info = {}
        if car["plate"] and vehicle_needs_dmr_data(saved_car):
            vehicle_dmr_info = plate_lookup(car["plate"])
            pause(1)
        dmr_keys = apply_dmr_data(car, vehicle_dmr_info) + FILL_ONLY_FIELDS

        if vehicle.should_be_disabled():
            car["disabled"] = 1
        elif update_vehicle_location and (
            known_location := get_location_id(vehicle.associated_location, session)
        ):
            car["location"] = known_location

        if not is_car_valid(car):
            continue

        save_vehicle(car, session, dmr_keys=dmr_keys)
    return decisions


def dry_run_lines(
    session: Session,
    vehicles: list[GpsConnectorVehicle],
    take_over_from: frozenset[str] = frozenset(),
    allow_swaps: bool = True,
) -> list[str]:
    cars_in_db = session.query(Cars).all()
    doubts = [
        f"{kind:<10}{vehicle.plate or '-':<10} imei {vehicle.imei}: {doubt}"
        for vehicle in vehicles
        for kind, found in (("UNIT", vehicle.unit_doubts()), ("FUEL", vehicle.fuel_doubts()))
        for doubt in found
    ]
    return doubts + format_plan(
        plan_links(vehicles, cars_in_db, frozenset(take_over_from), allow_swaps),
        vehicles,
        cars_in_db,
    )


@cli.command()
@click.pass_context
@click.option(
    "-iv",
    "--ignore-vehicles",
    envvar="IGNORE_VEHICLES",
    required=False,
    help="GPS-connector vehicle types, e.g. trailer,traktor",
)
@click.option(
    "-tos",
    "--take-over-sources",
    envvar="TAKE_OVER_SOURCES",
    required=False,
    help="Sources whose matching cars are taken over, e.g. skyhost-v2. Default none.",
)
@click.option(
    "--dry-run",
    is_flag=True,
    default=False,
    help="Show what would be linked and created, write nothing.",
)
def set_vehicles(ctx, ignore_vehicles=None, take_over_sources=None, dry_run=False):
    """
    Function to create and update vehicles, taking over matching cars of the listed sources
    """
    failed = []
    vehicles = vehicles_to_sync(ctx.obj["clients"], ignore_vehicles, failed)
    allow_swaps = not failed
    if failed:
        logger.warning("A GPS-connector client could not be read, so no tracker swaps this run")
    take_over_from = frozenset(split_list(take_over_sources))
    session = ctx.obj["Session"]()
    if dry_run:
        for line in dry_run_lines(session, vehicles, take_over_from, allow_swaps):
            click.echo(line)
        return

    decisions = sync_vehicles(
        session,
        vehicles,
        update_vehicle_location=ctx.obj["update_vehicle_location"],
        take_over_from=take_over_from,
        allow_swaps=allow_swaps,
    )
    logger.info(summarise(decisions))


def sync_allowed_starts(
    session: Session,
    vehicles: list[GpsConnectorVehicle],
    geocode=get_latlon_address,
    pause=time.sleep,
) -> int:
    addresses = sorted(
        {vehicle.associated_location for vehicle in vehicles if vehicle.associated_location}
    )
    added = 0
    for address in addresses:
        if get_location_id(address, session) is not None:
            continue
        try:
            latitude, longitude = geocode(address)
        except GEOCODE_ERRORS as e:
            latitude = longitude = None
            logger.warning(f"Could not look up the address {address}: {e}")
        pause(1)  # OpenStreetMap allows one request a second
        if latitude is None or longitude is None:
            logger.warning(f"Could not find a position for the address {address}")
            continue
        session.add(
            AllowedStarts(
                address=address,
                latitude=latitude,
                longitude=longitude,
                addition_date=datetime.now(),
            )
        )
        session.commit()
        added += 1
    return added


@cli.command()
@click.pass_context
@click.option(
    "-iv",
    "--ignore-vehicles",
    envvar="IGNORE_VEHICLES",
    required=False,
    help="GPS-connector vehicle types, e.g. trailer,traktor",
)
def set_allowed_starts(ctx, ignore_vehicles=None):
    """
    Function to save the vehicles' associated locations as locations
    """
    session = ctx.obj["Session"]()
    added = sync_allowed_starts(
        session, vehicles_to_sync(ctx.obj["clients"], ignore_vehicles)
    )
    logger.info(f"Added {added} locations from GPS-connector vehicles")


def client_by_imei(clients: list[GpsConnectorClient]) -> dict[str, GpsConnectorClient]:
    owners = {}
    for client, devices in read_each_client(clients, lambda c: c.get_devices()):
        for device in devices:
            if imei := device_imei(device):
                if imei in owners and owners[imei] is not client:
                    logger.warning(
                        f"imei {imei} is listed by more than one GPS-connector client; the first is used"
                    )
                    continue
                owners[imei] = client
    return owners


def read_windows(start: datetime, end: datetime) -> list[tuple[datetime, datetime]]:
    windows = []
    while start < end:
        windows.append((start, min(start + READ_CHUNK, end)))
        start = windows[-1][1]
    return windows


def read_positions(
    client: GpsConnectorClient,
    imei: str,
    start: datetime,
    end: datetime,
    earliest: datetime | None = None,
) -> list[Position]:
    """
    Positions the car produced from an hour before start until end, read by arrival time. A
    tracker sends a position after it produced it, so reading arrivals from start catches every
    position from start on; the hour before start shows whether the car was parked at start.
    Positions dated outside the read come from a wrong device clock, or were stored while
    offline and belong to a period already read, and are dropped. One dated after end would
    otherwise end a trip in the future, and one dated years back would sort first.
    """
    read_from = start - READ_SLACK
    if earliest is not None:
        read_from = max(read_from, earliest)
    earliest_timestamp = local_naive_to_utc(read_from).timestamp()
    latest_timestamp = local_naive_to_utc(end + FUTURE_TOLERANCE).timestamp()
    positions = []
    for window_start, window_end in read_windows(read_from, end):
        for row in client.iter_positions(imei, window_start, window_end):
            position = parse_position(row)
            if (
                position is not None
                and earliest_timestamp <= position.timestamp <= latest_timestamp
            ):
                positions.append(position)
    return positions


def fetch_trips(
    client: GpsConnectorClient,
    imei: str,
    start: datetime,
    end: datetime,
    car_id: int,
    earliest: datetime | None = None,
) -> list[dict]:
    return positions_to_trips(
        read_positions(client, imei, start, end, earliest),
        car_id,
        emit_from=int(local_naive_to_utc(start).timestamp()),
    )


def _as_datetime(value) -> datetime | None:
    # SQLite returns max(end_time) as text
    return datetime.fromisoformat(value) if isinstance(value, str) else value


def sync_roundtrips(
    session: Session,
    clients: list[GpsConnectorClient],
    max_date: datetime | None = None,
    now: datetime | None = None,
):
    now = now or datetime.now()
    earliest = now - RETENTION
    first_start = max(earliest, max_date) if max_date else earliest
    query_vehicles = (
        session.query(
            Cars.id,
            Cars.external_id,
            Cars.location,
            func.max(RoundTrips.end_time).label("max_date"),
        )
        .filter(
            and_(
                or_(Cars.deleted == False, Cars.deleted == 0, Cars.deleted == None),
                or_(Cars.disabled == False, Cars.disabled == 0, Cars.disabled == None),
            ),
            Cars.omkostning_aar.isnot(None),
            or_(Cars.wltp_el.isnot(None), Cars.wltp_fossil.isnot(None)),
            Cars.location.isnot(None),
            Cars.source == SOURCE,
        )
        .group_by(Cars.id, Cars.location, Cars.external_id)
        .outerjoin(RoundTrips, RoundTrips.car_id == Cars.id)
    )

    allowed_starts = get_allowed_starts_with_additions(session)
    owners = client_by_imei(clients)
    collected_route_count = collected_trip_count = 0
    collected_route_length = collected_trip_length = 0
    read_cars = failed_cars = 0
    for saved_vehicle in query_vehicles.all():
        client = owners.get(str(saved_vehicle.external_id))
        if client is None:
            logger.info(
                f"Car {saved_vehicle.id} is not among the devices the GPS-connector clients can read"
            )
            continue
        start = _as_datetime(saved_vehicle.max_date) or first_start
        started = time.monotonic()
        try:
            trips = fetch_trips(
                client,
                saved_vehicle.external_id,
                start,
                now,
                saved_vehicle.id,
                earliest=earliest,
            )
        except TRIP_READ_ERRORS as e:
            failed_cars += 1
            logger.warning(f"Could not read the positions of car {saved_vehicle.id}: {e}")
            continue
        read_cars += 1
        logger.info(
            f"Car {saved_vehicle.id}: {len(trips)} trips since {start} in {time.monotonic() - started:.1f}s"
        )
        if len(trips) == 0:
            continue

        usage_count, possible_count, usage_distance, possible_distance = (
            aggregate_trips(saved_vehicle, trips, allowed_starts, session)
        )
        collected_route_count += usage_count
        collected_trip_count += possible_count
        collected_route_length += usage_distance
        collected_trip_length += possible_distance

    logger.info("*****************" * 3)
    logger.info(
        f"Collected route count {collected_route_count},    Collected trip count {collected_trip_count}      "
        f"ratio {collected_route_count / max(collected_trip_count, 1)}"
    )
    logger.info(
        f"Collected route length {collected_route_length},    Collected trip length {collected_trip_length}      "
        f"ratio {collected_route_length / max(collected_trip_length, 1)}"
    )
    if failed_cars and not read_cars:
        raise GpsConnectorRequestError(
            f"Could not read the positions of any of the {failed_cars} cars"
        )


@cli.command()
@click.pass_context
def set_roundtrips(ctx):
    """
    Function to split positions into trips and aggregate them to roundtrips
    """
    session = ctx.obj["Session"]()
    max_date = os.getenv("MAX_DATE")
    sync_roundtrips(
        session,
        ctx.obj["clients"],
        datetime.fromisoformat(max_date) if max_date else None,
    )


@cli.command()
@click.pass_context
def clean_roundtrips(ctx):
    """
    Function to remove duplicate roundtrips and roundtrips older than keep_data
    """
    remove_duplicate_and_expired_roundtrips(ctx.obj["engine"], ctx.obj["Session"])


def preview_lines(
    clients: list[GpsConnectorClient], imei: str, start: datetime, end: datetime
) -> list[str]:
    client = client_by_imei(clients).get(imei)
    if client is None:
        return [f"No GPS-connector client can read {imei}"]
    # the same trips the nightly run would save; the hour before start only tells parked or not
    start_timestamp = int(local_naive_to_utc(start).timestamp())
    positions = read_positions(client, imei, start, end)
    trips = positions_to_trips(positions, car_id=0, emit_from=start_timestamp)
    positions = [p for p in positions if p.timestamp >= start_timestamp]
    lines = [
        f"{trip['start_time']} -> {trip['end_time']} {trip['distance']:8.2f} km"
        for trip in trips
    ]
    ignition_on = sum(position.ignition for position in positions)
    lines.append(
        f"{len(trips)} trips, {sum(trip['distance'] for trip in trips):.2f} km "
        f"from {len(positions)} positions ({ignition_on} with ignition on)"
    )
    return lines


@cli.command()
@click.pass_context
@click.option("--imei", required=True)
@click.option(
    "--from", "from_date", required=True, type=click.DateTime(formats=["%Y-%m-%d"])
)
@click.option(
    "--to",
    "to_date",
    required=True,
    type=click.DateTime(formats=["%Y-%m-%d"]),
    help="Exclusive: positions before this day",
)
def preview_trips(ctx, imei, from_date, to_date):
    """
    Function to show the trips one car's positions give, writing nothing
    """
    end = min(to_date, datetime.now())
    for line in preview_lines(ctx.obj["clients"], imei.strip(), from_date, end):
        click.echo(line)


def location_precision_test(
    session: Session,
    keys: list[str],
    location: int,
    cars: list,
    test_specific_start: AllowedStartSchema,
    start_date: date | datetime,
    clients: list[GpsConnectorClient] | None = None,
    now: datetime | None = None,
):
    """
    Function to test the precision of added parking spots. keys is GPS_CONNECTOR_KEYS:
    client_id1,client_secret1,client_id2,client_secret2,...
    """
    if clients is None:
        token_url = os.getenv("GPS_CONNECTOR_TOKEN_URL")
        api_url = os.getenv("GPS_CONNECTOR_API_URL")
        if not (token_url and api_url):
            logger.warning(
                "Could not find GPS_CONNECTOR_TOKEN_URL and GPS_CONNECTOR_API_URL in env"
            )
            return
        try:
            clients = clients_from_pairs(keys[::2], keys[1::2], token_url, api_url)
        except ValueError as e:
            logger.warning(f"Could not read GPS_CONNECTOR_KEYS: {e}")
            return
    # the location test also covers cars of other sources, so a failure here only skips ours
    try:
        owners = client_by_imei(clients)
    except CLIENT_ERRORS as e:
        logger.warning(f"Could not read any GPS-connector client for the location test: {e}")
        return
    now = now or datetime.now()
    if not isinstance(start_date, datetime):
        start_date = datetime.combine(start_date, datetime.min.time())

    allowed_starts = get_allowed_starts_with_additions(
        session=session, exempt_location=location
    )
    allowed_starts += [
        {"id": location, "latitude": addition.latitude, "longitude": addition.longitude}
        for addition in test_specific_start.additional_starts or []
    ]
    allowed_starts += [
        {
            "id": location,
            "latitude": test_specific_start.latitude,
            "longitude": test_specific_start.longitude,
        }
    ]

    for car in cars:
        client = owners.get(str(car.external_id))
        if client is None:
            logger.info(
                f"Car {car.id} is not among the devices the GPS-connector clients can read"
            )
            continue

        try:
            trips = fetch_trips(
                client, car.external_id, start_date, now, car.id, earliest=now - RETENTION
            )
        except TRIP_READ_ERRORS as e:
            logger.warning(f"Could not read the positions of car {car.id}: {e}")
            continue
        if len(trips) == 0:
            logger.info(
                f"Car id {car.id} had no trips from date {start_date} until now"
            )
            yield {"car_id": car.id, "precision": 0, "kilometers": 0}
            continue
        logger.info(f"Found {len(trips)} trips for car with id {car.id}")
        precision, total_kilometers = aggregate_trips(
            car, trips, allowed_starts, session, precision_only=True, save=False
        )
        yield {"car_id": car.id, "precision": precision, "kilometers": total_kilometers}
