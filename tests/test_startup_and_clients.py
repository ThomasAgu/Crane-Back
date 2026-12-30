"""Application startup and the clients for Docker, OPA and Prometheus."""
import asyncio
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import yaml
from fastapi import HTTPException

from api.clients import docker_client, email_client, opa_client
from api.config import constants
from api.db import database, models
from api.services.alerts import alertmanager_access, prometheus_sync_service
from api.services.permissions import rbac_policy_service
from conftest import DATABASE_FILE, REPOSITORY_ROOT, RULES_DIRECTORY


def test_the_suite_is_isolated():
    assert Path.cwd() != REPOSITORY_ROOT
    assert database.engine.url.database == DATABASE_FILE.as_posix()
    assert REPOSITORY_ROOT not in DATABASE_FILE.parents
    client = asyncio.run(docker_client.get_docker_client("GLOBAL"))
    with pytest.raises(Exception):
        client.container.list()


def test_startup_prepares_the_database(db, api_app, monkeypatch, isolated_files):
    import main

    monkeypatch.chdir(REPOSITORY_ROOT)
    load_data, load_policies, reload = Mock(), Mock(), Mock()
    monkeypatch.setattr(main, "update_or_create_opa_data", load_data)
    monkeypatch.setattr(main, "update_opa_policies_from_db", load_policies)
    monkeypatch.setattr(prometheus_sync_service, "trigger_prometheus_reload", reload)
    key = isolated_files / "api_key"
    monkeypatch.setattr(alertmanager_access, "ALERTMANAGER_KEY_FILE", str(key))
    post = Mock()
    monkeypatch.setattr(alertmanager_access.requests, "post", post)
    monkeypatch.setattr(main, "ADMIN_EMAIL", "admin@example.com")
    monkeypatch.setattr(main, "ADMIN_PASSWORD", "clave-123")
    roles = db.query(models.Role).count()
    for _ in range(2):
        asyncio.run(main.startup_event())
    assert db.query(models.User).one().email == "admin@example.com"
    assert db.query(models.Role).count() == roles
    scenarios = [scenario.name for scenario in db.query(models.Scenario)]
    assert scenarios and len(scenarios) == len(set(scenarios))
    assert load_data.call_args.args[1] == constants.OPA_ALERT_RULES_CONFIG_NAME
    assert load_policies.call_count == reload.call_count == 2
    assert key.read_text()
    assert post.call_args.args == ("http://127.0.0.1:1/-/reload",)


class TestEmail:
    @pytest.fixture
    def smtp(self, monkeypatch):
        servers = Mock()
        monkeypatch.setattr(email_client, "smtplib", servers)
        for name, value in {"SMTP_HOST": "mail", "SMTP_PORT": 587, "SMTP_USER": "crane", "SMTP_PASSWORD": "clave", "SMTP_FROM": "crane@example.com"}.items():
            monkeypatch.setattr(email_client, name, value)
        for kind in (servers.SMTP, servers.SMTP_SSL):
            kind.return_value.__enter__ = lambda server: server
            kind.return_value.__exit__ = Mock(return_value=False)
        return servers

    def test_is_encrypted_before_the_password(self, smtp):
        email_client.send_email("ana@example.com", "Alerta\nBcc: otro@example.com", "Hola")
        server = smtp.SMTP.return_value
        assert [call[0] for call in server.method_calls] == ["starttls", "login", "send_message"]
        message = server.send_message.call_args.args[0]
        assert (message["To"], message["Bcc"]) == ("ana@example.com", None)
        assert message["Subject"] == "Alerta Bcc: otro@example.com"
        assert message.get_content().strip() == "Hola"

    def test_port_465_is_encrypted_from_the_start(self, smtp, monkeypatch):
        monkeypatch.setattr(email_client, "SMTP_PORT", 465)
        email_client.send_email("ana@example.com", "Alerta", "Hola")
        smtp.SMTP.assert_not_called()
        assert [call[0] for call in smtp.SMTP_SSL.return_value.method_calls] == ["login", "send_message"]

    def test_is_optional(self, smtp, monkeypatch):
        assert email_client.email_is_configured()
        monkeypatch.setattr(email_client, "SMTP_HOST", None)
        assert not email_client.email_is_configured()


class TestDockerClient:
    def test_uses_the_compose_files_of_the_project(self, isolated_files, monkeypatch):
        directory = isolated_files / constants.TEMP_FILES_PATH / "demo-1"
        directory.mkdir(parents=True)
        (directory / "docker-compose.yml").write_text("services: {}")
        client = Mock()
        monkeypatch.setattr(docker_client, "DockerClient", client)
        asyncio.run(docker_client.get_docker_client("demo-1"))
        [path] = client.call_args.kwargs["compose_files"]
        assert Path(path) == directory / "docker-compose.yml"

    @pytest.mark.parametrize("system", ["Windows", "Darwin", "Linux"])
    def test_detects_whether_docker_is_running(self, monkeypatch, system):
        monkeypatch.setattr(docker_client.platform, "system", lambda: system)
        check = Mock(return_value=b"Server: Docker")
        monkeypatch.setattr(docker_client.subprocess, "check_output", check)
        assert docker_client.docker_running() is True
        check.side_effect = subprocess.CalledProcessError(1, "docker")
        assert docker_client.docker_running() is False

    def test_client_without_server_or_unknown_system(self, monkeypatch):
        monkeypatch.setattr(docker_client.subprocess, "check_output", Mock(return_value=b"Client:"))
        for system in ("Windows", "Otro"):
            monkeypatch.setattr(docker_client.platform, "system", lambda name=system: name)
            monkeypatch.setattr(
                docker_client.subprocess, "check_output",
                Mock(return_value=b"Client:", side_effect=None if system == "Windows"
                     else subprocess.CalledProcessError(1, "docker")),
            )
            assert docker_client.docker_running() is False


class TestOpaClient:
    @pytest.fixture
    def server(self, monkeypatch):
        client = Mock()
        client.check_connection.return_value = "Yes I'm here :)"
        client.get_policies_list.return_value = ["rbac"]
        monkeypatch.setattr(opa_client, "OpaClient", Mock(return_value=client))
        return client

    def test_connection_settings(self, server, monkeypatch):
        for url, port, ssl in (
            ("http://opa:8181", 8181, False), ("http://opa", 8181, False), ("https://opa", 443, True),
        ):
            monkeypatch.setattr(opa_client, "OPA_SERVER_URL", url)
            opa_client.get_opa_client()
            settings = opa_client.OpaClient.call_args.kwargs
            assert (settings["port"], settings["ssl"]) == (port, ssl)
        monkeypatch.setattr(opa_client, "OPA_SERVER_URL", "opa")
        with pytest.raises(ValueError):
            opa_client.get_opa_client()

    def test_server_not_running(self, server):
        server.check_connection.return_value = "No"
        with pytest.raises(HTTPException) as error:
            opa_client.get_opa_raw_data("d")
        assert error.value.status_code == 404

    def test_missing_decisions_are_never_an_approval(self, server):
        server.check_policy_rule.return_value = {"result": False}
        assert opa_client.check_policy("rbac.authz", "allow", {}) == {"result": False}
        server.check_policy_rule.return_value = {}
        with pytest.raises(HTTPException):
            opa_client.check_policy("rbac.authz", "allow", {})

    def test_policy_files(self, server):
        assert opa_client.update_policies_file("rbac", "x.rego", force=True) is True
        server.delete_opa_policy.assert_called_once_with("rbac")
        with pytest.raises(HTTPException):
            opa_client.update_policies_file("otra", "x.rego")

    def test_remaining_operations_are_forwarded(self, server):
        assert opa_client.update_or_create_opa_data({}, "d") is True
        opa_client.get_opa_raw_data("d")
        server.get_opa_raw_data.assert_called_once_with("d")


class TestPrometheusSync:
    def test_rules_are_written_where_prometheus_reads_them(self):
        assert RULES_DIRECTORY == REPOSITORY_ROOT / constants.MONITORING_FILES_PATH / "rules"

    def test_writes_every_alert(self, db, make_user, make_app, isolated_files):
        app = make_app(make_user("ana"))
        sync = prometheus_sync_service.sync_alerts_to_prometheus
        assert asyncio.run(sync(db)) is True
        file = isolated_files / "rules/custom_alerts.yml"
        assert yaml.safe_load(file.read_text())["groups"][0]["rules"] == []
        db.add(models.CustomAlert(
            app_id=app.id, alert="Caida", expr="up == 0", for_time="1m",
            severity="critical", summary="s", description="d",
        ))
        db.commit()
        assert asyncio.run(sync(db)) is True
        [rule] = yaml.safe_load(file.read_text())["groups"][0]["rules"]
        assert rule["labels"] == {"severity": "critical", "app_id": str(app.id), "job": "demo"}

    def test_failures_do_not_raise(self, monkeypatch):
        broken = SimpleNamespace(query=Mock(side_effect=RuntimeError("base bloqueada")))
        assert asyncio.run(prometheus_sync_service.sync_alerts_to_prometheus(broken)) is False
        assert prometheus_sync_service.trigger_prometheus_reload() is False
        for status, expected in ((200, True), (500, False)):
            answer = Mock(return_value=SimpleNamespace(status_code=status))
            monkeypatch.setattr(prometheus_sync_service.requests, "post", answer)
            assert prometheus_sync_service.trigger_prometheus_reload() is expected


@pytest.mark.parametrize("content", ["package x\n", 'role_permissions := {"A": [}\n'])
def test_invalid_permission_files_are_rejected(tmp_path, content):
    path = tmp_path / "rbac.rego"
    path.write_text(content)
    with pytest.raises(ValueError):
        rbac_policy_service.parse_role_permissions_from_rego(str(path))
