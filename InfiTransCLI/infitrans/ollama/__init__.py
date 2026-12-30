"""Ollama client package."""

from infitrans.ollama.client import OllamaClient
from infitrans.ollama.model_manager import ModelManager
from infitrans.ollama.exceptions import (
    OllamaError,
    OllamaConnectionError,
    OllamaTimeoutError,
    OllamaModelError,
)

__all__ = [
    "OllamaClient",
    "ModelManager",
    "OllamaError",
    "OllamaConnectionError",
    "OllamaTimeoutError",
    "OllamaModelError",
]
