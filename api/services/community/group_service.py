''' Service layer for Group operations '''
from fastapi import HTTPException
import api.db.crud.group_crud as groupCrud
from api.db.crud.role_crud import is_admin

async def get_groups_by_user_id(db, user_id: int):
    ''' Get groups associated with a user ID '''
    return groupCrud.get_groups_by_user_id(db, user_id)

async def get_visible_groups(db, user_id: int):
    ''' Get every group for administrators, or the ones associated with the user '''
    return groupCrud.get_all(db) if is_admin(db, user_id) else await get_groups_by_user_id(db, user_id)

def is_visible_to(group, user_id: int):
    ''' Groups are visible to their creator and members '''
    return group.created_by == user_id or any(
        member.user_id == user_id for member in group.user_groups
    )

async def get_group_by_id(db, group_id: int, user_id: int):
    ''' Get a group by ID if the user created it, belongs to it or is an administrator '''
    group = groupCrud.get_by_id(db, group_id)
    if not group or not (is_visible_to(group, user_id) or is_admin(db, user_id)):
        raise HTTPException(status_code=404, detail="Group not found")
    return group

async def verify_group_manager(db, group_id: int, user_id: int):
    ''' Only the creator of a group and administrators can change it '''
    group = await get_group_by_id(db, group_id, user_id)
    if group.created_by != user_id and not is_admin(db, user_id):
        raise HTTPException(status_code=403, detail="Only the creator can modify the group")

async def create_group(db, group, created_by: int):
    ''' Create a new group '''
    return groupCrud.create(db, group, created_by)

async def delete_group(db, group_id: int):
    ''' Delete a group by ID '''
    return groupCrud.delete(db, group_id)

async def remove_user_from_group(db, group_id: int, user_id: int):
    ''' Remove a user from a group '''
    return groupCrud.remove_user_from_group(db, group_id, user_id)

async def add_user_to_group(db, user_id: int, group_id: int, role_id: int):
    ''' Add a user to a group with a specific role '''
    return groupCrud.add_user_to_group(db, user_id, group_id, role_id)
