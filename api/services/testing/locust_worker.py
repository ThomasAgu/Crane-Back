"""Run one headless Locust scenario in an isolated process."""

import json
import sys
import time

from locust import HttpUser, between, constant, task
from locust.env import Environment


class _TargetHttpUser(HttpUser):
    host_header = None

    def on_start(self):
        if self.host_header:
            self.client.headers["Host"] = self.host_header


class _GetUser(_TargetHttpUser):
    wait_time = between(0.5, 1.5)

    @task
    def index(self):
        self.client.get("/")


class _CpuUser(_TargetHttpUser):
    wait_time = constant(0.1)
    endpoint = "/cpu"

    @task
    def cpu_task(self):
        self.client.get(self.endpoint)


class _IoUser(_TargetHttpUser):
    wait_time = constant(0.2)
    endpoint = "/io"

    @task
    def io_task(self):
        self.client.get(self.endpoint)


class _LargePayloadUser(_TargetHttpUser):
    wait_time = between(1, 2)
    payload_kb = 256

    @task
    def post_large(self):
        data = "x" * (self.payload_kb * 1024)
        self.client.post(
            "/",
            data=data,
            headers={"Content-Type": "text/plain"},
        )


def _create_user_class(
    user_type: str,
    endpoint: str,
    payload_kb: int,
    host_header: str | None,
):
    user_attributes = {"host_header": host_header}
    if user_type == "get":
        return type("ConfiguredGetUser", (_GetUser,), user_attributes)
    if user_type == "cpu":
        return type(
            "ConfiguredCpuUser",
            (_CpuUser,),
            {**user_attributes, "endpoint": endpoint},
        )
    if user_type == "io":
        return type(
            "ConfiguredIoUser",
            (_IoUser,),
            {**user_attributes, "endpoint": endpoint},
        )
    if user_type == "large_payload":
        return type(
            "ConfiguredLargePayloadUser",
            (_LargePayloadUser,),
            {**user_attributes, "payload_kb": payload_kb},
        )
    raise ValueError(f"Unknown Locust user type: {user_type}")


def run_worker(configuration: dict) -> dict:
    user_class = _create_user_class(
        configuration["user_type"],
        configuration["endpoint"],
        configuration["payload_kb"],
        configuration.get("host_header"),
    )
    environment = Environment(
        user_classes=[user_class],
        host=configuration["host"],
    )
    environment.create_local_runner()
    runner = environment.runner
    runner.start(
        user_count=configuration["users"],
        spawn_rate=configuration["spawn_rate"],
    )
    try:
        time.sleep(configuration["duration"])
    finally:
        runner.quit()

    total = runner.stats.total
    return {
        "total_requests": total.num_requests,
        "failed_requests": total.num_failures,
        "avg_response_time_ms": round(total.avg_response_time, 2),
        "max_response_time_ms": round(total.max_response_time, 2),
        "requests_per_second": round(total.current_rps, 2),
        "p95_response_time_ms": round(
            total.get_response_time_percentile(0.95) or 0,
            2,
        ),
        "p99_response_time_ms": round(
            total.get_response_time_percentile(0.99) or 0,
            2,
        ),
        "per_endpoint_stats": [
            {
                "endpoint": entry.name,
                "requests": entry.num_requests,
                "failures": entry.num_failures,
                "avg_ms": round(entry.avg_response_time, 2),
                "p95_ms": round(
                    entry.get_response_time_percentile(0.95) or 0,
                    2,
                ),
            }
            for entry in runner.stats.entries.values()
        ],
    }


def main() -> None:
    configuration = json.load(sys.stdin)
    print(json.dumps(run_worker(configuration)))


if __name__ == "__main__":
    main()
