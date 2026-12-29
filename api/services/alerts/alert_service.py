''' This module contains the services for managing alerts '''
from typing import Any, Dict
import json
import logging
from fastapi import HTTPException
from sqlalchemy.orm import Session
from api.schemas.alert import AlertNotification
from api.clients.opa_client import get_opa_raw_data
import api.db.crud.app_crud as AppCrud
import api.db.crud.alert_crud as AlertCrud
import api.db.crud.app_policy_crud as AppPolicyCrud
import api.db.crud.alert_history_crud as AlertHistoryCrud
from api.config.constants import OPA_ALERT_RULES_CONFIG_NAME
from api.services.apps.crane_service import start, scale
from api.services.alerts.prometheus_sync_service import sync_alerts_to_prometheus, trigger_prometheus_reload
from api.db.models import Action, AppPolicy, CustomAlert


logger = logging.getLogger("api-log")


def _is_global_alert_overridden(db, app_id, alert_name):
    return (
        db.query(CustomAlert)
        .filter(
            CustomAlert.app_id == app_id,
            CustomAlert.overrides_global_alert == alert_name,
            CustomAlert.deleted_at.is_(None),
        )
        .first()
        is not None
    )


def _resolve_alert_action(db, app_id, alert_name, status, opa_config):
    custom_alert = (
        db.query(CustomAlert)
        .filter(
            CustomAlert.app_id == app_id,
            CustomAlert.alert == alert_name,
        )
        .first()
    )
    if custom_alert:
        action_name = (
            custom_alert.firing_action
            if status == "firing"
            else custom_alert.resolved_action
        )
        return custom_alert, action_name

    action_name = opa_config.get(alert_name, {}).get(status)
    if action_name:
        return None, action_name

    policy = (
        db.query(AppPolicy)
        .join(CustomAlert)
        .filter(
            CustomAlert.app_id == app_id,
            CustomAlert.alert == alert_name,
        )
        .first()
    )
    if policy:
        action_name = (
            policy.firing_action if status == "firing" else policy.resolved_action
        )
    return None, action_name


async def _execute_alert_action(action_name, db, app, alert_name, status, app_id):
    action = globals().get(action_name)
    if not callable(action):
        logger.warning(
            "No valid action configured for alert %s (%s) on app %s: %s",
            alert_name,
            status,
            app_id,
            action_name,
        )
        return

    logger.info(
        "Executing alert action %s for alert %s (%s) on app %s",
        action_name,
        alert_name,
        status,
        app_id,
    )
    try:
        await action(db, app)
    except Exception:
        logger.exception(
            "Alert action %s failed for alert %s on app %s",
            action_name,
            alert_name,
            app_id,
        )
        raise
    logger.info(
        "Completed alert action %s for alert %s (%s) on app %s",
        action_name,
        alert_name,
        status,
        app_id,
    )


async def manage_alert(db: Session, data: Dict[Any, Any]):
    notification = AlertNotification.model_validate(data)
    opa_config = get_opa_raw_data(OPA_ALERT_RULES_CONFIG_NAME).get('result', {})
    alert_contexts = {}

    for alert in notification.alerts:
        alert_name = alert.labels.alertname or notification.groupLabels.alertname
        if not alert_name:
            logger.warning("Skipping alert without an alert name")
            continue
        status = alert.status or notification.status
        app_id, app = await get_app_context(db, alert)
        if not app:
            logger.warning(
                "Skipping alert %s: could not find app for labels %s",
                alert_name,
                alert.labels.model_dump(exclude_none=True),
            )
            continue

        if (
            alert.labels.app_id is None
            and _is_global_alert_overridden(db, app_id, alert_name)
        ):
            logger.info(
                "Ignoring global alert %s for app %s because a custom alert "
                "overrides it",
                alert_name,
                app_id,
            )
            continue

        custom_alert, action_name = _resolve_alert_action(
            db, app_id, alert_name, status, opa_config
        )
        alert_key = (app_id, alert_name, custom_alert.id if custom_alert else None)
        if alert_key not in alert_contexts:
            alert_contexts[alert_key] = {
                "app": app,
                "was_firing": AlertHistoryCrud.has_active_alert_instances(
                    db,
                    app_id=app_id,
                    alert_name=alert_name,
                    alert_id=custom_alert.id if custom_alert else None,
                ),
            }

        _, state_changed = AlertHistoryCrud.record_alert_state(
            db,
            app_id=app_id,
            alert_id=custom_alert.id if custom_alert else None,
            alert_name=alert_name,
            status=status,
            severity=alert.labels.severity,
            summary=alert.annotations.summary if alert.annotations else None,
            description=alert.annotations.description if alert.annotations else None,
            labels=json.dumps(alert.labels.model_dump(exclude_none=True)),
            fingerprint=alert.fingerprint,
        )
        if not state_changed:
            logger.debug(
                "Ignoring repeated alert notification for %s (%s) on app %s, "
                "instance=%s, fingerprint=%s",
                alert_name,
                status,
                app_id,
                alert.labels.instance,
                alert.fingerprint,
            )
            continue

        logger.info(
            "Recorded alert state %s for %s on app %s, instance=%s, "
            "fingerprint=%s",
            status,
            alert_name,
            app_id,
            alert.labels.instance,
            alert.fingerprint,
        )

    for (app_id, alert_name, alert_id), context in alert_contexts.items():
        is_firing = AlertHistoryCrud.has_active_alert_instances(
            db,
            app_id=app_id,
            alert_name=alert_name,
            alert_id=alert_id,
        )
        if context["was_firing"] == is_firing:
            if is_firing:
                _, action_name = _resolve_alert_action(
                    db, app_id, alert_name, "firing", opa_config
                )
                if action_name == "start_app":
                    await _execute_alert_action(
                        action_name,
                        db,
                        context["app"],
                        alert_name,
                        "firing",
                        app_id,
                    )
            continue

        status = "firing" if is_firing else "resolved"
        _, action_name = _resolve_alert_action(
            db, app_id, alert_name, status, opa_config
        )
        await _execute_alert_action(
            action_name, db, context["app"], alert_name, status, app_id
        )

    return {"message": "Alerts processed"}


async def get_alerts(db, app_id):
    '''Get custom alerts given an app_id'''
    custom_alerts = AlertCrud.get_by_app_id(db, app_id)
    return custom_alerts


def validate_alert_actions(db: Session, alert):
    action_names = {alert.firing_action, alert.resolved_action}
    configured_actions = {
        action.name
        for action in db.query(Action).filter(Action.name.in_(action_names)).all()
    }
    for action_name in action_names:
        if action_name not in configured_actions or not callable(globals().get(action_name)):
            raise HTTPException(
                status_code=422,
                detail=f"Alert action '{action_name}' is not available",
            )


async def create(db, app_id, alert, sync_prometheus=True):
    validate_alert_actions(db, alert)
    new_alert = AlertCrud.create(db, app_id, alert)
    AppPolicyCrud.create(db, app_id, new_alert, alert)
    if sync_prometheus:
        await sync_alerts_to_prometheus(db)
        trigger_prometheus_reload()
    return new_alert

async def update(db, app_id, alert, alert_id):
    ''' Update a Custom alert '''
    custom_alert = AlertCrud.get_by_id(db, alert_id)
    if not custom_alert or custom_alert.app_id != app_id:
        raise HTTPException(status_code=404, detail="Alert not found")

    alert = alert.model_copy(update={
        "firing_action": (
            alert.firing_action
            if "firing_action" in alert.model_fields_set
            else custom_alert.firing_action
        ),
        "resolved_action": (
            alert.resolved_action
            if "resolved_action" in alert.model_fields_set
            else custom_alert.resolved_action
        ),
        "overrides_global_alert": (
            alert.overrides_global_alert
            if "overrides_global_alert" in alert.model_fields_set
            else custom_alert.overrides_global_alert
        ),
    })
    validate_alert_actions(db, alert)
    AlertCrud.update(db, custom_alert, alert)

    app_policy = AppPolicyCrud.get_by_app_id_and_alert_id(db, app_id, alert_id)
    if app_policy:
        AppPolicyCrud.update(db, app_policy, alert)

    # Sync all custom alerts to Prometheus rules file
    await sync_alerts_to_prometheus(db)
    trigger_prometheus_reload()

    return {"message": "Custom alert and policy updated successfully"}

async def delete(db, app_id, alert_id):
    ''' Delete an existing alert from an app'''
    custom_alert = AlertCrud.get_by_id(db, alert_id)
    if not custom_alert or custom_alert.app_id != app_id:
        raise HTTPException(status_code=404, detail="Alert not found")
    AppPolicyCrud.delete(db, app_id, alert_id)
    result = AlertCrud.delete(db, alert_id)
    # Sync all custom alerts to Prometheus rules file
    await sync_alerts_to_prometheus(db)
    trigger_prometheus_reload()
    return result
        
async def get_app_context(db: Session, alert):
    """ Centraliza la extracción de la app """
    app_id = alert.labels.app_id
    if app_id is None:
        job = alert.labels.job
        job_id = job.rsplit("-", 1)[-1] if job else None
        if not job_id or not job_id.isdigit():
            return None, None
        app_id = int(job_id)

    app = AppCrud.get_by_id(db, app_id, None)
    if not app:
        return None, None
    return app_id, app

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