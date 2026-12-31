"""App life cycle against a simulated Docker, including what is left behind after a failure."""
import asyncio
import json
from datetime import datetime, timedelta, timezone
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import yaml
from fastapi import HTTPException

from api.db import models
from api.schemas.app import App
from api.services.alerts.prometheus_sync_service import sync_alerts_to_prometheus
from api.services.apps import app_deployment, app_lifecycle, app_queries, app_runtime, app_validation, startup_check
ALERT = {
    "alert": "Caida", "expr": "up == 0", "for_time": "1m",
    "severity": "critical", "summary": "s", "description": "d",
}


def container(name, service, **values):
    state = SimpleNamespace(
        status=values.get("status", "running"),
        health=SimpleNamespace(status=values["health"]) if "health" in values else None,
        started_at=values.get("started_at"),
    )
    networks = values.get("networks", ["demo_crane-net"])
    return SimpleNamespace(
        name=name,
        config=SimpleNamespace(labels={"com.docker.compose.service": service} if service else {}),
        state=state,
        network_settings=SimpleNamespace(
            networks={network: SimpleNamespace(ip_address="172.20.0.5") for network in networks},
            ports=values.get("ports", {}),
        ),
        mounts=[
            SimpleNamespace(type=values.get("mount_type", "volume"), destination=target)
            for target in values.get("mounts", [])
        ],
    )


def proxy(**values):
    return container(values.pop("name", "demo-1-traefik-proxy-1"), "traefik-proxy", **{
        "networks": ["demo_crane-net", "crane-prometheus-net"],
        "ports": {"80/tcp": [{"HostPort": "50080"}]},
        "mounts": ["/var/run/docker.sock"],
        **values,
    })


def web(**values):
    return container("demo-1-web-1", "web", **values)


def app_data(name="demo", **values):
    values.setdefault("services", [{"name": "web", "image": "nginx"}])
    return App(name=name, **values)


@pytest.fixture
def docker(monkeypatch):
    """Docker client shared by every project, with a healthy app by default."""
    client = SimpleNamespace(
        compose=Mock(), ps=Mock(return_value=[proxy()]), stats=Mock(return_value=[])
    )
    client.compose.ps.return_value = [web(), proxy()]
    client.projects = []

    async def get_client(name):
        client.projects.append(name)
        return client

    for module in (app_deployment, app_queries):
        monkeypatch.setattr(module, "get_docker_client", get_client)
    monkeypatch.setattr(startup_check, "STARTUP_CHECK_TIMEOUT_SECONDS", 0)
    monkeypatch.setattr(
        app_runtime, "docker", SimpleNamespace(container=Mock(list=Mock(return_value=[])))
    )
    return client


@pytest.fixture
def user(make_user):
    return make_user("ana")


def run(coroutine):
    return asyncio.run(coroutine)


def scraped_jobs(directory):
    path = directory / "api/files/monitoring/prometheus/scrape/apps.yml"
    if not path.exists():
        return {}
    jobs = yaml.safe_load(path.read_text(encoding="utf-8"))["scrape_configs"]
    return {job["job_name"]: job["static_configs"][0]["targets"] for job in jobs}


def feedback(db, app_id):
    db.expire_all()
    return [(m.status, m.message) for m in db.query(models.AppLogMessage).filter_by(app_id=app_id)]


class TestStartupCheck:
    def check(self, docker, containers, **service):
        docker.compose.ps.return_value = containers
        app = app_data(services=[{"name": "web", "image": "nginx", **service}])
        return " ".join(startup_check.check_app_startup(docker, app))

    def test_healthy_app_with_everything_configured(self, docker):
        healthy = web(
            health="healthy",
            networks=["demo_crane-net", "demo_red_a"],
            ports={"80/tcp": [{"HostPort": "8080"}], "53/udp": None, "90/tcp": None, "91/tcp": None},
            mounts=["/data/"],
        )
        assert self.check(
            docker, [healthy, proxy(health="healthy")],
            networks=[{"name": "red a"}],
            ports=["8080:80", "53/udp", "90-91"],
            volumes=[{"path": "datos:/data:ro"}],
        ) == ""

    @pytest.mark.parametrize("values,message", [
        ({"status": "exited"}, "(exited)"),
        ({"health": "starting"}, "healthcheck is starting"),
        ({"health": "unhealthy"}, "healthcheck status is 'unhealthy'"),
        ({"networks": []}, "not connected to network 'crane-net'"),
        ({}, "missing configured port(s) 80/tcp"),
        ({"ports": {"80/tcp": None}}, "does not publish configured host port 8080"),
        ({"ports": {"80/tcp": [{"HostPort": "8081"}]}}, "does not publish configured host port 8080"),
        ({"ports": {"80/tcp": [{"HostPort": "8080"}]}}, "missing configured volume target '/data'"),
    ])
    def test_service_problems(self, docker, values, message):
        errors = self.check(
            docker, [web(**values), proxy()], ports=["8080:80"], volumes=[{"path": "datos:/data"}]
        )
        assert message in errors

    @pytest.mark.parametrize("values,message", [
        ({"status": "restarting"}, "is restarting"),
        ({"health": "starting"}, "healthcheck is starting"),
        ({"health": "unhealthy"}, "healthcheck status is 'unhealthy'"),
        ({"networks": ["demo_crane-net"]}, "to network 'prometheus-net'"),
        ({"ports": {}}, "missing port 80"),
        ({"ports": {"80/tcp": None}}, "does not publish port 80"),
        ({"mounts": []}, "missing the Docker socket"),
    ])
    def test_proxy_problems(self, docker, values, message):
        assert message in self.check(docker, [web(), proxy(**values)])

    def test_missing_containers_time_out(self, docker):
        errors = self.check(docker, [])
        assert "'web' has 0 container(s); expected 1" in errors
        assert "proxy container was not found" in errors
        assert "no terminó de iniciar en 0 segundos" in errors

    def test_waits_until_the_containers_are_ready(self, docker, monkeypatch):
        sleep = Mock()
        monkeypatch.setattr(startup_check, "STARTUP_CHECK_TIMEOUT_SECONDS", 30)
        monkeypatch.setattr(startup_check.time, "sleep", sleep)
        docker.compose.ps.side_effect = [[], [web(status="created"), proxy()], [web(), proxy()]]
        assert startup_check.check_app_startup(docker, app_data()) == []
        assert sleep.call_count == 2

    def test_a_container_has_to_stay_running(self, docker, monkeypatch):
        now = datetime.now(timezone.utc)
        assert "se reinicia" in self.check(docker, [web(started_at=now), proxy()])
        assert self.check(docker, [web(started_at=now - timedelta(seconds=10)), proxy()]) == ""
        monkeypatch.setattr(startup_check, "STARTUP_CHECK_TIMEOUT_SECONDS", 30)
        monkeypatch.setattr(startup_check, "STABLE_AFTER_SECONDS", 0.05)
        monkeypatch.setattr(startup_check.time, "sleep", Mock(side_effect=lambda _seconds: Event().wait(0.1)))
        assert self.check(docker, [web(started_at=now), proxy()]) == ""

    def test_containers_without_labels_are_matched_by_name(self, docker):
        unlabelled = container("demo-1-web-1", None)
        assert self.check(docker, [unlabelled, container("otro", None), proxy()]) == ""


class TestValidation:
    @pytest.mark.parametrize("values,message", [
        ({"name": " "}, "nombre de la aplicación es obligatorio"),
        ({"services": []}, "al menos un servicio"),
        ({"services": [{"name": "a b", "image": "x"}]}, "solo puede contener"),
        ({"services": [{"name": "a", "image": "x"}] * 2}, "está repetido"),
        ({"services": [{"name": "a", "image": " "}]}, "debe tener una imagen"),
        ({"services": [{"name": "a", "image": "x", "restart_policy": "nunca"}]}, "política de reinicio"),
        ({"services": [{"name": "a", "image": "x", "volumes": [{"path": "a:b"}]}]}, "ruta de contenedor"),
        ({"services": [{"name": "a", "image": "x", "networks": [{"name": "a b"}]}]}, "nombre inválido"),
        ({"services": [{"name": "a", "image": "x", "networks": [{"name": "r"}] * 2}]}, "está repetida"),
        ({"services": [{"name": "a", "image": "x", "networks": [{"name": "prometheus-net"}]}]}, "es de CRANE"),
        ({"services": [{"name": "a", "image": "x", "ports": ["8080:80"]}], "current_scale": 2, "max_scale": 2}, "puerto fijo 8080"),
        ({"min_scale": 2, "current_scale": 1, "max_scale": 3}, "mínima no puede ser mayor que la escala actual"),
        ({"current_scale": 3, "max_scale": 2}, "actual no puede ser mayor"),
        ({"min_scale": 3, "current_scale": 3, "max_scale": 2}, "mínima no puede ser mayor que la escala máxima"),
    ])
    def test_invalid_apps_never_reach_docker(self, db, user, docker, values, message):
        with pytest.raises(HTTPException) as error:
            run(app_deployment.create(db, app_data(**values), user.id))
        assert error.value.status_code == 422
        assert message in error.value.detail
        assert db.query(models.App).count() == 0
        docker.compose.up.assert_not_called()


    @pytest.mark.parametrize("path", [
        "/srv/datos:/data", "../../../../..:/data", "~:/data", "$HOME:/data", "datos:/data", ":/data",
        "/var/run/docker.sock:/var/run/docker.sock",
    ])
    def test_apps_cannot_mount_the_computer(self, db, user, docker, path):
        data = app_data(services=[{"name": "web", "image": "nginx", "volumes": [{"path": path}]}])
        for template in (False, True):
            data.is_template = template
            with pytest.raises(HTTPException) as error:
                run(app_deployment.create(db, data, user.id))
            assert error.value.status_code == 422
            assert f"'{path}'" in error.value.detail
        assert db.query(models.App).count() == 0

    @pytest.mark.parametrize("path", ["/data", "/:/data"])
    def test_apps_can_have_their_own_volumes(self, path):
        app_validation.validate_app_configuration(
            app_data(services=[{"name": "web", "image": "nginx", "volumes": [{"path": path}]}])
        )


    @pytest.mark.parametrize("port,can_scale", [
        ("80", True), ("0:80", True), ("8080-8090:80", True), ("90-91", True), ("127.0.0.1::80", True),
        ("8080:80", False), ("8080-8081:80-81", False), ("0.0.0.0:8080:80/tcp", False),
    ])
    def test_ports_that_allow_several_replicas(self, port, can_scale):
        services = app_data(services=[{"name": "web", "image": "nginx", "ports": ["53", port]}]).services
        assert (app_validation.fixed_port_problem(services) is None) is can_scale


class TestCreate:
    def test_deploys_the_app(self, db, user, docker, isolated_files):
        app = run(app_deployment.create(db, app_data(alerts=[ALERT]), user.id))
        name = f"demo-{app.id}"
        docker.compose.build.assert_called_once_with()
        docker.compose.up.assert_called_once_with(detach=True, quiet=True)
        docker.compose.down.assert_not_called()
        assert docker.projects == [name]
        assert scraped_jobs(isolated_files) == {name: ["172.20.0.5:8080"]}
        assert app.operation_feedback[0]["status"] == "success"
        assert json.loads(app.hosts) == [f"{name}-web.docker.localhost"]
        assert db.query(models.CustomAlert).one().app_id == app.id
        rules = yaml.safe_load((isolated_files / "rules/custom_alerts.yml").read_text())
        assert rules["groups"][0]["rules"][0]["alert"] == "Caida"

    def test_starts_the_requested_replicas(self, db, user, docker):
        docker.compose.ps.return_value = [web(), web(), proxy()]
        run(app_deployment.create(db, app_data(current_scale=2, max_scale=2), user.id))
        docker.compose.up.assert_called_with(detach=True, quiet=True, scales={"web": 2})

    def test_templates_are_saved_without_deploying(self, db, user, docker):
        app = run(app_deployment.create(db, app_data(is_template=True, alerts=[ALERT]), user.id))
        assert app.is_template
        assert db.query(models.CustomAlert).count() == 1
        docker.compose.up.assert_not_called()

    def test_template_with_an_invalid_alert_is_not_saved(self, db, user, docker):
        invalid = {**ALERT, "firing_action": "no_existe"}
        with pytest.raises(HTTPException):
            run(app_deployment.create(db, app_data(is_template=True, alerts=[invalid]), user.id))
        assert db.query(models.App).count() == 0

    @pytest.mark.parametrize("step,containers_removed", [
        ("build", False), ("up", True), ("check", True),
    ])
    def test_failures_are_recorded_and_cleaned_up(
        self, db, user, docker, isolated_files, step, containers_removed
    ):
        if step == "check":
            docker.compose.ps.return_value = [web(status="exited"), proxy()]
        else:
            getattr(docker.compose, step).side_effect = RuntimeError(f"falló {step}")
        with pytest.raises(HTTPException) as error:
            run(app_deployment.create(db, app_data(), user.id))
        assert error.value.status_code == 422
        expected = "(exited)" if step == "check" else f"falló {step}"
        assert expected in error.value.detail
        if containers_removed:
            docker.compose.down.assert_called_once_with(volumes=True)
        else:
            docker.compose.down.assert_not_called()
        app = db.query(models.App).one()
        [(status, message)] = feedback(db, app.id)
        assert status == "error" and expected in message
        assert scraped_jobs(isolated_files) == {}

    def test_a_failed_cleanup_keeps_the_original_error(self, db, user, docker):
        docker.compose.up.side_effect = RuntimeError("puerto ocupado")
        docker.compose.down.side_effect = RuntimeError("sin docker")
        with pytest.raises(HTTPException) as error:
            run(app_deployment.create(db, app_data(), user.id))
        assert "puerto ocupado" in error.value.detail


class TestUpdate:
    @pytest.fixture
    def app(self, db, user, docker):
        app = run(app_deployment.create(db, app_data(alerts=[ALERT]), user.id))
        docker.compose.reset_mock()
        docker.projects.clear()
        return app

    def update(self, db, app, user, data):
        return run(app_deployment.update(db, str(app.id), data, user.id))

    def test_redeploys_with_the_new_configuration(self, db, user, app, docker):
        services = [{"name": "web", "image": "nginx:2"}]
        data = app_data(services=services, environment={"MODO": "x"})
        result = self.update(db, app, user, data)
        assert result["message"] == "App demo updated"
        assert result["operation_feedback"][0]["status"] == "success"
        docker.compose.up.assert_called_once_with(detach=True, quiet=True, remove_orphans=True)
        db.refresh(app)
        assert json.loads(app.services)[0]["image"] == "nginx:2"
        assert json.loads(app.environment) == {"MODO": "x"}
        assert db.query(models.CustomAlert).count() == 1

    def test_renaming_removes_the_old_project(self, db, user, app, docker, isolated_files):
        self.update(db, app, user, app_data("nueva"))
        assert docker.projects == [f"nueva-{app.id}", f"demo-{app.id}"]
        docker.compose.down.assert_called_once_with()
        assert set(scraped_jobs(isolated_files)) == {f"nueva-{app.id}"}

    def test_scales_to_the_requested_replicas(self, db, user, app, docker):
        docker.compose.ps.return_value = [web(), web(), proxy()]
        self.update(db, app, user, app_data(current_scale=2, max_scale=2))
        docker.compose.up.assert_called_with(detach=True, quiet=True, remove_orphans=True, scales={"web": 2})

    def test_becoming_a_template_stops_the_app(self, db, user, app, docker, isolated_files):
        self.update(db, app, user, app_data(is_template=True))
        docker.compose.down.assert_called_once_with()
        docker.compose.up.assert_not_called()
        assert scraped_jobs(isolated_files) == {}
        assert feedback(db, app.id) == []

    def test_alerts_are_added_changed_and_removed(self, db, user, app):
        changed = {**ALERT, "severity": "warning", "firing_action": "stop_app",
                   "resolved_action": "start_app", "overrides_global_alert": "global"}
        added = {**ALERT, "alert": "Lenta"}
        self.update(db, app, user, app_data(alerts=[changed, added]))
        alerts = {alert.alert: alert for alert in db.query(models.CustomAlert)}
        assert set(alerts) == {"Caida", "Lenta"}
        assert alerts["Caida"].severity == "warning"
        assert alerts["Caida"].app_policies[0].firing_action == "stop_app"
        self.update(db, app, user, app_data(alerts=[added]))
        assert [alert.alert for alert in db.query(models.CustomAlert)] == ["Lenta"]
        assert db.query(models.AppPolicy).count() == 1

    def test_rejected_changes(self, db, user, app, make_user, make_app, docker):
        make_app(user, "ocupada")
        for data, owner, status in (
            (app_data("ocupada"), user, 400),
            (app_data(alerts=[ALERT, ALERT]), user, 422),
            (app_data(), make_user("otro"), 404),
        ):
            with pytest.raises(HTTPException) as error:
                self.update(db, app, owner, data)
            assert error.value.status_code == status
        docker.compose.up.assert_not_called()

    def test_failed_redeploy_keeps_the_saved_configuration(self, db, user, app, docker):
        docker.compose.up.side_effect = RuntimeError("imagen inexistente")
        with pytest.raises(HTTPException) as error:
            self.update(db, app, user, app_data(services=[{"name": "web", "image": "mala"}]))
        assert error.value.status_code == 422
        [(status, message)] = feedback(db, app.id)
        assert status == "error" and "imagen inexistente" in message
        assert json.loads(app.services)[0]["image"] == "nginx"

    def test_failed_startup_check_is_reported(self, db, user, app, docker):
        docker.compose.ps.return_value = [web(status="exited"), proxy()]
        with pytest.raises(HTTPException) as error:
            self.update(db, app, user, app_data())
        assert "(exited)" in error.value.detail


class TestOperations:
    @pytest.fixture
    def app(self, user, make_app):
        return make_app(user, services=[{"name": "web", "image": "nginx"}])

    def test_start(self, db, user, app, docker, isolated_files):
        run(app_lifecycle.start(db, app.id, user.id))
        docker.compose.up.assert_called_once_with(detach=True, quiet=True)
        assert set(scraped_jobs(isolated_files)) == {f"demo-{app.id}"}

    def test_starts_every_replica(self, db, user, make_app, docker):
        app = make_app(user, services=[{"name": "web", "image": "nginx"}], current_scale=2, max_scale=3)
        docker.compose.ps.return_value = [web(), web(), proxy()]
        run(app_lifecycle.start(db, app.id, user.id))
        docker.compose.up.assert_called_once_with(detach=True, quiet=True, scales={"web": 2})

    def test_start_corrects_replicas_that_never_existed(self, db, user, make_app, docker):
        services = [{"name": "web", "image": "nginx", "ports": ["8080:80"]}]
        app = make_app(user, services=services, current_scale=2, max_scale=3)
        docker.compose.ps.return_value = [web(ports={"80/tcp": [{"HostPort": "8080"}]}), proxy()]
        run(app_lifecycle.start(db, app.id, user.id))
        docker.compose.up.assert_called_once_with(detach=True, quiet=True)
        db.refresh(app)
        assert (app.current_scale, json.loads(app.services)[0]["name"]) == (1, "web")

    def test_start_failures(self, db, user, app, docker):
        docker.ps.return_value = []
        with pytest.raises(RuntimeError, match="proxy"):
            run(app_lifecycle.start(db, app.id, user.id))
        docker.compose.ps.return_value = [web(status="exited"), proxy()]
        with pytest.raises(RuntimeError, match="exited"):
            run(app_lifecycle.start(db, app.id, user.id))

    def test_scale_restart_and_stop(self, db, user, app, docker):
        run(app_lifecycle.scale(db, app.id, 3, user.id))
        docker.compose.up.assert_called_once_with(detach=True, quiet=True, scales={"web": 3})
        run(app_lifecycle.restart(db, app.id, user.id))
        docker.compose.restart.assert_called_once_with()
        run(app_lifecycle.stop(db, app.id, user.id))
        docker.compose.stop.assert_called_once_with()

    def test_remembers_that_the_user_stopped_it(self, db, user, app, docker):
        def is_stopped():
            db.refresh(app)
            return app.force_stop

        for resume in (
            lambda: app_lifecycle.start(db, app.id, user.id),
            lambda: app_lifecycle.restart(db, app.id, user.id),
            lambda: app_lifecycle.scale(db, app.id, 2, user.id),
        ):
            run(app_lifecycle.stop(db, app.id, user.id))
            assert is_stopped()
            run(app_lifecycle.scale(db, app.id, 0, user.id))
            assert is_stopped()
            run(resume())
            assert not is_stopped()
        assert json.loads(app.services)[0]["name"] == "web"

    def test_delete(self, db, user, app, docker):
        assert run(app_lifecycle.delete(db, app.id, user.id)) == {"message": "App demo deleted"}
        docker.compose.down.assert_called_once_with()
        assert db.query(models.App).count() == 0

    def test_delete_leaves_no_alerts_for_the_next_app(self, db, user, app, docker, make_app, isolated_files):
        db.add(models.CustomAlert(app_id=app.id, **ALERT))
        db.commit()
        run(sync_alerts_to_prometheus(db))
        rules = isolated_files / "rules" / "custom_alerts.yml"
        assert "Caida" in rules.read_text(encoding="utf-8")

        deleted_id = app.id
        run(app_lifecycle.delete(db, deleted_id, user.id))
        assert "Caida" not in rules.read_text(encoding="utf-8")
        assert make_app(user).id == deleted_id + 1
        assert make_app(user, id=deleted_id + 5).id == deleted_id + 5
        assert make_app(user).id == deleted_id + 6

    def test_delete_failures(self, db, user, app, docker, make_user):
        with pytest.raises(HTTPException) as error:
            run(app_lifecycle.delete(db, app.id, make_user("otro").id))
        assert error.value.status_code == 404
        docker.compose.down.side_effect = RuntimeError("sin docker")
        for containers in ({"return_value": [web()]}, {"side_effect": RuntimeError("sin docker")}):
            app_runtime.docker.container.list.configure_mock(**containers)
            with pytest.raises(HTTPException) as error:
                run(app_lifecycle.delete(db, app.id, user.id))
            assert error.value.status_code == 500
            assert "la aplicación no se borró" in error.value.detail
        assert db.query(models.App).count() == 1

    def test_delete_an_app_that_never_started(self, db, user, app, docker):
        docker.compose.down.side_effect = RuntimeError("invalid compose project")
        app_id = app.id
        run(app_lifecycle.delete(db, app_id, user.id))
        app_runtime.docker.container.list.assert_called_once_with(
            all=True, filters={"label": f"crane_app_id={app_id}"}
        )
        assert db.query(models.App).count() == 0

    def test_saved_apps_keep_their_folders_but_copies_do_not(self, db, user, make_app, docker):
        volumes = [{"path": "/srv/datos:/data"}, {"path": "/logs"}]
        app = make_app(user, services=[{"name": "web", "image": "nginx", "volumes": volumes}])
        docker.compose.ps.return_value = [web(mounts=["/data", "/logs"]), proxy()]
        run(app_lifecycle.start(db, app.id, user.id))
        docker.compose.up.assert_called_once_with(detach=True, quiet=True)
        db.expire_all()
        copied = run(app_deployment.copy(db, app.id, user.id))
        assert json.loads(copied.services)[0]["volumes"] == [{"path": "/data"}, {"path": "/logs"}]
        db.refresh(app)
        assert json.loads(app.services)[0]["volumes"] == volumes

    def test_copy(self, db, app, make_user, docker):
        db.add(models.CustomAlert(app_id=app.id, **ALERT))
        db.commit()
        other = make_user("otro")
        copied = run(app_deployment.copy(db, app.id, other.id))
        assert (copied.name, copied.user_id) == ("demo-copia", other.id)
        assert db.query(models.CustomAlert).filter_by(app_id=copied.id).count() == 1
        with pytest.raises(HTTPException):
            run(app_deployment.copy(db, 999, other.id))

    def test_logs(self, db, user, app, docker):
        own = SimpleNamespace(name=f"demo-{app.id}-web-1", logs=Mock(return_value="a\nb"))
        other = SimpleNamespace(name="otra-9-web-1", logs=Mock())
        app_runtime.docker.container.list.return_value = [own, other]
        assert run(app_queries.logs(db, app.id, user.id)) == "a\nb"
        assert run(app_queries.logs(db, app.id, user.id, since=5)) == f"{own.name} a\n{own.name} b"
        other.logs.assert_not_called()
        app_runtime.docker.container.list.side_effect = RuntimeError("sin docker")
        with pytest.raises(HTTPException) as error:
            run(app_queries.logs(db, app.id, user.id))
        assert error.value.status_code == 503

    def test_stats_only_include_the_app(self, db, user, app, docker):
        own = SimpleNamespace(container_name=f"demo-{app.id}-web-1")
        docker.stats.return_value = [own, SimpleNamespace(container_name="otra-9-web-1")]
        assert run(app_queries.stats(db, app.id, user.id)) == [own]

    def test_list_includes_runtime_links(self, db, user, app, docker):
        name = f"demo-{app.id}"
        docker.ps.return_value = [proxy(name=f"{name}-traefik-proxy-1")]
        app_runtime.docker.container.list.return_value = [
            proxy(name=f"{name}-traefik-proxy-1"),
            container(f"{name}-web-1", "web", ports={"80/tcp": [{"HostPort": "8080"}], "81/tcp": None}),
        ]
        [listed] = run(app_queries.get_apps_with_docker(db, user.id))
        assert (listed.status, listed.ip) == ("Running", "172.20.0.5")
        assert {link["url"] for link in listed.host_links} == {
            "http://localhost:8080/", "http://localhost:50080/",
        }
        detail = run(app_queries.get_app_by_id(db, app.id, user.id))
        assert detail.traefik["url"] == "http://localhost:50080/"

    def test_proxy_states(self, docker):
        for containers, status in (
            ([], "Stopped"),
            ([web()], "Degraded"),
            ([proxy(networks=["demo_crane-net"])], "Degraded"),
            ([proxy()], "Running"),
        ):
            docker.ps.return_value = containers
            assert run(app_runtime.get_router_dir("demo-1", docker)).status == status

    def test_refresh_scrapes(self, db, app, docker, isolated_files):
        docker.ps.return_value = [proxy(name=f"demo-{app.id}-traefik-proxy-1")]
        run(app_lifecycle.refresh_apps_scrapes(db))
        assert scraped_jobs(isolated_files) == {f"demo-{app.id}": ["172.20.0.5:8080"]}

    def test_find_by_name(self, db, user, app):
        assert run(app_queries.get_app_by_name_and_user_id(db, "demo", user.id)).id == app.id
        assert run(app_queries.get_app_by_name_and_user_id(db, "otra", user.id)) is None


class TestHttp:
    def test_life_cycle(self, db, user, auth, call, docker):
        headers = auth(user)
        body = {"name": "demo", "services": [{"name": "web", "image": "nginx"}]}
        created = call("POST", "/apps/", headers, json=body)
        assert created.status_code == 200
        path = f"/apps/{created.json()['id']}"
        assert call("POST", "/apps/", headers, json=body).status_code == 400
        assert call("PATCH", path, headers, json=body).status_code == 200
        assert call("GET", path, headers).json()["name"] == "demo"
        assert len(call("GET", "/apps/", headers).json()) == 1
        for action in ("start", "restart", "stop", "logs", "stats"):
            assert call("POST", f"{path}/{action}", headers).status_code == 200, action
        assert call("POST", "/apps/refresh", headers).status_code == 200
        assert call("DELETE", path, headers).status_code == 200
        assert call("GET", path, headers).status_code == 404

    def test_compose_of_an_app_without_creating_it(self, db, user, auth, call, docker):
        body = {"name": "demo", "services": [{"name": "web", "image": "nginx"}]}
        content = call("POST", "/apps/compose", auth(user), json=body).json()["content"]
        assert yaml.safe_load(content) == {"services": {"web": {"image": "nginx", "restart": "unless-stopped"}}}
        assert call("POST", "/apps/compose", auth(user), json={**body, "services": []}).status_code == 422
        assert db.query(models.App).count() == 0
        docker.compose.up.assert_not_called()

    def test_other_users_cannot_reach_the_app(self, db, user, make_user, make_app, auth, call, docker):
        path = f"/apps/{make_app(user).id}"
        headers = auth(make_user("otro"))
        requests = [("GET", path), ("DELETE", path)] + [
            ("POST", f"{path}/{action}")
            for action in ("start", "scale", "restart", "stop", "logs", "stats")
        ]
        for method, url in requests:
            assert call(method, url, headers).status_code == 404, url
        docker.compose.down.assert_not_called()

    def test_scaling_adds_one_replica_up_to_the_maximum(self, db, user, make_app, auth, call, docker):
        app = make_app(user, services=[{"name": "web", "image": "nginx"}], max_scale=2)
        assert call("POST", f"/apps/{app.id}/scale", auth(user)).status_code == 200
        docker.compose.up.assert_called_once_with(detach=True, quiet=True, scales={"web": 2})
        assert call("POST", f"/apps/{app.id}/scale", auth(user)).status_code == 409
        docker.compose.up.assert_called_once()
        db.refresh(app)
        assert (app.current_scale, json.loads(app.services)[0]["name"]) == (2, "web")

    def test_start_problems_are_explained(self, user, make_app, auth, call, docker):
        app = make_app(user, services=[{"name": "web", "image": "nginx"}])
        docker.compose.ps.return_value = [web(status="exited"), proxy()]
        response = call("POST", f"/apps/{app.id}/start", auth(user))
        assert response.status_code == 422
        assert "(exited)" in response.json()["detail"]

    @pytest.mark.parametrize("state,reason", [
        ("approved", "está publicada en el repositorio"), ("pending", "está esperando que la aprueben"),
    ])
    def test_published_apps_cannot_be_deleted(self, db, user, make_app, auth, call, docker, state, reason):
        app = make_app(user)
        db.add(models.RepositoryItem(name="demo", app_id=app.id, user_id=user.id, state=state))
        db.commit()
        response = call("DELETE", f"/apps/{app.id}", auth(user))
        assert response.status_code == 400
        assert reason in response.json()["detail"]
        docker.compose.down.assert_not_called()

    def test_admin_without_the_user_role_cannot_deploy(self, make_user, auth, call, docker):
        body = {"name": "demo", "services": [{"name": "web", "image": "nginx"}]}
        assert call("POST", "/apps/", auth(make_user("admin", "ADMIN")), json=body).status_code == 403
        docker.compose.up.assert_not_called()
