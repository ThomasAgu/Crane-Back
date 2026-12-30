''' Reads apps from the database, optionally with their Docker state. '''
import asyncio
import json

from fastapi import HTTPException
from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import set_committed_value
from starlette import status

import api.db.crud.alert_crud as AlertCrud
import api.db.crud.app_crud as AppCrud
import api.db.crud.app_log_message_crud as AppLogMessageCrud
from api.clients.docker_client import get_docker_client
from api.schemas.app import AppDocker
from api.services.apps.app_runtime import get_app_runtime_access, get_router_dir, read_app_container_logs
from api.services.apps.generator_service import docker_compose_generator


def decode_app_environment(app):
    environment = app.environment
    if isinstance(environment, str):
        environment = json.loads(environment)
    set_committed_value(app, "environment", environment or {})
    return app


def get_operation_feedback(db, app_id):
    status_messages = AppLogMessageCrud.get_by_app_id(db, app_id)
    return [
        {
            "status": status_message.status,
            "message": status_message.message,
            "checked_at": status_message.checked_at,
        }
        for status_message in status_messages
    ]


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
    decode_app_environment(app)
    #Renombrar el nuevo campo para evitar conflictos con el atributo 'startup_status' del modelo AppDocke
    app.operation_feedback = get_operation_feedback(db, app.id)
    if include_runtime:
        host_links, traefik = await asyncio.to_thread(
            get_app_runtime_access, f"{app.name}-{app.id}"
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
    decode_app_environment(app)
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


async def get_all(db, user_id: int, skip: int = 0, limit: int = 100):
    ''' Get all apps '''
    apps = AppCrud.get_all(db, user_id, skip, limit)
    for app in apps:
        if isinstance(app.services, str):
            app.services = json.loads(app.services)
        if isinstance(app.hosts, str):
            app.hosts = json.loads(app.hosts)
        decode_app_environment(app)
        app.operation_feedback = get_operation_feedback(db, app.id)

    return apps


async def get_apps_with_docker(db, user_id: int = None, skip: int = 0, limit: int = 100):
    ''' Get all apps with docker status info   '''
    apps = await get_all(db, user_id, skip, limit)
    docker_apps = []
    for app in apps:
        if not AppCrud.get_by_id(db, app.id, user_id):
            continue  # Deleted while Docker answered about the previous ones
        repository_item = app.repository_item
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
            "operation_feedback": get_operation_feedback(db, app.id),
        }
        app_name = f"{app.name}-{app.id}"
        docker_app = AppDocker(**app_data)
        proxy_route = await get_router_dir(app_name, await get_docker_client(app.id))
        docker_app.ip = proxy_route.ip
        docker_app.ports = proxy_route.ports
        docker_app.status = proxy_route.status
        docker_app.host_links, docker_app.traefik = await asyncio.to_thread(
            get_app_runtime_access, app_name
        )
        docker_apps.append(docker_app)
    return docker_apps


async def logs(db: Session, app_id: str, user_id: int, since=None):
    ''' Get logs for app services containers '''
    app = await get_app_by_id(db, app_id, user_id, include_runtime=False)
    project_name = f"{app.name}-{app.id}"

    try:
        return await asyncio.to_thread(
            read_app_container_logs, project_name, since
        )
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"No se pudieron obtener los logs de la aplicación: {exc}"
        ) from exc


async def stats(db: Session, app_id: str, user_id: int):
    ''' Get stats for app services containers '''
    app = await get_app_by_id(db, app_id, user_id, include_runtime=False, include_alerts=False)
    project_name = f"{app.name}-{app.id}"
    docker = await get_docker_client(project_name)
    app_stats = await asyncio.to_thread(docker.stats)
    app_stats = [
        service for service in app_stats if service.container_name.startswith(project_name)
    ]
    return app_stats
