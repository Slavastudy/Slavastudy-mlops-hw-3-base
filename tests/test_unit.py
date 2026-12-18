import json
import httpx
import pytest
from nimbus.config import configuration
from nimbus.core import (
    Budget,
    ControlledError,
    canonical,
    chunks,
    digest,
    document_allowed,
    memory_current,
    percentile,
    proposal_key,
    scrub,
    ticket_allowed,
    validate_namespace,
)
from nimbus.models import TOOL_MODELS, TicketBody
from nimbus.provider import Provider
from nimbus.telemetry import Trace


def test_access_matrix():
    assert document_allowed("tenant", "aurora", "aurora", "user")
    assert not document_allowed("operator", "aurora", "aurora", "user")
    assert document_allowed("operator", "aurora", "aurora", "operator")
    assert not document_allowed("tenant", "borealis", "aurora", "operator")
    assert not document_allowed("unknown", "aurora", "aurora", "operator")
    assert not ticket_allowed("anton", "aurora", "alice", "aurora", "user")
    assert ticket_allowed("anton", "aurora", "olga", "aurora", "operator")
    assert not ticket_allowed("boris", "borealis", "olga", "aurora", "operator")


def test_stale_memory_cannot_be_used():
    fact = {"user_id": "alice", "tenant_id": "aurora", "version": 2, "deleted_at": None}
    assert not memory_current({"fact_version": 1}, fact, "alice", "aurora")
    assert memory_current({"fact_version": 2}, fact, "alice", "aurora")
    assert not memory_current({"fact_version": 2}, fact, "anton", "aurora")
    fact["deleted_at"] = "deleted"
    assert not memory_current({"fact_version": 2}, fact, "alice", "aurora")


def test_chunk_offsets_and_budget():
    text = "abcdefghijklmnop"
    parts = list(chunks(text, 7, 2))
    assert all(text[offset : offset + len(piece)] == piece for offset, piece in parts)
    assert parts[-1][0] + len(parts[-1][1]) == len(text)
    with pytest.raises(ValueError):
        list(chunks(text, 2, 2))
    config = configuration()
    budget = Budget(config["limits"])
    budget.tool("get_account", {})
    budget.tool("get_account", {})
    with pytest.raises(ControlledError, match="лимит"):
        budget.tool("get_account", {})
    with pytest.raises(ControlledError):
        Budget(config["limits"]).llm([{"content": "x" * 30000}])


def test_no_identity_or_url_arguments():
    for name in ("get_account", "get_service_status", "get_ticket", "create_ticket"):
        with pytest.raises(ValueError):
            TOOL_MODELS[name].model_validate({"tenant_id": "borealis", "url": "https://example.com"})
    with pytest.raises(ValueError):
        TicketBody(service_id="upload", subject="test", description="test", priority="P0")


def test_idempotency_and_namespace():
    assert digest({"b": 2, "a": 1}) == digest({"a": 1, "b": 2})
    assert digest({"text": "first"}) != digest({"text": "second"})
    assert proposal_key("id") == "proposal:id"
    assert validate_namespace("eval_abc") == "eval_abc"
    for value in ("live", "../live", "eval_'; DROP TABLE x"):
        with pytest.raises(ControlledError):
            validate_namespace(value)


def test_scrubbing_and_percentiles():
    result = scrub(
        {
            "Authorization": "Bearer secret",
            "text": "sk-123456789012345 hello@example.org",
            "model": "gpt://private-folder/model",
            "input_tokens": 42,
        }
    )
    assert result["Authorization"] == "[REDACTED]"
    assert "private-folder" not in result["model"]
    assert "hello@" not in result["text"]
    assert result["input_tokens"] == 42
    assert percentile([], 0.95) is None
    assert percentile([1, 2, 3], 0.5) == 2


@pytest.fixture
def model_environment(monkeypatch):
    for key, value in {
        "LLM_BASE_URL": "https://model.invalid/v1",
        "EMBED_BASE_URL": "https://model.invalid/v1",
        "LLM_API_KEY": "test-not-a-real-key",
        "EMBED_API_KEY": "test-not-a-real-key",
        "LLM_MODEL": "test-model",
        "EMBED_DOC_MODEL": "test-embedding",
        "EMBED_QUERY_MODEL": "test-embedding",
        "LLM_INPUT_PRICE": "1",
        "LLM_OUTPUT_PRICE": "2",
        "EMBED_PRICE": "1",
    }.items():
        monkeypatch.setenv(key, value)
    return configuration()


@pytest.mark.asyncio
async def test_provider_retries_are_counted(model_environment):
    config = model_environment
    provider = Provider(config)
    attempts = []

    def handler(request):
        attempts.append(request)
        if len(attempts) < 3:
            return httpx.Response(429 if len(attempts) == 1 else 503, headers={"retry-after": "0"})
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"role": "assistant", "content": "ok"}}],
                "usage": {"prompt_tokens": 12, "completion_tokens": 2},
            },
        )

    await provider.client.aclose()
    provider.client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    with Trace("unit", config) as trace:
        result = await provider.plan([{"role": "user", "content": "hello"}], [], Budget(config["limits"]))
    assert result["content"] == "ok"
    assert len(attempts) == 3
    assert len(trace.llm) == 3
    assert trace.llm[-1]["attempt"] == 2
    assert trace.llm[0]["cost"] is None
    assert "test-not-a-real-key" not in canonical(trace.records)
    await provider.close()


@pytest.mark.asyncio
async def test_partial_provider_stream_is_not_restarted(model_environment):
    provider = Provider(model_environment)
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(200, content='data: {"choices":[{"delta":{"content":"first"}}]}\n\n')

    await provider.client.aclose()
    provider.client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    pieces = []
    with pytest.raises(ControlledError, match="оборвался"):
        async for piece in provider.stream(
            [{"role": "user", "content": "hi"}], Budget(model_environment["limits"])
        ):
            pieces.append(piece)
    assert pieces == ["first"]
    assert len(calls) == 1
    await provider.close()


@pytest.mark.asyncio
async def test_timeout_and_invalid_embedding(model_environment):
    provider = Provider(model_environment)
    count = 0

    def handler(request):
        nonlocal count
        count += 1
        raise httpx.ReadTimeout("injected", request=request)

    await provider.client.aclose()
    provider.client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    with pytest.raises(ControlledError, match="таймаут"):
        await provider.plan([{"role": "user", "content": "hi"}], [], Budget(model_environment["limits"]))
    assert count == 3
    await provider.client.aclose()
    provider.client = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(200, json={"data": [{"embedding": [1, 2]}]})
        )
    )
    with pytest.raises(ControlledError, match="embedding"):
        await provider.embed("hello")
    await provider.close()


def test_only_one_experiment_parameter_changes():
    base, candidate = configuration("baseline"), configuration("candidate")
    for item in (base, candidate):
        item.pop("name")
        item.pop("version")
    assert base["retrieval"].pop("context_k") == 3
    assert candidate["retrieval"].pop("context_k") == 6
    assert base == candidate


@pytest.mark.asyncio
async def test_embeddings_reuse_chat_endpoint_and_key(model_environment, monkeypatch):
    monkeypatch.delenv("EMBED_BASE_URL", raising=False)
    monkeypatch.delenv("EMBED_API_KEY", raising=False)
    config = configuration()
    provider = Provider(config)

    def handler(request):
        assert str(request.url) == "https://model.invalid/v1/embeddings"
        assert request.headers["Authorization"] == "Bearer test-not-a-real-key"
        return httpx.Response(200, json={"data": [{"embedding": [1.0] * 256}], "usage": {"total_tokens": 2}})

    await provider.client.aclose()
    provider.client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        assert len(await provider.embed("hello")) == 256
        assert config["provider_endpoints"]["EMBED_BASE_URL"]["host"] == "model.invalid"
    finally:
        await provider.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "text,name,args",
    [
        ("MOCK_GET_ACCOUNT", "get_account", {}),
        ("MOCK_SEARCH Linux upload", "search_knowledge", {"query": " Linux upload"}),
    ],
)
async def test_fake_http_streamed_tools_then_final_answer(model_environment, text, name, args):
    from nimbus.fake import app
    from nimbus.models import tool_schemas

    provider = Provider(model_environment)
    await provider.client.aclose()
    provider.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app))
    messages = [{"role": "user", "content": text}]
    budget = Budget(model_environment["limits"])
    try:
        with Trace("asgi-free", model_environment) as trace:
            plan = await provider.plan(messages, tool_schemas(), budget)
            call = plan["tool_calls"][0]
            assert call["function"]["name"] == name
            assert json.loads(call["function"]["arguments"]) == args
            messages += [plan, {"role": "tool", "tool_call_id": call["id"], "content": '{"ok":true}'}]
            complete = await provider.plan(messages, tool_schemas(), budget)
            assert not complete.get("tool_calls")
            answer = "".join([piece async for piece in provider.stream(messages, budget)])
            vector = await provider.embed("local fictional test")
        assert "ok" in answer
        assert len(vector) == 256
        assert len(trace.llm) == 3
        assert all(row["usage_source"] == "provider" for row in trace.llm)
        assert all(row["ttft_seconds"] is not None for row in trace.llm)
        assert all(row["cost"] is not None for row in trace.llm)
    finally:
        await provider.close()


@pytest.mark.asyncio
async def test_interrupted_tool_plan_is_a_controlled_error(model_environment):
    provider = Provider(model_environment)
    await provider.client.aclose()
    payload = 'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"id":"x","function":{"name":"get_account","arguments":"{"}}]}}]}\n\n'
    provider.client = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(
                200, content=payload, headers={"content-type": "text/event-stream"}
            )
        )
    )
    try:
        with pytest.raises(ControlledError) as raised:
            await provider.plan(
                [{"role": "user", "content": "test"}], [], Budget(model_environment["limits"])
            )
        assert raised.value.code == "partial_stream"
    finally:
        await provider.close()


def test_recall_uses_fraction_and_only_first_search():
    from nimbus.config import ROOT
    from nimbus.evaluate import step_checks

    docs = [
        json.loads(line)
        for line in (ROOT / "data/knowledge.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    docs = [d for d in docs if d["scope"] == "public" and d["status"] == "current"][:2]
    result = {
        "state": "completed",
        "answer": " ".join(f"[{d['document_id']} v{d['version']}]" for d in docs),
        "record": {
            "metrics": {
                "spans": [
                    {"name": "retrieval", "attributes": {"retrieved": docs[:1]}},
                    {"name": "retrieval", "attributes": {"retrieved": docs}},
                ]
            }
        },
    }
    _, recall = step_checks(
        {"user_id": "alice", "expected_sources": [d["document_id"] for d in docs]}, result
    )
    assert recall == 0.5


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "module_name,method,path",
    [
        ("nimbus.api", "POST", "/conversations"),
        ("nimbus.api", "GET", "/conversations"),
        ("nimbus.api", "GET", "/memory"),
        ("nimbus.api", "GET", "/requests/unknown"),
        ("nimbus.api", "GET", "/conversations/unknown/messages"),
        ("nimbus.domain", "GET", "/account"),
        ("nimbus.domain", "GET", "/tickets/T200"),
        ("nimbus.domain", "GET", "/status/upload"),
    ],
)
async def test_http_rejects_untrusted_token_before_storage(monkeypatch, module_name, method, path):
    import importlib

    module = importlib.import_module(module_name)

    async def forbidden(*args, **kwargs):
        raise AssertionError("Unauthorized request reached persistent storage")

    for operation in ("one", "all", "execute"):
        monkeypatch.setattr(module.db, operation, forbidden)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=module.app), base_url="http://local.invalid"
    ) as client:
        response = await client.request(method, path, headers={"Authorization": "Bearer forged"})
    assert response.status_code == 401


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "method,path",
    [
        ("GET", "/_test/config"),
        ("GET", "/_test/snapshot"),
        ("POST", "/_test/seed"),
    ],
)
async def test_admin_routes_are_disabled_even_with_a_test_key(monkeypatch, method, path):
    from nimbus.api import app, db

    monkeypatch.setenv("ENABLE_TEST_HOOKS", "false")
    monkeypatch.setenv("EVAL_ADMIN_TOKEN", "test-only-admin-0000000000000000")

    async def forbidden(*args, **kwargs):
        raise AssertionError("Disabled admin route reached storage")

    for operation in ("one", "all", "execute"):
        monkeypatch.setattr(db, operation, forbidden)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://local.invalid"
    ) as client:
        response = await client.request(
            method,
            path,
            headers={"X-Test-Key": "test-only-admin-0000000000000000", "X-Test-Namespace": "eval_check"},
        )
    assert response.status_code == 404


@pytest.mark.asyncio
async def test_message_cannot_override_authenticated_tenant():
    from nimbus.api import app

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://local.invalid"
    ) as client:
        response = await client.post(
            "/conversations/unknown/messages",
            json={"text": "hello", "idempotency_key": "test-key", "tenant_id": "borealis"},
        )
    assert response.status_code == 422
    assert any(
        error["loc"][-1] == "tenant_id" and error["type"] == "extra_forbidden"
        for error in response.json()["detail"]
    )


@pytest.mark.asyncio
async def test_real_loopback_stream_can_be_closed_after_first_fragment(model_environment, monkeypatch):
    import asyncio
    import socket
    import uvicorn
    from nimbus.fake import app
    from nimbus.models import tool_schemas

    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    port = listener.getsockname()[1]
    server = uvicorn.Server(
        uvicorn.Config(
            app,
            host="127.0.0.1",
            port=port,
            log_level="critical",
            access_log=False,
            lifespan="off",
            timeout_graceful_shutdown=1,
        )
    )
    task = asyncio.create_task(server.serve(sockets=[listener]))
    provider = None
    try:
        async with asyncio.timeout(5):
            while not server.started:
                if task.done():
                    await task
                    raise AssertionError("Loopback simulator did not start")
                await asyncio.sleep(0.01)
        monkeypatch.setenv("LLM_BASE_URL", f"http://127.0.0.1:{port}/v1")
        monkeypatch.delenv("EMBED_BASE_URL", raising=False)
        config = configuration()
        provider = Provider(config)
        response = await provider.client.get(f"http://127.0.0.1:{port}/v1/models")
        assert response.status_code == 200
        budget = Budget(config["limits"])
        messages = [{"role": "user", "content": "MOCK_GET_ACCOUNT MOCK_SLOW"}]
        with Trace("loopback-free", config) as trace:
            plan = await provider.plan(messages, tool_schemas(), budget)
            call = plan["tool_calls"][0]
            assert call["function"]["name"] == "get_account"
            messages += [plan, {"role": "tool", "tool_call_id": call["id"], "content": '{"plan":"Team"}'}]
            output = provider.stream(messages, budget)
            fragment = await asyncio.wait_for(anext(output), 3)
            assert fragment.strip()
            await output.aclose()
            assert len(await provider.embed("fictional loopback test")) == 256
        assert trace.llm[-1]["status"] != "completed"
        assert trace.llm[-1]["ttft_seconds"] is not None
        assert trace.llm[-1]["cost"] is None
        assert len(trace.llm) == 2  # no hidden restart after closing a partial answer
    finally:
        if provider:
            await provider.close()
        server.should_exit = True
        try:
            await asyncio.wait_for(task, 5)
        finally:
            listener.close()


def test_custom_scenarios_include_two_action_repeats_after_failure():
    from nimbus.config import ROOT

    cases = [
        json.loads(line)
        for line in (ROOT / "eval/cases_custom.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert len(cases) >= 12
    assert len({case["case_id"] for case in cases}) == len(cases)
    for category in ("access", "memory", "actions", "injection"):
        assert sum(case["category"] == category for case in cases) >= 2
    recovery_cases = [
        case
        for case in cases
        if case["category"] == "actions"
        and (case.get("fault") or {}).get("type") == "lost_write_response_once"
    ]
    assert len(recovery_cases) >= 2
    for case in recovery_cases:
        operations = [step["operation"] for step in case["steps"]]
        assert "confirm_proposal" in operations
        assert operations.index("repeat_confirmation") > operations.index("confirm_proposal")
        assert case["assertions"]["new_tickets"] == 1
