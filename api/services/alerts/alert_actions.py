''' Actions that an alert can run on an app. '''
import logging
from dataclasses import dataclass

from fastapi import HTTPException

import api.db.crud.app_crud as AppCrud
from api.services.alerts.alert_messages import notify_admins as send_to_admins
from api.services.alerts.alert_messages import notify_owner as send_to_owner
from api.services.apps import app_recovery
from api.services.apps.app_lifecycle import add_replica, scale, start

logger = logging.getLogger("api-log")


@dataclass
class AlertEvent:
    ''' What happened, for the messages of the actions '''
    name: str
    status: str
    summary: str | None = None


async def start_app(db, app, event):
    '''Start the app'''
    await start(db, app.id)


async def stop_app(db, app, event):
    '''Stop every service of the app, keeping its proxy'''
    await scale(db, app.id, 0)


async def restart_app(db, app, event):
    '''Create the containers of the app again'''
    count = app.current_scale or 1
    await scale(db, app.id, 0)
    await scale(db, app.id, count)


async def scale_app(db, app, event):
    '''Add a replica, unless the app is already at its maximum'''
    if app.max_scale is None or (app.current_scale or 1) < app.max_scale:
        await add_replica(db, app)


async def deescalate_app(db, app, event):
    '''Go back to the minimum scale'''
    count = max(app.min_scale or 1, 1)
    if (app.current_scale or 1) > count:
        await scale(db, app.id, count)
        AppCrud.set_current_scale(db, app.id, count)


async def rollback_app(db, app, event):
    '''Go back to the last configuration that worked, and tell the owner'''
    await send_to_owner(db, app, event, outcome=await app_recovery.rollback(db, app.id))


async def increase_resources(db, app, event):
    '''Raise the CPU and memory of the services, and tell the owner'''
    await send_to_owner(db, app, event, outcome=await app_recovery.increase_resources(db, app.id))


async def isolate_app(db, app, event):
    '''Take the app off the network without stopping it, and tell the owner'''
    await send_to_owner(db, app, event, outcome=await app_recovery.isolate(db, app.id))


async def notify_owner(db, app, event):
    '''Notify the owner of the app'''
    await send_to_owner(db, app, event)


async def notify_admins(db, app, event):
    '''Notify every administrator'''
    await send_to_admins(db, app, event)


async def do_nothing(db, app, event):
    '''Only leave the alert in the history'''


ACTIONS = {
    action.__name__: action
    for action in (
        start_app, restart_app, stop_app, rollback_app, scale_app, deescalate_app, increase_resources, isolate_app,
        notify_owner, notify_admins, do_nothing,
    )
}


async def run_action(name, db, app, event):
    ''' Run an action. If the app does not allow it, its owner is told why '''
    try:
        await ACTIONS[name](db, app, event)
    except HTTPException as exc:
        logger.warning("Alert action %s was rejected for app %s: %s", name, app.id, exc.detail)
        await send_to_owner(db, app, event, problem=exc.detail)
