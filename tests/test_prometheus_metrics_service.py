import unittest
from unittest.mock import patch

import httpx
from fastapi import HTTPException

from api.services.monitoring.prometheus_metrics_service import (
    _build_report,
    get_container_stats_report,
    _query_expression,
    _step_seconds,
)


class PrometheusMetricsReportTests(unittest.TestCase):
    def test_promql_scopes_queries_to_application_id(self):
        query = _query_expression("cpu_percentage", 42)

        self.assertIn('container_label_crane_app_id="42"', query)
        self.assertIn(
            'container_cpu_usage_seconds_total{container_label_crane_app_id="42"',
            query,
        )
        self.assertIn("rate(container_cpu_usage_seconds_total", query)
        self.assertIn("container_label_crane_service", query)

    def test_query_resolution_is_bounded_for_month_range(self):
        self.assertEqual(_step_seconds(1), 60)
        self.assertEqual(_step_seconds(24), 120)
        self.assertEqual(_step_seconds(24 * 30), 44 * 60)

    def test_build_report_converts_units_and_summarizes_metrics(self):
        timestamp = 1_700_000_000
        metric_series = {
            "cpu_percentage": 25,
            "memory_used": 50 * 1024 * 1024,
            "memory_limit": 100 * 1024 * 1024,
            "net_upload": 2 * 1024 * 1024,
            "net_download": 3 * 1024 * 1024,
            "block_read": 4 * 1024 * 1024,
            "block_write": 5 * 1024 * 1024,
        }
        query_results = {
            metric: [
                {
                    "metric": {
                        "name": "/crane-api-1",
                        "id": "/docker/test-id",
                        "container_label_crane_service": "api",
                    },
                    "values": [[timestamp, str(value)]],
                }
            ]
            for metric, value in metric_series.items()
        }

        report = _build_report(42, "1h", query_results)

        self.assertEqual(report["app_id"], 42)
        self.assertEqual(len(report["data_points"]), 1)
        point = report["data_points"][0]
        self.assertEqual(point["container"], "api")
        self.assertEqual(point["container_id"], "/docker/test-id")
        self.assertEqual(point["cpu_percentage"], 25)
        self.assertEqual(point["memory_percentage"], 50)
        self.assertEqual(point["memory_used_mb"], 50)
        self.assertEqual(point["memory_limit_mb"], 100)
        self.assertEqual(point["net_upload_mb"], 2)
        self.assertEqual(point["net_download_mb"], 3)
        self.assertEqual(point["block_read_mb"], 4)
        self.assertEqual(point["block_write_mb"], 5)
        self.assertEqual(report["summary"]["crane-api-1"]["avg_cpu"], 25)
        self.assertEqual(report["summary"]["crane-api-1"]["avg_memory"], 50)

    def test_build_report_returns_empty_shape_without_samples(self):
        report = _build_report(42, "1h", {})

        self.assertEqual(report["data_points"], [])
        self.assertIsNone(report["summary"])


class PrometheusMetricsQueryTests(unittest.IsolatedAsyncioTestCase):
    async def test_report_queries_all_metrics_with_bounded_resolution(self):
        requests = []

        async def handler(request):
            requests.append(request)
            return httpx.Response(
                200,
                json={
                    "status": "success",
                    "data": {"resultType": "matrix", "result": []},
                },
            )

        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        with patch(
            "api.services.monitoring.prometheus_metrics_service.httpx.AsyncClient",
            return_value=client,
        ):
            report = await get_container_stats_report(42, "1h", 1)

        self.assertEqual(len(requests), 7)
        self.assertTrue(
            all(request.url.params["step"] == "60s" for request in requests)
        )
        self.assertTrue(
            all(
                'container_label_crane_app_id="42"'
                in request.url.params["query"]
                for request in requests
            )
        )
        self.assertEqual(report["data_points"], [])

    async def test_unavailable_prometheus_returns_service_unavailable(self):
        async def handler(request):
            return httpx.Response(502)

        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        with patch(
            "api.services.monitoring.prometheus_metrics_service.httpx.AsyncClient",
            return_value=client,
        ):
            with self.assertRaises(HTTPException) as error:
                await get_container_stats_report(42, "1h", 1)

        self.assertEqual(error.exception.status_code, 503)


if __name__ == "__main__":
    unittest.main()
