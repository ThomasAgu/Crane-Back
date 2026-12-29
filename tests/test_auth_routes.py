"""Login, registration, Google and token validation over HTTP."""
import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import jwt
import pytest
from fastapi import HTTPException

from api.db.crud import user_crud
from api.routes import auth_routes
from api.services.permissions import auth_service

ANA = {"email": "ana@example.com", "password": "clave-123"}


def google(monkeypatch, data=None, status=200, error=None):
    response = SimpleNamespace(status_code=status, json=lambda: data)
    client = SimpleNamespace(get=AsyncMock(return_value=response, side_effect=error))
    monkeypatch.setattr(auth_routes, "http_client", client)


def bearer(**payload):
    payload.setdefault("exp", datetime.now(timezone.utc) + timedelta(minutes=5))
    return {"Authorization": "Bearer " + jwt.encode(payload, auth_service.JWT_SECRET)}


def test_register_then_login(db, call):
    registered = call("POST", "/auth/register", json={**ANA, "full_name": "Ana"})
    assert registered.status_code == 200
    token = call("POST", "/auth/login", json=ANA).json()
    assert token["token_type"] == "bearer"
    headers = {"Authorization": f"Bearer {token['access_token']}"}
    assert call("GET", "/notifications/", headers).status_code == 200
    repeated = call("POST", "/auth/register", json={**ANA, "full_name": "Otra"})
    assert (repeated.status_code, repeated.json()["detail"]) == (400, "Email already registered")


def test_login_errors(db, call):
    call("POST", "/auth/register", json={**ANA, "full_name": "Ana"})
    assert call("POST", "/auth/login", json={**ANA, "password": "otra"}).status_code == 401
    assert call("POST", "/auth/login", json={**ANA, "email": "x@example.com"}).status_code == 401
    assert call("POST", "/auth/login", json={"email": ANA["email"]}).status_code == 422
    user_crud.disable_user(db, user_crud.get_by_email(db, ANA["email"]).id)
    assert call("POST", "/auth/login", json=ANA).status_code == 403


def test_google_login_registers_once(db, call, monkeypatch):
    google(monkeypatch, {"aud": auth_routes.GOOGLE_CLIENT_ID, "email": ANA["email"]})
    for _ in range(2):
        assert call("POST", "/auth/google", json={"access_token": "t"}).status_code == 200
    users = user_crud.get_all(db)
    assert [(user.email, user.full_name) for user in users] == [(ANA["email"], "ana")]
    user_crud.disable_user(db, users[0].id)
    assert call("POST", "/auth/google", json={"access_token": "t"}).status_code == 403


@pytest.mark.parametrize("options,status", [
    ({"status": 400}, 401),
    ({"error": RuntimeError("sin red")}, 401),
    ({"data": {"aud": "otra-app", "email": "ana@example.com"}}, 401),
    ({"data": {"aud": "test-google-client"}}, 400),
])
def test_google_login_rejects_untrusted_answers(db, call, monkeypatch, options, status):
    google(monkeypatch, **options)
    assert call("POST", "/auth/google", json={"access_token": "t"}).status_code == status
    assert user_crud.get_all(db) == []


def test_requests_need_a_valid_token_of_an_existing_user(db, make_user, call):
    user = make_user("ana")
    expired = datetime.now(timezone.utc) - timedelta(minutes=1)
    assert call("GET", "/apps/").status_code == 422
    for headers in (
        {"Authorization": "Bearer"},
        {"Authorization": "Bearer no-es-un-jwt"},
        bearer(user_id=user.id, exp=expired),
        bearer(user_id=999),
        bearer(),
    ):
        assert call("GET", "/notifications/", headers).status_code == 401
    assert call("GET", "/notifications/", bearer(user_id=user.id)).status_code == 200


def test_roles_written_in_the_token_are_ignored(db, make_user, call):
    user = make_user("ana")
    headers = bearer(user_id=user.id, roles=["ADMIN"])
    assert call("GET", "/users/", headers).status_code == 403


def test_stream_authentication(db, make_user, auth, policy):
    def verify(user, path="/api/v1/notifications/stream", headers=None):
        request = SimpleNamespace(url=SimpleNamespace(path=path), method="GET")
        header = (headers or auth(user))["Authorization"]
        return asyncio.run(auth_service.verify_jwt_for_stream(request, header))

    user = make_user("ana")
    assert verify(user) == user.id
    for options, status in (
        ({"path": "/api/v1/users/stream"}, 403),
        ({"headers": bearer(user_id=999)}, 401),
    ):
        with pytest.raises(HTTPException) as error:
            verify(user, **options)
        assert error.value.status_code == status
    user_crud.disable_user(db, user.id)
    with pytest.raises(HTTPException) as error:
        verify(user)
    assert error.value.status_code == 403
