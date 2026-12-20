"""Secret resolution helpers (env var first, optional AWS Secrets Manager fallback)."""
from __future__ import annotations

import json
import os


def resolve_openai_api_key(secret_name: str | None = None, region: str | None = None) -> str | None:
    """Return OPENAI_API_KEY from env, or fetch from AWS Secrets Manager in ap-south-1.

    Supports either a plain-string secret (`sk-...`) or a JSON object containing
    `OPENAI_API_KEY`, `openai_api_key`, or `api_key`. Uses AWS_PROFILE (SSO) when set;
    never logs or persists the secret value.
    """
    direct = os.getenv("OPENAI_API_KEY", "").strip()
    if direct:
        return direct

    name = (secret_name or os.getenv("OPENAI_SECRET_NAME", "")).strip()
    if not name:
        return None

    import boto3

    reg = (region or os.getenv("AWS_REGION", "ap-south-1")).strip() or "ap-south-1"
    profile = os.getenv("AWS_PROFILE") or None
    session = boto3.Session(profile_name=profile) if (profile and hasattr(boto3, "Session")) else boto3
    client = session.client("secretsmanager", region_name=reg)
    resp = client.get_secret_value(SecretId=name)
    raw = resp.get("SecretString") if isinstance(resp, dict) else None
    if not isinstance(raw, str) or not raw.strip():
        return None
    raw = raw.strip()
    if raw.startswith("{"):
        data = json.loads(raw)
        for key in ("OPENAI_API_KEY", "openai_api_key", "api_key"):
            val = str(data.get(key) or "").strip()
            if val:
                return val
        raise RuntimeError(
            f"Secret {name!r} JSON must contain OPENAI_API_KEY, openai_api_key, or api_key"
        )
    return raw
