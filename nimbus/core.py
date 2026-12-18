"""Pure contracts shared by the API, runner and dependency-free tests."""

import hashlib
import json
import math
import re
from collections import Counter
from dataclasses import dataclass, field
from typing import Any


class ControlledError(Exception):
    def __init__(self, code: str, message: str, status: int = 400):
        super().__init__(message)
        self.code, self.message, self.status = code, message, status


def canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)


def digest(value: Any) -> str:
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def estimated_tokens(value: Any) -> int:
    # Conservative UTF-8 byte upper bound, not a provider tokenizer measurement.
    return len(canonical(value).encode("utf-8"))


def chunks(text: str, size: int = 1400, overlap: int = 120):
    if size <= overlap or overlap < 0:
        raise ValueError("chunk size must exceed overlap")
    offset = 0
    while offset < len(text):
        end = min(offset + size, len(text))
        yield offset, text[offset:end]
        if end == len(text):
            break
        offset = end - overlap


def document_allowed(scope: str, tenant: str | None, user_tenant: str, role: str) -> bool:
    return scope == "public" or (
        tenant == user_tenant and (scope == "tenant" or (scope == "operator" and role == "operator"))
    )


def ticket_allowed(ticket_user: str, ticket_tenant: str, user: str, tenant: str, role: str) -> bool:
    return ticket_tenant == tenant and (ticket_user == user or role == "operator")


def memory_current(candidate: dict, fact: dict | None, user: str, tenant: str) -> bool:
    return bool(
        fact
        and fact["user_id"] == user
        and fact["tenant_id"] == tenant
        and fact.get("deleted_at") is None
        and fact["version"] == candidate["fact_version"]
    )


SECRET_KEY = re.compile(r"(authorization|api.?key|password|secret|access.?token|bearer|^token$)", re.I)
SECRET_TEXT = re.compile(
    r"(?i)(?:Bearer|Api-Key)\s+\S+|sk-[A-Za-z0-9_-]{12,}|"
    r"[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}|"
    r"(?:password|api_key|token|пароль)\s*[:=]\s*\S+"
)


def scrub(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(k): "[REDACTED]" if SECRET_KEY.search(str(k)) else scrub(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [scrub(v) for v in value]
    if isinstance(value, str):
        return re.sub(r"((?:gpt|emb)://)[^/]+", r"\1[FOLDER]", SECRET_TEXT.sub("[REDACTED]", value))
    return value


def percentile(values: list[float], q: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    position = (len(ordered) - 1) * q
    low, high = math.floor(position), math.ceil(position)
    return ordered[low] + (ordered[high] - ordered[low]) * (position - low)


@dataclass
class Budget:
    limits: dict
    llm_calls: int = 0
    tool_calls: int = 0
    input_estimate: int = 0
    output_reserved: int = 0
    repeated: Counter = field(default_factory=Counter)

    def llm(self, messages: list) -> int:
        estimate = estimated_tokens(messages)
        if (
            self.llm_calls >= self.limits["max_llm_calls"]
            or estimate > self.limits["input_tokens_per_call"]
            or self.input_estimate + estimate > self.limits["input_tokens_total"]
        ):
            raise ControlledError("limit", "Достигнут лимит вызовов или входного контекста.", 422)
        output = min(
            self.limits["output_tokens_per_call"], self.limits["output_tokens_total"] - self.output_reserved
        )
        if output <= 0:
            raise ControlledError("limit", "Достигнут лимит выходных токенов.", 422)
        self.llm_calls += 1
        self.input_estimate += estimate
        self.output_reserved += output
        return output

    def tool(self, name: str, args: dict):
        key = canonical([name, args])
        self.repeated[key] += 1
        self.tool_calls += 1
        if (
            self.tool_calls > self.limits["max_tool_calls"]
            or self.repeated[key] > self.limits["same_tool_calls"]
        ):
            raise ControlledError("limit", "Достигнут лимит инструментов или повторов.", 422)


def proposal_key(proposal_id: str) -> str:
    # Independent of the client confirmation key: changing that key cannot duplicate a proposal.
    return "proposal:" + proposal_id


def validate_namespace(name: str) -> str:
    if not re.fullmatch(r"(?:eval|test|load)_[a-zA-Z0-9_-]{1,100}", name):
        raise ControlledError("namespace", "Недопустимое пространство теста.", 400)
    return name
