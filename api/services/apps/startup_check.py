''' Checks that the containers of an app started with the declared configuration. '''
import time
from datetime import datetime, timezone

from api.services.apps.app_problems import stopped_service
from api.services.apps.app_validation import service_network_names

STARTUP_CHECK_TIMEOUT_SECONDS = 30
STABLE_AFTER_SECONDS = 3


def _just_started(state):
    ''' A container that fails at once also looks as running for a moment, every time Docker restarts it '''
    started_at = getattr(state, "started_at", None)
    if not started_at:
        return False
    # Negative if the clocks of Docker and the API differ
    return 0 <= (datetime.now(timezone.utc) - started_at).total_seconds() < STABLE_AFTER_SECONDS


def _matches_compose_network(expected_name, actual_names):
    return any(
        actual_name == expected_name
        or actual_name.endswith(f"_{expected_name}")
        or actual_name.endswith(f"-{expected_name}")
        for actual_name in actual_names
    )


def _expected_port_targets(port):
    target = str(port).split(":")[-1]
    target_port, separator, protocol = target.partition("/")
    protocol = protocol if separator else "tcp"
    if "-" in target_port:
        start, end = target_port.split("-", 1)
        try:
            return {
                f"{number}/{protocol}"
                for number in range(int(start), int(end) + 1)
            }
        except ValueError:
            return {f"{target_port}/{protocol}"}
    return {f"{target_port}/{protocol}"}


def _normalized_port_spec(port):
    port = str(port)
    return port if "/" in port else f"{port}/tcp"


def _volume_target(path):
    parts = str(path).split(":")
    target_index = -2 if parts[-1] in {"ro", "rw"} else -1
    return parts[target_index]


def _mount_target(mount):
    return getattr(mount, "target", None) or getattr(mount, "destination", None)


def _container_compose_service(container, service_names):
    labels = container.config.labels or {}
    service_name = labels.get("com.docker.compose.service")
    if service_name:
        return service_name

    container_name = container.name
    for name in service_names:
        if f"-{name}-" in container_name:
            return name
    return None


def check_app_startup(docker_client, app):
    """Wait for Compose containers, then validate runtime state and declared wiring."""
    service_names = [service.name for service in app.services]
    expected_replicas = max(1, app.current_scale or 1)
    deadline = time.monotonic() + STARTUP_CHECK_TIMEOUT_SECONDS
    final_errors = []
    timed_out = False

    while True:
        containers = docker_client.compose.ps(all=True)
        grouped = {service_name: [] for service_name in service_names}
        proxy_containers = []

        for container in containers:
            service_name = _container_compose_service(container, service_names)
            labels = container.config.labels or {}
            if service_name in grouped:
                grouped[service_name].append(container)
            elif (
                labels.get("com.docker.compose.service") == "traefik-proxy"
                or "traefik-proxy-" in container.name
            ):
                proxy_containers.append(container)

        errors = []
        waiting = False
        for service in app.services:
            service_containers = grouped[service.name]
            if len(service_containers) < expected_replicas:
                errors.append(
                    f"Service '{service.name}' has {len(service_containers)} "
                    f"container(s); expected {expected_replicas}."
                )
                waiting = True

            for container in service_containers:
                state = container.state
                state_name = state.status if state else "unknown"
                health = state.health.status if state and state.health else None
                if state_name != "running":
                    errors.append(stopped_service(container, service.name, state_name))
                    waiting = waiting or state_name in {"created", "restarting"}
                    continue
                if _just_started(state):
                    errors.append(stopped_service(container, service.name, "se reinicia"))
                    waiting = True
                    continue
                if health == "starting":
                    errors.append(f"Container '{container.name}' healthcheck is starting.")
                    waiting = True
                    continue
                if health and health != "healthy":
                    errors.append(
                        f"Container '{container.name}' healthcheck status is '{health}'."
                    )
                    continue

                networks = container.network_settings.networks or {}
                actual_networks = set(networks)
                for network_name in service_network_names(service):
                    if not _matches_compose_network(network_name, actual_networks):
                        errors.append(
                            f"Container '{container.name}' is not connected to "
                            f"network '{network_name}'."
                        )

                actual_ports = container.network_settings.ports or {}
                actual_targets = {
                    _normalized_port_spec(port) for port in actual_ports
                }
                for configured_port in service.ports or []:
                    expected_targets = _expected_port_targets(configured_port)
                    if not expected_targets.issubset(actual_targets):
                        errors.append(
                            f"Container '{container.name}' is missing configured "
                            f"port(s) {', '.join(sorted(expected_targets - actual_targets))}."
                        )
                        continue
                    port_parts = str(configured_port).split(":")
                    if len(port_parts) > 1:
                        expected_host_port = port_parts[-2].split("-", 1)[0]
                        matching_bindings = [
                            binding
                            for target, bindings in actual_ports.items()
                            if _normalized_port_spec(target) in expected_targets
                            for binding in (bindings or [])
                        ]
                        host_ports = {
                            str(
                                binding.get("HostPort", binding.get("host_port"))
                                if isinstance(binding, dict)
                                else getattr(binding, "host_port", "")
                            )
                            for binding in matching_bindings
                        }
                        if not matching_bindings or (
                            expected_host_port != "0"
                            and expected_host_port not in host_ports
                        ):
                            errors.append(
                                f"Container '{container.name}' does not publish "
                                f"configured host port {expected_host_port}."
                            )

                actual_mount_targets = {
                    str(target).replace("\\", "/").rstrip("/").casefold()
                    for mount in (container.mounts or [])
                    if (target := _mount_target(mount))
                }
                for volume in service.volumes or []:
                    target = _volume_target(volume.path)
                    normalized_target = target.replace("\\", "/").rstrip("/").casefold()
                    if normalized_target not in actual_mount_targets:
                        errors.append(
                            f"Container '{container.name}' is missing configured "
                            f"volume target '{target}'."
                        )
        if not proxy_containers:
            errors.append("The Traefik proxy container was not found.")
            waiting = True
        for container in proxy_containers:
            state = container.state
            state_name = state.status if state else "unknown"
            health = state.health.status if state and state.health else None
            if state_name != "running":
                errors.append(f"Proxy container '{container.name}' is {state_name}.")
                waiting = waiting or state_name in {"created", "restarting"}
            elif health == "starting":
                errors.append(f"Proxy container '{container.name}' healthcheck is starting.")
                waiting = True
            elif health and health != "healthy":
                errors.append(
                    f"Proxy container '{container.name}' healthcheck status is '{health}'."
                )
            elif state_name == "running":
                actual_networks = set(
                    (container.network_settings.networks or {}).keys()
                )
                for network_name in {"crane-net", "prometheus-net"}:
                    if not _matches_compose_network(network_name, actual_networks):
                        errors.append(
                            f"Proxy container '{container.name}' is not connected "
                            f"to network '{network_name}'."
                        )
                actual_ports = container.network_settings.ports or {}
                actual_targets = {
                    _normalized_port_spec(port) for port in actual_ports
                }
                for port in {"80"}:
                    if f"{port}/tcp" not in actual_targets:
                        errors.append(
                            f"Proxy container '{container.name}' is missing port {port}."
                        )
                        continue
                    bindings = next(
                        (
                            bindings
                            for target, bindings in actual_ports.items()
                            if _normalized_port_spec(target) == f"{port}/tcp"
                        ),
                        None,
                    )
                    if not any(
                        (
                            binding.get("HostPort", binding.get("host_port"))
                            if isinstance(binding, dict)
                            else getattr(binding, "host_port", None)
                        )
                        for binding in (bindings or [])
                    ):
                        errors.append(
                            f"Proxy container '{container.name}' does not publish port {port}."
                        )
                actual_mount_targets = {
                    str(target).replace("\\", "/").rstrip("/").casefold()
                    for mount in (container.mounts or [])
                    if (target := _mount_target(mount))
                }
                if "/var/run/docker.sock" not in actual_mount_targets:
                    errors.append(
                        f"Proxy container '{container.name}' is missing the Docker socket volume."
                    )

        final_errors = errors
        if not waiting:
            break
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            timed_out = True
            break
        time.sleep(min(1, remaining))

    if timed_out and final_errors:
        final_errors.append(
            f"La aplicación no terminó de iniciar en {STARTUP_CHECK_TIMEOUT_SECONDS} segundos."
        )
    return final_errors
