"""Export labeled container statistics from the Docker Engine API to Prometheus."""
import logging
import os
import time
from typing import Any, Dict, Tuple

import docker
from docker.errors import APIError, DockerException, NotFound
from prometheus_client import Counter, Gauge, start_http_server


logger = logging.getLogger("docker-metrics-exporter")
SCRAPE_INTERVAL_SECONDS = float(os.getenv("DOCKER_METRICS_INTERVAL_SECONDS", "10"))
EXPORTER_PORT = int(os.getenv("DOCKER_METRICS_PORT", "9105"))
LABEL_NAMES = (
    "container_label_crane_app_id",
    "container_label_crane_service",
    "name",
    "id",
    "image",
)

CPU_USAGE = Counter(
    "container_cpu_usage_seconds",
    "Cumulative CPU time used by the container in seconds.",
    LABEL_NAMES,
)
MEMORY_USAGE = Gauge(
    "container_memory_working_set_bytes",
    "Container memory usage excluding inactive file cache.",
    LABEL_NAMES,
)
MEMORY_LIMIT = Gauge(
    "container_spec_memory_limit_bytes",
    "Container memory limit in bytes.",
    LABEL_NAMES,
)
NETWORK_TRANSMIT = Counter(
    "container_network_transmit_bytes",
    "Cumulative bytes transmitted by the container.",
    LABEL_NAMES,
)
NETWORK_RECEIVE = Counter(
    "container_network_receive_bytes",
    "Cumulative bytes received by the container.",
    LABEL_NAMES,
)
FS_READS = Counter(
    "container_fs_reads_bytes",
    "Cumulative bytes read by the container.",
    LABEL_NAMES,
)
FS_WRITES = Counter(
    "container_fs_writes_bytes",
    "Cumulative bytes written by the container.",
    LABEL_NAMES,
)
CONTAINER_UP = Gauge(
    "container_up",
    "Whether a labeled app container is running.",
    LABEL_NAMES,
)
CONTAINER_RESTART_COUNT = Gauge(
    "container_restart_count",
    "Number of times the container has restarted.",
    LABEL_NAMES,
)

COUNTER_METRICS = (
    CPU_USAGE,
    NETWORK_TRANSMIT,
    NETWORK_RECEIVE,
    FS_READS,
    FS_WRITES,
)
last_counter_values: Dict[Tuple[str, str], float] = {}
active_label_values: set[Tuple[str, ...]] = set()


def _sum_network_bytes(networks: Dict[str, Any], key: str) -> float:
    return sum(
        float(network.get(key, 0) or 0)
        for network in networks.values()
        if isinstance(network, dict)
    )


def _block_io_bytes(blkio_stats: Dict[str, Any], operation: str) -> float:
    entries = blkio_stats.get("io_service_bytes_recursive") or []
    return sum(
        float(entry.get("value", 0) or 0)
        for entry in entries
        if isinstance(entry, dict)
        and str(entry.get("op", "")).lower() == operation.lower()
    )


def extract_container_stats(stats: Dict[str, Any]) -> Dict[str, float]:
    """Convert one Docker Engine stats response into report metric values."""
    cpu_stats = stats.get("cpu_stats") or {}
    cpu_usage = cpu_stats.get("cpu_usage") or {}
    cpu_seconds = float(cpu_usage.get("total_usage", 0) or 0) / 1_000_000_000

    memory_stats = stats.get("memory_stats") or {}
    memory_details = memory_stats.get("stats") or {}
    inactive_file = memory_details.get(
        "inactive_file",
        memory_details.get("total_inactive_file", 0),
    )
    memory_used = max(
        0.0,
        float(memory_stats.get("usage", 0) or 0) - float(inactive_file or 0),
    )

    return {
        "cpu_seconds": cpu_seconds,
        "memory_used": memory_used,
        "memory_limit": float(memory_stats.get("limit", 0) or 0),
        "net_upload": _sum_network_bytes(
            stats.get("networks") or {},
            "tx_bytes",
        ),
        "net_download": _sum_network_bytes(
            stats.get("networks") or {},
            "rx_bytes",
        ),
        "block_read": _block_io_bytes(
            stats.get("blkio_stats") or {},
            "read",
        ),
        "block_write": _block_io_bytes(
            stats.get("blkio_stats") or {},
            "write",
        ),
    }


def _increment_counter(
    metric: Counter,
    metric_name: str,
    container_id: str,
    label_values: Tuple[str, ...],
    current_value: float,
) -> None:
    key = (metric_name, container_id)
    previous_value = last_counter_values.get(key)
    increment = current_value if previous_value is None else current_value - previous_value
    if increment < 0:
        increment = current_value
    if increment > 0:
        metric.labels(*label_values).inc(increment)
    last_counter_values[key] = current_value


def _remove_container_metrics(label_values: Tuple[str, ...]) -> None:
    _remove_resource_metrics(label_values)
    _remove_metric_series(CONTAINER_UP, label_values)
    _remove_metric_series(CONTAINER_RESTART_COUNT, label_values)
    active_label_values.discard(label_values)


def _remove_resource_metrics(label_values: Tuple[str, ...]) -> None:
    for metric in COUNTER_METRICS:
        _remove_metric_series(metric, label_values)
    _remove_metric_series(MEMORY_USAGE, label_values)
    _remove_metric_series(MEMORY_LIMIT, label_values)
    container_id = label_values[3].removeprefix("/docker/")
    for key in list(last_counter_values):
        if key[1] == container_id:
            del last_counter_values[key]


def _remove_metric_series(metric: Any, label_values: Tuple[str, ...]) -> None:
    try:
        metric.remove(*label_values)
    except KeyError:
        pass


def collect_container_metrics(client: Any) -> None:
    """Read labeled app containers from Docker and update Prometheus metrics."""
    seen_label_values = set()
    try:
        containers = client.containers.list(
            all=True,
            filters={"label": "crane_app_id"},
        )
    except DockerException:
        logger.exception("Could not list labeled app containers from Docker")
        raise

    for container in containers:
        labels = container.labels
        app_id = labels.get("crane_app_id")
        service = labels.get("crane_service")
        if not app_id or not service:
            logger.warning(
                "Skipping container %s: missing CRANE app/service labels",
                container.name,
            )
            continue

        container_id = str(container.id)
        try:
            container.reload()
        except (APIError, DockerException, NotFound):
            logger.exception(
                "Could not inspect container %s (%s)",
                container.name,
                container_id,
            )
            continue

        image = str(container.attrs.get("Config", {}).get("Image", ""))
        try:
            restart_count = int(container.attrs["RestartCount"])
        except (KeyError, TypeError, ValueError):
            logger.exception(
                "Docker inspect did not return a valid restart count for %s (%s)",
                container.name,
                container_id,
            )
            continue
        label_values = (
            str(app_id),
            str(service),
            str(container.name),
            f"/docker/{container_id}",
            image,
        )
        seen_label_values.add(label_values)
        CONTAINER_RESTART_COUNT.labels(*label_values).set(restart_count)
        status = (
            container.attrs.get("State", {}).get("Status")
            or container.status
        )
        is_running = status == "running"
        CONTAINER_UP.labels(*label_values).set(1 if is_running else 0)
        if not is_running:
            _remove_resource_metrics(label_values)
            continue

        try:
            stats = container.stats(stream=False)
            values = extract_container_stats(stats)
        except (APIError, DockerException, NotFound, KeyError, TypeError, ValueError):
            logger.exception(
                "Could not collect stats for container %s (%s)",
                container.name,
                container_id,
            )
            continue

        _increment_counter(
            CPU_USAGE,
            "cpu",
            container_id,
            label_values,
            values["cpu_seconds"],
        )
        _increment_counter(
            NETWORK_TRANSMIT,
            "network_transmit",
            container_id,
            label_values,
            values["net_upload"],
        )
        _increment_counter(
            NETWORK_RECEIVE,
            "network_receive",
            container_id,
            label_values,
            values["net_download"],
        )
        _increment_counter(
            FS_READS,
            "fs_reads",
            container_id,
            label_values,
            values["block_read"],
        )
        _increment_counter(
            FS_WRITES,
            "fs_writes",
            container_id,
            label_values,
            values["block_write"],
        )
        MEMORY_USAGE.labels(*label_values).set(values["memory_used"])
        MEMORY_LIMIT.labels(*label_values).set(values["memory_limit"])

    for stale_label_values in active_label_values - seen_label_values:
        _remove_container_metrics(stale_label_values)
    active_label_values.update(seen_label_values)


def main() -> None:
    logging.basicConfig(
        level=os.getenv("LOG_LEVEL", "INFO"),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    client = docker.from_env()
    client.ping()
    start_http_server(EXPORTER_PORT, addr="0.0.0.0")
    logger.info(
        "Docker metrics exporter listening on :%s, polling every %ss",
        EXPORTER_PORT,
        SCRAPE_INTERVAL_SECONDS,
    )

    while True:
        started_at = time.monotonic()
        try:
            collect_container_metrics(client)
        except DockerException:
            logger.exception("Docker metrics collection failed")
        delay = max(0.0, SCRAPE_INTERVAL_SECONDS - (time.monotonic() - started_at))
        time.sleep(delay)


if __name__ == "__main__":
    main()
