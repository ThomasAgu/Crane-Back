''' Manages the custom alerts of an app. '''
import asyncio

from fastapi import HTTPException
from sqlalchemy.orm import Session

import api.db.crud.alert_crud as AlertCrud
import api.db.crud.app_policy_crud as AppPolicyCrud
from api.db.models import Action, AppPolicy, CustomAlert
import api.services.alerts.alert_actions as AlertActions
from api.services.alerts.prometheus_sync_service import sync_alerts_to_prometheus, trigger_prometheus_reload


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
        if action_name not in configured_actions or action_name not in AlertActions.ACTIONS:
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
        await asyncio.to_thread(trigger_prometheus_reload)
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
    await asyncio.to_thread(trigger_prometheus_reload)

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
    await asyncio.to_thread(trigger_prometheus_reload)
    return result


def replace_app_alerts(db: Session, app_id: int, alerts):
    ''' Leave an app with exactly the given alerts, without committing '''
    existing_alerts = AlertCrud.get_by_app_id(db, app_id)
    existing_by_name = {alert.alert: alert for alert in existing_alerts}
    incoming_by_name = {alert.alert: alert for alert in alerts}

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
            existing_alert = CustomAlert(
                app_id=app_id,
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

        policy = db.query(AppPolicy).filter(
            AppPolicy.app_id == app_id,
            AppPolicy.alert_id == existing_alert.id,
        ).first()
        if policy:
            policy.firing_action = existing_alert.firing_action
            policy.resolved_action = existing_alert.resolved_action
        else:
            db.add(AppPolicy(
                app_id=app_id,
                alert_id=existing_alert.id,
                firing_action=existing_alert.firing_action,
                resolved_action=existing_alert.resolved_action,
            ))

    for removed_alert in existing_by_name.values():
        db.query(AppPolicy).filter(
            AppPolicy.app_id == app_id,
            AppPolicy.alert_id == removed_alert.id,
        ).delete(synchronize_session=False)
        db.delete(removed_alert)
