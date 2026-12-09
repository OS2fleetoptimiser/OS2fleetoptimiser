VEHICLES = """
query Vehicles($first: Int!, $after: String) {
  resources(
    where: { type: { eq: VEHICLE }, state: { eq: ENABLED } }
    first: $first
    after: $after
  ) {
    pageInfo { hasNextPage endCursor }
    nodes {
      id
      owningGroup {
        name
        address { text location { coordinates } }
      }
      lease { startsOn endsOn distanceIncluded }
      properties {
        displayName
        brand
        model
        variant
        color
        description
        ... on VehicleProperties {
          registrationNumber
          vin
          kind
          fuelType
          firstRegistrationDate
          co2
          electricityEfficiency
          fuelEfficiency
          electricRange
          euronorm
          vehicleStatus
        }
      }
      sensorRelations(order: [{ startedAt: DESC }], first: 20) {
        pageInfo { hasNextPage }
        nodes {
          startedAt
          endedAt
          sensor { identifier }
        }
      }
    }
  }
}
"""

VEHICLE_IDS = """
query VehicleIds($first: Int!, $after: String) {
  resources(
    where: { type: { eq: VEHICLE }, state: { eq: ENABLED } }
    first: $first
    after: $after
  ) {
    pageInfo { hasNextPage endCursor }
    nodes { id }
  }
}
"""

VEHICLE_TRIPS = """
query VehicleTrips($resourceId: UUID!, $from: DateTime!, $to: DateTime!, $first: Int!, $after: String) {
  trips(
    where: {
      resourceId: { eq: $resourceId }
      period: { from: { gte: $from, lt: $to } }
      state: { eq: ENABLED }
    }
    order: [{ period: { from: ASC } }]
    first: $first
    after: $after
  ) {
    pageInfo { hasNextPage endCursor }
    nodes {
      id
      period { from to }
      length
      origin { coordinates }
      destination { coordinates }
    }
  }
}
"""
