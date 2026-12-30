import json
import time
from datetime import datetime
from typing import Callable, Iterator

import requests

from fleetmanager.extractors.morema.api_util import split_list
from fleetmanager.extractors.morema.parsers import to_api_datetime
from fleetmanager.logging import logging

logger = logging.getLogger(__name__)

TOKEN_EXPIRY_MARGIN_SECONDS = 30
DEFAULT_TOKEN_LIFETIME_SECONDS = 300
MAX_ATTEMPTS = 5
RETRY_AFTER_STATUSES = (429, 503)  # the GPS-connector answers 503 right after it starts
MAX_RETRY_AFTER_SECONDS = 60
ERROR_TEXT_LENGTH = 200
STREAM_CHUNK_BYTES = 65536  # a day of positions is megabytes; requests defaults to 512


class GpsConnectorAuthError(Exception):
    pass


class GpsConnectorRequestError(Exception):
    pass


def to_api_time(value: datetime) -> str:
    """RFC3339 in UTC, whole seconds. A naive value is local time."""
    return to_api_datetime(value.replace(microsecond=0))


class GpsConnectorClient:
    def __init__(
        self,
        client_id: str,
        client_secret: str,
        token_url: str,
        api_url: str,
        session: requests.Session | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        timeout: float = 60,
    ):
        self.client_id = client_id
        self._client_secret = client_secret
        self.token_url = token_url
        self.api_url = api_url.rstrip("/")
        self._session = session or requests.Session()
        self._clock = clock
        self._sleep = sleep
        self._timeout = timeout
        self._token: str | None = None
        self._token_expires_at = 0.0

    def __repr__(self):
        return f"GpsConnectorClient(client_id={self.client_id!r})"

    def _get_token(self) -> str:
        if (
            self._token is None
            or self._clock() >= self._token_expires_at - TOKEN_EXPIRY_MARGIN_SECONDS
        ):
            self._fetch_token()
        return self._token

    def _fetch_token(self):
        response = self._send(
            "post",
            self.token_url,
            data={
                "grant_type": "client_credentials",
                "client_id": self.client_id,
                "client_secret": self._client_secret,
            },
        )
        if response.status_code in (400, 401):
            body = _safe_json(response)
            reason = body.get("error_description") or body.get("error")
            raise GpsConnectorAuthError(
                f"The GPS-connector rejected the credentials for client {self.client_id}: "
                f"{response.status_code} {reason or ''}".strip()
            )
        response.raise_for_status()
        body = _safe_json(response)
        if not body.get("access_token"):
            raise GpsConnectorAuthError(
                f"The GPS-connector token response for client {self.client_id} has no access_token"
            )
        self._token = body["access_token"]
        self._token_expires_at = self._clock() + _token_lifetime(body.get("expires_in"))
        logger.info(f"Fetched a GPS-connector token for client {self.client_id}")

    def _invalidate_token(self):
        self._token = None
        self._token_expires_at = 0.0

    def _send(self, method: str, url: str, **kwargs) -> requests.Response:
        last_problem = None
        for attempt in range(1, MAX_ATTEMPTS + 1):
            wait = 2**attempt
            try:
                response = getattr(self._session, method)(
                    url, timeout=self._timeout, **kwargs
                )
            except (requests.ConnectionError, requests.Timeout) as e:
                last_problem = f"{type(e).__name__}: {e}"
            else:
                if response.status_code in RETRY_AFTER_STATUSES:
                    wait = _retry_after_seconds(response, default=wait)
                    last_problem = f"{response.status_code}"
                    logger.info(
                        f"The GPS-connector answered {response.status_code}, attempt {attempt}/{MAX_ATTEMPTS}"
                    )
                elif response.status_code >= 500:
                    last_problem = f"{response.status_code} {_text(response)}"
                    logger.warning(
                        f"The GPS-connector returned {last_problem}, attempt {attempt}/{MAX_ATTEMPTS}"
                    )
                else:
                    return response
                response.close()
            if attempt < MAX_ATTEMPTS:  # no point waiting after the last attempt
                self._sleep(wait)

        raise GpsConnectorRequestError(
            f"Request to {url} failed after {MAX_ATTEMPTS} attempts: {last_problem}"
        )

    def _get(self, path: str, params: dict | None = None, stream: bool = False):
        url = f"{self.api_url}{path}"
        for auth_attempt in range(2):
            response = self._send(
                "get",
                url,
                params=params,
                stream=stream,
                headers={"Authorization": f"Bearer {self._get_token()}"},
            )
            if response.status_code == 401:
                response.close()
                if auth_attempt == 0:
                    self._invalidate_token()
                    continue
                raise GpsConnectorAuthError(
                    f"Still not authenticated for client {self.client_id} after fetching a new token"
                )
            if response.status_code >= 400:
                problem = f"{response.status_code} {_text(response)}".strip()
                response.close()
                raise GpsConnectorRequestError(f"GET {path} failed: {problem}")
            return response

    def _get_object(self, path: str) -> dict:
        response = self._get(path)
        try:
            body = response.json()
        except ValueError:
            raise GpsConnectorRequestError(f"GET {path} did not return JSON")
        if body is None:
            return {}
        if not isinstance(body, dict):
            raise GpsConnectorRequestError(f"GET {path} did not return an object")
        return body

    def get_org(self) -> dict:
        return self._get_object("/org")

    def get_devices(self) -> list[dict]:
        devices = self._get_object("/devices").get("devices") or []
        if not isinstance(devices, list):
            raise GpsConnectorRequestError("GET /devices did not return a list of devices")
        return [device for device in devices if isinstance(device, dict)]

    def iter_positions(
        self, imei: str, start: datetime, end: datetime
    ) -> Iterator[dict]:
        """
        Yields the rows of GET /positions whose arrival time (time_index) is in [start, end).
        A naive start or end is local time.
        """
        response = self._get(
            "/positions",
            params={
                "from": to_api_time(start),
                "to": to_api_time(end),
                "device_id": imei,
            },
            stream=True,
        )
        try:
            try:
                for line in response.iter_lines(chunk_size=STREAM_CHUNK_BYTES):
                    if not line or not line.strip():
                        continue
                    try:
                        row = json.loads(line)
                    except ValueError:
                        raise GpsConnectorRequestError(
                            f"Partial positions response for {imei} from {start} to {end}"
                        )
                    if not isinstance(row, dict):
                        raise GpsConnectorRequestError(
                            f"Unexpected positions row for {imei} from {start} to {end}"
                        )
                    yield row
            except requests.RequestException as e:
                raise GpsConnectorRequestError(
                    f"Positions stream for {imei} from {start} to {end} broke: {e}"
                ) from e
        finally:
            response.close()


def _token_lifetime(expires_in) -> float:
    try:
        lifetime = float(expires_in)
    except (TypeError, ValueError):
        return DEFAULT_TOKEN_LIFETIME_SECONDS
    return lifetime if lifetime > 0 else DEFAULT_TOKEN_LIFETIME_SECONDS


def _retry_after_seconds(response: requests.Response, default: float = 1.0) -> float:
    try:
        wait = float(response.headers.get("Retry-After", default))
    except (TypeError, ValueError):
        wait = default
    return min(max(wait, 0.0), MAX_RETRY_AFTER_SECONDS)


def _safe_json(response: requests.Response) -> dict:
    try:
        body = response.json()
        return body if isinstance(body, dict) else {}
    except ValueError:
        return {}


def _text(response: requests.Response) -> str:
    return (getattr(response, "text", "") or "").strip()[:ERROR_TEXT_LENGTH]


def clients_from_pairs(
    client_ids: list[str],
    client_secrets: list[str],
    token_url: str,
    api_url: str,
) -> list[GpsConnectorClient]:
    if len(client_ids) != len(client_secrets):
        raise ValueError("Expected an equal number of client ids and secrets")
    return [
        GpsConnectorClient(client_id.strip(), secret.strip(), token_url, api_url)
        for client_id, secret in zip(client_ids, client_secrets)
    ]


def clients_from_env_lists(
    client_ids: str,
    client_secrets: str,
    token_url: str,
    api_url: str,
) -> list[GpsConnectorClient]:
    return clients_from_pairs(
        split_list(client_ids), split_list(client_secrets), token_url, api_url
    )
