# Prompt templates

Keep a prompt in Relay and use it by name. A new version then needs no release of your application, and every request says which version
it used. The Rust gateway runs templates; the frozen Python engine refuses them.

## From a draft to production

1. **Prompts → New prompt.** Write the messages. `{{question}}` makes `question` a variable; choose its type, and a default if it may be left out.
2. **Preview** shows the messages with your values. Nothing is sent.
3. **Publish version** turns the draft into a version. Versions never change afterwards.
4. **Labels** point a name such as `production` to a version. The next request gets it. One click goes back to the version before.

Developers can write and publish. Moving a label changes what applications get, so it takes an administrator. All of it is in the audit log.

## Use it

```python
client.chat.completions.create(
    model="relay/auto",
    messages=[],
    extra_body={"relay": {"prompt": {"name": "support", "variables": {"question": "Why?"}}}},
)
```

With Relay's own client: `relay.chat("relay/auto", prompt={"name": "support", "variables": {"question": "Why?"}})`.

Without a `label` the request gets `production`. With `"version": 3` it always gets version 3. The exact rules are in the
[API reference](../api-reference.md#prompt-templates).

## Values

Values are put in once, as text. `{{name}}` inside a value stays text, there are no expressions, and double braces around anything that is not a
declared variable stay as they are. That keeps a template intact, but it does not make the model immune: a value from a stranger can still
try to give instructions. Put such values into `user` messages, not into `system`.

Values are treated like any prompt: not stored unless the team logs content.

## Try a version on some users

Under **Labels**, choose a second version and a share. Relay decides by the [end user](sessions.md), or else the session, so the same person
always gets the same version, and raising the share moves nobody back. Requests with neither get the ordinary version and are not counted.

The page shows requests, answered share, time and cost of both sides with 95% intervals. Below 30 requests on a side it says that the numbers
mean nothing yet. They come from the request log, so they reach back no further than its retention. Stop the split, or give everybody the new version,
with one click. No split runs unless you start one.
