"""Local spike/ramp load test for POST /v1/query (Python equivalent of load_test.js).

    python eval/load_test.py --base-url http://localhost:8010 --start 10 --end 50 --steps 5 --step-seconds 10

Concurrency ramps linearly from --start to --end over --steps stages. Each virtual user
loops: send a query, stream the SSE response, record TTFT (first `token` event) and full
duration. HTTP 429 counts as graceful rate limiting, not an error. Exit 1 if thresholds fail.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from run_eval import SSEParser, percentile  # noqa: E402

QUERIES = [
    "What is the minimum balance for a savings account?",
    "What are the fixed deposit interest rates for senior citizens?",
    "What is the annual fee of the credit card?",
    "home loan ki byaj dar kya hai?",
    "बचत खाते में न्यूनतम बैलेंस कितना है?",
    "Compare the savings account and the salary account",
    "What are the NEFT charges?",
    "How can I block my debit card?",
]


class Stats:
    def __init__(self) -> None:
        self.ttft: list[float] = []
        self.duration: list[float] = []
        self.ok = self.rate_limited = self.errors = 0
        self.error_samples: list[str] = []


async def one_request(client, base: str, vu: int, it: int, st: Stats) -> None:
    payload = {"session_id": f"load-{vu}-{it}", "query": QUERIES[(vu + it) % len(QUERIES)],
               "language_pref": "auto", "history": []}
    t0 = time.perf_counter()
    ttft = None
    done = errored = False
    try:
        async with client.stream("POST", f"{base}/v1/query", json=payload) as r:
            if r.status_code == 429:
                await r.aread()
                st.rate_limited += 1
                return
            if r.status_code != 200:
                st.errors += 1
                st.error_samples.append(f"HTTP {r.status_code}")
                return
            def _consume(events: list[tuple[str, dict | str]]) -> None:
                nonlocal ttft, done, errored
                for name, _ in events:
                    if name == "token" and ttft is None:
                        ttft = (time.perf_counter() - t0) * 1000
                    done |= name == "done"
                    errored |= name == "error"

            p = SSEParser()
            async for chunk in r.aiter_text():
                _consume(p.feed(chunk))
            _consume(p.flush())
    except Exception as e:
        st.errors += 1
        st.error_samples.append(type(e).__name__)
        return
    if errored or not done:
        st.errors += 1
        st.error_samples.append("SSE error/incomplete")
        return
    st.ok += 1
    st.duration.append((time.perf_counter() - t0) * 1000)
    if ttft is not None:
        st.ttft.append(ttft)


async def vu_loop(client, base: str, vu: int, stop_at: float, st: Stats, think: float) -> None:
    it = 0
    while time.monotonic() < stop_at:
        await one_request(client, base, vu, it, st)
        it += 1
        await asyncio.sleep(think)


async def run(args) -> dict:
    import httpx

    st = Stats()
    targets = [round(args.start + (args.end - args.start) * i / max(args.steps - 1, 1))
               for i in range(args.steps)]
    t_end = time.monotonic() + args.step_seconds * args.steps
    limits = httpx.Limits(max_connections=args.end + 10, max_keepalive_connections=args.end + 10)
    t0 = time.perf_counter()
    async with httpx.AsyncClient(timeout=httpx.Timeout(args.timeout), limits=limits) as client:
        tasks: list[asyncio.Task] = []
        for target in targets:
            while len(tasks) < target:
                tasks.append(asyncio.create_task(
                    vu_loop(client, args.base_url.rstrip("/"), len(tasks), t_end, st, args.think)))
            print(f"[load] {len(tasks)} VUs", file=sys.stderr)
            await asyncio.sleep(args.step_seconds)
        await asyncio.gather(*tasks)
    wall = time.perf_counter() - t0
    total = st.ok + st.errors + st.rate_limited
    non429 = st.ok + st.errors
    return {
        "stages_vus": targets, "wall_s": round(wall, 1), "requests": total,
        "throughput_rps": round(total / wall, 2) if wall else None,
        "ok": st.ok, "rate_limited_429": st.rate_limited, "errors_excl_429": st.errors,
        "error_rate_excl_429": (st.errors / non429) if non429 else 0.0,
        "ttft_p50_ms": percentile(st.ttft, 50), "ttft_p95_ms": percentile(st.ttft, 95),
        "duration_p50_ms": percentile(st.duration, 50), "duration_p95_ms": percentile(st.duration, 95),
        "error_samples": sorted(set(st.error_samples))[:10],
    }


def check(res: dict, args) -> list[str]:
    fails = []
    if res["ttft_p95_ms"] is None or res["ttft_p95_ms"] >= args.ttft_p95:
        fails.append(f"TTFT p95 {res['ttft_p95_ms']} >= {args.ttft_p95} ms")
    if res["duration_p95_ms"] is None or res["duration_p95_ms"] >= args.duration_p95:
        fails.append(f"duration p95 {res['duration_p95_ms']} >= {args.duration_p95} ms")
    if res["error_rate_excl_429"] >= args.max_error_rate:
        fails.append(f"error rate (excl. 429) {res['error_rate_excl_429']:.4f} >= {args.max_error_rate}")
    return fails


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base-url", default="http://localhost:8010")
    ap.add_argument("--start", type=int, default=10)
    ap.add_argument("--end", type=int, default=50)
    ap.add_argument("--steps", type=int, default=5)
    ap.add_argument("--step-seconds", type=float, default=10.0)
    ap.add_argument("--think", type=float, default=0.5, help="seconds between requests per VU")
    ap.add_argument("--timeout", type=float, default=30.0)
    ap.add_argument("--ttft-p95", type=float, default=800.0)
    ap.add_argument("--duration-p95", type=float, default=2800.0)
    ap.add_argument("--max-error-rate", type=float, default=0.01)
    args = ap.parse_args()
    res = asyncio.run(run(args))
    fails = check(res, args)
    res["threshold_failures"] = fails
    print(json.dumps(res, indent=1, default=str))
    print("LOAD TEST " + ("PASS" if not fails else "FAIL: " + "; ".join(fails)))
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
