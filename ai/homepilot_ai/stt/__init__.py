"""Vietnamese speech-to-text (PhoWhisper) with an offline mock fallback."""

from .service import (
    EchoSTTService,
    PhoWhisperService,
    STTError,
    STTUnavailable,
    TranscriptionResult,
)

__all__ = [
    "EchoSTTService",
    "PhoWhisperService",
    "STTError",
    "STTUnavailable",
    "TranscriptionResult",
]
