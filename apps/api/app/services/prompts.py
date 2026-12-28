"""Prompt templates: what a version may contain, and how the versions of a split compare.

Rendering and the choice of a split's side happen in the Rust gateway, in `prompts.rs` only.
"""

import difflib
import math
import re
from typing import Annotated, Any, Literal, Self
from uuid import UUID

from pydantic import Field, StrictBool, StrictInt, model_validator
from sqlalchemy import Float, cast, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import GatewayRequest, UsageLedger
from app.schemas.chat import Strict

NAME = r"^[a-z0-9][a-z0-9-]{0,59}$"
LABEL = r"^[a-z0-9][a-z0-9-]{0,39}$"
VARIABLE = r"^[a-z][a-z0-9_]{0,39}$"
PLACEHOLDER = re.compile(r"\{\{ *([a-z][a-z0-9_]{0,39}) *\}\}")
FEW = 30  # below this many requests on a side, a comparison says nothing

VariableName = Annotated[str, Field(pattern=VARIABLE)]


class Line(Strict):
    role: Literal["system", "user", "assistant"]
    content: Annotated[str, Field(min_length=1, max_length=100_000)]


class Variable(Strict):
    type: Literal["string", "integer", "number", "boolean", "choice"]
    description: Annotated[str, Field(max_length=200)] = ""
    # Without a default, a request has to give the value.
    default: StrictBool | StrictInt | float | str | None = None
    options: Annotated[
        list[Annotated[str, Field(min_length=1, max_length=200)]], Field(max_length=50)
    ] = []
    max_length: Annotated[int, Field(ge=1, le=100_000)] | None = None

    @model_validator(mode="after")
    def _coherent(self) -> Self:
        if (self.type == "choice") != bool(self.options):
            raise ValueError("A choice needs options, and nothing else takes them")
        if self.max_length is not None and self.type != "string":
            raise ValueError("Only a string has a maximum length")
        value = self.default
        if value is None:
            return self
        fits = {
            "string": isinstance(value, str) and len(value) <= (self.max_length or 100_000),
            "choice": value in self.options,
            "integer": type(value) is int and -(2**63) <= value < 2**63,
            "number": type(value) in (int, float) and math.isfinite(value)
            if not isinstance(value, str) else False,
            "boolean": isinstance(value, bool),
        }  # fmt: skip
        if not fits[self.type]:
            raise ValueError(f"The default is not a valid {self.type}")
        return self


class Content(Strict):
    messages: Annotated[list[Line], Field(min_length=1, max_length=50)]
    variables: Annotated[dict[VariableName, Variable], Field(max_length=50)] = {}

    @model_validator(mode="after")
    def _declared(self) -> Self:
        used = {n for line in self.messages for n in PLACEHOLDER.findall(line.content)}
        if missing := sorted(used - self.variables.keys()):
            raise ValueError(f"Not declared as a variable: {', '.join(missing)}")
        if unused := sorted(self.variables.keys() - used):
            raise ValueError(f"Declared but not used: {', '.join(unused)}")
        return self

    def stored(self) -> dict[str, Any]:
        return self.model_dump(exclude_defaults=True) | {
            "variables": {
                name: {"type": v.type, **v.model_dump(exclude_defaults=True)}
                for name, v in self.variables.items()
            }
        }


def as_text(content: dict[str, Any]) -> list[str]:
    """A version in lines, for a comparison that a person can read."""
    out = []
    for name, v in sorted(content.get("variables", {}).items()):
        rest = ", ".join(f"{k}: {v[k]}" for k in sorted(v) if k != "type")
        out.append(f"variable {name} ({v['type']}){' ' + rest if rest else ''}")
    for line in content["messages"]:
        out += [f"--- {line['role']} ---", *line["content"].splitlines()]
    return out


def diff(old: dict[str, Any], new: dict[str, Any]) -> list[dict[str, str]]:
    kinds = {"  ": "same", "- ": "removed", "+ ": "added"}
    return [
        {"kind": kinds[line[:2]], "text": line[2:]}
        for line in difflib.Differ().compare(as_text(old), as_text(new))
        if line[:2] in kinds
    ]


def wilson(hits: int, n: int) -> tuple[float, float] | None:
    """The 95% interval of a share. Unlike the simple formula it holds for small counts."""
    if n == 0:
        return None
    z, p = 1.96, hits / n
    middle = (p + z * z / (2 * n)) / (1 + z * z / n)
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / (1 + z * z / n)
    return 0.0 if hits == 0 else middle - half, 1.0 if hits == n else middle + half


def _mean(average: float | None, deviation: float | None, n: int) -> dict[str, float | None]:
    """A mean with the half-width of its 95% interval, which needs two values at least."""
    known = average is not None and deviation is not None and n > 1
    return {
        "mean": average,
        "margin": 1.96 * float(deviation or 0) / math.sqrt(n) if known else None,
    }


async def compare(db: AsyncSession, team_id: UUID, split_id: UUID) -> dict[int, dict[str, Any]]:
    """Both sides of a split, from the requests that it decided."""
    r, u = GatewayRequest, UsageLedger
    cost = (
        select(u.request_id, func.sum(u.cost_micro).label("micro"))
        .where(u.team_id == team_id)
        .where(u.request_id.in_(select(r.id).where(r.prompt_split == split_id)))
        .group_by(u.request_id)
        .subquery()
    )
    spent = cast(func.coalesce(cost.c.micro, 0), Float)
    ok = r.status == "success"
    rows = await db.execute(
        select(
            r.prompt_version,
            func.count().label("requests"),
            func.count().filter(ok).label("ok"),
            func.count(func.distinct(func.coalesce(r.end_user, r.session_id))).label("who"),
            func.avg(r.latency_ms).filter(ok).label("latency"),
            func.stddev_samp(r.latency_ms).filter(ok).label("latency_sd"),
            func.avg(spent).label("cost"),
            func.stddev_samp(spent).label("cost_sd"),
        )
        .outerjoin(cost, cost.c.request_id == r.id)
        # Neither a cancelled request nor a refused one says anything about a prompt.
        .where(r.team_id == team_id, r.prompt_split == split_id, r.status.in_(["success", "error"]))
        .group_by(r.prompt_version)
    )
    return {
        row.prompt_version: {
            "requests": row.requests,
            "identities": row.who,
            "success_rate": row.ok / row.requests,
            "success_interval": wilson(row.ok, row.requests),
            "latency_ms": _mean(row.latency, row.latency_sd, row.ok),
            "cost_micro": _mean(row.cost, row.cost_sd, row.requests),
            "enough": row.requests >= FEW,
        }
        for row in rows
    }
