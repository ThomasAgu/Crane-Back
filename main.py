''' Main application file '''
import asyncio
import json
import logging
from logging.config import dictConfig
from dotenv import load_dotenv
from fastapi import FastAPI, APIRouter
from fastapi.responses import JSONResponse
from python_on_whales.exceptions import DockerException
from api.config.logger import LogConfig
from api.clients.docker_client import docker_running
from api.routes.auth_routes import authRouter
from api.routes.apps_routes import appRouter
from api.routes.role_routes import roleRouter
from api.routes.monitoring_routes import monitoringRouter
from api.routes.user_routes import userRouter
from api.routes.rule_routes import ruleRouter
from api.routes.permission_routes import permissionRouter
from api.routes.repository_routes import repositoryRouter
from api.routes.alert_routes import alertRouter
from api.routes.actions_routes import actionRouter
from api.routes.scenario_routes import scenarioRouter
from api.routes.report_routes import reportRouter
from api.routes.docker_hub_routes import dockerHubRouter
from api.routes.notification_routes import notificationRouter
from api.routes.group_routes import groupRouter
from api.routes.task_routes import taskRouter
from api.config.constants import (
    ADMIN_EMAIL,
    ADMIN_PASSWORD,
    API_PREFIX,
    CORS_ORIGINS,
    OPA_ALERT_RULES_CONFIG_NAME,
    OPA_ALERT_RULES_CONFIG_FILE,
)
from api.clients.opa_client import update_or_create_opa_data
from api.services.apps.app_problems import explain
from api.services.permissions.policy_update_service import (
    update_opa_policies_from_db,
    update_or_create_roles_and_permissions_in_db,
)
from api.db.database import create_db_and_tables
from api.db.crud import action_crud, scenario_crud, user_crud
from api.db.schemas import ScenarioCreate
from fastapi.middleware.cors import CORSMiddleware

dictConfig(LogConfig().dict())

load_dotenv()
app = FastAPI()

''' Check if docker is running '''
if not docker_running():
    exit(0)


def populate_firing_actions(db):
    ''' Populate firing_actions table from configuration file '''
    import os
    
    config_file = os.path.join(os.path.dirname(__file__), 'api', 'files', 'firing_actions.json')
    try:
        with open(config_file, 'r', encoding='utf-8') as f:
            actions_config = json.load(f)
        
        action_crud.sync(db, actions_config)
    except FileNotFoundError:
        print(f"Warning: Configuration file not found at {config_file}")

def populate_scenarios(db):
    ''' Populate scenarios table from configuration file'''
    from api.db import models
    import os
    config_file = os.path.join(os.path.dirname(__file__), 'api', 'files', 'scenarios.json')

    try:
        with open(config_file, 'r', encoding='utf-8') as f:
            scenarios_config = json.load(f)
        
        for scenario_config in scenarios_config:
            existing_scenario = db.query(models.Scenario).filter(
                models.Scenario.name == scenario_config['name']
            ).first()
            
            if not existing_scenario:
                scenario_data = ScenarioCreate(
                    name=scenario_config['name'],
                    description=scenario_config['description'],
                    category=scenario_config['category'],
                    function_name=scenario_config['function_name']
                )
                scenario_crud.create(db, scenario_data)
    except FileNotFoundError:
        print(f"Warning: Configuration file not found at {config_file}")


@app.on_event("startup")
async def startup_event():
    ''' Start basic services on startup '''
    from api.db.database import SessionLocal
    from api.services.alerts.alertmanager_access import ensure_key, reload_alertmanager
    from api.services.alerts.prometheus_sync_service import sync_alerts_to_prometheus
    from api.services.alerts.prometheus_sync_service import trigger_prometheus_reload
    
    create_db_and_tables()
    ensure_key()
    await asyncio.to_thread(reload_alertmanager)
    # se va a ir esto me parece porque ya lo tenemos en base de datos
    data = json.load(open(OPA_ALERT_RULES_CONFIG_FILE, encoding='utf-8'))
    update_or_create_opa_data(data, OPA_ALERT_RULES_CONFIG_NAME)
    update_or_create_roles_and_permissions_in_db()
    # Populate firing_actions and scenarios in the database
    db = SessionLocal()
    try:
        update_opa_policies_from_db(db)
        if ADMIN_EMAIL and ADMIN_PASSWORD:
            user_crud.ensure_admin(db, ADMIN_EMAIL, ADMIN_PASSWORD)
        populate_firing_actions(db)
        populate_scenarios(db)
        # Sync custom alerts from database to Prometheus on startup
        await sync_alerts_to_prometheus(db)
        trigger_prometheus_reload()
    finally:
        db.close()

@app.exception_handler(DockerException)
async def docker_failed(_request, error):
    ''' Explain the failures of Docker that nobody handled '''
    logging.getLogger("api-log").error("Docker failed: %s", error)
    return JSONResponse(status_code=500, content={"detail": explain(error)})


router = APIRouter()


@router.get("/v1/health", tags=["Health"], description="Check that the API is running")
def health():
    return {"status": "ok"}


router.include_router(authRouter, prefix="/v1/auth")
router.include_router(ruleRouter, prefix="/v1/rules")
router.include_router(monitoringRouter, prefix="/v1/monitoring")
router.include_router(appRouter, prefix="/v1/apps")
router.include_router(roleRouter, prefix="/v1/roles")
router.include_router(userRouter, prefix="/v1/users")
router.include_router(permissionRouter, prefix="/v1/permissions")
router.include_router(repositoryRouter, prefix="/v1/repository")
router.include_router(actionRouter, prefix="/v1/action")
router.include_router(alertRouter, prefix="/v1/alert")
router.include_router(scenarioRouter, prefix="/v1/scenario")
router.include_router(dockerHubRouter, prefix="/v1/docker-hub")
router.include_router(reportRouter, prefix="/v1/reports")
router.include_router(notificationRouter, prefix="/v1/notifications")
router.include_router(groupRouter, prefix="/v1/groups")
router.include_router(taskRouter, prefix="/v1/tasks")

app.include_router(router, prefix=API_PREFIX)

app.add_middleware(
    CORSMiddleware,
    allow_origins=CORS_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*", "Authorization"], 
)
