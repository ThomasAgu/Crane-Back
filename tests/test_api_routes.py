"""Remaining HTTP routes: roles, groups, tasks, repository, streams and services."""
import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from fastapi import HTTPException

from api.db import models
from api.db.crud import role_crud
from api.routes import apps_routes, notification_routes, report_routes
from api.services.apps import docker_hub_service
from api.services.monitoring import monitoring_service, report_service
from api.services.permissions import rule_service
@pytest.fixture
def admin(make_user, auth):
    return auth(make_user("admin", "ADMIN", "USER"))


@pytest.fixture
def professor(make_user, auth):
    return auth(make_user("profe", "PROFESSOR"))


def test_health_and_public_catalogs(db, call):
    db.add(models.Scenario(name="s", description="d", category="chaos", function_name="f"))
    db.commit()
    assert call("GET", "/health").json() == {"status": "ok"}
    assert {role["name"] for role in call("GET", "/roles/").json()} == {
        "ADMIN", "OPERATOR", "PROFESSOR", "USER",
    }
    assert call("GET", "/roles/1").json()["name"] == "ADMIN"
    assert call("GET", "/roles/999").status_code == 404
    assert "do_nothing" in {action["name"] for action in call("GET", "/action/").json()}
    assert call("GET", "/scenario/").json()[0]["name"] == "s"


def test_role_administration(db, make_user, admin, call, monkeypatch):
    user = make_user("ana")
    role = call("POST", "/roles/", admin, json={"name": "LECTOR"}).json()
    path = f"/roles/{role['id']}"
    permission = call("GET", "/permissions/", admin).json()[0]
    grant = f"{path}/permissions/{permission['id']}"
    assert call("POST", grant, admin).status_code == 200
    assert call("POST", grant, admin).status_code == 400
    assert call("GET", f"{path}/permissions", admin).json()[0]["id"] == permission["id"]
    assert call("DELETE", grant, admin).status_code == 200
    assert call("DELETE", grant, admin).status_code == 400
    for method in ("POST", "DELETE"):
        assert call(method, f"{path}/permissions/999", admin).status_code == 404
    assert call("GET", "/roles/999/permissions", admin).status_code == 404

    assert call("POST", f"{path}/user/{user.id}", admin).status_code == 200
    roles = call("GET", f"/roles/user/{user.id}", admin).json()
    assert {item["name"] for item in roles} == {"USER", "LECTOR"}
    assert call("DELETE", f"{path}/user/{user.id}", admin).status_code == 200
    assert call("DELETE", path, admin).status_code == 200
    assert call("DELETE", path, admin).status_code == 404

    rebuild = Mock(return_value=True)
    monkeypatch.setattr("api.routes.permission_routes.update_opa_policies_from_db", rebuild)
    assert call("POST", "/permissions/", admin).json()["updated"] is True


def test_groups_and_assigned_tasks(db, make_user, professor, call):
    member, late = make_user("ana"), make_user("beto")
    group = call("POST", "/groups/", professor, json={"name": "g", "member_ids": [member.id]}).json()
    assert db.query(models.Notification).one().user_id == member.id
    membership = {"user_id": late.id, "group_id": group["id"], "role_id": 4}
    for _ in range(2):
        assert call("POST", "/groups/add_user", professor, json=membership).status_code == 200
    assert db.query(models.UserGroup).count() == 3
    assert call("POST", "/groups/add_user", professor, json={**membership, "group_id": 99}).status_code == 404

    task = call("POST", "/tasks/", professor, json={"name": "tp1"}).json()
    assignment = {"task_id": task["id"], "group_id": group["id"], "deliver_date": "2030-01-01"}
    assigned = call("POST", "/tasks/assign", professor, json=assignment).json()
    detail = call("GET", f"/groups/{group['id']}", professor).json()
    assert detail["tasks"][0]["task"]["name"] == "tp1"
    assert call("POST", f"/tasks/remove/{assigned['id']}", professor).status_code == 200
    assert db.query(models.GroupTask).count() == 0

    for _ in range(2):
        call("POST", "/groups/remove_user", professor, json=membership)
    assert db.query(models.UserGroup).count() == 2
    for path in (f"/tasks/{task['id']}", f"/groups/{group['id']}"):
        assert call("DELETE", path, professor).json() is True
        assert call("DELETE", path, professor).status_code == 404


def test_repository_votes_favourites_and_downloads(db, make_user, make_app, auth, call):
    owner, reader = make_user("ana"), make_user("beto")
    item = models.RepositoryItem(name="demo", services="node", user_id=owner.id, app_id=make_app(owner).id)
    db.add(item)
    db.commit()
    headers, path = auth(reader), f"/repository/{item.id}"

    def after(action):
        return call("POST", f"{path}/{action}", headers).json()

    assert after("vote_up")["votes"] == 1
    voted_down = after("vote_down")
    assert (voted_down["votes"], voted_down["is_voted_negative"]) == (-1, True)
    assert after("vote_down")["votes"] == 0
    assert after("favourite")["is_favourite"] is True
    assert after("favourite")["is_favourite"] is False
    assert call("POST", f"{path}/download", headers).status_code == 409
    assert call("POST", "/repository/999/download", headers).status_code == 404
    assert db.query(models.App).filter_by(user_id=reader.id).count() == 0
    item.state = "approved"
    db.commit()
    assert after("download")["downloads"] == 1
    assert db.query(models.App).filter_by(user_id=reader.id).one().name == "demo-copia"
    assert call("GET", path, headers).json()["name"] == "demo"
    assert len(call("GET", "/repository/", headers).json()) == 1
    assert db.query(models.Notification).filter_by(user_id=owner.id).count() == 5

    assert call("DELETE", path, headers).status_code == 403
    assert call("DELETE", path, auth(owner)).status_code == 200
    assert call("DELETE", path, auth(owner)).status_code == 404


def test_mark_all_notifications_as_read(db, make_user, auth, call):
    user = make_user("ana")
    db.add_all(models.Notification(user_id=user.id, name="n", description="d") for _ in range(2))
    db.commit()
    response = call("POST", "/notifications/read-all", auth(user)).json()
    assert [item["read_by_user"] for item in response["notifications"]] == [True, True]


def test_alert_reports(db, make_user, make_app, auth, call, monkeypatch):
    user = make_user("ana")
    app, headers = make_app(user), auth(user)
    path = f"/reports/{app.id}"
    monkeypatch.setattr(
        report_service, "query_container_stats_report", AsyncMock(return_value={"data": []})
    )
    assert call("GET", f"{path}/alerts", headers).json()["summary"]["total"] == 0
    for name, status in (("a", "firing"), ("b", "firing"), ("b", "resolved")):
        db.add(models.AlertHistory(app_id=app.id, alert_name=name, status=status, labels='{"x": 1}'))
        db.commit()
    report = call("GET", f"{path}/alerts?time_range=1d", headers).json()
    assert report["summary"] == {"total": 3, "firing": 2, "resolved": 1}
    active = call("GET", f"{path}/alerts/active", headers).json()
    assert [alert["alert_name"] for alert in active["active_alerts"]] == ["a"]
    assert call("GET", f"{path}/stats", headers).json() == {"data": []}
    assert call("GET", f"{path}/combined", headers).json()["alerts"]["summary"]["total"] == 3
    assert call("GET", f"{path}/stats?time_range=2h", headers).status_code == 422


class TestStreams:
    @pytest.fixture(autouse=True)
    def no_waiting(self, monkeypatch):
        self.sleep = AsyncMock()
        monkeypatch.setattr(asyncio, "sleep", self.sleep)

    def read(self, endpoint, turns=1, **values):
        """Run a stream until the client disconnects after the given number of turns."""
        async def collect():
            request = SimpleNamespace(is_disconnected=AsyncMock(side_effect=[False] * turns + [True]))
            response = await endpoint(request=request, **values)
            return [chunk async for chunk in response.body_iterator]

        return asyncio.run(collect())

    def test_notifications(self, db, make_user):
        user, other = make_user("ana"), make_user("beto")
        db.add_all(models.Notification(user_id=u.id, name=u.full_name, description="d") for u in (user, other))
        db.commit()
        chunks = self.read(notification_routes.stream_notifications, 2, after_id=0, user_id=user.id)
        assert len(chunks) == 1
        assert "event: notification" in chunks[0] and '"name":"ana"' in chunks[0]

    def test_alerts(self, db, make_user, make_app):
        user = make_user("ana")
        app = make_app(user)
        db.add(models.AlertHistory(app_id=app.id, alert_name="a", status="firing"))
        db.commit()
        chunks = self.read(report_routes.stream_alerts, 2, app_id=app.id, after_id=0, user_id=user.id)
        assert len(chunks) == 1 and '"alert_name":"a"' in chunks[0]

    @pytest.mark.parametrize("module,name,endpoint,values", [
        (notification_routes, "_get_notifications_after", "stream_notifications", {"after_id": 0}),
        (report_routes, "_get_alerts_after", "stream_alerts", {"after_id": 0}),
        (apps_routes.AppQueries, "logs", "stream_logs", {"interval_seconds": 2}),
        (apps_routes.AppQueries, "stats", "stream_stats", {"interval_seconds": 5}),
    ])
    def test_unexpected_errors_are_reported_and_the_stream_goes_on(
        self, db, make_user, make_app, monkeypatch, module, name, endpoint, values
    ):
        user = make_user("ana")
        app = make_app(user)
        monkeypatch.setattr(module, name, Mock(side_effect=RuntimeError("detalle interno")))
        if endpoint != "stream_notifications":
            values = {**values, "app_id": app.id}
        routes = module if module is not apps_routes.AppQueries else apps_routes
        chunks = self.read(getattr(routes, endpoint), 2, user_id=user.id, **values)
        assert len(chunks) == 2
        assert all("event: error" in chunk and "detalle interno" not in chunk for chunk in chunks)

    @pytest.mark.parametrize("name,endpoint,interval", [
        ("logs", "stream_logs", 2), ("stats", "stream_stats", 5),
    ])
    def test_only_client_errors_end_app_streams(self, db, monkeypatch, name, endpoint, interval):
        for status, expected in ((503, 2), (404, 1)):
            error = HTTPException(status_code=status, detail="sin datos")
            monkeypatch.setattr(apps_routes.AppQueries, name, AsyncMock(side_effect=error))
            chunks = self.read(
                getattr(apps_routes, endpoint), 2, app_id="1", interval_seconds=interval, user_id=1
            )
            assert len(chunks) == expected

    def test_logs_only_send_new_lines(self, db, monkeypatch):
        monkeypatch.setattr(apps_routes.AppQueries, "logs", AsyncMock(side_effect=["a", "a\nb"]))
        chunks = self.read(apps_routes.stream_logs, 2, app_id="1", interval_seconds=2, user_id=1)
        lines = [json.loads(chunk.split("data: ")[1])["lines"] for chunk in chunks]
        assert lines == [["a"], ["b"]]

    def test_stats(self, db, monkeypatch):
        monkeypatch.setattr(apps_routes.AppQueries, "stats", AsyncMock(return_value=[{"cpu": 1}]))
        [chunk] = self.read(apps_routes.stream_stats, app_id="1", interval_seconds=5, user_id=1)
        assert 'data: {"app_id":"1","stats":[{"cpu":1}]}' in chunk


@pytest.mark.parametrize("service,path", [
    (monitoring_service, "/monitoring"), (rule_service, "/rules"),
])
def test_service_containers(db, make_user, call, auth, monkeypatch, service, path):
    if path == "/rules":
        role = role_crud.get_by_name(db, "USER")
        permission = models.Permission(action="POST", object="RULES")
        db.add(permission)
        db.commit()
        role_crud.assign_permission_to_role(db, role.id, permission.id)
    headers = auth(make_user("ana"))
    containers = Mock()
    monkeypatch.setattr(service, "docker", SimpleNamespace(container=containers))
    for url, action in ((f"{path}/", "start"), (f"{path}/stop", "stop"), (f"{path}/restart", "restart")):
        assert call("POST", url, headers).status_code == 200
        getattr(containers, action).assert_called_once()
        getattr(containers, action).side_effect = RuntimeError("sin docker")
        assert call("POST", url, headers).status_code == 500


class TestDockerHub:
    @pytest.fixture
    def hub(self, monkeypatch):
        client = httpx.AsyncClient

        def answer(handler):
            monkeypatch.setattr(
                docker_hub_service.httpx, "AsyncClient",
                lambda **_: client(transport=httpx.MockTransport(handler)),
            )

        return answer

    def run(self):
        return (
            asyncio.run(docker_hub_service.search_docker_images("node")),
            asyncio.run(docker_hub_service.get_image_details("library/node")),
        )

    def test_results(self, hub):
        hub(lambda request: httpx.Response(200, json=(
            {"results": [{"repo_name": "node", "star_count": 5}]}
            if "search" in request.url.path else {"name": "node", "pull_count": 9}
        )))
        images, details = self.run()
        assert (images[0]["name"], images[0]["stars"]) == ("node", 5)
        assert (details["name"], details["pull_count"]) == ("node", 9)

    def test_failures_return_no_results(self, hub):
        def fail(error):
            def handler(_request):
                raise error
            return handler

        for handler in (
            lambda _: httpx.Response(500), fail(httpx.ReadTimeout("t")), fail(RuntimeError("x")),
        ):
            hub(handler)
            assert self.run() == ([], {})

    @pytest.mark.parametrize("image,path", [
        ("mysql", "library/mysql/tags/latest"), ("mysql:8.4", "library/mysql/tags/8.4"),
        ("grafana/grafana:11.1.0", "grafana/grafana/tags/11.1.0"),
    ])
    def test_checks_that_a_version_exists(self, hub, image, path):
        requested = []
        for status, exists in ((200, True), (404, False)):
            hub(lambda request, status=status: requested.append(request.url.path) or httpx.Response(status, json={}))
            assert asyncio.run(docker_hub_service.get_image_details(image))["exists"] is exists
        assert set(requested) == {f"/v2/repositories/{path}"}

    @pytest.mark.parametrize("image", ["ghcr.io/a/b", "localhost/a", "a@sha256:1", "a/b/c", "../otra", "a b"])
    def test_other_registries_are_not_checked(self, hub, image):
        hub(lambda _: pytest.fail("no tiene que consultar"))
        assert asyncio.run(docker_hub_service.get_image_details(image)) == {"exists": None}

    def test_empty_searches_do_not_call_docker_hub(self):
        assert asyncio.run(docker_hub_service.search_docker_images(" ")) == []
        assert asyncio.run(docker_hub_service.get_image_details("")) == {}

    def test_routes(self, call, hub):
        hub(lambda _: httpx.Response(200, json={"name": "node", "results": []}))
        assert call("GET", "/docker-hub/search?query=node").json() == []
        assert call("GET", "/docker-hub/library/node/details").json()["name"] == "node"
