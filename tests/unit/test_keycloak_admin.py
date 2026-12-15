import io
import json
import urllib.error
import uuid

import pytest

from app import _keycloak_admin_client
from app.keycloak_admin import KeycloakAdminClient, KeycloakError, split_display_name

USER_ID = uuid.UUID("0b1f6a4e-5c1d-4e8a-9a57-3f2d8c1a0001")
TOKEN_URL = "http://keycloak:8080/realms/chat/protocol/openid-connect/token"
USER_URL = f"http://keycloak:8080/admin/realms/chat/users/{USER_ID}"


class FakeResponse:
    def __init__(self, body):
        self._payload = json.dumps(body).encode() if body is not None else b""

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return False

    def read(self):
        return self._payload


def http_error(url, status):
    return urllib.error.HTTPError(url, status, "error", {}, io.BytesIO(b""))


@pytest.fixture
def keycloak(monkeypatch):
    """Answers requests from `routes` ({(method, url): body, status code or exception}) and records them."""

    class Keycloak:
        def __init__(self):
            self.routes = {("POST", TOKEN_URL): {"access_token": "service-token", "expires_in": 300}}
            self.requests = []

        def urlopen(self, request, timeout):
            self.requests.append(request)
            answer = self.routes[(request.get_method(), request.full_url)]
            if isinstance(answer, int):
                raise http_error(request.full_url, answer)
            if isinstance(answer, Exception):
                raise answer
            return FakeResponse(answer)

        def sent(self, method, url):
            return [r for r in self.requests if r.get_method() == method and r.full_url == url]

    fake = Keycloak()
    monkeypatch.setattr("urllib.request.urlopen", fake.urlopen)
    return fake


@pytest.fixture
def client():
    return KeycloakAdminClient("http://keycloak:8080", "chat", "user-service", "secret")


def test_split_display_name_puts_the_first_word_in_the_first_name():
    assert split_display_name("Anna Andersson") == ("Anna", "Andersson")
    assert split_display_name("  Anna   Maria  Andersson ") == ("Anna", "Maria  Andersson")
    assert split_display_name("Madonna") == ("Madonna", "")


def test_rename_sends_the_whole_user_back_with_new_first_and_last_name(keycloak, client):
    keycloak.routes[("GET", USER_URL)] = {"id": str(USER_ID), "email": "a@example.test", "firstName": "Old", "lastName": "Name"}
    keycloak.routes[("PUT", USER_URL)] = None

    client.rename_user(USER_ID, "Anna Andersson")

    (put,) = keycloak.sent("PUT", USER_URL)
    assert json.loads(put.data) == {
        "id": str(USER_ID),
        "email": "a@example.test",
        "firstName": "Anna",
        "lastName": "Andersson",
    }
    assert put.get_header("Authorization") == "Bearer service-token"


def test_the_service_token_is_fetched_once_and_reused(keycloak, client):
    keycloak.routes[("DELETE", USER_URL)] = None
    client.delete_user(USER_ID)
    client.delete_user(USER_ID)
    (token_request,) = keycloak.sent("POST", TOKEN_URL)
    assert b"grant_type=client_credentials" in token_request.data
    assert b"client_id=user-service" in token_request.data


def test_deleting_a_user_that_is_already_gone_is_fine(keycloak, client):
    keycloak.routes[("DELETE", USER_URL)] = 404
    client.delete_user(USER_ID)


def test_other_failures_are_raised(keycloak, client):
    keycloak.routes[("DELETE", USER_URL)] = 500
    with pytest.raises(KeycloakError) as error:
        client.delete_user(USER_ID)
    assert error.value.status == 500


def test_a_missing_token_endpoint_is_not_mistaken_for_a_missing_user(keycloak, client):
    keycloak.routes[("POST", TOKEN_URL)] = 404
    with pytest.raises(KeycloakError):
        client.delete_user(USER_ID)


def test_an_unreachable_keycloak_is_a_keycloak_error(keycloak, client):
    keycloak.routes[("POST", TOKEN_URL)] = urllib.error.URLError("connection refused")
    with pytest.raises(KeycloakError):
        client.rename_user(USER_ID, "Anna Andersson")


def test_a_rejected_token_is_fetched_again_next_time(keycloak, client):
    keycloak.routes[("DELETE", USER_URL)] = 401
    with pytest.raises(KeycloakError):
        client.delete_user(USER_ID)
    keycloak.routes[("DELETE", USER_URL)] = None
    client.delete_user(USER_ID)
    assert len(keycloak.sent("POST", TOKEN_URL)) == 2


def test_the_client_needs_all_four_settings_or_none():
    base = {
        "KEYCLOAK_BASE_URL": "http://keycloak:8080",
        "KEYCLOAK_REALM": "chat",
        "KEYCLOAK_ADMIN_CLIENT_ID": "user-service",
        "KEYCLOAK_ADMIN_CLIENT_SECRET": "secret",
    }
    assert _keycloak_admin_client({key: "" for key in base}) is None
    assert isinstance(_keycloak_admin_client(base), KeycloakAdminClient)
    with pytest.raises(RuntimeError):
        _keycloak_admin_client({**base, "KEYCLOAK_ADMIN_CLIENT_SECRET": ""})
