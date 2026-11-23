"""DeepSeek-powered Vietnamese smart-home assistant with validated tool calling."""

from .agent import AgentReply, DeepSeekAgent, LLMError, LLMNotConfigured, ToolCallRecord
from .colors import describe, is_ambiguous, parse_color
from .prompts import SYSTEM_PROMPT, build_system_prompt
from .tools import CONFIRMATION_REQUIRED, ToolError, ToolRegistry

__all__ = [
    "CONFIRMATION_REQUIRED",
    "SYSTEM_PROMPT",
    "AgentReply",
    "DeepSeekAgent",
    "LLMError",
    "LLMNotConfigured",
    "ToolCallRecord",
    "ToolError",
    "ToolRegistry",
    "build_system_prompt",
    "describe",
    "is_ambiguous",
    "parse_color",
]
