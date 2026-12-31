import asyncio
import logging
import time
from datetime import timedelta

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session
from starlette import status
from api.schemas.app import App
from api.db.database import SessionLocal, get_db
from api.services.permissions.auth_service import get_owned_app, verify_jwt, verify_jwt_for_stream
import api.services.apps.app_deployment as AppDeployment
import api.services.apps.app_lifecycle as AppLifecycle
import api.services.apps.app_queries as AppQueries
import api.services.community.repository_item_service as RepositoryItemService
from api.services.apps.app_validation import validate_app_configuration
from api.services.apps.generator_service import portable_compose
from api.services.monitoring.sse_service import format_sse, get_new_log_lines

appRouter = APIRouter()
logger = logging.getLogger("api-log")


@appRouter.get("/", tags=["Apps"], description="Get all user apps", response_model_exclude_none=True)
async def get(db_user=Depends(verify_jwt), db: Session = Depends(get_db)):
    apps = await AppQueries.get_apps_with_docker(db, db_user.id)
    return apps


@appRouter.post("/", tags=["Apps"], description="Create a new app and return its startup status", response_model_exclude_none=True)
async def create(app: App, db_user=Depends(verify_jwt), db: Session = Depends(get_db)):
    appExist = await AppQueries.get_app_by_name_and_user_id(db, app.name, db_user.id)
    if appExist:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="App with this name already exists")

    app = await AppDeployment.create(db, app, db_user.id)
    return app


@appRouter.post("/compose", tags=["Apps"], description="Get the Compose file of an app without creating it", dependencies=[Depends(verify_jwt)])
async def compose(app: App):
    validate_app_configuration(app)
    return {"content": portable_compose(app)}


@appRouter.patch("/{app_id}", tags=["Apps"], description="Update an app and return its startup status", response_model_exclude_none=True)
async def update(app_id: str, app: App, db_user=Depends(verify_jwt), db: Session = Depends(get_db)):
    app = await AppDeployment.update(db, app_id, app, db_user.id)
    return app


@appRouter.get("/{app_id}", tags=["Apps"], description="Get an app", response_model_exclude_none=True)
async def get_app(app_id: str, db_user=Depends(verify_jwt), db: Session = Depends(get_db)):
    app = await AppQueries.get_app_by_id(db, app_id, db_user.id)
    return app


@appRouter.delete("/{app_id}", tags=["Apps"], description="Delete an app")
async def delete(app_id: str, db_user=Depends(verify_jwt), db: Session = Depends(get_db)):
    appInRepo = await RepositoryItemService.get_repository_item_by_app_approved(db, app_id, db_user.id)
    if appInRepo:
        detail = (
            "La aplicación está publicada en el repositorio. Eliminala del repositorio antes de borrarla."
            if appInRepo.state == "approved" else
            "La aplicación está esperando que la aprueben en el repositorio. "
            "Vas a poder borrarla si la rechazan o, si la aprueban, después de eliminarla del repositorio."
        )
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=detail)

    app = await AppLifecycle.delete(db, app_id, db_user.id)
    return app


@appRouter.post("/{app_id}/start", tags=["Apps"], description="Start services of the app")
async def start(app_id: str, db_user=Depends(verify_jwt), db: Session = Depends(get_db)):
    try:
        app = await AppLifecycle.start(db, app_id, db_user.id)
    except RuntimeError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc
    return app


@appRouter.post("/{app_id}/stop", tags=["Apps"], description="Stop services of the app")
async def stop(app_id: str, db_user=Depends(verify_jwt), db: Session = Depends(get_db)):
    app = await AppLifecycle.stop(db, app_id, db_user.id)
    return app


@appRouter.post("/{app_id}/scale", tags=["Apps"], description="Generate a new instance of the app services")
async def scale(app=Depends(get_owned_app), db: Session = Depends(get_db)):
    return await AppLifecycle.add_replica(db, app)


@appRouter.post("/{app_id}/restart", tags=["Apps"], description="Restart services of the app")
async def restart(app_id: str, db_user=Depends(verify_jwt), db: Session = Depends(get_db)):
    app = await AppLifecycle.restart(db, app_id, db_user.id)
    return app


@appRouter.post("/{app_id}/logs", tags=["Apps"], description="Get logs for app")
async def logs(app_id: str, db_user=Depends(verify_jwt), db: Session = Depends(get_db)):
    app_logs = await AppQueries.logs(db, app_id, db_user.id)
    return app_logs


@appRouter.get("/{app_id}/logs/stream", tags=["Apps"], description="Stream new app logs using SSE")
async def stream_logs(
    app_id: str,
    request: Request,
    interval_seconds: int = Query(2, ge=1, le=30),
    user_id: int = Depends(verify_jwt_for_stream),
):
    async def events():
        previous_lines = []
        last_heartbeat = time.monotonic()
        while not await request.is_disconnected():
            try:
                with SessionLocal() as stream_db:
                    snapshot = await AppQueries.logs(
                        stream_db,
                        app_id,
                        user_id,
                        since=timedelta(seconds=interval_seconds * 3 + 2),
                    )
                current_lines = str(snapshot).splitlines()
                new_lines = get_new_log_lines(previous_lines, current_lines)
                previous_lines = current_lines[-500:]
                if new_lines:
                    yield format_sse(
                        {"app_id": app_id, "lines": new_lines},
                        event="logs",
                    )
                if time.monotonic() - last_heartbeat >= 15:
                    yield ": keepalive\n\n"
                    last_heartbeat = time.monotonic()
            except HTTPException as exc:
                logger.warning(
                    "Log stream failed for app %s with status %s",
                    app_id,
                    exc.status_code,
                )
                yield format_sse(
                    {"detail": exc.detail, "status_code": exc.status_code},
                    event="error",
                )
                if exc.status_code < 500:
                    return
                await asyncio.sleep(interval_seconds)
                continue
            except Exception:
                logger.exception("Failed to stream logs for app %s", app_id)
                yield format_sse(
                    {"detail": "Log stream temporarily unavailable"},
                    event="error",
                )
                await asyncio.sleep(interval_seconds)
                continue
            await asyncio.sleep(interval_seconds)

    return StreamingResponse(
        events(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
            "Connection": "keep-alive",
        },
    )


@appRouter.post("/{app_id}/stats", tags=["Apps"], description="Get stats for app")
async def stats(app_id: str, db_user=Depends(verify_jwt), db: Session = Depends(get_db)):
    app_stats = await AppQueries.stats(db, app_id, db_user.id)
    return app_stats


@appRouter.get("/{app_id}/stats/stream", tags=["Apps"], description="Stream app stats using SSE")
async def stream_stats(
    app_id: str,
    request: Request,
    interval_seconds: int = Query(5, ge=1, le=60),
    user_id: int = Depends(verify_jwt_for_stream),
):
    async def events():
        last_heartbeat = time.monotonic()
        while not await request.is_disconnected():
            try:
                with SessionLocal() as stream_db:
                    app_stats = await AppQueries.stats(
                        stream_db, app_id, user_id
                    )
                yield format_sse(
                    {"app_id": app_id, "stats": app_stats},
                    event="stats",
                )
                if time.monotonic() - last_heartbeat >= 15:
                    yield ": keepalive\n\n"
                    last_heartbeat = time.monotonic()
            except HTTPException as exc:
                logger.warning(
                    "Stats stream failed for app %s with status %s",
                    app_id,
                    exc.status_code,
                )
                yield format_sse(
                    {"detail": exc.detail, "status_code": exc.status_code},
                    event="error",
                )
                if exc.status_code < 500:
                    return
                await asyncio.sleep(interval_seconds)
                continue
            except Exception:
                logger.exception("Failed to stream stats for app %s", app_id)
                yield format_sse(
                    {"detail": "Stats stream temporarily unavailable"},
                    event="error",
                )
                await asyncio.sleep(interval_seconds)
                continue
            await asyncio.sleep(interval_seconds)

    return StreamingResponse(
        events(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
            "Connection": "keep-alive",
        },
    )


@appRouter.post("/refresh", tags=["Apps"], description="Refresh apps scrapes on prometheus yaml and database", dependencies=[Depends(verify_jwt)])
async def refresh(db: Session = Depends(get_db)):
    apps = await AppLifecycle.refresh_apps_scrapes(db)
    return apps