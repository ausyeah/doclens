"""Versioned embedding namespaces used by storage and retrieval."""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass
from typing import Any

from .embedding import EmbeddingResult


@dataclass(frozen=True)
class ModelNamespace:
    provider: str
    model_id: str
    model_revision: str
    dimension: int
    normalized: bool
    embedding_version: str
    precision: str = "fp32"
    prefix_version: str = "raw-v1"
    normalization_version: str = "l2-v1"
    chunking_version: str = "text-v1"
    encoding_version: str = "legacy-v0"

    def __post_init__(self) -> None:
        if self.dimension <= 0:
            raise ValueError("Vector dimension must be positive")
        if not self.model_id or not self.model_revision:
            raise ValueError("Model identity and revision are required")

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_result(
        cls, result: EmbeddingResult, *, query: bool, embedding_version: str = "v1"
    ) -> "ModelNamespace":
        return cls(
            provider=result.provider,
            model_id=result.model_id,
            model_revision=result.model_revision,
            dimension=result.dimension,
            normalized=result.normalized,
            embedding_version=embedding_version,
            precision=result.precision,
            prefix_version=result.prefix_version,
            normalization_version=result.normalization_version,
            chunking_version=result.chunking_version,
            encoding_version=result.encoding_version,
        )


@dataclass
class VectorWrite:
    block_id: int
    content_hash: str
    vector: list[float]

    def __post_init__(self) -> None:
        if not all(math.isfinite(value) for value in self.vector):
            raise ValueError("Vector contains non-finite values")
