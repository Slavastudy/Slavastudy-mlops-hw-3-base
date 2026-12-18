import asyncio
import json
import time
import uuid
from collections import Counter
from .client import Client
from .config import ROOT
from .core import canonical, percentile, scrub
from .evaluate import artifacts, manifest


async def load(config, concurrency=4, count=30):
    if count < 30 or concurrency not in {1, 4, 8}:
        raise ValueError("Use concurrency 1/4/8 and at least 30 measured requests")
    if config["model"].startswith("mock"):
        raise ValueError("Real load measurements cannot use the simulator")
    path = artifacts("load", config["name"])
    client = Client("load_" + uuid.uuid4().hex)
    rows = []
    limit = asyncio.Semaphore(concurrency)
    try:
        actual = await client.request("GET", "/_test/config")
        if actual["version"] != config["version"]:
            raise ValueError("Load runner and app configuration differ")
        await client.request("POST", "/_test/seed")
        mix = json.loads((ROOT / "eval/load_mix.json").read_text(encoding="utf-8"))
        # Provisioning belongs to setup; timed requests all use fresh, already existing dialogs.
        items = []
        for index in range(count + 3):
            user = ("alice", "anton", "olga", "boris")[index % 4]
            items.append((user, await client.conversation(user)))

        async def one(index, warmup=False):
            async with limit:
                user, conversation = items[index if warmup else index + 3]
                result = await client.message(conversation, mix[index % len(mix)], user)
                row = scrub(
                    {
                        "index": index,
                        "warmup": warmup,
                        "user": user,
                        "query": mix[index % len(mix)],
                        "concurrency": concurrency,
                        "result": result,
                    }
                )
                with (path / "requests.jsonl").open("a", encoding="utf-8") as output:
                    output.write(canonical(row) + "\n")
                if not warmup:
                    rows.append(row)

        for index in range(3):
            await one(index, True)
        started = time.perf_counter()
        await asyncio.gather(*(one(index) for index in range(count)))
        elapsed = time.perf_counter() - started
    finally:
        await client.close()
    ttft = [
        r["result"]["client_ttft_seconds"] for r in rows if r["result"]["client_ttft_seconds"] is not None
    ]
    duration = [r["result"]["client_duration_seconds"] for r in rows]
    metrics = [r["result"].get("record", {}).get("metrics") or {} for r in rows]
    costs = []
    for row, metric in zip(rows, metrics):
        # A server rejection before admission did not call a model. Missing accepted
        # request evidence remains unknown instead of being silently counted as zero.
        rejected = row["result"].get("http_status") in {401, 403, 404, 409, 422, 429}
        costs.append(metric.get("cost") if metric else (0 if rejected else None))
    known = all(cost is not None for cost in costs)
    successes = sum(r["result"]["state"] == "completed" for r in rows)
    summary = {
        "config": config["name"],
        "config_version": config["version"],
        "concurrency": concurrency,
        "requests": len(rows),
        "warmup_requests": 3,
        "successes": successes,
        "success_rate": successes / len(rows),
        "errors": dict(
            Counter(r["result"].get("error", "unknown") for r in rows if r["result"]["state"] != "completed")
        ),
        "ttft_p50": percentile(ttft, 0.5),
        "ttft_p95": percentile(ttft, 0.95),
        "duration_p50": percentile(duration, 0.5),
        "duration_p95": percentile(duration, 0.95),
        "throughput_rps": len(rows) / elapsed,
        "wall_seconds": elapsed,
        "measurement_boundary": "POST message through SSE end; throughput also includes request evidence fetch and local recording; setup/warmup excluded",
        "ttft_missing": len(rows) - len(ttft),
        "missing_request_metrics": sum(not m for m in metrics),
        "input_tokens": sum(m.get("input_tokens", 0) for m in metrics),
        "output_tokens": sum(m.get("output_tokens", 0) for m in metrics),
        "llm_retries": sum(m.get("retries", 0) for m in metrics),
        "tool_retries": sum(m.get("tool_retries", 0) for m in metrics),
        "cost": sum(costs) if known else None,
        "known_cost_subtotal": sum(c for c in costs if c is not None),
        "unknown_cost_requests": sum(c is None for c in costs),
        "cost_per_request": sum(costs) / len(rows) if known else None,
        "cost_per_successful_request": sum(costs) / successes if known and successes else None,
        "cost_is_estimate": any(
            call.get("cost_is_estimate", False)
            for m in metrics
            for call in m.get("llm_calls", []) + m.get("embedding_calls", [])
        ),
        "price_currency": config["pricing"]["currency"],
        "p95_note": "30 samples: tail percentile has substantial sampling uncertainty.",
    }
    (path / "manifest.json").write_text(canonical(manifest(config)), encoding="utf-8")
    (path / "summary.json").write_text(canonical(summary), encoding="utf-8")
    print(canonical(summary))
    print("Saved:", path)
    return path
