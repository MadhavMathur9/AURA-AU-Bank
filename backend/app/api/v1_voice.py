from fastapi import APIRouter, Depends, File, HTTPException, Request, UploadFile

from app.api.deps import ctx, rate_limit_ip
from app.voice.stt_service import ALLOWED_TYPES, MAX_AUDIO_BYTES, STTUnavailable, transcribe

router = APIRouter(prefix="/v1/voice")


@router.post("/transcribe", dependencies=[Depends(rate_limit_ip)])
async def transcribe_audio(request: Request, audio: UploadFile = File(...)):
    c = ctx(request)
    ctype = (audio.content_type or "").split(";")[0].strip().lower()
    if ctype not in ALLOWED_TYPES:
        raise HTTPException(415, "unsupported audio type")
    data = await audio.read(MAX_AUDIO_BYTES + 1)
    if len(data) > MAX_AUDIO_BYTES:
        raise HTTPException(413, "audio too long (max ~60 s)")
    if not data:
        raise HTTPException(400, "empty audio")
    try:
        return await transcribe(data, ctype, c.settings)
    except STTUnavailable as e:
        raise HTTPException(503, str(e))
    except Exception:
        raise HTTPException(502, "transcription failed")
