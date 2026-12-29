# Routing: conditions, splits and quotas

An alias such as `relay/auto` is a list of models and a strategy. The page **Routing** edits it and shows, before you save, what the
unsaved policy would decide for a request you describe. This guide covers what goes beyond an ordered list. Conditions and quotas need the Rust gateway.

## Conditions

The filter button beside a model says when it takes part. All conditions given must hold.

| Condition | Meaning |
| --- | --- |
| Input tokens from / up to | The estimate Relay makes before the call, for text and tools; images are not in it |
| Streamed, With tools, With images, Asks for JSON | *Only these* or *Not these* |
| Projects | `X-Relay-Project` is one of these |

Conditions choose among models that could serve the request anyway. They never make a model eligible that lacks a capability, a price, permission
or the right vector space, and `relay.strategy` in a request does not pass them. Fallbacks keep to them too. If no model is left, the request is
refused with `400 no_compatible_model` and the reasons, and not sent elsewhere.

A project in a condition is a preference and not a restriction: the header is the caller's word. To hold somebody to it, make a
[key for the project](keys-and-ceilings.md) and limit its models.

## Splits

**Weighted round robin** divides the requests by the weights, counted across all replicas. With 9 and 1, every tenth request goes to the second
model. Models that cannot serve a request are left out and the rest keep their proportion. To compare versions of a *prompt* instead of models, use the
splits of [prompt templates](prompts.md).

## Quotas that spill over

Under **Settings** of a provider, enter the requests and tokens per minute that your account has there. When they are used up, Relay does not
call the provider and takes the next model of the policy, without an attempt, a charge or a wait. If all are used up, the answer is
`429 deployment_quota_exceeded` with `Retry-After`.

- Tokens are taken from the quota before the call, at the most the request can use, and what was not used is returned after it.
- It counts what goes through this Relay. If something else uses the same account, enter less.
- The vendor's own `429` still leads to the next model, as before.
- The preview does not know how much of a quota is left.
- One team's deployment has one quota. Two teams with the same key do not share it.
