import json
import os
from pathlib import Path
import httpx
from .core import canonical, scrub


def trace_ids(value):
    found = set()
    if isinstance(value, dict):
        for key, item in value.items():
            if key == "trace_id" and isinstance(item, str) and len(item) == 32 and set(item) != {"0"}:
                found.add(item)
            else:
                found.update(trace_ids(item))
    elif isinstance(value, list):
        for item in value:
            found.update(trace_ids(item))
    return found


async def export_traces(directory):
    path = Path(directory)
    found = set()
    for name in ("attempts.jsonl", "requests.jsonl", "evidence.json"):
        source = path / name
        if not source.exists():
            continue
        if source.suffix == ".jsonl":
            for line in source.read_text(encoding="utf-8").splitlines():
                if line.strip():
                    found.update(trace_ids(json.loads(line)))
        else:
            found.update(trace_ids(json.loads(source.read_text(encoding="utf-8"))))
    result = []
    async with httpx.AsyncClient(timeout=10, trust_env=False) as client:
        for value in sorted(found):
            response = await client.get(
                os.getenv("JAEGER_URL", "http://jaeger:16686") + "/api/traces/" + value
            )
            if response.status_code == 200:
                data = response.json()
                if data.get("data"):
                    result.append(scrub(data))
    combined = {"data": [trace for wrapper in result for trace in wrapper.get("data", [])]}
    (path / "traces.json").write_text(canonical(combined), encoding="utf-8")
    print("Trace IDs:", len(found), "exported:", len(result), "to", path / "traces.json")
    return result
