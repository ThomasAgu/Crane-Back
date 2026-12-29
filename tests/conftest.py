"""Shared fixtures. The environment is isolated before any `api` module is imported."""
import asyncio
import json
import os
import tempfile
from pathlib import Path
from unittest.mock import Mock, patch

REPOSITORY_ROOT = Path(__file__).resolve().parent.parent
UNREACHABLE = "127.0.0.1:1"
os.environ.update({
    "PYTHONPATH": str(REPOSITORY_ROOT),
    "JWT_SECRET": "test-secret-with-at-least-32-characters",
    "JWT_ALGORITHM": "HS256",
    "JWT_EXPIRATION_TIME_MINUTES": "480",
    "GOOGLE_CLIENT_ID": "test-google-client",
    "ADMIN_EMAIL": "",
    "ADMIN_PASSWORD": "",
    "DOCKER_HOST": f"tcp://{UNREACHABLE}",
    "PROMETHEUS_URL": f"http://{UNREACHABLE}",
    "OPA_SERVER_URL": f"http://{UNREACHABLE}",
    "ALERTMANAGER_API_URL": f"http://{UNREACHABLE}/api/v2/alerts",
})

import httpx
import pytest
import requests

from api.config import constants

DATABASE_DIRECTORY = tempfile.TemporaryDirectory(prefix="crane-tests-", ignore_cleanup_errors=True)
DATABASE_FILE = Path(DATABASE_DIRECTORY.name, "test.db")
constants.SQLITE_FILE = f"sqlite:///{DATABASE_FILE.as_posix()}"

from api.db import database, models
from api.db.crud import permission_crud
from api.services.permissions import auth_service
from api.services.alerts import prometheus_sync_service
from api.services.permissions.rbac_policy_service import parse_role_permissions_from_rego

AsyncClient = httpx.AsyncClient
RULES_DIRECTORY = Path(prometheus_sync_service.RULES_DIR).resolve()
ROLE_PERMISSIONS = parse_role_permissions_from_rego(
    str(REPOSITORY_ROOT / constants.OPA_RBAC_CONFIG_FILE)
)


@pytest.fixture(autouse=True)
def isolated_files(tmp_path, monkeypatch):
    """Generated files use relative paths, so every test runs from its own directory."""
    monkeypatch.chdir(tmp_path)
    rules = tmp_path / "rules"
    monkeypatch.setattr(prometheus_sync_service, "RULES_DIR", str(rules))
    monkeypatch.setattr(
        prometheus_sync_service, "CUSTOM_ALERTS_FILE", str(rules / "custom_alerts.yml")
    )
    monkeypatch.setattr(
        prometheus_sync_service.requests, "post", Mock(side_effect=requests.ConnectionError)
    )
    return tmp_path


@pytest.fixture(scope="session")
def initial_database():
    """Temporary database with the roles, permissions and actions CRANE starts with."""
    models.Base.metadata.create_all(database.engine)
    with database.SessionLocal() as session:
        permission_crud.populate_roles_and_permissions(session, ROLE_PERMISSIONS)
        actions = json.loads(
            (REPOSITORY_ROOT / "api/files/firing_actions.json").read_text(encoding="utf-8")
        )
        session.add_all(models.Action(**action) for action in actions)
        session.commit()
    database.engine.dispose()
    return DATABASE_FILE.read_bytes()


@pytest.fixture
def db(initial_database):
    database.engine.dispose()
    DATABASE_FILE.write_bytes(initial_database)
    with database.SessionLocal() as session:
        yield session
    database.engine.dispose()


@pytest.fixture
def make_user(db):
    def create(name, *roles, is_active=True):
        user = models.User(
            email=f"{name}@example.com",
            full_name=name,
            password="hash-secreto",
            is_active=is_active,
        )
        db.add(user)
        db.flush()
        for role in roles or ("USER",):
            role_id = db.query(models.Role.id).filter_by(name=role).scalar()
            db.add(models.UserRole(user_id=user.id, role_id=role_id))
        db.commit()
        return user

    return create


@pytest.fixture
def make_app(db):
    def create(user, name="demo", **values):
        services = values.pop("services", [{"name": "api", "image": "node"}])
        app = models.App(
            name=name,
            user_id=user.id,
            services=json.dumps(services),
            hosts="[]",
            environment="{}",
            **values,
        )
        db.add(app)
        db.commit()
        return app

    return create


@pytest.fixture
def auth(db):
    def headers(user):
        token = auth_service.create_token_response(db, user)["access_token"]
        return {"Authorization": f"Bearer {token}"}

    return headers


@pytest.fixture
def policy(db, monkeypatch):
    """Stand-in for the OPA server that answers from the permissions in the database."""
    def check(_policy_name, _rule_name, input_data):
        request = input_data["input"]
        with database.SessionLocal() as session:
            allowed = (
                session.query(models.Permission.id)
                .join(models.RolePermission, models.RolePermission.permission_id == models.Permission.id)
                .join(models.Role, models.Role.id == models.RolePermission.role_id)
                .filter(
                    models.Role.name.in_(request["roles"]),
                    models.Permission.action == request["action"],
                    models.Permission.object == request["object"],
                )
                .first()
            )
        return {"result": allowed is not None}

    monkeypatch.setattr(auth_service, "check_policy", check)


@pytest.fixture(scope="session")
def api_app():
    with patch("api.clients.docker_client.verify_docker_daemon", return_value=True):
        import main
    return main.app


@pytest.fixture
def call(api_app, policy):
    """Send a request to the API in process, without running its startup event."""
    def request(method, path, headers=None, **options):
        async def send():
            transport = httpx.ASGITransport(app=api_app)
            async with AsyncClient(
                transport=transport, base_url="http://test", follow_redirects=True
            ) as client:
                return await client.request(method, f"/api/v1{path}", headers=headers, **options)

        return asyncio.run(send())

    return request
