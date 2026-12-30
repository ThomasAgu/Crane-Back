''' The previous configuration of each app, to go back to it when the current one fails. '''
import json

from sqlalchemy.orm import Session

from api.db import models


def _loads(value):
    return json.loads(value) if isinstance(value, str) else value


def configuration(app: models.App):
    ''' What defines how an app is deployed '''
    return {
        "services": _loads(app.services) or [],
        "environment": _loads(app.environment) or {},
        "min_scale": app.min_scale,
        "current_scale": app.current_scale,
        "max_scale": app.max_scale,
    }


def get(db: Session, app_id: int):
    return db.query(models.AppVersion).filter(models.AppVersion.app_id == app_id).first()


def save(db: Session, app_id: int, version: dict):
    ''' Replace the previous configuration of an app '''
    row = get(db, app_id) or models.AppVersion(app_id=app_id)
    row.configuration = json.dumps(version)
    db.add(row)
    db.commit()


def delete(db: Session, app_id: int):
    db.query(models.AppVersion).filter(models.AppVersion.app_id == app_id).delete()
    db.commit()
