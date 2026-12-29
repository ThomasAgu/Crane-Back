import unittest
from unittest.mock import Mock

from prometheus_client import CollectorRegistry, Counter, generate_latest

from api.services.monitoring.docker_metrics_exporter import (
    CONTAINER_UP,
    CONTAINER_RESTART_COUNT,
    _remove_container_metrics,
    collect_container_metrics,
    _increment_counter,
    extract_container_stats,
    last_counter_values,
)


class DockerMetricsExporterTests(unittest.TestCase):
    def test_extract_container_metrics_from_docker_stats(self):
        stats = {
            "cpu_stats": {
                "cpu_usage": {"total_usage": 2_500_000_000},
            },
            "memory_stats": {
                "usage": 1000,
                "limit": 4000,
                "stats": {"inactive_file": 250},
            },
            "networks": {
                "eth0": {"tx_bytes": 100, "rx_bytes": 200},
                "eth1": {"tx_bytes": 30, "rx_bytes": 40},
            },
            "blkio_stats": {
                "io_service_bytes_recursive": [
                    {"op": "Read", "value": 500},
                    {"op": "Write", "value": 600},
                    {"op": "Sync", "value": 900},
                ],
            },
        }

        metrics = extract_container_stats(stats)

        self.assertEqual(metrics["cpu_seconds"], 2.5)
        self.assertEqual(metrics["memory_used"], 750)
        self.assertEqual(metrics["memory_limit"], 4000)
        self.assertEqual(metrics["net_upload"], 130)
        self.assertEqual(metrics["net_download"], 240)
        self.assertEqual(metrics["block_read"], 500)
        self.assertEqual(metrics["block_write"], 600)

    def test_missing_optional_docker_stats_return_zero_values(self):
        metrics = extract_container_stats({})

        self.assertEqual(set(metrics.values()), {0.0})

    def test_cumulative_docker_counters_export_as_monotonic_prometheus_counters(self):
        registry = CollectorRegistry()
        counter = Counter(
            "test_container_cpu_seconds",
            "Test CPU time.",
            ("name",),
            registry=registry,
        )
        container_id = "test-container-counter"
        label_values = ("test-container",)
        key = ("test-cpu", container_id)
        try:
            _increment_counter(
                counter,
                "test-cpu",
                container_id,
                label_values,
                12,
            )
            _increment_counter(
                counter,
                "test-cpu",
                container_id,
                label_values,
                15,
            )
            _increment_counter(
                counter,
                "test-cpu",
                container_id,
                label_values,
                2,
            )
            output = generate_latest(registry).decode()
        finally:
            last_counter_values.pop(key, None)

        self.assertIn(
            'test_container_cpu_seconds_total{name="test-container"} 17.0',
            output,
        )

    def test_stopped_container_is_exported_as_down_without_reading_stats(self):
        labels = ("42", "web", "crane-web-1", "/docker/stopped-id", "image")
        container = Mock()
        container.id = "stopped-id"
        container.name = "crane-web-1"
        container.labels = {"crane_app_id": "42", "crane_service": "web"}
        container.attrs = {
            "Config": {"Image": "image"},
            "State": {"Status": "exited"},
            "RestartCount": 2,
        }
        client = Mock()
        client.containers.list.return_value = [container]

        try:
            collect_container_metrics(client)
            container.reload.assert_called_once()
            client.containers.list.assert_called_once_with(
                all=True,
                filters={"label": "crane_app_id"},
            )
            container.stats.assert_not_called()
            self.assertEqual(CONTAINER_UP.labels(*labels)._value.get(), 0)
            self.assertEqual(
                CONTAINER_RESTART_COUNT.labels(*labels)._value.get(),
                2,
            )
        finally:
            _remove_container_metrics(labels)


if __name__ == "__main__":
    unittest.main()
