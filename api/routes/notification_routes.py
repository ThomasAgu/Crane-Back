import asyncio
import logging
import time

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session
from api.db import models
from api.db.database import SessionLocal, get_db
from api.services.permissions.auth_service import verify_jwt, verify_jwt_for_stream
import api.services.community.notification_service as NotificationService
from api.services.monitoring.sse_service import format_sse

notificationRouter = APIRouter()
logger = logging.getLogger("api-log")


def _get_notifications_after(user_id: int, after_id: int):
    with SessionLocal() as db:
        notifications = (
            db.query(models.Notification)
            .filter(
                models.Notification.user_id == user_id,
                models.Notification.id > after_id,
            )
            .order_by(models.Notification.id)
            .limit(100)
            .all()
        )
        return [
            {
                "id": notification.id,
                "name": notification.name,
                "description": notification.description,
                "read_by_user": notification.read_by_user,
                "created_at": (
                    notification.created_at.isoformat()
                    if notification.created_at
                    else None
                ),
            }
            for notification in notifications
        ]

@notificationRouter.get("/", tags=["Notifications"], description="Get all notifications for the authenticated user", response_model_exclude_none=True)
async def get_notifications(db_user=Depends(verify_jwt), db: Session = Depends(get_db)):
    notifications = await NotificationService.get_notifications_by_user_id(db, db_user.id)
    return notifications


@notificationRouter.get(
    "/stream",
    tags=["Notifications"],
    description="Stream new notifications for the authenticated user using SSE",
)
async def stream_notifications(
    request: Request,
    after_id: int = Query(0, ge=0),
    user_id: int = Depends(verify_jwt_for_stream),
):
    async def events():
        last_id = after_id
        last_heartbeat = time.monotonic()
        while not await request.is_disconnected():
            try:
                notifications = await asyncio.to_thread(
                    _get_notifications_after, user_id, last_id
                )
                for notification in notifications:
                    last_id = notification["id"]
                    yield format_sse(
                        notification,
                        event="notification",
                        event_id=str(last_id),
                    )
                if time.monotonic() - last_heartbeat >= 15:
                    yield ": keepalive\n\n"
                    last_heartbeat = time.monotonic()
            except Exception:
                logger.exception("Failed to stream notifications for user %s", user_id)
                yield format_sse(
                    {"detail": "Notification stream temporarily unavailable"},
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


@notificationRouter.delete('/{notification_id}', tags=["Notifications"], description="Delete a notification by ID")
async def delete_notification(notification_id: int, db_user=Depends(verify_jwt), db: Session = Depends(get_db)):
  notification = await NotificationService.delete_notification(db, notification_id, db_user.id)
  if not notification:
    raise HTTPException(status_code=404, detail="Notification not found")
  return {"detail": "Notification deleted successfully"}

@notificationRouter.post("/{notification_id}/read", tags=["Notifications"], description="Mark a notification as read by ID")
async def mark_notification_as_read(notification_id: int, db_user=Depends(verify_jwt), db: Session = Depends(get_db)):
  notification = await NotificationService.mark_notification_as_read(db, notification_id, db_user.id)
  if not notification:
    raise HTTPException(status_code=404, detail="Notification not found")
  return {"detail": "Notification marked as read successfully"}

@notificationRouter.post("/read-all", tags=["Notifications"], description="Mark all notifications as read for the authenticated user")
async def mark_all_notifications_as_read(db_user=Depends(verify_jwt), db: Session = Depends(get_db)):
  notifications = await NotificationService.mark_all_notifications_as_read(db, db_user.id)
  return {"detail": "All notifications marked as read successfully", "notifications": notifications}