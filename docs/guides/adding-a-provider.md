# Adding a provider

You need the role Owner or Administrator. Only the last, optional step can cost money.

1. **Providers → Add provider.** Choose the provider.
2. **Connection.** The name is for people; the deployment ID is what clients write before the model
   name and cannot change later. Enter the key. It is encrypted before it is stored and never shown
   again, not even to you.
3. **Check.** Relay reads the provider's model list. This is a real request, but a free one.
4. **Models.** Choose from what the provider lists for your key. Known models come with their
   documented price and capabilities. Others need a price, a maximum price, or "free" before they can
   be switched on, because budgets depend on it.
5. **Review** and save. Nothing is added to a routing policy, so no traffic moves yet.
6. Optional: **send a test request**. This one is billed by the provider, so it only happens when
   you click it.

Then add the models to a policy under **Routing**, or call one directly:

```bash
curl http://localhost:8000/v1/chat/completions \
  -H "Authorization: Bearer $RELAY_API_KEY" -H "Content-Type: application/json" \
  -d '{"model": "groq/openai/gpt-oss-20b", "messages": [{"role": "user", "content": "Hello"}]}'
```

The first part is the deployment ID, the rest is the model's name, slashes included.

## Fallback between providers

Make a policy, for example `relay/chat`, with the models in order. If one fails, the next answers.
**Add a group** adds, for example, all models that can use tools.

A request only goes to models that can serve it. If a request has `tools` and the second model
cannot use them, that model is skipped and the request log says so. The **decision preview** on the
Routing page shows this before you save: tick **Uses tools** or **Asks for a JSON schema**.

## What the check tells you

| State | Traffic | What to do |
| --- | --- | --- |
| Healthy | yes | |
| Degraded | yes | Look at recent errors under **Diagnostics** |
| Rate limited | yes | Check the provider's quota. Relay waits before it checks again |
| Unsupported protocol | yes | The endpoint has no model list. Add models by hand and send a test request |
| Model unavailable | yes | Refresh the models; check the name |
| Unreachable | no | Check the address, and that the server accepts connections from Relay's containers |
| Invalid credentials | no | Replace the key |
| Insufficient permissions | no | Give the key access to models, or check the account and its balance |
| Invalid response | no | The base URL is a web page or another service |

The check has steps (address, connection, sign-in, answer), and the failed one is marked. The
worker repeats it in the background; the interval is under **Configuration**.

A healthy check means the key can list models. It does not prove that chat works.

## Keys

**Configuration → Replace key** changes the key without a pause. Changing the base URL to another
host removes the stored key, so that it cannot be sent somewhere new.

## Removing

Switch a deployment off to stop new requests, and delete it when no policy needs it. Request logs
and spending stay.
