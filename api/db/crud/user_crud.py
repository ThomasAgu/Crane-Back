''' This module contains the CRUD operations for the User model. '''
from passlib.hash import pbkdf2_sha256
from sqlalchemy.orm import Session
from api.db import models, schemas
from api.db.crud import role_crud


def get_all(db: Session, skip: int = 0, limit: int = 100):
    ''' Get all users '''
    return db.query(models.User).offset(skip).limit(limit).all()


def get_by_id(db: Session, user_id: int):
    ''' Get user by ID '''
    return db.query(models.User).filter(models.User.id == user_id).first()


def get_by_email(db: Session, email: str):
    ''' Get user by email '''
    return db.query(models.User).filter(models.User.email == email.strip()).first()


def register(db: Session, user: schemas.UserCreate):
    ''' Register a new user '''
    hashed_password = pbkdf2_sha256.hash(user.password)
    
    db_user = models.User(
        email=user.email,
        password=hashed_password,
        full_name=user.full_name,
    )

    # 4 = "User"
    db_user_role = models.UserRole(
        user=db_user,
        role_id=4
    )

    db.add(db_user)
    db.add(db_user_role)
    
    db.commit()
    db.refresh(db_user)
    return db_user

def ensure_admin(db: Session, email: str, password: str):
    ''' Create the initial administrator if the email is not registered '''
    if get_by_email(db, email):
        return
    user = register(db, schemas.UserCreate(
        email=email.strip(), password=password, full_name="Administrador"))
    role_crud.create_for_user(db, user.id, role_crud.get_by_name(db, "ADMIN").id)

def disable_user(db: Session, user_id: int):
    ''' Disable a user by ID '''
    user = get_by_id(db, user_id)
    if user:
        user.is_active = False
        db.commit()
        db.refresh(user)
    return user

def enable_user(db: Session, user_id: int):
    ''' Enable a user by ID '''
    user = get_by_id(db, user_id)
    if user:
        user.is_active = True
        db.commit()
        db.refresh(user)
    return user

def login(db: Session, user: schemas.UserLogin):
    ''' Login to get an authentication token '''
    db_user = get_by_email(db, user.email)
    if db_user:
        if pbkdf2_sha256.verify(user.password, db_user.password):
            return db_user
    return None
