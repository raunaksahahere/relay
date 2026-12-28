"""The Responses API through Relay with the official OpenAI SDK: an image, then streamed tool calls.

Needs RELAY_API_KEY, and RELAY_BASE_URL if Relay is not on localhost:8000.
Usage: python responses.py [model] [picture.png]
"""

import base64
import json
import os
import struct
import sys
import zlib
from pathlib import Path

from openai import OpenAI

base = os.environ.get("RELAY_BASE_URL", "http://localhost:8000")
client = OpenAI(base_url=f"{base}/v1", api_key=os.environ["RELAY_API_KEY"])
model = sys.argv[1] if len(sys.argv) > 1 else "relay/auto"


def red_square(side: int = 64) -> bytes:
    """A small PNG, so that the example needs no file."""

    def chunk(kind: bytes, data: bytes) -> bytes:
        body = kind + data
        return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body))

    header = struct.pack(">IIBBBBB", side, side, 8, 2, 0, 0, 0)
    pixels = zlib.compress((b"\0" + b"\xff\0\0" * side) * side)
    chunks = chunk(b"IHDR", header) + chunk(b"IDAT", pixels) + chunk(b"IEND", b"")
    return b"\x89PNG\r\n\x1a\n" + chunks


picture = Path(sys.argv[2]).read_bytes() if len(sys.argv) > 2 else red_square()
kind = "png" if picture.startswith(b"\x89PNG") else "jpeg"
url = f"data:image/{kind};base64,{base64.b64encode(picture).decode()}"  # Relay fetches no links

raw = client.responses.with_raw_response.create(
    model=model,
    input=[
        {
            "role": "user",
            "content": [
                {"type": "input_text", "text": "What do you see?"},
                {"type": "input_image", "image_url": url, "detail": "auto"},
            ],
        }
    ],
    max_output_tokens=200,
    store=False,  # Relay keeps no responses
)
print(raw.parse().output_text)
print("Answered by", raw.headers["x-relay-provider"], "over", raw.headers["x-relay-upstream-api"])

tools = [
    {
        "type": "function",
        "name": "get_weather",
        "description": "The weather in a city",
        "parameters": {
            "type": "object",
            "properties": {"city": {"type": "string"}},
            "required": ["city"],
            "additionalProperties": False,
        },
        "strict": True,
    }
]
history: list = [{"role": "user", "content": "What is the weather in Oslo?"}]
for choice in ("required", "none"):
    with client.responses.stream(
        model=model, input=history, tools=tools, tool_choice=choice, max_output_tokens=200, store=False
    ) as stream:
        for event in stream:
            if event.type == "response.output_text.delta":
                print(event.delta, end="", flush=True)
            elif event.type == "response.function_call_arguments.delta":
                print(event.delta, end="", flush=True)
        answer = stream.get_final_response()
    print()
    history += answer.output  # nothing is stored, so the conversation is sent again
    for call in (item for item in answer.output if item.type == "function_call"):
        print("Relay runs no tools. This program would call", call.name)
        result = json.dumps({"degrees": -3})
        history.append({"type": "function_call_output", "call_id": call.call_id, "output": result})
