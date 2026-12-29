from sqlalchemy.orm import Session
from api.db import models, schemas

def create(db: Session, user_group: schemas.UserGroupCreate):
    ''' Assign an user to a group with a specific role '''
    db_user_group = models.UserGroup(**user_group.dict())
    db.add(db_user_group)
    db.commit()
    db.refresh(db_user_group)
    return db_user_group

def delete(db: Session, user_group_id: int):
    ''' Delete a user group association by ID '''
    user_group = db.query(models.UserGroup).filter(models.UserGroup.id == user_group_id).first()
    if user_group:
        db.delete(user_group)
        db.commit()
    return user_group
