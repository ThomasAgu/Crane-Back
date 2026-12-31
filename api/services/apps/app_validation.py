''' Checks on an app before it can create database or Docker state. '''
import posixpath
import re

from fastapi import HTTPException
from starlette import status

from api.schemas.app import App
from api.services.apps.app_resources import resource_problems

SERVICE_NAME_PATTERN = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.-]*$")
CONTAINER_PATH_PATTERN = re.compile(r"^/(?:[a-zA-Z0-9._-]+/)*[a-zA-Z0-9._-]+$")
COMMON_NETWORK = "crane-net"
MONITORING_NETWORK = "prometheus-net"
ALLOWED_RESTART_POLICIES = {"unless-stopped", "always", "on-failure", "no"}


def _is_root(path: str):
    return path.startswith("/") and not posixpath.normpath(path).strip("/")


def service_network_names(service):
    ''' Networks of a service: the ones it declares or, if it has none, the one that such services share.
    The network of the monitoring belongs to CRANE '''
    names = [network.name.replace(" ", "_") for network in service.networks or []]
    return [name for name in names if name != MONITORING_NETWORK] or [COMMON_NETWORK]


def mounts_host_path(path: str):
    ''' Whether a volume names something outside the app. The root of the host does not count
    because it is never mounted: old versions of the laboratory wrote it in every volume '''
    source, separator, _ = path.partition(":")
    return bool(separator) and not _is_root(source)


def own_volume(path: str):
    ''' The container path of a volume, which Compose mounts from a volume of the app '''
    return next((
        part for part in reversed(path.split(":")) if part.startswith("/") and not _is_root(part)
    ), None)


def fixed_port_problem(services):
    ''' Why the services cannot have several replicas, or None if they can '''
    for service in services:
        for port in service.ports or []:
            *_, host_port, container_port = ["", *port.rsplit(":", 2)]
            one_of_many = "-" in host_port and "-" not in container_port
            if host_port not in ("", "0") and not one_of_many:
                return (
                    f"No puede tener más de una réplica porque el servicio '{service.name}' usa el puerto fijo "
                    f"{host_port}, que un solo contenedor puede ocupar. Escribí solo el puerto del contenedor: "
                    f"'{container_port}'."
                )
    return None


def validate_app_configuration(app: App):
    """Validate configuration before it can create database or Docker state."""
    errors = []

    if not app.name or not app.name.strip():
        errors.append("El nombre de la aplicación es obligatorio.")
    if not app.services:
        errors.append("La aplicación debe tener al menos un servicio.")

    service_names = set()
    for index, service in enumerate(app.services):
        label = service.name or f"servicio {index + 1}"
        if not service.name or not SERVICE_NAME_PATTERN.fullmatch(service.name):
            errors.append(f"El nombre de {label} solo puede contener letras, números, '.', '_' y '-'.")
        if service.name in service_names:
            errors.append(f"El nombre de servicio '{service.name}' está repetido.")
        service_names.add(service.name)

        if not service.image or not service.image.strip():
            errors.append(f"El servicio '{label}' debe tener una imagen Docker.")
        if service.restart_policy not in ALLOWED_RESTART_POLICIES:
            errors.append(f"La política de reinicio del servicio '{label}' no es válida.")

        for volume in service.volumes or []:
            path = volume.path if hasattr(volume, "path") else str(volume)
            parts = path.split(":")
            container_path = parts[-1]
            if len(parts) > 2 or not CONTAINER_PATH_PATTERN.fullmatch(container_path):
                errors.append(f"El volumen del servicio '{label}' debe apuntar a una ruta de contenedor válida.")
            elif mounts_host_path(path):
                errors.append(
                    f"El volumen '{path}' del servicio '{label}' no está permitido: las aplicaciones no pueden "
                    f"usar carpetas de la computadora. Escribí solo la ruta del contenedor: '{container_path}'."
                )

        network_names = set()
        for network in service.networks or []:
            network_name = network.name if hasattr(network, "name") else ""
            if not network_name or not SERVICE_NAME_PATTERN.fullmatch(network_name):
                errors.append(f"El servicio '{label}' tiene una red con nombre inválido.")
            if network_name == MONITORING_NETWORK:
                errors.append(f"La red '{network_name}' del servicio '{label}' es de CRANE: usá otro nombre.")
            if network_name in network_names:
                errors.append(f"La red '{network_name}' está repetida en el servicio '{label}'.")
            network_names.add(network_name)

    errors.extend(resource_problems(app.services))
    if (app.current_scale or 1) > 1 and (problem := fixed_port_problem(app.services)):
        errors.append(problem)
    if app.min_scale is not None and app.current_scale is not None and app.min_scale > app.current_scale:
        errors.append("La escala mínima no puede ser mayor que la escala actual.")
    if app.current_scale is not None and app.max_scale is not None and app.current_scale > app.max_scale:
        errors.append("La escala actual no puede ser mayor que la escala máxima.")
    if app.min_scale is not None and app.max_scale is not None and app.min_scale > app.max_scale:
        errors.append("La escala mínima no puede ser mayor que la escala máxima.")

    if errors:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=" ".join(errors))
