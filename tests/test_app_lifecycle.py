import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from api.services.apps import app_lifecycle
class AppStartTests(unittest.IsolatedAsyncioTestCase):
    async def test_start_refreshes_prometheus_target_after_compose_start(self):
        db = object()
        compose = SimpleNamespace(ps=Mock(), build=Mock(), up=Mock())
        app = SimpleNamespace(
            id=1,
            name="app1-1",
            current_scale=1,
            docker=SimpleNamespace(compose=compose),
        )
        proxy_route = SimpleNamespace(ip="172.21.0.6")

        with (
            patch.object(
                app_lifecycle,
                "get_app_with_docker",
                new=AsyncMock(return_value=app),
            ),
            patch.object(app_lifecycle, "check_app_startup", return_value=[]),
            patch.object(
                app_lifecycle,
                "get_router_dir",
                new=AsyncMock(return_value=proxy_route),
            ),
            patch.object(app_lifecycle, "prometheus_scrape_generator") as update_scrape,
            patch.object(app_lifecycle, "trigger_prometheus_reload") as reload_prometheus,
            patch.object(app_lifecycle, "replace_inherited_folders"),
            patch.object(app_lifecycle, "lost_its_networks", return_value=False),
            patch.object(app_lifecycle, "docker_compose_remove") as remove_compose,
            patch.object(app_lifecycle.AppCrud, "set_force_stop") as set_force_stop,
        ):
            result = await app_lifecycle.start(db, 1)

        compose.build.assert_called_once_with()
        compose.up.assert_called_once_with(detach=True, quiet=True)
        update_scrape.assert_called_once_with("app1-1", "172.21.0.6")
        reload_prometheus.assert_called_once_with()
        remove_compose.assert_called_once_with("app1-1")
        set_force_stop.assert_called_once_with(db, 1, False)
        self.assertEqual(result, {"message": "App app1-1 started"})


if __name__ == "__main__":
    unittest.main()
