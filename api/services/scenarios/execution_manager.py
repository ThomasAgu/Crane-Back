
"""
execution_manager.py
--------------------
Orquestador central del sistema de testing de escenarios.

Es el único punto de entrada desde `scenario_service`. Se encarga de:
  1. Resolver el contenedor y la URL del servicio inspeccionando Docker en tiempo real.
  2. Determinar qué motor usar (chaos o stress) según la categoría del escenario.
  3. Iniciar el AlertCollector en background durante la ejecución.
  4. Invocar el motor correcto con los parámetros del escenario.
  5. Detener el AlertCollector y recolectar las alertas.
  6. Generar el reporte final con ReportGenerator.
  7. Devolver el reporte al servicio que lo llamó.

Dependencias internas:
    chaos_engine.py, stress_engine.py, alert_collector.py,
    report_generator.py, docker_resolver.py
"""

import asyncio
import json
import logging
import os
import re
import time
from datetime import datetime
from typing import Optional

from fastapi import HTTPException

from api.db.crud import alert_history_crud as AlertHistoryCrud
from .alert_collector import AlertCollector, AlertEvent, get_alertmanager_api_url
from .chaos_engine import ChaosEngine, ChaosResult
from .docker_resolver import DockerResolver, ResolvedContainer
from .report_generator import ReportGenerator, ScenarioReport

logger = logging.getLogger(__name__)

_SCENARIOS = {
    "chaos": {
        "induce_latency", "packet_loss", "bandwidth_limit", "cpu_stress",
        "memory_stress", "disk_io_limit", "kill_container", "restart_loop",
        "pause_container", "dependency_latency",
    },
    "stress": {
        "linear_load", "spike", "soak", "cpu_bound", "io_bound",
        "large_payload", "spike_plateau", "mixed",
    },
}

_PARAMETER_BOUNDS = {
    "latency_ms": (1, 2000),
    "loss_pct": (0, 50),
    "rate_kbps": (64, 100000),
    "workers": (1, 4),
    "restarts": (1, 5),
    "max_users": (1, 50),
    "peak_users": (1, 50),
    "plateau_users": (1, 50),
    "users": (1, 50),
    "payload_kb": (1, 256),
    "min_users": (1, 50),
    "steps": (1, 5),
}
_INTEGER_PARAMETERS = {
    "latency_ms", "rate_kbps", "workers", "restarts", "max_users",
    "peak_users", "plateau_users", "users", "payload_kb", "min_users",
    "steps",
}
_APPLICATION_PROXY_SERVICE = "traefik-proxy"
_ALERT_EXPECTATIONS = {
    "kill_container": {"container_restarted", "container_down", "service_down"},
    "restart_loop": {"container_restarted", "container_down", "service_down"},
}
_GLOBAL_ALERT_NAMES = {"service_down"}


# ---------------------------------------------------------------------------
# Clase auxiliar: contexto de la app bajo test
# ---------------------------------------------------------------------------

class AppContext:
    """
    Encapsula la información necesaria para ejecutar un escenario sobre una app.
    Usa DockerResolver para descubrir el contenedor y la URL del servicio
    dinámicamente — no depende de campos extras en el modelo App.

    Solo requiere que App tenga: id, name.
    """

    def __init__(
        self,
        app,
        resolved: ResolvedContainer,
        project_name: str,
        resolved_containers: Optional[list[ResolvedContainer]] = None,
        target_scope: str = "service",
    ):
        self.app_id: int = app.id
        self.app_name: str = app.name
        self.container_id: str = resolved.container_id
        self.container_name: str = resolved.container_name
        self.service_url: Optional[str] = resolved.service_url
        self.project_name: str = project_name
        self.target_scope = target_scope
        self.resolved_containers = resolved_containers or [resolved]
        self._resolved = resolved

    @classmethod
    async def from_app(
        cls,
        app,
        service_name: Optional[str],
        target_scope: str = "service",
        available_services: Optional[set[str]] = None,
        resolve_proxy_for_stress: bool = False,
    ) -> "AppContext":
        """
        Factory que resuelve el contenedor en Docker y construye el contexto.
        Usa get_docker_client(project_name) igual que el resto del proyecto.
        Lanza HTTPException si el contenedor no está disponible.

        El nombre del proyecto coincide con el despliegue creado por Crane.
        """
        project_name = f"{app.name}-{app.id}"

        resolver = DockerResolver()
        if target_scope == "application":
            if resolve_proxy_for_stress:
                resolved = await resolver.resolve(
                    app_name=_APPLICATION_PROXY_SERVICE,
                    project_name=project_name,
                )
                resolved_containers = []
            else:
                resolved_containers = await resolver.resolve_all(
                    project_name=project_name,
                    service_names=available_services or set(),
                )
                resolved = resolved_containers[0]
        else:
            if service_name is None:
                raise HTTPException(
                    status_code=422,
                    detail="A service name is required for service target scope.",
                )
            resolved = await resolver.resolve(
                app_name=service_name,
                project_name=project_name,
            )
            resolved_containers = [resolved]

        return cls(
            app,
            resolved,
            project_name,
            resolved_containers=resolved_containers,
            target_scope=target_scope,
        )

    def validate(self, require_service_url: bool = False):
        """Validate resolved container identity and optional HTTP route."""
        if (
            not self.container_id
            or not self.container_name
            or (require_service_url and not self.service_url)
        ):
            from fastapi import HTTPException
            raise HTTPException(
                status_code=422,
                detail=f"No se pudo resolver el contenedor para la app '{self.app_name}'."
            )


# ---------------------------------------------------------------------------
# Clase auxiliar: parámetros del escenario
# ---------------------------------------------------------------------------

class ScenarioParams:
    """
    Convierte el modelo ORM de Scenario en parámetros tipados.

    Adaptar según los campos reales del modelo Scenario.
    """

    def __init__(
        self,
        scenario,
        duration: int = 30,
        parameters: Optional[dict] = None,
        available_services: Optional[set[str]] = None,
        service_name: Optional[str] = None,
        target_scope: str = "service",
    ):
        self.scenario_id: int = scenario.id
        self.name: str = scenario.name
        self.category: str = scenario.category
        self.function_name: str = scenario.function_name
        self.duration = duration
        self.extra = parameters or {}
        self.available_services = available_services or set()
        self.service_name = service_name
        self.target_scope = target_scope

    def validate(self):
        if self.category not in _SCENARIOS:
            raise HTTPException(
                status_code=422,
                detail=f"Categoría de escenario inválida: '{self.category}'. "
                       f"Debe ser 'chaos' o 'stress'."
            )
        if self.function_name not in _SCENARIOS[self.category]:
            raise HTTPException(
                status_code=422,
                detail="El escenario no corresponde a una función habilitada.",
            )
        if self.target_scope not in {"service", "application"}:
            raise HTTPException(status_code=422, detail="Invalid scenario target_scope.")
        if self.target_scope == "application" and self.service_name is not None:
            raise HTTPException(
                status_code=422,
                detail="service_name must be omitted for application scope.",
            )
        if self.target_scope == "application" and self.function_name == "dependency_latency":
            raise HTTPException(
                status_code=422,
                detail="dependency_latency requires service target scope.",
            )
        if not 5 <= self.duration <= 300:
            raise HTTPException(
                status_code=422,
                detail="Scenario duration must be between 5 and 300 seconds.",
            )
        self.extra = self._validated_parameters()

    def _validated_parameters(self) -> dict:
        allowed = {
            "induce_latency": {"latency_ms"},
            "packet_loss": {"loss_pct"},
            "bandwidth_limit": {"rate_kbps"},
            "cpu_stress": {"workers"},
            "memory_stress": {"vm_bytes"},
            "restart_loop": {"restarts"},
            "dependency_latency": {"dependency_name", "latency_ms"},
            "linear_load": {"max_users", "spawn_rate"},
            "spike": {"peak_users", "spawn_rate"},
            "soak": {"users"},
            "cpu_bound": {"users", "endpoint"},
            "io_bound": {"users", "endpoint"},
            "large_payload": {"users", "payload_kb"},
            "spike_plateau": {"peak_users", "plateau_users"},
            "mixed": {"min_users", "max_users", "steps"},
        }.get(self.function_name, set())

        unknown = set(self.extra) - allowed
        if unknown:
            raise HTTPException(
                status_code=422,
                detail=f"Unsupported scenario parameter(s): {', '.join(sorted(unknown))}.",
            )

        validated = {}
        for name, value in self.extra.items():
            if name in _PARAMETER_BOUNDS:
                minimum, maximum = _PARAMETER_BOUNDS[name]
                expected_types = (int,) if name in _INTEGER_PARAMETERS else (int, float)
                if isinstance(value, bool) or not isinstance(value, expected_types):
                    raise HTTPException(
                        status_code=422,
                        detail=f"Scenario parameter '{name}' has an invalid type.",
                    )
                if not minimum <= value <= maximum:
                    raise HTTPException(
                        status_code=422,
                        detail=f"Scenario parameter '{name}' must be between {minimum} and {maximum}.",
                    )
                validated[name] = value
            elif name == "spawn_rate":
                if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0.1 <= value <= 10:
                    raise HTTPException(
                        status_code=422,
                        detail="Scenario parameter 'spawn_rate' must be between 0.1 and 10.",
                    )
                validated[name] = value
            elif name == "vm_bytes":
                match = re.fullmatch(r"([1-9][0-9]{0,2})M", value) if isinstance(value, str) else None
                if not match or int(match.group(1)) > 512:
                    raise HTTPException(
                        status_code=422,
                        detail="Scenario parameter 'vm_bytes' must be an amount from 1M to 512M.",
                    )
                validated[name] = value
            elif name == "endpoint":
                if (
                    not isinstance(value, str)
                    or not value.startswith("/")
                    or value.startswith("//")
                    or not re.fullmatch(r"/[A-Za-z0-9._~/-]{0,127}", value)
                    or ".." in value.split("/")
                ):
                    raise HTTPException(
                        status_code=422,
                        detail="Scenario endpoint must be a relative path on the selected app.",
                    )
                validated[name] = value
            elif name == "dependency_name":
                if (
                    not isinstance(value, str)
                    or value not in self.available_services
                    or value == self.service_name
                ):
                    raise HTTPException(
                        status_code=422,
                        detail="Dependency must be another service in the selected app.",
                    )
                validated[name] = value

        if self.function_name == "mixed":
            minimum = validated.get("min_users", 10)
            maximum = validated.get("max_users", 50)
            if maximum < minimum:
                raise HTTPException(
                    status_code=422,
                    detail="'max_users' must be greater than or equal to 'min_users'.",
                )
        return validated


# ---------------------------------------------------------------------------
# ExecutionManager
# ---------------------------------------------------------------------------

class ExecutionManager:
    """
    Orquestador principal del motor de testing.

    Uso desde scenario_service:
        manager = ExecutionManager()
        report  = await manager.execute(db_scenario, db_app)
        return report.to_dict()
    """

    def __init__(
        self,
        alertmanager_url: Optional[str] = None,
        alert_poll_interval: int = 5,
        report_generator: Optional[ReportGenerator] = None,
        alert_settle_timeout_seconds: Optional[float] = None,
        alert_settle_quiet_seconds: float = 5,
    ):
        self.alertmanager_url = alertmanager_url
        self.alert_poll_interval = alert_poll_interval
        self.report_generator = report_generator or ReportGenerator()
        self.alert_settle_timeout_seconds = (
            alert_settle_timeout_seconds
            if alert_settle_timeout_seconds is not None
            else float(os.getenv("SCENARIO_ALERT_SETTLE_TIMEOUT_SECONDS", "60"))
        )
        self.alert_settle_quiet_seconds = alert_settle_quiet_seconds

    async def execute(
        self,
        scenario,
        app,
        duration: int = 30,
        parameters: Optional[dict] = None,
        service_name: Optional[str] = None,
        available_services: Optional[set[str]] = None,
        target_scope: str = "service",
        application_host_header: Optional[str] = None,
        db=None,
        overridden_global_alerts: Optional[set[str]] = None,
    ) -> ScenarioReport:
        """
        Ejecuta el escenario completo y devuelve el reporte.

        Args:
            scenario: modelo ORM del escenario (con id, name, category, function_name, etc.)
            app:      modelo ORM de la app (con id, name, container_name, host, port, etc.)

        Returns:
            ScenarioReport con todos los resultados, métricas y alertas.
        """
        # 1. Construir y validar contexto
        # AppContext.from_app() llama a DockerResolver — puede lanzar 404/422
        if target_scope == "service":
            service_name = service_name or app.name
            resolver_service_name = service_name
        else:
            resolver_service_name = _APPLICATION_PROXY_SERVICE

        scenario_params = ScenarioParams(
            scenario,
            duration=duration,
            parameters=parameters,
            available_services=available_services or {resolver_service_name},
            service_name=service_name,
            target_scope=target_scope,
        )
        scenario_params.validate()
        app_context = await AppContext.from_app(
            app,
            service_name if target_scope == "service" else None,
            target_scope=target_scope,
            available_services=scenario_params.available_services,
            resolve_proxy_for_stress=(
                target_scope == "application"
                and scenario_params.category == "stress"
            ),
        )
        app_context.validate(
            require_service_url=scenario_params.category == "stress"
        )
        overridden_global_alerts = overridden_global_alerts or set()
        expected_alert_names = (
            _ALERT_EXPECTATIONS.get(scenario_params.function_name, set())
            - (overridden_global_alerts & _GLOBAL_ALERT_NAMES)
        )

        logger.info(
            "[ExecutionManager] Ejecutando escenario '%s' [%s] en app '%s'",
            scenario_params.name, scenario_params.category, app_context.app_name
        )

        # 2. Iniciar AlertCollector en background
        collector = AlertCollector(
            app_name=app_context.app_name,
            alertmanager_url=self.alertmanager_url or get_alertmanager_api_url(),
            poll_interval=self.alert_poll_interval,
            app_id=app_context.app_id,
            project_name=app_context.project_name,
            overridden_global_alerts=overridden_global_alerts,
        )
        execution_started_at = datetime.now()
        await collector.start()

        # 3. Ejecutar el motor correspondiente
        engine_result = None
        reporter_wait = {
            "source": "alert_history",
            "expected_alert_names": sorted(expected_alert_names),
            "status": "not_required",
            "waited_seconds": 0.0,
            "timeout_seconds": self.alert_settle_timeout_seconds,
        }
        reported_events = []
        try:
            if scenario_params.category == "chaos":
                engine_result = await self._run_chaos(scenario_params, app_context)
            else:
                engine_result = await self._run_stress(
                    scenario_params,
                    app_context,
                    host_header=application_host_header,
                )
            if db is not None:
                if expected_alert_names:
                    reporter_wait = await self._wait_for_reported_alerts(
                        db,
                        app_context.app_id,
                        execution_started_at,
                        expected_alert_names,
                    )
                reported_events = self._get_reported_events(
                    db,
                    app_context.app_id,
                    execution_started_at,
                )
            elif expected_alert_names:
                reporter_wait["status"] = "unavailable"
        finally:
            # 4. Detener AlertCollector pase lo que pase
            await collector.stop()

        # 5. Construir el reporte
        if reporter_wait["status"] == "timed_out":
            live_expected_events = [
                event for event in collector.get_events()
                if event.name in reporter_wait["expected_alert_names"]
            ]
            if live_expected_events:
                reporter_wait["source"] = "alertmanager_api"
                reporter_wait["status"] = "captured_live"
                reporter_wait["captured_events"] = len(live_expected_events)
        collector.merge_events(reported_events)
        if reporter_wait["status"] in {
            "captured",
            "captured_live",
            "timed_out",
            "unavailable",
        }:
            engine_result.add_event(
                self._alert_wait_event_message(reporter_wait)
            )
        alert_events = collector.get_events()
        alert_summary = collector.get_summary()
        alert_summary["reporter_wait"] = reporter_wait

        report = self.report_generator.build(
            scenario_id=scenario_params.scenario_id,
            scenario_name=scenario_params.name,
            scenario_category=scenario_params.category,
            app_id=app_context.app_id,
            app_name=app_context.app_name,
            app_host=app_context.service_url or app_context.container_name,
            engine_result=engine_result,
            alert_events=alert_events,
            alert_summary=alert_summary,
        )

        logger.info(
            "[ExecutionManager] Reporte generado. Veredicto: %s", report.verdict
        )

        # Log del reporte formateado (útil para debug)
        logger.debug("\n%s", report.to_string())

        return report

    async def _wait_for_reported_alerts(
        self,
        db,
        app_id: int,
        started_at: datetime,
        expected_alert_names: set[str],
    ) -> dict:
        """Wait briefly for Alertmanager webhooks to reach persisted alert history."""
        started_wait = time.monotonic()
        deadline = started_wait + self.alert_settle_timeout_seconds
        last_matching_ids = set()
        last_change_at = None
        captured_events = []

        while True:
            history = AlertHistoryCrud.get_alerts_by_date_range(
                db,
                app_id,
                started_at,
                datetime.now(),
            )
            captured_events = [
                row for row in history
                if row.alert_name in expected_alert_names
            ]
            matching_ids = {row.id for row in captured_events}
            if hasattr(db, "commit"):
                db.commit()
            now = time.monotonic()
            if matching_ids - last_matching_ids:
                last_change_at = now
                last_matching_ids = matching_ids
            if (
                captured_events
                and last_change_at is not None
                and now - last_change_at >= self.alert_settle_quiet_seconds
            ):
                return {
                    "source": "alert_history",
                    "expected_alert_names": sorted(expected_alert_names),
                    "status": "captured",
                    "captured_events": len(captured_events),
                    "waited_seconds": round(now - started_wait, 2),
                    "timeout_seconds": self.alert_settle_timeout_seconds,
                }
            if now >= deadline:
                return {
                    "source": "alert_history",
                    "expected_alert_names": sorted(expected_alert_names),
                    "status": "captured" if captured_events else "timed_out",
                    "captured_events": len(captured_events),
                    "waited_seconds": round(now - started_wait, 2),
                    "timeout_seconds": self.alert_settle_timeout_seconds,
                }
            await asyncio.sleep(
                min(self.alert_poll_interval, max(0, deadline - now))
            )

    @staticmethod
    def _get_reported_events(db, app_id: int, started_at: datetime):
        history = AlertHistoryCrud.get_alerts_by_date_range(
            db,
            app_id,
            started_at,
            datetime.now(),
        )
        events = []
        for row in history:
            labels = json.loads(row.labels) if row.labels else {}
            captured_at = row.created_at.timestamp() if row.created_at else time.time()
            events.append(
                AlertEvent(
                    name=row.alert_name,
                    status=row.status,
                    severity=row.severity or "unknown",
                    labels=labels,
                    annotations={
                        "summary": row.summary or "",
                        "description": row.description or "",
                    },
                    starts_at=row.created_at.isoformat() if row.created_at else "",
                    ends_at=(
                        row.created_at.isoformat()
                        if row.status == "resolved" and row.created_at
                        else None
                    ),
                    captured_at=captured_at,
                    fingerprint=row.fingerprint,
                )
            )
        return events

    @staticmethod
    def _alert_wait_event_message(reporter_wait: dict) -> str:
        if reporter_wait["status"] == "captured":
            return (
                "Alert reporter captured "
                f"{reporter_wait['captured_events']} expected event(s) after "
                f"{reporter_wait['waited_seconds']}s."
            )
        if reporter_wait["status"] == "captured_live":
            return (
                "Alertmanager API captured "
                f"{reporter_wait['captured_events']} expected event(s), but alert "
                "history did not record them before the timeout."
            )
        if reporter_wait["status"] == "timed_out":
            return (
                "No expected alert reached alert history within "
                f"{reporter_wait['timeout_seconds']}s."
            )
        return "Alert history was unavailable for validating the expected alert."

    # ------------------------------------------------------------------
    # Runners internos
    # ------------------------------------------------------------------

    async def _run_chaos(self, params: ScenarioParams, ctx: AppContext):
        """Run chaos against the selected service or all app service containers."""
        targets = ctx.resolved_containers
        if not targets:
            raise HTTPException(
                status_code=404,
                detail="No running service containers were found for application scope.",
            )

        aggregate = ChaosResult(
            scenario_name=params.function_name,
            container_id="application",
            container_name=ctx.app_name,
        )
        aggregate.add_event(
            f"Application scope: applying scenario to {len(targets)} service container(s)."
        )

        async def run_target(target: ResolvedContainer):
            engine = ChaosEngine(
                container_id=target.container_id,
                container_name=target.container_name,
                project_name=ctx.project_name,
            )
            return await engine.run(
                function_name=params.function_name,
                duration=params.duration,
                **params.extra,
            )

        results = await asyncio.gather(
            *(run_target(target) for target in targets),
            return_exceptions=True,
        )
        errors = []
        for target, result in zip(targets, results):
            if isinstance(result, Exception):
                errors.append(f"{target.container_name}: {result}")
                aggregate.add_event(
                    f"{target.service_name}/{target.container_name}: execution failed: {result}"
                )
                continue
            for event in result.events:
                aggregate.add_event(
                    f"{target.service_name}/{target.container_name}: {event['msg']}"
                )
            if not result.success:
                errors.append(
                    f"{target.container_name}: {result.error or 'scenario failed'}"
                )

        aggregate.finish(success=not errors, error="; ".join(errors) or None)
        return aggregate

    async def _run_stress(
        self,
        params: ScenarioParams,
        ctx: AppContext,
        host_header: Optional[str] = None,
    ):
        """Instancia el StressEngine y ejecuta el escenario."""
        from .stress_engine import StressEngine

        if not ctx.service_url:
            raise HTTPException(
                status_code=422,
                detail="The selected target does not expose a usable HTTP URL.",
            )
        engine = StressEngine(host=ctx.service_url, host_header=host_header)
        return await engine.run(
            function_name=params.function_name,
            duration=params.duration,
            **params.extra,
        )