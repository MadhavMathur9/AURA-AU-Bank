"""Isolate backend tests from any local developer .env provider overrides."""
from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _isolate_local_providers(monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "local")
    monkeypatch.setenv("LLM_FALLBACK_PROVIDER", "local")
    monkeypatch.setenv("EMBED_PROVIDER", "local")
    monkeypatch.setenv("RERANK_PROVIDER", "local")
    monkeypatch.setenv("GUARDRAILS_PROVIDER", "local")
    monkeypatch.setenv("STT_PROVIDER", "none")
    monkeypatch.setenv("OPENAI_SECRET_NAME", "")
    monkeypatch.setenv("AWS_PROFILE", "")
    monkeypatch.setenv("FAST_RULE_ROUTER", "false")
    monkeypatch.setenv("GROUNDING_MODE", "buffer")
