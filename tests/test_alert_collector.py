import unittest
from unittest.mock import AsyncMock, Mock

from api.services.scenarios.alert_collector import AlertCollector, AlertEvent


class AlertCollectorTests(unittest.IsolatedAsyncioTestCase):
    def test_ignores_overridden_global_alert_but_keeps_app_scoped_alert(self):
        collector = AlertCollector(
            app_name="demo",
            app_id=10,
            project_name="demo-10",
            overridden_global_alerts={"service_down"},
        )

        self.assertFalse(
            collector._is_relevant(
                {"alertname": "service_down", "job": "demo-10"}
            )
        )
        self.assertTrue(
            collector._is_relevant(
                {
                    "alertname": "service_down",
                    "app_id": "10",
                    "job": "demo-10",
                }
            )
        )

    def test_merges_persisted_events_without_duplicates(self):
        collector = AlertCollector("demo", app_id=10)
        event = AlertEvent(
            name="container_restarted",
            status="firing",
            severity="warning",
            labels={"app_id": "10"},
            annotations={},
            starts_at="2026-11-23T12:00:00",
            ends_at=None,
            fingerprint="fingerprint-1",
        )

        collector.merge_events([event, event])

        self.assertEqual(len(collector.get_events()), 1)

    async def test_fetches_all_alerts_and_keeps_only_alerts_for_this_app(self):
        response = Mock()
        response.json.return_value = [
            {
                "fingerprint": "container-alert",
                "status": {"state": "firing"},
                "labels": {
                    "alertname": "container_down",
                    "container_label_crane_app_id": "10",
                    "container_label_crane_service": "web",
                },
                "annotations": {},
            },
            {
                "fingerprint": "scrape-alert",
                "status": {"state": "firing"},
                "labels": {
                    "alertname": "service_down",
                    "job": "demo-10",
                },
                "annotations": {},
            },
            {
                "fingerprint": "restart-alert",
                "status": {"state": "firing"},
                "labels": {
                    "alertname": "container_restarted",
                    "app_id": "10",
                    "service": "web",
                },
                "annotations": {},
            },
            {
                "fingerprint": "other-app",
                "status": {"state": "firing"},
                "labels": {
                    "alertname": "service_down",
                    "job": "unrelated-11",
                },
                "annotations": {},
            },
            {
                "fingerprint": "unscoped-alert",
                "status": {"state": "firing"},
                "labels": {"alertname": "global_unscoped"},
                "annotations": {},
            },
        ]
        response.raise_for_status = Mock()
        client = Mock()
        client.get = AsyncMock(return_value=response)
        collector = AlertCollector(
            app_name="demo",
            app_id=10,
            project_name="demo-10",
        )

        await collector._fetch_alerts(client)

        client.get.assert_awaited_once_with(collector.alertmanager_url)
        self.assertEqual(
            [event.name for event in collector.get_events()],
            ["container_down", "service_down", "container_restarted"],
        )


if __name__ == "__main__":
    unittest.main()
