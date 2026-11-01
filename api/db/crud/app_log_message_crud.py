from datetime import datetime

from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.orm import Session

from api.db import models

VALID_STATUSES = {"error", "success", "rejected"}


def get_by_app_id(db: Session, app_id: int):
    return db.query(models.AppLogMessage).filter(
        models.AppLogMessage.app_id == app_id
    ).order_by(
        models.AppLogMessage.checked_at.desc(),
        models.AppLogMessage.id.desc(),
    ).all()


def upsert(
    db: Session,
    app_id: int,
    status: str,
    message: str,
    commit: bool = True,
):
    if status not in VALID_STATUSES:
        raise ValueError(
            f"Invalid app log status {status!r}; expected one of "
            f"{', '.join(sorted(VALID_STATUSES))}"
        )

    checked_at = datetime.now()
    slot_condition = (
        models.AppLogMessage.status == "rejected"
        if status == "rejected"
        else models.AppLogMessage.status != "rejected"
    )
    statement = insert(models.AppLogMessage).values(
        app_id=app_id,
        status=status,
        message=message,
        checked_at=checked_at,
    )
    statement = statement.on_conflict_do_update(
        index_elements=[models.AppLogMessage.app_id],
        index_where=slot_condition,
        set_={
            "status": status,
            "message": message,
            "checked_at": checked_at,
        },
    )
    db.execute(statement)

    if commit:
        db.commit()

    return get_by_app_id(db, app_id)

def delete_by_app_id(db: Session, app_id: int, commit: bool = True):
    deleted_count = db.query(models.AppLogMessage).filter(
        models.AppLogMessage.app_id == app_id
    ).delete(synchronize_session=False)
    if deleted_count and commit:
        db.commit()
    return deleted_count

def delete_by_app_id_and_status(db: Session, app_id: int, status: str, commit: bool = True):
    deleted_count = db.query(models.AppLogMessage).filter(
        models.AppLogMessage.app_id == app_id,
        models.AppLogMessage.status == status,
    ).delete(synchronize_session=False)
    if deleted_count and commit:
        db.commit()
    return deleted_count
