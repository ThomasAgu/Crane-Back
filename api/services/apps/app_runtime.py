''' What Docker reports about the containers of an app. '''
import asyncio
from functools import wraps

from python_on_whales import docker
from python_on_whales.exceptions import NoSuchContainer

from api.config.constants import PROMETHEUS_NETWORK_NAME
from api.schemas.app import ProxyRoute


def _retry_if_a_container_disappears(query):
    ''' Docker lists the containers and then describes them one by one: in between, someone can delete theirs '''
    @wraps(query)
    def wrapper(*args, **kwargs):
        for _ in range(4):
            try:
                return query(*args, **kwargs)
            except NoSuchContainer:
                continue
        return query(*args, **kwargs)
    return wrapper


@_retry_if_a_container_disappears
def read_app_container_logs(project_name, since=None):
    containers = docker.container.list(all=True)
    app_containers = [
        container for container in containers
        if container.name.startswith(f"{project_name}-")
    ]

    logs = []
    for container in app_containers:
        if since is None:
            logs.append(container.logs(tail=500))
        else:
            output = container.logs(since=since, timestamps=True)
            logs.append(
                "\n".join(
                    f"{container.name} {line}"
                    for line in output.splitlines()
                )
            )
    return "\n".join(logs)


def has_containers(app_id: int):
    return bool(docker.container.list(all=True, filters={"label": f"crane_app_id={app_id}"}))


@_retry_if_a_container_disappears
def _service_containers(app_id, **options):
    containers = docker.container.list(filters={"label": f"crane_app_id={app_id}"}, **options)
    return [container for container in containers if container.config.labels.get("crane_service") != "application"]


def _is_isolated(container):
    return container.state.status == "running" and not container.network_settings.networks


@_retry_if_a_container_disappears
def is_isolated(app_id: int):
    ''' Whether the services of an app are running without a network '''
    return any(_is_isolated(container) for container in _service_containers(app_id))


@_retry_if_a_container_disappears
def lost_its_networks(app_id: int):
    ''' Whether the app was isolated, even if it was stopped later '''
    return any(not container.network_settings.networks for container in _service_containers(app_id, all=True))


def disconnect_app(app_id: int):
    ''' Take the services of an app off the network. Returns whether any of them was connected '''
    connected = False
    for container in _service_containers(app_id):
        try:
            for network in list(container.network_settings.networks or {}):
                docker.network.disconnect(network, container, force=True)
                connected = True
        except NoSuchContainer:
            continue
    return connected


@_retry_if_a_container_disappears
def update_limits(app_id: int, changes: list):
    ''' Change the limits of the containers without restarting them '''
    containers = _service_containers(app_id, all=True)
    for change in changes:
        options = {}
        if "cpus" in change:
            options["cpus"] = change["cpus"]
        if "memory_mb" in change:
            # Docker rejects more memory than memory with swap, which Compose leaves at twice the memory
            options.update(memory=f"{change['memory_mb']}m", memory_swap=f"{change['memory_mb'] * 2}m")
        matching = [c for c in containers if c.config.labels.get("crane_service") == change["service"]]
        if matching:
            docker.container.update(matching, **options)


@_retry_if_a_container_disappears
def get_app_runtime_access(project_name):
    containers = docker.container.list(all=True)
    app_containers = [
        container for container in containers
        if container.name.startswith(f"{project_name}-")
    ]
    links = []
    traefik = None

    for container in app_containers:
        ports = container.network_settings.ports or {}
        if container.name.startswith(f"{project_name}-traefik"):
            http_port = next(iter(ports.get("80/tcp", [])), None)
            traefik = {
                "url": f"http://localhost:{http_port['HostPort']}/" if http_port else None,
                "ports": ports,
            }
            continue

        service_name = container.name[len(project_name) + 1:].rsplit("-", 2)[0]
        for container_port, published_ports in ports.items():
            for published_port in published_ports or []:
                if not published_port or not published_port.get("HostPort"):
                    continue
                links.append({
                    "name": service_name,
                    "type": "service",
                    "container_port": container_port,
                    "url": f"http://localhost:{published_port['HostPort']}/",
                })

    if traefik and traefik["url"]:
        links.append({"name": "Traefik", "type": "traefik", "url": traefik["url"]})

    return links, traefik


async def get_router_dir(app_name: str, docker):
    ''' Get proxy container ip and ports '''
    return await asyncio.to_thread(_find_router, app_name, docker)


@_retry_if_a_container_disappears
def _find_router(app_name, docker):
    containers = docker.ps(filters={"name": app_name})

    if not containers:
        return ProxyRoute(
            ip=None,
            ports=None,
            status="Stopped"
        )

    # Buscamos el contenedor de traefik de manera segura usando un generador
    proxy_container = next(
        (c for c in containers if c.name.startswith(f"{app_name}-traefik")),
        None
    )

    # Si encontramos contenedores de la app, pero ninguno es el proxy de Traefik
    if not proxy_container:
        return ProxyRoute(
            ip=None,
            ports=None,
            status="Degraded"  # O "Running" / "Stopped" según consideres tu arquitectura
        )

    proxy_networks = proxy_container.network_settings.networks or {}
    prometheus_network = (
        proxy_networks.get(PROMETHEUS_NETWORK_NAME)
        or proxy_networks.get("prometheus-net")
    )
    if not prometheus_network:
        return ProxyRoute(
            ip=None,
            ports=proxy_container.network_settings.ports,
            status="Degraded",
        )

    return ProxyRoute(
        ip=prometheus_network.ip_address,
        ports=proxy_container.network_settings.ports,
        status="Isolated" if any(
            _is_isolated(c) for c in containers if c.name.startswith(f"{app_name}-") and c is not proxy_container
        ) else "Running"
    )
