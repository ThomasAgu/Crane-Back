import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from api.schemas.app import App, Service
from api.services.generator_service import docker_compose_generator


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
                    "api.services.generator_service.get_config",
                    return_value=proxy_config,
                ),
            ):
                compose = docker_compose_generator(app)

        generated_proxy = compose["yaml"][0]["services"]["traefik-proxy"]
        self.assertEqual(generated_proxy["labels"]["crane_app_id"], "10")
        self.assertEqual(generated_proxy["labels"]["crane_service"], "application")
        self.assertEqual(generated_proxy["restart"], "unless-stopped")


if __name__ == "__main__":
    unittest.main()
