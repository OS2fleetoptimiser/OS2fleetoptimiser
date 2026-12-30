import json
from datetime import datetime, timezone

import pytest
import requests

from fleetmanager.extractors.gpsconnector.api_util import (
    MAX_ATTEMPTS,
    TOKEN_EXPIRY_MARGIN_SECONDS,
    GpsConnectorAuthError,
    GpsConnectorClient,
    GpsConnectorRequestError,
    clients_from_env_lists,
    clients_from_pairs,
)

TOKEN_URL = "https://auth.example.test/token"
API_URL = "https://gps.example.test/api"
IMEI = "000000000000001"


class FakeResponse:
    def __init__(self, status_code=200, body=None, headers=None, lines=None, text=""):
        self.status_code = status_code
        self._body = body if body is not None else {}
        self.headers = headers or {}
        self._lines = lines
        self.text = text
        self.closed = False
        self.chunk_size = None

    def json(self):
        return self._body

    def iter_lines(self, chunk_size=512):
        self.chunk_size = chunk_size
        for line in self._lines or []:
            if isinstance(line, Exception):
                raise line
            yield line.encode() if isinstance(line, str) else line

    def close(self):
        self.closed = True

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"{self.status_code}")


class FakeSession:
    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls = []

    def _respond(self, method, url, **kwargs):
        self.calls.append({"method": method, "url": url, **kwargs})
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response

    def post(self, url, **kwargs):
        return self._respond("post", url, **kwargs)

    def get(self, url, **kwargs):
        return self._respond("get", url, **kwargs)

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


def token(value="tok-1", expires_in=300):
    return FakeResponse(
        body={"access_token": value, "token_type": "Bearer", "expires_in": expires_in}
    )


def devices(*imeis):
    return FakeResponse(body={"devices": [{"imei": imei} for imei in imeis]})


def ndjson(*lines):
    return FakeResponse(lines=list(lines))


def position(timestamp, ignition=1):
    return json.dumps(
        {
            "imei": IMEI,
            "time_index": "2026-05-06T09:00:00Z",
            "device_timestamp": timestamp,
            "latitude": 56.15,
            "longitude": 10.2,
            "ignition": ignition,
            "moving": ignition,
            "plate": None,
        }
    )


def make_client(session, clock=None):
    clock = clock or FakeClock()
    return GpsConnectorClient(
        "cli_test",
        "sec_test",
        TOKEN_URL,
        API_URL,
        session=session,
        clock=clock,
        sleep=clock.sleep,
    )


def test_fetches_token_with_client_credentials_and_sends_it_as_bearer():
    session = FakeSession(token(), devices(IMEI))
    client = make_client(session)

    assert client.get_devices() == [{"imei": IMEI}]

    token_call, devices_call = session.calls
    assert (token_call["method"], token_call["url"]) == ("post", TOKEN_URL)
    assert token_call["data"] == {
        "grant_type": "client_credentials",
        "client_id": "cli_test",
        "client_secret": "sec_test",
    }
    assert (devices_call["method"], devices_call["url"]) == (
        "get",
        f"{API_URL}/devices",
    )
    assert devices_call["headers"]["Authorization"] == "Bearer tok-1"


def test_get_org_returns_the_body():
    org = {"forvaltninger": [{"id": "f-1", "name": "Teknik", "afdelinger": []}]}
    session = FakeSession(token(), FakeResponse(body=org))

    assert make_client(session).get_org() == org
    assert session.calls[-1]["url"] == f"{API_URL}/org"


def test_no_devices_is_an_empty_list():
    session = FakeSession(token(), FakeResponse(body={"devices": []}))

    assert make_client(session).get_devices() == []


def test_token_is_cached_until_shortly_before_expiry():
    clock = FakeClock()
    session = FakeSession(
        token("tok-1"), devices(), devices(), token("tok-2"), devices()
    )
    client = make_client(session, clock)

    client.get_devices()
    clock.now += 300 - TOKEN_EXPIRY_MARGIN_SECONDS - 1
    client.get_devices()
    clock.now += 2
    client.get_devices()

    assert len(session.calls_to(TOKEN_URL)) == 2
    bearer = [
        call["headers"]["Authorization"]
        for call in session.calls_to(f"{API_URL}/devices")
    ]
    assert bearer == ["Bearer tok-1", "Bearer tok-1", "Bearer tok-2"]


@pytest.mark.parametrize("status", [400, 401])
def test_rejected_credentials_raise_auth_error_without_leaking_secret(status):
    body = {"error": "unauthorized_client", "error_description": "Invalid secret"}
    session = FakeSession(FakeResponse(status, body))
    client = make_client(session)

    with pytest.raises(GpsConnectorAuthError) as exc:
        client.get_devices()

    assert "Invalid secret" in str(exc.value)
    assert "cli_test" in str(exc.value)
    assert "sec_test" not in str(exc.value)
    assert "sec_test" not in repr(client)


def test_401_fetches_a_new_token_and_retries_once():
    session = FakeSession(token("tok-1"), FakeResponse(401), token("tok-2"), devices())
    client = make_client(session)

    assert client.get_devices() == []
    bearer = [
        call["headers"]["Authorization"]
        for call in session.calls_to(f"{API_URL}/devices")
    ]
    assert bearer == ["Bearer tok-1", "Bearer tok-2"]


def test_401_twice_raises():
    session = FakeSession(token("tok-1"), FakeResponse(401), token("tok-2"), FakeResponse(401))
    client = make_client(session)

    with pytest.raises(GpsConnectorAuthError):
        client.get_devices()


@pytest.mark.parametrize("status", [403, 404])
def test_other_client_errors_raise_with_the_plain_text_reason(status):
    session = FakeSession(token(), FakeResponse(status, text="privilege missing"))

    with pytest.raises(GpsConnectorRequestError) as exc:
        make_client(session).get_devices()
    assert str(status) in str(exc.value)
    assert "privilege missing" in str(exc.value)


@pytest.mark.parametrize("status", [429, 503])
def test_429_and_503_wait_retry_after_then_retry(status):
    clock = FakeClock()
    session = FakeSession(
        token(), FakeResponse(status, headers={"Retry-After": "7"}), devices(IMEI)
    )
    client = make_client(session, clock)

    assert client.get_devices() == [{"imei": IMEI}]
    assert clock.sleeps == [7]


@pytest.mark.parametrize("expires_in", ["soon", None, -5])
def test_an_unusable_token_lifetime_falls_back_to_the_default(expires_in):
    session = FakeSession(
        FakeResponse(body={"access_token": "tok-1", "expires_in": expires_in}),
        devices(IMEI),
    )

    assert make_client(session).get_devices() == [{"imei": IMEI}]


def test_retry_after_is_capped():
    clock = FakeClock()
    session = FakeSession(
        token(), FakeResponse(429, headers={"Retry-After": "86400"}), devices(IMEI)
    )

    make_client(session, clock).get_devices()

    assert clock.sleeps == [60]


def test_503_without_retry_after_backs_off():
    clock = FakeClock()
    session = FakeSession(token(), FakeResponse(503), FakeResponse(503), devices(IMEI))

    make_client(session, clock).get_devices()

    assert clock.sleeps == [2, 4]


class NotJson(FakeResponse):
    def json(self):
        raise ValueError("Expecting value")


@pytest.mark.parametrize(
    "response",
    [FakeResponse(body={"token_type": "Bearer"}), FakeResponse(body=["tok"]), NotJson()],
)
def test_a_token_response_without_a_token_is_an_auth_error(response):
    with pytest.raises(GpsConnectorAuthError):
        make_client(FakeSession(response)).get_devices()


@pytest.mark.parametrize(
    "response",
    [FakeResponse(body=["000000000000001"]), FakeResponse(body={"devices": {"imei": IMEI}}), NotJson()],
)
def test_an_unexpected_devices_response_is_a_request_error(response):
    with pytest.raises(GpsConnectorRequestError):
        make_client(FakeSession(token(), response)).get_devices()


def test_an_unexpected_org_response_is_a_request_error():
    with pytest.raises(GpsConnectorRequestError):
        make_client(FakeSession(token(), FakeResponse(body=["Teknik"]))).get_org()


def test_503_at_token_fetch_is_retried():
    clock = FakeClock()
    session = FakeSession(
        FakeResponse(503, headers={"Retry-After": "2"}), token(), devices()
    )

    assert make_client(session, clock).get_devices() == []
    assert clock.sleeps == [2]


def test_busy_api_gives_up_after_max_attempts():
    session = FakeSession(
        token(),
        *[FakeResponse(503, headers={"Retry-After": "1"}) for _ in range(MAX_ATTEMPTS)],
    )

    clock = FakeClock()

    with pytest.raises(GpsConnectorRequestError):
        make_client(session, clock).get_devices()
    assert len(session.calls_to(f"{API_URL}/devices")) == MAX_ATTEMPTS
    assert len(clock.sleeps) == MAX_ATTEMPTS - 1  # no wait after the last attempt


def test_connection_error_is_retried():
    session = FakeSession(token(), requests.ConnectionError("reset"), devices())

    assert make_client(session).get_devices() == []


def test_positions_are_streamed_with_the_window_in_utc():
    response = ndjson(position(1_700_000_000), "", position(1_700_000_005, 0))
    session = FakeSession(token(), response)
    client = make_client(session)

    rows = list(
        client.iter_positions(
            IMEI,
            datetime(2026, 5, 6, 9, 0, 0, 123456, tzinfo=timezone.utc),
            datetime(2026, 5, 7, 9, tzinfo=timezone.utc),
        )
    )

    assert [row["device_timestamp"] for row in rows] == [1_700_000_000, 1_700_000_005]
    call = session.calls[-1]
    assert call["url"] == f"{API_URL}/positions"
    assert call["stream"] is True
    assert call["params"] == {
        "from": "2026-05-06T09:00:00Z",
        "to": "2026-05-07T09:00:00Z",
        "device_id": IMEI,
    }
    assert response.chunk_size >= 65536  # a day of positions is megabytes
    assert response.closed


def test_local_naive_window_is_sent_as_utc():
    session = FakeSession(token(), ndjson())
    client = make_client(session)

    assert list(client.iter_positions(IMEI, datetime(2026, 7, 1), datetime(2026, 7, 2))) == []
    assert session.calls[-1]["params"]["from"] == "2026-06-30T22:00:00Z"
    assert session.calls[-1]["params"]["to"] == "2026-07-01T22:00:00Z"


def test_a_line_that_does_not_parse_means_a_partial_response():
    session = FakeSession(token(), ndjson(position(1_700_000_000), '{"imei": "0000'))
    client = make_client(session)

    with pytest.raises(GpsConnectorRequestError):
        list(
            client.iter_positions(
                IMEI,
                datetime(2026, 5, 6, tzinfo=timezone.utc),
                datetime(2026, 5, 7, tzinfo=timezone.utc),
            )
        )


def test_a_broken_stream_is_a_request_error():
    broken = requests.exceptions.ChunkedEncodingError("connection broken")
    session = FakeSession(token(), ndjson(position(1_700_000_000), broken))
    client = make_client(session)

    with pytest.raises(GpsConnectorRequestError):
        list(
            client.iter_positions(
                IMEI,
                datetime(2026, 5, 6, tzinfo=timezone.utc),
                datetime(2026, 5, 7, tzinfo=timezone.utc),
            )
        )


def test_positions_401_fetches_a_new_token_and_retries_once():
    session = FakeSession(
        token("tok-1"), FakeResponse(401), token("tok-2"), ndjson(position(1))
    )
    client = make_client(session)

    rows = list(
        client.iter_positions(
            IMEI,
            datetime(2026, 5, 6, tzinfo=timezone.utc),
            datetime(2026, 5, 7, tzinfo=timezone.utc),
        )
    )
    assert len(rows) == 1


def test_clients_from_env_lists_pairs_ids_and_secrets():
    clients = clients_from_env_lists("cli_a, cli_b", "sec_a,sec_b", TOKEN_URL, API_URL)
    assert [c.client_id for c in clients] == ["cli_a", "cli_b"]
    assert clients[0].api_url == API_URL

    with pytest.raises(ValueError):
        clients_from_env_lists("cli_a,cli_b", "sec_a", TOKEN_URL, API_URL)


def test_clients_from_pairs_strips_whitespace():
    (client,) = clients_from_pairs([" cli_a "], [" sec_a "], TOKEN_URL, API_URL + "/")
    assert client.client_id == "cli_a"
    assert client.api_url == API_URL
