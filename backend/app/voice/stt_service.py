"""Dual STT: OpenAI transcription (sandbox) / Amazon Transcribe ap-south-1 (prod).

Both provider paths are UNTESTED in this environment (no credentials / blocked egress).
Transcripts are PII-scrubbed before being returned to the widget for editing.
"""
from __future__ import annotations

import asyncio
import io
import json
import time
import uuid

from app.engine.router import detect_language
from app.security.pii_scrubber import scrub

MAX_AUDIO_BYTES = 2 * 1024 * 1024
ALLOWED_TYPES = {"audio/webm", "audio/ogg", "audio/wav", "audio/x-wav", "audio/mpeg", "audio/mp4"}
_AWS_STT_SEM = asyncio.Semaphore(4)
_SECRET_CACHE: dict[tuple[str, str], tuple[str, float]] = {}
_SECRET_TTL_S = 300.0


class STTUnavailable(Exception):
    pass


async def _resolve_openai_key(settings) -> str:
    from au_common.secrets import resolve_openai_api_key

    secret_name = getattr(settings, "openai_secret_name", "") or ""
    region = getattr(settings, "aws_region", "ap-south-1") or "ap-south-1"
    if secret_name:
        cached = _SECRET_CACHE.get((secret_name, region))
        if cached and time.monotonic() - cached[1] < _SECRET_TTL_S:
            return cached[0]
    key = await asyncio.to_thread(resolve_openai_api_key, secret_name=secret_name, region=region)
    if secret_name and key:
        _SECRET_CACHE[(secret_name, region)] = (key, time.monotonic())
    return key


async def _openai(audio: bytes, content_type: str, settings) -> str:
    from openai import AsyncOpenAI

    api_key = await _resolve_openai_key(settings)
    client = AsyncOpenAI(api_key=api_key, timeout=30) if api_key else AsyncOpenAI(timeout=30)
    ext = content_type.split("/")[-1].replace("x-", "")
    f = io.BytesIO(audio)
    f.name = f"audio.{ext}"
    resp = await client.audio.transcriptions.create(
        model=settings.openai_stt_model, file=f,
        prompt="AU Small Finance Bank. Hinglish code-mixed speech about savings account, FD, loan, credit card, AMB, NEFT.",
    )
    return resp.text


def _aws_start(s3, tr, bucket: str, key: str, fmt: str, job: str, audio: bytes) -> None:
    s3.put_object(Bucket=bucket, Key=key, Body=audio, ServerSideEncryption="aws:kms")
    tr.start_transcription_job(
        TranscriptionJobName=job, MediaFormat=fmt,
        Media={"MediaFileUri": f"s3://{bucket}/{key}"},
        IdentifyLanguage=True, LanguageOptions=["en-IN", "hi-IN"],
        OutputBucketName=bucket, OutputKey=f"stt-tmp/{job}.json",
    )


def _aws_cleanup(s3, tr, bucket: str, key: str, job: str) -> None:
    for k in (key, f"stt-tmp/{job}.json"):
        try:
            s3.delete_object(Bucket=bucket, Key=k)
        except Exception:
            pass
    try:
        tr.delete_transcription_job(TranscriptionJobName=job)
    except Exception:
        pass


async def _aws_async(audio: bytes, content_type: str, settings) -> str:
    from app.config import boto3_session

    if not settings.transcribe_s3_bucket:
        raise STTUnavailable("TRANSCRIBE_S3_BUCKET not configured")
    bucket = settings.transcribe_s3_bucket
    session = boto3_session(settings)
    s3 = session.client("s3", region_name=settings.aws_region)
    tr = session.client("transcribe", region_name=settings.aws_region)
    job = f"au-guide-{uuid.uuid4().hex}"
    fmt = {"audio/webm": "webm", "audio/ogg": "ogg", "audio/mpeg": "mp3", "audio/mp4": "mp4"}.get(content_type, "wav")
    key = f"stt-tmp/{job}.{fmt}"
    async with _AWS_STT_SEM:
        await asyncio.to_thread(_aws_start, s3, tr, bucket, key, fmt, job, audio)
        try:
            deadline = time.monotonic() + 45.0
            st = {"TranscriptionJobStatus": "IN_PROGRESS"}
            while time.monotonic() < deadline:
                st = await asyncio.to_thread(
                    lambda: tr.get_transcription_job(TranscriptionJobName=job)["TranscriptionJob"]
                )
                if st["TranscriptionJobStatus"] in ("COMPLETED", "FAILED"):
                    break
                await asyncio.sleep(1.0)
            if st["TranscriptionJobStatus"] != "COMPLETED":
                raise STTUnavailable("transcription failed or timed out")
            body = await asyncio.to_thread(
                lambda: s3.get_object(Bucket=bucket, Key=f"stt-tmp/{job}.json")["Body"].read()
            )
            return json.loads(body)["results"]["transcripts"][0]["transcript"]
        finally:
            await asyncio.to_thread(_aws_cleanup, s3, tr, bucket, key, job)


async def transcribe(audio: bytes, content_type: str, settings) -> dict:
    provider = settings.stt_provider
    if provider == "openai":
        raw = await _openai(audio, content_type, settings)
    elif provider == "aws":
        raw = await _aws_async(audio, content_type, settings)
    else:
        raise STTUnavailable("voice input is not enabled")
    result = scrub(raw.strip())
    return {
        "transcript": result.text,
        "detected_language": detect_language(result.text),
        "pii_masked": result.pii_masked,
    }
