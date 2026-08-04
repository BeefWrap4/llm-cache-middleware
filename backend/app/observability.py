from __future__ import annotations

import json
import threading
import time
from collections import Counter


class HttpObservability:
    def __init__(self, service: str) -> None:
        self.service = service
        self.lock = threading.Lock()
        self.requests: Counter[int] = Counter()
        self.duration_seconds = 0.0

    def started(self) -> float:
        return time.perf_counter()

    def observe(self, *, method: str, path: str, status: int, started: float, trace_id: str, request_id: str) -> None:
        duration = time.perf_counter() - started
        with self.lock:
            self.requests[status] += 1
            self.duration_seconds += duration
        print(json.dumps({"event": "http_request", "service": self.service, "method": method, "path": path, "status": status, "duration_ms": round(duration * 1000, 3), "trace_id": trace_id, "request_id": request_id}, separators=(",", ":")), flush=True)

    def prometheus(self) -> str:
        with self.lock:
            requests = dict(self.requests)
            duration = self.duration_seconds
        total = sum(requests.values())
        errors = sum(count for status, count in requests.items() if status >= 500)
        labels = f'service="{self.service}"'
        lines = [
            "# TYPE baseops_http_requests_total counter",
            f"baseops_http_requests_total{{{labels}}} {total}",
            "# TYPE baseops_http_errors_total counter",
            f"baseops_http_errors_total{{{labels}}} {errors}",
            "# TYPE baseops_http_request_duration_seconds_sum counter",
            f"baseops_http_request_duration_seconds_sum{{{labels}}} {duration:.6f}",
            "# TYPE baseops_http_request_duration_seconds_count counter",
            f"baseops_http_request_duration_seconds_count{{{labels}}} {total}",
        ]
        return "\n".join(lines) + "\n"
