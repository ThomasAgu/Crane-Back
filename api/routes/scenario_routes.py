''' Scenario routes '''
from fastapi import Depends, APIRouter
from sqlalchemy.orm import Session
from api.db.database import get_db
from api.services.permissions.auth_service import verify_jwt
from api.schemas.scenario import ScenarioExecutionRequest
from api.services.scenarios.scenario_service import get_scenarios, manage_scenario

scenarioRouter = APIRouter()

@scenarioRouter.get('/', tags=['Scenario'], description='Get scenarios to try')
async def get_all_scenarios(db: Session = Depends(get_db)):
  return await get_scenarios(db)

@scenarioRouter.post(
    "/app/{app_id}/execute",
    tags=["Scenario"],
    description="Execute a bounded chaos or stress scenario against an owned app",
)
async def execute_scenario(
    app_id: int,
    execution: ScenarioExecutionRequest,
    db_user=Depends(verify_jwt),
    db: Session = Depends(get_db),
):
    return await manage_scenario(
        db,
        execution.scenario_id,
        app_id,
        db_user.id,
        duration=execution.duration_seconds,
        parameters=execution.parameters,
        service_name=execution.service_name,
        target_scope=execution.target_scope,
    )


@scenarioRouter.post(
    "/{scenario_id}/app/{app_id}",
    tags=["Scenario"],
    description="Execute a predefined scenario using its default bounded settings",
)
async def test_scenario(
    scenario_id: int,
    app_id: int,
    db_user=Depends(verify_jwt),
    db: Session = Depends(get_db),
):
    return await manage_scenario(db, scenario_id, app_id, db_user.id)