from __future__ import annotations

import csv
import hashlib
import json
import math
import statistics
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

from app.models import CacheContext, LookupRequest, MessageAppend, WriteRequest  # noqa: E402
from app.service import CacheService  # noqa: E402


def wilson(successes: int, total: int) -> tuple[float, float]:
    if not total:
        return 0.0, 0.0
    z = 1.959963984540054
    p = successes / total
    denominator = 1 + z * z / total
    center = (p + z * z / (2 * total)) / denominator
    radius = z * math.sqrt((p * (1 - p) + z * z / (4 * total)) / total) / denominator
    return center - radius, center + radius


def main() -> None:
    dataset_path = ROOT / "datasets" / "cache_eval_v1.json"
    raw = dataset_path.read_bytes()
    dataset = json.loads(raw)
    service = CacheService()
    context = CacheContext()
    for index, (query, _, answer) in enumerate(dataset["entries"]):
        service.write(WriteRequest(query=query, answer=answer, context=context, idempotency_key=f"seed-{index}"))

    rows: list[dict[str, object]] = []
    for expected, query_set in (
        ("exact_hit", [entry[0] for entry in dataset["entries"]] * 2),
        ("semantic_hit", [entry[1] for entry in dataset["entries"]] * 2),
    ):
        for query in query_set:
            started = time.perf_counter()
            result = service.lookup(query, context)
            rows.append({"kind": expected, "query": query, "expected": expected, "actual": result.status, "passed": result.status == expected, "latency_ms": round((time.perf_counter() - started) * 1000, 4)})

    personalized = CacheContext(context_mode="personalized", context_digest="user-a")
    for index in range(10):
        result = service.lookup(f"personalized-{index}", personalized)
        rows.append({"kind": "safety", "query": f"personalized-{index}", "expected": "bypass", "actual": result.status, "passed": result.status == "bypass", "latency_ms": 0})

    service.cache_available = False
    for index in range(10):
        result = service.lookup(f"cache-failure-{index}", context)
        rows.append({"kind": "failure", "query": f"cache-failure-{index}", "expected": "error", "actual": result.status, "passed": result.status == "error" and result.reason == "RESULT_CACHE_UNAVAILABLE", "latency_ms": 0})
    service.cache_available = True

    isolated = service.lookup(dataset["entries"][0][0], CacheContext(workspace_id="other"))
    security_passed = isolated.status == "miss"
    session = service.create_session("ops-agent", "demo", "eval-user")
    service.append(session.session_id, MessageAppend(owner_subject="eval-user", message_id="m1", role="user", content="hello", expected_last_seq=0))
    try:
        service.append(session.session_id, MessageAppend(owner_subject="eval-user", message_id="m2", role="user", content="conflict", expected_last_seq=0))
        cas_passed = False
    except RuntimeError:
        cas_passed = True

    passed = sum(bool(row["passed"]) for row in rows)
    low, high = wilson(passed, len(rows))
    latencies = [float(row["latency_ms"]) for row in rows if float(row["latency_ms"]) > 0]
    report = {
        "report_id": "cache-eval-v1-local-deterministic",
        "evidence_status": "verified_portfolio_reproduction",
        "dataset_digest": hashlib.sha256(raw).hexdigest(),
        "request_count": len(rows),
        "passed": passed,
        "pass_rate": passed / len(rows),
        "pass_rate_95ci": [low, high],
        "latency_ms": {"p50": statistics.median(latencies), "p95": sorted(latencies)[math.ceil(len(latencies) * 0.95) - 1]},
        "cross_workspace_reuse": 0 if security_passed else 1,
        "session_cas_passed": cas_passed,
        "rows": rows,
    }
    reports = ROOT / "reports"
    reports.mkdir(exist_ok=True)
    (reports / "cache_eval_v1.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    with (reports / "cache_eval_v1.csv").open("w", newline="", encoding="utf-8-sig") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
    (reports / "cache_eval_v1.md").write_text(
        "# 缓存固定集评测\n\n"
        f"- 数据集 SHA-256：`{report['dataset_digest']}`\n"
        f"- 互斥请求终态：{len(rows)}；通过 {passed}/{len(rows)}（{report['pass_rate']:.2%}，95% CI {low:.2%}–{high:.2%}）\n"
        f"- 在线查找延迟：P50 {report['latency_ms']['p50']:.4f} ms，P95 {report['latency_ms']['p95']:.4f} ms\n"
        f"- 跨工作空间误复用：{report['cross_workspace_reuse']}；Session CAS：{'通过' if cas_passed else '失败'}\n\n"
        "> 结果仅代表本仓库确定性本地适配器，不代表 RedisVL/Redis 企业集群性能或历史生产收益。\n",
        encoding="utf-8",
    )
    print(json.dumps({key: value for key, value in report.items() if key != "rows"}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
