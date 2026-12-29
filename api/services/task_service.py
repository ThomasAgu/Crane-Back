''' Service layer for Task operations '''
from fastapi import HTTPException
import api.db.crud.task_crud as taskCrud
import api.db.crud.task_group_crud as taskGroupCrud
from api.services.group_service import verify_group_creator

async def get_tasks_created_by_user(db, user_id: int):
    ''' Get tasks created by user id'''
    return taskCrud.get_tasks_by_user_id(db, user_id)

async def get_task_by_id(db, task_id: int):
    ''' Get a task by ID '''
    task = taskCrud.get_by_id(db, task_id)
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")
    return task

async def create_task(db, task, user_id: int):
    ''' Create a new task '''
    return taskCrud.create(db, task, user_id)

async def delete_task(db, task_id: int, user_id: int):
    ''' Delete a task and its group assignments if the user created it '''
    task = await get_task_by_id(db, task_id)
    if task.created_by != user_id:
        raise HTTPException(status_code=403, detail="Only the creator can delete the task")
    return taskCrud.delete(db, task_id)

async def assign_task_to_group(db, task_group_data, user_id: int):
    ''' Assign a task to a group created by the user '''
    await verify_group_creator(db, task_group_data.group_id, user_id)
    return taskGroupCrud.create(db, task_group_data)

async def remove_task_from_group(db, task_group_id: int, user_id: int):
    ''' Remove a task from a group created by the user '''
    assignment = taskGroupCrud.get_by_id(db, task_group_id)
    if not assignment:
        raise HTTPException(status_code=404, detail="Task assignment not found")
    await verify_group_creator(db, assignment.group_id, user_id)
    return taskGroupCrud.delete(db, task_group_id)