import json
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

REQUEST_TIMEOUT_SECONDS = 5
TOKEN_EXPIRY_MARGIN_SECONDS = 30
HTTP_UNAUTHORIZED = 401
HTTP_NOT_FOUND = 404


class KeycloakError(Exception):
    """Keycloak could not be reached or refused the request. `status` is its HTTP status, if it answered."""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


def split_display_name(display_name: str) -> tuple[str, str]:
    """Keycloak's `name` claim is first name + last name, so the first word is the first name."""
    first_name, *other_words = display_name.strip().split(maxsplit=1)
    return first_name, other_words[0] if other_words else ""


class KeycloakAdminClient:
    """Changes and deletes users through Keycloak's Admin API, as a service account."""

    def __init__(self, base_url: str, realm: str, client_id: str, client_secret: str) -> None:
        self._token_url = f"{base_url}/realms/{realm}/protocol/openid-connect/token"
        self._users_url = f"{base_url}/admin/realms/{realm}/users"
        self._client_id = client_id
        self._client_secret = client_secret
        self._token: str | None = None
        self._token_expires_at = 0.0
        self._token_lock = threading.Lock()

    def rename_user(self, user_id: uuid.UUID, display_name: str) -> None:
        # The update replaces the user, so everything else is sent back unchanged.
        user_url = f"{self._users_url}/{user_id}"
        user = self._request("GET", user_url)
        first_name, last_name = split_display_name(display_name)
        self._request("PUT", user_url, {**user, "firstName": first_name, "lastName": last_name})

    def delete_user(self, user_id: uuid.UUID) -> None:
        """Idempotent: a user that is already gone counts as deleted."""
        try:
            self._request("DELETE", f"{self._users_url}/{user_id}")
        except KeycloakError as error:
            if error.status != HTTP_NOT_FOUND:
                raise

    def _request(self, method: str, url: str, body: dict | None = None) -> dict:
        data = json.dumps(body).encode() if body is not None else None
        headers = {"Authorization": f"Bearer {self._access_token()}", "Accept": "application/json"}
        if data is not None:
            headers["Content-Type"] = "application/json"
        return self._send(urllib.request.Request(url, data=data, headers=headers, method=method))

    def _access_token(self) -> str:
        with self._token_lock:
            if self._token is None or time.monotonic() >= self._token_expires_at:
                form = urllib.parse.urlencode(
                    {
                        "grant_type": "client_credentials",
                        "client_id": self._client_id,
                        "client_secret": self._client_secret,
                    }
                ).encode()
                try:
                    token = self._send(urllib.request.Request(self._token_url, data=form, method="POST"))
                except KeycloakError as error:
                    raise KeycloakError(f"Could not get a service token: {error}") from None
                try:
                    self._token = token["access_token"]
                    self._token_expires_at = time.monotonic() + token["expires_in"] - TOKEN_EXPIRY_MARGIN_SECONDS
                except KeyError:
                    raise KeycloakError("The token response has no access_token or expires_in") from None
            return self._token

    def _send(self, request: urllib.request.Request) -> dict:
        try:
            with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT_SECONDS) as response:
                payload = response.read()
            return json.loads(payload) if payload else {}
        except urllib.error.HTTPError as error:
            if error.code == HTTP_UNAUTHORIZED:
                self._token = None
            raise KeycloakError(f"{request.method} {request.full_url}: {error.code}", error.code) from None
        except (urllib.error.URLError, OSError, ValueError) as error:
            raise KeycloakError(f"{request.method} {request.full_url}: {error!r}") from None
