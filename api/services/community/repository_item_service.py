''' Service layer for managing repository items. '''
import json

import api.db.crud.alert_crud as alertCrud
import api.db.crud.app_crud as appCrud
import api.db.crud.repository_item as repositoryItemCrud
import api.db.crud.vote_crud as voteCrud
import api.db.crud.favourite_crud as favouriteCrud
import api.db.schemas as schemas
import api.db.crud.notification_crud as notificationCrud
import api.db.crud.app_log_message_crud as appLogMessageCrud
import api.db.models as models
from fastapi import HTTPException

from api.services.apps.app_deployment import copy as copy_app_service
from api.services.permissions.auth_service import is_moderator

HIDDEN_VALUE = "••••••"
PUBLIC_APP_FIELDS = (
    "id", "name", "user_id", "min_scale", "current_scale", "max_scale", "force_stop",
    "is_template", "is_uploaded", "created_at", "updated_at",
)
PUBLIC_SERVICE_FIELDS = (
    "name", "image", "command", "ports", "volumes", "networks", "restart_policy",
)


async def get_repository_items(db, user_id: int):
    ''' Get all repository items '''
    repository_items = repositoryItemCrud.get_all(db, user_id)
    return repository_items

async def get_repository_item_by_id(db, repository_item_id: int, user_id: int):
    ''' Get repository item by ID '''
    repository_item = repositoryItemCrud.get_by_id_with_stats(db, repository_item_id, user_id)
    return repository_item

def _hide_values(environment):
    ''' Keep the variable names, whose values can be secrets '''
    return {name: HIDDEN_VALUE for name in environment or {}}

def _notify_missing_values(db, app):
    ''' Tell who downloaded an app which variables were copied without a value '''
    environments = [json.loads(app.environment), *(
        service.get("environment") or {} for service in json.loads(app.services)
    )]
    missing = sorted({name for values in environments for name, value in values.items() if not value})
    if missing:
        notificationCrud.create(db, notification=schemas.NotificationCreate(
            user_id=app.user_id,
            name=f"Completa las variables de '{app.name}'",
            description=(
                "Las variables de entorno se descargan sin su valor. Antes de iniciar la aplicación, "
                f"complétalas en el laboratorio: {', '.join(missing)}."
            ),
        ))

async def get_published_app(db, repository_item_id: int, db_user):
    ''' Get the configuration of a published app without its secrets '''
    item = repositoryItemCrud.get_by_id(db, repository_item_id)
    app = appCrud.get_by_id(db, item.app_id) if item else None
    can_see = app and (
        item.state == "approved" or item.user_id == db_user.id or await is_moderator(db, db_user)
    )
    if not can_see:
        raise HTTPException(status_code=404, detail="Repository item not found")

    return {
        **{field: getattr(app, field) for field in PUBLIC_APP_FIELDS},
        "environment": _hide_values(json.loads(app.environment or "{}")),
        "services": [
            {
                **{field: service.get(field) for field in PUBLIC_SERVICE_FIELDS},
                "environment": _hide_values(service.get("environment")),
            }
            for service in json.loads(app.services or "[]")
        ],
        "alerts": alertCrud.get_by_app_id(db, app.id),
    }

async def get_repository_item_by_app_approved(db, app_id: int, user_id: int):
    ''' Get repository item by app ID and approved state '''
    return repositoryItemCrud.get_by_app_id_and_approved_or_pending(db, app_id, user_id)

async def vote_up_repository_item(db, user_id: int, repository_item_id: int):
    ''' Vote up a repository item '''
    voteCrud.add_vote(db, user_id=user_id, repository_item_id=repository_item_id, vote_type='up')
    
    # Conseguimos el item
    repository_item = repositoryItemCrud.get_by_id(db, repository_item_id)
    
    # Creamos el objeto de validación de Pydantic
    notification_data = schemas.NotificationCreate(
        user_id=repository_item.user_id,
        name=f"Voto positivo en tu item '{repository_item.name}'",
        description=f"Tu repositorio '{repository_item.name}' recibio un voto positivo!"
    )
    # Se lo pasamos al CRUD
    notificationCrud.create(db, notification=notification_data)
    
    return repositoryItemCrud.get_by_id_with_stats(db, repository_item_id, user_id)


async def vote_down_repository_item(db, user_id: int, repository_item_id: int):
    ''' Vote down a repository item '''
    voteCrud.add_vote(db, user_id=user_id, repository_item_id=repository_item_id, vote_type='down')
    '''Add a notification for the owner of the repository item when it receives a new downvote'''
    repository_item = repositoryItemCrud.get_by_id(db, repository_item_id)
    notification_data = schemas.NotificationCreate(
        user_id=repository_item.user_id,
        name=f"Voto negativo en tu item '{repository_item.name}'",
        description=f"Tu repositorio '{repository_item.name}' recibio un voto negativo!"
    )
    notificationCrud.create(db, notification=notification_data)
    return repositoryItemCrud.get_by_id_with_stats(db, repository_item_id, user_id)
    
async def favourite_repository_item(db, user_id: int, repository_item_id: int):
    ''' Favourite a repository item '''
    favouriteCrud.add_favourite(db, user_id, repository_item_id)
    '''Add a notification for the owner of the repository item when it receives a new favourite'''
    repository_item = repositoryItemCrud.get_by_id(db, repository_item_id)
    notification_data = schemas.NotificationCreate(
        user_id=repository_item.user_id,
        name=f"Tu item '{repository_item.name}' recibio un nuevo favorito!",
        description=f"Tu repositorio '{repository_item.name}' recibio un nuevo favorito!"
    )
    notificationCrud.create(db, notification=notification_data)
    return repositoryItemCrud.get_by_id_with_stats(db, repository_item_id, user_id)

async def download_repository_item(db, user_id: int, repository_item_id: int):
    ''' Create a copy of an app from logged user and increment download count for a repository item '''
    #Get repository item to access app_id
    repository_item = repositoryItemCrud.get_by_id(db, repository_item_id)
    if not repository_item:
        raise HTTPException(status_code=404, detail="Repository item not found")
    if repository_item.state != "approved":
        raise HTTPException(status_code=409, detail="Solo se pueden descargar publicaciones aprobadas.")
    # Copy app associated to repository item
    app = await copy_app_service(db, repository_item.app_id, user_id)
    _notify_missing_values(db, app)
    # Increment download count
    repositoryItemCrud.download(db, repository_item_id)
    # Return new stats
    return repositoryItemCrud.get_by_id_with_stats(db, repository_item_id, user_id)

async def create_repository_item(db, name: str, description: str, services: str, app_id: int, user_id: int):
    ''' Create a new repository item '''
    existing_item = repositoryItemCrud.get_by_app_id(db, app_id)
    if existing_item:
        if existing_item.state == "pending":
            raise HTTPException(
                status_code=409,
                detail="Ya existe una solicitud pendiente de aprobación para este proyecto."
            )
        raise HTTPException(
            status_code=409,
            detail="Este proyecto ya está registrado en el repositorio; debes solicitar una actualización."
        )
    repository_item = repositoryItemCrud.create(db, name, description, services, app_id, user_id)

    notification_data = schemas.NotificationCreate(
        user_id=repository_item.user_id,
        name=f"Your repository item '{repository_item.name}' is pending approval!",
        description=f"Your repository item '{repository_item.name}' is pending approval!"
    )
    notificationCrud.create(db, notification=notification_data)
    db.refresh(repository_item)
    return repository_item

async def update_repository_item(db, name: str, description: str, services: str, app_id: int, user_id: int):
    ''' Update an existing repository item based on its app_id '''
    
    # 1. Buscar el repository item existente usando el app_id
    repository_item = repositoryItemCrud.get_by_app_id(db, app_id)
    
    if not repository_item:
        # Puedes manejar esto con una excepción de FastAPI o retornar None
        raise HTTPException(status_code=404, detail="Repository item not found for this app")

    if repository_item.state == "pending":
        raise HTTPException(
            status_code=409,
            detail="Ya existe una actualización pendiente de aprobación para este proyecto."
        )

    ## Remove from app log messages any previous messages for this app_id, since a new repository item has been created
    appLogMessageCrud.delete_by_app_id_and_status(db, app_id, "rejected", commit=False)
        
    # 2. Preparar los datos actualizados. 
    updated_data = {
        "name": name,
        "description": description,
        "services": services,
        "state": "pending",  
        "user_id": user_id
    }
    
    # 3. Llamar al CRUD para actualizar el registro
    repository_item = repositoryItemCrud.update(db, db_obj=repository_item, obj_in=updated_data)
    
    # 4. Enviar notificación de que volvió a quedar pendiente de aprobación
    notification_data = schemas.NotificationCreate(
        user_id=repository_item.user_id,
        name=f"Your repository item '{repository_item.name}' has been updated and is pending approval!",
        description=f"The repository item '{repository_item.name}' was modified and needs to be re-approved."
    )
    notificationCrud.create(db, notification=notification_data)
    db.refresh(repository_item)
    return repository_item

async def approve_repository_item(db, repository_item_id: int):
    ''' Approve a repository item '''
    repository_item = repositoryItemCrud.approve(
        db,
        repository_item_id,
        commit=False
    )
    if not repository_item:
        raise HTTPException(status_code=404, detail="Repository item not found")

    appLogMessageCrud.delete_by_app_id(
        db,
        repository_item.app_id,
        commit=False
    )
    db.commit()
    db.refresh(repository_item)

    '''Add a notification for the owner of the repository item when the repository item is approved'''
    notification_data = schemas.NotificationCreate(
        user_id=repository_item.user_id,
        name=f"Your repository item '{repository_item.name}' has been approved!",
        description=f"Your repository item '{repository_item.name}' has been approved!"
    )
    notificationCrud.create(db, notification=notification_data)
    db.refresh(repository_item)
    return repository_item

async def reject_repository_item(db, repository_item_id: int, message: str):
    ''' Reject a repository item and record the rejection message. '''
    repository_item = repositoryItemCrud.reject(
        db,
        repository_item_id,
        commit=False
    )
    if not repository_item:
        raise HTTPException(status_code=404, detail="Repository item not found")

    appLogMessageCrud.upsert(
        db,
        repository_item.app_id,
        "rejected",
        message,
        commit=False
    )
    db.commit()
    db.refresh(repository_item)

    '''Add a notification for the owner of the repository item when the repository item is rejected'''
    notification_data = schemas.NotificationCreate(
        user_id=repository_item.user_id,
        name=f"Your repository item '{repository_item.name}' has been rejected!",
        description=message
    )
    notificationCrud.create(db, notification=notification_data)
    db.refresh(repository_item)
    return repository_item

async def delete_repository_item(db, repository_item_id: int, user_id: int):
    ''' Delete a repository item when requested by its owner or a moderator. '''
    repository_item = repositoryItemCrud.get_by_id(db, repository_item_id)
    if not repository_item:
        raise HTTPException(status_code=404, detail="Repository item not found")

    roles = (
        db.query(models.Role)
        .join(models.UserRole, models.UserRole.role_id == models.Role.id)
        .filter(models.UserRole.user_id == user_id)
        .all()
    )
    can_moderate = any(
        role.name and role.name.upper() in {"ADMIN", "OPERATOR"}
        for role in roles
    )
    if repository_item.user_id != user_id and not can_moderate:
        raise HTTPException(status_code=403, detail="Forbidden")

    repository_item = repositoryItemCrud.delete(db, repository_item_id)
    return repository_item