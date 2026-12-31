"""What the user reads when Docker fails."""
from unittest.mock import Mock

import pytest
from fastapi import HTTPException
from python_on_whales.exceptions import DockerException

from api.services.apps import app_lifecycle
from api.services.apps.app_problems import explain, stopped_service


def docker_error(stderr):
    return DockerException(["docker", "compose", "up"], 1, None, stderr.encode() if stderr is not None else None)


@pytest.mark.parametrize("output,message", [
    ("Error response from daemon: manifest for mysql:99 not found: manifest unknown", "La imagen 'mysql:99' no existe"),
    ("Error: pull access denied for v1.0, repository does not exist", "La imagen 'v1.0' no existe"),
    ("no matching manifest for linux/arm64/v8 in the manifest list", "(linux/arm64/v8)"),
    ("toomanyrequests: You have reached your pull rate limit", "límite de descargas"),
    ("Bind for 127.0.0.1:8080 failed: port is already allocated", "El puerto 8080 de la computadora"),
    ("ports are not available: exposing port TCP 127.0.0.1:80 -> 127.0.0.1:0", "El puerto 80 de la computadora"),
    ('exec: "nmp": executable file not found in $PATH', "El comando de inicio 'nmp' no existe"),
    ("write /x: no space left on device", "espacio en el disco"),
    ("primera\nalgo nuevo\n", "Docker respondió: primera algo nuevo"),
    ("", "no pudo completar"), (None, "no pudo completar"),
])
def test_known_errors_say_what_to_do(output, message):
    text = explain(docker_error(output))
    assert message in text
    assert "docker compose" not in text


def test_other_errors_keep_their_message():
    assert explain(RuntimeError("sin proxy")) == "sin proxy"
    assert explain(HTTPException(409, "No puede")) == "No puede"


def test_a_stopped_service_shows_its_last_logs():
    container = Mock()
    container.logs.return_value = "Error: falta POSTGRES_PASSWORD\n"
    assert "falta POSTGRES_PASSWORD" in stopped_service(container, "db", "restarting")
    for silent in ({"return_value": ""}, {"side_effect": RuntimeError}):
        container.logs.configure_mock(**silent)
        assert "comando de inicio" in stopped_service(container, "api", "exited")
        container.logs.side_effect = None


def test_failures_that_nobody_handled_are_explained(make_user, make_app, auth, call, monkeypatch):
    user = make_user("ana")

    async def fail(*_args):
        raise docker_error("Bind for 127.0.0.1:8080 failed: port is already allocated")

    monkeypatch.setattr(app_lifecycle, "start", fail)
    response = call("POST", f"/apps/{make_app(user).id}/start", auth(user))
    assert (response.status_code, "puerto 8080" in response.json()["detail"]) == (500, True)
