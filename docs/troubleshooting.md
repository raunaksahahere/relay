# Troubleshooting

Start with `make health` and `make logs`. Each log line is JSON and carries `request_id` and
`trace_id`; paste either into the search field of the request log.

| Symptom | Cause and remedy |
| --- | --- |
| `run make setup` when Compose starts | `.env` is missing or incomplete. `make up` and `make demo` create it |
| Password error from PostgreSQL after `.env` was recreated | The volume keeps the old password. Restore the old `.env`, or, **if the data may go**, run `docker compose down -v` |
| Port already in use | Set `WEB_PORT`, `API_PORT` and so on in `.env` |
| The dashboard says the API cannot be reached | `docker compose ps api`; then the last lines of `make logs` |
| `origin_not_allowed` when saving | The browser address differs from `RELAY_WEB_ORIGIN`. `localhost` and `127.0.0.1` are different origins |
| Signed out at once over HTTP | `RELAY_COOKIE_SECURE=true` needs HTTPS |
| 503 `service_unreachable` on `/v1` | The edge proxy cannot reach the engine: `docker compose ps gateway`, `make logs` |
| Playground or Lab says `gateway_unavailable` | The gateway is down; `curl localhost:8000/health/gateway` names the store it misses |
| `gateway_misconfigured` | The API and the gateway have different values of `RELAY_INTERNAL_KEY`. Run `make up` |
| The gateway does not start: password authentication failed | `RELAY_GATEWAY_DB_PASSWORD` changed without the migration step. Run `make up` |
| A setting has no effect on requests | It is set for the API only. See [settings](deployment.md#settings) |
| 401 `invalid_api_key` | Wrong, expired or revoked key, or `RELAY_SECRET_KEY` changed or differs between API and gateway |
| 402 although money is left | The reservation must fit, not the likely cost. Lower `max_tokens` |
| 429 at the start of a burst | The burst is smaller than your parallelism. Raise it on the Rate limits page |
| 503 `no_eligible_provider` | Open the request: the Routing tab gives a reason per model |
| 503 `rate_limiter_unavailable` | Redis is down or full. It runs with `noeviction`, so give it more memory |
| 504 `provider_timeout` | Raise the attempt timeout of the policy or the provider |
| A stream arrives all at once | A proxy buffers it. Turn off buffering for `/v1` |
| Cache never hits | The team setting is off, the temperature is not 0, or the configuration changed, which starts a new cache |
| Ollama is refused from Docker | It listens on 127.0.0.1. Start it with `OLLAMA_HOST=0.0.0.0`, keep the port closed to the outside, and use `http://host.docker.internal:11434` |
| A provider URL is refused | The operator has to approve its host: [custom endpoints](guides/custom-endpoints.md) |
| 400 `no_compatible_model` | No model of the policy can do what the request asks. The message says what is missing; see [capabilities](providers.md#capabilities) |
| 400 `end_user_required`, 403 `project_not_allowed` | A budget per end user or for a project is on: [keys and ceilings](guides/keys-and-ceilings.md) |
| 501 `engine_unsupported` | The Python engine cannot do this, or cannot enforce a control of the team. Set `RELAY_GATEWAY_ENGINE=rust` |
| Streams arrive in one piece since a guardrail is on | They are held until they are checked: [guardrails](guides/guardrails.md) |
| 409 `tool_changed` | The server changed the tool. Review it under **Tools** and grant it again |
| The Tools page is empty | No server is approved, or the API was not restarted: [tools](guides/tools.md) |
| `relay` ends with 3, 4 or 5 | Something is missing, not signed in, or the server is out of reach: [exit codes](guides/cli.md#in-scripts) |
| A connection check fails | [What the check tells you](guides/adding-a-provider.md#what-the-check-tells-you) |
| An Ollama answer contains the model's reasoning | Relay sends `think: false`, but some models, `qwen3:4b` for one, write it into the answer anyway. Ollama does the same without Relay |
| No traces in Jaeger | Only gateway requests are traced; check `RELAY_OTEL_ENDPOINT` |
| Tests cannot connect | `make test-services` starts PostgreSQL on 55432 and Redis on 56379 |
