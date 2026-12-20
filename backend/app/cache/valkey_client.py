"""Valkey (Redis-protocol) client: session memory, semantic FAQ cache, rate limits.

Falls back to an in-process store when Valkey is unreachable so a single dev
instance keeps working (not suitable for multi-instance production).
"""
from __future__ import annotations

import hashlib
import json
import logging
import math
import struct
import time
from typing import Any

from au_common.embeddings import EMBED_DIM

log = logging.getLogger("au_guide.cache")

FAQ_MAX_ENTRIES = 2000


_sumprod = getattr(math, "sumprod", None)


def _dot(a: list[float], b: list[float]) -> float:
    return _sumprod(a, b) if _sumprod is not None else sum(x * y for x, y in zip(a, b))


def _pack(vec: list[float]) -> bytes:
    return struct.pack(f"<{len(vec)}f", *vec)


def _unpack(raw: bytes) -> tuple[float, ...]:
    return struct.unpack(f"<{len(raw) // 4}f", raw)


def url_key(url: str) -> str:
    return hashlib.sha256(url.encode()).hexdigest()[:24]


class _MemoryStore:
    def __init__(self, max_keys: int = 10_000):
        self.d: dict[str, tuple[Any, float | None]] = {}
        self.max_keys = max_keys
        self._ops = 0

    def _sweep(self) -> None:
        self._ops += 1
        if (self._ops & 127) == 0 or len(self.d) > self.max_keys:
            now = time.time()
            expired = [k for k, (_, exp) in self.d.items() if exp is not None and exp < now]
            for k in expired:
                self.d.pop(k, None)
        while len(self.d) >= self.max_keys:
            self.d.pop(next(iter(self.d)), None)

    def _alive(self, k: str):
        v = self.d.get(k)
        if v is None:
            return None
        if v[1] is not None and v[1] < time.time():
            self.d.pop(k, None)
            return None
        return v[0]

    def _exp(self, k):
        return self.d.get(k, (None, None))[1]

    async def get(self, k):
        return self._alive(k)

    async def set(self, k, v, ex=None):
        if k not in self.d:
            self._sweep()
        self.d[k] = (v, time.time() + ex if ex else None)

    async def delete(self, *keys):
        for k in keys:
            self.d.pop(k, None)

    async def incr(self, k):
        if k not in self.d:
            self._sweep()
        v = int(self._alive(k) or 0) + 1
        self.d[k] = (v, self._exp(k))
        return v

    async def expire(self, k, s):
        if k in self.d:
            self.d[k] = (self.d[k][0], time.time() + s)

    async def sadd(self, k, *vals):
        if k not in self.d:
            self._sweep()
        s = self._alive(k) or set()
        s.update(vals)
        self.d[k] = (s, self._exp(k))

    async def smembers(self, k):
        return set(self._alive(k) or set())

    async def lpush(self, k, v):
        if k not in self.d:
            self._sweep()
        lst = self._alive(k) or []
        lst.insert(0, v)
        self.d[k] = (lst, self._exp(k))

    async def ltrim(self, k, a, b):
        lst = self._alive(k) or []
        self.d[k] = (lst[a : b + 1], self._exp(k))

    async def lrange(self, k, a, b):
        lst = self._alive(k) or []
        return lst[a : (None if b == -1 else b + 1)]

    async def lrem(self, k, count, v):
        lst = self._alive(k) or []
        self.d[k] = ([x for x in lst if x != v], self._exp(k))

    async def mget(self, keys):
        return [self._alive(k) for k in keys]

    async def ping(self):
        return True

    async def aclose(self):
        return None


class ValkeyClient:
    def __init__(self, url: str | None):
        self.url = url
        self.r: Any = _MemoryStore()
        self.backend = "memory"

    async def connect(self) -> None:
        if not self.url:
            return
        try:
            import redis.asyncio as redis

            client = redis.from_url(self.url, socket_timeout=0.5, socket_connect_timeout=1.0)
            await client.ping()
            self.r, self.backend = client, "valkey"
        except Exception as e:
            log.warning("Valkey unavailable (%s); using in-memory cache", type(e).__name__)

    async def close(self) -> None:
        await self.r.aclose()

    @staticmethod
    def _s(v) -> str | None:
        if v is None:
            return None
        return v.decode() if isinstance(v, bytes) else str(v)

    async def get_raw(self, key: str) -> str | None:
        return self._s(await self.r.get(key))

    async def set_raw(self, key: str, value: str, ex: int | None = None) -> None:
        await self.r.set(key, value, ex=ex)

    # ---------- Session memory (sliding TTL) ----------
    async def get_history(self, session_hash: str) -> list[dict]:
        raw = await self.r.get(f"session:{session_hash}")
        return json.loads(self._s(raw)) if raw else []

    async def append_history(self, session_hash: str, turns: list[dict], keep: int, ttl: int) -> None:
        hist = (await self.get_history(session_hash)) + turns
        await self.r.set(
            f"session:{session_hash}", json.dumps(hist[-keep * 2 :], ensure_ascii=False), ex=ttl
        )

    # ---------- Rate limiting (fixed 60 s window) ----------
    async def hit_rate_limit(self, bucket: str, limit: int) -> bool:
        key = f"rl:{bucket}:{int(time.time() // 60)}"
        n = await self.r.incr(key)
        if n == 1:
            await self.r.expire(key, 65)
        return n > limit

    # ---------- Semantic FAQ cache (namespaced by index_version) ----------
    async def faq_lookup(
        self, index_version: int, language: str, emb: list[float], threshold: float
    ) -> dict | None:
        # O(1) exact-embedding fast path (avoids LRANGE + MGET + dot-product scan on repeated queries).
        if len(emb) == EMBED_DIM:
            exact_id = hashlib.sha256(_pack(emb) + language.encode()).hexdigest()[:20]
            exact_raw = await self.r.get(f"faq_resp:{index_version}:{exact_id}")
            if exact_raw is not None:
                hit = json.loads(self._s(exact_raw))
                hit["similarity"] = 1.0
                return hit
        ids = await self.r.lrange(f"faq_ids:{index_version}:{language}", 0, FAQ_MAX_ENTRIES - 1)
        if not ids:
            return None
        ids = [self._s(i) for i in ids]
        vecs = await self.r.mget([f"faq_vec:{index_version}:{i}" for i in ids])
        best, best_id = -1.0, None
        for i, raw in zip(ids, vecs):
            if raw is None:
                continue
            score = _dot(emb, _unpack(raw))  # both L2-normalised
            if score > best:
                best, best_id = score, i
        if best_id is None or best < threshold:
            return None
        raw = await self.r.get(f"faq_resp:{index_version}:{best_id}")
        if raw is None:
            return None
        hit = json.loads(self._s(raw))
        hit["similarity"] = best
        return hit

    async def faq_store(
        self, index_version: int, language: str, emb: list[float], payload: dict, ttl: int
    ) -> None:
        if len(emb) != EMBED_DIM:
            return
        packed = _pack(emb)
        entry_id = hashlib.sha256(packed + language.encode()).hexdigest()[:20]
        body = json.dumps(payload, ensure_ascii=False)
        lk = f"faq_ids:{index_version}:{language}"
        if self.backend == "valkey" and hasattr(self.r, "pipeline"):
            async with self.r.pipeline(transaction=False) as pipe:
                pipe.set(f"faq_vec:{index_version}:{entry_id}", packed, ex=ttl)
                pipe.set(f"faq_resp:{index_version}:{entry_id}", body, ex=ttl)
                pipe.lrem(lk, 0, entry_id)
                pipe.lpush(lk, entry_id)
                pipe.ltrim(lk, 0, FAQ_MAX_ENTRIES - 1)
                for c in payload.get("citations", []):
                    uk = f"faq_url:{index_version}:{url_key(c['url'])}"
                    pipe.sadd(uk, entry_id)
                    pipe.expire(uk, ttl)
                await pipe.execute()
            return
        await self.r.set(f"faq_vec:{index_version}:{entry_id}", packed, ex=ttl)
        await self.r.set(f"faq_resp:{index_version}:{entry_id}", body, ex=ttl)
        await self.r.lrem(lk, 0, entry_id)
        await self.r.lpush(lk, entry_id)
        await self.r.ltrim(lk, 0, FAQ_MAX_ENTRIES - 1)
        for c in payload.get("citations", []):
            uk = f"faq_url:{index_version}:{url_key(c['url'])}"
            await self.r.sadd(uk, entry_id)
            await self.r.expire(uk, ttl)

    async def faq_invalidate_url(self, index_version: int, url: str) -> int:
        k = f"faq_url:{index_version}:{url_key(url)}"
        ids = [self._s(i) for i in await self.r.smembers(k)]
        for i in ids:
            await self.r.delete(f"faq_resp:{index_version}:{i}", f"faq_vec:{index_version}:{i}")
        await self.r.delete(k)
        return len(ids)
