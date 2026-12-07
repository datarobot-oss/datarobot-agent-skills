# Instrumenting an app or agent that runs as a Workload

Read this to send traces, logs and metrics from a Python app or agent that runs as a DataRobot Workload. On a Workload, it replaces the `datarobot-external-agent-monitoring` skill's `dr_otel_config.md` template.

The platform runs the telemetry pipeline for a Workload. It injects the OTLP endpoint, the credentials, the protocol and the resource attributes as `OTEL_*` environment variables, and its collector files every span under the Workload. So on a Workload, use those variables instead of building exporters from a DataRobot endpoint and key:

- Use the HTTP exporters: the injected protocol is `http/protobuf`, which the gRPC exporters can't send. Add `opentelemetry-exporter-otlp-proto-http`, and create the exporters with no `endpoint=` or `headers=`. Any SDK that reads the standard variables works, such as `@vercel/otel` in Next.js.
- Add to an existing provider, don't replace it: a framework may already have set one. DELTA temporality isn't needed: metrics arrive with the injected settings and the SDK's default temporality.
- Don't set or override `OTEL_EXPORTER_OTLP_*` or `OTEL_SERVICE_NAME`. An override that rebuilds the endpoint or the headers gets 401, and the data is dropped.
- No Use Case, `DATAROBOT_ENTITY_ID` or `DATAROBOT_API_TOKEN` is needed. `service.name` doesn't matter: the collector rewrites it to `workload-<workload_id>`.
- In a web server, use `BatchSpanProcessor` and `BatchLogRecordProcessor`. Simple processors export on the request path: about 1 s per request, and with an unreachable collector the Workload went `errored`.
- Traces appear in the Workload's **Console → Deployed workloads → Tracing** tab, and from `GET /api/v2/otel/workload/<workload_id>/traces/`. Check there: the monitoring skill's `verify_otel_connection.py` needs a DataRobot entity and key, which a Workload doesn't use.

## Set up the providers

Put this function in the app (for example `dr_otel_config.py`), and call it once at startup, before the agent or framework initializes. With the monitoring skill, it takes the place of `configure_otel()`: call it where that skill's framework file calls `configure_otel()`.

```python
import logging

from opentelemetry import metrics, trace
from opentelemetry._logs import set_logger_provider
from opentelemetry.exporter.otlp.proto.http._log_exporter import OTLPLogExporter
from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk._logs import LoggerProvider
from opentelemetry.sdk._logs.export import BatchLogRecordProcessor
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor

try:
    from opentelemetry.sdk._logs import LoggingHandler  # SDK 1.45 and earlier
except ImportError:  # 1.46+: add opentelemetry-instrumentation-logging
    from opentelemetry.instrumentation.logging.handler import LoggingHandler


def configure_workload_otel():
    """Export traces, logs and metrics with the OTEL_* variables the Workload injects."""
    resource = Resource.create()  # reads OTEL_RESOURCE_ATTRIBUTES
    span_processor = BatchSpanProcessor(OTLPSpanExporter())
    existing = trace.get_tracer_provider()
    if hasattr(existing, "add_span_processor"):  # rule 2: be additive
        existing.add_span_processor(span_processor)
    else:
        provider = TracerProvider(resource=resource)
        provider.add_span_processor(span_processor)
        trace.set_tracer_provider(provider)

    logger_provider = LoggerProvider(resource=resource)
    logger_provider.add_log_record_processor(BatchLogRecordProcessor(OTLPLogExporter()))
    set_logger_provider(logger_provider)
    handler = LoggingHandler(level=logging.NOTSET, logger_provider=logger_provider)
    handler.setFormatter(logging.Formatter("%(levelname)s %(name)s: %(message)s"))
    logging.getLogger().addHandler(handler)

    metrics.set_meter_provider(
        MeterProvider(
            resource=resource,
            metric_readers=[PeriodicExportingMetricReader(OTLPMetricExporter())],
        )
    )
```

Tested against a local OTLP receiver with SDK 1.45 and 1.46: traces, logs and metrics went to `OTEL_EXPORTER_OTLP_ENDPOINT` with the `OTEL_EXPORTER_OTLP_HEADERS` values and the `OTEL_RESOURCE_ATTRIBUTES` resource.

For an agent framework, keep the monitoring skill's framework instrumentation (its Steps 4.3 and 4.4): auto-instrumentors, `Agent.instrument_all()`, the Tensile lines (after `configure_workload_otel()`), and `dr_agent_metrics.py`. Drop only what builds an exporter or reads `DATAROBOT_*`.

## With no code changes

Instead of `configure_workload_otel()`, add `opentelemetry-distro`, run `opentelemetry-bootstrap -a install` in the Dockerfile after the dependencies install, and start the server through `opentelemetry-instrument` (`CMD ["opentelemetry-instrument", "uvicorn", ...]`). It builds the providers and the framework instrumentors it finds. Without the HTTP exporter, it fails with `Requested component 'otlp_proto_http' not found` in stderr, and the app serves without telemetry.

## Google ADK: out of scope

Google ADK on a Workload isn't covered yet. ADK reads the `OTEL_EXPORTER_OTLP_*` variables to set up its own exporters, and the monitoring skill's `frameworks/google-adk.md` depends on them being unset, but a Workload always sets them. Neither path has been tested there. Tell the user, and don't generate the ADK files for a Workload.
