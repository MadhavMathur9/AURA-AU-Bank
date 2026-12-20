#!/usr/bin/env python3
"""Read-only AWS SSO + Bedrock readiness checker for AU-Guide (AUreka Hackathon).

Verifies IAM Identity Center SSO credentials via `sts:GetCallerIdentity` (no static keys),
lists available Titan Embed / Nova / Claude / Cohere Rerank foundation models and inference
profiles in the target region, optionally runs a minimal `--smoke-test` (1 tiny embed +
1 tiny converse call), and prints ready-to-paste `.env` overrides.

Usage:
    python scripts/check_aws_bedrock.py --profile aureka-sso --region ap-south-1
    python scripts/check_aws_bedrock.py --profile aureka-sso --region ap-south-1 --smoke-test
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from typing import Any

MODEL_FILTERS = ("titan-embed", "nova", "claude", "cohere.rerank")


def _matches_filter(text: str) -> bool:
    low = (text or "").lower()
    return any(k in low for k in MODEL_FILTERS)


def _pick_first(candidates: list[str], preferred_substrings: list[str], fallback: str) -> str:
    lower_map = [(c, c.lower()) for c in candidates]
    for needle in preferred_substrings:
        n = needle.lower()
        for orig, low in lower_map:
            if n in low:
                return orig
    return fallback


def _list_bedrock_models(session, region: str) -> dict[str, Any]:
    client = session.client("bedrock", region_name=region)
    fm_rows: list[dict[str, Any]] = []
    ip_rows: list[dict[str, Any]] = []
    errors: list[str] = []

    try:
        resp = client.list_foundation_models()
        for m in resp.get("modelSummaries", []):
            mid = m.get("modelId", "")
            if _matches_filter(mid):
                fm_rows.append(
                    {
                        "modelId": mid,
                        "providerName": m.get("providerName", ""),
                        "modelLifecycle": (m.get("modelLifecycle") or {}).get("status", ""),
                        "inferenceTypes": m.get("inferenceTypesSupported", []),
                    }
                )
    except Exception as e:  # noqa: BLE001
        errors.append(f"list_foundation_models({region}): {type(e).__name__}: {e}")

    try:
        paginator = client.get_paginator("list_inference_profiles")
        for page in paginator.paginate():
            for p in page.get("inferenceProfileSummaries", []):
                pid = p.get("inferenceProfileId", "")
                if _matches_filter(pid):
                    ip_rows.append(
                        {
                            "inferenceProfileId": pid,
                            "status": p.get("status", ""),
                            "type": p.get("type", ""),
                        }
                    )
    except Exception as e:  # noqa: BLE001
        errors.append(f"list_inference_profiles({region}): {type(e).__name__}: {e}")

    return {"foundation_models": fm_rows, "inference_profiles": ip_rows, "errors": errors}


def _check_rerank_model(session, primary_region: str, rerank_region: str) -> tuple[str | None, str | None]:
    for reg in dict.fromkeys([primary_region, rerank_region]):
        try:
            client = session.client("bedrock", region_name=reg)
            resp = client.list_foundation_models(byProvider="Cohere")
            for m in resp.get("modelSummaries", []):
                mid = m.get("modelId", "")
                if "rerank" in mid.lower():
                    return reg, m.get("modelArn") or f"arn:aws:bedrock:{reg}::foundation-model/{mid}"
        except Exception:  # noqa: BLE001
            continue
    return None, None


def _run_smoke_test(session, region: str, embed_model: str, converse_model: str) -> dict[str, Any]:
    rt = session.client("bedrock-runtime", region_name=region)
    out: dict[str, Any] = {}

    t0 = time.perf_counter()
    try:
        body = json.dumps({"inputText": "AU Bank savings account", "dimensions": 1024, "normalize": True})
        resp = rt.invoke_model(modelId=embed_model, body=body)
        vec = json.loads(resp["body"].read()).get("embedding", [])
        out["embed"] = {
            "ok": len(vec) == 1024,
            "modelId": embed_model,
            "dimensions": len(vec),
            "latencyMs": int((time.perf_counter() - t0) * 1000),
        }
    except Exception as e:  # noqa: BLE001
        out["embed"] = {
            "ok": False,
            "modelId": embed_model,
            "error": f"{type(e).__name__}: {e}",
        }

    t1 = time.perf_counter()
    try:
        resp = rt.converse(
            modelId=converse_model,
            messages=[{"role": "user", "content": [{"text": "Reply with OK."}]}],
            inferenceConfig={"maxTokens": 16, "temperature": 0},
        )
        text = resp["output"]["message"]["content"][0].get("text", "").strip()
        usage = resp.get("usage", {})
        out["converse"] = {
            "ok": bool(text),
            "modelId": converse_model,
            "reply": text[:60],
            "inputTokens": usage.get("inputTokens", 0),
            "outputTokens": usage.get("outputTokens", 0),
            "latencyMs": int((time.perf_counter() - t1) * 1000),
        }
    except Exception as e:  # noqa: BLE001
        out["converse"] = {
            "ok": False,
            "modelId": converse_model,
            "error": f"{type(e).__name__}: {e}",
        }
    return out


def recommend_env(
    profile: str | None,
    region: str,
    foundation_models: list[dict[str, Any]],
    inference_profiles: list[dict[str, Any]],
    rerank_region: str | None,
    rerank_arn: str | None,
) -> dict[str, str]:
    active_ips = [p["inferenceProfileId"] for p in inference_profiles if p.get("status", "ACTIVE") == "ACTIVE"]
    active_fms = [
        m["modelId"]
        for m in foundation_models
        if (m.get("modelLifecycle") or "ACTIVE") == "ACTIVE"
    ]
    all_ids = [*active_ips, *active_fms]

    embed_model = _pick_first(active_fms, ["amazon.titan-embed-text-v2:0"], "amazon.titan-embed-text-v2:0")
    router_model = _pick_first(
        all_ids,
        [
            "apac.amazon.nova-micro-v1:0",
            "global.amazon.nova-micro-v1:0",
            "amazon.nova-micro-v1:0",
            "apac.amazon.nova-lite-v1:0",
            "amazon.nova-lite-v1:0",
        ],
        "apac.amazon.nova-micro-v1:0",
    )
    fast_model = _pick_first(
        all_ids,
        [
            "apac.anthropic.claude-haiku-4-5",
            "global.anthropic.claude-haiku-4-5",
            "apac.anthropic.claude-3-5-haiku",
            "apac.anthropic.claude-3-haiku",
            "apac.amazon.nova-lite-v1:0",
            "amazon.nova-lite-v1:0",
        ],
        "apac.amazon.nova-lite-v1:0",
    )
    reasoning_model = _pick_first(
        all_ids,
        [
            "apac.anthropic.claude-sonnet-4-5",
            "global.anthropic.claude-sonnet-4-5",
            "apac.anthropic.claude-sonnet-4",
            "apac.anthropic.claude-3-7-sonnet",
            "apac.anthropic.claude-3-5-sonnet",
            "apac.amazon.nova-pro-v1:0",
            "amazon.nova-pro-v1:0",
        ],
        "apac.amazon.nova-pro-v1:0",
    )

    env: dict[str, str] = {}
    if profile:
        env["AWS_PROFILE"] = profile
    env["AWS_REGION"] = region
    env["EMBED_PROVIDER"] = "bedrock"
    env["LLM_PROVIDER"] = "bedrock"
    env["LLM_FALLBACK_PROVIDER"] = "local"
    env["BEDROCK_ROUTER_MODEL"] = router_model
    env["BEDROCK_FAST_MODEL"] = fast_model
    env["BEDROCK_REASONING_MODEL"] = reasoning_model
    env["BEDROCK_MAX_OUTPUT_TOKENS"] = "800"
    if rerank_region and rerank_arn:
        env["RERANK_PROVIDER"] = "bedrock"
        env["RERANK_REGION"] = rerank_region
        env["BEDROCK_RERANK_MODEL_ARN"] = rerank_arn
    else:
        env["RERANK_PROVIDER"] = "local"
    env["# embed_model_verified"] = embed_model
    return env


def build_argparser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="Verify AWS SSO + Bedrock readiness for AU-Guide")
    ap.add_argument("--profile", default=os.getenv("AWS_PROFILE", ""), help="AWS SSO profile name (AWS_PROFILE)")
    ap.add_argument("--region", default=os.getenv("AWS_REGION", "ap-south-1"), help="Primary AWS region (default: ap-south-1)")
    ap.add_argument("--rerank-region", default="ap-northeast-1", help="Fallback region to check for Cohere Rerank")
    ap.add_argument("--smoke-test", action="store_true", help="Run 1 tiny embed + 1 tiny converse call")
    ap.add_argument("--json", action="store_true", help="Emit JSON summary")
    return ap


def main() -> int:
    args = build_argparser().parse_args()
    profile = args.profile.strip() or None

    try:
        import boto3
    except ImportError:
        print("ERROR: boto3 is not installed in the active Python environment.", file=sys.stderr)
        return 2

    try:
        session = boto3.Session(profile_name=profile, region_name=args.region)
        sts = session.client("sts", region_name=args.region)
        ident = sts.get_caller_identity()
    except Exception as e:  # noqa: BLE001
        hint = f"aws sso login --profile {profile}" if profile else "aws sso login --profile <your-profile>"
        print(f"ERROR: STS GetCallerIdentity failed ({type(e).__name__}: {e})", file=sys.stderr)
        print(f"Hint: authenticate via IAM Identity Center SSO first: `{hint}`", file=sys.stderr)
        return 1

    caller = {
        "account": ident.get("Account", ""),
        "arn": ident.get("Arn", ""),
        "userId": ident.get("UserId", ""),
    }

    catalog = _list_bedrock_models(session, args.region)
    rr_region, rr_arn = _check_rerank_model(session, args.region, args.rerank_region)
    env_overrides = recommend_env(
        profile,
        args.region,
        catalog["foundation_models"],
        catalog["inference_profiles"],
        rr_region,
        rr_arn,
    )

    smoke: dict[str, Any] | None = None
    if args.smoke_test:
        smoke = _run_smoke_test(
            session,
            args.region,
            env_overrides.get("# embed_model_verified", "amazon.titan-embed-text-v2:0"),
            env_overrides["BEDROCK_ROUTER_MODEL"],
        )

    result = {
        "profile": profile,
        "region": args.region,
        "caller": caller,
        "foundation_models": catalog["foundation_models"],
        "inference_profiles": catalog["inference_profiles"],
        "rerank": {"region": rr_region, "modelArn": rr_arn},
        "errors": catalog["errors"],
        "smoke_test": smoke,
        "env_overrides": {k: v for k, v in env_overrides.items() if not k.startswith("#")},
    }

    if args.json:
        print(json.dumps(result, indent=2))
        return 0 if not (smoke and (not smoke["embed"]["ok"] or not smoke["converse"]["ok"])) else 1

    print("=== AWS Caller Identity (SSO / Credential Chain) ===")
    print(f"  Profile : {profile or '(default chain)'}")
    print(f"  Region  : {args.region}")
    print(f"  Account : {caller['account']}")
    print(f"  ARN     : {caller['arn']}")

    print(f"\n=== Bedrock Foundation Models in {args.region} (Titan Embed / Nova / Claude / Cohere Rerank) ===")
    if catalog["foundation_models"]:
        for m in catalog["foundation_models"]:
            print(f"  - {m['modelId']}  [{m['modelLifecycle'] or 'ACTIVE'}]  types={m['inferenceTypes']}")
    else:
        print("  (none returned)")

    print(f"\n=== Bedrock Inference Profiles in {args.region} (Nova / Claude) ===")
    if catalog["inference_profiles"]:
        for p in catalog["inference_profiles"]:
            print(f"  - {p['inferenceProfileId']}  [{p['status']}]  ({p['type']})")
    else:
        print("  (none returned)")

    if rr_arn:
        print(f"\n=== Cohere Rerank ===\n  Available in {rr_region}: {rr_arn}")
    else:
        print(f"\n=== Cohere Rerank ===\n  Not listed in {args.region} or {args.rerank_region}; defaulting RERANK_PROVIDER=local")

    if catalog["errors"]:
        print("\n=== Warnings ===")
        for err in catalog["errors"]:
            print(f"  ! {err}")

    if smoke is not None:
        print("\n=== Smoke Test ===")
        print(f"  Embed    : {json.dumps(smoke['embed'])}")
        print(f"  Converse : {json.dumps(smoke['converse'])}")

    print("\n=== Paste into .env (no static AWS keys) ===")
    for k, v in env_overrides.items():
        if not k.startswith("#"):
            print(f"{k}={v}")

    if smoke and (not smoke["embed"]["ok"] or not smoke["converse"]["ok"]):
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
