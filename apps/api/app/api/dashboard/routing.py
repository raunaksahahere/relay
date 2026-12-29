"""Routing policies: edit, validate and preview."""

from typing import Annotated, Any, Literal, Self
from uuid import UUID, uuid4

from fastapi import APIRouter
from pydantic import Field, model_validator
from sqlalchemy import delete, insert, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dashboard.quotas import Project
from app.api.deps import Configurer, ContainerDep, DbDep, TeamAccess, Viewer
from app.core.errors import RelayError, bad_request, conflict, needs_rust, not_found
from app.models import Model, RoutingPolicy, RoutingRule
from app.providers.presets import Effort
from app.repositories.config import bump_config
from app.routing.types import DEFAULT_WEIGHTS, PolicySpec, RequestTraits, RuleSpec
from app.schemas.chat import Strict
from app.services.audit import audit

router = APIRouter(prefix="/api/teams/{team_id}/routing", tags=["routing"])

Strategy = Literal["priority", "lowest_cost", "lowest_latency", "balanced", "weighted_round_robin"]
Weight = Annotated[float, Field(ge=0, le=1)]


class Weights(Strict):
    cost: Weight = DEFAULT_WEIGHTS["cost"]
    latency: Weight = DEFAULT_WEIGHTS["latency"]
    errors: Weight = DEFAULT_WEIGHTS["errors"]
    availability: Weight = DEFAULT_WEIGHTS["availability"]


TokenCount = Annotated[int, Field(ge=0, le=10_000_000)]


class Conditions(Strict):
    """When a rule applies. All that are given have to hold. The gateway reads the same fields
    (snapshot.rs)."""

    min_input_tokens: TokenCount | None = None
    max_input_tokens: TokenCount | None = None
    stream: bool | None = None
    tools: bool | None = None
    images: bool | None = None
    json_: Annotated[bool | None, Field(alias="json")] = None
    projects: Annotated[list[Project], Field(max_length=50)] = []

    @model_validator(mode="after")
    def _coherent(self) -> Self:
        least, most = self.min_input_tokens, self.max_input_tokens
        if least is not None and most is not None and least > most:
            raise ValueError("No request has at least and at most these input tokens")
        return self

    def stored(self) -> dict[str, Any]:
        given = self.model_dump(by_alias=True, exclude_none=True)
        return {k: v for k, v in given.items() if v != []}


RuleWeight = Annotated[int, Field(ge=0, le=1000)]


class RuleIn(Strict):
    model_id: UUID
    weight: RuleWeight = 1
    conditions: Conditions = Conditions()


class PolicyFields(Strict):
    """A policy without its rules, which a policy file writes in another way."""

    alias: Annotated[str, Field(pattern=r"^relay/[a-z0-9][a-z0-9\-]{0,60}$")]
    description: Annotated[str, Field(max_length=200)] = ""
    strategy: Strategy
    weights: Weights = Weights()
    max_retries: Annotated[int, Field(ge=0, le=5)] = 1
    max_fallbacks: Annotated[int, Field(ge=0, le=10)] = 2
    deadline_ms: Annotated[int, Field(ge=100, le=300_000)] = 60_000
    attempt_timeout_ms: Annotated[int, Field(ge=100, le=300_000)] = 30_000
    fallback_on_timeout: bool = True
    local_only: bool = False
    enabled: bool = True

    @model_validator(mode="after")
    def _limits(self) -> Self:
        if self.attempt_timeout_ms > self.deadline_ms:
            raise ValueError("The attempt timeout cannot be longer than the request deadline")
        if self.strategy == "balanced" and sum(self.weights.model_dump().values()) <= 0:
            raise ValueError("At least one balanced weight must be greater than zero")
        return self

    def check_rules(self, models: list[Any], weights: list[int]) -> None:
        if len(models) != len(set(models)):
            raise ValueError("A model can appear only once in a policy")
        if self.strategy == "weighted_round_robin" and weights and not any(weights):
            raise ValueError("At least one round-robin weight must be greater than zero")


class PolicyIn(PolicyFields):
    # Order is the fallback order.
    rules: Annotated[list[RuleIn], Field(max_length=50)]

    @model_validator(mode="after")
    def _coherent(self) -> Self:
        self.check_rules([r.model_id for r in self.rules], [r.weight for r in self.rules])
        return self


class PreviewImage(Strict):
    """Only what the cost and the limits depend on. The image itself is never sent here."""

    width: Annotated[int, Field(ge=1, le=100_000)]
    height: Annotated[int, Field(ge=1, le=100_000)]
    detail: Literal["auto", "low", "high", "original"] = "auto"


class PreviewIn(Strict):
    policy: PolicyIn
    input_tokens: Annotated[int, Field(ge=1, le=10_000_000)] = 500
    max_tokens: Annotated[int, Field(ge=1, le=1_000_000)] = 500
    stream: bool = False
    custom_temperature: bool = False
    tools: bool = False
    json_format: Literal["json_object", "json_schema"] | None = None
    responses: bool = False
    reasoning_effort: Effort | None = None
    images: Annotated[list[PreviewImage], Field(max_length=20)] = []
    project: Project | None = None


def _json(p: RoutingPolicy, rules: list[RoutingRule]) -> dict[str, Any]:
    return {
        "id": p.id,
        "alias": p.alias,
        "description": p.description,
        "strategy": p.strategy,
        "weights": {**DEFAULT_WEIGHTS, **p.weights},
        "max_retries": p.max_retries,
        "max_fallbacks": p.max_fallbacks,
        "deadline_ms": p.deadline_ms,
        "attempt_timeout_ms": p.attempt_timeout_ms,
        "fallback_on_timeout": p.fallback_on_timeout,
        "local_only": p.local_only,
        "enabled": p.enabled,
        "updated_at": p.updated_at,
        "rules": [
            {"model_id": r.model_id, "weight": r.weight, "conditions": r.conditions} for r in rules
        ],
    }


@router.get("/policies")
async def list_policies(access: Viewer, db: DbDep) -> list[dict[str, Any]]:
    policies = list(
        await db.scalars(
            select(RoutingPolicy)
            .where(RoutingPolicy.team_id == access.team_id)
            .order_by(RoutingPolicy.alias)
        )
    )
    rules: dict[UUID, list[RoutingRule]] = {}
    for r in await db.scalars(
        select(RoutingRule)
        .where(RoutingRule.policy_id.in_([p.id for p in policies]))
        .order_by(RoutingRule.position)
    ):
        rules.setdefault(r.policy_id, []).append(r)
    return [_json(p, rules.get(p.id, [])) for p in policies]


async def _check_models(db: AsyncSession, access: TeamAccess, body: PolicyIn) -> None:
    ids = {r.model_id for r in body.rules}
    owned = set(
        await db.scalars(select(Model.id).where(Model.team_id == access.team_id, Model.id.in_(ids)))
    )
    if ids - owned:
        raise bad_request("The policy refers to a model that does not exist", param="rules")


async def write_rules(db: AsyncSession, policy_id: UUID, rules: list[RuleIn]) -> None:
    await db.execute(delete(RoutingRule).where(RoutingRule.policy_id == policy_id))
    if rules:
        await db.execute(
            insert(RoutingRule),
            [
                {
                    "id": uuid4(),
                    "policy_id": policy_id,
                    "model_id": r.model_id,
                    "position": i,
                    "weight": r.weight,
                    "conditions": r.conditions.stored(),
                }
                for i, r in enumerate(rules)
            ],
        )


@router.post("/policies", status_code=201)
async def create_policy(body: PolicyIn, access: Configurer, db: DbDep) -> dict[str, UUID]:
    await _check_models(db, access, body)
    if await db.scalar(
        select(RoutingPolicy.id).where(
            RoutingPolicy.team_id == access.team_id, RoutingPolicy.alias == body.alias
        )
    ):
        raise conflict(f"The alias {body.alias} already exists", "alias_exists")
    policy_id = uuid4()
    await db.execute(
        insert(RoutingPolicy).values(
            id=policy_id, team_id=access.team_id, **body.model_dump(exclude={"rules"})
        )
    )
    await write_rules(db, policy_id, body.rules)
    await bump_config(db, access.team_id)
    await audit(db, access.team_id, access.user, "routing.created", "policy", body.alias, access.ip)
    return {"id": policy_id}


async def _policy(db: AsyncSession, access: TeamAccess, policy_id: UUID) -> RoutingPolicy:
    row = await db.scalar(
        select(RoutingPolicy)
        .where(RoutingPolicy.id == policy_id, RoutingPolicy.team_id == access.team_id)
        .with_for_update()
    )
    if row is None:
        raise not_found("Policy")
    return row


@router.put("/policies/{policy_id}")
async def update_policy(
    policy_id: UUID, body: PolicyIn, access: Configurer, db: DbDep
) -> dict[str, bool]:
    row = await _policy(db, access, policy_id)
    await _check_models(db, access, body)
    if body.alias != row.alias and await db.scalar(
        select(RoutingPolicy.id).where(
            RoutingPolicy.team_id == access.team_id, RoutingPolicy.alias == body.alias
        )
    ):
        raise conflict(f"The alias {body.alias} already exists", "alias_exists")
    old = row.strategy
    for name, value in body.model_dump(exclude={"rules"}).items():
        setattr(row, name, value)
    await write_rules(db, policy_id, body.rules)
    await bump_config(db, access.team_id)
    await audit(
        db, access.team_id, access.user, "routing.updated", "policy", body.alias, access.ip,
        old_strategy=old, strategy=body.strategy, candidates=len(body.rules),
    )  # fmt: skip
    return {"ok": True}


@router.delete("/policies/{policy_id}", status_code=204)
async def delete_policy(policy_id: UUID, access: Configurer, db: DbDep) -> None:
    row = await _policy(db, access, policy_id)
    if row.alias == "relay/auto":
        raise RelayError(409, "policy_required", "relay/auto is the default and cannot be deleted")
    await db.delete(row)
    await bump_config(db, access.team_id)
    await audit(db, access.team_id, access.user, "routing.deleted", "policy", row.alias, access.ip)


async def _decide(body: PreviewIn, access: Viewer, container: ContainerDep) -> dict[str, Any]:
    """The Python engine's decision, used only while that engine serves requests."""
    if body.responses or body.reasoning_effort or body.images:
        raise needs_rust("The Responses API and image input")
    if any(r.conditions.stored() for r in body.policy.rules):
        raise needs_rust("A condition on a rule")
    config = await container.configs.get(access.team_id, access.config_version)
    models = {m.id: m for m in config.models}
    p = body.policy
    if missing := [r for r in p.rules if r.model_id not in models]:
        raise bad_request(f"{len(missing)} model(s) no longer exist", param="policy.rules")
    policy = PolicySpec(
        alias=p.alias,
        strategy=p.strategy,
        rules=tuple(RuleSpec(models[r.model_id], i, r.weight) for i, r in enumerate(p.rules)),
        weights=p.weights.model_dump(),
        max_retries=p.max_retries,
        max_fallbacks=p.max_fallbacks,
        local_only=p.local_only,
    )
    traits = RequestTraits(
        input_tokens=body.input_tokens,
        max_tokens=body.max_tokens,
        stream=body.stream,
        custom_temperature=body.custom_temperature,
        has_stop=False,
        tools=body.tools,
        json_format=body.json_format,
    )
    decision = await container.gateway.decide(config, policy, traits, advance=False)
    return decision.as_json()


@router.post("/preview")
async def preview(body: PreviewIn, access: Viewer, container: ContainerDep) -> dict[str, Any]:
    """What an unsaved policy would do right now, from live signals. Sends nothing."""
    if container.inference is not None:
        question = body.model_dump(mode="json", by_alias=True)
        result = await container.inference.ask(
            "routing/preview", access.team_id, access.user.id, question
        )
    else:
        result = await _decide(body, access, container)
    p = body.policy
    eligible = sum(c["excluded"] is None for c in result["candidates"])
    warnings = []
    if not p.rules:
        warnings.append("No models: every request to this alias will fail")
    elif not eligible:
        warnings.append("No model is eligible right now")
    elif eligible == 1:
        warnings.append("Only one eligible model: there is nothing to fall back to")
    if p.rules and all(r.conditions.stored() for r in p.rules):
        warnings.append("Every model has a condition: a request that meets none of them is refused")
    if p.max_fallbacks == 0:
        warnings.append("Fallback is off")
    return {**result, "warnings": warnings}
