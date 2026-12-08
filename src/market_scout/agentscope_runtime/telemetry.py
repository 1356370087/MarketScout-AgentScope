"""Content-free AgentScope lifecycle tracing, Langfuse Scores, and durable operational metrics.

Native middleware deliberately omits message bodies, tool arguments and exception
text. SQL receipts, not sampled spans, remain the accounting authority.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import queue
import re
import threading
import time
from collections.abc import Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime
from typing import Any

import httpx
from agentscope.middleware import MiddlewareBase
from opentelemetry import context, trace
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import (
    BatchSpanProcessor,
    SpanExporter,
    SpanExportResult,
)
from opentelemetry.sdk.trace.id_generator import RandomIdGenerator
from opentelemetry.sdk.trace.sampling import ParentBased, TraceIdRatioBased
from opentelemetry.trace import Status, StatusCode
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator

from market_scout.configuration import Configuration

logger = logging.getLogger(__name__)

_TRACEPARENT_RE = re.compile(r"^00-[0-9a-f]{32}-[0-9a-f]{16}-[0-9a-f]{2}$")
_PROPAGATOR = TraceContextTextMapPropagator()
_FORCED_TRACE_ID: ContextVar[int | None] = ContextVar(
    "marketscout_forced_trace_id", default=None
)
_STOP = object()


def run_trace_id_hex(run_id: str) -> str:
    """Derive a deterministic 32-hex W3C/Langfuse trace ID from a run ID."""
    digest_hex = hashlib.sha256(str(run_id).encode("utf-8")).digest()[:16].hex()
    if set(digest_hex) == {"0"}:
        return "1" + digest_hex[1:]
    return digest_hex


def run_trace_id_int(run_id: str) -> int:
    """Return the deterministic 128-bit integer trace ID for a run."""
    return int(run_trace_id_hex(run_id), 16)


def is_valid_traceparent(value: str | None) -> bool:
    """Return whether value matches W3C traceparent format with non-zero IDs."""
    if not isinstance(value, str):
        return False
    candidate = value.strip().lower()
    if not _TRACEPARENT_RE.match(candidate):
        return False
    _, trace_hex, span_hex, _ = candidate.split("-")
    return set(trace_hex) != {"0"} and set(span_hex) != {"0"}


def is_run_sampled(run_id: str, sample_rate: float) -> bool:
    """Apply the same deterministic TraceIdRatioBased sampling decision to spans and scores."""
    rate = max(0.0, min(1.0, float(sample_rate)))
    if rate <= 0.0:
        return False
    if rate >= 1.0:
        return True
    sampler = TraceIdRatioBased(rate)
    return sampler.should_sample(
        parent_context=None,
        trace_id=run_trace_id_int(run_id),
        name="research.run",
    ).decision.is_sampled()


def _record_export_error(component: str, operation: str) -> None:
    """Increment the fail-open Prometheus observability export error counter."""
    try:
        from market_scout.observability.telemetry import get_prometheus_metrics

        metrics = get_prometheus_metrics(Configuration.from_runnable_config(None))
        if metrics is not None:
            metrics.observe_export_error(component, operation)
    except Exception:  # noqa: BLE001 - self-telemetry must never raise
        pass


class _RunIdGenerator(RandomIdGenerator):
    """Use the active run's deterministic trace ID for root spans when bound."""

    def generate_trace_id(self) -> int:
        forced = _FORCED_TRACE_ID.get()
        if forced:
            return forced
        return super().generate_trace_id()

    def is_trace_id_random(self) -> bool:
        return True


class _MonitoredSpanExporter(SpanExporter):
    """Wrap an OTLP exporter to surface delivery failures to Prometheus."""

    def __init__(self, inner: SpanExporter, component: str) -> None:
        self._inner = inner
        self._component = component

    def export(self, spans: Sequence[ReadableSpan]) -> SpanExportResult:
        try:
            result = self._inner.export(spans)
        except Exception as exc:  # noqa: BLE001 - fail-open export wrapper
            logger.warning(
                "Observability %s OTLP export failed: %s",
                self._component,
                type(exc).__name__,
            )
            _record_export_error(self._component, "export")
            return SpanExportResult.FAILURE
        if result != SpanExportResult.SUCCESS:
            _record_export_error(self._component, "export")
        return result

    def shutdown(self) -> None:
        self._inner.shutdown()

    def force_flush(self, timeout_millis: int = 30000) -> bool:
        return self._inner.force_flush(timeout_millis=timeout_millis)


class _LangfuseScoreDispatcher:
    """Lightweight fail-open async queue posting idempotent scores to /api/public/scores."""

    def __init__(
        self,
        *,
        base_url: str,
        auth_header: str,
        environment: str,
        sample_rate: float,
        max_queue_size: int = 2048,
        timeout_seconds: float = 5.0,
    ) -> None:
        self.endpoint = base_url.rstrip("/") + "/api/public/scores"
        self.auth_header = auth_header
        self.environment = environment
        self.sample_rate = float(sample_rate)
        self.timeout_seconds = timeout_seconds
        self._queue: queue.Queue[Any] = queue.Queue(maxsize=max_queue_size)
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._closed = False

    def _ensure_worker(self) -> None:
        with self._lock:
            if self._closed or (self._thread is not None and self._thread.is_alive()):
                return
            self._thread = threading.Thread(
                target=self._run,
                name="marketscout-langfuse-scores",
                daemon=True,
            )
            self._thread.start()

    def _run(self) -> None:
        client = httpx.Client(timeout=self.timeout_seconds)
        try:
            while True:
                item = self._queue.get()
                try:
                    if item is _STOP:
                        return
                    if isinstance(item, threading.Event):
                        item.set()
                        continue
                    response = client.post(
                        self.endpoint,
                        json=item,
                        headers={
                            "Authorization": self.auth_header,
                            "Content-Type": "application/json",
                        },
                    )
                    if response.status_code >= 400:
                        logger.warning(
                            "Langfuse score export returned HTTP %s",
                            response.status_code,
                        )
                        _record_export_error("langfuse", "score")
                except Exception as exc:  # noqa: BLE001 - fail-open background sender
                    logger.warning(
                        "Langfuse score export failed: %s", type(exc).__name__
                    )
                    _record_export_error("langfuse", "score")
                finally:
                    self._queue.task_done()
        finally:
            client.close()

    def enqueue(self, payload: dict[str, Any]) -> bool:
        with self._lock:
            if self._closed:
                return False
        self._ensure_worker()
        try:
            self._queue.put_nowait(payload)
            return True
        except queue.Full:
            logger.debug("Langfuse score queue full; dropping score")
            _record_export_error("langfuse", "score_dropped")
            return False

    def flush(self, timeout_seconds: float = 5.0) -> bool:
        with self._lock:
            thread = self._thread
            if thread is None or not thread.is_alive():
                return True
        marker = threading.Event()
        try:
            self._queue.put(marker, timeout=min(1.0, timeout_seconds))
        except queue.Full:
            return False
        return marker.wait(timeout=timeout_seconds)

    def shutdown(self, timeout_seconds: float = 5.0) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            thread = self._thread
        if thread is None or not thread.is_alive():
            return
        try:
            self._queue.put(_STOP, timeout=min(1.0, timeout_seconds))
        except queue.Full:
            return
        thread.join(timeout=timeout_seconds)


class _ProviderManager:
    """Process-level dynamic OTel + Langfuse provider keyed by active config fingerprint."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._fingerprint: tuple[Any, ...] | None = None
        self._initialized = False
        self._provider: TracerProvider | None = None
        self._scores: _LangfuseScoreDispatcher | None = None
        self._cfg_meta: dict[str, str] = {}
        self._warned_missing_creds_for: tuple[Any, ...] | None = None
        self._hits = 0
        self._misses = 0

    @staticmethod
    def _fingerprint_for(
        cfg: Configuration,
    ) -> tuple[tuple[Any, ...] | None, bool]:
        if not cfg.observability_enabled or not (cfg.otel_enabled or cfg.langfuse_enabled):
            return None, False
        has_langfuse_creds = bool(cfg.langfuse_public_key and cfg.langfuse_secret_key)
        missing_creds = bool(cfg.langfuse_enabled and not has_langfuse_creds)
        langfuse_active = bool(cfg.langfuse_enabled and has_langfuse_creds)
        if not cfg.otel_enabled and not langfuse_active:
            return None, missing_creds
        cred_hash = (
            hashlib.sha256(
                f"{cfg.langfuse_public_key}:{cfg.langfuse_secret_key}".encode("utf-8")
            ).hexdigest()
            if langfuse_active
            else ""
        )
        return (
            bool(cfg.otel_enabled),
            cfg.otel_service_name,
            (cfg.otel_exporter_otlp_endpoint or "").rstrip("/"),
            langfuse_active,
            cfg.langfuse_base_url.rstrip("/"),
            cfg.langfuse_environment,
            cfg.langfuse_release or "",
            float(cfg.langfuse_sample_rate),
            cred_hash,
        ), missing_creds

    @staticmethod
    def _retire_async(
        old_provider: TracerProvider | None,
        old_scores: _LangfuseScoreDispatcher | None,
    ) -> None:
        if old_provider is None and old_scores is None:
            return

        def _close() -> None:
            if old_scores is not None:
                try:
                    old_scores.shutdown(timeout_seconds=5.0)
                except Exception:  # noqa: BLE001
                    pass
            if old_provider is not None:
                try:
                    old_provider.force_flush(timeout_millis=5000)
                except Exception:  # noqa: BLE001
                    pass
                try:
                    old_provider.shutdown()
                except Exception:  # noqa: BLE001
                    pass

        threading.Thread(
            target=_close,
            name="marketscout-telemetry-retire",
            daemon=True,
        ).start()

    @staticmethod
    def _build(
        cfg: Configuration,
    ) -> tuple[TracerProvider, _LangfuseScoreDispatcher | None]:
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import (
            OTLPSpanExporter,
        )

        resource_attrs: dict[str, Any] = {
            "service.name": cfg.otel_service_name,
            "service.namespace": "marketscout",
            "deployment.environment.name": cfg.langfuse_environment,
        }
        if cfg.langfuse_release:
            resource_attrs["service.version"] = cfg.langfuse_release
        value = TracerProvider(
            resource=Resource.create(resource_attrs),
            sampler=ParentBased(TraceIdRatioBased(cfg.langfuse_sample_rate)),
            id_generator=_RunIdGenerator(),
        )
        if cfg.otel_enabled:
            endpoint = (
                cfg.otel_exporter_otlp_endpoint or "http://localhost:4318"
            ).rstrip("/")
            if not endpoint.endswith("/v1/traces"):
                endpoint += "/v1/traces"
            value.add_span_processor(
                BatchSpanProcessor(
                    _MonitoredSpanExporter(OTLPSpanExporter(endpoint=endpoint), "otel")
                )
            )
        scores: _LangfuseScoreDispatcher | None = None
        if cfg.langfuse_enabled and cfg.langfuse_public_key and cfg.langfuse_secret_key:
            token = base64.b64encode(
                f"{cfg.langfuse_public_key}:{cfg.langfuse_secret_key}".encode("utf-8")
            ).decode("ascii")
            auth_header = "Basic " + token
            value.add_span_processor(
                BatchSpanProcessor(
                    _MonitoredSpanExporter(
                        OTLPSpanExporter(
                            endpoint=cfg.langfuse_base_url.rstrip("/")
                            + "/api/public/otel/v1/traces",
                            headers={
                                "Authorization": auth_header,
                                "x-langfuse-ingestion-version": "4",
                            },
                        ),
                        "langfuse",
                    )
                )
            )
            scores = _LangfuseScoreDispatcher(
                base_url=cfg.langfuse_base_url,
                auth_header=auth_header,
                environment=cfg.langfuse_environment,
                sample_rate=cfg.langfuse_sample_rate,
            )
        return value, scores

    def _sync(self) -> tuple[TracerProvider | None, _LangfuseScoreDispatcher | None]:
        cfg = Configuration.from_runnable_config(None)
        fp, missing_creds = self._fingerprint_for(cfg)
        old_provider = None
        old_scores = None
        with self._lock:
            if missing_creds and self._warned_missing_creds_for != (
                cfg.langfuse_base_url,
                cfg.langfuse_environment,
            ):
                logger.warning("Native Langfuse export disabled: credentials unavailable")
                self._warned_missing_creds_for = (
                    cfg.langfuse_base_url,
                    cfg.langfuse_environment,
                )
            if self._initialized and fp == self._fingerprint:
                self._hits += 1
                return self._provider, self._scores
            self._misses += 1
            old_provider, old_scores = self._provider, self._scores
            if fp is None:
                self._provider = None
                self._scores = None
                self._cfg_meta = {}
            else:
                self._provider, self._scores = self._build(cfg)
                self._cfg_meta = {
                    "environment": cfg.langfuse_environment,
                    "release": cfg.langfuse_release or "",
                    "sample_rate": str(cfg.langfuse_sample_rate),
                }
            self._fingerprint = fp
            self._initialized = True
            current_provider, current_scores = self._provider, self._scores
        self._retire_async(old_provider, old_scores)
        return current_provider, current_scores

    def __call__(self) -> TracerProvider | None:
        """Configure trusted process-level destinations, never user-supplied secrets."""
        current, _ = self._sync()
        return current

    def score_dispatcher(self) -> _LangfuseScoreDispatcher | None:
        _, scores = self._sync()
        return scores

    def active_metadata(self) -> dict[str, str]:
        with self._lock:
            return dict(self._cfg_meta)

    def current_if_initialized(
        self,
    ) -> tuple[TracerProvider | None, _LangfuseScoreDispatcher | None]:
        with self._lock:
            if not self._initialized:
                return None, None
            return self._provider, self._scores

    def cache_info(self):
        from functools import _CacheInfo

        with self._lock:
            return _CacheInfo(
                self._hits,
                self._misses,
                1,
                1 if self._initialized else 0,
            )

    def cache_clear(self) -> None:
        with self._lock:
            old_provider, old_scores = self._provider, self._scores
            self._provider = None
            self._scores = None
            self._fingerprint = None
            self._initialized = False
            self._cfg_meta = {}
            self._warned_missing_creds_for = None
        if old_scores is not None:
            try:
                old_scores.shutdown(timeout_seconds=2.0)
            except Exception:  # noqa: BLE001
                pass
        if old_provider is not None:
            try:
                old_provider.shutdown()
            except Exception:  # noqa: BLE001
                pass


provider = _ProviderManager()


def _observation_type(name: str) -> str:
    if name in {"agent.reply", "research.run", "team.worker"}:
        return "agent"
    if name.startswith("stage."):
        return "chain"
    if name == "native.model" or name.startswith(("native.model:", "gateway.model")):
        return "generation"
    if name == "native.tool" or name.startswith(("native.tool:", "gateway.tool")):
        return "tool"
    return "span"


def _json_attr(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _set_langfuse_metadata(
    span: Any,
    metadata: Mapping[str, Any],
    *,
    scope: str = "observation",
) -> None:
    prefix = (
        "langfuse.trace.metadata"
        if scope == "trace"
        else "langfuse.observation.metadata"
    )
    for key, value in metadata.items():
        if value is None or value == "":
            continue
        if isinstance(value, (str, int, float, bool)):
            span.set_attribute(f"{prefix}.{key}", _json_attr(value))


def _set_span_error(span: Any, error_type: str, *, level: str = "ERROR") -> None:
    safe_type = str(error_type or "error")[:80]
    span.set_attribute("error.type", safe_type)
    span.set_attribute("langfuse.observation.level", level)
    span.set_attribute("langfuse.observation.status_message", safe_type)
    if level == "ERROR":
        span.set_status(Status(StatusCode.ERROR))


def extract_parent_context(traceparent: str | None):
    """Extract a W3C remote parent context from a validated traceparent header."""
    if not isinstance(traceparent, str) or not is_valid_traceparent(traceparent):
        return None
    return _PROPAGATOR.extract({"traceparent": traceparent.strip().lower()})


def current_traceparent(run_id: str) -> str:
    """Serialize the active native OTel span or fall back to deterministic run trace ID."""
    span = trace.get_current_span()
    ctx = span.get_span_context() if span is not None else None
    if ctx is not None and ctx.is_valid:
        flags = "01" if ctx.trace_flags.sampled else "00"
        return f"00-{ctx.trace_id:032x}-{ctx.span_id:016x}-{flags}"
    carrier: dict[str, str] = {}
    try:
        _PROPAGATOR.inject(carrier)
        if is_valid_traceparent(carrier.get("traceparent")):
            return carrier["traceparent"]
    except Exception:  # noqa: BLE001
        pass
    trace_hex = run_trace_id_hex(run_id)
    span_hex = os.urandom(8).hex()
    if set(span_hex) == {"0"}:
        span_hex = "1" + span_hex[1:]
    try:
        cfg = Configuration.from_runnable_config(None)
        sampled = is_run_sampled(run_id, cfg.langfuse_sample_rate)
    except Exception:  # noqa: BLE001
        sampled = True
    return f"00-{trace_hex}-{span_hex}-{'01' if sampled else '00'}"


def start_span(
    name: str,
    *,
    run_id: str,
    task_id: str,
    role: str = "unknown",
    user_id: str | None = None,
    parent_context: Any = None,
    attributes: Mapping[str, Any] | None = None,
):
    sink = provider()
    if sink is None:
        return trace.INVALID_SPAN
    meta = provider.active_metadata() if isinstance(provider, _ProviderManager) else {}
    span_attributes: dict[str, Any] = {
        "marketscout.run_id": run_id,
        "marketscout.task_id": task_id,
        "gen_ai.agent.name": role or "unknown",
        "session.id": run_id,
        "langfuse.observation.type": _observation_type(name),
    }
    if user_id:
        span_attributes["user.id"] = str(user_id)
    if meta.get("environment"):
        span_attributes["langfuse.environment"] = meta["environment"]
    if meta.get("release"):
        span_attributes["langfuse.release"] = meta["release"]
    if attributes:
        for key, value in attributes.items():
            if value is not None:
                span_attributes[key] = value
    current = trace.get_current_span()
    has_parent = parent_context is not None or (
        current is not None and current.get_span_context().is_valid
    )
    token = None if has_parent else _FORCED_TRACE_ID.set(run_trace_id_int(run_id))
    try:
        return sink.get_tracer("marketscout.agentscope").start_span(
            name,
            context=parent_context,
            attributes=span_attributes,
        )
    finally:
        if token is not None:
            _FORCED_TRACE_ID.reset(token)


@contextmanager
def run_span(
    run_id: str,
    *,
    user_id: str | None = None,
    strategy: str | None = None,
    mode: str | None = None,
    engine: str = "native",
    resumed: bool = False,
):
    """Top-level content-free span anchoring one research run execution segment."""
    tags = [f"engine:{engine}"]
    if strategy:
        tags.append(f"strategy:{strategy}")
    if mode:
        tags.append(f"mode:{mode}")
    if resumed:
        tags.append("resumed:true")
    span = start_span(
        "research.run",
        run_id=run_id,
        task_id="pipeline",
        role="pipeline",
        user_id=user_id,
        attributes={
            "langfuse.trace.name": "marketscout.research",
            "langfuse.internal.as_root": True,
            "langfuse.trace.tags": tags,
        },
    )
    _set_langfuse_metadata(
        span,
        {
            "run_id": run_id,
            "engine": engine,
            "strategy": strategy,
            "mode": mode,
            "resumed": bool(resumed),
        },
        scope="trace",
    )
    token = context.attach(trace.set_span_in_context(span))
    try:
        yield span
    except BaseException as exc:
        _set_span_error(span, type(exc).__name__)
        raise
    finally:
        context.detach(token)
        span.end()


@contextmanager
def stage_span(stage: str, session: Any, *, revision: int = 0):
    """Stage-level span grouping all agent, model, and tool spans in one pipeline stage."""
    span = start_span(
        "stage." + stage,
        run_id=session.lease.run_id,
        task_id=session.task_id.get(),
        role="pipeline",
        user_id=getattr(session.lease, "user_id", None),
        attributes={
            "marketscout.stage": stage,
            "marketscout.revision": int(revision),
        },
    )
    token = context.attach(trace.set_span_in_context(span))
    try:
        yield span
    except BaseException as exc:
        _set_span_error(span, type(exc).__name__)
        raise
    finally:
        context.detach(token)
        span.end()


@contextmanager
def operation_span(
    kind: str,
    session: Any,
    role: str | None = "unknown",
    *,
    tool_name: str | None = None,
    meta: Mapping[str, Any] | None = None,
):
    span_name = f"native.tool:{tool_name}" if kind == "tool" and tool_name else "native." + kind
    attrs: dict[str, Any] = {
        "marketscout.stage": session.stage.get().rsplit(":", 1)[0],
    }
    if tool_name:
        attrs["tool.name"] = str(tool_name)
    if meta and meta.get("requested_model"):
        attrs["gen_ai.request.model"] = str(meta["requested_model"])
    span = start_span(
        span_name,
        run_id=session.lease.run_id,
        task_id=session.task_id.get(),
        role=role or "unknown",
        user_id=getattr(session.lease, "user_id", None),
        attributes=attrs,
    )
    token = context.attach(trace.set_span_in_context(span))
    try:
        yield span
    except BaseException as exc:
        _set_span_error(span, type(exc).__name__)
        raise
    finally:
        context.detach(token)
        span.end()


def _infer_provider(model_name: str | None, explicit: str | None = None) -> str | None:
    if explicit:
        return str(explicit)
    if not model_name:
        return None
    if ":" in model_name:
        return model_name.split(":", 1)[0] or None
    if "/" in model_name:
        return model_name.split("/", 1)[0] or None
    return None


def _extract_model_usage(
    usage: Mapping[str, Any],
    resp_meta: Mapping[str, Any],
    details: Mapping[str, Any],
) -> dict[str, int]:
    raw_usage = (
        resp_meta.get("raw_usage")
        or ((usage.get("metadata") or {}).get("raw_usage") if isinstance(usage.get("metadata"), Mapping) else None)
        or {}
    )
    if not isinstance(raw_usage, Mapping):
        raw_usage = {}
    cache_usage = resp_meta.get("cache_usage")
    if not isinstance(cache_usage, Mapping):
        cache_usage = {}
    input_tokens = usage.get("input_tokens")
    output_tokens = usage.get("output_tokens")
    result: dict[str, int] = {}
    if input_tokens is not None:
        result["input"] = int(input_tokens)
    if output_tokens is not None:
        result["output"] = int(output_tokens)
    if input_tokens is not None or output_tokens is not None:
        result["total"] = int(input_tokens or 0) + int(output_tokens or 0)

    cached = next(
        (
            val
            for val in (
                details.get("cached_input_tokens"),
                cache_usage.get("cached_input_tokens"),
                raw_usage.get("cached_input_tokens"),
                raw_usage.get("cache_read_input_tokens"),
                (raw_usage.get("prompt_tokens_details") or {}).get("cached_tokens")
                if isinstance(raw_usage.get("prompt_tokens_details"), Mapping)
                else None,
                usage.get("cache_input_tokens"),
            )
            if isinstance(val, int) and val > 0
        ),
        None,
    )
    if cached is not None:
        result["cached_input"] = cached

    cache_creation = next(
        (
            val
            for val in (
                cache_usage.get("cache_creation_input_tokens"),
                raw_usage.get("cache_creation_input_tokens"),
                usage.get("cache_creation_input_tokens"),
            )
            if isinstance(val, int) and val > 0
        ),
        None,
    )
    if cache_creation is not None:
        result["cache_creation_input"] = cache_creation

    reasoning = next(
        (
            val
            for val in (
                resp_meta.get("reasoning_tokens"),
                raw_usage.get("reasoning_tokens"),
                (raw_usage.get("completion_tokens_details") or {}).get("reasoning_tokens")
                if isinstance(raw_usage.get("completion_tokens_details"), Mapping)
                else None,
            )
            if isinstance(val, int) and val > 0
        ),
        None,
    )
    if reasoning is not None:
        result["reasoning"] = reasoning
    return result


def finalize_operation_span(
    span: Any,
    kind: str,
    result: Any,
    *,
    meta: Mapping[str, Any] | None = None,
) -> None:
    """Populate content-free model, tool, and context attributes plus soft-failure status."""
    if not isinstance(result, Mapping):
        return
    meta = meta or {}
    if kind == "model" or kind.startswith("model:"):
        codec = result.get("codec")
        details = result.get("usage_details") or {}
        if not isinstance(details, Mapping):
            details = {}
        if codec in {"agentscope-failed-summary-v1", "agentscope-invalid-judge-v1"}:
            error_code = str(result.get("error_type") or codec)[:80]
            _set_span_error(span, error_code)
            _set_langfuse_metadata(
                span,
                {
                    "codec": codec,
                    "purpose": meta.get("purpose"),
                    "physical_attempts": details.get("physical_attempts"),
                    "attempt_failure_count": len(details.get("attempt_failures") or []),
                },
            )
            return

        response = result.get("response") or {}
        if not isinstance(response, Mapping):
            return
        usage = response.get("usage") or {}
        if not isinstance(usage, Mapping):
            usage = {}
        resp_meta = response.get("metadata") or {}
        if not isinstance(resp_meta, Mapping):
            resp_meta = {}

        requested_model = resp_meta.get("requested_model") or meta.get("requested_model")
        served_model = resp_meta.get("served_model")
        model_name = served_model or requested_model
        provider_name = _infer_provider(
            str(requested_model) if requested_model else None,
            resp_meta.get("provider") or meta.get("provider"),
        )
        if requested_model:
            span.set_attribute("gen_ai.request.model", str(requested_model))
        if served_model:
            span.set_attribute("gen_ai.response.model", str(served_model))
        if model_name:
            span.set_attribute("langfuse.observation.model.name", str(model_name))
        if provider_name:
            span.set_attribute("gen_ai.provider.name", provider_name)

        usage_map = _extract_model_usage(usage, resp_meta, details)
        if "input" in usage_map:
            span.set_attribute("gen_ai.usage.input_tokens", usage_map["input"])
        if "output" in usage_map:
            span.set_attribute("gen_ai.usage.output_tokens", usage_map["output"])
        if usage_map:
            span.set_attribute(
                "langfuse.observation.usage_details", _json_attr(usage_map)
            )

        cost_details: dict[str, float] = {}
        cost_source: str | None = None
        reported_cost = resp_meta.get("response_cost_usd")
        pricing = meta.get("pricing")
        if isinstance(reported_cost, (int, float)) and reported_cost >= 0:
            cost_details["total"] = float(reported_cost)
            cost_source = "provider_reported"
        elif (
            isinstance(pricing, (list, tuple))
            and len(pricing) == 2
            and "input" in usage_map
            and "output" in usage_map
        ):
            in_cost = (usage_map["input"] * float(pricing[0])) / 1_000_000.0
            out_cost = (usage_map["output"] * float(pricing[1])) / 1_000_000.0
            cost_details = {
                "input": in_cost,
                "output": out_cost,
                "total": in_cost + out_cost,
            }
            cost_source = "configured_estimate"
        if cost_details:
            span.set_attribute(
                "langfuse.observation.cost_details", _json_attr(cost_details)
            )

        finish_reason = resp_meta.get("provider_finish_reason") or response.get(
            "finished_reason"
        )
        if finish_reason:
            span.set_attribute("gen_ai.response.finish_reasons", [str(finish_reason)])
        if resp_meta.get("request_id"):
            span.set_attribute("gen_ai.response.id", str(resp_meta["request_id"]))

        model_params = {
            k: v
            for k, v in {
                "max_tokens": meta.get("max_tokens"),
                "temperature": meta.get("temperature"),
                "structured": meta.get("structured"),
            }.items()
            if v is not None
        }
        if model_params:
            span.set_attribute(
                "langfuse.observation.model.parameters", _json_attr(model_params)
            )

        completion_start = details.get("completion_start_time")
        if isinstance(completion_start, str) and completion_start:
            span.set_attribute(
                "langfuse.observation.completion_start_time", completion_start
            )

        ttft_seconds = details.get("ttft_seconds")
        ttft_ms = (
            round(float(ttft_seconds) * 1000.0, 2)
            if isinstance(ttft_seconds, (int, float))
            else None
        )
        latency_ms = resp_meta.get("latency_ms")
        if latency_ms is None and isinstance(usage.get("time"), (int, float)) and usage["time"] > 0:
            latency_ms = round(float(usage["time"]) * 1000.0, 2)
        _set_langfuse_metadata(
            span,
            {
                "purpose": meta.get("purpose"),
                "retry_owner": resp_meta.get("retry_owner"),
                "deployment_id": resp_meta.get("deployment_id"),
                "physical_attempts": details.get("physical_attempts"),
                "attempt_failure_count": (
                    len(details.get("attempt_failures") or [])
                    if details.get("physical_attempts") is not None
                    else None
                ),
                "logical_retry_count": resp_meta.get("logical_retry_count"),
                "ttft_ms": ttft_ms,
                "latency_ms": round(float(latency_ms), 2)
                if isinstance(latency_ms, (int, float))
                else None,
                "cost_source": cost_source,
            },
        )
        return

    if kind == "tool":
        tool_meta = result.get("tool_metadata") or {}
        if not isinstance(tool_meta, Mapping):
            tool_meta = {}
        result_chars = tool_meta.get("result_chars")
        if result_chars is None:
            message = result.get("message")
            msg_content = (
                message.get("content") if isinstance(message, Mapping) else None
            )
            if isinstance(msg_content, str):
                result_chars = len(msg_content)
            elif result.get("output") is not None:
                try:
                    result_chars = len(
                        json.dumps(result["output"], ensure_ascii=False, default=str)
                    )
                except Exception:  # noqa: BLE001
                    result_chars = None
        source_count = tool_meta.get("source_count")
        if source_count is None and isinstance(result.get("output"), Mapping):
            output_map = result["output"]
            urls: set[str] = set()
            for bucket_key in ("sources", "results", "evidence", "evidence_registry", "items"):
                bucket = output_map.get(bucket_key)
                if isinstance(bucket, list):
                    for item in bucket:
                        if isinstance(item, Mapping):
                            url = item.get("url") or item.get("source_url")
                            if isinstance(url, str) and url.strip():
                                urls.add(url.strip())
            if urls or any(k in output_map for k in ("sources", "results", "evidence", "evidence_registry")):
                source_count = len(urls)
        queue_ms = (
            tool_meta.get("queue_ms")
            if tool_meta.get("queue_ms") is not None
            else meta.get("queue_ms")
        )
        _set_langfuse_metadata(
            span,
            {
                "execution_zone": meta.get("execution_zone"),
                "effect": meta.get("effect"),
                "physical_fetches": tool_meta.get("physical_fetches"),
                "transport_failed_fetches": tool_meta.get("transport_failed_fetches"),
                "queue_ms": queue_ms,
                "execution_ms": tool_meta.get("execution_ms"),
                "approval_wait_ms": tool_meta.get("approval_wait_ms"),
                "result_chars": result_chars,
                "source_count": source_count,
                "empty_result": (
                    result_chars == 0 if isinstance(result_chars, int) else None
                ),
                "zero_source": (
                    source_count == 0 if isinstance(source_count, int) else None
                ),
            },
        )
        err = result.get("error")
        if isinstance(err, Mapping) and err:
            error_type = str(err.get("error_type") or "tool_error")[:80]
            _set_span_error(span, error_type)
        return

    if kind == "context:compress":
        agent_state = result.get("agent_state") or {}
        middle = agent_state.get("middle_context") if isinstance(agent_state, Mapping) else {}
        comp = middle.get("context_compression") if isinstance(middle, Mapping) else None
        if isinstance(comp, Mapping) and comp:
            _set_langfuse_metadata(
                span,
                {
                    "context_tokens_before": comp.get("context_tokens_before"),
                    "context_tokens_after": comp.get("context_tokens_after"),
                    "summary_attempts": comp.get("summary_attempts"),
                    "summary_failures": comp.get("summary_failures"),
                    "fallback_to_truncation": comp.get("fallback_to_truncation"),
                    "trigger_ratio": comp.get("trigger_ratio"),
                },
            )
            if comp.get("fallback_to_truncation"):
                _set_span_error(span, "fallback_to_truncation", level="WARNING")


@contextmanager
def gateway_span(
    kind: str,
    *,
    run_id: str,
    task_id: str,
    role: str = "unknown",
    traceparent: str | None = None,
    tool_name: str | None = None,
    model: str | None = None,
):
    """Server-side Gateway span linking incoming W3C traceparent to downstream calls."""
    if kind == "model":
        span_name = f"gateway.model:{role}"
    elif kind == "tool":
        span_name = f"gateway.tool:{tool_name}" if tool_name else "gateway.tool"
    else:
        span_name = f"gateway.{kind}"
    parent_ctx = extract_parent_context(traceparent)
    attrs: dict[str, Any] = {}
    if tool_name:
        attrs["tool.name"] = str(tool_name)
    if model:
        attrs["gen_ai.request.model"] = str(model)
        attrs["langfuse.observation.model.name"] = str(model)
    span = start_span(
        span_name,
        run_id=run_id,
        task_id=task_id,
        role=role or "unknown",
        parent_context=parent_ctx,
        attributes=attrs,
    )
    if span is trace.INVALID_SPAN and parent_ctx is not None:
        # Even when Gateway itself does not export spans, attach the extracted
        # remote parent context so outbound LiteLLM requests inherit the exact
        # upstream traceparent instead of synthesizing a mismatched fallback.
        token = context.attach(parent_ctx)
        try:
            yield span
        finally:
            context.detach(token)
        return
    token = context.attach(trace.set_span_in_context(span))
    try:
        yield span
    except BaseException as exc:
        _set_span_error(span, type(exc).__name__)
        raise
    finally:
        context.detach(token)
        span.end()


@contextmanager
def worker_span(
    run_id: str,
    *,
    task_id: str | None = None,
    member_id: str | None = None,
    user_id: str | None = None,
    traceparent: str | None = None,
):
    """Cross-container team worker span attached to the leader's trace."""
    parent_ctx = extract_parent_context(traceparent)
    resolved_task = task_id or (f"member:{member_id}" if member_id else "worker")
    span = start_span(
        "team.worker",
        run_id=run_id,
        task_id=resolved_task,
        role="researcher",
        user_id=user_id,
        parent_context=parent_ctx,
    )
    _set_langfuse_metadata(
        span,
        {"worker_task_id": task_id, "worker_member_id": member_id},
    )
    if span is trace.INVALID_SPAN and parent_ctx is not None:
        token = context.attach(parent_ctx)
        try:
            yield span
        finally:
            context.detach(token)
        return
    token = context.attach(trace.set_span_in_context(span))
    try:
        yield span
    except BaseException as exc:
        _set_span_error(span, type(exc).__name__)
        raise
    finally:
        context.detach(token)
        span.end()


class NativeTelemetryMiddleware(MiddlewareBase):
    """Use native reply hooks while avoiding context leaks across generator yields."""

    def __init__(self, recovery, role):
        self.recovery, self.role = recovery, role

    async def on_reply(self, agent, input_kwargs, next_handler):
        span = start_span(
            "agent.reply",
            run_id=self.recovery.lease.run_id,
            task_id=self.recovery.task_id.get(),
            role=self.role,
            user_id=getattr(self.recovery.lease, "user_id", None),
        )
        generator = next_handler(**input_kwargs)
        try:
            while True:
                token = context.attach(trace.set_span_in_context(span))
                try:
                    item = await anext(generator)
                except StopAsyncIteration:
                    break
                finally:
                    context.detach(token)
                yield item
        except BaseException as exc:
            _set_span_error(span, type(exc).__name__)
            raise
        finally:
            await generator.aclose()
            span.end()


def _deterministic_score_id(*parts: Any) -> str:
    raw = json.dumps(list(parts), ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


def record_score(
    run_id: str,
    name: str,
    value: float | int | bool | str,
    *,
    score_id: str | None = None,
    observation_id: str | None = None,
    data_type: str | None = None,
    comment: str | None = None,
    metadata: Mapping[str, Any] | None = None,
) -> bool:
    """Enqueue one idempotent, content-free score for Langfuse /api/public/scores."""
    try:
        dispatcher = (
            provider.score_dispatcher()
            if isinstance(provider, _ProviderManager)
            else None
        )
        if dispatcher is None:
            return False
        if not is_run_sampled(run_id, dispatcher.sample_rate):
            return False
        if data_type is None:
            if isinstance(value, bool):
                data_type = "BOOLEAN"
            elif isinstance(value, (int, float)):
                data_type = "NUMERIC"
            else:
                data_type = "CATEGORICAL"
        normalized: float | str = (
            float(value) if isinstance(value, (bool, int, float)) else str(value)[:120]
        )
        payload: dict[str, Any] = {
            "id": score_id or _deterministic_score_id(run_id, name, observation_id or ""),
            "traceId": run_trace_id_hex(run_id),
            "name": name,
            "value": normalized,
            "dataType": data_type,
            "environment": dispatcher.environment,
            "timestamp": datetime.now(UTC).isoformat(),
        }
        if observation_id:
            payload["observationId"] = observation_id
        if comment:
            payload["comment"] = str(comment)[:200]
        if metadata:
            safe_meta = {
                str(k): v
                for k, v in metadata.items()
                if isinstance(v, (str, int, float, bool))
            }
            if safe_meta:
                payload["metadata"] = safe_meta
        return dispatcher.enqueue(payload)
    except Exception as exc:  # noqa: BLE001 - scores are strictly fail-open
        logger.debug("Langfuse score skipped: %s", type(exc).__name__)
        return False


def record_quality_scores(
    run_id: str,
    event_id: str,
    payload: Mapping[str, Any],
) -> None:
    """Mirror deduplicated quality gate outcomes and 5-dim scores to Langfuse."""
    eval_type = str(payload.get("evaluation_type") or "unknown")
    prefix = f"quality.{eval_type}"
    meta = {
        "task_id": str(payload.get("task_id") or ""),
        "evaluation_type": eval_type,
    }
    if "accepted" in payload and isinstance(payload["accepted"], bool):
        record_score(
            run_id,
            f"{prefix}.accepted",
            payload["accepted"],
            score_id=_deterministic_score_id(run_id, event_id, "accepted"),
            data_type="BOOLEAN",
            metadata=meta,
        )
    if payload.get("decision"):
        record_score(
            run_id,
            f"{prefix}.decision",
            str(payload["decision"]),
            score_id=_deterministic_score_id(run_id, event_id, "decision"),
            data_type="CATEGORICAL",
            metadata=meta,
        )
    if payload.get("admission_status"):
        record_score(
            run_id,
            f"{prefix}.admission_status",
            str(payload["admission_status"]),
            score_id=_deterministic_score_id(run_id, event_id, "admission_status"),
            data_type="CATEGORICAL",
            metadata=meta,
        )
    scores = payload.get("scores") or {}
    if isinstance(scores, Mapping):
        for dim, val in scores.items():
            if isinstance(val, (int, float)) and not isinstance(val, bool):
                record_score(
                    run_id,
                    f"{prefix}.{dim}",
                    float(val),
                    score_id=_deterministic_score_id(run_id, event_id, f"dim:{dim}"),
                    data_type="NUMERIC",
                    metadata=meta,
                )
    for count_key in ("gap_count", "source_count"):
        val = payload.get(count_key)
        if isinstance(val, (int, float)) and not isinstance(val, bool):
            record_score(
                run_id,
                f"{prefix}.{count_key}",
                float(val),
                score_id=_deterministic_score_id(run_id, event_id, count_key),
                data_type="NUMERIC",
                metadata=meta,
            )


def record_report_scores(
    run_id: str,
    revision: int,
    report_metrics: Mapping[str, Any],
    report_product: Mapping[str, Any],
) -> None:
    """Mirror bounded numeric report quality metrics and review status to Langfuse."""
    numeric_keys = (
        "report.source_count",
        "report.internal_source_count",
        "report.internal_source_ratio",
        "report.citation_marker_count",
        "report.character_count",
        "report.section_count",
        "report.citation_density_per_1k_chars",
        "report.cited_source_ratio",
        "report.coverage_requirement_count",
        "report.citation_repair_count",
    )
    meta = {"revision": int(revision)}
    for key in numeric_keys:
        val = report_metrics.get(key)
        if isinstance(val, (int, float)) and not isinstance(val, bool):
            record_score(
                run_id,
                key,
                float(val),
                score_id=_deterministic_score_id(run_id, "report", revision, key),
                data_type="NUMERIC",
                metadata=meta,
            )
    uncovered = report_product.get("uncovered_requirements")
    if isinstance(uncovered, list):
        record_score(
            run_id,
            "report.uncovered_requirement_count",
            float(len(uncovered)),
            score_id=_deterministic_score_id(
                run_id, "report", revision, "uncovered_requirement_count"
            ),
            data_type="NUMERIC",
            metadata=meta,
        )
    completion_status = report_product.get("completion_status")
    if completion_status:
        record_score(
            run_id,
            "report.completion_status",
            str(completion_status),
            score_id=_deterministic_score_id(
                run_id, "report", revision, "completion_status"
            ),
            data_type="CATEGORICAL",
            metadata=meta,
        )
    review = report_product.get("report_review")
    if isinstance(review, Mapping) and review.get("decision"):
        record_score(
            run_id,
            "report.review.decision",
            str(review["decision"]),
            score_id=_deterministic_score_id(
                run_id, "report", revision, "review.decision"
            ),
            data_type="CATEGORICAL",
            metadata=meta,
        )


def record_hitl_score(
    run_id: str,
    decision_id: str,
    stage: str,
    action: str,
) -> None:
    """Record a content-free categorical HITL action score."""
    safe_stage = str(stage or "decision").replace(" ", "_")[:64]
    record_score(
        run_id,
        f"hitl.{safe_stage}.action",
        str(action),
        score_id=_deterministic_score_id(run_id, "hitl", decision_id),
        data_type="CATEGORICAL",
        metadata={"stage": safe_stage},
    )


def flush(timeout_millis: int = 5000) -> None:
    """Flush the native process exporter and score dispatcher."""
    if isinstance(provider, _ProviderManager):
        sink, scores = provider.current_if_initialized()
        if sink is not None:
            sink.force_flush(timeout_millis=timeout_millis)
        if scores is not None:
            scores.flush(timeout_seconds=max(0.5, timeout_millis / 1000.0))
        return
    if hasattr(provider, "cache_info") and provider.cache_info().currsize:
        sink = provider()
        if sink is not None:
            sink.force_flush(timeout_millis=timeout_millis)


def shutdown(timeout_millis: int = 5000) -> None:
    """Flush and cleanly shut down the process-level exporter and score dispatcher."""
    if isinstance(provider, _ProviderManager):
        sink, scores = provider.current_if_initialized()
        if scores is not None:
            scores.shutdown(timeout_seconds=max(0.5, timeout_millis / 1000.0))
        if sink is not None:
            try:
                sink.force_flush(timeout_millis=timeout_millis)
            finally:
                sink.shutdown()
        provider.cache_clear()
        return
    flush(timeout_millis=timeout_millis)


async def prometheus_snapshot(store):
    """Aggregate all API/worker receipts without per-run metric labels or replay counts."""
    from prometheus_client import CollectorRegistry, Gauge, generate_latest
    from sqlalchemy import func, select, text

    registry = CollectorRegistry()
    count = Gauge(
        "marketscout_native_operations",
        "Durable operation count by kind and state.",
        ["kind", "state"],
        registry=registry,
    )
    tokens = Gauge(
        "marketscout_native_tokens",
        "Settled native tokens including conservative estimates.",
        ["direction"],
        registry=registry,
    )
    runs = Gauge(
        "marketscout_native_runs",
        "Persisted native run count by status.",
        ["status"],
        registry=registry,
    )
    tools = Gauge(
        "marketscout_native_tools",
        "Settled physical tool outcomes; unknown is not success.",
        ["status"],
        registry=registry,
    )
    async with store.engine.connect() as conn:
        for kind, state, total in await conn.execute(
            select(store.ops.c.kind, store.ops.c.state, func.count()).group_by(
                store.ops.c.kind, store.ops.c.state
            )
        ):
            count.labels(kind, state).set(total)
        for direction in ("input_tokens", "output_tokens"):
            total = await conn.scalar(
                select(func.sum(store.ops.c.actual[direction].as_integer())).where(
                    store.ops.c.kind.in_(["gateway:model", "model_attempt"]),
                    store.ops.c.state == "committed",
                )
            )
            tokens.labels(direction).set(total or 0)
        status = store.runs.c.snapshot["status"].as_string()
        for state, total in await conn.execute(
            select(status, func.count()).group_by(status)
        ):
            runs.labels(state).set(total)
        from market_scout.agentscope_runtime.usage_projection import tool_success

        rows = (
            (
                await conn.execute(
                    select(
                        store.ops.c.kind, store.ops.c.state, store.ops.c.result
                    ).where(
                        store.ops.c.kind.in_(["tool", "gateway:tool"]),
                        store.ops.c.reservation["tool_calls"].as_integer() > 0,
                    )
                )
            )
            .mappings()
            .all()
        )
        counts = {"success": 0, "error": 0, "unknown": 0}
        for row in rows:
            ok = tool_success(row)
            counts["unknown" if ok is None else "success" if ok else "error"] += 1
        for status, total in counts.items():
            tools.labels(status).set(total)
        if store.engine.dialect.name == "postgresql" and await conn.scalar(text("SELECT to_regclass('research_team_plans')")):
            queries = {
                "claim_conflicts": ("CAS task claim conflicts.", "SELECT count(*) FROM research_coordination_transactions WHERE event->>'type'='task_claim' AND result->>'claimed'='false'"),
                "message_backlog": ("Unpublished durable team messages.", "SELECT count(*) FROM research_coordination_outbox WHERE published_at IS NULL"),
                "member_recoveries": ("Persisted member restart count.", "SELECT coalesce(sum(greatest(execution_epoch-1,0)),0) FROM research_team_members"),
                "plan_review_seconds": ("Mean persisted plan review duration in seconds.", "SELECT coalesce(avg(extract(epoch FROM reviewed_at-created_at)),0) FROM research_team_plans WHERE reviewed_at IS NOT NULL"),
            }
            for name, (description, query) in queries.items():
                Gauge("marketscout_team_" + name, description, registry=registry).set(float(await conn.scalar(text(query))))
    return generate_latest(registry)
