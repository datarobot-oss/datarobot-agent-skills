# Running as a DataRobot Workload

Read this instead of `dr_otel_config.md` when the agent runs as a DataRobot Workload (SKILL.md Step 1.6).

The platform runs the telemetry pipeline for a Workload. It injects the OTLP endpoint, the credentials, the protocol and the resource attributes as `OTEL_*` environment variables, and its collector files every span under the Workload. So on a Workload, use those variables instead of `configure_otel()`:

- Use the HTTP exporters: the injected protocol is `http/protobuf`, which the gRPC exporters can't send. Add `opentelemetry-exporter-otlp-proto-http`, import `OTLPSpanExporter` from `opentelemetry.exporter.otlp.proto.http.trace_exporter`, and create it with no `endpoint=` or `headers=`. Any SDK that reads the standard variables works, such as `@vercel/otel` in Next.js.
- With no code changes: also add `opentelemetry-distro`, run `opentelemetry-bootstrap -a install` in the Dockerfile after the dependencies install, and start the server through `opentelemetry-instrument` (`CMD ["opentelemetry-instrument", "uvicorn", ...]`). Without the HTTP exporter, it fails with `Requested component 'otlp_proto_http' not found` in stderr, and the app serves without telemetry.
- SKILL.md critical rule 2 still applies: add to an existing provider, don't replace it. Rule 4 doesn't: metrics arrive with the injected settings and the SDK's default temporality.
- Don't set or override `OTEL_EXPORTER_OTLP_*` or `OTEL_SERVICE_NAME`. An override that rebuilds the endpoint or the headers gets 401, and the data is dropped.
- No Use Case, `DATAROBOT_ENTITY_ID` or `DATAROBOT_API_TOKEN` is needed. `service.name` doesn't matter: the collector rewrites it to `workload-<workload_id>`.
- In a web server, use `BatchSpanProcessor` and `BatchLogRecordProcessor`. Simple processors export on the request path: about 1 s per request, and with an unreachable collector the Workload went `errored`.
- Traces appear in the Workload's **Console → Deployed workloads → Tracing** tab, and from `GET /api/v2/otel/workload/<workload_id>/traces/`.
