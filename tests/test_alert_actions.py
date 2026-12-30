"""Alertmanager webhook: from the notification to the action on the app."""
import asyncio
import json
from unittest.mock import AsyncMock, Mock

import pytest

from api.db import models
from api.services.alerts import alert_actions, alert_webhook
@pytest.fixture
def docker_actions(monkeypatch):
    actions = Mock(start=AsyncMock(), scale=AsyncMock())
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
        response = call("POST", "/monitoring/alert", json={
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


async def _run(action, db, app):
    await alert_actions.ACTIONS[action](db, app)


@pytest.mark.parametrize("action,scales", [
    ("start_app", []),
    ("stop_app", [0]),
    ("scale_app", [2]),
    ("deescalate_app", []),
    ("restart_app", [0, 1]),
    ("isolate_app", [1]),
])
def test_actions_that_change_the_app(db, app, docker_actions, action, scales):
    asyncio.run(_run(action, db, app))
    assert [call.args[2] for call in docker_actions.scale.await_args_list] == scales
    assert docker_actions.start.await_count == (action == "start_app")


def test_limits_of_the_actions(db, app, docker_actions):
    app.max_scale = 1
    db.commit()
    asyncio.run(_run("scale_app", db, app))
    docker_actions.scale.assert_not_awaited()


def test_every_offered_action_can_run(db, app, docker_actions):
    for action in db.query(models.Action).all():
        app.services, app.hosts = json.dumps([]), json.dumps([])
        asyncio.run(_run(action.name, db, app))
