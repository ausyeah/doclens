"""Optional embedding providers with no heavyweight imports at module load."""

from __future__ import annotations

import copy
import hashlib
import math
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

import httpx

E5_SMALL_MODEL = "intfloat/multilingual-e5-small"
BGE_M3_MODEL = "BAAI/bge-m3"
E5_QUERY_PREFIX = "query: "
E5_PASSAGE_PREFIX = "passage: "
E5_MAX_LENGTH = 512
_COMMIT_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")


class EmbeddingError(RuntimeError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def chunk_text(text: str, max_chars: int = 2000) -> list[str]:
    if max_chars <= 0:
        raise ValueError("max_chars must be positive")
    if not text:
        return [""]
    return [text[index : index + max_chars] for index in range(0, len(text), max_chars)]


def normalize_vector(vector: list[float]) -> list[float]:
    norm = math.sqrt(sum(value * value for value in vector))
    if not math.isfinite(norm) or norm <= 0:
        raise EmbeddingError("invalid_vector", "Embedding has no finite nonzero norm")
    return [value / norm for value in vector]


@dataclass
class EmbeddingResult:
    vectors: list[list[float]]
    provider: str
    model_id: str
    model_revision: str
    dimension: int
    normalized: bool = True
    usage: dict[str, Any] | None = None
    precision: str = "fp32"
    prefix_version: str = "raw-v1"
    normalization_version: str = "l2-v1"
    chunking_version: str = "text-v1"
    chunks: list[list[list[int]]] | None = None
    input_kind: str | None = None
    encoding_version: str = "legacy-v0"

    def __post_init__(self) -> None:
        if self.dimension <= 0 or len(self.vectors) == 0:
            raise EmbeddingError("invalid_input", "A nonempty batch and positive dimension are required")
        for vector in self.vectors:
            if len(vector) != self.dimension:
                raise EmbeddingError("dimension_mismatch", "Embedding dimension does not match metadata")
            if not all(math.isfinite(value) for value in vector):
                raise EmbeddingError("invalid_vector", "Embedding contains non-finite values")
        if self.chunks is not None and len(self.chunks) != len(self.vectors):
            raise EmbeddingError("invalid_input", "Chunk spans must match the vector count")


@dataclass
class EmbeddingConfig:
    provider: str = "none"
    model: str = ""
    model_path: str | None = None
    revision: str | None = None
    dimension: int | None = None
    device: str = "auto"
    batch_size: int = 16
    timeout_seconds: float = 30.0
    inference_timeout_seconds: float = 120.0
    max_retries: int = 2
    concurrency: int = 1
    rate_limit_per_minute: int = 0
    query_prefix: str = ""
    passage_prefix: str = ""
    precision: str = "fp32"
    max_length: int = E5_MAX_LENGTH
    pooling: str = "mean"
    api_base: str | None = None
    api_key_env: str = "DOCLENS_EMBEDDING_API_KEY"
    allow_api_egress: bool = False
    local_files_only: bool = False
    allow_model_download: bool = False
    trust_remote_code: bool = False
    max_chunk_chars: int = 2000
    embedding_version: str = "v1"
    prefix_version: str = "raw-v1"
    chunking_version: str = ""
    normalization_version: str = ""
    encoding_version: str = ""
    input_version: str = ""

    def validate(self) -> None:
        if self.provider not in {"none", "local", "openai_compatible"}:
            raise ValueError(f"Unsupported embedding provider: {self.provider}")
        for name in (
            "provider", "model", "model_path", "revision", "api_base", "api_key_env",
            "embedding_version", "prefix_version", "chunking_version",
            "normalization_version", "encoding_version", "input_version",
        ):
            value = getattr(self, name)
            if isinstance(value, str) and "\0" in value:
                raise ValueError(f"{name} cannot contain NUL characters")
        if self.device not in {"auto", "cpu", "cuda"}:
            raise ValueError("device must be auto, cpu or cuda")
        if self.batch_size <= 0 or self.concurrency <= 0 or self.max_length <= 0:
            raise ValueError("batch_size, concurrency and max_length must be positive")
        if self.max_retries < 0 or self.rate_limit_per_minute < 0:
            raise ValueError("Retries and rate limits cannot be negative")
        if self.timeout_seconds <= 0 or self.inference_timeout_seconds <= 0:
            raise ValueError("Timeouts must be positive")
        if self.dimension is not None and self.dimension <= 0:
            raise ValueError("dimension must be positive")
        if self.max_chunk_chars <= 0:
            raise ValueError("max_chunk_chars must be positive")
        if self.pooling not in {"mean", "cls"}:
            raise ValueError("pooling must be mean or cls")
        if self.chunking_version == "input-v1":
            raise ValueError("input-v1 is reserved for API providers")
        if self.provider == "local" and not (self.model_path or self.model):
            raise ValueError("Local embedding requires a model or model_path")


class EmbeddingProvider(Protocol):
    def embed_documents(self, texts: list[str]) -> EmbeddingResult: ...
    def embed_query(self, text: str) -> EmbeddingResult: ...


def suggested_local_config(model: str = E5_SMALL_MODEL, **overrides: Any) -> EmbeddingConfig:
    name = model.replace("\\", "/").rsplit("/", 1)[-1].lower()
    config = EmbeddingConfig(provider="local", model=model)
    if "multilingual-e5" in name:
        config.query_prefix = E5_QUERY_PREFIX
        config.passage_prefix = E5_PASSAGE_PREFIX
        config.max_length = E5_MAX_LENGTH
        config.pooling = "mean"
        config.prefix_version = "e5-v1"
    else:
        config.query_prefix = ""
        config.passage_prefix = ""
        config.max_length = 8192 if "bge-m3" in name else 512
        config.pooling = "cls"
        config.prefix_version = "raw-v1"
    for key, value in overrides.items():
        if not hasattr(config, key):
            raise TypeError(f"Unknown embedding option: {key}")
        setattr(config, key, value)
    config.validate()
    return config


def embedding_chunking_version(config: EmbeddingConfig) -> str:
    if config.chunking_version:
        return config.chunking_version
    if config.provider == "openai_compatible":
        return "input-v1"
    suffix = f"chars-{config.max_chunk_chars}-tokens-{config.max_length}"
    if config.input_version:
        suffix += f"-{config.input_version}"
    return "token-window-v1-" + suffix


def embedding_encoding_version(config: EmbeddingConfig) -> str:
    if config.encoding_version:
        return config.encoding_version
    if config.provider == "openai_compatible":
        return "http-input-v1"
    return f"transformers-{config.pooling}-{config.max_length}"


def embedding_normalization_version(config: EmbeddingConfig) -> str:
    return config.normalization_version or "l2-v1"


def revision_matches(requested: str | None, actual: str) -> bool:
    if not requested:
        return bool(actual) and actual != "unknown"
    if _COMMIT_RE.fullmatch(requested):
        return actual.lower().startswith(requested.lower())
    return requested == actual


def _local_revision(path: Path) -> str:
    suffixes = {".json", ".txt", ".model", ".safetensors", ".bin"}
    files = sorted(
        (
            item
            for item in path.rglob("*")
            if item.is_file()
            and not item.is_symlink()
            and item.suffix.lower() in suffixes
        ),
        key=lambda item: item.relative_to(path).as_posix(),
    )
    if not files:
        raise EmbeddingError(
            "revision_unavailable",
            "Could not identify the local model files; set an explicit revision",
        )
    digest = hashlib.sha256()
    for item in files:
        digest.update(item.relative_to(path).as_posix().encode("utf-8"))
        digest.update(b"\0")
        with item.open("rb") as handle:
            while chunk := handle.read(1024 * 1024):
                digest.update(chunk)
        digest.update(b"\0")
    return "local-" + digest.hexdigest()[:24]


def config_from_env(env: dict[str, str] | None = None) -> EmbeddingConfig:
    source = os.environ if env is None else env
    provider = source.get("DOCLENS_EMBEDDING_PROVIDER", "none").strip().lower()
    if provider in {"disabled", "off"}:
        provider = "none"
    if provider not in {"none", "local", "openai_compatible"}:
        raise ValueError(f"Unsupported embedding provider: {provider}")
    model = source.get("DOCLENS_EMBEDDING_MODEL", "")
    model_path = source.get("DOCLENS_EMBEDDING_MODEL_PATH")
    config = EmbeddingConfig(
        provider=provider,
        model=model,
        model_path=model_path,
        revision=source.get("DOCLENS_EMBEDDING_REVISION"),
        device=source.get("DOCLENS_EMBEDDING_DEVICE", "auto"),
        precision=source.get("DOCLENS_EMBEDDING_PRECISION", "fp32"),
        pooling=source.get("DOCLENS_EMBEDDING_POOLING", "mean"),
        max_length=int(source.get("DOCLENS_EMBEDDING_MAX_LENGTH", "512")),
        api_base=source.get("DOCLENS_EMBEDDING_API_BASE"),
        api_key_env=source.get("DOCLENS_EMBEDDING_API_KEY_ENV", "DOCLENS_EMBEDDING_API_KEY"),
        allow_api_egress=source.get("DOCLENS_EMBEDDING_ALLOW_API_EGRESS", "").lower()
        in {"1", "true", "yes"},
        local_files_only=source.get("DOCLENS_EMBEDDING_LOCAL_FILES_ONLY", "").lower()
        in {"1", "true", "yes"},
        allow_model_download=source.get("DOCLENS_EMBEDDING_ALLOW_MODEL_DOWNLOAD", "").lower()
        in {"1", "true", "yes"},
        trust_remote_code=source.get("DOCLENS_EMBEDDING_TRUST_REMOTE_CODE", "").lower()
        in {"1", "true", "yes"},
        batch_size=int(source.get("DOCLENS_EMBEDDING_BATCH_SIZE", "16")),
        concurrency=int(source.get("DOCLENS_EMBEDDING_CONCURRENCY", "1")),
        rate_limit_per_minute=int(source.get("DOCLENS_EMBEDDING_RATE_LIMIT", "0")),
        timeout_seconds=float(source.get("DOCLENS_EMBEDDING_TIMEOUT", "30")),
        inference_timeout_seconds=float(source.get("DOCLENS_EMBEDDING_INFERENCE_TIMEOUT", "120")),
        max_retries=int(source.get("DOCLENS_EMBEDDING_RETRIES", "2")),
        dimension=int(source["DOCLENS_EMBEDDING_DIMENSION"])
        if source.get("DOCLENS_EMBEDDING_DIMENSION")
        else None,
        chunking_version=source.get("DOCLENS_EMBEDDING_CHUNKING_VERSION", ""),
        normalization_version=source.get("DOCLENS_EMBEDDING_NORMALIZATION_VERSION", ""),
        encoding_version=source.get("DOCLENS_EMBEDDING_ENCODING_VERSION", ""),
        input_version=source.get("DOCLENS_EMBEDDING_INPUT_VERSION", ""),
        max_chunk_chars=int(source.get("DOCLENS_EMBEDDING_MAX_CHUNK_CHARS", "2000")),
        embedding_version=source.get("DOCLENS_EMBEDDING_VERSION", "v1"),
    )
    if provider == "local":
        if not config.model and not config.model_path:
            config.model = E5_SMALL_MODEL
        suggested = suggested_local_config(
            config.model or model_path or "", dimension=config.dimension
        )
        config.query_prefix = source.get("DOCLENS_EMBEDDING_QUERY_PREFIX", suggested.query_prefix)
        config.passage_prefix = source.get("DOCLENS_EMBEDDING_PASSAGE_PREFIX", suggested.passage_prefix)
        config.max_length = int(source.get("DOCLENS_EMBEDDING_MAX_LENGTH", str(suggested.max_length)))
        config.pooling = source.get("DOCLENS_EMBEDDING_POOLING", suggested.pooling)
        config.prefix_version = source.get("DOCLENS_EMBEDDING_PREFIX_VERSION", suggested.prefix_version)
    elif provider == "openai_compatible":
        config.query_prefix = source.get("DOCLENS_EMBEDDING_QUERY_PREFIX", "")
        config.passage_prefix = source.get("DOCLENS_EMBEDDING_PASSAGE_PREFIX", "")
        config.prefix_version = source.get("DOCLENS_EMBEDDING_PREFIX_VERSION", "raw-v1")
    else:
        config.query_prefix = source.get("DOCLENS_EMBEDDING_QUERY_PREFIX", "")
        config.passage_prefix = source.get("DOCLENS_EMBEDDING_PASSAGE_PREFIX", "")
        config.prefix_version = source.get("DOCLENS_EMBEDDING_PREFIX_VERSION", "raw-v1")
    config.query_prefix = source.get("DOCLENS_EMBEDDING_QUERY_PREFIX", config.query_prefix)
    config.passage_prefix = source.get("DOCLENS_EMBEDDING_PASSAGE_PREFIX", config.passage_prefix)
    config.prefix_version = source.get("DOCLENS_EMBEDDING_PREFIX_VERSION", config.prefix_version)
    config.validate()
    return config


class LocalEmbeddingProvider:
    def __init__(self, config: EmbeddingConfig) -> None:
        config.validate()
        if config.provider != "local":
            raise ValueError("LocalEmbeddingProvider requires provider=local")
        if config.precision not in {"fp32", "fp16", "bf16"}:
            raise ValueError("Local precision must be fp32, fp16 or bf16")
        if config.pooling not in {"mean", "cls"}:
            raise ValueError("Local pooling must be mean or cls")
        requested_path = Path(config.model_path or config.model).expanduser()
        is_local_directory = config.model_path is not None or requested_path.is_dir()
        if (
            not is_local_directory
            and config.revision
            and not _COMMIT_RE.fullmatch(config.revision)
        ):
            raise ValueError(
                "Remote model revisions must be immutable commit hashes; "
                "use model_path for a local snapshot"
            )
        self.config = config
        self._model: Any = None
        self._tokenizer: Any = None
        self._revision = config.revision or "unknown"
        self._dimension = config.dimension
        self._lock = threading.Lock()
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="doclens-inference")
        self._rate_lock = threading.Lock()
        self._next_request = 0.0
        self._closed = False

    def _load(self) -> tuple[Any, Any]:
        with self._lock:
            if self._closed:
                raise EmbeddingError("provider_closed", "Local embedding provider is closed")
            if self._model is not None:
                return self._model, self._tokenizer
            try:
                import torch
                from transformers import AutoModel, AutoTokenizer
            except ImportError as exc:
                raise EmbeddingError(
                    "dependency_missing",
                    "Local embeddings require the optional 'local' dependencies (torch and transformers)",
                ) from exc
            requested = self.config.model_path or self.config.model
            if self.config.device in {"cuda", "auto"} and not torch.cuda.is_available():
                if self.config.device == "cuda":
                    raise EmbeddingError("device_unavailable", "CUDA was requested but is unavailable")
            device = "cuda" if self.config.device == "auto" and torch.cuda.is_available() else (
                self.config.device if self.config.device != "auto" else "cpu"
            )
            dtype = {"fp32": torch.float32, "fp16": torch.float16, "bf16": torch.bfloat16}[
                self.config.precision
            ]
            if device == "cpu" and self.config.precision != "fp32":
                raise EmbeddingError("invalid_device", "CPU local embeddings currently require fp32")
            local_only = self.config.local_files_only or not self.config.allow_model_download
            try:
                tokenizer = AutoTokenizer.from_pretrained(
                    requested,
                    revision=self.config.revision,
                    local_files_only=local_only,
                    trust_remote_code=self.config.trust_remote_code,
                )
                model = AutoModel.from_pretrained(
                    requested,
                    revision=self.config.revision,
                    local_files_only=local_only,
                    trust_remote_code=self.config.trust_remote_code,
                    torch_dtype=dtype,
                )
            except Exception as exc:
                raise EmbeddingError("model_load_failed", f"Could not load local embedding model: {exc}") from exc
            self._revision = self._resolve_local_revision(model, requested)
            self._dimension = int(model.config.hidden_size)
            if self.config.dimension is not None and self._dimension != self.config.dimension:
                raise EmbeddingError("dimension_mismatch", "Loaded model dimension differs from configuration")
            model.to(device)
            model.eval()
            self._tokenizer = tokenizer
            self._model = model
            return model, tokenizer

    def _resolve_local_revision(self, model: Any, requested: str) -> str:
        commit = getattr(model.config, "_commit_hash", None)
        if commit:
            if self.config.revision and not revision_matches(self.config.revision, commit):
                raise EmbeddingError(
                    "revision_mismatch",
                    "Configured revision does not match the loaded model commit",
                )
            return str(commit)
        if self.config.revision:
            return self.config.revision
        path = Path(requested).expanduser()
        if not path.is_dir():
            raise EmbeddingError(
                "revision_unavailable",
                "The loaded model did not expose a revision; set an explicit revision",
            )
        return _local_revision(path)

    def _rate_limit(self) -> None:
        if self.config.rate_limit_per_minute <= 0 or self._closed:
            return
        with self._rate_lock:
            now = time.monotonic()
            wait = max(0.0, self._next_request - now)
            self._next_request = max(now, self._next_request) + 60.0 / self.config.rate_limit_per_minute
            if self._closed:
                raise EmbeddingError("provider_closed", "Local embedding provider is closed")
        if wait:
            time.sleep(wait)

    def _encode(self, texts: list[str], prefix: str, input_kind: str) -> EmbeddingResult:
        if not texts or any(not isinstance(text, str) or not text.strip() for text in texts):
            raise EmbeddingError("invalid_input", "Embedding input must contain nonempty strings")
        model, tokenizer = self._load()
        import torch

        chunks: list[list[list[int]]] = [[] for _ in texts]
        owners: list[int] = []
        chunk_inputs: list[str] = []
        special_tokens = tokenizer.num_special_tokens_to_add(pair=False)
        token_budget = self.config.max_length - int(special_tokens)
        if token_budget <= 0:
            raise EmbeddingError(
                "invalid_config", "max_length must leave room for model special tokens"
            )
        for owner, text in enumerate(texts):
            for start, end, piece in self._token_chunks(
                tokenizer, text, prefix, token_budget, self.config.max_chunk_chars
            ):
                chunks[owner].append([start, end])
                owners.append(owner)
                chunk_inputs.append(piece)
        vectors: list[list[float]] = []
        try:
            for start in range(0, len(chunk_inputs), self.config.batch_size):
                self._rate_limit()
                batch = chunk_inputs[start : start + self.config.batch_size]
                inputs = tokenizer(
                    batch,
                    padding=True,
                    truncation=True,
                    max_length=self.config.max_length,
                    return_tensors="pt",
                )
                device = next(model.parameters()).device
                inputs = {key: value.to(device) for key, value in inputs.items()}
                with torch.inference_mode():
                    hidden = model(**inputs).last_hidden_state
                mask = inputs["attention_mask"].unsqueeze(-1).to(hidden.dtype)
                if self.config.pooling == "cls":
                    pooled = hidden[:, 0]
                else:
                    pooled = (hidden * mask).sum(dim=1) / mask.sum(dim=1).clamp(min=1)
                if pooled.dtype in {torch.float16, torch.bfloat16}:
                    pooled = pooled.float()
                vectors.extend(normalize_vector(vector) for vector in pooled.cpu().tolist())
        except EmbeddingError:
            raise
        except Exception as exc:
            raise EmbeddingError("inference_failed", f"Local embedding inference failed: {exc}") from exc
        merged: list[list[float]] = []
        for owner in range(len(texts)):
            parts = [vector for index, vector in enumerate(vectors) if owners[index] == owner]
            average = [sum(values) / len(parts) for values in zip(*parts)]
            merged.append(normalize_vector(average))
        return EmbeddingResult(
            vectors=merged,
            provider="local",
            model_id=self.config.model_path or self.config.model,
            model_revision=self._revision,
            dimension=self._dimension or self.config.dimension or 0,
            normalized=True,
            precision=self.config.precision,
            prefix_version=self.config.prefix_version,
            chunking_version=embedding_chunking_version(self.config),
            normalization_version=embedding_normalization_version(self.config),
            chunks=chunks,
            input_kind=input_kind,
            encoding_version=embedding_encoding_version(self.config),
        )

    def _token_chunks(
        self,
        tokenizer: Any,
        text: str,
        prefix: str,
        token_budget: int,
        max_chars: int,
    ) -> list[tuple[int, int, str]]:
        if not getattr(tokenizer, "is_fast", False):
            raise EmbeddingError(
                "tokenizer_offsets_unavailable",
                "Token-aware chunking requires a fast tokenizer with offset mapping",
            )
        try:
            encoded = tokenizer(
                [text],
                add_special_tokens=False,
                truncation=False,
                return_offsets_mapping=True,
                return_attention_mask=False,
            )
            token_ids = encoded["input_ids"][0]
            if isinstance(token_ids, list) and token_ids and isinstance(token_ids[0], list):
                token_ids = token_ids[0]
            offset_ids = encoded["offset_mapping"][0]
            if isinstance(offset_ids, list) and offset_ids and isinstance(offset_ids[0][0], list):
                offset_ids = offset_ids[0]
        except Exception as exc:
            raise EmbeddingError(
                "tokenizer_offsets_unavailable",
                "Token-aware chunking requires tokenizer offset mapping",
            ) from exc
        if not token_ids:
            return [(0, len(text), prefix + text)]
        pieces: list[tuple[int, int, str]] = []
        start_index = 0
        while start_index < len(token_ids):
            start = max(0, int(offset_ids[start_index][0]))
            token_end = min(start_index + token_budget, len(token_ids))
            end = min(len(text), int(offset_ids[token_end - 1][1]))
            end = min(end, start + max_chars)
            if end <= start:
                raise EmbeddingError(
                    "chunking_failed", "Could not find a nonempty chunk offset"
                )
            if self._token_count(tokenizer, prefix + text[start:end]) > token_budget:
                low, high = start + 1, end
                while low < high:
                    middle = (low + high + 1) // 2
                    if self._token_count(
                        tokenizer, prefix + text[start:middle]
                    ) <= token_budget:
                        low = middle
                    else:
                        high = middle - 1
                end = low
            if self._token_count(tokenizer, prefix + text[start:end]) > token_budget:
                raise EmbeddingError(
                    "chunking_failed", "Could not find a nonempty token-bounded chunk"
                )
            pieces.append((start, end, prefix + text[start:end]))
            previous_index = start_index
            while start_index < len(token_ids) and int(offset_ids[start_index][1]) <= end:
                start_index += 1
            if start_index == previous_index:
                start_index += 1
        return pieces

    @staticmethod
    def _token_count(tokenizer: Any, text: str) -> int:
        encoded = tokenizer(
            text,
            add_special_tokens=False,
            truncation=False,
            return_attention_mask=False,
        )
        token_ids = encoded["input_ids"]
        if token_ids and isinstance(token_ids[0], list):
            token_ids = token_ids[0]
        return len(token_ids)

    def _run(self, texts: list[str], prefix: str, input_kind: str) -> EmbeddingResult:
        if self._closed:
            raise EmbeddingError("provider_closed", "Local embedding provider is closed")
        future = self._executor.submit(self._encode, texts, prefix, input_kind)
        try:
            return future.result(timeout=self.config.inference_timeout_seconds)
        except TimeoutError as exc:
            raise EmbeddingError("inference_timeout", "Local embedding inference timed out") from exc
        finally:
            if self._closed:
                self._executor.shutdown(wait=False, cancel_futures=True)

    def embed_documents(self, texts: list[str]) -> EmbeddingResult:
        return self._run(texts, self.config.passage_prefix, "document")

    def embed_query(self, text: str) -> EmbeddingResult:
        return self._run([text], self.config.query_prefix, "query")

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
        self._executor.shutdown(wait=False, cancel_futures=True)


class OpenAICompatibleEmbeddingProvider:
    def __init__(self, config: EmbeddingConfig) -> None:
        config.validate()
        if config.provider != "openai_compatible":
            raise ValueError("openai_compatible provider configuration required")
        if not config.allow_api_egress:
            raise EmbeddingError("egress_disabled", "API embeddings require explicit allow_api_egress=true")
        if not config.api_base:
            raise EmbeddingError("invalid_config", "API embeddings require api_base")
        if not config.model:
            raise EmbeddingError("invalid_config", "API embeddings require model")
        if config.dimension is None:
            raise EmbeddingError("invalid_config", "API embeddings require an explicit dimension")
        self.config = config

    def _embed(self, texts: list[str], prefix: str, input_kind: str) -> EmbeddingResult:
        if not texts or any(not isinstance(text, str) or not text.strip() for text in texts):
            raise EmbeddingError("invalid_input", "Embedding input must contain nonempty strings")
        api_key = os.environ.get(self.config.api_key_env)
        if not api_key:
            raise EmbeddingError("api_key_missing", f"API key environment variable {self.config.api_key_env} is not set")
        headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
        payload: dict[str, Any] = {
            "input": [prefix + text for text in texts],
            "model": self.config.model,
            "dimensions": self.config.dimension,
            "encoding_format": "float",
        }
        response: httpx.Response | None = None
        with httpx.Client(timeout=self.config.timeout_seconds) as client:
            for attempt in range(self.config.max_retries + 1):
                try:
                    response = client.post(
                        self.config.api_base.rstrip("/") + "/embeddings",
                        headers=headers,
                        json=payload,
                    )
                    if response.status_code < 400:
                        break
                    retryable = response.status_code in {408, 429} or response.status_code >= 500
                    if attempt >= self.config.max_retries or not retryable:
                        raise EmbeddingError(
                            "api_request_failed",
                            f"Embedding API returned HTTP {response.status_code}",
                        )
                except (httpx.TimeoutException, httpx.NetworkError) as exc:
                    if attempt >= self.config.max_retries:
                        raise EmbeddingError("api_request_failed", "Embedding API request failed") from exc
                if attempt < self.config.max_retries:
                    time.sleep(min(2**attempt, 8))
        assert response is not None
        if response.status_code >= 400:
            raise EmbeddingError(
                "api_request_failed", f"Embedding API returned HTTP {response.status_code}"
            )
        try:
            data = response.json()
            ordered = sorted(data["data"], key=lambda item: item["index"])
            vectors = [normalize_vector([float(value) for value in item["embedding"]]) for item in ordered]
        except EmbeddingError:
            raise
        except Exception as exc:
            raise EmbeddingError("invalid_response", "Embedding API returned an invalid response") from exc
        if len(vectors) != len(texts) or any(len(vector) != self.config.dimension for vector in vectors):
            raise EmbeddingError("dimension_mismatch", "Embedding API returned an unexpected batch or dimension")
        return EmbeddingResult(
            vectors=vectors,
            provider="openai_compatible",
            model_id=self.config.model,
            model_revision=str(self.config.revision or data.get("model") or self.config.model),
            dimension=self.config.dimension,
            normalized=True,
            usage=data.get("usage"),
            precision="api",
            input_kind=input_kind,
            prefix_version=self.config.prefix_version,
            chunking_version=embedding_chunking_version(self.config),
            normalization_version=embedding_normalization_version(self.config),
            encoding_version=embedding_encoding_version(self.config),
        )

    def embed_documents(self, texts: list[str]) -> EmbeddingResult:
        return self._embed(texts, self.config.passage_prefix, "document")

    def embed_query(self, text: str) -> EmbeddingResult:
        return self._embed([text], self.config.query_prefix, "query")

    def close(self) -> None:
        return None


class BatchEmbeddingProvider:
    def __init__(self, provider: EmbeddingProvider, config: EmbeddingConfig) -> None:
        self.provider = provider
        self.config = config
        self.last_result: EmbeddingResult | None = None
        self._rate_lock = threading.Lock()
        self._next_request = 0.0
        self._closed = False
        config.validate()
        if config.provider == "local":
            underlying = getattr(provider, "config", None)
            if underlying is not None:
                underlying = copy.copy(underlying)
                underlying.rate_limit_per_minute = 0
                provider.config = underlying

    def _wait(self) -> None:
        if self.config.rate_limit_per_minute <= 0 or self._closed:
            return
        with self._rate_lock:
            now = time.monotonic()
            wait = max(0.0, self._next_request - now)
            self._next_request = max(now, self._next_request) + 60.0 / self.config.rate_limit_per_minute
            if self._closed:
                raise EmbeddingError("provider_closed", "Embedding provider is closed")
        if wait:
            time.sleep(wait)

    def _run(self, texts: list[str], query: bool) -> EmbeddingResult:
        if not texts or any(not isinstance(text, str) or not text.strip() for text in texts):
            raise EmbeddingError("invalid_input", "Embedding input must contain nonempty strings")
        if self._closed:
            raise EmbeddingError("provider_closed", "Embedding provider is closed")
        batches: list[EmbeddingResult] = []
        with ThreadPoolExecutor(max_workers=self.config.concurrency) as executor:
            futures = []
            for start in range(0, len(texts), self.config.batch_size):
                batch = texts[start : start + self.config.batch_size]
                self._wait()
                futures.append(
                    executor.submit(self.provider.embed_query, batch[0])
                    if query
                    else executor.submit(self.provider.embed_documents, batch)
                )
            for future in futures:
                batches.append(future.result())
        expected = batches[0]
        for batch in batches:
            if any(
                getattr(batch, key) != getattr(expected, key)
                for key in (
                    "provider", "model_id", "model_revision", "dimension", "normalized",
                    "precision", "prefix_version", "normalization_version", "chunking_version",
                    "encoding_version",
                )
            ):
                raise EmbeddingError("namespace_mismatch", "Embedding batch changed model identity")
        if sum(len(batch.vectors) for batch in batches) != len(texts):
            raise EmbeddingError("dimension_mismatch", "Embedding provider returned an unexpected batch size")
        usage = expected.usage
        if usage is not None and len(batches) > 1:
            totals = {"prompt_tokens": 0, "total_tokens": 0}
            for batch in batches:
                for key in totals:
                    value = (batch.usage or {}).get(key)
                    if isinstance(value, (int, float)):
                        totals[key] += value
            usage = {**usage, **totals}
        result = EmbeddingResult(
            vectors=[vector for batch in batches for vector in batch.vectors],
            provider=expected.provider,
            model_id=expected.model_id,
            model_revision=expected.model_revision,
            dimension=expected.dimension,
            normalized=expected.normalized,
            usage=usage,
            precision=expected.precision,
            prefix_version=expected.prefix_version,
            normalization_version=expected.normalization_version,
            chunking_version=expected.chunking_version,
            input_kind="query" if query else "document",
            encoding_version=expected.encoding_version,
        )
        self.last_result = result
        return result

    def embed_documents(self, texts: list[str]) -> EmbeddingResult:
        return self._run(texts, False)

    def embed_query(self, text: str) -> EmbeddingResult:
        if self._closed:
            raise EmbeddingError("provider_closed", "Embedding provider is closed")
        return self._run([text], True)

    def close(self) -> None:
        with self._rate_lock:
            if self._closed:
                return
            self._closed = True
        close = getattr(self.provider, "close", None)
        if close:
            close()


class DisabledEmbeddingProvider:
    def embed_documents(self, texts: list[str]) -> EmbeddingResult:
        raise EmbeddingError("disabled", "Embeddings are disabled; configure a provider explicitly")

    def embed_query(self, text: str) -> EmbeddingResult:
        raise EmbeddingError("disabled", "Embeddings are disabled; configure a provider explicitly")


def build_embedding_provider(config: EmbeddingConfig, *, batched: bool = True) -> EmbeddingProvider:
    config.validate()
    if config.provider == "none":
        provider: EmbeddingProvider = DisabledEmbeddingProvider()
    elif config.provider == "local":
        provider = LocalEmbeddingProvider(config)
    elif config.provider == "openai_compatible":
        provider = OpenAICompatibleEmbeddingProvider(config)
    else:
        raise ValueError(f"Unsupported embedding provider: {config.provider}")
    if batched and config.provider == "openai_compatible":
        return BatchEmbeddingProvider(provider, config)
    return provider
