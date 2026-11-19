''' This module contains the services for the crane app. '''
import asyncio
import json
import logging
import time
from fastapi import HTTPException
from python_on_whales import docker
from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import set_committed_value
from starlette import status
import api.db.crud.app_crud as AppCrud
import api.db.crud.app_log_message_crud as AppLogMessageCrud
import api.db.crud.alert_crud as AlertCrud
from api.schemas.app import App, AppDocker, ProxyRoute
from api.clients.docker_client import get_docker_client
from api.config.constants import PROMETHEUS_NETWORK_NAME
from api.services.generator_service import docker_compose_generator, docker_compose_remove, prometheus_scrape_generator, prometheus_scrape_remove
from api.services.prometheus_sync_service import trigger_prometheus_reload
from api.db import models, schemas
from datetime import datetime, timedelta
import re

SERVICE_NAME_PATTERN = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.-]*$")
CONTAINER_PATH_PATTERN = re.compile(r"^/(?:[a-zA-Z0-9._-]+/)*[a-zA-Z0-9._-]+$")
ALLOWED_RESTART_POLICIES = {"unless-stopped", "always", "on-failure", "no"}
STARTUP_CHECK_TIMEOUT_SECONDS = 30
logger = logging.getLogger("api-log")


def _decode_app_environment(app):
    environment = app.environment
    if isinstance(environment, str):
        environment = json.loads(environment)
    set_committed_value(app, "environment", environment or {})
    return app


def _operation_feedback(db, app_id):
    status_messages = AppLogMessageCrud.get_by_app_id(db, app_id)
    return [
        {
            "status": status_message.status,
            "message": status_message.message,
            "checked_at": status_message.checked_at,
        }
        for status_message in status_messages
    ]


def _record_startup_status(db, app_id, status, message):
    AppLogMessageCrud.upsert(db, app_id, status, message)
    return _operation_feedback(db, app_id)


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


def _check_app_startup(docker_client, app):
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
                    errors.append(f"Container '{container.name}' is {state_name}.")
                    waiting = waiting or state_name in {"created", "restarting"}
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
                expected_networks = {"crane-net"}
                expected_networks.update(
                    network.name.replace(" ", "_")
                    for network in (service.networks or [])
                )
                for network_name in expected_networks:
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
                for port in {"80", "8080"}:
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
            f"Startup checks did not become ready within {STARTUP_CHECK_TIMEOUT_SECONDS} seconds."
        )
    return final_errors


def _read_app_container_logs(project_name, since=None):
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


def _get_app_runtime_access(project_name):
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

        network_names = set()
        for network in service.networks or []:
            network_name = network.name if hasattr(network, "name") else ""
            if not network_name or not SERVICE_NAME_PATTERN.fullmatch(network_name):
                errors.append(f"El servicio '{label}' tiene una red con nombre inválido.")
            if network_name in network_names:
                errors.append(f"La red '{network_name}' está repetida en el servicio '{label}'.")
            network_names.add(network_name)

    if app.min_scale is not None and app.current_scale is not None and app.min_scale > app.current_scale:
        errors.append("La escala mínima no puede ser mayor que la escala actual.")
    if app.current_scale is not None and app.max_scale is not None and app.current_scale > app.max_scale:
        errors.append("La escala actual no puede ser mayor que la escala máxima.")
    if app.min_scale is not None and app.max_scale is not None and app.min_scale > app.max_scale:
        errors.append("La escala mínima no puede ser mayor que la escala máxima.")

    if errors:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=" ".join(errors))

async def create(db: Session, app: App, user_id: int):
    validate_app_configuration(app)
    app.user_id = user_id

    # 1. Crear pre-registro en la base de datos
    db_app = AppCrud.create(db, app)
    
    # Reasignamos el nombre con el ID autoincremental de la DB
    app.name = f"{db_app.name}-{db_app.id}"
    app.id = db_app.id
    alerts = getattr(app, 'alerts', []) or []

    # If is template then is not necessary to generate docker-compose or start containers, just return the db_app
    if (db_app.is_template): 
        if alerts:
            from api.services import alert_service as AlertService
            try:
                for alert in alerts:
                    await AlertService.create(db, db_app.id, alert, sync_prometheus=False)
            except Exception:
                AppCrud.delete_physical(db, db_app.id)
                raise
        return _decode_app_environment(db_app)

    docker_started = False
    temp_files_generated = False    
    db_app_id = db_app.id
    try:
        # 2. Intentar generar el docker-compose
        compose = docker_compose_generator(app)
        temp_files_generated = True

        # 3. Intentar levantar los contenedores con Docker
        docker = await get_docker_client(app.name)
        docker.compose.build()
        docker_started = True
        docker.compose.up(detach=True)
        if app.current_scale > 1:
            await scale(db, db_app.id, app.current_scale, user_id)

        # 4. Configuración de redes y proxy
        startup_errors = await asyncio.to_thread(_check_app_startup, docker, app)
        if startup_errors:
            raise RuntimeError("Startup check failed: " + " ".join(startup_errors))
        proxy_route = await get_router_dir(app.name, docker)
        db_app.hosts = compose['hosts']
        db_app.services = json.loads(db_app.services)

        # Actualizar estado exitoso en la DB
        AppCrud.update(db, db_app)

        # 5. Métricas (Prometheus)
        prometheus_scrape_generator(app.name, proxy_route.ip)

        # Persist custom alerts and their policies after the app is deployed.
        if alerts:
            from api.services import alert_service as AlertService
            for alert in alerts:
                await AlertService.create(db, db_app.id, alert, sync_prometheus=False)

            from api.services.prometheus_sync_service import sync_alerts_to_prometheus
            await sync_alerts_to_prometheus(db)

        trigger_prometheus_reload()

        db_app.operation_feedback = _record_startup_status(
            db,
            db_app.id,
            "success",
            (
                "Los controles de inicio pasaron: todos los contenedores de la aplicación y del proxy están "
                "en ejecución, los healthchecks de Docker son saludables cuando están configurados, y las "
                "redes, puertos y volúmenes declarados están presentes. "
                "La comunicación a nivel de aplicación no se prueba porque no "
                "hay un punto de conexión de salud de aplicación configurado."
            ),
        )

    except Exception as e:
        error_message = f"Application deployment failed: {str(e)}"
        logger.exception(error_message)
        db.rollback()
        
        # Si los contenedores llegaron a encenderse, los apagamos y removemos
        if docker_started:
            try:
                docker.compose.down(volumes=True)
            except Exception:
                logger.exception("Could not clean up failed app deployment %s", db_app_id)

        _record_startup_status(db, db_app_id, "error", error_message)
        raise HTTPException(
            status_code=422, 
            detail=error_message
        ) from e
        
    finally:
        # Limpieza obligatoria de archivos temporales locales
        if temp_files_generated:
            docker_compose_remove(app.name)

    _decode_app_environment(db_app)
    db_app.operation_feedback = _operation_feedback(db, db_app.id)
    return db_app

async def copy(db: Session, app_id: int, user_id: int):
    ''' Duplicate the app row and update the user_id '''
    # Retrieve the app to be copied
    app = AppCrud.get_by_id(db, app_id)
    if not app:
        raise HTTPException(status_code=404, detail="App not found")

    # Create a copy of the app
    app_copy = models.App(
        name=f"{app.name}-copia",
        services=app.services,
        hosts=app.hosts,
        environment=app.environment,
        current_scale=app.current_scale,
        min_scale=app.min_scale,
        max_scale=app.max_scale,
        force_stop=app.force_stop,
        user_id=user_id,
        is_template=app.is_template,
        created_at=datetime.now(),
        updated_at=datetime.now(),
        deleted_at=None
    )

    # Add the new app to the database
    db.add(app_copy)
    db.commit()
    db.refresh(app_copy)

    # Copy custom alerts from original app to the new copy
    try:
        original_alerts = getattr(app, 'custom_alerts', []) or []
        if original_alerts:
            from api.services import alert_service as AlertService
            for a in original_alerts:
                try:
                    await AlertService.create(db, app_copy.id, a)
                except Exception as e:
                    print(f"Failed to copy alert for app {app.id}: {e}")
    except Exception:
        # Do not block the copy if alerts fail to copy
        pass

    return app_copy

async def start(db: Session, app_id: str, user_id: int = None):
    ''' Start docker compose for app '''
    app = await get_app_with_docker(db, app_id, user_id)
    app.docker.compose.build()
    app.docker.compose.up(detach=True)
    startup_errors = await asyncio.to_thread(
        _check_app_startup,
        app.docker,
        app,
    )
    if startup_errors:
        raise RuntimeError("Startup check failed: " + " ".join(startup_errors))

    proxy_route = await get_router_dir(app.name, app.docker)
    if not proxy_route.ip:
        raise RuntimeError(
            f"Could not find a running Prometheus-network proxy for app {app.id}"
        )
    prometheus_scrape_generator(app.name, proxy_route.ip)
    trigger_prometheus_reload()
    docker_compose_remove(app.name)
    return {"message": f"App {app.name} started"}


async def scale(db: Session, app_id: str, count: int, user_id: int = None):
    ''' Scale app services '''
    app = await get_app_with_docker(db, app_id, user_id)
    scales = {service.name: count for service in app.services}
    app.docker.compose.up(detach=True, scales=scales)
    return {"message": f"App {app.name} scaled"}


async def _update_app(db: Session, app_id: str, app: App, user_id: int):
    ''' Update app on db and docker compose '''
    validate_app_configuration(app)
    if app.alerts:
        alert_names = [alert.alert for alert in app.alerts]
        if len(alert_names) != len(set(alert_names)):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Los nombres de alertas de la aplicación no pueden repetirse.",
            )
        from api.services.alert_service import validate_alert_actions
        for alert in app.alerts:
            validate_alert_actions(db, alert)

    db_app = AppCrud.get_by_id(db, app_id, user_id)
    if not db_app:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="App not found")
    if app.name != db_app.name:
        existing_app = AppCrud.get_by_name_and_user_id(db, app.name, user_id)
        if existing_app and existing_app.id != db_app.id:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="App with this name already exists",
            )

    old_runtime_name = f"{db_app.name}-{db_app.id}"
    new_runtime_name = f"{app.name}-{db_app.id}"
    was_deployed = not db_app.is_template
    will_be_deployed = not app.is_template
    generated_hosts = app.hosts or []

    if will_be_deployed:
        deployment = app.model_copy(deep=True)
        deployment.id = db_app.id
        deployment.name = new_runtime_name
        compose = docker_compose_generator(deployment)
        docker = await get_docker_client(new_runtime_name)
        docker.compose.build()
        docker.compose.up(detach=True, remove_orphans=True)
        if app.current_scale and app.current_scale > 1:
            docker.compose.up(
                detach=True,
                remove_orphans=True,
                scales={
                    service.name: app.current_scale
                    for service in app.services
                },
            )

        startup_errors = await asyncio.to_thread(_check_app_startup, docker, app)
        if startup_errors:
            raise RuntimeError("Startup check failed: " + " ".join(startup_errors))

        proxy_route = await get_router_dir(new_runtime_name, docker)
        generated_hosts = compose["hosts"]
        prometheus_scrape_generator(new_runtime_name, proxy_route.ip)
        if was_deployed and old_runtime_name != new_runtime_name:
            old_docker = await get_docker_client(old_runtime_name)
            old_docker.compose.down()
            prometheus_scrape_remove(old_runtime_name)
        trigger_prometheus_reload()
    elif was_deployed:
        old_docker = await get_docker_client(old_runtime_name)
        old_docker.compose.down()
        prometheus_scrape_remove(old_runtime_name)
        trigger_prometheus_reload()

    if "alerts" in app.model_fields_set:
        existing_alerts = AlertCrud.get_by_app_id(db, db_app.id)
        existing_by_name = {alert.alert: alert for alert in existing_alerts}
        incoming_by_name = {alert.alert: alert for alert in (app.alerts or [])}

        for alert_name, alert in incoming_by_name.items():
            existing_alert = existing_by_name.pop(alert_name, None)
            if existing_alert:
                existing_alert.expr = alert.expr
                existing_alert.for_time = alert.for_time
                existing_alert.severity = alert.severity
                existing_alert.summary = alert.summary
                existing_alert.description = alert.description
                if "firing_action" in alert.model_fields_set:
                    existing_alert.firing_action = alert.firing_action
                if "resolved_action" in alert.model_fields_set:
                    existing_alert.resolved_action = alert.resolved_action
                if "overrides_global_alert" in alert.model_fields_set:
                    existing_alert.overrides_global_alert = (
                        alert.overrides_global_alert
                    )
            else:
                existing_alert = models.CustomAlert(
                    app_id=db_app.id,
                    alert=alert.alert,
                    expr=alert.expr,
                    for_time=alert.for_time,
                    severity=alert.severity,
                    summary=alert.summary,
                    description=alert.description,
                    firing_action=alert.firing_action,
                    resolved_action=alert.resolved_action,
                    overrides_global_alert=alert.overrides_global_alert,
                )
                db.add(existing_alert)
                db.flush()

            policy = db.query(models.AppPolicy).filter(
                models.AppPolicy.app_id == db_app.id,
                models.AppPolicy.alert_id == existing_alert.id,
            ).first()
            if policy:
                policy.firing_action = existing_alert.firing_action
                policy.resolved_action = existing_alert.resolved_action
            else:
                db.add(models.AppPolicy(
                    app_id=db_app.id,
                    alert_id=existing_alert.id,
                    firing_action=existing_alert.firing_action,
                    resolved_action=existing_alert.resolved_action,
                ))

        for removed_alert in existing_by_name.values():
            db.query(models.AppPolicy).filter(
                models.AppPolicy.app_id == db_app.id,
                models.AppPolicy.alert_id == removed_alert.id,
            ).delete(synchronize_session=False)
            db.delete(removed_alert)

    db_app.services = app.services
    db_app.name = app.name
    db_app.min_scale = app.min_scale
    db_app.current_scale = app.current_scale
    db_app.max_scale = app.max_scale
    db_app.force_stop = app.force_stop
    db_app.hosts = generated_hosts
    db_app.environment = app.environment
    db_app.is_template = app.is_template
    db_app.is_uploaded = app.is_uploaded
    AppCrud.update(db, db_app)

    if will_be_deployed and "alerts" in app.model_fields_set:
        from api.services.prometheus_sync_service import (
            sync_alerts_to_prometheus,
            trigger_prometheus_reload,
        )
        await sync_alerts_to_prometheus(db)
        trigger_prometheus_reload()

    return {"message": f"App {app.name} updated"}


async def update(db: Session, app_id: str, app: App, user_id: int):
    existing_app = AppCrud.get_by_id(db, app_id, user_id)
    existing_app_id = existing_app.id if existing_app else None
    was_application = bool(existing_app and not existing_app.is_template)
    should_record_status = bool(
        existing_app and (was_application or not app.is_template)
    )

    try:
        result = await _update_app(db, app_id, app, user_id)
    except Exception as exc:
        db.rollback()
        if should_record_status:
            detail = exc.detail if isinstance(exc, HTTPException) else str(exc)
            _record_startup_status(
                db,
                existing_app_id,
                "error",
                f"Application update or startup check failed: {detail}",
            )
        if isinstance(exc, HTTPException):
            raise
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"Application update or startup check failed: {exc}",
        ) from exc

    if existing_app and not app.is_template:
        result["operation_feedback"] = _record_startup_status(
            db,
            existing_app_id,
            "success",
            (
                "Los controles de inicio pasaron: todos los contenedores de la aplicación y del proxy están "
                "en ejecución, los healthchecks de Docker son saludables cuando están configurados, y las "
                "redes, puertos y volúmenes declarados están presentes. "
                "La comunicación a nivel de aplicación no se prueba porque no "
                "hay un punto de conexión de salud de aplicación configurado."
            ),
        )
    elif was_application and app.is_template:
        AppLogMessageCrud.delete_by_app_id(db, existing_app_id)

    return result


async def restart(db: Session, app_id: str, user_id: int):
    ''' Restart app services '''
    app = await get_app_with_docker(db, app_id, user_id)
    app.docker.compose.restart()
    return {"message": f"App {app.name} restarted"}


async def stop(db: Session, app_id: str, user_id: int):
    ''' Stop app services '''
    app = await get_app_with_docker(db, app_id, user_id)
    app.docker.compose.stop()
    docker_compose_remove(app.name)
    return {"message": f"App {app.name} stopped"}


async def delete(db: Session, app_id: int, user_id: int):
    """Delete app on db and docker compose."""
    try:
        app = await get_app_with_docker(db, app_id, user_id)
        deleted_app = AppCrud.delete_physical(db, app.id, user_id)

        app.docker.compose.down()
        docker_compose_remove(app.name)
        prometheus_scrape_remove(app.name)
        trigger_prometheus_reload()

        return {"message": f"App {deleted_app.name} deleted"}

    except HTTPException:
        raise
    
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=str(e)
        )

async def logs(db: Session, app_id: str, user_id: int, since=None):
    ''' Get logs for app services containers '''
    app = await get_app_by_id(db, app_id, user_id, include_runtime=False)
    project_name = f"{app.name}-{app.id}"

    try:
        return await asyncio.to_thread(
            _read_app_container_logs, project_name, since
        )
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"No se pudieron obtener los logs de la aplicación: {exc}"
        ) from exc


async def stats(db: Session, app_id: str, user_id: int):
    ''' Get stats for app services containers '''
    app = await get_app_with_docker(db, app_id, user_id)
    app_stats = await asyncio.to_thread(app.docker.stats)
    app_stats = [
        service for service in app_stats if service.container_name.startswith(app.name)
    ]
    return app_stats


async def get_app_by_id(
    db, app_id: int, user_id: int = None,
    include_runtime: bool = True, include_alerts: bool = True
):
    ''' Get app by id '''
    app = AppCrud.get_by_id(db, app_id, user_id)
    if not app:
        raise HTTPException(status_code=404, detail="App not found")

    if include_alerts:
        app.alerts = AlertCrud.get_by_app_id(db, app.id)
    if isinstance(app.services, str):
        app.services = json.loads(app.services)
    if isinstance(app.hosts, str):
        app.hosts = json.loads(app.hosts)
    _decode_app_environment(app)
    #Renombrar el nuevo campo para evitar conflictos con el atributo 'startup_status' del modelo AppDocke
    app.operation_feedback = _operation_feedback(db, app.id)
    if include_runtime:
        host_links, traefik = await asyncio.to_thread(
            _get_app_runtime_access, f"{app.name}-{app.id}"
        )
        app.hosts = host_links
        app.traefik = traefik
    return app

async def get_app_by_name_and_user_id(db, app_name: str, user_id: int):
    ''' Get app by name and user_id '''
    app = AppCrud.get_by_name_and_user_id(db, app_name, user_id)

    if not app:
        return None

    app.alerts = AlertCrud.get_by_app_id(db, app.id)
    if isinstance(app.services, str):
        app.services = json.loads(app.services)
    if isinstance(app.hosts, str):
        app.hosts = json.loads(app.hosts)
    _decode_app_environment(app)
    return app

async def get_app_with_docker(db, app_id: int, user_id: int = None):
    ''' Get app by id with docker client '''
    app = await get_app_by_id(
        db, app_id, user_id, include_runtime=False, include_alerts=False
    )
    app_data = {
        **app.__dict__,
        "services": (
            json.loads(app.services)
            if isinstance(app.services, str) else app.services
        ),
        "hosts": (
            json.loads(app.hosts)
            if isinstance(app.hosts, str) else app.hosts
        ),
        "environment": (
            json.loads(app.environment)
            if isinstance(app.environment, str) else app.environment
        ),
    }
    app = AppDocker(**app_data)
    app.name = app.name + "-" + str(app.id)
    docker_compose_generator(app)
    app.docker = await get_docker_client(app.name)
    return app


async def get_apps_with_docker(db, user_id: int = None, skip: int = 0, limit: int = 100):
    ''' Get all apps with docker status info   '''
    apps = await get_all(db, user_id, skip, limit)
    docker_apps = []
    for app in apps:
        repository_item = AppCrud.get_by_id(db, app.id, user_id).repository_item
        app_data = {
            **app.__dict__,
            "services": (
                json.loads(app.services)
                if isinstance(app.services, str) else app.services
            ),
            "hosts": (
                json.loads(app.hosts)
                if isinstance(app.hosts, str) else app.hosts
            ),
            "environment": (
                json.loads(app.environment)
                if isinstance(app.environment, str) else app.environment
            ),
            "repository_state": repository_item.state if repository_item else None,
            "repository_updated_at": (
                (repository_item.updated_at or repository_item.created_at)
                if repository_item else None
            ),
            "operation_feedback": _operation_feedback(db, app.id),
        }
        app_name = f"{app.name}-{app.id}"
        docker_app = AppDocker(**app_data)
        docker_compose_generator(docker_app)
        proxy_route = await get_router_dir(app_name, await get_docker_client(app.id))
        docker_app.ip = proxy_route.ip
        docker_app.ports = proxy_route.ports
        docker_app.status = proxy_route.status
        docker_app.host_links, docker_app.traefik = await asyncio.to_thread(
            _get_app_runtime_access, app_name
        )
        docker_apps.append(docker_app)
    return docker_apps


async def get_app_by_name(db, app_name: str, user_id: int):
    ''' Get app by name '''
    app = AppCrud.get_by_name(db, app_name, user_id)
    if not app:
        raise HTTPException(status_code=404, detail="App not found")
    app.services = json.loads(app.services)
    _decode_app_environment(app)
    app.operation_feedback = _operation_feedback(db, app.id)
    app = {k: v for k, v in app.__dict__.items() if v is not None}
    return app


async def get_all(db, user_id: int, skip: int = 0, limit: int = 100):
    ''' Get all apps '''
    apps = AppCrud.get_all(db, user_id, skip, limit)
    for app in apps:
        if isinstance(app.services, str):
            app.services = json.loads(app.services)
        if isinstance(app.hosts, str):
            app.hosts = json.loads(app.hosts)
        _decode_app_environment(app)
        app.operation_feedback = _operation_feedback(db, app.id)

    return apps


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


async def refresh_apps_scrapes(db: Session):
    ''' Refresh apps prometheus scrapes '''
    apps = await get_apps_with_docker(db)
    for app in apps:
        app_name = f"{app.name}-{app.id}"
        prometheus_scrape_generator(app_name, app.ip)

    trigger_prometheus_reload()
    return {"message": "Apps refreshed"}
