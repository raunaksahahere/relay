"""Reads the text of one PDF from standard input. Runs alone in a process that may use little.

`documents.py` starts it with an empty environment. It never opens a file or a connection: a PDF
is somebody else's data, and the parser that reads it should not have anything to reach.
"""

import json
import resource
import sys

MEGABYTE = 1024 * 1024


def confine(cpu_seconds: int, megabytes: int) -> None:
    for what, most in (
        (resource.RLIMIT_CPU, cpu_seconds),
        (resource.RLIMIT_AS, megabytes * MEGABYTE),
        (resource.RLIMIT_FSIZE, 0),
        (resource.RLIMIT_NOFILE, 32),
        (resource.RLIMIT_CORE, 0),
    ):
        resource.setrlimit(what, (most, most))


def read(data: bytes, max_pages: int, max_characters: int) -> dict[str, object]:
    import io
    import logging

    from pypdf import PdfReader
    from pypdf.errors import PyPdfError

    logging.disable(logging.CRITICAL)  # its messages can quote the document
    try:
        reader = PdfReader(io.BytesIO(data))
        if reader.is_encrypted:
            return {"error": "document_encrypted"}
        count = len(reader.pages)
    except (PyPdfError, ValueError, KeyError, TypeError, AttributeError, RecursionError):
        return {"error": "document_unreadable"}
    pages, unreadable, left = [], [], max_characters
    for number in range(1, min(count, max_pages) + 1):
        try:
            text = reader.pages[number - 1].extract_text()
        except MemoryError:
            raise
        except Exception:  # the parser raises all sorts of things on a broken page
            unreadable.append(number)
            continue
        text = text.replace("\x00", "").encode("utf-8", "replace").decode()
        pages.append({"page": number, "text": text[:left]})
        left -= len(text)
        if left <= 0:
            break
    done = len(pages) + len(unreadable)
    return {
        "page_count": count,
        "pages": pages,
        "unreadable_pages": unreadable,
        "truncated": left < 0 or done < count,
    }


def main() -> None:
    max_pages, max_characters, cpu_seconds, megabytes = (int(a) for a in sys.argv[1:5])
    confine(cpu_seconds, megabytes)
    try:
        result = read(sys.stdin.buffer.read(), max_pages, max_characters)
    except (MemoryError, RecursionError):
        result = {"error": "document_too_complex"}
    sys.stdout.write(json.dumps(result))


if __name__ == "__main__":
    main()
