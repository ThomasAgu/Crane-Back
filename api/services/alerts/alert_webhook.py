''' Processes the notifications Alertmanager sends and runs the configured actions. '''
import json
import logging
from typing import Any, Dict

from sqlalchemy.orm import Session

import api.db.crud.alert_history_crud as AlertHistoryCrud
import api.db.crud.app_crud as AppCrud
from api.clients.opa_client import get_opa_raw_data
from api.config.constants import OPA_ALERT_RULES_CONFIG_NAME
from api.db.models import AppPolicy, CustomAlert
from api.schemas.alert import AlertNotification
from api.services.alerts.alert_actions import ACTIONS, AlertEvent, run_action
from api.services.apps.app_operations import one_at_a_time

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


@one_at_a_time
async def _execute_alert_action(db, app_id, action_name, app, alert_name, status, custom_alert=None, summary=None):
    # The user can have changed or deleted the app while the action waited for its turn
    db.expire(app)
    app = AppCrud.get_by_id(db, app_id, None)
    if not app:
        return

    if custom_alert is None and app.force_stop:
        logger.info(
            "Ignoring the action of global alert %s for app %s because its user stopped it",
            alert_name,
            app_id,
        )
        return

    if action_name not in ACTIONS:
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
        await run_action(action_name, db, app, AlertEvent(alert_name, status, summary))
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
                "summary": alert.annotations.summary if alert.annotations else None,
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
                custom_alert, action_name = _resolve_alert_action(
                    db, app_id, alert_name, "firing", opa_config
                )
                if action_name == "start_app":
                    await _execute_alert_action(
                        db, app_id, action_name, context["app"], alert_name, "firing", custom_alert,
                        context["summary"],
                    )
            continue

        status = "firing" if is_firing else "resolved"
        custom_alert, action_name = _resolve_alert_action(
            db, app_id, alert_name, status, opa_config
        )
        await _execute_alert_action(
            db, app_id, action_name, context["app"], alert_name, status, custom_alert,
            context["summary"],
        )

    return {"message": "Alerts processed"}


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
