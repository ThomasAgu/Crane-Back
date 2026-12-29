''' This module contains the routes for reporting '''
import asyncio
import json
import logging
import time

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session
from api.db import models
from api.db.crud.app_crud import get_by_id as get_app_by_id
from api.db.database import SessionLocal, get_db
from api.services.permissions.auth_service import get_owned_app, verify_jwt_for_stream
import api.services.monitoring.report_service as ReportService
from api.services.monitoring.sse_service import format_sse

reportRouter = APIRouter()
logger = logging.getLogger("api-log")


def _get_alerts_after(app_id: int, after_id: int):
    with SessionLocal() as db:
        alerts = (
            db.query(models.AlertHistory)
            .filter(
                models.AlertHistory.app_id == app_id,
                models.AlertHistory.id > after_id,
            )
            .order_by(models.AlertHistory.id)
            .limit(100)
            .all()
        )
        return [
            {
                "id": alert.id,
                "alert_name": alert.alert_name,
                "status": alert.status,
                "severity": alert.severity,
                "summary": alert.summary,
                "description": alert.description,
                "labels": json.loads(alert.labels) if alert.labels else {},
                "timestamp": (
                    (alert.updated_at or alert.created_at).isoformat()
                    if alert.updated_at or alert.created_at
                    else None
                ),
            }
            for alert in alerts
        ]


@reportRouter.get("/{app_id}/stats", tags=["Reports"], 
                  description="Get historical container stats for an app",
                  response_model_exclude_none=True, 
                  dependencies=[Depends(get_owned_app)])
async def get_stats_report(
    app_id: int,
    time_range: str = Query('1h', regex='^(1h|1d|1w|1m)$'),
):
    """
    Get container statistics report for an app.
    
    Query Parameters:
    - time_range: '1h' (1 hour), '1d' (1 day), '1w' (1 week), '1m' (1 month)
    
    Returns aggregated stats (avg, min, max) and detailed data points.
    """
    return await ReportService.get_container_stats_report(app_id, time_range)


@reportRouter.get("/{app_id}/alerts", tags=["Reports"],
                  description="Get alert history for an app",
                  response_model_exclude_none=True,
                  dependencies=[Depends(get_owned_app)])
async def get_alerts_report(
    app_id: int,
    time_range: str = Query('1h', regex='^(1h|1d|1w|1m)$'),
    db: Session = Depends(get_db)
):
    """
    Get alert history report for an app.
    
    Query Parameters:
    - time_range: '1h' (1 hour), '1d' (1 day), '1w' (1 week), '1m' (1 month)
    
    Returns list of triggered alerts with status and summary.
    """
    return await ReportService.get_alert_history_report(db, app_id, time_range)


@reportRouter.get(
    "/{app_id}/alerts/stream",
    tags=["Reports"],
    description="Stream alert history changes for an app using SSE",
)
async def stream_alerts(
    app_id: int,
    request: Request,
    after_id: int = Query(0, ge=0),
    user_id: int = Depends(verify_jwt_for_stream),
):
    with SessionLocal() as db:
        if not get_app_by_id(db, app_id, user_id):
            raise HTTPException(status_code=404, detail="App not found")

    async def events():
        last_id = after_id
        last_heartbeat = time.monotonic()
        while not await request.is_disconnected():
            try:
                alerts = await asyncio.to_thread(_get_alerts_after, app_id, last_id)
                for alert in alerts:
                    last_id = alert["id"]
                    yield format_sse(
                        alert,
                        event="alert",
                        event_id=str(last_id),
                    )
                if time.monotonic() - last_heartbeat >= 15:
                    yield ": keepalive\n\n"
                    last_heartbeat = time.monotonic()
            except Exception:
                logger.exception("Failed to stream alerts for app %s", app_id)
                yield format_sse(
                    {"detail": "Alert stream temporarily unavailable"},
                    event="error",
                )
                await asyncio.sleep(2)
                continue
            await asyncio.sleep(1)

    return StreamingResponse(
        events(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
            "Connection": "keep-alive",
        },
    )


@reportRouter.get("/{app_id}/alerts/active", tags=["Reports"],
                  description="Get currently active alerts for an app",
                  response_model_exclude_none=True,
                  dependencies=[Depends(get_owned_app)])
async def get_active_alerts(
    app_id: int,
    db: Session = Depends(get_db)
):
    """
    Get currently active (firing) alerts for an app.
    
    Returns only alerts with 'firing' status.
    """
    return await ReportService.get_active_alerts(db, app_id)


@reportRouter.get("/{app_id}/combined", tags=["Reports"],
                  description="Get combined stats and alerts report",
                  response_model_exclude_none=True,
                  dependencies=[Depends(get_owned_app)])
async def get_combined_report(
    app_id: int,
    time_range: str = Query('1h', regex='^(1h|1d|1w|1m)$'),
    db: Session = Depends(get_db)
):
    """
    Get a combined report with both container stats and alert history.
    
    Query Parameters:
    - time_range: '1h' (1 hour), '1d' (1 day), '1w' (1 week), '1m' (1 month)
    
    Returns both stats and alerts in a single response.
    """
    return await ReportService.get_combined_report(db, app_id, time_range)
