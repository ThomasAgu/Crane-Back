"""Changes that CRANE makes on its own when an alert asks for them."""
import asyncio
import json
from types import SimpleNamespace
from unittest.mock import Mock, PropertyMock

import pytest
from fastapi import HTTPException
from python_on_whales.exceptions import NoSuchContainer

from api.db import models
from api.db.crud import app_version_crud
from api.services.alerts import alert_actions
from api.services.apps import app_deployment, app_lifecycle, app_recovery, app_resources, app_runtime
from test_app_operations import docker  # noqa: F401
from test_deployment import app_data, web

EVENT = alert_actions.AlertEvent("Lenta", "firing", "Tarda")
LIMITED = {"limits": {"cpus": "0.5", "memory": "256M"}, "max": {"cpus": "1", "memory": "512M"}}


def run(coroutine):
    return asyncio.run(coroutine)


def container(service, *networks, status="running"):
    return SimpleNamespace(
        name=f"demo-1-{service}-1",
        config=SimpleNamespace(labels={"crane_service": service}),
        state=SimpleNamespace(status=status),
        network_settings=SimpleNamespace(networks={network: None for network in networks}, ports={}),
    )


@pytest.fixture
def engine(docker):  # noqa: F811
    """Containers of the app as Docker reports them."""
    app_runtime.docker.network = Mock()
    return app_runtime.docker


@pytest.fixture
def user(make_user):
    return make_user("ana")


def notice(db):
    db.expire_all()
    return db.query(models.Notification).one()


class TestIsolate:
    @pytest.fixture
    def app(self, user, make_app):
        return make_app(user, services=[{"name": "web", "image": "nginx"}], max_scale=3)

    def test_only_the_services_lose_their_networks(self, db, app, engine):
        service, router = container("web", "red", "crane-net"), container("application", "crane-net")
        engine.container.list.return_value = [router, service]
        run(alert_actions.run_action("isolate_app", db, app, EVENT))
        engine.container.list.assert_called_once_with(filters={"label": f"crane_app_id={app.id}"})
        assert [call.args for call in engine.network.disconnect.call_args_list] == [("red", service), ("crane-net", service)]
        assert notice(db).name == "CRANE actuó sobre 'demo'"
        assert "La alerta 'Lenta' se activó. CRANE la aisló" in notice(db).description

    def test_nothing_to_isolate(self, db, app, engine):
        engine.container.list.return_value = [container("web")]
        run(alert_actions.run_action("isolate_app", db, app, EVENT))
        assert "no tiene servicios conectados" in notice(db).description

    def test_an_isolated_app_does_not_scale_and_says_so(self, db, app, engine, docker):  # noqa: F811
        engine.container.list.return_value = [container("web")]
        with pytest.raises(HTTPException) as error:
            run(app_lifecycle.add_replica(db, app))
        assert "aislada" in error.value.detail
        docker.compose.up.assert_not_called()

    def test_a_container_that_disappears_does_not_stop_the_rest(self, db, app, engine):
        gone, service = container("web", "red"), container("web", "red")
        gone.network_settings = PropertyMock(side_effect=NoSuchContainer(["docker"], 1, b"", b""))
        gone = type("Gone", (), {"config": gone.config, "network_settings": gone.network_settings})()
        engine.container.list.return_value = [gone, service]
        assert app_runtime.disconnect_app(app.id)
        engine.network.disconnect.assert_called_once_with("red", service, force=True)

    def test_queries_are_repeated_when_a_container_disappears(self, engine):
        disappeared = NoSuchContainer(["docker"], 1, b"", b"")
        engine.container.list.side_effect = [disappeared, disappeared, [container("web")]]
        assert app_runtime.is_isolated(1)
        engine.container.list.side_effect = disappeared
        with pytest.raises(NoSuchContainer):
            app_runtime.get_app_runtime_access("demo-1")

    @pytest.mark.parametrize("networks,options", [((), {"force_recreate": True}), (("crane-net",), {})])
    def test_starting_it_connects_it_again(self, db, app, engine, docker, networks, options):  # noqa: F811
        engine.container.list.return_value = [container("web", *networks, status="exited")]
        run(app_lifecycle.start(db, app.id, app.user_id))
        docker.compose.up.assert_called_once_with(detach=True, quiet=True, **options)

    @pytest.mark.parametrize("containers,status", [
        ([container("web")], "Isolated"), ([container("web", "crane-net")], "Running"),
        ([container("web", status="exited")], "Running"),
    ])
    def test_status(self, docker, containers, status):  # noqa: F811
        router = docker.ps.return_value[0]
        docker.ps.return_value = [*containers, router]
        assert run(app_runtime.get_router_dir("demo-1", docker)).status == status


class TestResources:
    @pytest.fixture
    def app(self, user, make_app):
        return make_app(user, services=[
            {"name": "web", "image": "nginx", "resources": LIMITED}, {"name": "db", "image": "mysql", "resources": None},
        ])

    def test_raises_the_limits_in_steps_up_to_the_maximum(self, db, app, engine):
        service = container("web", "crane-net")
        engine.container.list.return_value = [service, container("db"), container("application")]
        steps = []
        for _ in range(3):
            run(alert_actions.run_action("increase_resources", db, app, EVENT))
            db.expire_all()
            steps.append(json.loads(app.services)[0]["resources"]["limits"])
        assert steps == [
            {"cpus": "0.75", "memory": "384M"}, {"cpus": "1", "memory": "512M"}, {"cpus": "1", "memory": "512M"},
        ]
        assert [call.kwargs for call in engine.container.update.call_args_list] == [
            {"cpus": 0.75, "memory": "384m", "memory_swap": "768m"}, {"cpus": 1, "memory": "512m", "memory_swap": "1024m"},
        ]
        assert engine.container.update.call_args.args == ([service],)
        notices = [n.description for n in db.query(models.Notification).order_by(models.Notification.id)]
        assert "'web' tiene ahora 0.75 CPU y 384 MB de memoria" in notices[0]
        assert "ya usan el máximo" in notices[2]

    def test_needs_a_maximum(self, db, user, make_app, engine):
        app = make_app(user, services=[{"name": "web", "image": "nginx", "resources": {"limits": {"cpus": "1"}}}])
        run(alert_actions.run_action("increase_resources", db, app, EVENT))
        assert "Agregalo en el laboratorio" in notice(db).description
        engine.container.update.assert_not_called()

    def test_a_failure_of_docker_does_not_save_other_limits(self, db, app, engine):
        engine.container.list.return_value = [container("web")]
        engine.container.update.side_effect = RuntimeError("sin docker")
        with pytest.raises(RuntimeError):
            run(app_recovery.increase_resources(db, app.id))
        db.expire_all()
        assert json.loads(app.services)[0]["resources"] == LIMITED

    @pytest.mark.parametrize("resources,problem", [
        (None, None), ({}, None), (LIMITED, None), ({"limits": {"memory": "1.5g"}, "max": {"memory": "2048M"}}, None),
        ({"limits": {"cpus": "nada"}}, "límite de CPU"), ({"limits": {"cpus": "0"}}, "límite de CPU"),
        ({"limits": {"cpus": "nan"}}, "límite de CPU"), ({"limits": {"cpus": "inf"}}, "límite de CPU"),
        ({"limits": {"memory": "1M"}}, "límite de memoria"), ({"limits": {"memory": "mucha"}}, "límite de memoria"),
        ({"max": {"cpus": "1"}}, "máximo de CPU"), ({"limits": {"memory": "1g"}, "max": {"memory": "512M"}}, "máximo de memoria"),
    ])
    def test_validation(self, resources, problem):
        services = app_data(services=[{"name": "web", "image": "nginx", "resources": resources}]).services
        problems = app_resources.resource_problems(services)
        assert (problem is None and problems == []) or problem in problems[0]


class TestRollback:
    @pytest.fixture
    def app(self, db, user, docker):  # noqa: F811
        app = run(app_deployment.create(db, app_data(services=[{"name": "web", "image": "nginx:1"}]), user.id))
        docker.compose.reset_mock()
        return app

    def update(self, db, app, image, **values):
        data = app_data(services=[{"name": "web", "image": image}], **values)
        run(app_deployment.update(db, app.id, data, app.user_id))
        db.expire_all()

    def image(self, db, app):
        db.expire_all()
        return json.loads(app.services)[0]["image"]

    def test_goes_back_once_to_the_previous_configuration(self, db, app):
        self.update(db, app, "nginx:2", environment={"MODO": "nuevo"})
        run(alert_actions.run_action("rollback_app", db, app, EVENT))
        assert self.image(db, app) == "nginx:1"
        assert json.loads(app.environment) == {}
        assert "volvió a la última versión" in notice(db).description
        with pytest.raises(HTTPException) as error:
            run(app_recovery.rollback(db, app.id))
        assert "No tiene una versión anterior" in error.value.detail

    def test_after_a_failed_update_the_saved_configuration_is_the_good_one(self, db, app, docker):  # noqa: F811
        self.update(db, app, "nginx:2")
        docker.compose.ps.return_value = [web(status="exited")]
        with pytest.raises(HTTPException):
            self.update(db, app, "rota")
        docker.compose.ps.return_value = [web(), docker.ps.return_value[0]]
        run(app_recovery.rollback(db, app.id))
        assert self.image(db, app) == "nginx:2"
        # Going back again still finds the version before that one
        run(app_recovery.rollback(db, app.id))
        assert self.image(db, app) == "nginx:1"

    def test_saving_without_changes_keeps_the_previous_version(self, db, app):
        self.update(db, app, "nginx:2")
        self.update(db, app, "nginx:2")
        [service] = json.loads(app_version_crud.get(db, app.id).configuration)["services"]
        assert service["image"] == "nginx:1"

    def test_keeps_the_alerts_and_leaves_nothing_when_the_app_is_deleted(self, db, app):
        db.add(models.CustomAlert(
            app_id=app.id, alert="Propia", expr="x", for_time="1m", severity="warning", summary="s", description="d",
        ))
        db.commit()
        self.update(db, app, "nginx:2")
        run(app_recovery.rollback(db, app.id))
        assert db.query(models.CustomAlert).count() == 1
        self.update(db, app, "nginx:3")
        run(app_lifecycle.delete(db, app.id, app.user_id))
        assert db.query(models.AppVersion).count() == 0
