"""Files generated for each app: Compose, scrape targets and alert rules."""
from types import SimpleNamespace

import pytest
import yaml

from api.schemas.app import App, Service
from api.services.apps import generator_service
from api.services.apps.generator_service import docker_compose_generator, portable_compose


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
    }
    assert compose["networks"] == {
        "prometheus-net": {"name": "crane-prometheus-net", "external": True},
        "crane-net": {},
    }


def test_file_on_disk_is_the_generated_compose(isolated_files):
    result = generate({"name": "web", "image": "nginx"})
    assert result["path"] == isolated_files / "api/files/temp/demo-7/docker-compose.yml"
    assert list(yaml.safe_load_all(result["path"].read_text(encoding="utf-8"))) == result["yaml"]


@pytest.mark.parametrize("path,expected", [
    ("datos:/data", ["datos:/data"]),
    ("/srv/datos:/data:ro", ["/srv/datos:/data:ro"]),
    ("/data", ["/data"]),
    ("/:/data", ["/data"]),
    ("/:/data:ro", ["/data"]),
    ("//:/data", ["/data"]),
    ("/srv/../:/data", ["/data"]),
    ("/:/:/data", ["/data"]),
    ("/:/", None),
    ("/", None),
    ("sin-separador", None),
    ("", None),
])
def test_never_mounts_the_root_of_the_host(path, expected):
    result = generate({"name": "db", "image": "mysql", "volumes": [{"path": path}]})
    assert result["yaml"][0]["services"]["db"].get("volumes") == expected


@pytest.mark.parametrize("port,expected", [
    ("80", "127.0.0.1::80"),
    ("90-91", "127.0.0.1::90-91"),
    ("8080:80", "127.0.0.1:8080:80"),
    ("5353:53/udp", "127.0.0.1:5353:53/udp"),
    ("0.0.0.0:8080:80", "127.0.0.1:8080:80"),
    ("192.168.0.10::80", "127.0.0.1::80"),
    ("[::]:8080:80", "127.0.0.1:8080:80"),
])
def test_ports_are_only_published_on_this_computer(port, expected):
    services = generate({"name": "web", "image": "nginx", "ports": [port]})["yaml"][0]["services"]
    assert services["web"]["ports"] == [expected]


def test_traefik_is_local_and_has_no_dashboard():
    proxy = generate({"name": "web", "image": "nginx"})["yaml"][0]["services"]["traefik-proxy"]
    assert proxy["ports"] == ["127.0.0.1::80"]
    assert not any(option.startswith("--api") for option in proxy["command"])
    assert "--metrics.prometheus=true" in proxy["command"]


def test_apps_cannot_read_the_environment_of_the_api():
    secret = "${JWT_SECRET} $ADMIN_PASSWORD"
    result = generate({
        "name": "web", "image": secret, "command": secret, "ports": ["${PORT}:80"], "labels": [secret],
        "volumes": [{"path": "${HOME}:/data"}], "environment": {"CLAVE": secret},
        "resources": {"limits": {"memory": secret}},
        "startup_scripts": [{"name": secret, "content": secret}],
    })
    text = result["path"].read_text(encoding="utf-8")
    assert "$$" in text
    assert "$" not in text.replace("$$", "")


def test_folders_of_the_previous_container_are_replaced():
    def container(service, *mounts):
        return SimpleNamespace(
            config=SimpleNamespace(labels={"com.docker.compose.service": service}),
            mounts=[SimpleNamespace(type=kind, destination=path) for kind, path in mounts],
        )

    path = generate({
        "name": "web", "image": "nginx",
        "volumes": [{"path": "/data"}, {"path": "/logs"}, {"path": "/srv/saved:/saved"}],
        "startup_scripts": [{"name": "a.sh", "content": "$HOME"}],
    })["path"]
    before = path.read_text(encoding="utf-8")
    generator_service.replace_inherited_folders("demo-7", [
        container("traefik-proxy", ("bind", "/var/run/docker.sock")), container("removed", ("bind", "/data")),
        container("web", ("volume", "/data"), ("bind", "/saved"), ("bind", "/app/a.sh")),
    ])
    assert path.read_text(encoding="utf-8") == before

    inherited = container("web", ("bind", "/data"), ("volume", "/logs"), ("bind", "/var/lib/db"))
    generator_service.replace_inherited_folders("demo-7", [inherited, inherited])
    compose = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert compose["services"]["web"]["volumes"] == [
        "/logs", "/srv/saved:/saved", "web-data:/data", "web-var-lib-db:/var/lib/db",
    ]
    assert compose["volumes"] == {"web-data": {}, "web-var-lib-db": {}}
    assert compose["configs"]["web-script-0"]["content"] == "$$HOME"


def test_full_service():
    result = generate({
        "name": "api",
        "image": "node:22",
        "command": "node index.js",
        "ports": ["8080:80", "9000"],
        "volumes": [{"path": "datos:/data"}, {"path": "sin-separador"}],
        "networks": [{"name": "red interna"}, {"name": "crane-net"}],
        "labels": ["equipo=a"],
        "environment": {"DB_HOST": "db"},
        "restart_policy": "always",
        "resources": {"limits": {"cpus": "0.5"}},
    })
    compose = result["yaml"][0]
    service = compose["services"]["api"]
    assert service["command"] == "node index.js"
    assert service["ports"] == ["127.0.0.1:8080:80", "127.0.0.1::9000"]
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


def test_each_service_only_joins_the_networks_it_declares():
    compose = generate(
        {"name": "web", "image": "nginx", "networks": [{"name": "publica"}]},
        {"name": "api", "image": "node", "networks": [{"name": "publica"}, {"name": "privada"}]},
        {"name": "db", "image": "postgres", "networks": [{"name": "privada"}]},
        {"name": "suelto", "image": "redis"},
    )["yaml"][0]
    networks = {name: service["networks"] for name, service in compose["services"].items()}
    assert networks == {
        "web": ["publica"], "api": ["publica", "privada"], "db": ["privada"], "suelto": ["crane-net"],
        "traefik-proxy": ["crane-net", "prometheus-net", "publica", "privada"],
    }


def test_the_monitoring_network_is_never_joined():
    services = generate({"name": "web", "image": "nginx", "networks": [{"name": "prometheus-net"}]})["yaml"][0]["services"]
    assert services["web"]["networks"] == ["crane-net"]


def test_the_variables_of_the_app_reach_its_services():
    services = generate(
        {"name": "web", "image": "nginx", "environment": {"MODO": "propio"}}, {"name": "db", "image": "mysql"},
        environment={"MODO": "general", "REGION": "ar"},
    )["yaml"][0]["services"]
    assert services["web"]["environment"] == {"MODO": "propio", "REGION": "ar"}
    assert services["db"]["environment"] == {"MODO": "general", "REGION": "ar"}


@pytest.mark.parametrize("values,folder", [
    ({}, None), ({"volumes": [{"path": "/var/www/html"}]}, None),
    ({"volumes": [{"path": "/app"}]}, "/app"), ({"startup_scripts": [{"name": "a.js", "content": "x"}]}, "/app"),
])
def test_only_images_with_files_in_app_work_there(values, folder):
    service = generate({"name": "web", "image": "wordpress", **values})["yaml"][0]["services"]["web"]
    assert service.get("working_dir") == folder


def test_the_portable_file_only_has_what_the_user_drew():
    app = App(name="demo", services=[
        Service(name="web", image="nginx", ports=["8080:80"], networks=[{"name": "red"}], labels=["equipo=a"]),
        Service(name="db", image="mysql", environment={"CLAVE": "a$b"}, volumes=[{"path": "/var/lib/mysql"}]),
    ])
    assert yaml.safe_load(portable_compose(app)) == {
        "services": {
            "web": {
                "image": "nginx", "networks": ["red"], "restart": "unless-stopped", "ports": ["127.0.0.1:8080:80"],
                "labels": ["equipo=a"],
            },
            "db": {
                "image": "mysql", "restart": "unless-stopped", "volumes": ["/var/lib/mysql"],
                "environment": {"CLAVE": "a$$b"},
            },
        },
        "networks": {"red": {"driver": "bridge"}},
    }
    script = Service(name="api", image="node", startup_scripts=[{"name": "a.js", "content": "x"}])
    assert list(yaml.safe_load(portable_compose(App(name="demo", services=[script])))["configs"]) == ["api-script-0"]
