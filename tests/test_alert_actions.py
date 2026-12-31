"""Alertmanager webhook: from the notification to the action on the app."""
import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest
import yaml

from api.config.constants import ALERTMANAGER_KEY_FILE
from api.db import models
from api.db.crud import action_crud
from api.services.alerts import alert_actions, alert_messages, alert_webhook, alertmanager_access
from api.services.apps import app_lifecycle, app_queries
from conftest import REPOSITORY_ROOT


@pytest.fixture
def docker_actions(monkeypatch):
    actions = Mock(start=AsyncMock(), scale=AsyncMock())
    monkeypatch.setattr(app_lifecycle, "scale", actions.scale)
    monkeypatch.setattr(app_lifecycle, "is_isolated", lambda _app_id: False)
    monkeypatch.setattr(alert_actions, "start", actions.start)
    monkeypatch.setattr(alert_actions, "scale", actions.scale)
    return actions


@pytest.fixture
def rules(monkeypatch):
    configured = {}
    monkeypatch.setattr(alert_webhook, "get_opa_raw_data", lambda _name: {"result": configured})
    return configured


@pytest.fixture
def app(make_user, make_app):
    return make_app(make_user("ana"), current_scale=1, min_scale=1, max_scale=2)


@pytest.fixture
def notify(call):
    def send(status="firing", name="Caida", **labels):
        alert = {"status": status, "labels": {"alertname": name, **labels}, "fingerprint": "f"}
        alertmanager_access.ensure_key()
        key = Path(ALERTMANAGER_KEY_FILE).read_text()
        response = call("POST", "/monitoring/alert", {"Authorization": f"Bearer {key}"}, json={
            "status": status, "groupLabels": {}, "alerts": [alert],
        })
        assert response.status_code == 200
        return response

    return send


def test_global_rule_runs_once_per_state_change(db, app, rules, docker_actions, notify):
    rules["Caida"] = {"firing": "stop_app", "resolved": "start_app"}
    for _ in range(2):
        notify(job=f"demo-{app.id}")
    docker_actions.scale.assert_awaited_once()
    assert docker_actions.scale.await_args.args[1:] == (app.id, 0)
    notify("resolved", job=f"demo-{app.id}")
    docker_actions.start.assert_awaited_once()
    history = db.query(models.AlertHistory).order_by(models.AlertHistory.id)
    assert [record.status for record in history] == ["firing", "resolved"]


def test_custom_alert_actions(db, app, rules, docker_actions, notify):
    db.add(models.CustomAlert(
        app_id=app.id, alert="Lenta", expr="x", for_time="1m", severity="warning", summary="s",
        description="d", firing_action="scale_app", resolved_action="deescalate_app",
        overrides_global_alert="Caida",
    ))
    db.commit()
    notify(name="Lenta", app_id=app.id)
    db.refresh(app)
    assert app.current_scale == 2
    notify("resolved", name="Lenta", app_id=app.id)
    db.refresh(app)
    assert app.current_scale == 1

    rules["Caida"] = {"firing": "stop_app"}
    docker_actions.scale.reset_mock()
    notify(job=f"demo-{app.id}")
    docker_actions.scale.assert_not_awaited()


def test_only_its_own_alerts_act_on_an_app_its_user_stopped(db, app, rules, docker_actions, notify):
    app.force_stop = True
    db.add(models.CustomAlert(
        app_id=app.id, alert="Propia", expr="x", for_time="1m", severity="warning", summary="s",
        description="d", firing_action="start_app",
    ))
    db.commit()
    rules["Caida"] = {"firing": "start_app", "resolved": "deescalate_app"}
    for status in ("firing", "firing", "resolved"):
        notify(status, job=f"demo-{app.id}")
    docker_actions.start.assert_not_awaited()
    docker_actions.scale.assert_not_awaited()
    assert db.query(models.AlertHistory).count() == 2

    notify(name="Propia", app_id=app.id)
    docker_actions.start.assert_awaited_once()


def test_alerts_that_cannot_be_matched_are_ignored(db, app, rules, docker_actions, notify):
    rules["Caida"] = {"firing": "stop_app"}
    notify(job="sin-numero")
    notify(job="demo-999")
    notify(name="", job=f"demo-{app.id}")
    assert db.query(models.AlertHistory).count() == 0
    notify(name="Desconocida", job=f"demo-{app.id}")
    docker_actions.scale.assert_not_awaited()


EVENT = alert_actions.AlertEvent("Lenta", "firing", "Tarda más de un segundo")


def run(action, db, app, event=EVENT):
    asyncio.run(alert_actions.run_action(action, db, app, event))


@pytest.mark.parametrize("action,before,scales,after", [
    ("start_app", 1, [], 1),
    ("stop_app", 1, [0], 1),
    ("scale_app", 1, [2], 2),
    ("scale_app", 2, [], 2),
    ("deescalate_app", 2, [1], 1),
    ("deescalate_app", 1, [], 1),
    ("restart_app", 2, [0, 2], 2),
    ("do_nothing", 1, [], 1),
])
def test_actions_that_change_the_app(db, app, docker_actions, action, before, scales, after):
    app.current_scale = before
    db.commit()
    run(action, db, app)
    assert [call.args[2] for call in docker_actions.scale.await_args_list] == scales
    assert docker_actions.start.await_count == (action == "start_app")
    db.refresh(app)
    assert app.current_scale == after
    assert db.query(models.Notification).count() == 0


def test_the_minimum_is_never_zero(db, app, docker_actions):
    app.min_scale, app.current_scale = 0, 2
    db.commit()
    run("deescalate_app", db, app)
    assert docker_actions.scale.await_args.args[2] == 1


def test_going_back_to_the_minimum_is_saved(db, app, monkeypatch):
    docker = Mock()
    monkeypatch.setattr(app_queries, "get_docker_client", AsyncMock(return_value=docker))
    docker.compose.ps.return_value = []
    app.current_scale = 2
    db.commit()
    run("deescalate_app", db, app)
    docker.compose.up.assert_called_once_with(detach=True, quiet=True, scales={"api": 1})
    db.refresh(app)
    assert (app.current_scale, json.loads(app.services)[0]["name"]) == (1, "api")


def test_a_fixed_port_explains_why_the_app_does_not_scale(db, make_app, app, monkeypatch):
    docker = Mock()
    monkeypatch.setattr(app_queries, "get_docker_client", AsyncMock(return_value=docker))
    monkeypatch.setattr(app_lifecycle, "is_isolated", lambda _app_id: False)
    fixed = make_app(app.user, "fija", max_scale=3, current_scale=1, services=[
        {"name": "web", "image": "nginx", "ports": ["8080:80"]},
    ])
    run("scale_app", db, fixed)
    docker.compose.up.assert_not_called()
    db.refresh(fixed)
    assert fixed.current_scale == 1
    notice = db.query(models.Notification).one()
    assert (notice.user_id, notice.name) == (app.user_id, "No se pudo actuar sobre 'fija'")
    assert "puerto fijo 8080" in notice.description and "'80'" in notice.description


def test_other_failures_are_not_hidden(db, app, docker_actions):
    docker_actions.start.side_effect = RuntimeError("sin docker")
    with pytest.raises(RuntimeError):
        run("start_app", db, app)


@pytest.mark.parametrize("status,title,text", [
    ("firing", "Alerta en 'demo': Lenta", "Se activó la alerta 'Lenta' de la aplicación 'demo'. Tarda más de un segundo"),
    ("resolved", "Alerta resuelta en 'demo': Lenta", "Se resolvió la alerta 'Lenta' de la aplicación 'demo'."),
])
def test_notifies_the_owner(db, app, status, title, text):
    run("notify_owner", db, app, alert_actions.AlertEvent("Lenta", status, "Tarda más de un segundo"))
    notice = db.query(models.Notification).one()
    assert (notice.user_id, notice.name, notice.description) == (app.user_id, title, text)


def test_notifies_the_active_administrators(db, app, make_user):
    admins = {make_user("admin", "ADMIN", "USER").id, make_user("otra", "ADMIN").id}
    make_user("baja", "ADMIN", is_active=False)
    run("notify_admins", db, app)
    assert {notice.user_id for notice in db.query(models.Notification)} == admins
    assert db.query(models.Notification).count() == 2


def test_the_email_is_optional_and_its_failures_do_not_stop_the_notification(db, app, monkeypatch):
    send = Mock(side_effect=OSError("sin red"))
    monkeypatch.setattr(alert_messages, "send_email", send)
    run("notify_owner", db, app)
    send.assert_not_called()
    monkeypatch.setattr(alert_messages, "email_is_configured", lambda: True)
    run("notify_owner", db, app)
    assert send.call_args.args[:2] == ("ana@example.com", "CRANE: Alerta en 'demo': Lenta")
    assert db.query(models.Notification).count() == 2


def test_the_offered_actions_are_the_ones_that_exist(db):
    assert [action.name for action in action_crud.get_all(db)] == list(alert_actions.ACTIONS)
    rules = json.loads((REPOSITORY_ROOT / "api/files/rules/policy/alert.json").read_text(encoding="utf-8"))
    assert {name for rule in rules.values() for name in rule.values()} <= set(alert_actions.ACTIONS)


def test_old_actions_are_replaced_in_the_saved_alerts(db, app):
    current = [{"name": a.name, "description": a.description} for a in action_crud.get_all(db)]
    db.add_all([models.Action(name="trigger_backup", description="Backup"), models.CustomAlert(
        app_id=app.id, alert="Vieja", expr="x", for_time="1m", severity="warning", summary="s", description="d",
        firing_action="increase_cpu_limit", resolved_action="trigger_backup",
    ), models.CustomAlert(
        app_id=app.id, alert="Actual", expr="x", for_time="1m", severity="warning", summary="s", description="d",
        firing_action="notify_admin", resolved_action="scale_app",
    )])
    db.commit()
    for _ in range(2):
        action_crud.sync(db, current)
        assert [action.name for action in action_crud.get_all(db)] == [action["name"] for action in current]
        assert [(a.firing_action, a.resolved_action) for a in db.query(models.CustomAlert)] == [
            ("increase_resources", "do_nothing"), ("notify_admins", "scale_app"),
        ]


def test_only_alertmanager_can_send_alerts(db, app, call, rules):
    body = {"status": "firing", "groupLabels": {}, "alerts": []}
    for headers in ({}, {"Authorization": "Bearer "}, {"Authorization": "Bearer otra"}):
        assert call("POST", "/monitoring/alert", headers, json=body).status_code == 401
    alertmanager_access.ensure_key()
    key = Path(ALERTMANAGER_KEY_FILE).read_text()
    alertmanager_access.ensure_key()
    assert Path(ALERTMANAGER_KEY_FILE).read_text() == key and len(key) > 30
    for headers in ({}, {"Authorization": "Bearer otra"}, {"Authorization": key}):
        assert call("POST", "/monitoring/alert", headers, json=body).status_code == 401
    assert call("POST", "/monitoring/alert", {"Authorization": f"Bearer {key}"}, json=body).status_code == 200


def test_alertmanager_is_told_to_read_the_key():
    for file in (REPOSITORY_ROOT / ALERTMANAGER_KEY_FILE).parent.glob("alertmanager*.yml"):
        [receiver] = yaml.safe_load(file.read_text(encoding="utf-8"))["receivers"]
        [webhook] = receiver["webhook_configs"]
        assert webhook["http_config"]["authorization"] == {"credentials_file": "/config/api_key"}
