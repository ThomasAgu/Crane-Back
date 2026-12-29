''' What Docker reports about the containers of an app. '''
from python_on_whales import docker

from api.config.constants import PROMETHEUS_NETWORK_NAME
from api.schemas.app import ProxyRoute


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
            dashboard_port = next(iter(ports.get("8080/tcp", [])), None)
            traefik = {
                "url": f"http://localhost:{http_port['HostPort']}/" if http_port else None,
                "dashboard_url": (
                    f"http://localhost:{dashboard_port['HostPort']}/dashboard/"
                    if dashboard_port else None
                ),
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

    if traefik:
        if traefik["url"]:
            links.append({"name": "Traefik", "type": "traefik", "url": traefik["url"]})
        if traefik["dashboard_url"]:
            links.append({
                "name": "Traefik dashboard",
                "type": "traefik-dashboard",
                "url": traefik["dashboard_url"],
            })

    return links, traefik


async def get_router_dir(app_name: str, docker):
    ''' Get proxy container ip and ports '''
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
        status="Running"
    )
