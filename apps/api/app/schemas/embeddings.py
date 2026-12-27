"""The supported subset of the OpenAI embeddings request. Unknown fields are rejected."""

from typing import Annotated, Any, Literal

from pydantic import BeforeValidator, Field, ValidationError

from app.schemas.chat import Strict, validation_error


def _input(value: Any) -> Any:
    """One message for every wrong shape, identical in both engines."""
    texts = [value] if isinstance(value, str) else value
    fits = isinstance(texts, list) and 1 <= len(texts) <= 2048
    if fits and all(isinstance(t, str) and t for t in texts):
        return value
    raise ValueError("must be a non-empty string or an array of 1 to 2048 non-empty strings")


class EmbeddingOptions(Strict):
    strategy: (
        Literal["priority", "lowest_cost", "lowest_latency", "balanced", "weighted_round_robin"]
        | None
    ) = None


class EmbeddingRequest(Strict):
    model: Annotated[str, Field(min_length=1, max_length=160)]
    input: Annotated[Any, BeforeValidator(_input)]
    # The official SDK asks for base64 unless told otherwise.
    encoding_format: Literal["float", "base64"] = "float"
    dimensions: Annotated[int, Field(gt=0, le=8192)] | None = None
    relay: EmbeddingOptions = EmbeddingOptions()

    # What the shared pipeline asks of every request body.
    @property
    def stream(self) -> bool:
        return False

    @property
    def inputs(self) -> list[str]:
        return [self.input] if isinstance(self.input, str) else self.input


def parse_embedding_request(raw: Any) -> EmbeddingRequest:
    try:
        return EmbeddingRequest.model_validate(raw)
    except ValidationError as exc:
        raise validation_error(exc) from None
