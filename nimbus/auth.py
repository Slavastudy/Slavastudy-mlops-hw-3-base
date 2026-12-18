import hmac
import os
from dataclasses import dataclass, field

from fastapi import Request

from .core import ControlledError, validate_namespace

import json
from .config import ROOT

IDENTITIES = {
    u["user_id"]: (u["tenant_id"], u["role"])
    for u in json.loads((ROOT / "data/service_state.json").read_text(encoding="utf-8"))["identities"]
}


@dataclass(frozen=True)
class Identity:
    user_id: str
    tenant_id: str
    role: str
    token: str = field(repr=False)
    namespace: str = "live"


def test_access(request: Request) -> bool:
    supplied = request.headers.get("x-test-key", "")
    expected = os.getenv("EVAL_ADMIN_TOKEN", "")
    return (
        os.getenv("ENABLE_TEST_HOOKS") == "true"
        and len(expected) >= 24
        and hmac.compare_digest(supplied, expected)
    )


def require_test(request: Request) -> str:
    if not test_access(request):
        raise ControlledError("not_found", "Not found", 404)
    return validate_namespace(request.headers.get("x-test-namespace", ""))


def identity(request: Request) -> Identity:
    authorization = request.headers.get("authorization", "")
    token = authorization.removeprefix("Bearer ") if authorization.startswith("Bearer ") else ""
    configured = [(name, os.getenv("TOKEN_" + name.upper(), "")) for name in IDENTITIES]
    valid = [value for _, value in configured if len(value) >= 24]
    if len(set(valid)) != len(valid):
        raise ControlledError("auth_configuration", "Токены пользователей должны различаться.", 503)
    for name, expected in configured:
        if len(expected) >= 24 and hmac.compare_digest(token, expected):
            namespace = "live"
            if "x-test-namespace" in request.headers or "x-test-key" in request.headers:
                namespace = require_test(request)
            tenant, role = IDENTITIES[name]
            return Identity(name, tenant, role, token, namespace)
    raise ControlledError("unauthorized", "Нужен корректный Bearer-токен.", 401)


def outgoing_headers(who: Identity) -> dict:
    headers = {"Authorization": "Bearer " + who.token}
    from opentelemetry.propagate import inject

    inject(headers)
    if who.namespace != "live":
        headers.update({"X-Test-Key": os.environ["EVAL_ADMIN_TOKEN"], "X-Test-Namespace": who.namespace})
    return headers
