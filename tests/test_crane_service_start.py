import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from api.services.apps import crane_service
class CraneServiceStartTests(unittest.IsolatedAsyncioTestCase):
    async def test_start_refreshes_prometheus_target_after_compose_start(self):
        db = object()
        compose = SimpleNamespace(build=Mock(), up=Mock())
        app = SimpleNamespace(
            id=1,
            name="app1-1",
            docker=SimpleNamespace(compose=compose),
        )
        proxy_route = SimpleNamespace(ip="172.21.0.6")

        with (
            patch.object(
                crane_service,
                "get_app_with_docker",
                new=AsyncMock(return_value=app),
            ),
            patch.object(
                crane_service.asyncio,
                "to_thread",
                new=AsyncMock(return_value=[]),
            ),
            patch.object(
                crane_service,
                "get_router_dir",
                new=AsyncMock(return_value=proxy_route),
            ),
            patch.object(crane_service, "prometheus_scrape_generator") as update_scrape,
            patch.object(crane_service, "trigger_prometheus_reload") as reload_prometheus,
            patch.object(crane_service, "docker_compose_remove") as remove_compose,
        ):
            result = await crane_service.start(db, 1)

        compose.build.assert_called_once_with()
        compose.up.assert_called_once_with(detach=True)
        update_scrape.assert_called_once_with("app1-1", "172.21.0.6")
        reload_prometheus.assert_called_once_with()
        remove_compose.assert_called_once_with("app1-1")
        self.assertEqual(result, {"message": "App app1-1 started"})


if __name__ == "__main__":
    unittest.main()
