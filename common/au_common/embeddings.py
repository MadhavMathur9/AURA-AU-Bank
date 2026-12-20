"""1024-dim embedding providers shared by crawler and backend.

EMBED_PROVIDER:
  local   - deterministic hashed char-n-gram + word features (offline dev/tests;
            NOT semantic / cross-lingual, use a real provider for quality)
  bedrock - amazon.titan-embed-text-v2:0 (1024 dims, multilingual)
  openai  - text-embedding-3-large truncated to 1024 dims
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import math
import os
import re
import unicodedata
from typing import Protocol

EMBED_DIM = 1024


class Embedder(Protocol):
    model_id: str

    async def embed(self, texts: list[str]) -> list[list[float]]: ...


def _normalize(text: str) -> str:
    text = unicodedata.normalize("NFKC", text).lower()
    return re.sub(r"\s+", " ", text).strip()


def _h(feature: str) -> tuple[int, float]:
    d = hashlib.blake2b(feature.encode("utf-8"), digest_size=8).digest()
    idx = int.from_bytes(d[:4], "little") % EMBED_DIM
    sign = 1.0 if d[4] & 1 else -1.0
    return idx, sign


class LocalHashEmbedder:
    model_id = "local-hash-v1"

    def embed_one(self, text: str) -> list[float]:
        vec = [0.0] * EMBED_DIM
        t = _normalize(text)
        words = re.findall(r"\w+", t)
        for w in words:
            i, s = _h("w:" + w)
            vec[i] += 2.0 * s
        for w in words:
            padded = f"#{w}#"
            for n in (3, 4):
                for k in range(len(padded) - n + 1):
                    i, s = _h(f"c{n}:" + padded[k : k + n])
                    vec[i] += s
        for a, b in zip(words, words[1:]):
            i, s = _h(f"b:{a}_{b}")
            vec[i] += 1.5 * s
        norm = math.sqrt(sum(v * v for v in vec)) or 1.0
        return [v / norm for v in vec]

    async def embed(self, texts: list[str]) -> list[list[float]]:
        return [self.embed_one(t) for t in texts]


class BedrockTitanEmbedder:
    model_id = "amazon.titan-embed-text-v2:0"

    def __init__(self, region: str | None = None):
        import boto3  # type: ignore

        self._client = boto3.client(
            "bedrock-runtime", region_name=region or os.getenv("AWS_REGION", "ap-south-1")
        )

    def _embed_sync(self, text: str) -> list[float]:
        body = json.dumps({"inputText": text[:8000], "dimensions": EMBED_DIM, "normalize": True})
        resp = self._client.invoke_model(modelId=self.model_id, body=body)
        return json.loads(resp["body"].read())["embedding"]

    async def embed(self, texts: list[str]) -> list[list[float]]:
        sem = asyncio.Semaphore(8)

        async def one(t: str) -> list[float]:
            async with sem:
                return await asyncio.to_thread(self._embed_sync, t)

        return list(await asyncio.gather(*(one(t) for t in texts)))


class OpenAIEmbedder:
    model_id = "text-embedding-3-large"

    def __init__(self):
        from openai import AsyncOpenAI  # type: ignore

        from .secrets import resolve_openai_api_key

        api_key = resolve_openai_api_key()
        self._client = AsyncOpenAI(api_key=api_key) if api_key else AsyncOpenAI()

    async def embed(self, texts: list[str]) -> list[list[float]]:
        out: list[list[float]] = []
        for i in range(0, len(texts), 96):
            resp = await self._client.embeddings.create(
                model=self.model_id, input=texts[i : i + 96], dimensions=EMBED_DIM
            )
            out.extend(d.embedding for d in resp.data)
        return out


_cached: Embedder | None = None


def get_embedder(provider: str | None = None, region: str | None = None) -> Embedder:
    global _cached
    provider = (provider or os.getenv("EMBED_PROVIDER", "local")).lower()
    if (
        _cached is not None
        and provider == getattr(_cached, "_provider", None)
        and region == getattr(_cached, "_region", None)
    ):
        return _cached
    if provider == "bedrock":
        emb: Embedder = BedrockTitanEmbedder(region=region)
    elif provider == "openai":
        emb = OpenAIEmbedder()
    else:
        emb = LocalHashEmbedder()
    emb._provider = provider  # type: ignore[attr-defined]
    emb._region = region  # type: ignore[attr-defined]
    _cached = emb
    return emb


def to_pgvector(vec: list[float]) -> str:
    return "[" + ",".join(f"{v:.6f}" for v in vec) + "]"


def cosine(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a)) or 1.0
    nb = math.sqrt(sum(y * y for y in b)) or 1.0
    return dot / (na * nb)
