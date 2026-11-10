''' This module contains CRUD operations for alert history '''
from datetime import datetime, timedelta
from sqlalchemy.orm import Session
from sqlalchemy import desc, func, or_
from api.db import models


def create(db: Session, app_id: int, alert_name: str, status: str, 
           alert_id: int = None, severity: str = None, 
           summary: str = None, description: str = None, labels: str = None,
           fingerprint: str = None):
    ''' Create a new alert history record '''
    db_alert_history = models.AlertHistory(
        app_id=app_id,
        alert_id=alert_id,
        alert_name=alert_name,
        status=status,
        severity=severity,
        summary=summary,
        description=description,
        fingerprint=fingerprint,
        labels=labels
    )
    db.add(db_alert_history)
    db.commit()
    db.refresh(db_alert_history)
    return db_alert_history


def has_active_alert_instances(
    db: Session,
    app_id: int,
    alert_name: str,
    alert_id: int = None,
):
    """Return whether any instance of this app-level alert is currently firing."""
    latest_instances = (
        db.query(func.max(models.AlertHistory.id).label("latest_id"))
        .filter(
            models.AlertHistory.app_id == app_id,
            models.AlertHistory.alert_name == alert_name,
            models.AlertHistory.alert_id == alert_id
            if alert_id is not None
            else models.AlertHistory.alert_id.is_(None),
        )
        .group_by(models.AlertHistory.fingerprint)
        .subquery()
    )
    return (
        db.query(models.AlertHistory.id)
        .join(latest_instances, models.AlertHistory.id == latest_instances.c.latest_id)
        .filter(models.AlertHistory.status == "firing")
        .first()
        is not None
    )


def record_alert_state(
    db: Session,
    app_id: int,
    alert_name: str,
    status: str,
    alert_id: int = None,
    severity: str = None,
    summary: str = None,
    description: str = None,
    labels: str = None,
    fingerprint: str = None,
):
    """Persist alert state changes once per fingerprint and lifecycle transition."""
    matching = db.query(models.AlertHistory).filter(
        models.AlertHistory.app_id == app_id,
        models.AlertHistory.alert_name == alert_name,
        models.AlertHistory.fingerprint == fingerprint
        if fingerprint is not None
        else models.AlertHistory.fingerprint.is_(None),
    )
    if alert_id is None:
        matching = matching.filter(models.AlertHistory.alert_id.is_(None))
    else:
        matching = matching.filter(models.AlertHistory.alert_id == alert_id)

    latest = matching.order_by(desc(models.AlertHistory.id)).first()

    if latest is None and fingerprint is not None:
        latest = (
            db.query(models.AlertHistory)
            .filter(
                models.AlertHistory.app_id == app_id,
                models.AlertHistory.alert_name == alert_name,
                models.AlertHistory.alert_id == alert_id
                if alert_id is not None
                else models.AlertHistory.alert_id.is_(None),
                models.AlertHistory.fingerprint.is_(None),
            )
            .order_by(desc(models.AlertHistory.id))
            .first()
        )

    if latest is not None and latest.status == status:
        return latest, False

    return (
        create(
            db,
            app_id=app_id,
            alert_id=alert_id,
            alert_name=alert_name,
            status=status,
            severity=severity,
            summary=summary,
            description=description,
            labels=labels,
            fingerprint=fingerprint,
        ),
        True,
    )


def get_alerts_by_time_range(db: Session, app_id: int, hours: int):
    ''' Get alert history for an app within a time range (in hours) '''
    start_time = datetime.now() - timedelta(hours=hours)
    alerts = (
        db.query(models.AlertHistory)
        .filter(
            models.AlertHistory.app_id == app_id,
            or_(
                models.AlertHistory.created_at >= start_time,
                models.AlertHistory.updated_at >= start_time,
            ),
        )
        .order_by(desc(func.coalesce(
            models.AlertHistory.updated_at,
            models.AlertHistory.created_at,
        )))
        .all()
    )
    return alerts


def get_alerts_by_date_range(db: Session, app_id: int, start_date: datetime, end_date: datetime):
    ''' Get alert history for an app within a specific date range '''
    alerts = (
        db.query(models.AlertHistory)
        .filter(
            models.AlertHistory.app_id == app_id,
            models.AlertHistory.created_at >= start_date,
            models.AlertHistory.created_at <= end_date
        )
        .order_by(desc(models.AlertHistory.created_at))
        .all()
    )
    return alerts


def get_alerts_by_status(db: Session, app_id: int, status: str, hours: int):
    ''' Get alert history for an app filtered by status within a time range '''
    start_time = datetime.now() - timedelta(hours=hours)
    alerts = (
        db.query(models.AlertHistory)
        .filter(
            models.AlertHistory.app_id == app_id,
            models.AlertHistory.status == status,
            models.AlertHistory.created_at >= start_time
        )
        .order_by(desc(models.AlertHistory.created_at))
        .all()
    )
    return alerts


def get_active_alerts(db: Session, app_id: int):
    ''' Get currently active (firing) alerts for an app '''
    subquery = (
        db.query(
            func.max(models.AlertHistory.id).label("latest_id")
        )
        .filter(models.AlertHistory.app_id == app_id)
        .group_by(
            models.AlertHistory.app_id,
            models.AlertHistory.alert_name,
            models.AlertHistory.fingerprint,
        )
        .subquery()
    )
    
    active_alerts = (
        db.query(models.AlertHistory)
        .join(subquery, models.AlertHistory.id == subquery.c.latest_id)
        .filter(
            models.AlertHistory.app_id == app_id,
            models.AlertHistory.status == 'firing'
        )
        .all()
    )
    return active_alerts


def delete_old_alerts(db: Session, days: int = 90):
    ''' Delete alert history older than specified days '''
    cutoff_date = datetime.now() - timedelta(days=days)
    deleted_count = (
        db.query(models.AlertHistory)
        .filter(models.AlertHistory.created_at < cutoff_date)
        .delete()
    )
    db.commit()
    return deleted_count
