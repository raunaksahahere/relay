# 1. FastAPI for the gateway

**Status:** accepted for the dashboard API; the gateway moved to Rust in [9](0009-rust-gateway.md)

**Context.** A gateway mostly waits for other services. It needs cancellation, streaming, strict
validation and good clients for PostgreSQL and Redis.

**Decision.** Python with FastAPI, asyncio, HTTPX and Pydantic v2.

**Alternatives.** Go or Rust use several times less CPU per request. Node would share a language
with the dashboard.

**Consequences.** Validation, OpenAPI and typing come nearly free, and cancelling a client
request cancels the provider call. The price is measured: about 13 ms of overhead and just under 400
requests per second on a laptop with four workers. Models take far longer than that, and the API
scales out. If CPU cost became the main expense, the pipeline could be rewritten behind the same
API.
