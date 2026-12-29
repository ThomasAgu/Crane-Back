"""Files generated for each app: Compose, scrape targets and alert rules."""
import pytest
import yaml

from api.db import models
from api.schemas.app import App, Service
from api.services import generator_service
from api.services.generator_service import docker_compose_generator


def generate(*services, **values):
    app = App(id=7, name="demo-7", services=[Service(**service) for service in services], **values)
    return docker_compose_generator(app)


def test_minimal_service():
    result = generate({"name": "web", "image": "nginx"})
    compose = result["yaml"][0]
    assert result["hosts"] == ["demo-7-web.docker.localhost"]
    assert compose["services"]["web"] == {
        "image": "nginx",
        "networks": ["crane-net"],
        "labels": [
            "a.label.name=demo-7",
            "traefik.http.routers.demo-7-web.rule=Host(`demo-7-web.docker.localhost`)",
            "crane_app_id=7",
            "crane_service=web",
        ],
        "restart": "unless-stopped",
        "working_dir": "/app",
    }
    assert compose["networks"] == {
        "prometheus-net": {"name": "crane-prometheus-net", "external": True},
        "crane-net": {},
    }


def test_file_on_disk_is_the_generated_compose(isolated_files):
    result = generate({"name": "web", "image": "nginx"})
    assert result["path"] == isolated_files / "api/files/temp/demo-7/docker-compose.yml"
    assert list(yaml.safe_load_all(result["path"].read_text(encoding="utf-8"))) == result["yaml"]


def test_full_service():
    result = generate({
        "name": "api",
        "image": "node:22",
        "command": "node index.js",
        "ports": ["8080:80", "9000"],
        "volumes": [{"path": "datos:/data"}, {"path": "sin-separador"}, {"path": "/:/:/x"}],
        "networks": [{"name": "red interna"}, {"name": "crane-net"}],
        "labels": ["equipo=a"],
        "environment": {"DB_HOST": "db"},
        "restart_policy": "always",
        "resources": {"limits": {"cpus": "0.5"}},
    })
    compose = result["yaml"][0]
    service = compose["services"]["api"]
    assert service["command"] == "node index.js"
    assert service["ports"] == ["8080:80", "9000"]
    assert service["volumes"] == ["datos:/data"]
    assert service["networks"] == ["red_interna", "crane-net"]
    assert service["labels"][0] == "equipo=a"
    assert service["environment"] == {"DB_HOST": "db"}
    assert service["restart"] == "always"
    assert service["deploy"] == {"resources": {"limits": {"cpus": "0.5"}}}
    assert compose["networks"]["red_interna"] == {"driver": "bridge"}


def test_empty_limits_and_unnamed_scripts_are_omitted():
    compose = generate({
        "name": "api",
        "image": "node",
        "resources": {"limits": {}},
        "startup_scripts": [{"content": "x"}, {"name": "vacio.js"}],
    })["yaml"][0]
    service = compose["services"]["api"]
    assert "deploy" not in service
    assert service["configs"] == [{"source": "api-script-1", "target": "/app/vacio.js"}]
    assert compose["configs"] == {"api-script-1": {"content": "\n"}}


def test_services_keep_their_own_configuration_and_the_app_is_not_modified():
    app = App(id=7, name="demo-7", services=[
        Service(name="api", image="node"), Service(name="db", image="mysql"),
    ])
    before = app.model_dump()
    first, second = docker_compose_generator(app), docker_compose_generator(app)
    assert app.model_dump() == before
    assert first["yaml"] == second["yaml"]
    assert set(first["yaml"][0]["services"]) == {"traefik-proxy", "api", "db"}
    assert len(first["hosts"]) == 2


def test_missing_proxy_configuration_is_an_error(monkeypatch):
    monkeypatch.setattr(generator_service, "get_config", lambda _name: None)
    with pytest.raises(ValueError, match="proxy"):
        generate({"name": "web", "image": "nginx"})


def test_compose_files_are_only_removed_when_configured(monkeypatch):
    path = generate({"name": "web", "image": "nginx"})["path"]
    generator_service.docker_compose_remove("demo-7")
    assert path.exists()
    monkeypatch.setattr(generator_service, "REMOVE_TEMP_FILES", True)
    assert generator_service.docker_compose_remove("demo-7") == "App removed"
    assert not path.parent.exists()


def test_app_rules_file(db, make_user, make_app):
    app = make_app(make_user("ana"))
    assert generator_service.generate_app_rules_yml(app.id, db) == f"No alerts found for app_id {app.id}"
    db.add(models.CustomAlert(
        app_id=app.id, alert="Caida", expr="up == 0", for_time="1m",
        severity="critical", summary="s", description="d",
    ))
    db.commit()
    result = generator_service.generate_app_rules_yml(app.id, db)
    with open(result["path"], encoding="utf-8") as file:
        rule = yaml.safe_load(file)["groups"][0]["rules"][0]
    assert rule == {
        "alert": "Caida",
        "expr": "up == 0",
        "for": "1m",
        "labels": {"severity": "critical", "job": f"app-{app.id}"},
        "annotations": {"summary": "s", "description": "d"},
    }
