"""Role permissions evaluated by a real OPA server that only exists during the tests."""
import asyncio
import os
import shutil
import socket
import subprocess
import time
from contextlib import contextmanager

import pytest
import requests
import yaml

from api.clients import opa_client
from api.db import models
from api.db.crud import role_crud
from api.db.schemas import RoleCreate
from api.services.permissions import auth_service
from api.services.permissions import policy_update_service
from conftest import REPOSITORY_ROOT, ROLE_PERMISSIONS

OPA = os.getenv("OPA_BIN") or shutil.which("opa")
ACTIONS = ("GET", "POST", "PUT", "PATCH", "DELETE")
OBJECTS = sorted({p["object"] for permissions in ROLE_PERMISSIONS.values() for p in permissions})

pytestmark = pytest.mark.skipif(
    not OPA and not os.getenv("CI"), reason="OPA is not installed; CI always runs these tests"
)


@contextmanager
def run_opa(*files):
    with socket.socket() as free:
        free.bind(("127.0.0.1", 0))
        port = free.getsockname()[1]
    url = f"http://127.0.0.1:{port}"
    process = subprocess.Popen(
        [OPA, "run", "--server", "--addr", f"127.0.0.1:{port}", *files],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    try:
        for _ in range(100):
            try:
                requests.get(f"{url}/health", timeout=1)
                break
            except requests.ConnectionError:
                time.sleep(0.1)
        yield url
    finally:
        process.terminate()
        process.wait(10)


@pytest.fixture
def opa_server(monkeypatch):
    with run_opa() as url:
        monkeypatch.setattr(opa_client, "OPA_SERVER_URL", url)
        yield url


def is_allowed(roles, action, name):
    return asyncio.run(auth_service.verify_permissions(roles, f"/api/v1/{name.lower()}/1", action))


@pytest.mark.parametrize("source", ["database", "file"])
def test_each_role_can_only_do_what_it_was_granted(db, opa_server, source):
    if source == "database":
        assert policy_update_service.update_opa_policies_from_db(db) is True
    else:
        path = REPOSITORY_ROOT / policy_update_service.OPA_RBAC_CONFIG_FILE
        assert opa_client.update_policies_file("rbac", str(path), force=True) is True

    for role, permissions in ROLE_PERMISSIONS.items():
        granted = {(p["action"], p["object"]) for p in permissions}
        for action in ACTIONS:
            for name in OBJECTS:
                expected = (action, name) in granted
                assert is_allowed([role], action, name) is expected, (role, action, name)


def test_several_roles_add_up_and_unknown_ones_grant_nothing(db, opa_server):
    policy_update_service.update_opa_policies_from_db(db)
    assert is_allowed(["USER", "ADMIN"], "GET", "APPS")
    assert is_allowed(["USER", "ADMIN"], "GET", "USERS")
    assert not is_allowed([], "GET", "APPS")
    assert not is_allowed(["INEXISTENTE"], "GET", "APPS")


def test_permission_changes_apply_after_the_policy_is_rebuilt(db, opa_server):
    policy_update_service.update_opa_policies_from_db(db)
    role = role_crud.create(db, RoleCreate(name="LECTOR"))
    permission = role_crud.get_permissions_for_role(db, role_crud.get_by_name(db, "ADMIN").id)[0]
    role_crud.assign_permission_to_role(db, role.id, permission.id)
    assert not is_allowed(["LECTOR"], permission.action, permission.object)
    policy_update_service.update_opa_policies_from_db(db)
    assert is_allowed(["LECTOR"], permission.action, permission.object)


def test_restarting_opa_keeps_the_applied_permissions_and_the_alert_rules(db, opa_server, isolated_files, monkeypatch):
    role = role_crud.create(db, RoleCreate(name="LECTOR"))
    user = role_crud.get_by_name(db, "USER")
    permission = role_crud.get_permissions_for_role(db, user.id)[0]
    role_crud.assign_permission_to_role(db, role.id, permission.id)
    db.query(models.RolePermission).filter_by(role_id=user.id, permission_id=permission.id).delete()
    db.commit()
    policy_update_service.update_opa_policies_from_db(db)

    rules = REPOSITORY_ROOT / "api/files/rules"
    compose = yaml.safe_load((rules / "docker-compose.yml").read_text(encoding="utf-8"))
    command = compose["services"]["opa"]["command"]
    files = [
        file.replace("/applied", str(isolated_files / "api/files/rules/applied")).replace("/policy", str(rules / "policy"))
        for file in command[command.index(":8181") + 1:]
    ]
    with run_opa(*files) as url:
        monkeypatch.setattr(opa_client, "OPA_SERVER_URL", url)
        assert is_allowed(["LECTOR"], permission.action, permission.object)
        assert not is_allowed(["USER"], permission.action, permission.object)
        assert opa_client.get_opa_raw_data("alert_rules")["result"]["service_down"]["firing"] == "start_app"
        assert policy_update_service.update_opa_policies_from_db(db) is True
        assert is_allowed(["LECTOR"], permission.action, permission.object)
