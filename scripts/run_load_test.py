from __future__ import annotations

import argparse, json, math, statistics, time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import Request, urlopen


def percentile(values: list[float], p: float) -> float:
    return sorted(values)[max(0, math.ceil(len(values) * p) - 1)]


def keycloak_token(token_url: str) -> str:
    payload=urlencode({"grant_type":"password","client_id":"qa-client","client_secret":"qa-client-dev-secret","username":"ops-user","password":"Ops-demo-2026!","scope":"openid profile email"}).encode()
    return json.load(urlopen(Request(token_url,data=payload,headers={"content-type":"application/x-www-form-urlencoded"}),timeout=30))["access_token"]


def main() -> None:
    parser=argparse.ArgumentParser(description="Bounded HTTP load test for cache lookup")
    parser.add_argument("--base-url",default="http://localhost:8102");parser.add_argument("--requests",type=int,default=500);parser.add_argument("--concurrency",type=int,default=25);parser.add_argument("--output",default="reports/load_test_latest.json");parser.add_argument("--token-url",default="http://localhost:8180/realms/baseops/protocol/openid-connect/token");args=parser.parse_args()
    token=keycloak_token(args.token_url)
    def once(i:int)->tuple[int,float]:
        payload=json.dumps({"query":f"基站风扇告警处理流程 {i%10}","context":{"workspace_id":"demo","subject_scope":"forged"}}).encode();started=time.perf_counter();req=Request(args.base_url+"/api/v1/cache/lookup",data=payload,method="POST",headers={"authorization":f"Bearer {token}","content-type":"application/json"})
        try:
            with urlopen(req,timeout=60) as response:response.read();return response.status,(time.perf_counter()-started)*1000
        except Exception:return 0,(time.perf_counter()-started)*1000
    started=time.perf_counter()
    with ThreadPoolExecutor(max_workers=args.concurrency) as pool:rows=[future.result() for future in as_completed([pool.submit(once,i) for i in range(args.requests)])]
    elapsed=time.perf_counter()-started;lat=[r[1] for r in rows];report={"requests":args.requests,"concurrency":args.concurrency,"success":sum(200<=s<300 for s,_ in rows),"throughput_rps":round(args.requests/elapsed,3),"latency_ms":{"p50":round(statistics.median(lat),3),"p95":round(percentile(lat,.95),3),"p99":round(percentile(lat,.99),3),"max":round(max(lat),3)}}
    path=Path(args.output);path.parent.mkdir(parents=True,exist_ok=True);path.write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding="utf-8");print(json.dumps(report,ensure_ascii=False,indent=2))
    if report["success"]!=args.requests:raise SystemExit(1)


if __name__=="__main__":main()
