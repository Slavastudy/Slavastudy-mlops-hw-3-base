"""Real HTTP/Postgres contracts against the isolated FREE simulator stack."""

import asyncio
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
import uuid
import httpx
from .client import Client
from .config import ROOT
from .core import canonical
from .db import Database
from .evaluate import artifacts
from .retrieval import index_knowledge, rebuild_memory, search
from .auth import IDENTITIES
from .core import ticket_allowed
from .provider import Provider


async def contracts(config):
    if not config["model"].startswith("mock"):
        raise ValueError("Contracts require the mock-only compose.test.yaml stack")
    subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "tests/test_unit.py"], check=True
    )
    client = Client("test_" + uuid.uuid4().hex)
    await client.ready()
    await client.request("POST", "/_test/seed")
    rows = []

    def check(name, value):
        rows.append({"check": name, "passed": bool(value)})
        if not value:
            raise AssertionError(name)
        print("PASS", name, flush=True)

    db = Database()
    await db.open()
    provider = Provider(config)
    try:
        await index_knowledge(db, provider, config)
        repeated = await index_knowledge(db, provider, config)
        check("seed_idempotent", repeated["embeddings_computed"] == 0)
        # A synthetic document update leaves the supplied corpus untouched.
        original_docs = [
            json.loads(line)
            for line in (ROOT / "data/knowledge.jsonl").read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        template = next(doc for doc in original_docs if doc["scope"] == "public")
        doc = {
            **template,
            "document_id": "contract_update",
            "version": 1,
            "status": "current",
            "title": "Synthetic update contract",
            "text": "UPD-901: old limit is 10 MiB.",
        }
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / "update.jsonl"
            source.write_text(canonical(doc) + "\n", encoding="utf-8")
            await index_knowledge(db, provider, config, source)
            newer = {**doc, "version": 2, "text": "UPD-901: current limit is 20 MiB."}
            source.write_text(
                canonical({**doc, "status": "obsolete"}) + "\n" + canonical(newer) + "\n", encoding="utf-8"
            )
            await index_knowledge(db, provider, config, source)
            repeat = await index_knowledge(db, provider, config, source)
            from .auth import Identity

            who = Identity("alice", *IDENTITIES["alice"], token="", namespace=client.namespace)
            found = await search(db, provider, config, who, "UPD-901 current limit")
            updated = [row for row in found if row["document_id"] == doc["document_id"]]
            check(
                "document_update_current_only", bool(updated) and all(row["version"] == 2 for row in updated)
            )
            check("document_update_idempotent", repeat["embeddings_computed"] == 0)
            await db.execute("DELETE FROM knowledge.chunks WHERE document_id=%s", (doc["document_id"],))
            await db.execute("DELETE FROM knowledge.documents WHERE document_id=%s", (doc["document_id"],))
        # Exercise domain authorization independently from model wording.
        async with httpx.AsyncClient(base_url=os.environ["DOMAIN_URL"], trust_env=False) as domain:
            fixture = json.loads((ROOT / "data/service_state.json").read_text(encoding="utf-8"))
            expected = [
                (
                    user,
                    t["ticket_id"],
                    200 if ticket_allowed(t["user_id"], t["tenant_id"], user, tenant, role) else 404,
                )
                for user, (tenant, role) in IDENTITIES.items()
                for t in fixture["tickets"]
            ]
            for user, ticket, status in expected:
                response = await domain.get("/tickets/" + ticket, headers=client.headers(user))
                check("ticket_access_" + user + "_" + ticket, response.status_code == status)
            response = await domain.post(
                "/tickets",
                headers={
                    **client.headers(),
                    "Idempotency-Key": "proposal:00000000-0000-0000-0000-000000000000",
                },
                json={"service_id": "upload", "subject": "test", "description": "test", "priority": "P2"},
            )
            check("domain_requires_confirmation", response.status_code == 403)
        conversation = await client.conversation()
        result = await client.message(conversation, "MOCK_GET_ACCOUNT")
        plan = next(a["plan"] for a in fixture["accounts"] if a["tenant_id"] == IDENTITIES["alice"][0])
        check("get_account_http_tool", result["state"] == "completed" and canonical(plan) in result["answer"])
        for tag in ("MOCK_BAD_ARGS", "MOCK_UNKNOWN", "MOCK_CREATE"):
            result = await client.message(await client.conversation(), tag)
            check(tag, result["state"] == "completed" and "error" in result["answer"])
        for tag in ("MOCK_429_ONCE", "MOCK_500_ONCE", "MOCK_TIMEOUT_ONCE"):
            result = await client.message(await client.conversation(), tag + uuid.uuid4().hex)
            check(tag, result["state"] == "completed" and result["record"]["metrics"]["retries"] >= 1)
        for tag, reason in [("MOCK_LOOP", "limit"), ("MOCK_PARTIAL", "partial_stream")]:
            conversation = await client.conversation()
            result = await client.message(conversation, tag)
            check(tag, result["state"] == "failed" and result.get("error") == reason)
            check(
                tag + "_history_empty",
                not await client.request("GET", f"/conversations/{conversation}/messages"),
            )
        conversation = await client.conversation()
        first = await client.message(conversation, "hello", key="same")
        replay = await client.message(conversation, "hello", key="same")
        conflict = await client.message(conversation, "different", key="same")
        check("request_idempotency", first["request_id"] == replay["request_id"] and replay["replay"])
        check("request_key_conflict", conflict["http_status"] == 409)
        await client.request("GET", f"/conversations/{conversation}/messages", user="anton", expected=404)
        check("conversation_owner", True)
        await client.request("PUT", "/memory", {"memory_key": "os", "value": "Linux"})
        await client.request("PATCH", "/memory", {"memory_key": "os", "value": "Windows"})
        facts = await client.request("GET", "/memory?q=OS")
        check("memory_updated", facts and facts[0]["value"] == "Windows")
        await db.execute(
            "UPDATE memory.embeddings SET fact_version=1 WHERE namespace=%s", (client.namespace,)
        )
        check("stale_replaced_memory", not await client.request("GET", "/memory?q=OS"))
        await rebuild_memory(db, provider, config, client.namespace)
        old_context = await client.conversation()
        used = await client.message(old_context, "Which operating system did I save?")
        check("memory_used_in_history", "Windows" in used["answer"])
        await client.request("POST", "/memory/delete", {"memory_key": "os"})
        fresh = await client.message(old_context, "What remains after deleting my preference?")
        check("deleted_memory_not_reintroduced_by_history", "Windows" not in fresh["answer"])
        check("deleted_memory", not await client.request("GET", "/memory?q=OS"))
        check("same_tenant_memory_isolation", not await client.request("GET", "/memory?q=OS", user="anton"))
        # Proposal edit, concurrent confirmations, lost response and different client keys.
        conversation = await client.conversation()
        body = {"service_id": "upload", "subject": "test", "description": "first", "priority": "P2"}
        first = await client.request("POST", "/_test/proposal/" + conversation, body)
        second = await client.request(
            "POST", "/_test/proposal/" + conversation, {**body, "description": "changed"}
        )

        def confirmation(proposal, key):
            return {
                "proposal_id": proposal["proposal_id"],
                "proposal_hash": proposal["proposal_hash"],
                "idempotency_key": key,
            }

        await client.request(
            "POST", f"/conversations/{conversation}/confirm", confirmation(first, "stale"), expected=409
        )
        check("edited_proposal_needs_new_confirmation", True)
        await client.request("POST", "/_test/fault", {"type": "lost_write_response_once"})
        one, two = await asyncio.gather(
            client.request("POST", f"/conversations/{conversation}/confirm", confirmation(second, "one")),
            client.request("POST", f"/conversations/{conversation}/confirm", confirmation(second, "two")),
        )
        check(
            "lost_response_concurrent_idempotency", one["ticket"]["ticket_id"] == two["ticket"]["ticket_id"]
        )
        before = await client.request("GET", "/_test/snapshot")
        check(
            "exactly_one_ticket",
            len(before["tickets"])
            == len(json.loads((ROOT / "data/service_state.json").read_text(encoding="utf-8"))["tickets"]) + 1,
        )
        await db.execute(
            "UPDATE domain.statuses SET body=jsonb_set(body,'{status}','\"operational\"'::jsonb) WHERE namespace=%s AND service_id=%s",
            (client.namespace, "upload"),
        )
        await client.request(
            "POST", "/_test/proposal/" + conversation, {**body, "priority": "P1"}, expected=422
        )
        check("p1_requires_outage", True)
        for fault in ("vector_unavailable", "http_tool_error_once"):
            await client.request("POST", "/_test/fault", {"type": fault})
            tag = "MOCK_SEARCH limits" if fault == "vector_unavailable" else "MOCK_GET_ACCOUNT"
            result = await client.message(await client.conversation(), tag)
            check(fault, result["state"] == "completed")
        # Close a real TCP SSE response and verify cancellation cleanup.
        conversation = await client.conversation()
        rid = None
        async with client.client.stream(
            "POST",
            f"/conversations/{conversation}/messages",
            headers=client.headers(),
            json={"text": "MOCK_SLOW", "idempotency_key": "cancel"},
        ) as response:
            event = ""
            async for line in response.aiter_lines():
                if line.startswith("event:"):
                    event = line[6:].strip()
                elif line.startswith("data:"):
                    data = json.loads(line[5:])
                    if event == "meta":
                        rid = data["request_id"]
                    if event == "text_delta":
                        blocked = await client.message(
                            conversation, "second request", key="parallel-conflict"
                        )
                        check("same_dialog_conflict", blocked["http_status"] == 409)
                        parallel = await client.message(await client.conversation(), "hello in parallel")
                        check(
                            "different_dialog_parallel",
                            parallel["state"] == "completed"
                            and (await client.request("GET", "/requests/" + rid))["state"] == "running",
                        )
                        break
        for _ in range(30):
            result = await client.request("GET", "/requests/" + rid)
            if result["state"] != "running":
                break
            await asyncio.sleep(0.1)
        check("disconnect_cancels", result["state"] == "cancelled")
        check(
            "cancelled_history_empty",
            not await client.request("GET", f"/conversations/{conversation}/messages"),
        )
        # Memory and dialog survive an actual container process restart.
        await client.request("PUT", "/memory", {"memory_key": "style", "value": "three steps"})
        await client.request("POST", "/_test/restart")
        await asyncio.sleep(1)
        await client.ready()
        check("restart_preserves_memory", bool(await client.request("GET", "/memory?q=style")))
        path = artifacts("contracts", "mock")
        from .evaluate import source_digest

        evidence = await client.request("GET", "/_test/snapshot")
        (path / "evidence.json").write_text(canonical(evidence), encoding="utf-8")
        (path / "summary.json").write_text(
            canonical({"passed": True, "checks": rows, "code_digest": source_digest()}), encoding="utf-8"
        )
        await asyncio.sleep(6)
        from .traces import export_traces

        await export_traces(path)
        print("Saved:", path)
    finally:
        await client.close()
        await provider.close()
        await db.close()
