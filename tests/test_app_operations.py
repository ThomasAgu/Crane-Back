"""Docker operations of several users at once."""
import asyncio
import threading
import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from api.db import database
from api.services.alerts import alert_webhook
from api.services.apps import app_deployment, app_lifecycle, app_operations, app_queries, app_runtime, startup_check
from test_deployment import app_data, proxy, web


@pytest.fixture
def docker(monkeypatch):
    client = SimpleNamespace(compose=Mock(), ps=Mock(return_value=[proxy()]), stats=Mock(return_value=[]))
    client.compose.ps.return_value = [web(), proxy()]

    async def get_client(_name):
        return client

    for module in (app_deployment, app_queries):
        monkeypatch.setattr(module, "get_docker_client", get_client)
    monkeypatch.setattr(startup_check, "STARTUP_CHECK_TIMEOUT_SECONDS", 0)
    monkeypatch.setattr(app_operations, "_deployments", asyncio.Semaphore(app_operations.MAX_DEPLOYMENTS))
    containers = SimpleNamespace(container=Mock(list=Mock(return_value=[])))
    monkeypatch.setattr(app_runtime, "docker", containers)
    return client


@pytest.fixture
def app(make_user, make_app):
    return make_app(make_user("ana"), services=[{"name": "web", "image": "nginx"}], current_scale=1, max_scale=5)


OPERATIONS = {
    "create": ("up", lambda db, app: app_deployment.create(db, app_data("otra"), app.user_id)),
    "update": ("up", lambda db, app: app_deployment.update(db, str(app.id), app_data(), app.user_id)),
    "start": ("up", lambda db, app: app_lifecycle.start(db, app.id, app.user_id)),
    "scale": ("up", lambda db, app: app_lifecycle.add_replica(db, app)),
    "restart": ("restart", lambda db, app: app_lifecycle.restart(db, app.id, app.user_id)),
    "stop": ("stop", lambda db, app: app_lifecycle.stop(db, app.id, app.user_id)),
    "delete": ("down", lambda db, app: app_lifecycle.delete(db, app.id, app.user_id)),
}


@pytest.mark.parametrize("name", OPERATIONS)
def test_the_api_keeps_answering_while_docker_works(db, app, docker, name):
    step, operation = OPERATIONS[name]
    working, finish = threading.Event(), threading.Event()

    def slow(**_options):
        working.set()
        assert finish.wait(5), "the API was blocked"

    getattr(docker.compose, step).side_effect = slow

    async def scenario():
        task = asyncio.ensure_future(operation(db, app))
        while not working.is_set():
            await asyncio.sleep(0.01)
        finish.set()
        await task

    asyncio.run(scenario())


def test_only_one_operation_changes_an_app_and_it_can_nest(monkeypatch):
    events = []

    async def work(app_id, name):
        async with app_operations.exclusive(app_id), app_operations.exclusive(str(app_id)):
            events.append(f"{name} starts")
            await asyncio.sleep(0.02)
            events.append(f"{name} ends")

    async def scenario():
        await asyncio.gather(work(1, "a"), work(1, "b"), work(2, "other"))

    asyncio.run(scenario())
    assert events.index("a ends") < events.index("b starts")
    assert events.index("other starts") < events.index("a ends")
    assert not app_operations._locks


def test_a_failed_operation_frees_the_app():
    @app_operations.one_at_a_time
    async def fail(_db, _app_id):
        raise RuntimeError

    async def scenario():
        for _ in range(2):
            with pytest.raises(RuntimeError):
                await asyncio.wait_for(fail(None, 1), 1)

    asyncio.run(scenario())


def test_only_a_few_apps_are_deployed_at_once(docker):
    running, most, lock = 0, 0, threading.Lock()

    def up(**_options):
        nonlocal running, most
        with lock:
            running += 1
            most = max(most, running)
        time.sleep(0.05)
        with lock:
            running -= 1

    docker.compose.up.side_effect = up

    async def scenario():
        await asyncio.gather(*(app_operations.compose_up(docker) for _ in range(8)))

    asyncio.run(scenario())
    assert most == app_operations.MAX_DEPLOYMENTS


def test_two_clicks_add_two_replicas(db, app, docker):
    async def click():
        with database.SessionLocal() as session:
            await app_lifecycle.add_replica(session, session.get(type(app), app_id))

    async def scenario():
        await asyncio.gather(click(), click())

    app_id = app.id
    asyncio.run(scenario())
    db.refresh(app)
    assert app.current_scale == 3
    assert [call.kwargs["scales"] for call in docker.compose.up.call_args_list] == [{"web": 2}, {"web": 3}]


@pytest.mark.parametrize("change", ["stop", "delete"])
def test_an_alert_that_waited_respects_what_the_user_did(db, app, docker, monkeypatch, change):
    action = Mock()
    monkeypatch.setitem(alert_webhook.ACTIONS, "start_app", action)
    app_id, user_id = app.id, app.user_id

    async def user():
        with database.SessionLocal() as session:
            await getattr(app_lifecycle, change)(session, app_id, user_id)

    async def scenario():
        first = asyncio.ensure_future(user())
        await asyncio.sleep(0)
        await alert_webhook._execute_alert_action(db, app_id, "start_app", app, "service_down", "firing")
        await first

    asyncio.run(scenario())
    action.assert_not_called()


def test_many_deployments_do_not_leave_the_rest_without_a_database(db):
    sessions = [database.SessionLocal() for _ in range(40)]
    try:
        for session in sessions:
            session.connection()
    finally:
        for session in sessions:
            session.close()


def test_listing_skips_an_app_deleted_in_the_meantime(db, app, make_app, docker):
    first_id = app.id
    second_id = make_app(app.user, "segunda").id

    def delete_the_second(**_options):
        with database.SessionLocal() as session:
            session.delete(session.get(type(app), second_id))
            session.commit()
        docker.ps.side_effect = None
        return [proxy()]

    docker.ps.side_effect = delete_the_second
    listed = asyncio.run(app_queries.get_apps_with_docker(db, app.user_id))
    assert [item.id for item in listed] == [first_id]
