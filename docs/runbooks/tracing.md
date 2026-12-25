# Finding one request

Every response carries `x-request-id`; the body's `relay` object has it and the `trace_id`.
Search the request log for either. The request shows its timeline and links to Jaeger.
`docker compose logs gateway | grep <request_id>` finds the log lines. No trace: only gateway
requests are traced, and `RELAY_OTEL_ENDPOINT` must point to the collector.
