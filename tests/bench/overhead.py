"""What one tool call costs in this server itself, end to end.

The real application (bearer auth, MCP SDK, tools, SQLite) runs in a process
of its own with upstreams that answer at once, so what is measured is the
server's own overhead -- the part a real call adds to the provider's latency.
Rate limiting is off. The numbers in CHANGELOG 0.12.0 come from this script.

    python -m tests.bench.overhead            # from the repository root
    python -m tests.bench.overhead --quick

To compare two versions, run it in a checkout of each.
"""

from __future__ import annotations

import argparse
import asyncio
import itertools
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import httpx2

# (scenario, calls, concurrency)
PLAN = [("healthz", 2000, 1), ("list", 1000, 1), ("status", 1500, 1), ("hit", 1500, 1), ("read", 1500, 1),
        ("miss", 800, 1), ("status", 3000, 16), ("hit", 3000, 16), ("miss", 1600, 16)]
PAGE = "https://docs.example.org/guide"


def serve(port: int, data: Path) -> None:
    import uvicorn

    from app.config import Settings
    from app.main import create_app
    from app.services.container import build_services
    from tests.conftest import WEB_DATA, FakeUpstream, FakeWeb, make_search_config

    settings = Settings(data_dir=data, database_path=data / "search.db", token_secret="s" * 64,
                        client_rate_per_minute=0)
    upstream, web = FakeUpstream(), FakeWeb()
    web.html(PAGE, (WEB_DATA / "article.html").read_text(encoding="utf-8"))
    services = build_services(settings, search_config=make_search_config(), transport=upstream.transport,
                              web_transport=web.transport, resolver=web.resolve)
    services.db.migrate()
    (data / "token").write_text(services.registry.create("bench", owner_name="o", device_label="d"))
    uvicorn.run(create_app(settings, services=services), host="127.0.0.1", port=port, log_level="warning")


def arguments(scenario: str, i: int) -> tuple[str, dict[str, str]]:
    if scenario == "miss":  # a new query every time: provider call, ranking, cache write
        return "search_web", {"query": f"python asyncio taskgroup {i} {time.time_ns()}"}
    if scenario == "hit":
        return "search_web", {"query": "python asyncio taskgroup"}
    if scenario == "read":
        return "read_url", {"url": PAGE}
    return "research_status", {"job_id": "rj_none"}  # the cheapest tool: auth + accounting + one lookup


async def measure(base: str, token: str, scenario: str, calls: int, concurrency: int) -> str:
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json, text/event-stream"}
    ids = itertools.count(1)
    latencies: list[float] = []
    async with httpx2.AsyncClient(headers=headers, timeout=30) as client:
        hello = await client.post(f"{base}/mcp", json={
            "jsonrpc": "2.0", "id": next(ids), "method": "initialize",
            "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                       "clientInfo": {"name": "bench", "version": "0"}}})
        hello.raise_for_status()
        session = {"mcp-session-id": hello.headers["mcp-session-id"]} if "mcp-session-id" in hello.headers else {}
        await client.post(f"{base}/mcp", json={"jsonrpc": "2.0", "method": "notifications/initialized"},
                          headers=session)

        async def one(i: int) -> None:
            started = time.perf_counter()
            if scenario == "healthz":
                response = await client.get(f"{base}/healthz")
            else:
                body = {"jsonrpc": "2.0", "id": next(ids), "method": "tools/list"}
                if scenario != "list":
                    name, args = arguments(scenario, i)
                    body = {**body, "method": "tools/call", "params": {"name": name, "arguments": args}}
                response = await client.post(f"{base}/mcp", json=body, headers=session)
            response.raise_for_status()
            latencies.append(time.perf_counter() - started)

        await one(0)  # warm-up; fills the cache for the hit scenarios
        latencies.clear()
        gate = asyncio.Semaphore(concurrency)

        async def gated(i: int) -> None:
            async with gate:
                await one(i)

        started = time.perf_counter()
        await asyncio.gather(*(gated(i) for i in range(1, calls + 1)))
        wall = time.perf_counter() - started
    ms = sorted(x * 1000 for x in latencies)
    return (f"{scenario:8s} c={concurrency:<2d} n={calls:<5d} {calls / wall:6.0f} calls/s   "
            f"p50 {statistics.median(ms):6.2f} ms   p99 {ms[int(len(ms) * 0.99) - 1]:6.2f} ms")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--port", type=int, default=18840)
    parser.add_argument("--quick", action="store_true", help="a tenth of the calls")
    parser.add_argument("--serve", metavar="DATA_DIR", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.serve:
        serve(args.port, Path(args.serve))
        return
    base = f"http://127.0.0.1:{args.port}"
    with tempfile.TemporaryDirectory() as data:
        server = subprocess.Popen(
            [sys.executable, "-m", "tests.bench.overhead", "--port", str(args.port), "--serve", data],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,  # the server's own log
        )
        try:
            for _ in range(100):
                try:
                    httpx2.get(f"{base}/healthz").raise_for_status()
                    break
                except httpx2.HTTPError:
                    time.sleep(0.2)
            token = (Path(data) / "token").read_text()
            for scenario, calls, concurrency in PLAN:
                print(asyncio.run(measure(base, token, scenario, calls // (10 if args.quick else 1), concurrency)))
        finally:
            server.terminate()
            server.wait()


if __name__ == "__main__":
    main()
