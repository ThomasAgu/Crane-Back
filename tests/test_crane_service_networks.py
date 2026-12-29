import unittest
from types import SimpleNamespace
from unittest.mock import patch

from api.services.apps.crane_service import get_router_dir


class RouterDirectoryNetworkTests(unittest.IsolatedAsyncioTestCase):
    async def test_uses_legacy_prometheus_network_for_existing_apps(self):
        proxy = SimpleNamespace(
            name="app-1-traefik-proxy-1",
            network_settings=SimpleNamespace(
                networks={
                    "prometheus-net": SimpleNamespace(ip_address="172.20.0.4")
                },
                ports={"80/tcp": [{"host_port": "49152"}]},
            ),
        )
        docker_client = SimpleNamespace(ps=lambda filters: [proxy])

        with patch(
            "api.services.apps.crane_service.PROMETHEUS_NETWORK_NAME",
            "crane-prometheus-net",
        ):
            result = await get_router_dir("app-1", docker_client)

        self.assertEqual(result.ip, "172.20.0.4")
        self.assertEqual(result.status, "Running")

    async def test_missing_prometheus_network_returns_degraded_status(self):
        proxy = SimpleNamespace(
            name="app-1-traefik-proxy-1",
            network_settings=SimpleNamespace(networks={}, ports={}),
        )
        docker_client = SimpleNamespace(ps=lambda filters: [proxy])

        result = await get_router_dir("app-1", docker_client)

        self.assertIsNone(result.ip)
        self.assertEqual(result.status, "Degraded")


if __name__ == "__main__":
    unittest.main()
