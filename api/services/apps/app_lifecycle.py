''' Operations on apps that are already deployed. '''
import asyncio
import logging

from fastapi import HTTPException
from sqlalchemy.orm import Session
from starlette import status

import api.db.crud.app_crud as AppCrud
from api.services.alerts.prometheus_sync_service import sync_alerts_to_prometheus, trigger_prometheus_reload
from api.services.apps.app_operations import compose_up, exclusive, one_at_a_time
from api.services.apps.app_queries import get_app_with_docker, get_apps_with_docker
from api.services.apps.app_runtime import get_router_dir, has_containers, is_isolated, lost_its_networks
from api.services.apps.app_validation import fixed_port_problem
from api.services.apps.generator_service import (
    docker_compose_remove,
    prometheus_scrape_generator,
    prometheus_scrape_remove,
    replace_inherited_folders,
)
from api.services.apps.startup_check import check_app_startup

logger = logging.getLogger("api-log")


def _replace_inherited_folders(app):
    replace_inherited_folders(app.name, app.docker.compose.ps(all=True))


@one_at_a_time
async def start(db: Session, app_id: str, user_id: int = None):
    ''' Start docker compose for app '''
    app = await get_app_with_docker(db, app_id, user_id)
    await asyncio.to_thread(_replace_inherited_folders, app)
    await asyncio.to_thread(app.docker.compose.build)
    if (app.current_scale or 1) > 1 and fixed_port_problem(app.services):
        # Before this was checked, a failed attempt to scale could leave a number of replicas that never existed
        app.current_scale = 1
        AppCrud.set_current_scale(db, app.id, 1)
    options = {}
    if (app.current_scale or 1) > 1:
        options["scales"] = {service.name: app.current_scale for service in app.services}
    if await asyncio.to_thread(lost_its_networks, app.id):
        # Compose starts a stopped container again without its networks
        options["force_recreate"] = True
    await compose_up(app.docker, **options)
    startup_errors = await asyncio.to_thread(
        check_app_startup,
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
    await asyncio.to_thread(trigger_prometheus_reload)
    docker_compose_remove(app.name)
    AppCrud.set_force_stop(db, app.id, False)
    return {"message": f"App {app.name} started"}


@one_at_a_time
async def scale(db: Session, app_id: str, count: int, user_id: int = None):
    ''' Scale app services '''
    app = await get_app_with_docker(db, app_id, user_id)
    if count > 1 and (problem := fixed_port_problem(app.services)):
        db.rollback()
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=problem)
    await asyncio.to_thread(_replace_inherited_folders, app)
    scales = {service.name: count for service in app.services}
    await compose_up(app.docker, scales=scales)
    if count > 0:
        AppCrud.set_force_stop(db, app.id, False)
    return {"message": f"App {app.name} scaled"}


async def add_replica(db: Session, app):
    ''' Scale an app up by one, within its maximum '''
    async with exclusive(app.id):
        db.refresh(app)
        count = (app.current_scale or 1) + 1
        if app.max_scale is not None and count > app.max_scale:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="La aplicación ya tiene su máximo de réplicas.")

        if await asyncio.to_thread(is_isolated, app.id):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="La aplicación está aislada de la red. Reconectala antes de escalarla.",
            )

        result = await scale(db, app.id, count, app.user_id)
        app.current_scale = count
        db.commit()
        return result


@one_at_a_time
async def restart(db: Session, app_id: str, user_id: int):
    ''' Restart app services '''
    app = await get_app_with_docker(db, app_id, user_id)
    await asyncio.to_thread(app.docker.compose.restart)
    AppCrud.set_force_stop(db, app.id, False)
    return {"message": f"App {app.name} restarted"}


@one_at_a_time
async def stop(db: Session, app_id: str, user_id: int):
    ''' Stop app services '''
    app = await get_app_with_docker(db, app_id, user_id)
    await asyncio.to_thread(app.docker.compose.stop)
    AppCrud.set_force_stop(db, app.id, True)
    docker_compose_remove(app.name)
    return {"message": f"App {app.name} stopped"}


def _remove_containers(app):
    ''' Remove the containers of an app. An app that never started can have a Compose file that
    Docker rejects, which is not a problem when there is nothing to remove '''
    try:
        app.docker.compose.down()
    except Exception as exc:
        logger.exception("Could not remove the containers of app %s", app.id)
        try:
            remaining = has_containers(app.id)
        except Exception:
            remaining = True
        if remaining:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=(
                    "No se pudieron eliminar los contenedores, así que la aplicación no se borró. "
                    "Comprobá que Docker esté funcionando y volvé a intentar."
                ),
            ) from exc


@one_at_a_time
async def delete(db: Session, app_id: int, user_id: int):
    """Delete app on db and docker compose."""
    try:
        app = await get_app_with_docker(db, app_id, user_id)
        await asyncio.to_thread(_remove_containers, app)
        deleted_app = AppCrud.delete_physical(db, app.id, user_id)

        docker_compose_remove(app.name)
        prometheus_scrape_remove(app.name)
        await sync_alerts_to_prometheus(db)
        await asyncio.to_thread(trigger_prometheus_reload)

        return {"message": f"App {deleted_app.name} deleted"}

    except HTTPException:
        raise

    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=str(e)
        )


async def refresh_apps_scrapes(db: Session):
    ''' Refresh apps prometheus scrapes '''
    apps = await get_apps_with_docker(db)
    for app in apps:
        app_name = f"{app.name}-{app.id}"
        prometheus_scrape_generator(app_name, app.ip)

    await asyncio.to_thread(trigger_prometheus_reload)
    return {"message": "Apps refreshed"}
