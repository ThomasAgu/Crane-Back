"""
chaos_engine.py
---------------
Motor de Chaos Engineering. Ejecuta escenarios de caos sobre contenedores Docker
usando python-on-whales (la misma librería que el resto del proyecto),
comandos `tc` (traffic control) y `stress-ng`.

Cada método público corresponde a un `function_name` de la categoría "chaos"
en la base de datos de escenarios.

Dependencias:
    python-on-whales (ya instalada en el proyecto)
"""

import asyncio
import logging
import os
import subprocess
import time
from dataclasses import dataclass, field
from typing import Optional

from python_on_whales import DockerClient, Container
from python_on_whales.exceptions import NoSuchContainer

from api.clients.docker_client import get_docker_client

logger = logging.getLogger(__name__)
NETWORK_TOOLS_IMAGE = os.getenv(
    "CHAOS_NETWORK_TOOLS_IMAGE",
    "nicolaka/netshoot:v0.13",
)
STRESS_TOOLS_IMAGE = os.getenv(
    "CHAOS_STRESS_TOOLS_IMAGE",
    "alexeiled/stress-ng:latest",
)


# ---------------------------------------------------------------------------
# Resultado de un escenario de caos
# ---------------------------------------------------------------------------

@dataclass
class ChaosResult:
    scenario_name: str
    container_id: str
    container_name: str
    started_at: float = field(default_factory=time.time)
    finished_at: Optional[float] = None
    success: bool = False
    error: Optional[str] = None
    events: list[dict] = field(default_factory=list)

    def add_event(self, message: str):
        self.events.append({"ts": time.time(), "msg": message})
        logger.info("[ChaosEngine] %s", message)

    def finish(self, success: bool, error: Optional[str] = None):
        self.finished_at = time.time()
        self.success = success
        self.error = error

    @property
    def duration_seconds(self) -> float:
        if self.finished_at:
            return round(self.finished_at - self.started_at, 2)
        return round(time.time() - self.started_at, 2)


# ---------------------------------------------------------------------------
# Motor principal
# ---------------------------------------------------------------------------

class ChaosEngine:
    """
    Ejecuta escenarios de chaos engineering sobre un contenedor Docker,
    usando python-on-whales igual que el resto del proyecto.

    Uso:
        engine = ChaosEngine(
            container_id="abc123",
            container_name="mi_proyecto-api-1",
            project_name="mi_proyecto",
        )
        result = await engine.run("cpu_stress", duration=30)
    """

    DEFAULT_DURATION = 30

    def __init__(
        self,
        container_id: str,
        container_name: str,
        project_name: str,
    ):
        self.container_id = container_id
        self.container_name = container_name
        self.project_name = project_name
        self._client: Optional[DockerClient] = None
        self._container: Optional[Container] = None

    # ------------------------------------------------------------------
    # API pública
    # ------------------------------------------------------------------

    async def run(
        self,
        function_name: str,
        duration: int = DEFAULT_DURATION,
        **kwargs,
    ) -> ChaosResult:
        """
        Punto de entrada. Recibe el `function_name` del escenario y lo ejecuta.

        Args:
            function_name: nombre de la función del escenario (ej. "cpu_stress").
            duration:       duración en segundos del escenario.
            **kwargs:       parámetros adicionales específicos de cada escenario.

        Returns:
            ChaosResult con todos los eventos y el estado final.
        """
        client = await self._get_client()
        container = self._get_container(client)

        result = ChaosResult(
            scenario_name=function_name,
            container_id=container.id,
            container_name=container.name,
        )

        handler = getattr(self, function_name, None)
        if handler is None or function_name.startswith("_"):
            result.finish(
                success=False,
                error=f"Función '{function_name}' no encontrada en ChaosEngine.",
            )
            return result

        try:
            result.add_event(
                f"Iniciando escenario '{function_name}' por {duration}s "
                f"en '{container.name}'"
            )
            await handler(client, container, result, duration=duration, **kwargs)
            result.finish(success=True)
            result.add_event("Escenario finalizado correctamente.")
        except Exception as exc:
            result.finish(success=False, error=str(exc))
            result.add_event(f"Error durante el escenario: {exc}")
            logger.exception("[ChaosEngine] Error inesperado en '%s'", function_name)

        return result

    # ------------------------------------------------------------------
    # Escenarios de Red
    # ------------------------------------------------------------------

    async def induce_latency(
        self,
        client: DockerClient,
        container: Container,
        result: ChaosResult,
        duration: int = DEFAULT_DURATION,
        latency_ms: int = 200,
        **_,
    ):
        """Network Latency Spike — agrega latencia artificial con `tc netem`."""
        iface = "eth0"
        result.add_event(f"Agregando {latency_ms}ms de latencia en {iface}")
        await self._apply_network_qdisc(
            client,
            container,
            ["qdisc", "replace", "dev", iface, "root", "netem", "delay", f"{latency_ms}ms"],
        )
        try:
            await asyncio.sleep(duration)
        finally:
            result.add_event("Revirtiendo latencia de red")
            await self._run_tc(client, container, ["qdisc", "del", "dev", iface, "root"])

    async def packet_loss(
        self,
        client: DockerClient,
        container: Container,
        result: ChaosResult,
        duration: int = DEFAULT_DURATION,
        loss_pct: float = 10.0,
        **_,
    ):
        """Packet Loss Injection — introduce pérdida de paquetes con `tc netem`."""
        iface = "eth0"
        result.add_event(f"Activando {loss_pct}% de pérdida de paquetes en {iface}")
        await self._apply_network_qdisc(
            client,
            container,
            ["qdisc", "replace", "dev", iface, "root", "netem", "loss", f"{loss_pct}%"],
        )
        try:
            await asyncio.sleep(duration)
        finally:
            result.add_event("Revirtiendo pérdida de paquetes")
            await self._run_tc(client, container, ["qdisc", "del", "dev", iface, "root"])

    async def bandwidth_limit(
        self,
        client: DockerClient,
        container: Container,
        result: ChaosResult,
        duration: int = DEFAULT_DURATION,
        rate_kbps: int = 512,
        **_,
    ):
        """Bandwidth Throttling — limita el ancho de banda con `tc tbf`."""
        iface = "eth0"
        result.add_event(f"Limitando ancho de banda a {rate_kbps} kbps en {iface}")
        await self._apply_network_qdisc(
            client,
            container,
            [
                "qdisc", "replace", "dev", iface, "root", "tbf",
                "rate", f"{rate_kbps}kbit", "burst", "32kbit", "latency", "400ms",
            ],
        )
        try:
            await asyncio.sleep(duration)
        finally:
            result.add_event("Revirtiendo límite de ancho de banda")
            await self._run_tc(client, container, ["qdisc", "del", "dev", iface, "root"])

    # ------------------------------------------------------------------
    # Escenarios de CPU / Memoria / Disco
    # ------------------------------------------------------------------

    async def cpu_stress(
        self,
        client: DockerClient,
        container: Container,
        result: ChaosResult,
        duration: int = DEFAULT_DURATION,
        workers: int = 2,
        **_,
    ):
        """CPU Saturation — genera contención de CPU con un helper limitado."""
        result.add_event(
            f"Iniciando stress de CPU con {workers} workers por {duration}s "
            "en un contenedor auxiliar."
        )
        await self._run_stress_ng(
            client,
            ["--cpu", str(workers)],
            duration,
            cpus=workers,
            memory="256m",
            pids_limit=workers + 1,
        )
        result.add_event("Stress de CPU finalizado")

    async def memory_stress(
        self,
        client: DockerClient,
        container: Container,
        result: ChaosResult,
        duration: int = DEFAULT_DURATION,
        vm_bytes: str = "256M",
        **_,
    ):
        """Memory Pressure — simula presión de memoria con un helper limitado."""
        result.add_event(f"Iniciando stress de memoria ({vm_bytes}) por {duration}s")
        memory_limit_mb = int(vm_bytes[:-1]) + 128
        await self._run_stress_ng(
            client,
            ["--vm", "1", "--vm-bytes", vm_bytes],
            duration,
            cpus=1,
            memory=f"{memory_limit_mb}m",
            pids_limit=2,
        )
        result.add_event("Stress de memoria finalizado")

    async def disk_io_limit(
        self,
        client: DockerClient,
        container: Container,
        result: ChaosResult,
        duration: int = DEFAULT_DURATION,
        **_,
    ):
        """Disk I/O Throttling — carga I/O temporal en un helper limitado."""
        result.add_event(f"Iniciando stress de I/O de disco por {duration}s")
        await self._run_stress_ng(
            client,
            ["--hdd", "1", "--temp-path", "/tmp"],
            duration,
            cpus=1,
            memory="256m",
            pids_limit=2,
            tmpfs=["/tmp:size=64m"],
        )
        result.add_event("Stress de I/O finalizado")

    # ------------------------------------------------------------------
    # Escenarios de ciclo de vida del contenedor
    # ------------------------------------------------------------------

    async def kill_container(
        self,
        client: DockerClient,
        container: Container,
        result: ChaosResult,
        duration: int = DEFAULT_DURATION,
        **_,
    ):
        """Kill Container — finaliza abruptamente el contenedor."""
        result.add_event(f"Terminando contenedor '{container.name}' con SIGKILL")
        client.kill(container, signal="SIGKILL")
        result.add_event("Contenedor terminado. Docker restart policy se encargará de reiniciarlo.")

        # Esperar a que Docker lo reinicie y reportar estado
        await asyncio.sleep(min(duration, 15))
        refreshed = self._inspect(client, container.id)
        status = refreshed.state.status if refreshed else "unknown"
        result.add_event(f"Estado del contenedor tras kill: {status}")

    async def restart_loop(
        self,
        client: DockerClient,
        container: Container,
        result: ChaosResult,
        duration: int = DEFAULT_DURATION,
        restarts: int = 3,
        **_,
    ):
        """Restart Loop — reinicia el contenedor varias veces."""
        restarts = min(restarts, 5)
        interval = max(duration // restarts, 5)
        for i in range(1, restarts + 1):
            result.add_event(f"Reinicio {i}/{restarts}")
            client.restart(container, time=3)
            refreshed = self._inspect(client, container.id)
            status = refreshed.state.status if refreshed else "unknown"
            result.add_event(f"Contenedor reiniciado. Estado: {status}")
            if i < restarts:
                await asyncio.sleep(interval)

    async def pause_container(
        self,
        client: DockerClient,
        container: Container,
        result: ChaosResult,
        duration: int = DEFAULT_DURATION,
        **_,
    ):
        """Freeze Container — pausa la ejecución con `docker pause`."""
        result.add_event(f"Pausando contenedor '{container.name}' por {duration}s")
        client.pause(container)
        try:
            await asyncio.sleep(duration)
        finally:
            result.add_event("Reanudando contenedor")
            client.unpause(container)
        refreshed = self._inspect(client, container.id)
        status = refreshed.state.status if refreshed else "unknown"
        result.add_event(f"Estado tras reanudar: {status}")

    async def dependency_latency(
        self,
        client: DockerClient,
        container: Container,
        result: ChaosResult,
        duration: int = DEFAULT_DURATION,
        dependency_name: Optional[str] = None,
        latency_ms: int = 500,
        **_,
    ):
        """Dependency Degradation — agrega latencia a otro servicio del mismo proyecto."""
        if not dependency_name:
            raise ValueError("dependency_name must identify another service in the app.")
        result.add_event(f"Degradando dependencia '{dependency_name}' con {latency_ms}ms de latencia")

        dep_containers = client.ps(
            filters={
                "label": [
                    f"com.docker.compose.project={self.project_name}",
                    f"com.docker.compose.service={dependency_name}",
                ],
                "status": "running",
            }
        )
        if not dep_containers:
            raise RuntimeError(
                f"Contenedor dependencia '{dependency_name}' no encontrado o no está corriendo."
            )
        dep_container = dep_containers[0]

        await self._apply_network_qdisc(
            client,
            dep_container,
            ["qdisc", "replace", "dev", "eth0", "root", "netem", "delay", f"{latency_ms}ms"],
        )
        result.add_event(f"Latencia aplicada en '{dep_container.name}'")
        try:
            await asyncio.sleep(duration)
        finally:
            await self._run_tc(client, dep_container, ["qdisc", "del", "dev", "eth0", "root"])
            result.add_event(f"Latencia revertida en '{dep_container.name}'")

    # ------------------------------------------------------------------
    # Helpers privados
    # ------------------------------------------------------------------

    async def _get_client(self) -> DockerClient:
        """Obtiene el cliente Compose usando get_docker_client(), igual que el resto del proyecto."""
        if self._client is None:
            self._client = await get_docker_client(self.project_name)
        return self._client

    def _get_container(self, client: DockerClient) -> Container:
        """Inspecciona por ID el contenedor que resolvió DockerResolver."""
        if self._container is not None:
            return self._container

        self._container = client.container.inspect(self.container_id)
        return self._container

    @staticmethod
    async def _run_stress_ng(
        client: DockerClient,
        arguments: list[str],
        duration: int,
        cpus: int,
        memory: str,
        pids_limit: int,
        tmpfs: Optional[list[str]] = None,
    ):
        helper = await asyncio.to_thread(
            client.run,
            STRESS_TOOLS_IMAGE,
            arguments + ["--timeout", f"{duration + 5}s"],
            detach=True,
            cpus=cpus,
            memory=memory,
            pids_limit=pids_limit,
            networks=["none"],
            tmpfs=tmpfs or [],
            remove=True,
        )
        try:
            await asyncio.sleep(duration)
        finally:
            try:
                await asyncio.to_thread(client.container.stop, helper, time=3)
            except NoSuchContainer:
                pass

    @staticmethod
    async def _run_tc(
        client: DockerClient,
        container: Container,
        arguments: list[str],
    ):
        """Run tc in a short-lived tools container sharing the target network namespace."""
        return await asyncio.to_thread(
            ChaosEngine._run_tc_blocking,
            client,
            container,
            arguments,
        )

    async def _apply_network_qdisc(
        self,
        client: DockerClient,
        container: Container,
        arguments: list[str],
    ):
        output = await self._run_tc(
            client,
            container,
            ["qdisc", "show", "dev", "eth0"],
        )
        root_qdiscs = [
            line.split()
            for line in output.splitlines()
            if "root" in line.split()
        ]
        if (
            len(root_qdiscs) != 1
            or len(root_qdiscs[0]) < 2
            or root_qdiscs[0][1] != "noqueue"
        ):
            current = "; ".join(" ".join(qdisc) for qdisc in root_qdiscs) or "unknown"
            raise RuntimeError(
                "Cannot safely apply network chaos: expected the default "
                f"'noqueue' root qdisc on eth0, found '{current}'."
            )
        return await self._run_tc(client, container, arguments)

    @staticmethod
    def _run_tc_blocking(
        client: DockerClient,
        container: Container,
        arguments: list[str],
    ):
        command = (
            client.docker_cmd
            + [
                "run",
                "--rm",
                "--network",
                f"container:{container.id}",
                "--cap-add",
                "NET_ADMIN",
                "--entrypoint",
                "tc",
                NETWORK_TOOLS_IMAGE,
            ]
            + arguments
        )
        completed = subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=180,
            check=False,
        )
        if completed.returncode:
            output = (completed.stderr or completed.stdout).strip()
            raise RuntimeError(
                f"Network chaos helper failed ({completed.returncode}): "
                f"{output or 'no output'}"
            )
        return completed.stdout

    @staticmethod
    def _exec(
        client: DockerClient,
        container: Container,
        cmd: str,
        detach: bool = False,
    ):
        """
        Ejecuta un comando dentro del contenedor usando client.execute().
        En python-on-whales la firma es: client.execute(container, command_list, detach=...).
        """
        command = cmd.split()
        logger.debug("[ChaosEngine] exec en %s: %s", container.name, cmd)
        try:
            result = client.execute(container, command, detach=detach)
            if not detach:
                logger.debug("[ChaosEngine] output: %s", result)
            return result
        except Exception as exc:
            logger.warning("[ChaosEngine] Comando falló en '%s': %s — %s", container.name, cmd, exc)
            raise

    @staticmethod
    def _inspect(client: DockerClient, container_id: str) -> Optional[Container]:
        """Re-inspecciona un contenedor para obtener su estado actualizado."""
        try:
            return client.container.inspect(container_id)
        except Exception:
            return None