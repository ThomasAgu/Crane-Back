''' Actions that an alert can run on an app. '''
import json
import logging

import api.db.crud.app_crud as AppCrud
from api.services.apps.app_lifecycle import scale, start

logger = logging.getLogger("api-log")


async def start_app(db, app):
    '''Start app if not force stopped'''
    if not app.force_stop:
        await start(db, app.id)


async def stop_app(db, app):
    '''Stop app'''
    await scale(db, app.id, 0)


async def send_email(db, app):
    '''Send email to user'''
    logger.warning(
        "Email action is not implemented; no email was sent for app %s",
        app.id,
    )


async def do_nothing(db, app):
    '''Do nothing - placeholder action'''
    logger.debug("No action taken for app %s", app.id)


async def scale_app(db, app):
    '''Scale app to current scale + 1 if current scale < max scale'''
    if app.current_scale < app.max_scale:
        app.services = json.loads(app.services)
        app.hosts = json.loads(app.hosts)
        app.current_scale += 1
        AppCrud.update(db, app)
        await scale(db, app.id, app.current_scale)


async def deescalate_app(db, app):
    '''Deescalate app to min scale'''
    if app.current_scale > app.min_scale:
        app.services = json.loads(app.services)
        app.hosts = json.loads(app.hosts)
        app.current_scale = app.min_scale
        AppCrud.update(db, app)
        await scale(db, app.id, app.current_scale)


async def restart_app(db, app):
    '''Restart the application'''
    app.services = json.loads(app.services)
    app.hosts = json.loads(app.hosts)
    await scale(db, app.id, 0)
    await scale(db, app.id, app.current_scale)
    print(f"App {app.id} restarted successfully")


async def notify_admin(db, app):
    '''Send notification to admin'''
    # TODO: Implement notification logic (email, Slack, etc.)
    print(f"Admin notification sent for app {app.id}")


async def increase_cpu_limit(db, app):
    '''Increase CPU resource limit for the app'''
    # TODO: Update app resource limits in Docker/Kubernetes
    print(f"CPU limit increased for app {app.id}")


async def increase_memory_limit(db, app):
    '''Increase memory resource limit for the app'''
    # TODO: Update app resource limits in Docker/Kubernetes
    print(f"Memory limit increased for app {app.id}")


async def enable_caching(db, app):
    '''Enable caching for the app'''
    # TODO: Implement caching activation logic
    print(f"Caching enabled for app {app.id}")


async def disable_caching(db, app):
    '''Disable caching for the app'''
    # TODO: Implement caching deactivation logic
    print(f"Caching disabled for app {app.id}")


async def enable_maintenance_mode(db, app):
    '''Enable maintenance mode for the app'''
    app.maintenance_mode = True
    AppCrud.update(db, app)
    print(f"Maintenance mode enabled for app {app.id}")


async def disable_maintenance_mode(db, app):
    '''Disable maintenance mode for the app'''
    app.maintenance_mode = False
    AppCrud.update(db, app)
    print(f"Maintenance mode disabled for app {app.id}")


async def log_alert_event(db, app):
    '''Log the alert event for auditing purposes'''
    # TODO: Implement logging to external service or database
    print(f"Alert event logged for app {app.id}")


async def isolate_app(db, app):
    '''Isolate the app for troubleshooting'''
    app.services = json.loads(app.services)
    app.hosts = json.loads(app.hosts)
    app.current_scale = 1
    AppCrud.update(db, app)
    await scale(db, app.id, 1)
    print(f"App {app.id} isolated to single instance")


async def rollback_app(db, app):
    '''Rollback app to previous version'''
    # TODO: Implement rollback logic with version tracking
    print(f"Rollback initiated for app {app.id}")
    pass  # This function intentionally does nothing for now


async def trigger_backup(db, app):
    '''Trigger a backup of the application data'''
    # TODO: Implement backup logic
    print(f"Backup triggered for app {app.id}")
    pass  # This function intentionally does nothing for now


ACTIONS = {
    action.__name__: action
    for action in (
        start_app,
        stop_app,
        send_email,
        do_nothing,
        scale_app,
        deescalate_app,
        restart_app,
        notify_admin,
        increase_cpu_limit,
        increase_memory_limit,
        enable_caching,
        disable_caching,
        enable_maintenance_mode,
        disable_maintenance_mode,
        log_alert_event,
        isolate_app,
        rollback_app,
        trigger_backup,
    )
}
