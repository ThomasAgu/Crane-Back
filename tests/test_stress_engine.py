import json
import subprocess
import sys
import unittest
from unittest.mock import patch

from api.services.scenarios.stress_engine import StressEngine, StressResult


class StressEngineTests(unittest.TestCase):
    def test_import_does_not_load_locust_into_the_api_process(self):
        check = (
            "import sys; "
            "import api.services.scenarios.stress_engine; "
            "assert 'locust' not in sys.modules"
        )
        completed = subprocess.run(
            [sys.executable, "-c", check],
            capture_output=True,
            text=True,
            check=False,
        )

        self.assertEqual(completed.returncode, 0, completed.stderr)

    def test_locust_metrics_are_merged_from_worker_response(self):
        metrics = {
            "total_requests": 5,
            "failed_requests": 1,
            "avg_response_time_ms": 12.5,
            "max_response_time_ms": 25,
            "requests_per_second": 2.5,
            "p95_response_time_ms": 20,
            "p99_response_time_ms": 24,
            "per_endpoint_stats": [
                {
                    "endpoint": "/",
                    "requests": 5,
                    "failures": 1,
                    "avg_ms": 12.5,
                    "p95_ms": 20,
                }
            ],
        }
        completed = subprocess.CompletedProcess(
            args=[],
            returncode=0,
            stdout=json.dumps(metrics),
            stderr="",
        )
        result = StressResult("spike", "http://localhost")
        engine = StressEngine(
            "http://localhost",
            host_header="demo-api.docker.localhost",
        )

        with patch("api.services.scenarios.stress_engine.subprocess.run", return_value=completed) as run:
            engine._locust_blocking(
                result,
                "get",
                users=2,
                spawn_rate=2,
                duration=5,
                accumulate=False,
                endpoint="/",
                payload_kb=1,
            )

        self.assertEqual(result.total_requests, 5)
        self.assertEqual(result.error_rate_pct, 20)
        self.assertEqual(result.per_endpoint_stats[0]["endpoint"], "/")
        worker_request = json.loads(run.call_args.kwargs["input"])
        self.assertEqual(worker_request["user_type"], "get")
        self.assertEqual(
            worker_request["host_header"],
            "demo-api.docker.localhost",
        )


if __name__ == "__main__":
    unittest.main()
