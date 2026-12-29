import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from api.services.alerts import alert_actions, alert_webhook
class AlertActionRetryTests(unittest.IsolatedAsyncioTestCase):
    async def test_global_alert_override_skips_global_history_and_actions(self):
        notification = {
            "status": "firing",
            "groupLabels": {"alertname": "service_down"},
            "alerts": [
                {
                    "status": "firing",
                    "labels": {
                        "alertname": "service_down",
                        "job": "app1-2",
                    },
                    "annotations": {},
                    "fingerprint": "global-fingerprint",
                }
            ],
        }

        with (
            patch.object(
                alert_webhook,
                "get_opa_raw_data",
                return_value={"result": {}},
            ),
            patch.object(
                alert_webhook,
                "get_app_context",
                new=AsyncMock(return_value=(2, SimpleNamespace(id=2))),
            ),
            patch.object(
                alert_webhook,
                "_is_global_alert_overridden",
                return_value=True,
            ),
            patch.object(
                alert_webhook.AlertHistoryCrud,
                "record_alert_state",
            ) as record_state,
            patch.object(
                alert_webhook,
                "_execute_alert_action",
                new=AsyncMock(),
            ) as execute_action,
        ):
            await alert_webhook.manage_alert(object(), notification)

        record_state.assert_not_called()
        execute_action.assert_not_awaited()

    async def test_custom_alert_is_not_suppressed_by_global_override(self):
        notification = {
            "status": "firing",
            "groupLabels": {"alertname": "service_down_custom"},
            "alerts": [
                {
                    "status": "firing",
                    "labels": {
                        "alertname": "service_down_custom",
                        "app_id": 2,
                        "job": "app1-2",
                    },
                    "annotations": {},
                    "fingerprint": "custom-fingerprint",
                }
            ],
        }

        with (
            patch.object(
                alert_webhook,
                "get_opa_raw_data",
                return_value={"result": {}},
            ),
            patch.object(
                alert_webhook,
                "get_app_context",
                new=AsyncMock(return_value=(2, SimpleNamespace(id=2))),
            ),
            patch.object(
                alert_webhook,
                "_is_global_alert_overridden",
            ) as is_overridden,
            patch.object(
                alert_webhook,
                "_resolve_alert_action",
                return_value=(SimpleNamespace(id=4), "do_nothing"),
            ),
            patch.object(
                alert_webhook.AlertHistoryCrud,
                "has_active_alert_instances",
                return_value=False,
            ),
            patch.object(
                alert_webhook.AlertHistoryCrud,
                "record_alert_state",
                return_value=(None, False),
            ) as record_state,
        ):
            await alert_webhook.manage_alert(object(), notification)

        is_overridden.assert_not_called()
        record_state.assert_called_once()

    async def test_start_action_delegates_to_app_start(self):
        db = object()
        app = SimpleNamespace(id=1, force_stop=False)

        with patch.object(alert_actions, "start", new=AsyncMock()) as start:
            await alert_actions.start_app(db, app)

        start.assert_awaited_once_with(db, app.id)

    async def test_start_action_respects_force_stop(self):
        db = object()
        app = SimpleNamespace(id=1, force_stop=True)

        with patch.object(alert_actions, "start", new=AsyncMock()) as start:
            await alert_actions.start_app(db, app)

        start.assert_not_awaited()

    async def test_repeated_firing_notification_retries_start_action(self):
        db = object()
        app = SimpleNamespace(id=1)
        custom_alert = SimpleNamespace(id=3)
        notification = {
            "status": "firing",
            "groupLabels": {"alertname": "Alerta custom"},
            "alerts": [
                {
                    "status": "firing",
                    "labels": {
                        "alertname": "Alerta custom",
                        "app_id": "1",
                        "job": "app1",
                        "severity": "warning",
                    },
                    "annotations": {},
                    "fingerprint": "fingerprint-1",
                }
            ],
        }

        start_action = AsyncMock()
        with (
            patch.object(
                alert_webhook,
                "get_opa_raw_data",
                return_value={"result": {}},
            ),
            patch.object(
                alert_webhook,
                "get_app_context",
                new=AsyncMock(return_value=(1, app)),
            ),
            patch.object(
                alert_webhook,
                "_resolve_alert_action",
                return_value=(custom_alert, "start_app"),
            ),
            patch.object(
                alert_webhook.AlertHistoryCrud,
                "has_active_alert_instances",
                return_value=True,
            ),
            patch.object(
                alert_webhook.AlertHistoryCrud,
                "record_alert_state",
                return_value=(None, False),
            ),
            patch.dict(alert_actions.ACTIONS, start_app=start_action),
        ):
            await alert_webhook.manage_alert(db, notification)

        start_action.assert_awaited_once_with(db, app)

if __name__ == "__main__":
    unittest.main()
