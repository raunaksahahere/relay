# Sending images

Both `POST /v1/chat/completions` and `POST /v1/responses` take images in user messages.

```bash
IMAGE=$(base64 -w0 photo.png)   # macOS: base64 -i photo.png
curl http://localhost:8000/v1/chat/completions \
  -H "Authorization: Bearer $RELAY_API_KEY" -H "Content-Type: application/json" \
  -d @- <<EOF
{"model": "relay/auto", "max_tokens": 300, "messages": [{"role": "user", "content": [
  {"type": "text", "text": "What is in this picture?"},
  {"type": "image_url", "image_url": {"url": "data:image/png;base64,$IMAGE"}}
]}]}
EOF
```

On the Responses endpoint the parts are `input_text` and
`{"type": "input_image", "image_url": "data:image/png;base64,…", "detail": "auto"}`.

## What is accepted

- PNG or JPEG, **inline** as a base64 data URL. A web address is refused with `invalid_image`: Relay never
  downloads anything a request points to. Read the file in your application.
- No animated PNG, GIF, WebP or SVG. No file IDs.
- Images in user messages only, not in system messages or tool results.
- `detail`: `auto`, or `low`, `high` and `original` on models that list them. A model that does not have
  the requested setting is skipped.

Relay reads the image header and checks the file's structure before it chooses a model, so a broken file costs nothing.

| Limit | Default | Setting (`RELAY_…`) |
| --- | --- | --- |
| Images per request | 10 | `MAX_IMAGES` |
| One image | 5 MB | `MAX_IMAGE_BYTES` |
| All images of a request | 14 MB | `MAX_IMAGE_TOTAL_BYTES` |
| Longest side | 8000 pixels | `MAX_IMAGE_SIDE` |
| Pixels, one image and all | 25 and 50 million | `MAX_IMAGE_PIXELS`, `MAX_IMAGE_TOTAL_PIXELS` |
| Request body with images | 20 MB | `MAX_IMAGE_BODY_BYTES` |
| Bodies over 1 MB held at once, per gateway | 64 MB | `IMAGE_MEMORY_BYTES` |

A provider can have lower limits. Those Relay knows are stored with the model. Beyond the last limit in the table
new requests with images get 503 `overloaded`; text is not affected. Requests from the Playground share this limit. The edge proxy takes at most 32 MB.

## Which models get them

A request with images goes only to models marked **Image input** on the provider's page, also on fallback. If none
is left, the answer is 400 `no_compatible_model` with a reason per model:

| Reason | Meaning |
| --- | --- |
| `no_vision` | The model does not take images, or they are not enabled for the deployment |
| `no_image_bound` | The model has a price, but no limit for what an image may cost |
| `no_image_detail` | The model does not have the requested `detail` |
| `image_limit` | More or larger images than the model accepts |
| `incompatible_features` | Ollama only: text after an image in one message. Put the text first |

Models that existed before the upgrade to 0.4.0 have images off. Edit the model on the provider's page and tick
**Image input**. If Relay knows the provider's rule for what an image costs, it is filled in; otherwise set **Most tokens per
image** too, or a priced model stays without images (`no_image_bound`).

## What they cost

Providers bill images as input tokens. Before a call Relay reserves the highest amount an image can cost:

| Provider | Rule | Basis |
| --- | --- | --- |
| Anthropic | one token per 28 by 28 pixels, at most 4,784 | documented |
| OpenAI | one per 32 by 32 pixels, at most 30,000, times 2.5 | a bound with a margin: OpenAI publishes no factor for these models |
| Gemini | 2,240 per image | a bound |

After the call the tokens the provider reports are charged and the rest is released. So a request can be refused
with `budget_exceeded` although its final price would have fitted. If a provider reports more than the bound,
that is what is charged.

## Privacy

Image data is held in memory for the request and sent to the provider that answers. Relay does not write it to the
database, Redis, logs, metrics or traces. A request record has the number, types, dimensions and size. With content
logging on, the stored text shows `[image/png 640x480]` in place of the picture. Answers to requests with images are never cached.

The Playground keeps images in the page only; reloading it removes them. Pictures can contain location and other
metadata, and Relay passes the file on **unchanged**: remove such data first if the provider should not have it.
