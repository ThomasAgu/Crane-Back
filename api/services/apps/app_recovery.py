''' Changes that CRANE makes on its own to recover or protect an app. Each one explains what it did. '''
import asyncio
import json

from fastapi import HTTPException
from sqlalchemy.orm import Session
from starlette import status

import api.db.crud.app_crud as AppCrud
import api.db.crud.app_log_message_crud as AppLogMessageCrud
import api.db.crud.app_version_crud as AppVersionCrud
import api.services.apps.app_deployment as AppDeployment
from api.schemas.app import App
from api.services.apps.app_operations import one_at_a_time
from api.services.apps.app_resources import can_be_raised, raise_limits
from api.services.apps.app_runtime import disconnect_app, update_limits


def _rejected(detail):
    return HTTPException(status_code=status.HTTP_409_CONFLICT, detail=detail)


@one_at_a_time
async def isolate(db: Session, app_id: int):
    ''' Leave the app running without any network. Starting it connects it again '''
    if not await asyncio.to_thread(disconnect_app, app_id):
        raise _rejected("La aplicación no tiene servicios conectados a la red.")
    return (
        "CRANE la aisló: sigue en marcha, pero sin red, para que puedas investigar qué pasó. "
        "Para reconectarla, iniciala."
    )


@one_at_a_time
async def increase_resources(db: Session, app_id: int):
    ''' Raise the CPU and memory of the services without restarting them '''
    app = AppCrud.get_by_id(db, app_id)
    services = json.loads(app.services)
    changes = raise_limits(services)
    if not changes:
        raise _rejected(
            "Sus servicios ya usan el máximo de recursos que definiste." if can_be_raised(services) else
            "Ninguno de sus servicios tiene definido un máximo de CPU o memoria. Agregalo en el laboratorio."
        )
    await asyncio.to_thread(update_limits, app_id, changes)
    AppCrud.set_services(db, app_id, services)

    def describe(change):
        parts = [f"{change['cpus']:g} CPU"] if "cpus" in change else []
        parts += [f"{change['memory_mb']} MB de memoria"] if "memory_mb" in change else []
        return f"'{change['service']}' tiene ahora {' y '.join(parts)}"

    return f"CRANE le dio más recursos sin reiniciarla: {', '.join(map(describe, changes))}."


@one_at_a_time
async def rollback(db: Session, app_id: int):
    ''' Go back to the last configuration that started correctly '''
    app = AppCrud.get_by_id(db, app_id)
    # A failed update leaves its containers, but not its configuration: the saved one is the last that worked
    last_update_failed = any(message.status == "error" for message in AppLogMessageCrud.get_by_app_id(db, app_id))
    if last_update_failed:
        version = AppVersionCrud.configuration(app)
    elif previous := AppVersionCrud.get(db, app_id):
        version = json.loads(previous.configuration)
    else:
        raise _rejected("No tiene una versión anterior que haya funcionado.")

    restored = App(name=app.name, is_uploaded=app.is_uploaded, **version)
    await AppDeployment.update(db, app_id, restored, app.user_id, keep_previous=False)
    if not last_update_failed:
        AppVersionCrud.delete(db, app_id)
    return "CRANE volvió a la última versión que había funcionado."
