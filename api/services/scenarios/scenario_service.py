''' This module containes the services for managing scenarios '''
import json
from types import SimpleNamespace

from fastapi import HTTPException
import api.db.crud.scenario_crud as ScenarioCrud
import api.db.crud.app_crud as AppCrud
import api.db.crud.alert_crud as AlertCrud
from sqlalchemy.orm import Session 

from api.services.scenarios.execution_manager import ExecutionManager

_manager = ExecutionManager(alert_poll_interval=5)
 
async def get_scenarios(db):
  ''' Get all scenarios '''
  return ScenarioCrud.get_all(db)

async def manage_scenario(
    db: Session,
    scenario_id: int,
    app_id: int,
    user_id: int,
    duration: int = 30,
    parameters: dict | None = None,
    service_name: str | None = None,
    target_scope: str = "service",
) -> dict:
    """
    Orquesta la ejecución de un escenario sobre una app.
 
    Args:
        db:          sesión de base de datos.
        scenario_id: ID del escenario a ejecutar.
        app_id:      ID de la app sobre la que correr el escenario.
 
    Returns:
        dict con el reporte completo del escenario.
    """
    # Resolver escenario
    scenario = ScenarioCrud.get_by_id(db, scenario_id)
    if not scenario:
        raise HTTPException(status_code=404, detail="Scenario not found")
 
    # Resolver app
    app = AppCrud.get_by_id(db, app_id, user_id)
    if not app:
        raise HTTPException(status_code=404, detail="App not found")
    if target_scope not in {"service", "application"}:
        raise HTTPException(status_code=422, detail="Invalid scenario target_scope.")
    if target_scope == "application" and service_name is not None:
        raise HTTPException(
            status_code=422,
            detail="service_name must be omitted for application scope.",
        )
    if target_scope == "application" and scenario.function_name == "dependency_latency":
        raise HTTPException(
            status_code=422,
            detail="dependency_latency requires service target scope.",
        )
    if app.is_template:
        raise HTTPException(
            status_code=422,
            detail="Scenarios can only run against deployed apps.",
        )

    try:
        services = json.loads(app.services) if isinstance(app.services, str) else app.services
    except (TypeError, json.JSONDecodeError) as exc:
        raise HTTPException(
            status_code=422,
            detail="The app has an invalid service configuration.",
        ) from exc

    available_services = [
        service.get("name")
        for service in (services or [])
        if isinstance(service, dict) and isinstance(service.get("name"), str)
    ]
    if not available_services:
        raise HTTPException(
            status_code=422,
            detail="The app has no configured services to test.",
        )
    overridden_global_alerts = set()
    if hasattr(db, "query"):
        overridden_global_alerts = {
            alert.overrides_global_alert
            for alert in AlertCrud.get_by_app_id(db, app.id)
            if alert.overrides_global_alert and alert.deleted_at is None
        }
    application_host_header = None
    if target_scope == "service":
        if service_name is None:
            service_name = available_services[0]
        elif service_name not in available_services:
            raise HTTPException(
                status_code=422,
                detail="The selected service does not belong to this app.",
            )
    elif scenario.category == "stress":
        hosts = app.hosts
        if isinstance(hosts, str):
            try:
                hosts = json.loads(hosts)
            except json.JSONDecodeError as exc:
                raise HTTPException(
                    status_code=422,
                    detail="The app has an invalid host configuration.",
                ) from exc
        if not isinstance(hosts, list) or not hosts or not isinstance(hosts[0], str):
            raise HTTPException(
                status_code=422,
                detail="Application-level stress requires a configured app host.",
            )
        application_host_header = hosts[0]
 
    # Ejecutar y obtener reporte
    scenario_context = SimpleNamespace(
        id=scenario.id,
        name=scenario.name,
        category=scenario.category,
        function_name=scenario.function_name,
    )
    app_context = SimpleNamespace(id=app.id, name=app.name)
    if hasattr(db, "commit"):
        # Release the read transaction so the Alertmanager webhook can persist
        # alert history while the scenario is running.
        db.commit()

    report = await _manager.execute(
        scenario_context,
        app_context,
        db=db,
        duration=duration,
        parameters=parameters or {},
        service_name=service_name,
        target_scope=target_scope,
        application_host_header=application_host_header,
        available_services=set(available_services),
        overridden_global_alerts=overridden_global_alerts,
    )
 
    # Devolver el dict estructurado al endpoint
    return report.to_dict()