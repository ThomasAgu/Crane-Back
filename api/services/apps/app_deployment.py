''' Creates, updates and copies apps, deploying them with Docker Compose. '''
import asyncio
import json
import logging
from datetime import datetime

from fastapi import HTTPException
from sqlalchemy.orm import Session
from starlette import status

import api.db.crud.app_crud as AppCrud
import api.db.crud.app_log_message_crud as AppLogMessageCrud
import api.db.crud.app_version_crud as AppVersionCrud
import api.services.alerts.alert_service as AlertService
from api.clients.docker_client import get_docker_client
from api.db import models
from api.schemas.app import App
from api.services.alerts.prometheus_sync_service import sync_alerts_to_prometheus, trigger_prometheus_reload
from api.services.apps.app_lifecycle import scale
from api.services.apps.app_operations import compose_up, one_at_a_time
from api.services.apps.app_problems import explain
from api.services.apps.app_queries import decode_app_environment, get_operation_feedback
from api.services.apps.app_runtime import get_router_dir
from api.services.apps.app_validation import mounts_host_path, own_volume, validate_app_configuration
from api.services.apps.generator_service import (
    docker_compose_generator,
    docker_compose_remove,
    prometheus_scrape_generator,
    prometheus_scrape_remove,
    replace_inherited_folders,
)
from api.services.apps.startup_check import check_app_startup

STARTUP_SUCCESS_MESSAGE = (
    "Los controles de inicio pasaron: todos los contenedores de la aplicación y del proxy están "
    "en ejecución, los healthchecks de Docker son saludables cuando están configurados, y las "
    "redes, puertos y volúmenes declarados están presentes. "
    "La comunicación a nivel de aplicación no se prueba porque no "
    "hay un punto de conexión de salud de aplicación configurado."
)
logger = logging.getLogger("api-log")


def record_startup_status(db, app_id, status, message):
    AppLogMessageCrud.upsert(db, app_id, status, message)
    return get_operation_feedback(db, app_id)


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
            try:
                for alert in alerts:
                    await AlertService.create(db, db_app.id, alert, sync_prometheus=False)
            except Exception:
                AppCrud.delete_physical(db, db_app.id)
                raise
        return decode_app_environment(db_app)

    return await _deploy(db, db_app.id, db_app, app, alerts, user_id)


@one_at_a_time
async def _deploy(db, db_app_id, db_app, app, alerts, user_id):
    docker_started = False
    temp_files_generated = False
    try:
        # 2. Intentar generar el docker-compose
        compose = docker_compose_generator(app)
        temp_files_generated = True

        # 3. Intentar levantar los contenedores con Docker
        docker = await get_docker_client(app.name)
        await asyncio.to_thread(docker.compose.build)
        docker_started = True
        await compose_up(docker)
        if app.current_scale > 1:
            await scale(db, db_app.id, app.current_scale, user_id)

        # 4. Configuración de redes y proxy
        startup_errors = await asyncio.to_thread(check_app_startup, docker, app)
        if startup_errors:
            raise RuntimeError(" ".join(startup_errors))
        proxy_route = await get_router_dir(app.name, docker)
        db_app.hosts = compose['hosts']

        # Actualizar estado exitoso en la DB
        AppCrud.update(db, db_app)

        # 5. Métricas (Prometheus)
        prometheus_scrape_generator(app.name, proxy_route.ip)

        # Persist custom alerts and their policies after the app is deployed.
        if alerts:
            for alert in alerts:
                await AlertService.create(db, db_app.id, alert, sync_prometheus=False)

            await sync_alerts_to_prometheus(db)

        await asyncio.to_thread(trigger_prometheus_reload)

        db_app.operation_feedback = record_startup_status(
            db,
            db_app.id,
            "success",
            STARTUP_SUCCESS_MESSAGE,
        )

    except Exception as e:
        error_message = f"No se pudo desplegar la aplicación. {explain(e)}"
        logger.exception(error_message)
        db.rollback()

        # Si los contenedores llegaron a encenderse, los apagamos y removemos
        if docker_started:
            try:
                await asyncio.to_thread(docker.compose.down, volumes=True)
            except Exception:
                logger.exception("Could not clean up failed app deployment %s", db_app_id)

        record_startup_status(db, db_app_id, "error", error_message)
        raise HTTPException(
            status_code=422,
            detail=error_message
        ) from e

    finally:
        # Limpieza obligatoria de archivos temporales locales
        if temp_files_generated:
            docker_compose_remove(app.name)

    decode_app_environment(db_app)
    db_app.operation_feedback = get_operation_feedback(db, db_app.id)
    return db_app


def _without_values(environment):
    return dict.fromkeys(environment or {}, "")


def _without_host_paths(volumes):
    return [
        {**volume, "path": own_volume(volume["path"]) or ""} if mounts_host_path(volume["path"]) else volume
        for volume in volumes or []
    ]


async def copy(db: Session, app_id: int, user_id: int):
    ''' Duplicate an app for a user, without the environment values of another owner or folders of the host '''
    # Retrieve the app to be copied
    app = AppCrud.get_by_id(db, app_id)
    if not app:
        raise HTTPException(status_code=404, detail="App not found")

    services = json.loads(app.services or "[]")
    environment = json.loads(app.environment or "{}")
    for service in services:
        service["volumes"] = _without_host_paths(service.get("volumes"))
    if app.user_id != user_id:
        environment = _without_values(environment)
        for service in services:
            service["environment"] = _without_values(service.get("environment"))

    # Create a copy of the app
    app_copy = models.App(
        name=f"{app.name}-copia",
        services=json.dumps(services),
        hosts=app.hosts,
        environment=json.dumps(environment),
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
            for a in original_alerts:
                try:
                    await AlertService.create(db, app_copy.id, a)
                except Exception as e:
                    print(f"Failed to copy alert for app {app.id}: {e}")
    except Exception:
        # Do not block the copy if alerts fail to copy
        pass

    return app_copy


async def _update_app(db: Session, app_id: str, app: App, user_id: int, keep_previous: bool):
    ''' Update app on db and docker compose '''
    validate_app_configuration(app)
    if app.alerts:
        alert_names = [alert.alert for alert in app.alerts]
        if len(alert_names) != len(set(alert_names)):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Los nombres de alertas de la aplicación no pueden repetirse.",
            )
        for alert in app.alerts:
            AlertService.validate_alert_actions(db, alert)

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

    previous = AppVersionCrud.configuration(db_app)
    previous_worked = any(message.status == "success" for message in AppLogMessageCrud.get_by_app_id(db, db_app.id))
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
        containers = await asyncio.to_thread(docker.compose.ps, all=True)
        await asyncio.to_thread(replace_inherited_folders, new_runtime_name, containers)
        await asyncio.to_thread(docker.compose.build)
        await compose_up(docker, remove_orphans=True)
        if app.current_scale and app.current_scale > 1:
            await compose_up(
                docker,
                remove_orphans=True,
                scales={
                    service.name: app.current_scale
                    for service in app.services
                },
            )

        startup_errors = await asyncio.to_thread(check_app_startup, docker, app)
        if startup_errors:
            raise RuntimeError(" ".join(startup_errors))

        proxy_route = await get_router_dir(new_runtime_name, docker)
        generated_hosts = compose["hosts"]
        prometheus_scrape_generator(new_runtime_name, proxy_route.ip)
        if was_deployed and old_runtime_name != new_runtime_name:
            old_docker = await get_docker_client(old_runtime_name)
            await asyncio.to_thread(old_docker.compose.down)
            prometheus_scrape_remove(old_runtime_name)
        await asyncio.to_thread(trigger_prometheus_reload)
    elif was_deployed:
        old_docker = await get_docker_client(old_runtime_name)
        await asyncio.to_thread(old_docker.compose.down)
        prometheus_scrape_remove(old_runtime_name)
        await asyncio.to_thread(trigger_prometheus_reload)

    if "alerts" in app.model_fields_set:
        AlertService.replace_app_alerts(db, db_app.id, app.alerts or [])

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
    if keep_previous and was_deployed and will_be_deployed and previous_worked:
        if previous != AppVersionCrud.configuration(db_app):
            AppVersionCrud.save(db, db_app.id, previous)

    if will_be_deployed and "alerts" in app.model_fields_set:
        await sync_alerts_to_prometheus(db)
        await asyncio.to_thread(trigger_prometheus_reload)

    return {"message": f"App {app.name} updated"}


@one_at_a_time
async def update(db: Session, app_id: str, app: App, user_id: int, keep_previous: bool = True):
    existing_app = AppCrud.get_by_id(db, app_id, user_id)
    existing_app_id = existing_app.id if existing_app else None
    was_application = bool(existing_app and not existing_app.is_template)
    should_record_status = bool(
        existing_app and (was_application or not app.is_template)
    )

    try:
        result = await _update_app(db, app_id, app, user_id, keep_previous)
    except Exception as exc:
        db.rollback()
        if should_record_status:
            detail = exc.detail if isinstance(exc, HTTPException) else explain(exc)
            record_startup_status(
                db,
                existing_app_id,
                "error",
                f"No se pudo actualizar la aplicación. {detail}",
            )
        if isinstance(exc, HTTPException):
            raise
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"No se pudo actualizar la aplicación. {explain(exc)}",
        ) from exc

    if existing_app and not app.is_template:
        result["operation_feedback"] = record_startup_status(
            db,
            existing_app_id,
            "success",
            STARTUP_SUCCESS_MESSAGE,
        )
    elif was_application and app.is_template:
        AppLogMessageCrud.delete_by_app_id(db, existing_app_id)

    return result
