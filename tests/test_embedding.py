from __future__ import annotations

import json
import threading
from contextlib import nullcontext
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import pytest

from doclens.embedding import (
    BGE_M3_MODEL,
    E5_MAX_LENGTH,
    E5_PASSAGE_PREFIX,
    E5_QUERY_PREFIX,
    E5_SMALL_MODEL,
    EmbeddingConfig,
    EmbeddingError,
    EmbeddingResult,
    LocalEmbeddingProvider,
    OpenAICompatibleEmbeddingProvider,
    build_embedding_provider,
    config_from_env,
    embedding_chunking_version,
    embedding_encoding_version,
    embedding_normalization_version,
    revision_matches,
    suggested_local_config,
)


def test_disabled_and_lazy_local() -> None:
    disabled = build_embedding_provider(EmbeddingConfig())
    with pytest.raises(EmbeddingError, match="disabled"):
        disabled.embed_query("hello")
    config = suggested_local_config()
    provider = LocalEmbeddingProvider(config)
    assert provider._model is None
    assert config.model == E5_SMALL_MODEL
    assert config.query_prefix == E5_QUERY_PREFIX
    assert config.passage_prefix == E5_PASSAGE_PREFIX
    assert config.max_length == E5_MAX_LENGTH
    provider.close()


def test_bge_is_opt_in_without_e5_prefixes() -> None:
    config = suggested_local_config(BGE_M3_MODEL)
    assert config.query_prefix == ""
    assert config.passage_prefix == ""
    assert config.model == BGE_M3_MODEL


def test_config_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DOCLENS_EMBEDDING_PROVIDER", "local")
    monkeypatch.setenv("DOCLENS_EMBEDDING_MODEL", E5_SMALL_MODEL)
    monkeypatch.setenv("DOCLENS_EMBEDDING_DEVICE", "cpu")
    config = config_from_env()
    assert config.model == E5_SMALL_MODEL
    assert config.query_prefix == E5_QUERY_PREFIX
    assert config.passage_prefix == E5_PASSAGE_PREFIX
    assert config.device == "cpu"


def test_local_provider_env_defaults_to_configurable_e5_small(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DOCLENS_EMBEDDING_PROVIDER", "local")
    monkeypatch.setenv("DOCLENS_EMBEDDING_DEVICE", "cpu")
    config = config_from_env()
    assert config.model == E5_SMALL_MODEL
    assert config.query_prefix == E5_QUERY_PREFIX
    assert config.passage_prefix == E5_PASSAGE_PREFIX
    assert config.max_length == E5_MAX_LENGTH


def test_invalid_provider_and_nul_identity_are_rejected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DOCLENS_EMBEDDING_PROVIDER", "unknown")
    with pytest.raises(ValueError, match="Unsupported embedding provider"):
        config_from_env()
    with pytest.raises(ValueError, match="NUL"):
        suggested_local_config(revision="bad\0revision")


def test_namespace_encoding_versions_isolate_chunking_and_prefixes() -> None:
    config = suggested_local_config()
    baseline = (
        embedding_chunking_version(config),
        embedding_encoding_version(config),
        embedding_normalization_version(config),
    )
    assert baseline[1:] == ("transformers-mean-512", "l2-v1")
    changed = suggested_local_config(
        max_chunk_chars=1000,
        prefix_version="e5-v2",
        normalization_version="l2-v2",
        encoding_version="transformers-mean-512-pooling-v2",
    )
    assert (
        embedding_chunking_version(changed),
        embedding_encoding_version(changed),
        embedding_normalization_version(changed),
    ) != baseline
    assert embedding_chunking_version(suggested_local_config(max_length=256)) != baseline[0]


def test_revision_matching_accepts_commit_prefix_but_not_other_tags() -> None:
    full = "614241f622f53c4eeff9890bdc4f31cfecc418b3"
    assert revision_matches("614241f", full)
    assert revision_matches(full.upper(), full)
    assert not revision_matches("deadbee", full)
    assert not revision_matches("main", full)
    assert revision_matches("local-snapshot", "local-snapshot")
    assert not revision_matches(None, "unknown")
    assert revision_matches(None, full)


class _Tensor:
    def __init__(self, values: list[list[list[float]]]) -> None:
        self.values = values
        self.dtype = "fp32"

    @property
    def shape(self) -> tuple[int, ...]:
        dimensions = []
        values = self.values
        while isinstance(values, list):
            dimensions.append(len(values))
            values = values[0]
        return tuple(dimensions)

    def to(self, device: object, dtype: object | None = None) -> "_Tensor":
        self.dtype = dtype or self.dtype
        return self

    def float(self) -> "_Tensor":
        self.dtype = "fp32"
        return self

    def cpu(self) -> "_Tensor":
        return self

    def __getitem__(self, key: tuple) -> "_Tensor":
        rows, column = key
        assert isinstance(rows, slice) and column == 0
        return _Tensor([[row[column]] for row in self.values[rows]])

    def unsqueeze(self, axis: int) -> "_Tensor":
        assert axis == -1
        if len(self.shape) == 2:
            return _Tensor([[[value] for value in row] for row in self.values])
        return _Tensor([[[value] for value in row] for row in self.values])

    def tolist(self) -> list[list[list[float]]]:
        return self.values

    def sum(self, dim: int) -> "_Tensor":
        assert dim == 1
        if len(self.shape) == 3:
            return _Tensor([
                [sum(vector[index] for vector in row) for index in range(len(row[0]))]
                for row in self.values
            ])
        if len(self.shape) == 2:
            return _Tensor([[sum(row)] for row in self.values])
        raise AssertionError("unexpected test tensor rank")

    def clamp(self, min: float) -> "_Tensor":
        if len(self.shape) == 3:
            return _Tensor([max(value[0], min) for value in self.values[0]])
        return _Tensor([[max(row[0], min)] for row in self.values])

    def __mul__(self, other: "_Tensor") -> "_Tensor":
        assert len(self.shape) == len(other.shape) == 3
        def apply(hidden: list, mask: list) -> list:
            if isinstance(hidden[0], list):
                return [
                    apply(token, mask[index] if isinstance(mask[0], list) else mask)
                    for index, token in enumerate(hidden)
                ]
            return [value * mask[0] for value in hidden]

        return _Tensor(apply(self.values, other.values))

    def __truediv__(self, other: "_Tensor") -> "_Tensor":
        assert len(self.shape) == len(other.shape) == 2
        return _Tensor([
            [value / other_row[0] for value in row]
            for row, other_row in zip(self.values, other.values)
        ])


class _Tokenizer:
    def __init__(self) -> None:
        self.calls: list[dict] = []
        self.is_fast = True

    def num_special_tokens_to_add(self, pair: bool = False) -> int:
        assert pair is False
        return 2

    def _offsets(self, text: str) -> list[tuple[int, int]]:
        return [(index, index + 1) for index in range(len(text))]

    def __call__(self, batch: list[str], **kwargs: object) -> dict:
        if kwargs.get("return_offsets_mapping"):
            return {
                "input_ids": [[ord(character) for character in text] for text in batch],
                "offset_mapping": [self._offsets(text) for text in batch],
                "attention_mask": [[1] * len(text) for text in batch],
            }
        if "return_tensors" not in kwargs:
            return {
                "input_ids": [[ord(character) for character in text] for text in batch],
                "attention_mask": [[1] * len(text) for text in batch],
            }
        self.calls.append({"texts": batch, **kwargs})
        return {"last_hidden_state": _Tensor([[[1.0, 0.0], [3.0, 4.0]] for _ in batch]), "attention_mask": _Tensor([[1.0, 1.0] for _ in batch])}


class _Model:
    def __init__(self) -> None:
        self.config = type("Config", (), {"_commit_hash": "abc123", "hidden_size": 2})()
        self.device = "cpu"

    def parameters(self):
        return iter([type("Parameter", (), {"device": "cpu"})()])

    def to(self, device: str) -> None:
        self.device = device

    def eval(self) -> None:
        return None

    def __call__(self, **inputs: object) -> object:
        return type("Output", (), {"last_hidden_state": inputs["last_hidden_state"]})()


def test_local_e5_prefix_pooling_normalization_and_chunks(monkeypatch: pytest.MonkeyPatch) -> None:
    import sys
    import types

    model = _Model()
    tokenizer = _Tokenizer()
    torch = types.SimpleNamespace(
        float32="fp32", float16="fp16", bfloat16="bf16", inference_mode=nullcontext,
        cuda=types.SimpleNamespace(is_available=lambda: False),
    )
    transformers = types.SimpleNamespace(
        AutoModel=types.SimpleNamespace(from_pretrained=lambda *args, **kwargs: model),
        AutoTokenizer=types.SimpleNamespace(from_pretrained=lambda *args, **kwargs: tokenizer),
    )
    monkeypatch.setitem(sys.modules, "torch", torch)
    monkeypatch.setitem(sys.modules, "transformers", transformers)
    config = suggested_local_config(device="cpu", batch_size=2, max_chunk_chars=3, allow_model_download=True)
    provider = LocalEmbeddingProvider(config)
    result = provider.embed_documents(["abcdef"])
    assert tokenizer.calls[0]["texts"] == ["passage: abc", "passage: def"]
    assert tokenizer.calls[0]["max_length"] == 512
    assert tokenizer.calls[0]["truncation"] is True
    assert len(result.vectors) == 1
    assert result.dimension == 2
    assert result.model_revision == "abc123"
    assert result.precision == "fp32"
    assert result.prefix_version == "e5-v1"
    assert len(result.chunks[0]) > 1
    assert sum(value * value for value in result.vectors[0]) == pytest.approx(1.0)
    query = provider.embed_query("abc")
    assert tokenizer.calls[-1]["texts"] == ["query: abc"]
    assert query.vectors[0] == pytest.approx([2**-0.5, 2**-0.5])
    provider.close()


def test_local_empty_batch_rejected() -> None:
    provider = LocalEmbeddingProvider(suggested_local_config())
    with pytest.raises(EmbeddingError) as error:
        provider.embed_documents([])
    assert error.value.code == "invalid_input"
    provider.close()


def test_local_chunks_respect_token_limit_and_preserve_text() -> None:
    provider = LocalEmbeddingProvider(suggested_local_config())
    tokenizer = _Tokenizer()
    text = "abcdefghij"
    pieces = provider._token_chunks(tokenizer, text, "passage: ", 4, 2000)
    assert "".join(piece.removeprefix("passage: ") for _, _, piece in pieces) == text
    for _, _, piece in pieces:
        assert provider._token_count(tokenizer, piece) <= 4
    assert pieces == [
        (0, 4, "passage: abcd"),
        (4, 8, "passage: efgh"),
        (8, 10, "passage: ij"),
    ]
    provider.close()


def test_local_chunks_respect_character_window_within_token_limit() -> None:
    provider = LocalEmbeddingProvider(suggested_local_config(max_chunk_chars=3))
    tokenizer = _Tokenizer()
    pieces = provider._token_chunks(tokenizer, "abcdefghij", "query: ", 5, 3)
    assert "".join(piece.removeprefix("query: ") for _, _, piece in pieces) == "abcdefghij"
    assert [end - start for start, end, _ in pieces] == [3, 3, 3, 1]
    assert all(provider._token_count(tokenizer, piece) <= 5 for _, _, piece in pieces)
    provider.close()


def test_long_text_is_not_truncated_when_token_limit_is_not_binding() -> None:
    provider = LocalEmbeddingProvider(suggested_local_config())
    tokenizer = _Tokenizer()
    text = "synthetic public text " * 100
    assert len(text) > 512
    pieces = provider._token_chunks(tokenizer, text, "", 2**31, len(text))
    assert pieces == [(0, len(text), text)]
    provider.close()


@pytest.fixture()
def mock_embeddings_server():
    calls: list[dict] = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            size = int(self.headers["Content-Length"])
            payload = json.loads(self.rfile.read(size))
            calls.append({"path": self.path, "payload": payload, "authorization": self.headers.get("Authorization")})
            if self.path.startswith("/fail") and len(calls) < 3:
                self.send_response(503)
                self.end_headers()
                return
            vectors = []
            for index, text in enumerate(payload["input"]):
                vectors.append({"index": index, "embedding": [3.0, 4.0]})
            body = json.dumps({"data": vectors, "model": "mock-model", "usage": {"prompt_tokens": 2}}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:
            return None

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", calls
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def test_openai_mock_dimensions_usage_and_retry(mock_embeddings_server, monkeypatch: pytest.MonkeyPatch) -> None:
    base, calls = mock_embeddings_server
    monkeypatch.setenv("DUMMY_DOCLENS_KEY", "dummy-key")
    config = EmbeddingConfig(
        provider="openai_compatible", api_base=base + "/fail", model="mock-model",
        dimension=2, api_key_env="DUMMY_DOCLENS_KEY", allow_api_egress=True,
        timeout_seconds=2, max_retries=2,
    )
    provider = OpenAICompatibleEmbeddingProvider(config)
    result = provider.embed_documents(["public text"])
    assert len(calls) == 3
    assert calls[0]["authorization"] == "Bearer dummy-key"
    assert calls[0]["payload"]["dimensions"] == 2
    assert result.vectors == [[0.6, 0.8]]
    assert result.model_revision == "mock-model"
    assert result.usage == {"prompt_tokens": 2}


def test_openai_requires_explicit_egress() -> None:
    with pytest.raises(EmbeddingError) as error:
        OpenAICompatibleEmbeddingProvider(EmbeddingConfig(
            provider="openai_compatible", api_base="https://example.invalid/v1",
            model="mock", dimension=2,
        ))
    assert error.value.code == "egress_disabled"


def test_local_remote_model_name_requires_immutable_revision() -> None:
    with pytest.raises(ValueError, match="immutable commit hashes"):
        LocalEmbeddingProvider(suggested_local_config(revision="main"))
    provider = LocalEmbeddingProvider(suggested_local_config(revision="614241f"))
    provider.close()


def test_local_snapshot_revision_is_content_derived(tmp_path) -> None:
    from doclens.embedding import _local_revision

    (tmp_path / "config.json").write_text('{"hidden_size": 384}', encoding="utf-8")
    first = _local_revision(tmp_path)
    assert first.startswith("local-")
    (tmp_path / "model.safetensors").write_bytes(b"synthetic-public-weights")
    second = _local_revision(tmp_path)
    assert second != first
    assert _local_revision(tmp_path) == second


def test_batch_provider_enforces_query_rate_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    from doclens.embedding import BatchEmbeddingProvider

    class StubProvider:
        def embed_query(self, text: str) -> EmbeddingResult:
            return EmbeddingResult(
                vectors=[[1.0, 0.0]], provider="openai_compatible", model_id="mock",
                model_revision="r1", dimension=2,
            )

        def embed_documents(self, texts: list[str]) -> EmbeddingResult:
            return self.embed_query(texts[0])

    config = EmbeddingConfig(
        provider="openai_compatible", batch_size=1, concurrency=2,
        rate_limit_per_minute=12000,
    )
    batched = BatchEmbeddingProvider(StubProvider(), config)
    sleeps: list[float] = []
    clock = [100.0]

    def record_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        clock[0] += seconds

    monkeypatch.setattr("doclens.embedding.time.sleep", record_sleep)
    monkeypatch.setattr("doclens.embedding.time.monotonic", lambda: clock[0])
    result = batched.embed_documents(["one", "two", "three"])
    assert len(result.vectors) == 3
    assert len(sleeps) == 2
    assert all(seconds == pytest.approx(0.005) for seconds in sleeps)
