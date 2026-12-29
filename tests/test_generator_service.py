import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from api.schemas.app import App, Service
from api.services.apps.generator_service import (
    docker_compose_generator,
    prometheus_scrape_generator,
    prometheus_scrape_remove,
)


class ComposeGeneratorTests(unittest.TestCase):
    def test_application_proxy_gets_app_identity_labels(self):
        app = App(
            id=10,
            name="demo-10",
            services=[Service(name="api", image="example/api")],
        )
        proxy_config = {
            "name": "traefik-proxy",
            "image": "traefik:latest",
            "command": [],
            "ports": [],
            "volumes": [],
            "networks": ["crane-net", "prometheus-net"],
            "labels": {"traefik.enable": "true"},
        }

        with tempfile.TemporaryDirectory() as temporary_directory:
            with (
                patch("pathlib.Path.cwd", return_value=Path(temporary_directory)),
                patch(
                    "api.services.apps.generator_service.get_config",
                    return_value=proxy_config,
                ),
            ):
                compose = docker_compose_generator(app)

        generated_proxy = compose["yaml"][0]["services"]["traefik-proxy"]
        self.assertEqual(generated_proxy["labels"]["crane_app_id"], "10")
        self.assertEqual(generated_proxy["labels"]["crane_service"], "application")
        self.assertEqual(generated_proxy["restart"], "unless-stopped")

    def test_startup_scripts_do_not_depend_on_host_paths(self):
        script = {"name": "index.js", "content": "console.log(`${process.version}`)"}
        app = App(
            id=10,
            name="demo-10",
            services=[Service(name="api", image="node", startup_scripts=[script])],
        )
        with tempfile.TemporaryDirectory() as directory:
            with patch("pathlib.Path.cwd", return_value=Path(directory)):
                compose = docker_compose_generator(app)["yaml"][0]

        service = compose["services"]["api"]
        self.assertNotIn("volumes", service)
        self.assertEqual(service["configs"][0]["target"], "/app/index.js")
        self.assertEqual(
            compose["configs"][service["configs"][0]["source"]]["content"],
            "console.log(`$${process.version}`)",
        )

    def test_scrape_jobs_are_added_updated_and_removed(self):
        with tempfile.TemporaryDirectory() as directory:
            with patch("pathlib.Path.cwd", return_value=Path(directory)):
                prometheus_scrape_generator("one", "10.0.0.1")
                prometheus_scrape_generator("two", "10.0.0.2")
                prometheus_scrape_generator("one", "10.0.0.3")
                result = prometheus_scrape_remove("two")

        self.assertEqual(len(result["scrape_configs"]), 1)
        self.assertEqual(
            result["scrape_configs"][0]["static_configs"], [{"targets": ["10.0.0.3:8080"]}]
        )


if __name__ == "__main__":
    unittest.main()
