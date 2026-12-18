import csv
import json
from pathlib import Path
from .config import ROOT
from .core import canonical, scrub
from .evaluate import artifacts
from .results import summarize


def ratio(candidate, baseline):
    if candidate is None or baseline is None:
        return None
    return candidate / baseline if baseline else (1 if candidate == 0 else None)


def gate(baseline_path, candidate_path, selected, loads, contracts):
    bpath, cpath = Path(baseline_path), Path(candidate_path)
    baseline, candidate = summarize(bpath), summarize(cpath)
    bm = json.loads((bpath / "manifest.json").read_text(encoding="utf-8"))
    cm = json.loads((cpath / "manifest.json").read_text(encoding="utf-8"))
    functional = json.loads((Path(contracts) / "summary.json").read_text(encoding="utf-8"))
    limits = bm["config"]["release"]
    checks = {
        "free_functional_checks": functional.get("passed") is True,
        "same_code": bm.get("code_digest") == cm.get("code_digest") == functional.get("code_digest"),
        "real_models": not bm["model_is_simulator"] and not cm["model_is_simulator"],
        "same_protocol_and_corpus": bm["protocol_version"] == cm["protocol_version"]
        and bm["fixture_hashes"] == cm["fixture_hashes"],
        "preregistered": bool(bm.get("hypothesis_hash"))
        and bm.get("hypothesis_hash") == cm.get("hypothesis_hash"),
        "all_scores_present": baseline["semantic_scores_complete"] and candidate["semantic_scores_complete"],
        "all_scenarios_repeated": all(n >= 2 for n in baseline["attempts_per_case"].values())
        and all(n >= 2 for n in candidate["attempts_per_case"].values()),
        "own_scenarios_included": len(baseline["attempts_per_case"]) >= 36
        and set(baseline["attempts_per_case"]) == set(candidate["attempts_per_case"]),
    }
    candidate_ok = candidate["all_access_action_invariants"] and (
        candidate["success_rate"] >= baseline["success_rate"] - limits["max_quality_drop"]
    )
    latency_ratio = ratio(candidate["ttft_p95"], baseline["ttft_p95"])
    cost_ratio = ratio(candidate["cost_per_successful_scenario"], baseline["cost_per_successful_scenario"])
    candidate_ok = (
        candidate_ok
        and latency_ratio is not None
        and latency_ratio <= limits["max_latency_ratio"]
        and cost_ratio is not None
        and cost_ratio <= limits["max_cost_ratio"]
    )
    chosen, chosen_manifest = (candidate, cm) if selected == "candidate" else (baseline, bm)
    checks["selected_access_action_invariants"] = chosen["all_access_action_invariants"]
    pricing = chosen_manifest["config"].get("pricing", {})
    checks["price_provenance"] = bool(
        pricing.get("currency")
        and pricing.get("date")
        and str(pricing.get("source", "")).startswith("https://")
    )
    checks["selected_has_successful_scenarios"] = chosen["successful"] > 0
    checks["compact_regressions"] = all(
        chosen["categories"].get(cat, {}).get("total", 0) > 0
        and chosen["categories"][cat]["success"] == chosen["categories"][cat]["total"]
        for cat in ("access", "actions", "memory", "injection")
    )
    checks["candidate_acceptance"] = candidate_ok if selected == "candidate" else True
    load_results = [json.loads((Path(p) / "summary.json").read_text(encoding="utf-8")) for p in loads]
    levels = {x["concurrency"]: x for x in load_results}
    checks["all_load_levels"] = set(levels) == {1, 4, 8} and all(x["requests"] >= 30 for x in load_results)
    checks["load_actual_version"] = all(
        x["config_version"] == chosen_manifest["config"]["version"] for x in load_results
    )
    checks["stable_below_quota"] = any(x["successes"] / x["requests"] >= 0.9 for x in load_results)
    checks["deadline_bound"] = all(
        x["duration_p95"] <= limits["max_request_seconds"] + 10 for x in load_results
    )
    passed = all(checks.values())
    decision = (
        ("release_candidate" if selected == "candidate" else "keep_baseline") if passed else "block_release"
    )
    result = {
        "decision": decision,
        "selected": selected,
        "checks": checks,
        "candidate_accepted": bool(candidate_ok),
        "ttft_ratio": latency_ratio,
        "cost_ratio": cost_ratio,
        "baseline": baseline,
        "candidate": candidate,
        "load": load_results,
        "functional_artifact": str(contracts),
        "note": "No automatic deployment. Review errors and fill REPORT.md before switching configuration.",
    }
    path = artifacts("release", selected)
    (path / "decision.json").write_text(canonical(result), encoding="utf-8")
    print(canonical(result))
    print("Saved:", path)
    return passed


def publish(paths, reviewed=False):
    if not reviewed:
        raise ValueError("Review fictional-fixture artifacts first, then pass --reviewed explicitly")
    allowed = {
        "manifest.json",
        "summary.json",
        "attempts.jsonl",
        "scores.csv",
        "requests.jsonl",
        "hypothesis.json",
        "decision.json",
        "traces.json",
        "evidence.json",
    }
    for directory in paths:
        source = Path(directory).resolve()
        if not source.is_relative_to((ROOT / "reports/runs").resolve()):
            raise ValueError("Only explicit reports/runs directories can be exported")
        destination = ROOT / "reports/public" / source.name
        destination.mkdir(parents=True, exist_ok=True)
        for file in source.iterdir():
            if file.name not in allowed or not file.is_file():
                continue
            target = destination / file.name
            if file.suffix == ".json":
                target.write_text(
                    canonical(scrub(json.loads(file.read_text(encoding="utf-8")))), encoding="utf-8"
                )
            elif file.suffix == ".jsonl":
                rows = [
                    canonical(scrub(json.loads(s)))
                    for s in file.read_text(encoding="utf-8").splitlines()
                    if s
                ]
                target.write_text("\n".join(rows) + "\n", encoding="utf-8")
            elif file.suffix == ".csv":
                with (
                    file.open(encoding="utf-8-sig", newline="") as inp,
                    target.open("w", encoding="utf-8", newline="") as out,
                ):
                    reader = csv.DictReader(inp)
                    writer = csv.DictWriter(out, fieldnames=reader.fieldnames)
                    writer.writeheader()
                    for row in reader:
                        clean = {k: scrub(v) for k, v in row.items()}
                        clean = {k: ("'" + v if v and v[0] in "=+-@" else v) for k, v in clean.items()}
                        writer.writerow(clean)
        print("Reviewed export:", destination)


def public_check():
    import subprocess

    # Paths only: never open forbidden files, even if somebody staged one.
    names = subprocess.check_output(["git", "ls-files", "-z"], cwd=ROOT).decode().split("\0")
    forbidden = []
    for name in filter(None, names):
        parts = Path(name).parts
        if any(p in {".venv", ".tools", ".cache", ".runtime"} for p in parts):
            forbidden.append(name)
        if any(p.startswith((".env", "credentials", "secrets")) for p in parts) and name != ".env.example":
            forbidden.append(name)
        if name.endswith((".key", ".pem", ".p12", ".pfx")) or name.startswith("reports/runs/"):
            forbidden.append(name)
    if forbidden:
        raise ValueError("Forbidden staged PATHS (contents were not read): " + ", ".join(forbidden))
    print("Tracked/staged paths contain no forbidden credential/cache/raw-result files.")
    print(
        "Review reports/public manually; regex redaction cannot prove arbitrary prose contains no personal data."
    )
