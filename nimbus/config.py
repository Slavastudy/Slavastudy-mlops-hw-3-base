import os
from pathlib import Path
from urllib.parse import urlsplit

import yaml

from .core import ControlledError, digest

ROOT = Path(__file__).resolve().parents[1]


def merge(base: dict, patch: dict) -> dict:
    result = dict(base)
    for key, value in patch.items():
        result[key] = merge(result[key], value) if isinstance(value, dict) else value
    return result


def configuration(name: str | None = None) -> dict:
    name = name or os.getenv("AGENT_CONFIG", "baseline")
    if name not in {"baseline", "candidate"}:
        raise ControlledError("config", "Unknown configuration", 400)
    base = yaml.safe_load((ROOT / "configs/base.yaml").read_text(encoding="utf-8"))
    patch = yaml.safe_load((ROOT / f"configs/{name}.yaml").read_text(encoding="utf-8"))
    config = merge(base, patch)
    config["model"] = os.getenv("LLM_MODEL", "")
    config["embedding_doc_model"] = os.getenv("EMBED_DOC_MODEL", "")
    config["embedding_query_model"] = os.getenv("EMBED_QUERY_MODEL", "")
    config["embedding_dimension"] = int(os.getenv("EMBED_DIM", "256"))
    config["prompt_text"] = (ROOT / config["prompt"]).read_text(encoding="utf-8")
    config["revision"] = os.getenv("CODE_REVISION", "working-tree")
    if os.getenv("PROVIDER_TIMEOUT_SECONDS"):
        config["limits"]["provider_timeout_seconds"] = float(os.environ["PROVIDER_TIMEOUT_SECONDS"])
    from .models import tool_schemas, result_schemas

    config["tool_schema_hash"] = digest({"arguments": tool_schemas(), "results": result_schemas()})
    config["database_schema_hash"] = digest((ROOT / "infra/schema.sql").read_text(encoding="utf-8"))
    config["provider_endpoints"] = {
        name: {
            "scheme": urlsplit(endpoint_value(name)).scheme,
            "host": urlsplit(endpoint_value(name)).hostname,
            "path": urlsplit(endpoint_value(name)).path,
        }
        for name in ("LLM_BASE_URL", "EMBED_BASE_URL")
    }
    config["pricing"] = {
        "input": price("LLM_INPUT_PRICE"),
        "output": price("LLM_OUTPUT_PRICE"),
        "embedding": price("EMBED_PRICE"),
        "currency": os.getenv("PRICE_CURRENCY", ""),
        "date": os.getenv("PRICE_DATE", ""),
        "source": os.getenv("PRICE_SOURCE", ""),
    }
    from .versions import source_digest

    config["source_digest"] = source_digest()
    config["version"] = digest({k: v for k, v in config.items() if k != "revision"})
    return config


def endpoint_value(name: str) -> str:
    value = os.getenv(name, "")
    if name == "EMBED_BASE_URL" and not value:
        value = os.getenv("LLM_BASE_URL", "")
    return value.rstrip("/")


def endpoint(name: str) -> str:
    value = endpoint_value(name)
    parsed = urlsplit(value)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.query:
        raise ControlledError("configuration", f"Set a plain HTTP(S) endpoint in {name}", 503)
    return value


def price(name: str) -> float | None:
    value = os.getenv(name, "").strip()
    if not value:
        return None
    number = float(value)
    import math

    if not math.isfinite(number) or number < 0:
        raise ValueError("price cannot be negative")
    return number
