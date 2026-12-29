''' Auth routes '''
import secrets

import httpx
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

import api.db.crud.user_crud as UserRepository
from api.config.constants import GOOGLE_CLIENT_ID
from api.db import schemas
from api.db.database import get_db
from api.services.permissions.auth_service import create_token_response

http_client = httpx.AsyncClient()
authRouter = APIRouter()


@authRouter.post("/login", tags=["Auth"], description="Login to get an authentication token")
def login(user: schemas.UserLogin, db: Session = Depends(get_db)):
    ''' Login to get an authentication token '''

    db_user = UserRepository.login(db, user=user)
    if db_user is None:
        raise HTTPException(status_code=401, detail="Invalid credentials")

    if not db_user.is_active:
        raise HTTPException(status_code=403, detail="User is disabled")

    return create_token_response(db, db_user)


@authRouter.post("/register", tags=["Auth"], description="Register a new user")
def register(user: schemas.UserCreate, db: Session = Depends(get_db)):
    ''' Register a new user '''

    db_user = UserRepository.get_by_email(db, email=user.email)
    if db_user:
        raise HTTPException(status_code=400, detail="Email already registered")
    db_user = UserRepository.register(db=db, user=user)

    return create_token_response(db, db_user)


@authRouter.post("/google", tags=["Auth"], description="Login using Google Access Token")
async def google_login(payload: schemas.UserLoginGoogle, db: Session = Depends(get_db)):
    ''' Valida el access_token de Google, registra o loguea al usuario, y emite un JWT propio '''
    token_info_url = f"https://oauth2.googleapis.com/tokeninfo?access_token={payload.access_token}"
    try:
        response = await http_client.get(token_info_url)
        if response.status_code != 200:
            raise HTTPException(status_code=401, detail="Invalid Google token")
        google_data = response.json()

    except Exception as exc:
        raise HTTPException(status_code=401, detail="Could not validate Google token") from exc

    token_audience = google_data.get("aud") or google_data.get("azp")
    if not GOOGLE_CLIENT_ID or token_audience != GOOGLE_CLIENT_ID:
        raise HTTPException(status_code=401, detail="Token target audience mismatch")

    email = google_data.get("email")
    if not email:
        raise HTTPException(status_code=400, detail="Google token does not contain email profile info")

    db_user = UserRepository.get_by_email(db, email=email)
    if not db_user:
        random_password = secrets.token_hex(16)

        username = email.split("@")[0]
        new_user_data = schemas.UserCreate(
            email=email,
            password=random_password,
            full_name=username,
        )
        db_user = UserRepository.register(db=db, user=new_user_data)


    if not db_user.is_active:
        raise HTTPException(status_code=403, detail="User is disabled")

    return create_token_response(db, db_user)
