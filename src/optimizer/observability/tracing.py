"""OpenTelemetry spans (section 10), stored in the run log.

Every graph node, agent model call and tool call is a span. Finished spans are
written into runs/<run_id>.jsonl as "span" events (trace/span/parent IDs, start,
end, attributes). That keeps the run log the single source of truth: scheduled
CI runs have traces too, and `optimizer ingest` later loads them into the local
Tempo for the trace view (monitoring/).

OPTIMIZER_OTEL_CONSOLE=1 also prints spans, for debugging.
"""

from __future__ import annotations

import functools
import inspect
import os
from typing import Any

from opentelemetry import trace

_configured = False
_run_log: Any = None  # the RunLog spans are written to; set per run


def attach_run_log(run_log: Any) -> None:
    """Send finished spans to this run's log (call when a run starts or resumes).

    Args:
        run_log: The run's RunLog, or None to stop recording.
    """
    global _run_log
    _run_log = run_log


def _span_record(span) -> dict:
    """Convert a finished span into a run-log event.

    Args:
        span: A finished OpenTelemetry span.

    Returns:
        The span's name, IDs, timing and attributes.
    """
    ctx = span.get_span_context()
    return {"name": span.name, "trace_id": f"{ctx.trace_id:032x}", "span_id": f"{ctx.span_id:016x}",
            "parent_id": f"{span.parent.span_id:016x}" if span.parent else None,
            "start_ns": span.start_time, "end_ns": span.end_time,
            "duration_ms": round((span.end_time - span.start_time) / 1e6, 1),
            "status": span.status.status_code.name, "attributes": dict(span.attributes or {})}


def setup_tracing() -> None:
    """Install the SDK once per process. Without it spans are free no-ops (tests).


    """
    global _configured
    if _configured:
        return
    from opentelemetry.sdk.trace import SpanProcessor, TracerProvider

    class RunLogSpans(SpanProcessor):
        def on_end(self, span) -> None:  # runs on whichever thread ended the span
            """Write a finished span to the current run log, if any.

            Args:
                span: The finished span.
            """
            if _run_log is not None:
                _run_log.event("span", **_span_record(span))

    provider = TracerProvider()
    provider.add_span_processor(RunLogSpans())
    if os.environ.get("OPTIMIZER_OTEL_CONSOLE") == "1":
        from opentelemetry.sdk.trace.export import ConsoleSpanExporter, SimpleSpanProcessor
        provider.add_span_processor(SimpleSpanProcessor(ConsoleSpanExporter()))
    trace.set_tracer_provider(provider)
    _configured = True


tracer = trace.get_tracer("optimizer")


def traced_node(name: str):
    """Decorator: wrap a (sync or async) graph node in a span named node.<name>.

    Args:
        name: Node name used in the span name.

    Returns:
        The decorator.
    """
    def deco(fn):
        """Wrap a function in the node span.

        Args:
            fn: The node function.

        Returns:
            The wrapped function.
        """
        if inspect.iscoroutinefunction(fn):
            @functools.wraps(fn)
            async def a(*args, **kwargs):
                """Run the async node inside its span.

                Args:
                    *args: Passed to the node.
                    **kwargs: Passed to the node.

                Returns:
                    The node's result.
                """
                with tracer.start_as_current_span(f"node.{name}"):
                    return await fn(*args, **kwargs)
            return a

        @functools.wraps(fn)
        def s(*args, **kwargs):
            """Run the sync node inside its span.

            Args:
                *args: Passed to the node.
                **kwargs: Passed to the node.

            Returns:
                The node's result.
            """
            with tracer.start_as_current_span(f"node.{name}"):
                return fn(*args, **kwargs)
        return s
    return deco
