"""Runtime settings and the AI-generation kill-switch."""
from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import os
import time
from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict

log = logging.getLogger("au_guide.config")

# NOTE: synthetic/public placeholder URLs — verify live www.au.bank.in endpoints before production
# (demo_site only serves /contact-us/).
DEFAULT_SUPPORT_LINKS = [
    {"label": "AU 0101 App", "url": "https://www.au.bank.in/au-0101"},
    {"label": "Video Banking", "url": "https://www.au.bank.in/video-banking"},
    {"label": "Customer Care: 1800 1200 1200", "url": "https://www.au.bank.in/contact-us"},
]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    env: str = "dev"  # dev | staging | prod
    database_url_ro: str = "postgresql://au_query_ro:query_dev@localhost:5433/au_guide"
    database_url_rw: str = "postgresql://au_crawler_rw:crawler_dev@localhost:5433/au_guide"
    valkey_url: str = "redis://localhost:6380/0"

    cors_origins: str = (
        "https://www.au.bank.in,https://au.bank.in,"
        "http://localhost:5173,http://127.0.0.1:5173,http://localhost:5174,http://127.0.0.1:5174"
    )
    max_query_chars: int = 1000
    rate_limit_per_min_ip: int = 30
    rate_limit_per_min_session: int = 15
    session_hash_salt: str = "dev-only-salt-change-me"
    session_ttl_s: int = 1800
    history_turns: int = 5

    # Providers: local (offline, deterministic) | bedrock | openai
    embed_provider: str = "local"  # wired to au_common.embeddings.get_embedder(); export SDK creds in env
    llm_provider: str = "local"
    llm_fallback_provider: str = "local"
    rerank_provider: str = "local"  # local | bedrock | bge
    guardrails_provider: str = "local"  # local | bedrock
    stt_provider: str = "none"  # none | openai | aws
    aws_region: str = "ap-south-1"
    aws_profile: str = ""  # optional IAM Identity Center SSO profile (AWS_PROFILE); never static keys
    rerank_region: str = "ap-northeast-1"  # Bedrock Rerank is not offered in ap-south-1

    # Model ids (verify availability in your account/region before use)
    bedrock_router_model: str = "apac.amazon.nova-micro-v1:0"
    bedrock_fast_model: str = "apac.anthropic.claude-haiku-5-5-v1:0"
    bedrock_reasoning_model: str = "apac.anthropic.claude-sonnet-5-5-v1:0"
    bedrock_max_output_tokens: int = 800  # hard output cap per AUreka budget guardrails
    bedrock_rerank_model_arn: str = (
        "arn:aws:bedrock:ap-northeast-1::foundation-model/cohere.rerank-v3-5:0"
    )
    bedrock_guardrail_id: str = ""
    bedrock_guardrail_version: str = "DRAFT"
    openai_router_model: str = "gpt-5.4-nano"
    openai_fast_model: str = "gpt-5.4-mini"
    openai_reasoning_model: str = "gpt-5.4"
    openai_stt_model: str = "gpt-4o-transcribe"
    openai_max_output_tokens: int = 650
    openai_reasoning_effort: str = "none"  # none | low | medium | high (for gpt-5.4* models)
    fast_rule_router: bool = False  # when True, skip LLM router RTT on confident rule_route hits
    openai_secret_name: str = ""  # optional AWS Secrets Manager secret id in aws_region
    bge_reranker_url: str = "http://localhost:8081/rerank"
    transcribe_s3_bucket: str = ""

    prompt_version: str = "grounded-v1.0"
    confidence_threshold: float | None = None  # overrides widget_configs when set
    grounding_threshold: float = 0.75
    grounding_mode: str = "buffer"  # buffer (verify before emit) | stream
    legacy_penalty: float = 0.5
    faq_cache_similarity: float = 0.96
    faq_cache_ttl_s: int = 86400

    timeout_router_s: float = 2.0
    timeout_retrieval_s: float = 1.5
    timeout_rerank_s: float = 1.5
    timeout_llm_ttft_s: float = 3.0

    admin_auth_mode: str = "dev"  # dev | cognito
    admin_dev_token: str = "dev-admin-token"
    trusted_proxy_cidrs: str = ""  # comma-separated trusted proxy CIDRs for X-Forwarded-For
    cognito_region: str = "ap-south-1"
    cognito_user_pool_id: str = ""
    cognito_app_client_id: str = ""
    cognito_admin_group: str = "au-guide-admins"

    kill_switch_backend: str = "valkey"  # memory | valkey | dynamodb | appconfig
    kill_switch_cache_s: float = 10.0
    kill_switch_dynamodb_table: str = "au-guide-flags"
    appconfig_application: str = "au-guide"
    appconfig_environment: str = "prod"
    appconfig_profile: str = "runtime-flags"

    support_links_json: str = json.dumps(DEFAULT_SUPPORT_LINKS)

    @property
    def cors_origin_list(self) -> list[str]:
        return [o.strip() for o in self.cors_origins.split(",") if o.strip()]

    @property
    def support_links(self) -> list[dict]:
        return json.loads(self.support_links_json)

    @property
    def trusted_proxy_networks(self) -> tuple[ipaddress._BaseNetwork, ...]:
        nets = []
        for raw in self.trusted_proxy_cidrs.split(","):
            entry = raw.strip()
            if entry:
                nets.append(ipaddress.ip_network(entry, strict=False))
        return tuple(nets)


@lru_cache
def get_settings() -> Settings:
    s = Settings()
    env_norm = s.env.strip().lower()
    if env_norm != "dev":
        if s.admin_auth_mode == "dev":
            raise RuntimeError("ADMIN_AUTH_MODE=dev is only allowed when ENV=dev")
        if s.admin_dev_token == "dev-admin-token":
            log.warning("default admin_dev_token configured outside dev; dev auth remains disabled")
    if s.aws_profile:
        os.environ.setdefault("AWS_PROFILE", s.aws_profile)
    return s


def boto3_session(settings: Settings | None = None):
    """Return a boto3 Session honoring AWS_PROFILE (IAM Identity Center SSO) with no static keys.

    When no explicit profile is configured, returns the `boto3` module (whose default session
    uses the standard AWS credential chain and preserves lightweight test doubles).
    """
    import boto3

    profile = (settings.aws_profile if settings is not None else "") or os.getenv("AWS_PROFILE") or None
    if profile and hasattr(boto3, "Session"):
        return boto3.Session(profile_name=profile)
    return boto3


class KillSwitch:
    """`ai_generation_enabled` flag with a short local cache (default 10 s)."""

    KEY = "flag:ai_generation_enabled"

    def __init__(self, settings: Settings, cache=None):
        self.s = settings
        self.cache = cache
        self._value: bool = True
        self._fetched_at = 0.0
        self._lock = asyncio.Lock()

    async def is_enabled(self) -> bool:
        if time.monotonic() - self._fetched_at < self.s.kill_switch_cache_s:
            return self._value
        async with self._lock:
            try:
                self._value = await self._load()
            except Exception:  # fail-safe: keep last known value
                log.exception("kill-switch load failed; using last known value")
            self._fetched_at = time.monotonic()
            return self._value

    async def set(self, enabled: bool) -> bool:
        backend = self.s.kill_switch_backend
        if backend == "valkey" and self.cache is not None:
            await self.cache.set_raw(self.KEY, "1" if enabled else "0")
        elif backend == "dynamodb":
            await asyncio.to_thread(self._ddb_put, enabled)
        elif backend == "appconfig":
            raise NotImplementedError("AppConfig flags are changed via an AppConfig deployment")
        self._value, self._fetched_at = enabled, time.monotonic()
        return enabled

    async def _load(self) -> bool:
        backend = self.s.kill_switch_backend
        if backend == "valkey" and self.cache is not None:
            raw = await self.cache.get_raw(self.KEY)
            return raw != "0"
        if backend == "dynamodb":
            return await asyncio.to_thread(self._ddb_get)
        if backend == "appconfig":
            return await asyncio.to_thread(self._appconfig_get)
        return self._value

    # --- AWS backends (untested in this environment) ---
    def _ddb_get(self) -> bool:
        t = boto3_session(self.s).resource("dynamodb", region_name=self.s.aws_region).Table(
            self.s.kill_switch_dynamodb_table
        )
        item = t.get_item(Key={"flag": "ai_generation_enabled"}).get("Item")
        return True if item is None else bool(item.get("enabled", True))

    def _ddb_put(self, enabled: bool) -> None:
        t = boto3_session(self.s).resource("dynamodb", region_name=self.s.aws_region).Table(
            self.s.kill_switch_dynamodb_table
        )
        t.put_item(Item={"flag": "ai_generation_enabled", "enabled": enabled})

    def _appconfig_get(self) -> bool:
        c = boto3_session(self.s).client("appconfigdata", region_name=self.s.aws_region)
        token = c.start_configuration_session(
            ApplicationIdentifier=self.s.appconfig_application,
            EnvironmentIdentifier=self.s.appconfig_environment,
            ConfigurationProfileIdentifier=self.s.appconfig_profile,
        )["InitialConfigurationToken"]
        body = c.get_latest_configuration(ConfigurationToken=token)["Configuration"].read()
        return bool(json.loads(body or b"{}").get("ai_generation_enabled", True))


def configure_logging() -> None:
    level = os.getenv("LOG_LEVEL", "INFO")

    class JsonFormatter(logging.Formatter):
        def format(self, record: logging.LogRecord) -> str:
            payload = {
                "ts": self.formatTime(record),
                "level": record.levelname,
                "logger": record.name,
                "msg": record.getMessage(),
            }
            extra = getattr(record, "extra_fields", None)
            if extra:
                payload.update(extra)
            if record.exc_info:
                payload["exc"] = self.formatException(record.exc_info)
            return json.dumps(payload, ensure_ascii=False)

    handler = logging.StreamHandler()
    handler.setFormatter(JsonFormatter())
    root = logging.getLogger()
    root.handlers = [handler]
    root.setLevel(level)
