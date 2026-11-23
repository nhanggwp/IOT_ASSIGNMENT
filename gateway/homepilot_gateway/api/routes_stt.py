"""Audio upload and Vietnamese transcription.

The browser records WebM/Opus and posts it here; the file is written to a
temp path (the ASR pipeline wants a file, and a large upload should not sit in
memory), transcribed, and deleted. The recognised text is *returned, not
executed*: the dashboard shows it for review and the user sends it to the
assistant, so a misheard command never actuates anything on its own.
"""

from __future__ import annotations

import logging
import uuid
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, File, HTTPException, Request, UploadFile, status
from homepilot_ai.stt import STTError, STTUnavailable

from ..schemas import TranscriptionResponse
from .deps import get_settings, get_stt

log = logging.getLogger(__name__)
router = APIRouter(prefix="/api/stt", tags=["speech"])

ALLOWED_SUFFIXES = {".wav", ".webm", ".ogg", ".mp3", ".m4a", ".flac", ".mp4"}
CHUNK = 1024 * 256


@router.get("/status", summary="Whether speech recognition is usable right now")
async def stt_status(request: Request) -> dict[str, Any]:
    svc = getattr(request.app.state, "stt", None)
    if svc is None:
        return {"available": False, "reason": "speech service is disabled (STT_ENABLED=false)"}
    return svc.status()


@router.post(
    "/transcribe", response_model=TranscriptionResponse, summary="Transcribe Vietnamese audio"
)
async def transcribe(
    file: UploadFile = File(..., description="Audio recording (webm/ogg/wav/mp3/m4a)"),
    svc: Any = Depends(get_stt),
    settings: Any = Depends(get_settings),
) -> TranscriptionResponse:
    suffix = Path(file.filename or "audio.webm").suffix.lower() or ".webm"
    if suffix not in ALLOWED_SUFFIXES:
        raise HTTPException(
            status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            f"unsupported audio type {suffix!r}; accepted: {', '.join(sorted(ALLOWED_SUFFIXES))}",
        )

    settings.stt_upload_dir.mkdir(parents=True, exist_ok=True)
    dest = settings.stt_upload_dir / f"{uuid.uuid4().hex}{suffix}"
    limit = settings.stt_max_upload_mb * 1024 * 1024
    written = 0
    try:
        with dest.open("wb") as fh:
            while chunk := await file.read(CHUNK):
                written += len(chunk)
                if written > limit:
                    raise HTTPException(
                        status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                        f"audio exceeds the {settings.stt_max_upload_mb} MB limit",
                    )
                fh.write(chunk)
        if written == 0:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "the uploaded audio is empty")

        log.info("stt: transcribing %s (%.1f KB)", file.filename, written / 1024)
        result = await svc.transcribe(dest)
    except HTTPException:
        raise
    except STTUnavailable as exc:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            f"{exc} -- bạn vẫn có thể gõ lệnh bằng tay trong ô chat.",
        ) from exc
    except STTError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc
    finally:
        dest.unlink(missing_ok=True)

    if not result.text:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "Không nhận ra nội dung nào trong bản ghi âm. Hãy thử nói rõ hơn hoặc gõ lệnh.",
        )
    return TranscriptionResponse(**result.to_dict())
