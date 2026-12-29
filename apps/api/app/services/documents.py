"""Text from a document somebody sends. Nothing is kept."""

import asyncio
import json
import sys
from pathlib import Path
from typing import Any

from app.core.errors import RelayError, bad_request, unavailable

MAX_BYTES = 10_000_000
MAX_PAGES = 200
MAX_CHARACTERS = 1_000_000
CPU_SECONDS = 10
WALL_SECONDS = 20
MEGABYTES = 384
TYPES = ("application/pdf", "text/plain", "text/markdown", "text/csv")

_SCRIPT = Path(__file__).with_name("extract.py")
_places = asyncio.Semaphore(2)  # per process, for memory

_REASONS = {
    "document_encrypted": "The PDF is encrypted",
    "document_unreadable": "This is not a PDF that can be read",
    "document_too_complex": "Reading the PDF takes more time or memory than a document may use",
}


async def extract(data: bytes, media_type: str) -> dict[str, Any]:
    if media_type not in TYPES:
        raise RelayError(
            415, "document_type_unsupported", f"Send one of: {', '.join(TYPES)}",
            type_="invalid_request_error",
        )  # fmt: skip
    if not data:
        raise bad_request("The document is empty", code="document_unreadable")
    if media_type != "application/pdf":
        return _plain(data)
    # What it is, not what it is said to be.
    if b"%PDF-" not in data[:1024]:
        raise bad_request(_REASONS["document_unreadable"], code="document_unreadable")
    if _places.locked():
        raise unavailable("overloaded", "Too many documents are being read. Try again shortly")
    async with _places:
        found = await _apart(data)
    if code := found.get("error"):
        raise bad_request(_REASONS[code], code=code)
    if not any(p["text"].strip() for p in found["pages"]):
        found["note"] = "No text was found. The pages may be scans, and Relay does not read images"
    return found


def _plain(data: bytes) -> dict[str, Any]:
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise bad_request("The text is not UTF-8", code="document_unreadable") from None
    if "\x00" in text:
        raise bad_request("This is not text", code="document_unreadable")
    return {
        "page_count": 1,
        "pages": [{"page": 1, "text": text[:MAX_CHARACTERS]}],
        "unreadable_pages": [],
        "truncated": len(text) > MAX_CHARACTERS,
    }


async def _apart(data: bytes) -> dict[str, Any]:
    limits = (MAX_PAGES, MAX_CHARACTERS, CPU_SECONDS, MEGABYTES)
    process = await asyncio.create_subprocess_exec(
        sys.executable, "-I", str(_SCRIPT), *map(str, limits),
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL, env={}, cwd="/",
    )  # fmt: skip
    try:
        async with asyncio.timeout(WALL_SECONDS):
            out, _ = await process.communicate(data)
    except TimeoutError:
        return {"error": "document_too_complex"}
    finally:
        if process.returncode is None:  # out of time, or the caller is gone
            process.kill()
            await process.wait()
    if process.returncode != 0:
        return {"error": "document_too_complex"}
    found: dict[str, Any] = json.loads(out)
    return found
