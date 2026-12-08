"""Measure queue submission separately from successful task completion."""

import os
from time import monotonic, time
from uuid import uuid4

from gevent import sleep
from locust import HttpUser, task


class Text2SQLUser(HttpUser):
    @task
    def submit_and_wait(self):
        started = monotonic()
        started_at = time()
        with self.client.post(
            "/api/tasks", name="/api/tasks", catch_response=True, timeout=5,
            json={"question": "订单总数是多少？", "idempotency_key": uuid4().hex},
        ) as response:
            if response.status_code != 202:
                response.failure(f"expected 202, got {response.status_code}")
                return
            task_id = response.json().get("task_id")
            if not task_id:
                response.failure("missing task_id")
                return

        deadline = started + float(os.getenv("LOAD_TASK_TIMEOUT", "120"))
        error = TimeoutError("task completion timed out")
        while monotonic() < deadline:
            sleep(0.10)
            result = self.client.get(f"/api/tasks/{task_id}", name="/api/tasks/{task_id}", timeout=5)
            if result.status_code != 200:
                error = RuntimeError(f"task status returned {result.status_code}")
                break
            task = result.json()
            if task["status"] == "SUCCEEDED" and isinstance(task.get("result"), dict):
                error = None
                break
            if task["status"] in {"FAILED", "INTERRUPTED"}:
                error = RuntimeError((task.get("error") or {}).get("code", task["status"]))
                break

        self.environment.events.request.fire(
            request_type="TASK", name="submit to terminal", start_time=started_at,
            response_time=(monotonic() - started) * 1000, response_length=0,
            exception=error, context={},
        )
