"""Queries container metrics from Prometheus for application reports."""
import asyncio
import math
from datetime import datetime
from typing import Any, Dict, List

import httpx
from fastapi import HTTPException

from api.config.constants import PROMETHEUS_QUERY_TIMEOUT_SECONDS, PROMETHEUS_URL


METRIC_QUERIES = {
    "cpu_percentage": (
        "rate(container_cpu_usage_seconds_total{{{filters}}}[1m]) * 100"
    ),
    "memory_used": "container_memory_working_set_bytes{{{filters}}}",
    "memory_limit": "container_spec_memory_limit_bytes{{{filters}}}",
    "net_upload": "container_network_transmit_bytes_total{{{filters}}}",
    "net_download": "container_network_receive_bytes_total{{{filters}}}",
    "block_read": "container_fs_reads_bytes_total{{{filters}}}",
    "block_write": "container_fs_writes_bytes_total{{{filters}}}",
}

CONTAINER_LABELS = "name, id, container_label_crane_service"
BYTES_PER_MEGABYTE = 1024 * 1024
MAX_DATA_POINTS = 1000


def _step_seconds(hours: int) -> int:
    return max(60, math.ceil((hours * 60) / MAX_DATA_POINTS) * 60)


def _query_expression(metric: str, app_id: int) -> str:
    filters = (
        f'container_label_crane_app_id="{app_id}",'
        'name!="",image!=""'
    )
    expression = METRIC_QUERIES[metric].format(filters=filters)
    return f"sum by ({CONTAINER_LABELS}) ({expression})"


def _build_report(
    app_id: int,
    time_range: str,
    query_results: Dict[str, List[Dict[str, Any]]],
) -> Dict[str, Any]:
    points: Dict[tuple[str, int], Dict[str, Any]] = {}
    for metric_name, series_list in query_results.items():
        for series in series_list:
            labels = series.get("metric", {})
            raw_container_name = labels.get("name")
            if not isinstance(raw_container_name, str) or not raw_container_name:
                continue
            container_name = raw_container_name.lstrip("/")
            if not container_name:
                continue

            service_name = str(
                labels.get("container_label_crane_service") or container_name
            )
            container_id = str(labels.get("id") or "")
            for timestamp, raw_value in series.get("values", []):
                try:
                    timestamp_seconds = int(float(timestamp))
                    value = float(raw_value)
                except (TypeError, ValueError, OverflowError) as exc:
                    raise HTTPException(
                        status_code=503,
                        detail="Prometheus returned invalid metric samples",
                    ) from exc
                key = (container_name, timestamp_seconds)
                point = points.setdefault(
                    key,
                    {
                        "timestamp": datetime.fromtimestamp(
                            timestamp_seconds
                        ).isoformat(),
                        "container": service_name,
                        "container_id": container_id,
                        "container_name": container_name,
                        "cpu_percentage": 0.0,
                        "memory_percentage": 0.0,
                        "memory_used_mb": 0.0,
                        "memory_limit_mb": 0.0,
                        "net_upload_mb": 0.0,
                        "net_download_mb": 0.0,
                        "block_read_mb": 0.0,
                        "block_write_mb": 0.0,
                    },
                )
                if not math.isfinite(value):
                    continue

                if metric_name == "cpu_percentage":
                    point["cpu_percentage"] = value
                elif metric_name == "memory_used":
                    point["memory_used_mb"] = round(
                        value / BYTES_PER_MEGABYTE, 2
                    )
                elif metric_name == "memory_limit":
                    point["memory_limit_mb"] = round(
                        value / BYTES_PER_MEGABYTE, 2
                    )
                elif metric_name == "net_upload":
                    point["net_upload_mb"] = round(
                        value / BYTES_PER_MEGABYTE, 2
                    )
                elif metric_name == "net_download":
                    point["net_download_mb"] = round(
                        value / BYTES_PER_MEGABYTE, 2
                    )
                elif metric_name == "block_read":
                    point["block_read_mb"] = round(
                        value / BYTES_PER_MEGABYTE, 2
                    )
                elif metric_name == "block_write":
                    point["block_write_mb"] = round(
                        value / BYTES_PER_MEGABYTE, 2
                    )

    data_points = sorted(
        points.values(),
        key=lambda point: point["timestamp"],
        reverse=True,
    )
    if not data_points:
        return {
            "app_id": app_id,
            "time_range": time_range,
            "data_points": [],
            "summary": None,
        }

    summary = {}
    grouped_points = {}
    for point in data_points:
        grouped_points.setdefault(point["container_name"], []).append(point)

    for container_name, container_points in grouped_points.items():
        cpu_values = [point["cpu_percentage"] for point in container_points]
        memory_values = [
            point["memory_used_mb"] / point["memory_limit_mb"] * 100
            if point["memory_limit_mb"] > 0
            else 0.0
            for point in container_points
        ]
        for point, memory_percentage in zip(container_points, memory_values):
            point["memory_percentage"] = memory_percentage
        summary[container_name] = {
            "avg_cpu": round(sum(cpu_values) / len(cpu_values), 2),
            "max_cpu": round(max(cpu_values), 2),
            "min_cpu": round(min(cpu_values), 2),
            "avg_memory": round(sum(memory_values) / len(memory_values), 2),
            "max_memory": round(max(memory_values), 2),
            "min_memory": round(min(memory_values), 2),
        }

    return {
        "app_id": app_id,
        "time_range": time_range,
        "generated_at": datetime.now().isoformat(),
        "data_points": data_points,
        "summary": summary,
    }


async def get_container_stats_report(
    app_id: int,
    time_range: str,
    hours: int,
) -> Dict[str, Any]:
    """Fetch a bounded range of per-container metrics from Prometheus."""
    end = datetime.now().timestamp()
    start = end - hours * 60 * 60
    step = _step_seconds(hours)
    timeout = httpx.Timeout(PROMETHEUS_QUERY_TIMEOUT_SECONDS)

    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            responses = await asyncio.gather(
                *(
                    client.get(
                        f"{PROMETHEUS_URL}/api/v1/query_range",
                        params={
                            "query": _query_expression(metric, app_id),
                            "start": start,
                            "end": end,
                            "step": f"{step}s",
                        },
                    )
                    for metric in METRIC_QUERIES
                )
            )
    except httpx.HTTPError as exc:
        raise HTTPException(
            status_code=503,
            detail="Prometheus metrics are unavailable",
        ) from exc

    query_results = {}
    for metric, response in zip(METRIC_QUERIES, responses):
        try:
            response.raise_for_status()
            payload = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise HTTPException(
                status_code=503,
                detail="Prometheus metrics are unavailable",
            ) from exc

        if (
            not isinstance(payload, dict)
            or payload.get("status") != "success"
            or not isinstance(payload.get("data"), dict)
            or not isinstance(payload["data"].get("result"), list)
        ):
            raise HTTPException(
                status_code=503,
                detail="Prometheus returned an invalid metrics response",
            )
        if any(
            not isinstance(series, dict)
            or not isinstance(series.get("metric"), dict)
            or not isinstance(series.get("values"), list)
            or any(
                not isinstance(sample, list) or len(sample) != 2
                for sample in series.get("values", [])
            )
            for series in payload["data"]["result"]
        ):
            raise HTTPException(
                status_code=503,
                detail="Prometheus returned an invalid metrics response",
            )
        query_results[metric] = payload["data"]["result"]

    return _build_report(app_id, time_range, query_results)
