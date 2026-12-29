import os
import unittest
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import ANY, AsyncMock, Mock, call, patch

from fastapi import HTTPException

from api.routes.scenario_routes import execute_scenario
from api.schemas.scenario import ScenarioExecutionRequest
from api.services.scenarios.scenario_service import manage_scenario
from api.services.scenarios.chaos_engine import (
    ChaosEngine,
    NETWORK_TOOLS_IMAGE,
    STRESS_TOOLS_IMAGE,
)
from api.services.scenarios.execution_manager import AppContext, ExecutionManager, ScenarioParams
from api.services.scenarios.docker_resolver import DockerResolver, ResolvedContainer
from api.services.scenarios.alert_collector import AlertEvent
from api.services.scenarios.report_generator import ReportGenerator


class ScenarioExecutionTests(unittest.IsolatedAsyncioTestCase):
    def test_request_rejects_unbounded_duration_and_extra_fields(self):
        with self.assertRaises(ValueError):
            ScenarioExecutionRequest(scenario_id=1, duration_seconds=301)
        with self.assertRaises(ValueError):
            ScenarioExecutionRequest(scenario_id=1, unexpected=True)

    def test_request_defaults_to_service_scope_and_accepts_application_scope(self):
        service_request = ScenarioExecutionRequest(scenario_id=1)
        application_request = ScenarioExecutionRequest(
            scenario_id=1,
            target_scope="application",
        )

        self.assertEqual(service_request.target_scope, "service")
        self.assertEqual(application_request.target_scope, "application")
        with self.assertRaises(ValueError):
            ScenarioExecutionRequest(
                scenario_id=1,
                target_scope="application",
                service_name="api",
            )
        with self.assertRaises(ValueError):
            ScenarioExecutionRequest(scenario_id=1, target_scope="invalid")

    async def test_execute_route_forwards_target_scope(self):
        execution = ScenarioExecutionRequest(
            scenario_id=1,
            target_scope="application",
        )
        db_user = SimpleNamespace(id=7)
        report = {"verdict": {"result": "PASSED"}}

        with patch(
            "api.routes.scenario_routes.manage_scenario",
            new=AsyncMock(return_value=report),
        ) as manage:
            result = await execute_scenario(
                app_id=10,
                execution=execution,
                db_user=db_user,
                db=object(),
            )

        self.assertIs(result, report)
        self.assertEqual(
            manage.await_args.kwargs["target_scope"],
            "application",
        )
        self.assertIsNone(manage.await_args.kwargs["service_name"])

    def test_scenario_parameters_are_allowlisted_and_bounded(self):
        scenario = SimpleNamespace(
            id=1,
            name="Traffic Spike",
            category="stress",
            function_name="spike",
        )

        with self.assertRaises(HTTPException):
            ScenarioParams(
                scenario,
                parameters={"peak_users": 500},
            ).validate()
        with self.assertRaises(HTTPException):
            ScenarioParams(
                scenario,
                parameters={"endpoint": "https://example.com"},
            ).validate()
        with self.assertRaises(HTTPException):
            ScenarioParams(
                scenario,
                parameters={"unexpected": "value"},
            ).validate()

    def test_dependency_must_be_another_service_in_the_app(self):
        scenario = SimpleNamespace(
            id=2,
            name="Dependency Degradation",
            category="chaos",
            function_name="dependency_latency",
        )
        params = ScenarioParams(
            scenario,
            parameters={"dependency_name": "database"},
            available_services={"web", "database"},
        )
        params.service_name = "web"
        params.validate()
        self.assertEqual(params.extra, {"dependency_name": "database"})

        same_service = ScenarioParams(
            scenario,
            parameters={"dependency_name": "web"},
            available_services={"web", "database"},
        )
        same_service.service_name = "web"
        with self.assertRaises(HTTPException):
            same_service.validate()

    async def test_app_context_resolves_service_with_crane_project_name(self):
        app = SimpleNamespace(id=10, name="demo")
        resolved = ResolvedContainer(
            container_id="container-id",
            container_name="demo-10-web-1",
            service_name="web",
            service_url="http://172.18.0.2:8080",
            internal_ip="172.18.0.2",
            host_port=None,
            network_name="crane-net",
        )
        with patch(
            "api.services.scenarios.execution_manager.DockerResolver"
        ) as resolver_type:
            resolver_type.return_value.resolve = AsyncMock(return_value=resolved)
            context = await AppContext.from_app(app, "web")

        resolver_type.return_value.resolve.assert_awaited_once_with(
            app_name="web",
            project_name="demo-10",
        )
        self.assertEqual(context.project_name, "demo-10")
        self.assertEqual(context.container_name, "demo-10-web-1")

    async def test_docker_resolver_returns_declared_services_and_app_proxy(self):
        def docker_container(container_name, service_name):
            return SimpleNamespace(
                id=f"{service_name}-{container_name}",
                name=container_name,
                config=SimpleNamespace(labels={
                    "com.docker.compose.service": service_name,
                }),
                network_settings=SimpleNamespace(networks={}, ports={}),
            )

        containers = [
            docker_container("demo-10-traefik-proxy-1", "traefik-proxy"),
            docker_container("demo-10-api-1", "api"),
            docker_container("demo-10-api-2", "api"),
            docker_container("demo-10-database-1", "database"),
        ]
        client = SimpleNamespace(ps=Mock(return_value=containers))

        with patch(
            "api.services.scenarios.docker_resolver.get_docker_client",
            new=AsyncMock(return_value=client),
        ):
            resolved = await DockerResolver().resolve_all(
                project_name="demo-10",
                service_names={"api", "database"},
            )

        self.assertEqual(
            [(container.service_name, container.container_name) for container in resolved],
            [
                ("api", "demo-10-api-1"),
                ("api", "demo-10-api-2"),
                ("database", "demo-10-database-1"),
                ("traefik-proxy", "demo-10-traefik-proxy-1"),
            ],
        )
        self.assertTrue(all(container.service_url is None for container in resolved))

    def test_docker_resolver_finds_service_within_project(self):
        target = SimpleNamespace(
            name="demo-10-myslq-1",
            config=SimpleNamespace(labels={
                "com.docker.compose.project": "demo-10",
                "com.docker.compose.service": "myslq",
            }),
        )
        other_service = SimpleNamespace(
            name="demo-10-traefik-proxy-1",
            config=SimpleNamespace(labels={
                "com.docker.compose.project": "demo-10",
                "com.docker.compose.service": "traefik-proxy",
            }),
        )
        client = SimpleNamespace(ps=Mock(return_value=[other_service, target]))

        found = DockerResolver()._find_running_container(client, "myslq", "demo-10")

        self.assertIs(found, target)
        client.ps.assert_called_once_with(
            filters={
                "label": "com.docker.compose.project=demo-10",
                "status": "running",
            }
        )

    def test_docker_resolver_requires_exact_service_label(self):
        client = SimpleNamespace(ps=Mock(return_value=[
            SimpleNamespace(
                name="demo-10-myslq-backup-1",
                config=SimpleNamespace(labels={
                    "com.docker.compose.project": "demo-10",
                    "com.docker.compose.service": "myslq-backup",
                }),
            )
        ]))

        with self.assertRaises(HTTPException) as raised:
            DockerResolver()._find_running_container(client, "myslq", "demo-10")

        self.assertEqual(raised.exception.status_code, 404)
        client.ps.assert_called_once_with(
            filters={
                "label": "com.docker.compose.project=demo-10",
                "status": "running",
            }
        )

    def test_chaos_engine_inspects_resolved_container_id(self):
        container = SimpleNamespace(id="container-id", name="demo-10-web-1")
        docker_client = SimpleNamespace(
            container=SimpleNamespace(inspect=Mock(return_value=container))
        )
        engine = ChaosEngine(
            container_id="container-id",
            container_name="demo-10-web-1",
            project_name="demo-10",
        )

        result = engine._get_container(docker_client)

        docker_client.container.inspect.assert_called_once_with("container-id")
        self.assertIs(result, container)

    def test_network_helper_runs_tc_in_target_container_network_namespace(self):
        client = SimpleNamespace(docker_cmd=["docker"])
        container = SimpleNamespace(id="container-id")
        completed = SimpleNamespace(returncode=0, stdout="", stderr="")

        with patch(
            "api.services.scenarios.chaos_engine.subprocess.run",
            return_value=completed,
        ) as run:
            ChaosEngine._run_tc_blocking(
                client,
                container,
                ["qdisc", "replace", "dev", "eth0", "root", "netem", "delay", "12ms"],
            )

        run.assert_called_once_with(
            [
                "docker", "run", "--rm", "--network", "container:container-id",
                "--cap-add", "NET_ADMIN", "--entrypoint", "tc",
                NETWORK_TOOLS_IMAGE, "qdisc", "replace", "dev", "eth0", "root",
                "netem", "delay", "12ms",
            ],
            capture_output=True,
            text=True,
            timeout=180,
            check=False,
        )

    async def test_latency_uses_sidecar_and_removes_qdisc_after_duration(self):
        engine = ChaosEngine(
            container_id="container-id",
            container_name="demo-10-web-1",
            project_name="demo-10",
        )
        engine._run_tc = AsyncMock(side_effect=[
            "qdisc noqueue 0: root refcnt 2",
            "",
            "",
        ])
        client = object()
        container = SimpleNamespace(name="demo-10-web-1")
        result = SimpleNamespace(add_event=Mock())
        sleep = AsyncMock()

        with patch("api.services.scenarios.chaos_engine.asyncio.sleep", new=sleep):
            await engine.induce_latency(
                client,
                container,
                result,
                duration=5,
                latency_ms=12,
            )

        self.assertEqual(
            engine._run_tc.await_args_list,
            [
                call(
                    client,
                    container,
                    ["qdisc", "show", "dev", "eth0"],
                ),
                call(
                    client,
                    container,
                    ["qdisc", "replace", "dev", "eth0", "root", "netem", "delay", "12ms"],
                ),
                call(
                    client,
                    container,
                    ["qdisc", "del", "dev", "eth0", "root"],
                ),
            ],
        )
        sleep.assert_awaited_once_with(5)

    async def test_network_chaos_rejects_existing_custom_root_qdisc(self):
        engine = ChaosEngine(
            container_id="container-id",
            container_name="demo-10-web-1",
            project_name="demo-10",
        )
        engine._run_tc = AsyncMock(return_value="qdisc fq_codel 0: root refcnt 2")

        with self.assertRaisesRegex(RuntimeError, "Cannot safely apply network chaos"):
            await engine._apply_network_qdisc(
                object(),
                SimpleNamespace(id="container-id"),
                ["qdisc", "replace", "dev", "eth0", "root", "netem", "delay", "12ms"],
            )

        engine._run_tc.assert_awaited_once_with(
            ANY,
            ANY,
            ["qdisc", "show", "dev", "eth0"],
        )

    async def test_stress_helper_starts_bounded_and_stops(self):
        helper = SimpleNamespace(id="helper-id")
        client = SimpleNamespace(
            run=Mock(return_value=helper),
            container=SimpleNamespace(stop=Mock()),
        )
        sleep = AsyncMock()

        with patch("api.services.scenarios.chaos_engine.asyncio.sleep", new=sleep):
            await ChaosEngine._run_stress_ng(
                client,
                ["--cpu", "4"],
                duration=30,
                cpus=4,
                memory="256m",
                pids_limit=5,
            )

        client.run.assert_called_once_with(
            STRESS_TOOLS_IMAGE,
            ["--cpu", "4", "--timeout", "35s"],
            detach=True,
            cpus=4,
            memory="256m",
            pids_limit=5,
            networks=["none"],
            tmpfs=[],
            remove=True,
        )
        sleep.assert_awaited_once_with(30)
        client.container.stop.assert_called_once_with(helper, time=3)

    async def test_cpu_stress_uses_stress_helper_for_requested_workers(self):
        engine = ChaosEngine(
            container_id="container-id",
            container_name="demo-10-web-1",
            project_name="demo-10",
        )
        engine._run_stress_ng = AsyncMock()
        result = SimpleNamespace(add_event=Mock())

        await engine.cpu_stress(
            object(),
            object(),
            result,
            duration=30,
            workers=4,
        )

        engine._run_stress_ng.assert_awaited_once_with(
            ANY,
            ["--cpu", "4"],
            30,
            cpus=4,
            memory="256m",
            pids_limit=5,
        )

    async def test_execution_is_scoped_to_owned_app_and_selected_service(self):
        scenario = SimpleNamespace(
            id=1,
            name="Network Latency Spike",
            category="chaos",
            function_name="induce_latency",
        )
        app = SimpleNamespace(
            id=10,
            name="demo",
            user_id=7,
            is_template=False,
            services='[{"name":"web"},{"name":"database"}]',
        )
        report = SimpleNamespace(to_dict=lambda: {"verdict": {"result": "PASSED"}})

        with (
            patch(
                "api.services.scenarios.scenario_service.ScenarioCrud.get_by_id",
                return_value=scenario,
            ),
            patch(
                "api.services.scenarios.scenario_service.AppCrud.get_by_id",
                return_value=app,
            ) as get_app,
            patch(
                "api.services.scenarios.scenario_service._manager.execute",
                new=AsyncMock(return_value=report),
            ) as execute,
        ):
            result = await manage_scenario(
                object(),
                scenario_id=1,
                app_id=10,
                user_id=7,
                duration=20,
                parameters={"latency_ms": 150},
                service_name="database",
            )

        get_app.assert_called_once_with(ANY, 10, 7)
        execute.assert_awaited_once_with(
            SimpleNamespace(
                id=1,
                name="Network Latency Spike",
                category="chaos",
                function_name="induce_latency",
            ),
            SimpleNamespace(id=10, name="demo"),
            db=ANY,
            duration=20,
            parameters={"latency_ms": 150},
            service_name="database",
            target_scope="service",
            application_host_header=None,
            available_services={"web", "database"},
            overridden_global_alerts=set(),
        )
        self.assertEqual(result, {"verdict": {"result": "PASSED"}})

    async def test_passes_active_global_alert_overrides_to_execution_manager(self):
        scenario = SimpleNamespace(
            id=1,
            name="Kill Container",
            category="chaos",
            function_name="kill_container",
        )
        app = SimpleNamespace(
            id=10,
            name="demo",
            user_id=7,
            is_template=False,
            services='[{"name":"web"}]',
        )
        report = SimpleNamespace(to_dict=lambda: {"verdict": {"result": "PASSED"}})
        db = SimpleNamespace(query=object())

        with (
            patch(
                "api.services.scenarios.scenario_service.ScenarioCrud.get_by_id",
                return_value=scenario,
            ),
            patch(
                "api.services.scenarios.scenario_service.AppCrud.get_by_id",
                return_value=app,
            ),
            patch(
                "api.services.scenarios.scenario_service.AlertCrud.get_by_app_id",
                return_value=[
                    SimpleNamespace(
                        overrides_global_alert="service_down",
                        deleted_at=None,
                    )
                ],
            ),
            patch(
                "api.services.scenarios.scenario_service._manager.execute",
                new=AsyncMock(return_value=report),
            ) as execute,
        ):
            await manage_scenario(
                db,
                scenario_id=1,
                app_id=10,
                user_id=7,
            )

        self.assertEqual(
            execute.await_args.kwargs["overridden_global_alerts"],
            {"service_down"},
        )

    async def test_application_scope_passes_proxy_target_without_service_name(self):
        scenario = SimpleNamespace(
            id=1,
            name="Kill Container",
            category="chaos",
            function_name="kill_container",
        )
        app = SimpleNamespace(
            id=10,
            name="demo",
            user_id=7,
            is_template=False,
            services='[{"name":"api"},{"name":"database"}]',
            hosts='["demo-api.docker.localhost","demo-database.docker.localhost"]',
        )
        report = SimpleNamespace(to_dict=lambda: {"verdict": {"result": "PASSED"}})

        with (
            patch(
                "api.services.scenarios.scenario_service.ScenarioCrud.get_by_id",
                return_value=scenario,
            ),
            patch(
                "api.services.scenarios.scenario_service.AppCrud.get_by_id",
                return_value=app,
            ),
            patch(
                "api.services.scenarios.scenario_service._manager.execute",
                new=AsyncMock(return_value=report),
            ) as execute,
        ):
            result = await manage_scenario(
                object(),
                scenario_id=1,
                app_id=10,
                user_id=7,
                target_scope="application",
            )

        execute.assert_awaited_once_with(
            SimpleNamespace(
                id=1,
                name="Kill Container",
                category="chaos",
                function_name="kill_container",
            ),
            SimpleNamespace(id=10, name="demo"),
            db=ANY,
            duration=30,
            parameters={},
            service_name=None,
            target_scope="application",
            application_host_header=None,
            available_services={"api", "database"},
            overridden_global_alerts=set(),
        )
        self.assertEqual(result, {"verdict": {"result": "PASSED"}})

    async def test_application_chaos_runs_concurrently_on_all_service_containers(self):
        targets = [
            ResolvedContainer(
                container_id="api-id",
                container_name="demo-10-api-1",
                service_name="api",
                service_url=None,
                internal_ip=None,
                host_port=None,
                network_name=None,
            ),
            ResolvedContainer(
                container_id="database-id",
                container_name="demo-10-database-1",
                service_name="database",
                service_url=None,
                internal_ip=None,
                host_port=None,
                network_name=None,
            ),
            ResolvedContainer(
                container_id="proxy-id",
                container_name="demo-10-traefik-proxy-1",
                service_name="traefik-proxy",
                service_url=None,
                internal_ip=None,
                host_port=None,
                network_name=None,
            ),
        ]
        context = SimpleNamespace(
            app_name="demo",
            project_name="demo-10",
            resolved_containers=targets,
        )
        params = SimpleNamespace(
            target_scope="application",
            function_name="kill_container",
            duration=5,
            extra={},
        )

        def create_engine(**_):
            engine = Mock()
            engine.run = AsyncMock(return_value=SimpleNamespace(
                success=True,
                error=None,
                events=[{"msg": "container recovered"}],
            ))
            return engine

        manager = ExecutionManager()
        with patch(
            "api.services.scenarios.execution_manager.ChaosEngine",
            side_effect=create_engine,
        ) as engine_factory:
            result = await manager._run_chaos(params, context)

        self.assertEqual(engine_factory.call_count, 3)
        self.assertTrue(result.success)
        self.assertTrue(any("demo-10-api-1" in event["msg"] for event in result.events))
        self.assertTrue(
            any("demo-10-database-1" in event["msg"] for event in result.events)
        )
        self.assertTrue(
            any("demo-10-traefik-proxy-1" in event["msg"] for event in result.events)
        )

    async def test_application_stress_uses_first_configured_host(self):
        scenario = SimpleNamespace(
            id=1,
            name="Traffic Spike",
            category="stress",
            function_name="spike",
        )
        app = SimpleNamespace(
            id=10,
            name="demo",
            user_id=7,
            is_template=False,
            services='[{"name":"api"},{"name":"database"}]',
            hosts='["demo-api.docker.localhost","demo-database.docker.localhost"]',
        )
        report = SimpleNamespace(to_dict=lambda: {"verdict": {"result": "PASSED"}})

        with (
            patch(
                "api.services.scenarios.scenario_service.ScenarioCrud.get_by_id",
                return_value=scenario,
            ),
            patch(
                "api.services.scenarios.scenario_service.AppCrud.get_by_id",
                return_value=app,
            ),
            patch(
                "api.services.scenarios.scenario_service._manager.execute",
                new=AsyncMock(return_value=report),
            ) as execute,
        ):
            await manage_scenario(
                object(),
                scenario_id=1,
                app_id=10,
                user_id=7,
                target_scope="application",
            )

        execute.assert_awaited_once_with(
            SimpleNamespace(
                id=1,
                name="Traffic Spike",
                category="stress",
                function_name="spike",
            ),
            SimpleNamespace(id=10, name="demo"),
            db=ANY,
            duration=30,
            parameters={},
            service_name=None,
            target_scope="application",
            application_host_header="demo-api.docker.localhost",
            available_services={"api", "database"},
            overridden_global_alerts=set(),
        )

    async def test_application_scope_rejects_dependency_latency(self):
        scenario = SimpleNamespace(
            id=1,
            name="Dependency Latency",
            category="chaos",
            function_name="dependency_latency",
        )
        with (
            patch(
                "api.services.scenarios.scenario_service.ScenarioCrud.get_by_id",
                return_value=scenario,
            ),
            patch(
                "api.services.scenarios.scenario_service.AppCrud.get_by_id",
                return_value=SimpleNamespace(is_template=False),
            ) as get_app,
        ):
            with self.assertRaises(HTTPException) as raised:
                await manage_scenario(
                    object(),
                    scenario_id=1,
                    app_id=10,
                    user_id=7,
                    target_scope="application",
                )

        self.assertEqual(raised.exception.status_code, 422)
        get_app.assert_called_once_with(ANY, 10, 7)

    async def test_application_scope_uses_proxy_and_application_host_for_stress(self):
        scenario = SimpleNamespace(
            id=1,
            name="Traffic Spike",
            category="stress",
            function_name="spike",
        )
        app = SimpleNamespace(id=10, name="demo")
        context = SimpleNamespace(
            app_id=10,
            app_name="demo",
            project_name="demo-10",
            service_url="http://172.18.0.2:80",
            validate=Mock(),
        )
        collector = Mock()
        collector.start = AsyncMock()
        collector.stop = AsyncMock()
        collector.get_events.return_value = []
        collector.get_summary.return_value = {}
        manager = ExecutionManager()
        report = SimpleNamespace(verdict="PASSED", to_string=lambda: "PASSED")

        with (
            patch(
                "api.services.scenarios.execution_manager.AppContext.from_app",
                new=AsyncMock(return_value=context),
            ) as resolve_context,
            patch(
                "api.services.scenarios.execution_manager.AlertCollector",
                return_value=collector,
            ),
            patch.object(
                manager,
                "_run_stress",
                new=AsyncMock(return_value=object()),
            ) as run_stress,
            patch.object(manager.report_generator, "build", return_value=report),
        ):
            await manager.execute(
                scenario,
                app,
                duration=5,
                available_services={"api", "database"},
                target_scope="application",
                application_host_header="demo-api.docker.localhost",
            )

        resolve_context.assert_awaited_once_with(
            app,
            None,
            target_scope="application",
            available_services={"api", "database"},
            resolve_proxy_for_stress=True,
        )
        run_stress.assert_awaited_once_with(
            ANY,
            context,
            host_header="demo-api.docker.localhost",
        )

    async def test_other_users_app_is_not_found(self):
        with (
            patch(
                "api.services.scenarios.scenario_service.ScenarioCrud.get_by_id",
                return_value=SimpleNamespace(id=1),
            ),
            patch(
                "api.services.scenarios.scenario_service.AppCrud.get_by_id",
                return_value=None,
            ) as get_app,
        ):
            with self.assertRaises(HTTPException) as raised:
                await manage_scenario(
                    object(), scenario_id=1, app_id=10, user_id=99
                )

        self.assertEqual(raised.exception.status_code, 404)
        get_app.assert_called_once_with(ANY, 10, 99)

    async def test_execution_uses_runtime_alertmanager_url_configuration(self):
        manager = ExecutionManager()
        context = SimpleNamespace(
            app_id=10,
            app_name="demo",
            project_name="demo-10",
            service_url="http://172.18.0.2:8080",
            validate=Mock(),
        )
        collector = Mock()
        collector.start = AsyncMock()
        collector.stop = AsyncMock()
        collector.get_events.return_value = []
        collector.get_summary.return_value = {}
        scenario = SimpleNamespace(
            id=1,
            name="Traffic Spike",
            category="stress",
            function_name="spike",
        )
        app = SimpleNamespace(id=10, name="demo")
        report = SimpleNamespace(verdict="PASSED", to_string=lambda: "PASSED")
        alertmanager_url = "http://localhost:19093/api/v2/alerts"

        with (
            patch.dict(os.environ, {"ALERTMANAGER_API_URL": alertmanager_url}),
            patch(
                "api.services.scenarios.execution_manager.AppContext.from_app",
                new=AsyncMock(return_value=context),
            ),
            patch(
                "api.services.scenarios.execution_manager.AlertCollector",
                return_value=collector,
            ) as collector_factory,
            patch.object(manager, "_run_stress", new=AsyncMock(return_value=object())),
            patch.object(manager.report_generator, "build", return_value=report),
        ):
            result = await manager.execute(
                scenario,
                app,
                duration=5,
                service_name="web",
                overridden_global_alerts={"service_down"},
            )

        collector_factory.assert_called_once_with(
            app_name="demo",
            alertmanager_url=alertmanager_url,
            poll_interval=5,
            app_id=10,
            project_name="demo-10",
            overridden_global_alerts={"service_down"},
        )
        collector.start.assert_awaited_once()
        collector.stop.assert_awaited_once()
        self.assertIs(result, report)

    async def test_execution_waits_for_persisted_alert_history_after_chaos(self):
        manager = ExecutionManager(
            alert_settle_timeout_seconds=0,
            alert_settle_quiet_seconds=0,
        )
        alert = SimpleNamespace(
            id=101,
            alert_name="container_restarted",
            status="firing",
            severity="warning",
            summary="Container restarted",
            description="A service restarted",
            labels='{"app_id":"10","name":"demo-10-api-1"}',
            fingerprint="fingerprint-101",
            created_at=datetime.now(),
        )
        context = SimpleNamespace(
            app_id=10,
            app_name="demo",
            project_name="demo-10",
            container_id="api-id",
            container_name="demo-10-api-1",
            service_url=None,
            resolved_containers=[],
            _resolved=None,
            validate=Mock(),
        )
        collector = Mock()
        collector.start = AsyncMock()
        collector.stop = AsyncMock()
        collector.get_events.return_value = []
        collector.get_summary.return_value = {
            "total_captured": 0,
            "total_firing": 0,
            "total_resolved": 0,
            "alerts": [],
            "unique_alert_names": [],
        }
        collector.merge_events = Mock()
        scenario = SimpleNamespace(
            id=1,
            name="Kill Container",
            category="chaos",
            function_name="kill_container",
        )
        app = SimpleNamespace(id=10, name="demo")
        report = SimpleNamespace(verdict="DEGRADED", to_string=lambda: "DEGRADED")
        db = object()

        with (
            patch(
                "api.services.scenarios.execution_manager.AppContext.from_app",
                new=AsyncMock(return_value=context),
            ),
            patch(
                "api.services.scenarios.execution_manager.AlertCollector",
                return_value=collector,
            ),
            patch.object(
                manager,
                "_run_chaos",
                new=AsyncMock(return_value=SimpleNamespace(
                    add_event=Mock(),
                    success=True,
                    duration_seconds=1,
                    error=None,
                    events=[],
                )),
            ),
            patch(
                "api.services.scenarios.execution_manager.AlertHistoryCrud."
                "get_alerts_by_date_range",
                return_value=[alert],
            ) as get_history,
            patch.object(
                manager.report_generator,
                "build",
                return_value=report,
            ) as build_report,
        ):
            result = await manager.execute(
                scenario,
                app,
                db=db,
                duration=5,
                service_name="api",
                available_services={"api"},
                overridden_global_alerts={"service_down"},
            )

        self.assertIs(result, report)
        self.assertGreaterEqual(get_history.call_count, 2)
        persisted_events = collector.merge_events.call_args.args[0]
        self.assertEqual(len(persisted_events), 1)
        self.assertEqual(persisted_events[0].name, "container_restarted")
        summary = build_report.call_args.kwargs["alert_summary"]
        self.assertEqual(summary["reporter_wait"]["status"], "captured")
        self.assertEqual(summary["reporter_wait"]["captured_events"], 1)
        self.assertEqual(
            summary["reporter_wait"]["expected_alert_names"],
            ["container_down", "container_restarted"],
        )

    def test_missing_expected_reporter_alert_fails_scenario_verdict(self):
        report = SimpleNamespace(
            success=True,
            error=None,
            stress_metrics=None,
            alert_summary={
                "reporter_wait": {
                    "status": "timed_out",
                    "timeout_seconds": 60,
                    "expected_alert_names": ["container_restarted"],
                },
            },
        )

        verdict, reasons = ReportGenerator()._evaluate_verdict(report, [])

        self.assertEqual(verdict, "FAILED")
        self.assertTrue(any("container_restarted" in reason for reason in reasons))

    def test_expected_critical_alert_is_reported_without_failing_scenario(self):
        report = SimpleNamespace(
            success=True,
            error=None,
            stress_metrics=None,
            alert_summary={
                "reporter_wait": {
                    "status": "captured",
                    "expected_alert_names": ["container_restarted"],
                },
            },
        )
        alert = AlertEvent(
            name="container_restarted",
            status="firing",
            severity="page",
            labels={"app_id": "10"},
            annotations={},
            starts_at="2026-11-23T12:00:00",
            ends_at=None,
            captured_at=1,
            fingerprint="restart-1",
        )

        verdict, reasons = ReportGenerator()._evaluate_verdict(report, [alert])

        self.assertEqual(verdict, "PASSED")
        self.assertIn("Alerta esperada detectada: container_restarted", reasons)

    def test_resolved_transition_clears_previous_firing_for_same_fingerprint(self):
        report = SimpleNamespace(
            success=True,
            error=None,
            stress_metrics=None,
            alert_summary={"reporter_wait": {"expected_alert_names": []}},
        )
        firing = AlertEvent(
            name="unexpected_critical",
            status="firing",
            severity="critical",
            labels={"instance": "api"},
            annotations={},
            starts_at="2026-11-23T12:00:00",
            ends_at=None,
            captured_at=1,
            fingerprint="alert-1",
        )
        resolved = AlertEvent(
            name="unexpected_critical",
            status="resolved",
            severity="critical",
            labels={"instance": "api"},
            annotations={},
            starts_at="2026-11-23T12:00:00",
            ends_at="2026-11-23T12:01:00",
            captured_at=2,
            fingerprint="alert-1",
        )

        verdict, reasons = ReportGenerator()._evaluate_verdict(
            report,
            [firing, resolved],
        )

        self.assertEqual(verdict, "PASSED")
        self.assertNotIn(
            "Alerta crítica inesperada disparada: unexpected_critical "
            "(severity=critical)",
            reasons,
        )


if __name__ == "__main__":
    unittest.main()
