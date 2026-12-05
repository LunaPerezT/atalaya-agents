"""Request bodies of the internal API (docs/02 §4). Credentials are `SecretStr`: they never
print, and they are moved to the run's vault as soon as the request is accepted."""

from __future__ import annotations

import re
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator, model_validator

from atalaya_agent.core.providers import Effort, LlmProvider, ModelRef

_SKILL = r"^[a-z0-9-]{1,64}$"
_MODEL = r"^[A-Za-z0-9._:/-]{1,100}$"
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class TargetIn(_Strict):
    name: Annotated[str | None, Field(max_length=200)] = None
    url: Annotated[str | None, Field(max_length=2048)] = None
    country: Annotated[str | None, Field(pattern=r"^[A-Z]{2}$")] = None

    @field_validator("name")
    @classmethod
    def _plain_name(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if _CONTROL.search(value):
            raise ValueError("control characters are not allowed")
        value = " ".join(value.split())
        return value or None

    @model_validator(mode="after")
    def _name_or_url(self) -> Self:
        if not self.name and not self.url:
            raise ValueError("target needs a name or a url")
        return self


class ApiKey(_Strict):
    api_key: Annotated[SecretStr, Field(min_length=8, max_length=512)]


class LlmKey(ApiKey):
    provider: LlmProvider


class SearchKey(ApiKey):
    provider: Literal["tavily"]


class FallbackSearchKey(ApiKey):
    provider: Literal["firecrawl"]


class LangsmithKey(ApiKey):
    project: Annotated[str, Field(min_length=1, max_length=100, pattern=r"^[A-Za-z0-9._-]+$")]


class GuestCredentials(_Strict):
    llm: Annotated[list[LlmKey], Field(min_length=1, max_length=5)]
    search: SearchKey
    search_fallback: FallbackSearchKey | None = None
    langsmith: LangsmithKey | None = None

    @field_validator("llm")
    @classmethod
    def _one_key_per_provider(cls, value: list[LlmKey]) -> list[LlmKey]:
        if len({k.provider for k in value}) != len(value):
            raise ValueError("one key per provider")
        return value


class LimitsIn(_Strict):
    """Can only tighten the mode's limits (docs/02 §3.5), never loosen them."""

    max_seconds: Annotated[int | None, Field(ge=60, le=3600)] = None
    max_total_tokens: Annotated[int | None, Field(ge=10_000, le=10_000_000)] = None
    max_model_calls: Annotated[int | None, Field(ge=5, le=1000)] = None


class ModelChoice(_Strict):
    """Snapshot of a catalog entry, already authorised by the Worker (ADR-010)."""

    provider: LlmProvider
    model: Annotated[str, Field(pattern=_MODEL)]
    label: Annotated[str, Field(max_length=120)] = ""
    price_in: Annotated[float, Field(ge=0, le=1000)] = 0.0
    price_out: Annotated[float, Field(ge=0, le=1000)] = 0.0
    effort: Effort | None = None

    def to_ref(self) -> ModelRef:
        return ModelRef(**self.model_dump())


class ModelsIn(_Strict):
    coordinator: ModelChoice | None = None
    workers: ModelChoice | None = None


class RetryRequest(_Strict):
    """Continue a failed run. Guest keys are never stored: they come again from the cookie."""

    credentials: GuestCredentials | None = None


class StartRunRequest(_Strict):
    run_id: UUID
    skill: Annotated[str, Field(pattern=_SKILL)]
    target: TargetIn
    mode: Literal["owner", "guest"]
    limits: LimitsIn | None = None
    models: ModelsIn | None = None
    credentials: GuestCredentials | None = None

    @model_validator(mode="after")
    def _credentials_match_mode(self) -> Self:
        if self.mode == "guest" and self.credentials is None:
            raise ValueError("guest runs need credentials")
        if self.mode == "owner" and self.credentials is not None:
            raise ValueError("owner runs never carry credentials")
        return self


class ResumeRequest(_Strict):
    decision: Literal["approve", "edit", "reject"]
    edited_outline: Annotated[
        list[Annotated[str, Field(min_length=1, max_length=400)]] | None,
        Field(min_length=1, max_length=15),
    ] = None
    comment: Annotated[str | None, Field(max_length=1000)] = None
    # Only when the run resumes in a fresh container (guest keys are never stored).
    credentials: GuestCredentials | None = None

    @model_validator(mode="after")
    def _edit_needs_outline(self) -> Self:
        if self.decision == "edit" and not self.edited_outline:
            raise ValueError("edit needs edited_outline")
        if self.decision != "edit" and self.edited_outline is not None:
            raise ValueError("edited_outline is only for edit")
        return self
