from sqlalchemy.orm import Session
from api.db import models

REPLACED_ACTIONS = {
    "send_email": "notify_owner", "notify_admin": "notify_admins",
    "increase_cpu_limit": "increase_resources", "increase_memory_limit": "increase_resources",
}


def get_all(db: Session, skip: int = 0, limit: int = 100):
    ''' Get all actions '''
    return db.query(models.Action).order_by(models.Action.id).offset(skip).limit(limit).all()


def sync(db: Session, actions: list):
    ''' Leave only the actions of this version, also in the alerts already saved '''
    names = [action["name"] for action in actions]
    if [(action.name, action.description) for action in get_all(db)] != [
        (action["name"], action["description"]) for action in actions
    ]:
        db.query(models.Action).delete()
        db.add_all(models.Action(**action) for action in actions)

    for model in (models.CustomAlert, models.AppPolicy):
        for column in ("firing_action", "resolved_action"):
            for row in db.query(model).filter(getattr(model, column).not_in(names)):
                setattr(row, column, REPLACED_ACTIONS.get(getattr(row, column), "do_nothing"))
    db.commit()
