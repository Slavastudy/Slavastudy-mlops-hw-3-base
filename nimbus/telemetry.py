import contextvars
import os
import time
from contextlib import contextmanager
from opentelemetry import trace as otel
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from .core import canonical, scrub

CURRENT = contextvars.ContextVar("nimbus_trace", default=None)


def setup(service):
    provider = TracerProvider(resource=Resource.create({"service.name": service}))
    endpoint = os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT", "").rstrip("/")
    if endpoint:
        provider.add_span_processor(
            BatchSpanProcessor(OTLPSpanExporter(endpoint=endpoint + "/v1/traces", timeout=3))
        )
    otel.set_tracer_provider(provider)


class Trace:
    def __init__(self, request_id, config):
        self.request_id, self.config = request_id, config
        self.started = time.perf_counter()
        self.records, self.llm, self.embeddings = [], [], []
        self.ttft = None

    def __enter__(self):
        self.manager = otel.get_tracer("nimbus").start_as_current_span("user.request")
        self.root = self.manager.__enter__()
        self.trace_id = format(self.root.get_span_context().trace_id, "032x")
        self.root.set_attribute("request.id", self.request_id)
        self.root.set_attribute("config.version", self.config["version"])
        self.token = CURRENT.set(self)
        return self

    def __exit__(self, *exc):
        CURRENT.reset(self.token)
        self.manager.__exit__(*exc)

    @contextmanager
    def span(self, name, **attributes):
        start = time.perf_counter()
        record = {"name": name, "attributes": scrub(attributes), "status": "ok"}
        with otel.get_tracer("nimbus").start_as_current_span(name) as span:
            span.set_attribute("request.id", self.request_id)
            try:
                yield record
            except BaseException as error:
                record["status"] = type(error).__name__
                span.set_attribute("outcome", record["status"])
                raise
            finally:
                record["seconds"] = time.perf_counter() - start
                span.set_attribute("evidence", canonical(scrub(record)))
                self.records.append(scrub(record))

    def event(self, name, **attributes):
        safe = scrub(attributes)
        seconds = safe.get("usage", {}).get("seconds", 0)
        self.records.append({"name": name, "attributes": safe, "seconds": seconds, "status": "ok"})
        self.root.add_event(name, {"evidence": canonical(safe)})
        if name.startswith("llm.") or name == "embedding.call":
            span = otel.get_tracer("nimbus").start_span(name, start_time=time.time_ns() - int(seconds * 1e9))
            span.set_attribute("request.id", self.request_id)
            span.set_attribute("evidence", canonical(safe))
            span.end()

    def metrics(self, state):
        costs = [row.get("cost") for row in self.llm + self.embeddings]
        known = all(cost is not None for cost in costs)
        return scrub(
            {
                "request_id": self.request_id,
                "trace_id": self.trace_id,
                "config_version": self.config["version"],
                "config": self.config,
                "state": state,
                "ttft_seconds": self.ttft,
                "duration_seconds": time.perf_counter() - self.started,
                "llm_calls": self.llm,
                "embedding_calls": self.embeddings,
                "llm_requests": len(self.llm),
                "input_tokens": sum(row.get("input_tokens", 0) for row in self.llm),
                "output_tokens": sum(row.get("output_tokens", 0) for row in self.llm),
                "retries": sum(row.get("attempt", 0) > 0 for row in self.llm),
                "tool_retries": sum(
                    r["name"] == "http.domain" and r["attributes"].get("attempt", 0) > 0 for r in self.records
                ),
                "cost": sum(costs) if known else None,
                "known_cost_subtotal": sum(cost for cost in costs if cost is not None),
                "cost_reason": None if known else "Missing tariffs/usage or interrupted provider call",
                "price_currency": os.getenv("PRICE_CURRENCY", ""),
                "price_date": os.getenv("PRICE_DATE", ""),
                "price_source": os.getenv("PRICE_SOURCE", ""),
                "spans": self.records,
            }
        )
