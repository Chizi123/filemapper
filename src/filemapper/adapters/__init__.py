"""Pluggable domain adapters for metadata extraction."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol


@dataclass
class AdapterResult:
    """Extracted metadata, confidence score, and optional per-file inclusion hints."""

    metadata: dict[str, Any] = field(default_factory=dict)
    confidence: float = 0.0
    file_includes: dict[str, bool] = field(default_factory=dict)


class BaseAdapter(Protocol):
    """Interface for domain metadata adapters."""

    name: str

    def extract(self, item_path: Path, files: list[Path]) -> AdapterResult:
        """Extract metadata and confidence for a source item."""
        ...


class GenericAdapter:
    """Default file-agnostic adapter."""

    name = "generic"

    def extract(self, item_path: Path, files: list[Path]) -> AdapterResult:
        return AdapterResult(metadata={}, confidence=0.5)


def get_adapter(name: str) -> BaseAdapter:
    """Return an adapter instance by name."""
    from filemapper.adapters.audiobook import AudiobookAdapter

    adapters: dict[str, BaseAdapter] = {
        "generic": GenericAdapter(),
        "audiobook": AudiobookAdapter(),
    }
    if name not in adapters:
        raise ValueError(f"Unknown adapter '{name}'. Available: {', '.join(adapters)}")
    return adapters[name]
