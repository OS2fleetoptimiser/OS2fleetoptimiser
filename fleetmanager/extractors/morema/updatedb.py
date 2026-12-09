#!/usr/bin/env python3
import os
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta

import click
import pandas as pd
import requests
from dateutil.relativedelta import relativedelta
from sqlalchemy import and_, create_engine, func, or_
from sqlalchemy.orm import Query, Session, sessionmaker

from fleetmanager.api.location.schemas import AllowedStart as AllowedStartSchema
from fleetmanager.data_access import AllowedStarts, Cars, RoundTrips, SimulationSettings
from fleetmanager.data_access.dbschema import RoundTripSegments
from fleetmanager.extractors.morema.api_util import (
    MoremaClient,
    MoremaGraphQLError,
    MoremaRequestError,
    clients_from_env_lists,
    clients_from_pairs,
    split_list,
)
from fleetmanager.extractors.morema.linking import (
    CONFLICT,
    EXISTING,
    LINK,
    LinkDecision,
    format_plan,
    plan_links,
    summarise,
    unmatched_skyhost_cars,
)
from fleetmanager.extractors.morema.parsers import (
    SOURCE,
    Group,
    MoremaVehicle,
    parse_trips,
    parse_vehicle,
    to_api_datetime,
)
from fleetmanager.extractors.morema.queries import VEHICLE_IDS, VEHICLE_TRIPS, VEHICLES
from fleetmanager.extractors.skyhost.util import summer_times, winter_times
from fleetmanager.extractors.util import (
    apply_dmr_data,
    get_allowed_starts_with_additions,
    get_plate_info_from_api,
    is_car_valid,
    save_vehicle,
    vehicle_needs_dmr_data,
)
from fleetmanager.logging import logging
from fleetmanager.model.roundtripaggregator import aggregating_score as score
from fleetmanager.model.roundtripaggregator import (
    aggregator,
    process_car_roundtrips,
    sanitise_for_overlaps,
)

logger = logging.getLogger(__name__)

FILL_ONLY_FIELDS = ["make", "model", "co2_pr_km"]
TRIP_READ_ERRORS = (MoremaGraphQLError, MoremaRequestError, requests.RequestException)


@click.group()
@click.option("-db", "--db-name", envvar="DB_NAME", required=True)
@click.option("-pw", "--password", envvar="DB_PASSWORD", required=True)
@click.option("-u", "--db-user", envvar="DB_USER", required=True)
@click.option("-l", "--db-url", envvar="DB_URL", required=True)
@click.option("-dbs", "--db-server", envvar="DB_SERVER", required=True)
@click.option("-cid", "--client-ids", envvar="CLIENT_IDS", required=True)
@click.option("-csec", "--client-secrets", envvar="CLIENT_SECRETS", required=True)
@click.option("-turl", "--token-url", envvar="MOREMA_TOKEN_URL", required=True)
@click.option("-gurl", "--graphql-url", envvar="MOREMA_GRAPHQL_URL", required=True)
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
    graphql_url=None,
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
        client_ids, client_secrets, token_url, graphql_url
    )
    ctx.obj["update_vehicle_location"] = update_vehicle_location


def fetch_vehicles(clients: list[MoremaClient]) -> list[MoremaVehicle]:
    vehicles_by_id = {}
    for client in clients:
        for node in client.paginate(VEHICLES, "resources"):
            vehicles_by_id.setdefault(node["id"], parse_vehicle(node))
    return list(vehicles_by_id.values())


def get_location_id(group: Group | None, session: Session) -> int | None:
    if group is None or not group.address:
        return None
    location = (
        session.query(AllowedStarts)
        .filter(AllowedStarts.address == group.address)
        .first()
    )
    return location.id if location else None


def link_car(
    car: Cars, vehicle: MoremaVehicle, decision: LinkDecision, session: Session
):
    logger.info(
        f"Linking car {car.id} ({car.source} {car.external_id}) to Morema vehicle {vehicle.id} by {decision.reason}"
    )
    car.source = SOURCE
    car.external_id = vehicle.id
    session.commit()


def sync_vehicles(
    session: Session,
    vehicles: list[MoremaVehicle],
    description_fields: list[str] = (),
    update_vehicle_location: bool = False,
    plate_lookup=get_plate_info_from_api,
    pause=time.sleep,
):
    cars_in_db = session.query(Cars).all()
    cars_by_id = {car.id: car for car in cars_in_db}
    decisions = plan_links(vehicles, cars_in_db)

    for vehicle, decision in zip(vehicles, decisions):
        if decision.action == CONFLICT:
            logger.warning(
                f"Skipping Morema vehicle {vehicle.id} ({vehicle.plate}): {decision.reason}"
            )
            continue
        if vehicle.more_installations:
            logger.warning(
                f"Morema vehicle {vehicle.id} has more than 20 tracker installations, only the newest are read"
            )

        saved_car = cars_by_id.get(decision.car_id)
        if decision.action == LINK:
            link_car(saved_car, vehicle, decision, session)
        if saved_car is not None and (saved_car.deleted or saved_car.disabled):
            continue

        car = vehicle.car_fields(description_fields)
        car["imei"] = vehicle.current_identifier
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
            known_location := get_location_id(vehicle.group, session)
        ):
            car["location"] = known_location
            car["department"] = vehicle.group.name

        if not is_car_valid(car):
            continue

        save_vehicle(car, session, dmr_keys=dmr_keys)
    return decisions


@cli.command()
@click.pass_context
@click.option(
    "-df",
    "--description-fields",
    envvar="DESCRIPTION_FIELDS",
    required=False,
    help="Morema vehicle properties, e.g. displayName,color",
)
@click.option(
    "-iv",
    "--ignore-vehicles",
    envvar="IGNORE_VEHICLES",
    required=False,
    help="Morema vehicle kinds, e.g. TRAILER,TRACTOR",
)
@click.option(
    "--dry-run",
    is_flag=True,
    default=False,
    help="Show what would be linked and created, write nothing.",
)
def set_vehicles(ctx, description_fields=None, ignore_vehicles=None, dry_run=False):
    """
    Function to create and update vehicles, taking over the matching skyhost cars
    """
    ignored_kinds = set(split_list(ignore_vehicles))
    vehicles = []
    for vehicle in fetch_vehicles(ctx.obj["clients"]):
        if vehicle.kind in ignored_kinds:
            logger.info(f"Ignoring Morema vehicle {vehicle.id} of kind {vehicle.kind}")
            continue
        vehicles.append(vehicle)

    session = ctx.obj["Session"]()
    if dry_run:
        cars_in_db = session.query(Cars).all()
        for line in format_plan(plan_links(vehicles, cars_in_db), vehicles, cars_in_db):
            click.echo(line)
        return

    decisions = sync_vehicles(
        session,
        vehicles,
        description_fields=split_list(description_fields),
        update_vehicle_location=ctx.obj["update_vehicle_location"],
    )
    unmatched = unmatched_skyhost_cars(decisions, session.query(Cars).all())
    for car in unmatched:
        logger.warning(
            f"Car {car.id} ({car.source}, {car.plate}) has no Morema vehicle"
        )
    logger.info(summarise(decisions, unmatched))


def sync_allowed_starts(session: Session, vehicles: list[MoremaVehicle]) -> int:
    groups = {}
    for group in (vehicle.group for vehicle in vehicles):
        if (
            group
            and group.address
            and group.latitude is not None
            and group.longitude is not None
        ):
            groups[group.address] = group

    added = 0
    for address, group in groups.items():
        if (
            not session.query(AllowedStarts)
            .filter(AllowedStarts.address == address)
            .first()
        ):
            session.add(
                AllowedStarts(
                    address=address,
                    latitude=group.latitude,
                    longitude=group.longitude,
                    addition_date=datetime.now(),
                )
            )
            session.commit()
            added += 1
    return added


@cli.command()
@click.pass_context
def set_allowed_starts(ctx):
    """
    Function to save the Morema group addresses as locations
    """
    session = ctx.obj["Session"]()
    added = sync_allowed_starts(session, fetch_vehicles(ctx.obj["clients"]))
    logger.info(f"Added {added} locations from Morema groups")


def client_by_vehicle_id(clients: list[MoremaClient]) -> dict[str, MoremaClient]:
    owners = {}
    for client in clients:
        for node in client.paginate(VEHICLE_IDS, "resources"):
            owners.setdefault(node["id"], client)
    return owners


def fetch_trips(
    client: MoremaClient, vehicle_id: str, start: datetime, end: datetime, car_id: int
) -> list[dict]:
    nodes = client.paginate(
        VEHICLE_TRIPS,
        "trips",
        {
            "resourceId": vehicle_id,
            "from": to_api_datetime(start),
            "to": to_api_datetime(end),
        },
    )
    return parse_trips(nodes, car_id)


def aggregate_trips(
    car, trips: list[dict], allowed_starts, session: Session, **options
):
    return process_car_roundtrips(
        car,
        sanitise_for_overlaps(trips, summer_times, winter_times),
        allowed_starts,
        aggregator,
        score,
        session,
        is_session_maker=False,
        **options,
    )


def _as_datetime(value) -> datetime:
    # SQLite returns the coalesced max(end_time) as text
    return datetime.fromisoformat(value) if isinstance(value, str) else value


def sync_roundtrips(
    session: Session,
    clients: list[MoremaClient],
    max_date: datetime,
    now: datetime | None = None,
):
    now = now or datetime.now()
    query_vehicles = (
        session.query(
            Cars.id,
            Cars.external_id,
            Cars.location,
            func.coalesce(func.max(RoundTrips.end_time), max_date).label("max_date"),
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
    owners = client_by_vehicle_id(clients)
    collected_route_count = collected_trip_count = 0
    collected_route_length = collected_trip_length = 0
    read_cars = failed_cars = 0
    for saved_vehicle in query_vehicles.all():
        client = owners.get(str(saved_vehicle.external_id))
        if client is None:
            logger.info(
                f"Car {saved_vehicle.id} is not among the vehicles the Morema clients can read"
            )
            continue
        try:
            trips = fetch_trips(
                client,
                saved_vehicle.external_id,
                _as_datetime(saved_vehicle.max_date),
                now,
                saved_vehicle.id,
            )
        except TRIP_READ_ERRORS as e:
            failed_cars += 1
            logger.warning(f"Could not read the trips of car {saved_vehicle.id}: {e}")
            continue
        read_cars += 1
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
        raise MoremaRequestError(
            f"Could not read the trips of any of the {failed_cars} cars"
        )


@cli.command()
@click.pass_context
def set_roundtrips(ctx):
    """
    Function to handle the aggregation of trips to roundtrips
    """
    session = ctx.obj["Session"]()
    max_date = datetime.fromisoformat(os.getenv("MAX_DATE", "2024-05-01"))
    sync_roundtrips(session, ctx.obj["clients"], max_date)


def remove_duplicate_and_expired_roundtrips(engine, Session):
    rt = pd.read_sql(
        Query([RoundTrips.id, RoundTrips.start_time, RoundTrips.car_id]).statement,
        engine,
    )
    keep = rt.drop_duplicates(["start_time", "car_id"]).id.values
    remove = [int(a) for a in rt[~rt.id.isin(keep)].id.values]
    if len(remove) != 0:
        assert len(rt) > len(remove), "Did not clean"
        logger.info(f"Removing {len(remove)} duplicates")
        with Session() as sess:
            sess.query(RoundTripSegments).filter(
                RoundTripSegments.round_trip_id.in_(remove)
            ).delete(synchronize_session="fetch")
            sess.query(RoundTrips).filter(RoundTrips.id.in_(remove)).delete(
                synchronize_session="fetch"
            )
            sess.commit()

    with Session() as sess:
        keep_data = (
            sess.query(SimulationSettings)
            .filter(SimulationSettings.name == "keep_data")
            .first()
        )
        if keep_data:
            delete_time = (
                datetime.now()
                - relativedelta(months=int(keep_data.value))
                - timedelta(days=1)
            )
            assert delete_time < datetime.now() - relativedelta(
                months=6
            ), "Not allowing to delete less than 6 months old data"

            rtr = (
                sess.query(RoundTrips.id)
                .filter(RoundTrips.start_time < delete_time)
                .all()
            )
            rtrs = (
                sess.query(RoundTripSegments.id)
                .filter(RoundTripSegments.round_trip_id.in_([r.id for r in rtr]))
                .all()
            )
            logger.info(
                f"********************* would like to delete {len(rtrs)} roundtripsegments and {len(rtr)} roundtrips"
            )

            sess.query(RoundTripSegments).filter(
                RoundTripSegments.round_trip_id.in_([r.id for r in rtr])
            ).delete(synchronize_session="fetch")
            sess.query(RoundTrips).filter(RoundTrips.start_time < delete_time).delete(
                synchronize_session="fetch"
            )
            sess.commit()


@cli.command()
@click.pass_context
def clean_roundtrips(ctx):
    """
    Function to remove duplicate roundtrips and roundtrips older than keep_data
    """
    remove_duplicate_and_expired_roundtrips(ctx.obj["engine"], ctx.obj["Session"])


@dataclass(frozen=True)
class RoundtripComparison:
    car_id: int
    plate: str | None
    db_count: int
    db_km: float
    morema_count: int = 0
    morema_km: float = 0.0
    unreadable: str | None = None
    morema_trips: int = 0

    @property
    def matches(self) -> bool:
        return abs(self.morema_km - self.db_km) <= max(0.05 * self.db_km, 1.0)


def build_roundtrip_comparisons(
    session: Session,
    vehicles: list[MoremaVehicle],
    owners: dict[str, MoremaClient],
    start: datetime,
    end: datetime,
    now: datetime | None = None,
) -> list[RoundtripComparison]:
    trip_duration = timedelta(days=float(os.getenv("TRIP_DURATION", 7)))
    read_until = min(end + trip_duration, now or datetime.now())
    cars_in_db = session.query(Cars).all()
    cars_by_id = {car.id: car for car in cars_in_db}
    allowed_starts = get_allowed_starts_with_additions(session)
    comparisons = []
    for decision in plan_links(vehicles, cars_in_db):
        if decision.action not in (EXISTING, LINK):
            continue
        car = cars_by_id[decision.car_id]
        if car.location is None:
            continue
        db_count, db_km = (
            session.query(
                func.count(RoundTrips.id),
                func.coalesce(func.sum(RoundTrips.distance), 0),
            )
            .filter(
                RoundTrips.car_id == car.id,
                RoundTrips.start_time >= start,
                RoundTrips.start_time < end,
            )
            .one()
        )
        if db_count == 0:
            continue
        in_db = dict(
            car_id=car.id, plate=car.plate, db_count=int(db_count), db_km=float(db_km)
        )
        client = owners.get(decision.vehicle_id)
        if client is None:
            comparisons.append(
                RoundtripComparison(**in_db, unreadable="no Morema client can read it")
            )
            continue
        try:
            trips = fetch_trips(client, decision.vehicle_id, start, read_until, car.id)
        except TRIP_READ_ERRORS as e:
            logger.warning(f"Could not read the trips of car {car.id}: {e}")
            comparisons.append(
                RoundtripComparison(**in_db, unreadable="could not read its trips")
            )
            continue
        trips_in_period = [t for t in trips if start <= t["start_time"] < end]
        in_period = []
        if trips:
            *_, roundtrips = aggregate_trips(
                car, trips, allowed_starts, session, save=False, return_ids=True
            )
            in_period = [rt for rt in roundtrips if start <= rt["start_time"] < end]
        comparisons.append(
            RoundtripComparison(
                **in_db,
                morema_count=len(in_period),
                morema_km=float(sum(rt["distance"] for rt in in_period)),
                morema_trips=len(trips_in_period),
            )
        )
    return comparisons


def format_comparison(comparisons: list[RoundtripComparison]) -> list[str]:
    lines = [
        f"{c.plate or '-':<10} car {c.car_id:<6} "
        f"db: {c.db_count:>4} roundtrips {c.db_km:>9.1f} km   "
        f"morema: {c.morema_count:>4} roundtrips {c.morema_km:>9.1f} km "
        f"from {c.morema_trips:>4} trips   "
        f"{c.unreadable or ('ok' if c.matches else 'DIFFERS')}"
        for c in comparisons
    ]
    unreadable = sum(c.unreadable is not None for c in comparisons)
    differing = sum(c.unreadable is None and not c.matches for c in comparisons)
    lines.append(
        f"{len(comparisons)} cars compared, {differing} differ, {unreadable} unreadable"
    )
    return lines


@cli.command()
@click.pass_context
@click.option(
    "--from", "from_date", required=True, type=click.DateTime(formats=["%Y-%m-%d"])
)
@click.option(
    "--to",
    "to_date",
    required=True,
    type=click.DateTime(formats=["%Y-%m-%d"]),
    help="Exclusive: roundtrips starting before this day",
)
def compare_roundtrips(ctx, from_date, to_date):
    """
    Function to compare the roundtrips in the database with the ones Morema's trips give
    """
    clients = ctx.obj["clients"]
    vehicles = fetch_vehicles(clients)
    session = ctx.obj["Session"]()
    try:
        comparisons = build_roundtrip_comparisons(
            session, vehicles, client_by_vehicle_id(clients), from_date, to_date
        )
    finally:
        session.rollback()
    for line in format_comparison(comparisons):
        click.echo(line)


def location_precision_test(
    session: Session,
    keys: list[str],
    location: int,
    cars: list,
    test_specific_start: AllowedStartSchema,
    start_date: date | datetime,
    clients: list[MoremaClient] | None = None,
    now: datetime | None = None,
):
    """
    Function to test the precision of added parking spots. keys is MOREMA_KEYS:
    client_id1,client_secret1,client_id2,client_secret2,...
    """
    if clients is None:
        token_url = os.getenv("MOREMA_TOKEN_URL")
        graphql_url = os.getenv("MOREMA_GRAPHQL_URL")
        if not (token_url and graphql_url):
            logger.warning(
                "Could not find MOREMA_TOKEN_URL and MOREMA_GRAPHQL_URL in env"
            )
            return
        clients = clients_from_pairs(keys[::2], keys[1::2], token_url, graphql_url)
    owners = client_by_vehicle_id(clients)
    now = now or datetime.now()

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
                f"Car {car.id} is not among the vehicles the Morema clients can read"
            )
            continue

        trips = fetch_trips(client, car.external_id, start_date, now, car.id)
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
