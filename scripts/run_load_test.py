from __future__ import annotations

import argparse
import json
import math
import statistics
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen


def percentile(values: list[float], ratio: float) -> float:
    return sorted(values)[max(0, math.ceil(len(values) * ratio) - 1)]


def keycloak_token(token_url: str) -> str:
    payload = urlencode(
        {
            "grant_type": "password",
            "client_id": "qa-client",
            "client_secret": "qa-client-dev-secret",
            "username": "ops-user",
            "password": "Ops-demo-2026!",
            "scope": "openid profile email",
        }
    ).encode()
    request = Request(
        token_url,
        data=payload,
        headers={"content-type": "application/x-www-form-urlencoded"},
    )
    return json.load(urlopen(request, timeout=30))["access_token"]


def main() -> None:
    parser = argparse.ArgumentParser(description="Bounded HTTP load test for cache lookup")
    parser.add_argument("--base-url", default="http://localhost:8102")
    parser.add_argument("--requests", type=int, default=500)
    parser.add_argument("--concurrency", type=int, default=25)
    parser.add_argument("--warmup-requests", type=int, default=10)
    parser.add_argument("--output", default="reports/load_test_latest.json")
    parser.add_argument(
        "--token-url",
        default="http://localhost:8180/realms/baseops/protocol/openid-connect/token",
    )
    parser.add_argument("--max-error-rate", type=float, default=0.0)
    parser.add_argument("--max-p95-ms", type=float)
    parser.add_argument("--min-throughput-rps", type=float)
    args = parser.parse_args()
    if args.requests < 1 or args.concurrency < 1 or args.warmup_requests < 0:
        parser.error("requests/concurrency must be positive and warmup-requests non-negative")

    token = keycloak_token(args.token_url)

    def once(index: int) -> tuple[int, float]:
        payload = json.dumps(
            {
                "query": f"基站风扇告警处理流程 {index % 10}",
                "context": {"workspace_id": "demo", "subject_scope": "forged"},
            },
            ensure_ascii=False,
        ).encode("utf-8")
        started = time.perf_counter()
        request = Request(
            args.base_url + "/api/v1/cache/lookup",
            data=payload,
            method="POST",
            headers={
                "authorization": f"Bearer {token}",
                "content-type": "application/json; charset=utf-8",
            },
        )
        try:
            with urlopen(request, timeout=60) as response:
                response.read()
                return response.status, (time.perf_counter() - started) * 1000
        except HTTPError as error:
            return error.code, (time.perf_counter() - started) * 1000
        except Exception:
            return 0, (time.perf_counter() - started) * 1000

    warmup_rows = [once(index) for index in range(args.warmup_requests)]
    warmup_success = sum(200 <= status < 300 for status, _ in warmup_rows)
    started = time.perf_counter()
    with ThreadPoolExecutor(max_workers=args.concurrency) as pool:
        rows = [
            future.result()
            for future in as_completed(
                [pool.submit(once, index) for index in range(args.requests)]
            )
        ]
    elapsed = time.perf_counter() - started
    latencies = [latency for _, latency in rows]
    success = sum(200 <= status < 300 for status, _ in rows)
    throughput = args.requests / elapsed
    p95 = percentile(latencies, 0.95)
    error_rate = (args.requests - success) / args.requests
    checks = {
        "warmup": warmup_success == args.warmup_requests,
        "error_rate": error_rate <= args.max_error_rate,
        "p95_latency": args.max_p95_ms is None or p95 <= args.max_p95_ms,
        "throughput": args.min_throughput_rps is None
        or throughput >= args.min_throughput_rps,
    }
    report = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "environment": "single-host-docker-compose",
        "scope": "local reproduction evidence; not a production SLO",
        "target": "POST /api/v1/cache/lookup",
        "warmup": {"requests": args.warmup_requests, "success": warmup_success},
        "requests": args.requests,
        "concurrency": args.concurrency,
        "success": success,
        "error_rate": round(error_rate, 6),
        "duration_s": round(elapsed, 3),
        "throughput_rps": round(throughput, 3),
        "latency_ms": {
            "p50": round(statistics.median(latencies), 3),
            "p95": round(p95, 3),
            "p99": round(percentile(latencies, 0.99), 3),
            "max": round(max(latencies), 3),
        },
        "thresholds": {
            "max_error_rate": args.max_error_rate,
            "max_p95_ms": args.max_p95_ms,
            "min_throughput_rps": args.min_throughput_rps,
        },
        "checks": checks,
        "passed": all(checks.values()),
    }
    path = Path(args.output)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2))
    if not report["passed"]:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
