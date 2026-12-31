''' This module defines the database models '''
import json
from datetime import datetime
from sqlalchemy import (
    Boolean, Column, DateTime, ForeignKey, Index, Integer, String, Text, delete, func, insert, select, text,
)
from sqlalchemy.orm import relationship
from sqlalchemy import event


from .database import Base


class User(Base):
    ''' This class defines the user model '''
    __tablename__ = "users"

    id = Column(Integer, primary_key=True, index=True)
    full_name = Column(String, index=True)
    email = Column(String, unique=True, index=True)
    username = Column(String, unique=True, index=True)
    password = Column(String)
    is_active = Column(Boolean, default=True)
    apps = relationship("App", back_populates="user")
    created_at = Column(DateTime, default=datetime.now)
    updated_at = Column(DateTime, onupdate=datetime.now)
    deleted_at = Column(String, index=True)
    
    roles = relationship("UserRole", back_populates="user")

    def __iter__(self):
        ''' Fields FastAPI includes when it serializes a user: everything but the password '''
        for column in self.__table__.columns:
            if column.name != "password":
                yield column.name, getattr(self, column.name)


class Role(Base):
    ''' This class defines the role model '''
    __tablename__ = "roles"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String, index=True)
    built_in = Column(Integer, default=0)
    created_at = Column(DateTime, default=datetime.now)
    updated_at = Column(DateTime, onupdate=datetime.now)
    deleted_at = Column(String, index=True)


class UserRole(Base):
    ''' This class defines the user role model '''
    __tablename__ = "user_roles"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"))
    role_id = Column(Integer, ForeignKey("roles.id"))
    created_at = Column(DateTime, default=datetime.now)
    updated_at = Column(DateTime, onupdate=datetime.now)
    deleted_at = Column(String, index=True)
    user = relationship("User", back_populates="roles")


class App(Base):
    ''' This class defines the app model '''
    __tablename__ = "apps"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String, index=True)
    services = Column(String, index=True)
    min_scale = Column(Integer, index=True, default=1)
    current_scale = Column(Integer, index=True, default=1)
    max_scale = Column(Integer, index=True, default=2)
    hosts = Column(String, index=True)
    environment = Column(Text, nullable=True)
    force_stop = Column(Boolean, index=True, default=False)
    created_at = Column(DateTime, default=datetime.now)
    updated_at = Column(DateTime, onupdate=datetime.now)
    deleted_at = Column(String, index=True)
    user_id = Column(Integer, ForeignKey("users.id"))
    is_uploaded = Column(Boolean, index=True, default=False)
    is_template = Column(Boolean, index=True, default=False)

    user = relationship("User", back_populates="apps")
    
    custom_alerts = relationship(
        "CustomAlert", 
        back_populates="app", 
        cascade="all, delete-orphan"
    )
    
    app_policies = relationship(
        "AppPolicy", 
        back_populates="app", 
        cascade="all, delete-orphan"
    )

    alert_history = relationship(
        "AlertHistory", 
        cascade="all, delete-orphan"
    )

    repository_item = relationship(
        "RepositoryItem", 
        back_populates="app", 
        uselist=False, 
        cascade="all, delete-orphan"
    )

    previous_version = relationship("AppVersion", uselist=False, cascade="all, delete-orphan")

    startup_log = relationship(
        "AppLogMessage",
        back_populates="app",
        cascade="all, delete-orphan",
    )


class AppVersion(Base):
    ''' The configuration an app had before its last change, if it worked '''
    __tablename__ = "app_versions"

    app_id = Column(Integer, ForeignKey("apps.id"), primary_key=True)
    configuration = Column(Text, nullable=False)
    created_at = Column(DateTime, default=datetime.now, onupdate=datetime.now)


class LastAppId(Base):
    ''' This class defines the highest id given to an app, in a single row '''
    __tablename__ = "last_app_id"

    id = Column(Integer, primary_key=True)


@event.listens_for(App, "before_insert")
def _assign_unused_app_id(mapper, connection, app):
    ''' SQLite reuses the id of the last deleted app, and the new one would receive its alerts '''
    used = [connection.scalar(select(func.max(model.id))) or 0 for model in (App, LastAppId)]
    if app.id is None:
        app.id = max(used) + 1
    connection.execute(delete(LastAppId))
    connection.execute(insert(LastAppId).values(id=max(app.id, *used)))


def _json_default(value):
    if hasattr(value, "model_dump"):
        return value.model_dump(mode="json")
    if hasattr(value, "dict"):
        return value.dict()
    raise TypeError(f"Object of type {type(value).__name__} is not JSON serializable")


@event.listens_for(App, "before_insert")
@event.listens_for(App, "before_update")
def _serialize_app_json_fields(mapper, connection, app):
    for field in ("services", "hosts"):
        value = getattr(app, field)
        if isinstance(value, list):
            setattr(app, field, json.dumps(value, default=_json_default))


class AppLogMessage(Base):
    '''Stores the latest startup check results for an application.'''
    __tablename__ = "app_log_messages"
    __table_args__ = (
        Index(
            "uq_app_log_messages_rejected_app_id",
            "app_id",
            unique=True,
            sqlite_where=text("status = 'rejected'"),
        ),
        Index(
            "uq_app_log_messages_non_rejected_app_id",
            "app_id",
            unique=True,
            sqlite_where=text("status != 'rejected'"),
        ),
    )

    id = Column(Integer, primary_key=True, index=True)
    app_id = Column(Integer, ForeignKey("apps.id"), nullable=False)
    status = Column(String, nullable=False)
    message = Column(Text, nullable=False)
    checked_at = Column(DateTime, nullable=False, default=datetime.now, onupdate=datetime.now)

    app = relationship("App", back_populates="startup_log")


class Permission(Base):
    ''' This class defines the permission model '''
    __tablename__ = "permissions"

    id = Column(Integer, primary_key=True, index=True)
    object = Column(String, index=True)
    action = Column(String, index=True)
    description = Column(String, index=True)
    created_at = Column(DateTime, default=datetime.now)
    updated_at = Column(DateTime, onupdate=datetime.now)
    deleted_at = Column(String, index=True)

class RolePermission(Base):
    ''' This class defines the role permission model '''
    __tablename__ = "role_permissions"

    id = Column(Integer, primary_key=True, index=True)
    role_id = Column(Integer, ForeignKey("roles.id"))
    permission_id = Column(Integer, ForeignKey("permissions.id"))
    created_at = Column(DateTime, default=datetime.now)
    updated_at = Column(DateTime, onupdate=datetime.now)
    deleted_at = Column(String, index=True)

class RepositoryItem(Base):
    ''' This class defines the repository item model '''
    __tablename__ = "repository_items"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String, index=True)
    description = Column(String, index=True)
    services = Column(String, index=True)
    downloads = Column(Integer, default=0)
    state = Column(String, default="pending")
    is_template = Column(Boolean, default=False)
    app_id = Column(Integer, ForeignKey("apps.id"))
    user_id = Column(Integer, ForeignKey("users.id"))
    created_at = Column(DateTime, default=datetime.now)
    updated_at = Column(DateTime, onupdate=datetime.now)
    deleted_at = Column(String, index=True)

    app = relationship("App", back_populates="repository_item")

class Vote(Base):
    ''' This class defines the vote model '''
    __tablename__ = "votes"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"))
    repository_item_id = Column(Integer, ForeignKey("repository_items.id"))
    vote_type = Column(String, index=True) 
    created_at = Column(DateTime, default=datetime.now)
    updated_at = Column(DateTime, onupdate=datetime.now)
    deleted_at = Column(String, index=True)

class Favourite(Base):
    ''' This class defines the favourite model '''
    __tablename__ = "favourites"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"))
    repository_item_id = Column(Integer, ForeignKey("repository_items.id"))
    created_at = Column(DateTime, default=datetime.now)
    updated_at = Column(DateTime, onupdate=datetime.now)
    deleted_at = Column(String, index=True)

class CustomAlert(Base):
    __tablename__ = 'custom_alerts'

    id = Column(Integer, primary_key=True, index=True)
    app_id = Column(Integer, ForeignKey('apps.id'), nullable=False)
    alert = Column(String, nullable=False)
    expr = Column(Text, nullable=False)
    for_time = Column(String, nullable=False)
    severity = Column(String, nullable=False)
    summary = Column(Text, nullable=False)
    description = Column(Text, nullable=False)
    firing_action = Column(String, nullable=False, default="do_nothing")
    resolved_action = Column(String, nullable=False, default="do_nothing")
    overrides_global_alert = Column(String, nullable=True)
    created_at = Column(DateTime, default=datetime.now)
    updated_at = Column(DateTime, onupdate=datetime.now)
    deleted_at = Column(String, index=True)

    app = relationship("App", back_populates="custom_alerts")
    app_policies = relationship(
        "AppPolicy", back_populates="alert", cascade="all, delete-orphan"
    )

class AppPolicy(Base):
    __tablename__ = 'app_policies'

    id = Column(Integer, primary_key=True, index=True)
    app_id = Column(Integer, ForeignKey('apps.id'), nullable=False)
    alert_id = Column(Integer, ForeignKey('custom_alerts.id'), nullable=False)
    firing_action = Column(String, nullable=False)
    resolved_action = Column(String, nullable=False)

    app = relationship("App", back_populates="app_policies")
    alert = relationship("CustomAlert", back_populates="app_policies")

class Action(Base): 
    __tablename__ = 'firing_actions'

    id = Column(Integer, primary_key=True, index=True)
    name = Column(Text, nullable=False)
    description = Column(Text, nullable=False)

class Scenario(Base):
    __tablename__ = 'scenarios'

    id = Column(Integer, primary_key=True, index=True)
    name = Column(Text, nullable=False)
    description = Column(Text, nullable=False)
    category = Column(Text, nullable=False)
    function_name = Column(Text, nullable=False)

class AlertHistory(Base):
    '''This class defines the alert history model for tracking triggered alerts'''
    __tablename__ = 'alert_history'

    id = Column(Integer, primary_key=True, index=True)
    app_id = Column(Integer, ForeignKey('apps.id'), nullable=False, index=True)
    alert_id = Column(Integer, ForeignKey('custom_alerts.id'), nullable=True)
    alert_name = Column(String, nullable=False, index=True)
    status = Column(String, nullable=False)  # 'firing' or 'resolved'
    severity = Column(String, nullable=True)
    summary = Column(Text, nullable=True)
    description = Column(Text, nullable=True)
    fingerprint = Column(String, nullable=True, index=True)
    labels = Column(Text, nullable=True)  # JSON string of labels
    created_at = Column(DateTime, default=datetime.now, index=True)
    updated_at = Column(DateTime, onupdate=datetime.now)

class Notification(Base):
    '''This class defines the notification model for tracking notifications sent to users'''
    __tablename__ = 'notification'

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey('users.id'), nullable=False, index=True)
    rol_id = Column(Integer, ForeignKey('roles.id'), nullable=True)
    name = Column(String, nullable=False)
    description = Column(Text, nullable=False)
    read_by_user = Column(Boolean, default=False)
    created_at = Column(DateTime, default=datetime.now, index=True)
    updated_at = Column(DateTime, onupdate=datetime.now)
    deleted_at = Column(String, index=True)

class Group(Base):
    '''This class defines the group model for organizing users'''
    __tablename__ = 'groups'

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String, nullable=False)
    description = Column(Text, nullable=True)
    created_by = Column(Integer, ForeignKey('users.id'), nullable=False)

    created_at = Column(DateTime, default=datetime.now, index=True)
    updated_at = Column(DateTime, onupdate=datetime.now)
    deleted_at = Column(String, index=True)

    creator = relationship("User")
    user_groups = relationship("UserGroup", back_populates="group", cascade="all, delete-orphan")
    tasks = relationship("GroupTask", back_populates="group")

class Task(Base):
    '''This class defines the task model for scheduling tasks'''
    __tablename__ = 'tasks'

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String, nullable=False)
    description = Column(Text, nullable=True)
    created_by = Column(Integer, ForeignKey('users.id'), nullable=False)
    
    created_at = Column(DateTime, default=datetime.now, index=True)
    updated_at = Column(DateTime, onupdate=datetime.now)
    deleted_at = Column(String, index=True)

    creator = relationship("User")
    groups = relationship("GroupTask", back_populates="task", cascade="all, delete-orphan")

class GroupTask(Base):
    '''This class defines the group task model for associating tasks with groups'''
    __tablename__ = 'group_tasks'
    
    id = Column(Integer, primary_key=True, index=True)
    deliver_date = Column(DateTime, nullable=True)
    publish_date = Column(DateTime, nullable=True)
    group_id = Column(Integer, ForeignKey('groups.id'), nullable=False, index=True)
    task_id = Column(Integer, ForeignKey('tasks.id'), nullable=False, index=True)
    created_at = Column(DateTime, default=datetime.now, index=True)
    updated_at = Column(DateTime, onupdate=datetime.now)
    deleted_at = Column(String, index=True)

    group = relationship("Group", back_populates="tasks")
    task = relationship("Task", back_populates="groups")

class UserGroup(Base):
    '''This class defines the user group model for associating users with groups'''
    __tablename__ = 'user_groups'

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey('users.id'), nullable=False, index=True)
    group_id = Column(Integer, ForeignKey('groups.id'), nullable=False, index=True)
    role_id = Column(Integer, ForeignKey('roles.id'), nullable=False)
    created_at = Column(DateTime, default=datetime.now, index=True)
    updated_at = Column(DateTime, onupdate=datetime.now)
    deleted_at = Column(String, index=True)

    user = relationship("User")
    group = relationship("Group", back_populates="user_groups")
    role = relationship("Role")


# 🚀 Evento 1: Cuando se CREA un RepositoryItem, cambia is_uploaded a True
@event.listens_for(RepositoryItem, 'after_insert')
def set_is_uploaded_true(mapper, connection, target):
    if target.app_id:
        connection.execute(
            App.__table__.update()
            .where(App.__table__.c.id == target.app_id)
            .values(is_uploaded=True)
        )

# 🚀 Evento 2: Cuando se ELIMINA un RepositoryItem, cambia is_uploaded a False
@event.listens_for(RepositoryItem, 'after_delete')
def set_is_uploaded_false(mapper, connection, target):
    if target.app_id:
        connection.execute(
            App.__table__.update()
            .where(App.__table__.c.id == target.app_id)
            .values(is_uploaded=False)
        )