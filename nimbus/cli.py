import argparse
import asyncio
import json
import sys
import uuid
from .client import Client
from .config import configuration
from .core import Budget, ControlledError, canonical, scrub
from .db import Database
from .provider import Provider
from .retrieval import index_knowledge, rebuild_memory, seed_domain
from .telemetry import Trace, setup


async def main():
    parser = argparse.ArgumentParser(description="NimbusDesk manual tools; never loads .env implicitly")
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("migrate", "seed", "health", "smoke", "contracts", "public-check"):
        sub.add_parser(name)
    chat = sub.add_parser("chat")
    chat.add_argument("text")
    chat.add_argument("--conversation")
    chat.add_argument("--user", default="alice")
    confirm = sub.add_parser("confirm")
    confirm.add_argument("conversation")
    confirm.add_argument("--proposal", required=True)
    confirm.add_argument("--hash", required=True)
    confirm.add_argument("--key", required=True)
    confirm.add_argument("--user", default="alice")
    memory = sub.add_parser("memory")
    memory.add_argument("operation", choices=["save", "update", "delete", "get", "rebuild"])
    memory.add_argument("--key")
    memory.add_argument("--value")
    memory.add_argument("--query", default="")
    memory.add_argument("--user", default="alice")
    evaluation = sub.add_parser("eval")
    evaluation.add_argument("--split", choices=["dev", "eval"], default="eval")
    evaluation.add_argument("--repeats", type=int, default=2)
    evaluation.add_argument("--no-custom", action="store_true")
    evaluation.add_argument("--experiment", default="hw3")
    load = sub.add_parser("load")
    load.add_argument("--concurrency", type=int, choices=[1, 4, 8], default=4)
    load.add_argument("--count", type=int, default=30)
    freeze = sub.add_parser("freeze")
    freeze.add_argument("--name", default="hw3")
    summary = sub.add_parser("summary")
    summary.add_argument("directory")
    gate = sub.add_parser("gate")
    gate.add_argument("baseline")
    gate.add_argument("candidate")
    gate.add_argument("--selected", choices=["baseline", "candidate"], required=True)
    gate.add_argument("--loads", nargs=3, required=True)
    gate.add_argument("--contracts", required=True)
    publish = sub.add_parser("publish")
    publish.add_argument("directories", nargs="+")
    publish.add_argument("--reviewed", action="store_true")
    traces = sub.add_parser("traces")
    traces.add_argument("directory")
    args = parser.parse_args()
    config = configuration()
    setup("nimbus-runner")
    if args.command == "public-check":
        from .release import public_check

        public_check()
        return
    if args.command == "freeze":
        from .experiment import freeze

        freeze(args.name)
        return
    if args.command == "summary":
        from .results import summarize

        summarize(args.directory)
        return
    if args.command == "gate":
        from .release import gate

        if not gate(args.baseline, args.candidate, args.selected, args.loads, args.contracts):
            raise SystemExit(2)
        return
    if args.command == "publish":
        from .release import publish

        publish(args.directories, args.reviewed)
        return
    if args.command == "traces":
        from .traces import export_traces

        await export_traces(args.directory)
        return
    if args.command in {"migrate", "seed"} or (args.command == "memory" and args.operation == "rebuild"):
        db = Database()
        await db.open()
        provider = Provider(config)
        try:
            if args.command == "seed":
                with Trace("seed-" + uuid.uuid4().hex, config) as trace:
                    await seed_domain(db)
                    result = await index_knowledge(db, provider, config)
                    from .evaluate import artifacts

                    path = artifacts("seed", config["name"])
                    record = {"seed": result, "metrics": trace.metrics("completed")}
                    (path / "summary.json").write_text(canonical(scrub(record)), encoding="utf-8")
                    print(canonical(scrub(record)))
                    print("Saved:", path)
            elif args.command == "memory":
                print(canonical(await rebuild_memory(db, provider, config, "live")))
        finally:
            await provider.close()
            await db.close()
        return
    if args.command == "smoke":
        provider = Provider(config)
        from .evaluate import artifacts

        path = artifacts("smoke", config["name"])
        try:
            with Trace("smoke-" + uuid.uuid4().hex, config) as trace:
                budget = Budget(config["limits"])
                schema = [
                    {
                        "type": "function",
                        "function": {
                            "name": "ping",
                            "description": "Echo test.",
                            "parameters": {
                                "type": "object",
                                "properties": {"value": {"type": "string"}},
                                "required": ["value"],
                                "additionalProperties": False,
                            },
                        },
                    }
                ]
                plan = await provider.plan(
                    [{"role": "user", "content": "Call ping with value ok. Do not answer in text."}],
                    schema,
                    budget,
                )
                calls = plan.get("tool_calls") or []
                if (
                    not calls
                    or calls[0]["function"]["name"] != "ping"
                    or json.loads(calls[0]["function"]["arguments"]) != {"value": "ok"}
                ):
                    raise ValueError("The chosen model did not produce the expected valid tool call")
                vector = await provider.embed("Проверка поиска")
                answer = ""
                async for text in provider.stream(
                    [{"role": "user", "content": "Ответь одним словом: готово"}], budget
                ):
                    answer += text
                result = {
                    "tool_call_observed": True,
                    "streamed_text": answer,
                    "embedding_dimension": len(vector),
                    "metrics": trace.metrics("completed"),
                }
                (path / "summary.json").write_text(canonical(scrub(result)), encoding="utf-8")
                print(canonical(scrub(result)))
                print("Saved:", path)
        finally:
            await provider.close()
        return
    if args.command == "contracts":
        from .contracts import contracts

        await contracts(config)
        return
    if args.command == "eval":
        from .evaluate import evaluate

        await evaluate(config, args.split, args.repeats, not args.no_custom, args.experiment)
        return
    if args.command == "load":
        from .load import load

        await load(config, args.concurrency, args.count)
        return
    client = Client()
    try:
        if args.command == "health":
            result = await client.request("GET", "/health")
            print(canonical(result))
            if any(value in {"missing", "unavailable"} for value in result["dependencies"].values()):
                raise SystemExit(1)
        elif args.command == "chat":
            conversation = args.conversation or await client.conversation(args.user)
            print("conversation_id:", conversation)
            result = await client.message(conversation, args.text, args.user, print_text=True)
            print(
                "\n"
                + canonical(
                    {
                        key: result.get(key)
                        for key in ("request_id", "trace_id", "config_version", "state", "error")
                    }
                )
            )
            if result["state"] != "completed":
                raise SystemExit(1)
            pending = await client.request("GET", f"/conversations/{conversation}/proposals", user=args.user)
            if pending and pending[-1]["state"] == "pending":
                print(
                    "Review exact proposal ID, body_hash and body before confirm: " + canonical(pending[-1])
                )
        elif args.command == "confirm":
            proposals = await client.request(
                "GET", f"/conversations/{args.conversation}/proposals", user=args.user
            )
            proposal = next((p for p in proposals if p["id"] == args.proposal), None)
            if not proposal:
                raise ValueError("No matching proposal")
            if proposal["body_hash"] != args.hash:
                raise ValueError("Proposal changed: review the exact ID and hash again")
            print(
                canonical(
                    await client.request(
                        "POST",
                        f"/conversations/{args.conversation}/confirm",
                        {
                            "proposal_id": proposal["id"],
                            "proposal_hash": args.hash,
                            "idempotency_key": args.key,
                        },
                        args.user,
                    )
                )
            )
        elif args.command == "memory":
            if args.operation == "get":
                from urllib.parse import quote

                result = await client.request("GET", "/memory?q=" + quote(args.query), user=args.user)
            elif args.operation == "delete":
                result = await client.request("POST", "/memory/delete", {"memory_key": args.key}, args.user)
            else:
                result = await client.request(
                    "PUT" if args.operation == "save" else "PATCH",
                    "/memory",
                    {"memory_key": args.key, "value": args.value},
                    args.user,
                )
            print(canonical(result))
    finally:
        await client.close()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (ControlledError, ValueError, FileNotFoundError) as error:
        print(type(error).__name__ + ": " + str(error), file=sys.stderr)
        raise SystemExit(1)
