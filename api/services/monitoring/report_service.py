''' This module contains services for managing reports '''
from datetime import datetime
from sqlalchemy.orm import Session
import api.db.crud.alert_history_crud as AlertHistoryCrud
from api.services.monitoring.prometheus_metrics_service import (
    get_container_stats_report as query_container_stats_report,
)
import json


TIME_RANGES = {
    '1h': 1,
    '1d': 24,
    '1w': 24 * 7,
    '1m': 24 * 30
}


async def get_container_stats_report(app_id: int, time_range: str = '1h'):
    ''' 
    Get container stats report for an app within a time range
    time_range: '1h', '1d', '1w', '1m'
    '''
    hours = TIME_RANGES.get(time_range, 1)
    return await query_container_stats_report(app_id, time_range, hours)


async def get_alert_history_report(db: Session, app_id: int, time_range: str = '1h'):
    ''' 
    Get alert history report for an app within a time range
    time_range: '1h', '1d', '1w', '1m'
    '''
    hours = TIME_RANGES.get(time_range, 1)
    alerts = AlertHistoryCrud.get_alerts_by_time_range(db, app_id, hours)
    
    if not alerts:
        return {
            'app_id': app_id,
            'time_range': time_range,
            'alerts': [],
            'summary': {
                'total': 0,
                'firing': 0,
                'resolved': 0
            }
        }
    
    # Format alerts for frontend
    formatted_alerts = []
    firing_count = 0
    resolved_count = 0
    
    for alert in alerts:
        formatted_alerts.append({
            'id': alert.id,
            'alert_name': alert.alert_name,
            'status': alert.status,
            'severity': alert.severity,
            'summary': alert.summary,
            'description': alert.description,
            'labels': json.loads(alert.labels) if alert.labels else {},
            'timestamp': (alert.updated_at or alert.created_at).isoformat()
        })
        
        if alert.status == 'firing':
            firing_count += 1
        elif alert.status == 'resolved':
            resolved_count += 1
    
    return {
        'app_id': app_id,
        'time_range': time_range,
        'generated_at': datetime.now().isoformat(),
        'alerts': formatted_alerts,
        'summary': {
            'total': len(alerts),
            'firing': firing_count,
            'resolved': resolved_count
        }
    }


async def get_active_alerts(db: Session, app_id: int):
    ''' Get currently active alerts for an app '''
    alerts = AlertHistoryCrud.get_active_alerts(db, app_id)
    
    formatted_alerts = []
    for alert in alerts:
        formatted_alerts.append({
            'id': alert.id,
            'alert_name': alert.alert_name,
            'status': alert.status,
            'severity': alert.severity,
            'summary': alert.summary,
            'description': alert.description,
            'labels': json.loads(alert.labels) if alert.labels else {},
            'triggered_at': alert.created_at.isoformat()
        })
    
    return {
        'app_id': app_id,
        'active_alerts': formatted_alerts,
        'count': len(formatted_alerts)
    }


async def get_combined_report(db: Session, app_id: int, time_range: str = '1h'):
    ''' Get a combined report with stats and alerts '''
    stats_report = await get_container_stats_report(app_id, time_range)
    alerts_report = await get_alert_history_report(db, app_id, time_range)
    
    return {
        'app_id': app_id,
        'time_range': time_range,
        'generated_at': datetime.now().isoformat(),
        'stats': stats_report,
        'alerts': alerts_report
    }
