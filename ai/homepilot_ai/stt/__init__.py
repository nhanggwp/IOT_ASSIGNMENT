"""Vietnamese speech-to-text: PhoWhisper (local), DeepSeek ASR (hosted), a mock."""

from .deepseek import DeepSeekASRService, FallbackSTTService
from .service import (
    EchoSTTService,
    PhoWhisperService,
    STTError,
    STTUnavailable,
    TranscriptionResult,
)

__all__ = [
    "DeepSeekASRService",
    "EchoSTTService",
    "FallbackSTTService",
    "PhoWhisperService",
    "STTError",
    "STTUnavailable",
    "TranscriptionResult",
]
