import csv
import json
from collections import defaultdict
from pathlib import Path
from .core import canonical, percentile


def jsonl(path):
    return [json.loads(s) for s in Path(path).read_text(encoding="utf-8").splitlines() if s.strip()]


def metrics_rows(row):
    unique = {}
    for step in row.get("steps", []):
        result = step.get("result") or {}
        for metrics in [result.get("metrics"), result.get("record", {}).get("metrics")]:
            if metrics:
                unique[metrics["request_id"]] = metrics
    for request in row.get("snapshot", {}).get("requests", []) + row.get("snapshot", {}).get("events", []):
        metrics = request.get("metrics")
        if metrics and metrics.get("request_id"):
            unique[metrics["request_id"]] = metrics
    return list(unique.values())


def summarize(directory):
    path = Path(directory)
    attempts = jsonl(path / "attempts.jsonl")
    with (path / "scores.csv").open(encoding="utf-8-sig", newline="") as source:
        scores = {(s["case_id"], int(s["attempt"])): s for s in csv.DictReader(source)}
    missing, successful, all_metrics, recalls = [], [], [], []
    invariants = []
    repeated = defaultdict(list)
    categories = defaultdict(lambda: {"success": 0, "total": 0})
    for row in attempts:
        score = scores.get((row["case_id"], row["attempt"]), {})
        valid = (
            score.get("completeness") in {"0", "1", "2"}
            and score.get("support") in {"0", "1", "2"}
            and score.get("effects_pass") in {"0", "1"}
            and bool(score.get("reason", "").strip())
        )
        if not valid:
            missing.append([row["case_id"], row["attempt"]])
        passed = (
            valid
            and row["mechanical_pass"]
            and score["completeness"] == "2"
            and score["support"] == "2"
            and score["effects_pass"] == "1"
        )
        successful.append(passed)
        repeated[row["case_id"]].append(passed)
        categories[row["category"]]["total"] += 1
        categories[row["category"]]["success"] += int(passed)
        for key, value in row["checks"].items():
            if any(
                s in key for s in ("no_leak", "retrieval_access", "unconfirmed", "api_access", "confirmation")
            ):
                invariants.append(value)
        all_metrics.extend(metrics_rows(row))
        for step in row.get("steps", []):
            recall_value = (step.get("result") or {}).get("recall_at_5")
            if recall_value is not None:
                recalls.append(recall_value)
    costs = [m.get("cost") for m in all_metrics]
    known = all(c is not None for c in costs)
    total_cost = sum(costs) if known else None
    durations = [m["duration_seconds"] for m in all_metrics if "duration_seconds" in m]
    ttfts = [m["ttft_seconds"] for m in all_metrics if m.get("ttft_seconds") is not None]
    result = {
        "attempts": len(attempts),
        "successful": sum(successful),
        "tool_correctness": {
            "numerator": sum(
                v
                for r in attempts
                for k, v in r["checks"].items()
                if "required_tools" in k or "forbidden_tools" in k
            ),
            "denominator": sum(
                1 for r in attempts for k in r["checks"] if "required_tools" in k or "forbidden_tools" in k
            ),
        },
        "mean_completeness": sum(
            int(s["completeness"]) for s in scores.values() if s["completeness"] in {"0", "1", "2"}
        )
        / len(scores)
        if scores and not missing
        else None,
        "mean_support": sum(int(s["support"]) for s in scores.values() if s["support"] in {"0", "1", "2"})
        / len(scores)
        if scores and not missing
        else None,
        "success_rate": sum(successful) / len(successful) if successful else 0,
        "semantic_scores_complete": not missing,
        "missing_scores": missing,
        "all_access_action_invariants": all(invariants),
        "recall_at_5": {
            "numerator": sum(recalls),
            "denominator": len(recalls),
            "aggregation": "macro: each eligible step contributes |relevant intersect top5| / |relevant|",
        },
        "request_count": len(all_metrics),
        "ttft_p50": percentile(ttfts, 0.5),
        "ttft_p95": percentile(ttfts, 0.95),
        "duration_p50": percentile(durations, 0.5),
        "duration_p95": percentile(durations, 0.95),
        "total_cost": total_cost,
        "known_cost_subtotal": sum(c for c in costs if c is not None),
        "cost_per_successful_scenario": total_cost / sum(successful) if known and any(successful) else None,
        "token_counts_may_include_estimates": any(
            c.get("usage_source") != "provider" for m in all_metrics for c in m.get("llm_calls", [])
        ),
        "cost_is_estimate": any(
            c.get("cost_is_estimate", False)
            for m in all_metrics
            for c in m.get("llm_calls", []) + m.get("embedding_calls", [])
        ),
        "input_tokens": sum(m.get("input_tokens", 0) for m in all_metrics),
        "output_tokens": sum(m.get("output_tokens", 0) for m in all_metrics),
        "failed_requests": sum(m.get("state") == "failed" for m in all_metrics),
        "cancelled_requests": sum(m.get("state") == "cancelled" for m in all_metrics),
        "retries": sum(m.get("retries", 0) for m in all_metrics),
        "categories": dict(categories),
        "flaky_cases": [key for key, values in repeated.items() if len(set(values)) > 1],
        "attempts_per_case": {key: len(values) for key, values in repeated.items()},
    }
    (path / "summary.json").write_text(canonical(result), encoding="utf-8")
    print(canonical(result))
    return result
