import time
from importlib import metadata
from typing import Callable, Iterator

import requests

from fleetmanager.logging import logging

logger = logging.getLogger(__name__)

CLIENT_NAME = "OS2fleetoptimiser"
MAX_PAGE_SIZE = 1000  # Morema rejects a larger `first`
TOKEN_EXPIRY_MARGIN_SECONDS = 60
MAX_REQUESTS_PER_SECOND = 5  # Morema's rate limit per api client
MAX_ATTEMPTS = 5

AUTH_NOT_AUTHENTICATED = "AUTH_NOT_AUTHENTICATED"


def _client_version() -> str:
    try:
        return metadata.version("fleetmanager")
    except metadata.PackageNotFoundError:
        return "unknown"


class MoremaAuthError(Exception):
    pass


class MoremaRequestError(Exception):
    pass


class MoremaGraphQLError(Exception):
    def __init__(self, errors: list[dict]):
        first = errors[0] if errors else {}
        extensions = first.get("extensions") or {}
        self.errors = errors
        self.code = extensions.get("code")
        self.correlation_id = extensions.get("correlationId")
        super().__init__(
            f"{first.get('message', 'GraphQL error')} "
            f"(code={self.code}, correlationId={self.correlation_id})"
        )


class MoremaClient:
    def __init__(
        self,
        client_id: str,
        client_secret: str,
        token_url: str,
        graphql_url: str,
        session: requests.Session | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        timeout: float = 60,
    ):
        self.client_id = client_id
        self._client_secret = client_secret
        self.token_url = token_url
        self.graphql_url = graphql_url
        self._session = session or requests.Session()
        self._clock = clock
        self._sleep = sleep
        self._timeout = timeout
        self._token: str | None = None
        self._token_expires_at = 0.0
        self._last_request_at: float | None = None
        # Morema asks every integration to identify itself with these headers
        self._client_headers = {
            "client-name": CLIENT_NAME,
            "client-version": _client_version(),
        }

    def __repr__(self):
        return f"MoremaClient(client_id={self.client_id!r})"

    def _get_token(self) -> str:
        if (
            self._token is None
            or self._clock() >= self._token_expires_at - TOKEN_EXPIRY_MARGIN_SECONDS
        ):
            self._fetch_token()
        return self._token

    def _fetch_token(self):
        response = self._send(
            self.token_url,
            data={
                "grant_type": "client_credentials",
                "client_id": self.client_id,
                "client_secret": self._client_secret,
            },
            headers=self._client_headers,
        )
        if response.status_code in (400, 401):
            body = _safe_json(response)
            reason = body.get("error_description") or body.get("error")
            raise MoremaAuthError(
                f"Morema rejected the credentials for client {self.client_id}: "
                f"{response.status_code} {reason or ''}".strip()
            )
        response.raise_for_status()
        body = response.json()
        self._token = body["access_token"]
        self._token_expires_at = self._clock() + float(body.get("expires_in", 3600))
        logger.info(f"Fetched a Morema token for client {self.client_id}")

    def _invalidate_token(self):
        self._token = None
        self._token_expires_at = 0.0

    def _throttle(self):
        min_interval = 1 / MAX_REQUESTS_PER_SECOND
        if self._last_request_at is not None:
            wait = self._last_request_at + min_interval - self._clock()
            if wait > 0:
                self._sleep(wait)
        self._last_request_at = self._clock()

    def _send(self, url: str, **kwargs) -> requests.Response:
        last_problem = None
        for attempt in range(1, MAX_ATTEMPTS + 1):
            self._throttle()
            try:
                response = self._session.post(url, timeout=self._timeout, **kwargs)
            except (requests.ConnectionError, requests.Timeout) as e:
                last_problem = f"{type(e).__name__}: {e}"
                self._sleep(2**attempt)
                continue

            if response.status_code == 429:
                wait = _retry_after_seconds(response)
                logger.info(f"Morema rate limit hit, retrying in {wait}s")
                last_problem = "429 Too Many Requests"
                self._sleep(wait)
                continue
            if response.status_code >= 500:
                last_problem = f"{response.status_code} (x-correlation-id={response.headers.get('x-correlation-id')})"
                logger.warning(
                    f"Morema returned {last_problem}, attempt {attempt}/{MAX_ATTEMPTS}"
                )
                self._sleep(2**attempt)
                continue
            return response

        raise MoremaRequestError(
            f"Request to {url} failed after {MAX_ATTEMPTS} attempts: {last_problem}"
        )

    def execute(self, query: str, variables: dict | None = None) -> dict:
        payload = {"query": query, "variables": variables or {}}
        for auth_attempt in range(2):
            response = self._send(
                self.graphql_url,
                json=payload,
                headers={
                    **self._client_headers,
                    "Authorization": f"Bearer {self._get_token()}",
                    "Content-Type": "application/json",
                },
            )
            if response.status_code == 401 and auth_attempt == 0:
                self._invalidate_token()
                continue

            # Morema sends GraphQL errors with HTTP 200, and sometimes with a 4xx
            if response.status_code >= 400:
                body = _safe_json(response)
                if not body.get("errors"):
                    response.raise_for_status()
            else:
                body = response.json()
            errors = body.get("errors")
            data = body.get("data")
            if errors:
                error = MoremaGraphQLError(errors)
                if error.code == AUTH_NOT_AUTHENTICATED and auth_attempt == 0:
                    self._invalidate_token()
                    continue
                # GraphQL reports a field it could not resolve as an error with a path,
                # next to the rest of the data
                if data is not None and all(e.get("path") for e in errors):
                    logger.warning(
                        f"Morema left out {len(errors)} field(s), first: {error}"
                    )
                    return data
                raise error
            return data or {}

        raise MoremaGraphQLError(
            [
                {
                    "message": "Still not authenticated after fetching a new token",
                    "extensions": {"code": AUTH_NOT_AUTHENTICATED},
                }
            ]
        )

    def paginate(
        self,
        query: str,
        connection: str,
        variables: dict | None = None,
    ) -> Iterator[dict]:
        after = None
        while True:
            data = self.execute(
                query, {**(variables or {}), "first": MAX_PAGE_SIZE, "after": after}
            )
            page = data.get(connection) or {}
            yield from page.get("nodes") or []
            page_info = page.get("pageInfo") or {}
            if not page_info.get("hasNextPage"):
                return
            cursor = page_info.get("endCursor")
            if not cursor or cursor == after:
                raise MoremaRequestError(
                    f"Morema reported more {connection} without a new cursor"
                )
            after = cursor


def _retry_after_seconds(response: requests.Response, default: float = 1.0) -> float:
    try:
        return max(float(response.headers.get("Retry-After", default)), 0.0)
    except (TypeError, ValueError):
        return default


def _safe_json(response: requests.Response) -> dict:
    try:
        body = response.json()
        return body if isinstance(body, dict) else {}
    except ValueError:
        return {}


def split_list(value: str | None) -> list[str]:
    return [item.strip() for item in (value or "").split(",") if item.strip()]


def clients_from_pairs(
    client_ids: list[str],
    client_secrets: list[str],
    token_url: str,
    graphql_url: str,
) -> list[MoremaClient]:
    if len(client_ids) != len(client_secrets):
        raise ValueError("Expected an equal number of client ids and secrets")
    return [
        MoremaClient(client_id.strip(), secret.strip(), token_url, graphql_url)
        for client_id, secret in zip(client_ids, client_secrets)
    ]


def clients_from_env_lists(
    client_ids: str,
    client_secrets: str,
    token_url: str,
    graphql_url: str,
) -> list[MoremaClient]:
    return clients_from_pairs(
        split_list(client_ids), split_list(client_secrets), token_url, graphql_url
    )
