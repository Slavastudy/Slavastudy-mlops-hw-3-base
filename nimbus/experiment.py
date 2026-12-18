import json
from datetime import datetime, timezone
from .config import ROOT, configuration
from .core import canonical, digest
from .evaluate import manifest


def freeze(name="hw3"):
    if not name.replace("-", "").replace("_", "").isalnum():
        raise ValueError("Use a short alphanumeric experiment name")
    path = ROOT / "reports/runs" / ("experiment-" + name)
    path.mkdir(parents=True, exist_ok=True)
    target = path / "hypothesis.json"
    baseline, candidate = configuration("baseline"), configuration("candidate")
    record = {
        "created_at": datetime.now(timezone.utc).isoformat(),
        "hypothesis": "More retrieved chunks in context improve fact completeness, possibly increasing noise and cost.",
        "single_change": {"retrieval.context_k": [3, 6]},
        "baseline": manifest(baseline),
        "candidate": manifest(candidate),
        "acceptance": baseline["release"],
        "tuning_split": "cases_dev + custom; eval inspected for protocol, no case-ID routing in agent",
        "decision_options": ["release_candidate", "keep_baseline", "block_release"],
    }
    with target.open("x", encoding="utf-8") as output:
        output.write(canonical(record))
    print("Frozen:", target, "hash:", digest(record))
    return target


def require_frozen(name, config):
    if not name.replace("-", "").replace("_", "").isalnum():
        raise ValueError("Invalid experiment name")
    target = ROOT / "reports/runs" / ("experiment-" + name) / "hypothesis.json"
    frozen = json.loads(target.read_text(encoding="utf-8"))
    expected = frozen[config["name"]]
    actual = manifest(config)
    if (
        expected["config"]["version"] != config["version"]
        or expected["fixture_hashes"] != actual["fixture_hashes"]
        or expected["code_digest"] != actual["code_digest"]
    ):
        raise ValueError("Configuration/corpus changed after preregistration; freeze a NEW experiment")
    return digest(frozen)
