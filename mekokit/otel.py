"""Export decision traces as OpenTelemetry spans.

Each decision (one Meko conversation) becomes a trace: a root span for the decision and one
child span per step (agent turn, retrieval, memory write, tool call, checkpoint, failure),
with the step's own timing. Model turns carry the OpenTelemetry GenAI attributes
(gen_ai.request.model, gen_ai.usage.input_tokens / output_tokens), and every span carries
meko.conversation_id, so a span in any OTel backend leads back to the trace in Meko.

    OTEL_EXPORTER_OTLP_ENDPOINT=http://localhost:4318   # Jaeger, Tempo, Honeycomb, Langfuse … (OTLP/HTTP)

Without an endpoint, spans are written as JSON lines to <data dir>/otel_spans.jsonl.
Needs opentelemetry-sdk (and opentelemetry-exporter-otlp-proto-http for an endpoint).
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any


def available() -> bool:
    try:
        import opentelemetry.sdk.trace  # noqa: F401
        return True
    except ImportError:
        return False


class _JsonlExporter:
    """Writes finished spans as one JSON object per line (OTLP-like fields)."""

    def __init__(self, path: Path):
        self.path = path

    def export(self, spans) -> Any:
        from opentelemetry.sdk.trace.export import SpanExportResult
        with self.path.open("a") as f:
            for s in spans:
                f.write(json.dumps({"trace_id": f"{s.context.trace_id:032x}", "span_id": f"{s.context.span_id:016x}",
                                    "parent_span_id": f"{s.parent.span_id:016x}" if s.parent else None, "name": s.name,
                                    "start_time_unix_nano": s.start_time, "end_time_unix_nano": s.end_time,
                                    "status": s.status.status_code.name, "attributes": dict(s.attributes or {})}) + "\n")
        return SpanExportResult.SUCCESS

    def shutdown(self) -> None:
        pass

    def force_flush(self, timeout_millis: int = 30000) -> bool:
        return True


class OtelExporter:
    def __init__(self, service: str, data_dir: str):
        from opentelemetry.sdk.resources import Resource
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import BatchSpanProcessor, SimpleSpanProcessor
        self.provider = TracerProvider(resource=Resource.create({"service.name": service}))
        endpoint = os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT")
        if endpoint:
            from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
            exporter = OTLPSpanExporter(endpoint=endpoint.rstrip("/") + "/v1/traces")
            self.target = endpoint
            self.provider.add_span_processor(BatchSpanProcessor(exporter))
        else:
            self.path = Path(data_dir) / "otel_spans.jsonl"
            self.target = str(self.path)
            self.provider.add_span_processor(SimpleSpanProcessor(_JsonlExporter(self.path)))
        self.tracer = self.provider.get_tracer("mekokit")
        self.spans = 0

    def export_case(self, case_id: str, title: str, steps: list[dict], outcome: str = "") -> int:
        """One OTel trace for one decision, built from its recorded steps (with their real timings)."""
        from opentelemetry import trace
        from opentelemetry.trace import Status, StatusCode
        if not steps:
            return 0
        ns = lambda t: int(float(t) * 1e9)  # noqa: E731
        start = min(float(s.get("created") or 0) - float(s.get("ms") or 0) / 1000 for s in steps)
        end = max(float(s.get("created") or 0) for s in steps)
        root = self.tracer.start_span(title, start_time=ns(start),
                                      attributes={"meko.conversation_id": case_id, "decision.outcome": outcome,
                                                  "decision.steps": len(steps)})
        ctx = trace.set_span_in_context(root)
        n = 1
        for s in steps:
            t_end = float(s.get("created") or end)
            t_start = t_end - float(s.get("ms") or 0) / 1000
            attrs = {"meko.conversation_id": case_id, "step.n": int(s.get("n") or 0), "step.kind": s.get("kind") or "",
                     "agent.name": s.get("agent") or "", "step.reasoning": (s.get("reasoning") or "")[:500]}
            tin, tout = int(s.get("tokens_in") or 0), int(s.get("tokens_out") or 0)
            if tin or tout:
                attrs.update({"gen_ai.operation.name": "chat", "gen_ai.usage.input_tokens": tin,
                              "gen_ai.usage.output_tokens": tout})
                if s.get("model"):
                    attrs["gen_ai.request.model"] = s["model"]
            sp = self.tracer.start_span(f"{s.get('agent') or 'step'} · {s.get('label') or ''}", context=ctx,
                                        start_time=ns(t_start), attributes=attrs)
            if s.get("kind") in ("error", "denied"):
                sp.set_status(Status(StatusCode.ERROR, (s.get("reasoning") or "")[:200]))
            sp.end(end_time=ns(t_end))
            n += 1
        root.end(end_time=ns(end))
        self.provider.force_flush()
        self.spans += n
        return n
