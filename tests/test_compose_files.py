"""Ports that the Compose files of CRANE publish on the computer."""
from pathlib import Path

import yaml

ROOT = Path(__file__).parent.parent
FILES = ("docker-compose.yml", "api/files/monitoring/docker-compose.yml", "api/files/rules/docker-compose.yml")


def test_crane_is_only_published_on_this_computer_and_opa_is_not_published():
    ports = {}
    for file in FILES:
        for name, service in yaml.safe_load((ROOT / file).read_text(encoding="utf-8"))["services"].items():
            ports[name] = service.get("ports", [])
    assert ports["api"] == ["127.0.0.1:8000:8000"]
    assert all(port.startswith("127.0.0.1:") for published in ports.values() for port in published)
    assert ports["opa"] == []
