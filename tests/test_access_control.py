"""Who can do what through the HTTP API."""
import json

import pytest

from api.db import models
from api.db.crud import permission_crud, role_crud, user_crud
from conftest import ROLE_PERMISSIONS

ALERT = {
    "alert": "Caida",
    "expr": "up == 0",
    "for_time": "1m",
    "severity": "critical",
    "summary": "Caida",
    "description": "La app no responde",
}


@pytest.fixture
def people(make_user):
    return make_user("ana"), make_user("beto")


@pytest.fixture
def published(db, people, make_app):
    owner = people[0]
    app = make_app(owner)
    item = models.RepositoryItem(
        name="demo", description="d", services="node", app_id=app.id, user_id=owner.id
    )
    db.add(item)
    db.commit()
    return item


def test_disabled_user_loses_access_with_a_valid_token(db, make_user, auth, call):
    user = make_user("ana")
    headers = auth(user)
    assert call("GET", "/notifications/", headers).status_code == 200
    user_crud.disable_user(db, user.id)
    response = call("GET", "/notifications/", headers)
    assert (response.status_code, response.json()["detail"]) == (403, "User is disabled")


def test_role_changes_apply_to_tokens_already_issued(db, make_user, auth, call):
    user = make_user("ana", "ADMIN", "USER")
    headers = auth(user)
    admin_role = role_crud.get_by_name(db, "ADMIN")
    assert call("GET", "/users/", headers).status_code == 200
    role_crud.remove_user(db, user.id, admin_role.id)
    assert call("GET", "/users/", headers).status_code == 403
    role_crud.create_for_user(db, user.id, admin_role.id)
    assert call("GET", "/users/", headers).status_code == 200


def test_admin_can_rename_a_role(db, make_user, auth, call):
    role = role_crud.get_by_name(db, "OPERATOR")
    body = {"name": "MODERADOR", "built_in": False}
    admin = auth(make_user("admin", "ADMIN"))
    assert call("PATCH", f"/roles/{role.id}", admin, json=body).json()["name"] == "MODERADOR"
    assert call("PATCH", "/roles/999", admin, json=body).status_code == 404
    user = auth(make_user("ana"))
    assert call("PATCH", f"/roles/{role.id}", user, json=body).status_code == 403


def test_alerts_and_reports_are_only_visible_to_the_app_owner(db, people, make_app, auth, call):
    owner, other = people
    app = make_app(owner)
    created = call("POST", f"/alert/{app.id}", auth(owner), json=ALERT)
    assert created.status_code == 200
    alert_url = f"/alert/{app.id}/alert/{created.json()['id']}"
    requests = [
        ("GET", f"/alert/{app.id}", {}),
        ("POST", f"/alert/{app.id}", {"json": ALERT}),
        ("PATCH", alert_url, {"json": ALERT}),
        ("DELETE", alert_url, {}),
        ("GET", f"/reports/{app.id}/stats", {}),
        ("GET", f"/reports/{app.id}/alerts", {}),
        ("GET", f"/reports/{app.id}/alerts/active", {}),
        ("GET", f"/reports/{app.id}/alerts/stream", {}),
        ("GET", f"/reports/{app.id}/combined", {}),
    ]
    for method, path, options in requests:
        assert call(method, path, auth(other), **options).status_code == 404, (method, path)
    assert db.query(models.CustomAlert).count() == 1

    changed = {**ALERT, "severity": "warning"}
    assert call("PATCH", alert_url, auth(owner), json=changed).status_code == 200
    assert call("GET", f"/alert/{app.id}", auth(owner)).json()[0]["severity"] == "warning"
    assert call("DELETE", alert_url, auth(owner)).status_code == 200
    assert call("GET", f"/alert/{app.id}", auth(owner)).json() == []


def test_an_alert_cannot_be_deleted_through_another_app(db, people, make_app, auth, call):
    owner, other = people
    app, other_app = make_app(owner), make_app(other)
    alert_id = call("POST", f"/alert/{app.id}", auth(owner), json=ALERT).json()["id"]
    response = call("DELETE", f"/alert/{other_app.id}/alert/{alert_id}", auth(other))
    assert response.status_code == 404
    assert db.query(models.CustomAlert).count() == 1


@pytest.mark.parametrize("action,body", [("approve", None), ("reject", {"message": "No"})])
def test_only_moderators_review_publications(
    db, people, published, make_user, auth, call, action, body
):
    path = f"/repository/{published.id}/{action}"
    for user in people:
        assert call("POST", path, auth(user), json=body).status_code == 403
    db.refresh(published)
    assert published.state == "pending"
    moderator = auth(make_user("mod", "OPERATOR", "USER"))
    assert call("POST", path, moderator, json=body).status_code == 200
    db.refresh(published)
    assert published.state == {"approve": "approved", "reject": "rejected"}[action]
    assert call("POST", f"/repository/999/{action}", moderator, json=body).status_code == 404


class TestPublishedApp:
    @pytest.fixture
    def secret_app(self, db, published):
        app = db.get(models.App, published.app_id)
        app.environment = json.dumps({"TOKEN": "secreto-app"})
        app.services = json.dumps([{
            "name": "web", "image": "nginx", "ports": ["8080:80"], "networks": [{"name": "red"}],
            "environment": {"DB_PASSWORD": "secreto-servicio"},
            "startup_scripts": [{"name": "init.sh", "content": "export K=secreto-script"}],
        }])
        db.add(models.CustomAlert(app_id=app.id, **ALERT))
        db.commit()
        return app

    def test_shows_the_configuration_without_secrets(
        self, db, people, published, secret_app, auth, call
    ):
        published.state = "approved"
        db.commit()
        for user in people:
            response = call("GET", f"/repository/{published.id}/app", auth(user))
            assert response.status_code == 200
            assert "secreto" not in response.text
            app = response.json()
            assert (app["id"], app["name"], app["user_id"]) == (secret_app.id, "demo", people[0].id)
            assert list(app["environment"]) == ["TOKEN"]
            [service] = app["services"]
            assert (service["image"], service["networks"][0]["name"]) == ("nginx", "red")
            assert list(service["environment"]) == ["DB_PASSWORD"]
            assert app["alerts"][0]["alert"] == "Caida"
        db.expire_all()
        assert "secreto-app" in secret_app.environment and "secreto-servicio" in secret_app.services

    def test_downloads_do_not_copy_the_values_of_another_owner(
        self, db, people, published, secret_app, auth, call
    ):
        published.state = "approved"
        db.commit()
        owner, other = people
        for user in people:
            assert call("POST", f"/repository/{published.id}/download", auth(user)).status_code == 200
        copies = {app.user_id: app for app in db.query(models.App).filter_by(name="demo-copia")}

        copied = copies[other.id]
        assert json.loads(copied.environment) == {"TOKEN": ""}
        [service] = json.loads(copied.services)
        assert service["environment"] == {"DB_PASSWORD": ""}
        assert (service["ports"], service["startup_scripts"][0]["name"]) == (["8080:80"], "init.sh")
        [notice] = call("GET", "/notifications/", auth(other)).json()
        assert "DB_PASSWORD, TOKEN" in notice["description"]

        assert json.loads(copies[owner.id].environment) == {"TOKEN": "secreto-app"}
        assert "secreto-servicio" in copies[owner.id].services
        assert call("GET", "/notifications/", auth(owner)).json() == []

    @pytest.mark.parametrize("state", ["pending", "rejected"])
    def test_unapproved_apps_are_only_for_their_owner_and_moderators(
        self, db, people, published, make_user, auth, call, state
    ):
        published.state = state
        db.commit()
        path = f"/repository/{published.id}/app"
        owner, other = people
        assert call("GET", path, auth(owner)).status_code == 200
        assert call("GET", path, auth(make_user("mod", "OPERATOR", "USER"))).status_code == 200
        assert call("GET", path, auth(other)).status_code == 404

    def test_missing_publications(self, people, auth, call):
        assert call("GET", "/repository/999/app", auth(people[0])).status_code == 404


def test_users_only_publish_their_own_apps(db, people, make_app, auth, call):
    owner, other = people
    app = make_app(owner)
    body = {
        "name": "demo", "description": "d", "services": "node",
        "app_id": app.id, "user_id": owner.id,
    }
    for method in ("POST", "PATCH"):
        assert call(method, "/repository/", auth(other), json=body).status_code == 404
    created = call("POST", "/repository/", auth(owner), json={**body, "user_id": other.id})
    assert created.json()["user_id"] == owner.id
    assert call("POST", "/repository/", auth(owner), json=body).status_code == 409
    assert call("PATCH", "/repository/", auth(owner), json=body).status_code == 409
    db.query(models.RepositoryItem).update({"state": "approved"})
    db.commit()
    assert call("POST", "/repository/", auth(owner), json=body).status_code == 409
    updated = call("PATCH", "/repository/", auth(owner), json={**body, "name": "nuevo"})
    assert (updated.json()["name"], updated.json()["state"]) == ("nuevo", "pending")
    unpublished = {**body, "app_id": make_app(owner, "otra").id}
    assert call("PATCH", "/repository/", auth(owner), json=unpublished).status_code == 404


def test_users_only_manage_their_own_notifications(db, people, auth, call):
    owner, other = people
    notification = models.Notification(user_id=owner.id, name="n", description="d")
    db.add(notification)
    db.commit()
    path = f"/notifications/{notification.id}"
    assert call("POST", f"{path}/read", auth(other)).status_code == 404
    assert call("DELETE", path, auth(other)).status_code == 404
    assert call("POST", f"{path}/read", auth(owner)).status_code == 200
    assert call("GET", "/notifications/", auth(owner)).json()[0]["read_by_user"] is True
    assert call("DELETE", path, auth(owner)).status_code == 200
    assert call("GET", "/notifications/", auth(owner)).json() == []


def test_responses_never_include_password_hashes(people, make_user, auth, call):
    owner, member = people
    professor = auth(make_user("profe", "PROFESSOR"))
    admin = auth(make_user("admin", "ADMIN"))
    group = call(
        "POST", "/groups/", professor, json={"name": "g", "member_ids": [owner.id]}
    ).json()
    responses = [
        call("GET", f"/groups/{group['id']}", professor),
        call("GET", "/groups/", auth(owner)),
        call("GET", "/users/", admin),
        call("GET", f"/users/{owner.id}", admin),
        call("POST", f"/users/disable/{member.id}", admin),
        call("POST", f"/users/enable/{member.id}", admin),
    ]
    for response in responses:
        assert response.status_code == 200, response.request.url
        assert "hash-secreto" not in response.text, response.request.url
    assert owner.email in responses[0].text


def test_users_read_their_own_tasks(make_user, auth, call):
    professor, other = make_user("profe", "PROFESSOR"), make_user("otro", "PROFESSOR")
    task = call("POST", "/tasks/", auth(professor), json={"name": "tp1"}).json()
    assert call("GET", f"/tasks/{task['id']}", auth(professor)).json()["name"] == "tp1"
    assert call("GET", "/tasks/", auth(professor)).json()[0]["id"] == task["id"]
    assert call("GET", "/tasks/", auth(other)).json() == []
    assert call("GET", "/tasks/999", auth(professor)).status_code == 404


class TestGroups:
    @pytest.fixture
    def creator(self, make_user):
        return make_user("creadora", "PROFESSOR")

    @pytest.fixture
    def member(self, make_user):
        return make_user("integrante", "PROFESSOR")

    @pytest.fixture
    def outsider(self, make_user):
        return make_user("ajeno", "PROFESSOR")

    @pytest.fixture
    def group(self, db, creator, member, auth, call):
        body = {"name": "g", "member_ids": [member.id]}
        return call("POST", "/groups/", auth(creator), json=body).json()

    def test_only_the_creator_and_members_see_a_group(
        self, creator, member, outsider, group, auth, call
    ):
        path = f"/groups/{group['id']}"
        for user in (creator, member):
            assert call("GET", path, auth(user)).json()["created_by"] == creator.id
            assert [item["id"] for item in call("GET", "/groups/", auth(user)).json()] == [group["id"]]
        assert call("GET", path, auth(outsider)).status_code == 404
        assert call("GET", "/groups/", auth(outsider)).json() == []

    def test_the_creator_keeps_access_without_being_a_member(self, creator, group, auth, call):
        headers = auth(creator)
        body = {"user_id": creator.id, "group_id": group["id"], "role_id": 4}
        assert call("POST", "/groups/remove_user", headers, json=body).status_code == 200
        assert call("GET", f"/groups/{group['id']}", headers).status_code == 200
        assert len(call("GET", "/groups/", headers).json()) == 1

    def test_only_the_creator_modifies_a_group(
        self, db, creator, member, outsider, group, auth, call
    ):
        task = call("POST", "/tasks/", auth(creator), json={"name": "tp1"}).json()
        assignment = {"task_id": task["id"], "group_id": group["id"]}
        assigned = call("POST", "/tasks/assign", auth(creator), json=assignment).json()
        membership = {"user_id": member.id, "group_id": group["id"], "role_id": 4}
        requests = [
            ("POST", "/groups/add_user", {**membership, "user_id": outsider.id}),
            ("POST", "/groups/remove_user", membership),
            ("DELETE", f"/groups/{group['id']}", None),
            ("POST", "/tasks/assign", assignment),
            ("POST", f"/tasks/remove/{assigned['id']}", None),
        ]
        for user, status in ((member, 403), (outsider, 404)):
            for method, path, body in requests:
                assert call(method, path, auth(user), json=body).status_code == status, path
            assert call("DELETE", f"/tasks/{task['id']}", auth(user)).status_code == 403
        assert db.query(models.UserGroup).count() == 2
        assert db.query(models.GroupTask).count() == 1
        assert call("POST", "/tasks/remove/999", auth(creator)).status_code == 404

    def test_profiles_only_show_shared_groups(self, creator, member, outsider, group, auth, call):
        path = f"/users/{creator.id}"
        assert len(call("GET", path, auth(member)).json()["groups"]) == 1
        assert call("GET", path, auth(outsider)).json()["groups"] == []

    def test_admins_manage_every_group(self, db, creator, member, group, make_user, auth, call):
        admin_user = make_user("admin", "ADMIN")
        admin = auth(admin_user)
        path = f"/groups/{group['id']}"
        task = call("POST", "/tasks/", auth(creator), json={"name": "tp1"}).json()
        membership = {"user_id": member.id, "group_id": group["id"], "role_id": 4}
        assert [item["id"] for item in call("GET", "/groups/", admin).json()] == [group["id"]]
        assert [item["id"] for item in call("GET", "/tasks/", admin).json()] == [task["id"]]
        assert call("GET", path, admin).status_code == 200
        assert len(call("GET", f"/users/{creator.id}", admin).json()["groups"]) == 1
        assert call("GET", f"/users/{admin_user.id}", admin).json()["groups"] == []
        assert call("POST", "/groups/remove_user", admin, json=membership).status_code == 200
        assert call("POST", "/groups/add_user", admin, json=membership).status_code == 200
        assignment = {"task_id": task["id"], "group_id": group["id"]}
        assigned = call("POST", "/tasks/assign", admin, json=assignment).json()
        assert call("POST", f"/tasks/remove/{assigned['id']}", admin).status_code == 200
        assert call("DELETE", f"/tasks/{task['id']}", admin).status_code == 200
        assert call("DELETE", path, admin).status_code == 200
        assert db.query(models.Group).count() == db.query(models.Task).count() == 0


def test_restarting_does_not_give_back_the_permissions_an_administrator_removed(db):
    def granted(name):
        role = role_crud.get_by_name(db, name)
        return {(p.object, p.action) for p in role_crud.get_permissions_for_role(db, role.id)}

    def remove(name, target, action):
        permission = permission_crud.get_permission_by_object_action(db, target, action)
        assert role_crud.delete_permission_from_role(db, role_crud.get_by_name(db, name).id, permission.id)

    original = granted("USER")
    remove("USER", "SCENARIO", "POST")
    remove("ADMIN", "PERMISSIONS", "POST")
    role_crud.delete(db, role_crud.get_by_name(db, "OPERATOR").id)

    # The next version adds a permission to two roles.
    new = {"object": "NUEVO", "action": "GET"}
    declared = {**ROLE_PERMISSIONS, **{name: [*ROLE_PERMISSIONS[name], new] for name in ("USER", "PROFESSOR")}}
    permission_crud.populate_roles_and_permissions(db, declared)

    assert granted("USER") == original - {("SCENARIO", "POST")} | {("NUEVO", "GET")}
    assert ("NUEVO", "GET") in granted("PROFESSOR")
    assert ("PERMISSIONS", "POST") in granted("ADMIN")
    assert granted("OPERATOR") == {(p["object"], p["action"]) for p in ROLE_PERMISSIONS["OPERATOR"]}
