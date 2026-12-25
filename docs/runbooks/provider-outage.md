# A provider is down

Normally nothing is needed: the circuit opens, requests go to the next model in the policy and a
probe closes it again when the provider recovers.

1. Providers page: state, error rate and last check.
2. If requests fail instead of falling back, the policy has no other eligible model. Add one on the
   Routing page; it applies to the next request.
3. Wrong credentials do not heal by themselves: enter the key again.
4. To stop using a provider now, disable it.

A timed-out call may have been billed by the provider. The ledger records it with cost status
`unknown` at the reserved amount.
