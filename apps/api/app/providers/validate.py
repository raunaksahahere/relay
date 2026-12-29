"""Checks provider presets, for people who add or change one.

    uv run python -m app.providers.validate              every preset, and what belongs to it
    uv run python -m app.providers.validate draft.json   one preset, before it is added

Nothing is sent anywhere. What a check cannot see is whether the provider really behaves as
described; docs/guides/adding-a-preset.md says how that is shown.
"""

import json
import re
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from pydantic import ValidationError

from app.core.config import Settings
from app.providers.presets import Preset
from app.security.outbound import Outbound

ROOT = Path(__file__).resolve().parents[4]
PRESETS = ROOT / "apps/api/app/presets.json"
_SECRET = re.compile(r"\b(sk-[\w-]{8,}|AKIA[0-9A-Z]{12,}|AIza[\w-]{20,}|gsk_\w{8,})")


def _hosts() -> Outbound:
    policy = object.__new__(Outbound)
    listed = str(Settings.model_fields["provider_host_allowlist"].default).split(",")
    policy.patterns = {h for h in listed if "*" in h}
    policy.hosts, policy.local, policy.public = set(listed) - policy.patterns, set(), False
    return policy


def problems(entry: dict[str, Any]) -> Iterator[str]:
    """What is wrong with one preset by itself."""
    try:
        p = Preset.model_validate({k: v for k, v in entry.items() if k != "models_from"})
    except ValidationError as exc:
        for error in exc.errors(include_input=False, include_url=False):
            yield f"{'.'.join(str(x) for x in error['loc'])}: {error['msg']}"
        return
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,31}", p.id):
        yield "id: use up to 32 small letters, digits and hyphens"
    if _SECRET.search(json.dumps(entry)):
        yield "something here looks like an API key; presets are public"
    if p.category == "hosted":
        if bool(p.base_url) == bool(p.endpoints):
            yield "a hosted provider needs either base_url or endpoints"
        if "none" in p.auth:
            yield "auth: a hosted provider needs a credential"
        if p.tunable:
            yield "tunable: only endpoints that teams run themselves can be adjusted"
        if not p.docs or not p.key_url:
            yield "docs and key_url: say where the documentation is and where to get a key"
        for url in (p.base_url, *p.endpoints):
            if not url:
                continue
            if urlsplit(url).scheme != "https":
                yield f"{url}: a hosted provider is only called over https"
            elif refused := _hosts().refusal(url.replace("*", "example")):
                yield f"{url}: {refused[1]}. Add it to the defaults in config.py and config.rs"
    for url in p.endpoints:
        labels = (urlsplit(url).hostname or "").split(".")
        if labels.count("*") != 1 or "*" in labels[-2:]:
            yield f"{url}: exactly one label may be *, and not one of the last two"
    if (p.models or p.limitations) and not (p.source or p.category != "hosted"):
        yield "source: say which page the facts come from"
    ids = [m.id for m in p.models]
    for twice in {i for i in ids if ids.count(i) > 1}:
        yield f"models: {twice} is there twice"
    for m in p.models:
        if m.vision and not m.image_rule:
            yield f"models.{m.id}: vision needs an image_rule, or its cost is unknown"
        if m.responses and not p.profile.responses:
            yield f"models.{m.id}: responses needs profile.responses"


def surroundings(ids: list[str]) -> Iterator[tuple[str, str]]:
    """What has to exist beside a preset: tests, documentation, and the same hosts in Rust."""
    for twice in {i for i in ids if ids.count(i) > 1}:
        yield twice, "this id is used twice"
    contract = (ROOT / "apps/api/tests/contract/test_presets.py").read_text()
    table = (ROOT / "docs/provider-capabilities.md").read_text()
    for i in ids:
        if f'"{i}"' not in contract:
            yield i, "no row in CASES of tests/contract/test_presets.py"
        if not (ROOT / f"docs/providers/{i}.md").exists():
            yield i, f"no page docs/providers/{i}.md"
        if f"(providers/{i}.md)" not in table:
            yield i, "no row in docs/provider-capabilities.md"
    rust = (ROOT / "apps/gateway/src/config.rs").read_text()
    found = re.search(r'PROVIDER_HOSTS: &str = "(.*?)";', rust, re.S)
    there = set(re.sub(r"\\\n\s*", "", found[1]).split(",")) if found else set()
    here = set(str(Settings.model_fields["provider_host_allowlist"].default).split(","))
    for host in here ^ there:
        yield host, "is in only one of core/config.py and gateway/src/config.rs"


def main(arguments: list[str]) -> int:
    path = Path(arguments[0]) if arguments else PRESETS
    try:
        raw = json.loads(path.read_text())
    except (OSError, ValueError) as exc:
        print(f"{path}: {exc}")
        return 2
    entries = raw.get("presets", [raw]) if isinstance(raw, dict) else raw
    found = [(str(e.get("id", "?")), text) for e in entries for text in problems(e)]
    if not arguments:
        found += surroundings([str(e.get("id")) for e in entries])
    for name, text in found:
        print(f"{name}: {text}")
    print(f"{len(entries)} checked, {len(found)} to fix")
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
