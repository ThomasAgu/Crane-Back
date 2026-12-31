''' Messages about alerts: always as a notification of CRANE and also by email when it is configured. '''
import asyncio
import logging

import api.db.crud.notification_crud as NotificationCrud
from api.clients.email_client import email_is_configured, send_email
from api.db import models
from api.db.schemas import NotificationCreate

logger = logging.getLogger("api-log")


def _write(app, event, problem, outcome):
    if outcome:
        change = 'se activó' if event.status == 'firing' else 'se resolvió'
        return f"CRANE actuó sobre '{app.name}'", f"La alerta '{event.name}' {change}. {outcome}"
    if problem:
        return (
            f"No se pudo actuar sobre '{app.name}'",
            f"La alerta '{event.name}' intentó hacer un cambio en la aplicación, pero no se pudo. {problem}",
        )
    fired = event.status == "firing"
    title = f"{'Alerta' if fired else 'Alerta resuelta'} en '{app.name}': {event.name}"
    description = f"{'Se activó' if fired else 'Se resolvió'} la alerta '{event.name}' de la aplicación '{app.name}'."
    return title, f"{description} {event.summary}" if fired and event.summary else description


async def _send(db, users, app, event, problem=None, outcome=None):
    title, description = _write(app, event, problem, outcome)
    emails = [user.email for user in users if user.email]
    for user_id in [user.id for user in users]:
        NotificationCrud.create(db, NotificationCreate(user_id=user_id, name=title, description=description))

    if not email_is_configured():
        return
    for email in emails:
        try:
            await asyncio.to_thread(send_email, email, f"CRANE: {title}", description)
        except Exception:
            logger.exception("Could not send the email about alert %s of app %s", event.name, app.id)


async def notify_owner(db, app, event, problem=None, outcome=None):
    await _send(db, [app.user] if app.user else [], app, event, problem, outcome)


async def notify_admins(db, app, event):
    admins = (
        db.query(models.User).join(models.UserRole).join(models.Role)
        .filter(models.Role.name == "ADMIN", models.User.is_active.is_(True))
        .distinct().all()
    )
    await _send(db, admins, app, event)
