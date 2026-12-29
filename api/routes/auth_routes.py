''' Auth routes '''
from datetime import datetime, timedelta, timezone
import jwt
import httpx
from fastapi import Depends, APIRouter, HTTPException, Header, Request
from sqlalchemy.orm import Session
from api.db import schemas
from api.db.database import SessionLocal, get_db
from api.config.constants import JWT_SECRET, JWT_ALGORITHM, JWT_EXPIRATION_TIME_MINUTES, OPA_RBAC_CONFIG_NAME, OPA_RBAC_RULE_NAME, GOOGLE_CLIENT_ID
import api.db.crud.app_crud as AppRepository
import api.db.crud.user_crud as UserRepository
from api.db.crud.role_crud import get_roles_by_user
from api.clients.opa_client import check_policy

http_client = httpx.AsyncClient()
authRouter = APIRouter()


def create_token_response(db: Session, db_user):
    ''' Create the authentication response with an expiring JWT '''
    expires_at = datetime.now(timezone.utc) + timedelta(minutes=JWT_EXPIRATION_TIME_MINUTES)
    payload = {
        "user_id": db_user.id,
        "email": db_user.email,
        "roles": [role.name for role in get_roles_by_user(db, db_user)],
        "exp": expires_at,
    }
    return {
        "access_token": jwt.encode(payload, JWT_SECRET, algorithm=JWT_ALGORITHM),
        "token_type": "bearer",
        "expires_in": JWT_EXPIRATION_TIME_MINUTES,
        "expiration_time": expires_at.isoformat(),
    }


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


def decode_token(token: str, jwt_secret: str, jwt_algorithm: str):
    ''' Decode JWT token '''
    try:
        token = token.split(" ")[1]
        payload = jwt.decode(
            token, jwt_secret, algorithms=[jwt_algorithm], options={"require": ["exp"]})
        return payload
    except (IndexError, jwt.exceptions.InvalidTokenError) as exc:
        raise HTTPException(status_code=401, detail="Invalid token") from exc
    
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
        import secrets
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

async def verify_jwt(request: Request, Authorization: str = Header(...), db: Session = Depends(get_db)):
    ''' Verify JWT token '''
    payload = decode_token(Authorization, JWT_SECRET, JWT_ALGORITHM)
    user_id = payload.get("user_id")
    db_user = UserRepository.get_by_id(db, user_id)
    roles = get_active_user_roles(db, db_user)
    is_allowed = await verify_permissions(roles, request.url.path, request.method)
    if not is_allowed:
        raise HTTPException(status_code=403, detail="Forbidden")
    return db_user


def get_active_user_roles(db: Session, db_user):
    ''' Get the current role names of a user, rejecting missing and disabled users '''
    if db_user is None:
        raise HTTPException(status_code=401, detail="Invalid user")
    if not db_user.is_active:
        raise HTTPException(status_code=403, detail="User is disabled")
    return [role.name for role in get_roles_by_user(db, db_user)]


def get_owned_app(app_id: int, db_user=Depends(verify_jwt), db: Session = Depends(get_db)):
    ''' Get an app only if it belongs to the authenticated user '''
    app = AppRepository.get_by_id(db, app_id, db_user.id)
    if not app:
        raise HTTPException(status_code=404, detail="App not found")
    return app


async def verify_moderator(db_user=Depends(verify_jwt), db: Session = Depends(get_db)):
    ''' Verify that the user has the permission that shows the moderation tools '''
    roles = get_active_user_roles(db, db_user)
    if not await verify_permissions(roles, "/api/v1/repositorymoderator", "GET"):
        raise HTTPException(status_code=403, detail="Forbidden")
    return db_user


async def verify_jwt_for_stream(
    request: Request,
    Authorization: str = Header(...),
):
    """Authenticate an SSE request without holding a DB session for its lifetime."""
    payload = decode_token(Authorization, JWT_SECRET, JWT_ALGORITHM)
    user_id = payload.get("user_id")
    with SessionLocal() as db:
        roles = get_active_user_roles(db, UserRepository.get_by_id(db, user_id))

    is_allowed = await verify_permissions(roles, request.url.path, request.method)
    if not is_allowed:
        raise HTTPException(status_code=403, detail="Forbidden")
    return user_id


async def verify_permissions(roles: list, route: str, method: str):
    ''' Verify user permissions '''
    route = route.split("/api")[1]
    route = route.split("/")[2]
    input_data = {
        "input": {
            "roles": roles,
            "action": method,
            "object": route.upper()
        }
    }
    #OPA_RBAC_CONFIG_NAME Cambia si lo actualizamos
    print("Verificando permisos con política:", OPA_RBAC_CONFIG_NAME)
    return check_policy(OPA_RBAC_CONFIG_NAME, OPA_RBAC_RULE_NAME, input_data).get("result")
