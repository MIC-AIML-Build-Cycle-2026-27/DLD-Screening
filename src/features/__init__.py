"""Acoustic feature extraction utilities for child speech analysis."""

from __future__ import annotations

from typing import Any

__all__ = [
    "TARGET_SAMPLE_RATE",
    "extract_acoustic_features",
    "extract_batch",
]


def __getattr__(name: str) -> Any:
    """Lazy-load acoustic symbols so `python -m src.features.acoustic` avoids runpy warnings."""
    if name in __all__:
        from src.features import acoustic

        return getattr(acoustic, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
