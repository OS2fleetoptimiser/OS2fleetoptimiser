import pytest
import requests

from fleetmanager.extractors.morema.api_util import (
    MAX_ATTEMPTS,
    MAX_PAGE_SIZE,
    TOKEN_EXPIRY_MARGIN_SECONDS,
    MoremaAuthError,
    MoremaClient,
    MoremaGraphQLError,
    MoremaRequestError,
    clients_from_env_lists,
)

TOKEN_URL = "https://auth.example.test/token"
GRAPHQL_URL = "https://api.example.test/graphql"


class FakeResponse:
    def __init__(self, status_code=200, body=None, headers=None):
        self.status_code = status_code
        self._body = body if body is not None else {}
        self.headers = headers or {}

    def json(self):
        return self._body

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"{self.status_code}")


class FakeSession:
    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls = []

    def post(self, url, **kwargs):
        self.calls.append({"url": url, **kwargs})
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response

    def calls_to(self, url):
        return [call for call in self.calls if call["url"] == url]


class FakeClock:
    def __init__(self):
        self.now = 1000.0
        self.sleeps = []

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


def token(value="tok-1", expires_in=3600):
    return FakeResponse(
        body={"access_token": value, "token_type": "Bearer", "expires_in": expires_in}
    )


def data(payload):
    return FakeResponse(body={"data": payload})


def gql_error(code, message="boom", correlation_id="corr-1"):
    return FakeResponse(
        body={
            "data": None,
            "errors": [
                {
                    "message": message,
                    "extensions": {"code": code, "correlationId": correlation_id},
                }
            ],
        }
    )


def make_client(session, clock=None):
    clock = clock or FakeClock()
    return MoremaClient(
        "cli_test",
        "sec_test",
        TOKEN_URL,
        GRAPHQL_URL,
        session=session,
        clock=clock,
        sleep=clock.sleep,
    )


def test_fetches_token_with_client_credentials_and_sends_it_as_bearer():
    session = FakeSession(token(), data({"ok": True}))
    client = make_client(session)

    assert client.execute("query { ok }", {"a": 1}) == {"ok": True}

    token_call, graphql_call = session.calls
    assert token_call["url"] == TOKEN_URL
    assert token_call["data"] == {
        "grant_type": "client_credentials",
        "client_id": "cli_test",
        "client_secret": "sec_test",
    }
    assert graphql_call["url"] == GRAPHQL_URL
    assert graphql_call["headers"]["Authorization"] == "Bearer tok-1"
    assert graphql_call["headers"]["client-name"] == "OS2fleetoptimiser"
    assert graphql_call["json"] == {"query": "query { ok }", "variables": {"a": 1}}


def test_token_is_cached_until_shortly_before_expiry():
    clock = FakeClock()
    session = FakeSession(token("tok-1"), data({}), data({}), token("tok-2"), data({}))
    client = make_client(session, clock)

    client.execute("q")
    clock.now += 3600 - TOKEN_EXPIRY_MARGIN_SECONDS - 1
    client.execute("q")
    clock.now += 2
    client.execute("q")

    assert len(session.calls_to(TOKEN_URL)) == 2
    bearer = [
        call["headers"]["Authorization"] for call in session.calls_to(GRAPHQL_URL)
    ]
    assert bearer == ["Bearer tok-1", "Bearer tok-1", "Bearer tok-2"]


@pytest.mark.parametrize("status", [400, 401])
def test_invalid_client_raises_auth_error_without_leaking_secret(status):
    body = {"error": "invalid_client", "error_description": "Unknown client"}
    session = FakeSession(FakeResponse(status, body))
    client = make_client(session)

    with pytest.raises(MoremaAuthError) as exc:
        client.execute("q")

    assert "Unknown client" in str(exc.value)
    assert "cli_test" in str(exc.value)
    assert "sec_test" not in str(exc.value)
    assert "sec_test" not in repr(client)


def test_not_authenticated_error_fetches_new_token_and_retries_once():
    session = FakeSession(
        token("tok-1"),
        gql_error("AUTH_NOT_AUTHENTICATED"),
        token("tok-2"),
        data({"ok": 1}),
    )
    client = make_client(session)

    assert client.execute("q") == {"ok": 1}
    assert len(session.calls_to(TOKEN_URL)) == 2


def test_not_authenticated_twice_raises():
    session = FakeSession(
        token("tok-1"),
        gql_error("AUTH_NOT_AUTHENTICATED"),
        token("tok-2"),
        gql_error("AUTH_NOT_AUTHENTICATED"),
    )
    client = make_client(session)

    with pytest.raises(MoremaGraphQLError) as exc:
        client.execute("q")
    assert exc.value.code == "AUTH_NOT_AUTHENTICATED"


def test_http_401_on_graphql_fetches_new_token_and_retries_once():
    session = FakeSession(
        token("tok-1"), FakeResponse(401), token("tok-2"), data({"ok": 1})
    )
    client = make_client(session)

    assert client.execute("q") == {"ok": 1}


def test_graphql_error_with_http_200_raises_with_code_and_correlation_id():
    session = FakeSession(
        token(), gql_error("UNAUTHORIZED", "no installation", "corr-42")
    )
    client = make_client(session)

    with pytest.raises(MoremaGraphQLError) as exc:
        client.execute("q")

    assert exc.value.code == "UNAUTHORIZED"
    assert exc.value.correlation_id == "corr-42"
    assert "corr-42" in str(exc.value)


def field_error(path):
    return {
        "message": "not authorized",
        "path": path,
        "extensions": {"code": "AUTH_NOT_AUTHORIZED"},
    }


def test_errors_on_single_fields_keep_the_rest_of_the_data():
    node = {"id": "v-1", "lease": None}
    body = {
        "data": {"resources": {"nodes": [node]}},
        "errors": [field_error(["resources", "nodes", 0, "lease"])],
    }
    session = FakeSession(token(), FakeResponse(200, body))
    client = make_client(session)

    assert client.execute("q") == {"resources": {"nodes": [node]}}


def test_error_without_a_path_raises_even_with_data():
    body = {
        "data": {"resources": None},
        "errors": [field_error(["resources"]), {"message": "query failed"}],
    }
    session = FakeSession(token(), FakeResponse(200, body))
    client = make_client(session)

    with pytest.raises(MoremaGraphQLError):
        client.execute("q")


def test_429_waits_retry_after_then_retries():
    clock = FakeClock()
    session = FakeSession(
        token(), FakeResponse(429, headers={"Retry-After": "7"}), data({"ok": 1})
    )
    client = make_client(session, clock)

    assert client.execute("q") == {"ok": 1}
    assert 7 in clock.sleeps
    assert len(session.calls_to(GRAPHQL_URL)) == 2


def test_server_errors_are_retried_then_give_up():
    session = FakeSession(token(), *[FakeResponse(503) for _ in range(MAX_ATTEMPTS)])
    client = make_client(session)

    with pytest.raises(MoremaRequestError):
        client.execute("q")
    assert len(session.calls_to(GRAPHQL_URL)) == MAX_ATTEMPTS


def test_connection_error_is_retried():
    session = FakeSession(token(), requests.ConnectionError("reset"), data({"ok": 1}))
    client = make_client(session)

    assert client.execute("q") == {"ok": 1}


def test_read_timeout_is_retried():
    session = FakeSession(token(), requests.ReadTimeout("slow"), data({"ok": 1}))
    client = make_client(session)

    assert client.execute("q") == {"ok": 1}


def test_client_error_with_graphql_errors_keeps_their_message():
    body = {
        "errors": [
            {
                "message": "first must be at most 1000",
                "extensions": {"code": "BAD", "correlationId": "c-9"},
            }
        ]
    }
    session = FakeSession(token(), FakeResponse(400, body))
    client = make_client(session)

    with pytest.raises(MoremaGraphQLError) as exc:
        client.execute("q")
    assert exc.value.code == "BAD"
    assert exc.value.correlation_id == "c-9"


def test_client_error_without_graphql_errors_raises_http_error():
    session = FakeSession(token(), FakeResponse(403, {}))
    client = make_client(session)

    with pytest.raises(requests.HTTPError):
        client.execute("q")


def test_requests_are_throttled_to_five_per_second():
    clock = FakeClock()
    session = FakeSession(token(), data({}), data({}), data({}))
    client = make_client(session, clock)

    for _ in range(3):
        client.execute("q")

    assert sum(clock.sleeps) == pytest.approx(0.6)


def page(nodes, has_next, cursor):
    return data(
        {
            "resources": {
                "pageInfo": {"hasNextPage": has_next, "endCursor": cursor},
                "nodes": nodes,
            }
        }
    )


def test_paginate_follows_end_cursor_until_last_page():
    session = FakeSession(
        token(),
        page([{"id": "a"}, {"id": "b"}], True, "c1"),
        page([{"id": "c"}], True, "c2"),
        page([], False, None),
    )
    client = make_client(session)

    nodes = list(client.paginate("query Vehicles", "resources", {"x": 1}))

    assert [node["id"] for node in nodes] == ["a", "b", "c"]
    variables = [call["json"]["variables"] for call in session.calls_to(GRAPHQL_URL)]
    assert variables == [
        {"x": 1, "first": MAX_PAGE_SIZE, "after": None},
        {"x": 1, "first": MAX_PAGE_SIZE, "after": "c1"},
        {"x": 1, "first": MAX_PAGE_SIZE, "after": "c2"},
    ]


def test_paginate_handles_null_connection():
    session = FakeSession(token(), data({"readings": None}))
    client = make_client(session)

    assert list(client.paginate("q", "readings")) == []


@pytest.mark.parametrize("second_cursor", [None, "c1"])
def test_paginate_stops_when_the_cursor_does_not_move(second_cursor):
    session = FakeSession(
        token(),
        page([{"id": "a"}], True, "c1"),
        page([{"id": "b"}], True, second_cursor),
    )
    client = make_client(session)

    with pytest.raises(MoremaRequestError):
        list(client.paginate("q", "resources"))


def test_clients_from_env_lists_pairs_ids_and_secrets():
    clients = clients_from_env_lists(
        "cli_a, cli_b", "sec_a,sec_b", TOKEN_URL, GRAPHQL_URL
    )
    assert [c.client_id for c in clients] == ["cli_a", "cli_b"]

    with pytest.raises(ValueError):
        clients_from_env_lists("cli_a,cli_b", "sec_a", TOKEN_URL, GRAPHQL_URL)
