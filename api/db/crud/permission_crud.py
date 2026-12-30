from sqlalchemy.orm import Session
from api.db import models, schemas
from api.db.crud.role_crud import assign_permission_to_role, create as create_role, get_by_name

def get_all(db: Session, skip: int = 0, limit: int = 100):
    ''' Get all permissions '''
    return db.query(models.Permission).offset(skip).limit(limit).all()

def create(db: Session, permission: schemas.Permission):
    ''' Create a new permission '''
    # If `permission` is a Pydantic model, use `dict()`, otherwise assume it's a plain dictionary
    permission_data = permission.dict() if hasattr(permission, "dict") else permission
    db_permission = models.Permission(**permission_data)
    db.add(db_permission)
    db.commit()
    db.refresh(db_permission)
    return db_permission

def get_permission_by_object_action(db: Session, object: str, action: str):
    ''' Get permission by object and action '''
    return db.query(models.Permission).filter(
        models.Permission.object == object,
        models.Permission.action == action
    ).first()

def populate_roles_and_permissions(db: Session, role_permissions: dict):
    """
    Add roles and permissions declared in Rego without removing database entries.
    A permission that an administrator took from a role is not given back: only new roles and new
    permissions are assigned. ADMIN always gets its own, so that nobody loses the administration.
    """
    known_permissions = {(permission.object, permission.action) for permission in db.query(models.Permission)}
    for role_name, permissions in role_permissions.items():
        role = get_by_name(db, role_name)
        restore = role_name == "ADMIN" or role is None or not role.built_in
        if role is None:
            role = create_role(db, schemas.RoleCreate(name=role_name, built_in=True))
        elif not role.built_in:
            role.built_in = True
            db.commit()

        for perm in permissions:
            action = perm["action"]
            obj = perm["object"]
            description = perm.get("description", "")

            existing = get_permission_by_object_action(db, obj, action)

            if existing:
                permission = existing
            else:
                permission = create(
                    db,
                    schemas.Permission(object=obj, action=action, description=description)
                )

            if restore or (obj, action) not in known_permissions:
                assign_permission_to_role(db, role.id, permission.id)
