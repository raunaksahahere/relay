# Requests are failing

1. Overview: the line at the top names a gateway or provider problem.
2. Request logs, filtered to status Error. Open one: the error code, each attempt and the routing
   decision are there.
3. By code:
   - `invalid_api_key`: expired, revoked or wrong key, or `RELAY_SECRET_KEY` changed.
   - `no_eligible_provider`: the Routing tab says why each model was left out.
   - `provider_timeout`, `provider_error`: see [provider outage](provider-outage.md).
   - `rate_limiter_unavailable`: [Redis](redis.md).
   - `overloaded`: more requests in flight than `RELAY_GATEWAY_MAX_IN_FLIGHT`. Check for slow
     providers holding requests open, then add a replica or raise the limit.
4. No rows at all: the request did not get in. `docker compose ps`, then `make logs`.
