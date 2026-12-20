"""Typed shapes for rows exchanged across the engine (asyncpg returns Records)."""
from __future__ import annotations

from dataclasses import dataclass, field

from pydantic import BaseModel, Field, field_validator


class HistoryTurn(BaseModel):
    role: str = Field(pattern="^(user|assistant)$")
    content: str = Field(max_length=4000)


class QueryRequest(BaseModel):
    session_id: str = Field(min_length=8, max_length=128)
    query: str = Field(min_length=1, max_length=16000)
    language_pref: str = Field(default="auto", pattern="^(auto|en|hi-Deva|hi-Latn)$")
    history: list[HistoryTurn] = Field(default_factory=list, max_length=20)

    @field_validator("query")
    @classmethod
    def _strip(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("empty query")
        return v


class FeedbackRequest(BaseModel):
    turn_id: str = Field(pattern=r"^[0-9a-fA-F\-]{36}$")
    helpful: bool
    reason: str | None = Field(default=None, max_length=200)


class ReindexRequest(BaseModel):
    url: str = Field(max_length=2000)


class RollbackRequest(BaseModel):
    target_version: int | None = None


class KillSwitchRequest(BaseModel):
    ai_generation_enabled: bool


class CrawlTriggerRequest(BaseModel):
    max_pages: int | None = Field(default=None, ge=1, le=10000)


@dataclass
class RetrievalResult:
    sources: list = field(default_factory=list)  # list[llm_gateway.Source], reranked
    top_score: float = 0.0
    retrieved_parent_ids: list[str] = field(default_factory=list)
    timings_ms: dict = field(default_factory=dict)
