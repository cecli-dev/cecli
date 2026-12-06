"""Shared direct ONNX text embedder and sqlite-vec loader.

Runs ``all-MiniLM-L6-v2`` directly via ``onnxruntime``, ``tokenizers``, and
``numpy`` (mean pooling weighted by ``attention_mask`` followed by L2
normalization to 384-dim unit ``float32`` vectors). Model artifacts are cached
under ``~/.cecli/caches/onnx/all-MiniLM-L6-v2`` and automatically reuse an
existing Chroma ONNX cache when already present on disk.
"""

from __future__ import annotations

import logging
import os
import tempfile
import threading
from pathlib import Path
from typing import TYPE_CHECKING, Optional

if TYPE_CHECKING:
    import sqlite3

    import numpy as np

logger = logging.getLogger(__name__)

EMBEDDING_DIM = 384
MODEL_NAME = "all-MiniLM-L6-v2"

_MAX_SEQ_LENGTH = 256
_DEFAULT_BATCH_SIZE = 64
_DOWNLOAD_TIMEOUT = 120
_DOWNLOAD_CHUNK_SIZE = 65536
_HF_MODEL_BASE_URL = "https://huggingface.co/Xenova/all-MiniLM-L6-v2/resolve/main"
_MODEL_FILES = (
    ("model.onnx", f"{_HF_MODEL_BASE_URL}/onnx/model.onnx"),
    ("tokenizer.json", f"{_HF_MODEL_BASE_URL}/tokenizer.json"),
)

_LOCK = threading.Lock()
_EMBEDDER: Optional[_Embedder] = None


def is_available() -> bool:
    """Return True if the ONNX embedder initializes cleanly, False otherwise."""
    return _get_embedder() is not None


def embed_texts(texts: list[str]) -> Optional[list[np.ndarray]]:
    """Embed a sequence of texts into L2-normalized 384-dim float32 vectors.

    Processes inputs in batches of 64. Returns ``None`` if the embedder cannot
    be initialized or inference fails.
    """
    if not texts:
        return []

    embedder = _get_embedder()
    if embedder is None:
        return None

    try:
        return embedder.embed(texts)
    except Exception as exc:
        logger.debug("Failed to embed %d text(s): %s", len(texts), exc)
        return None


def embed_text(text: str) -> Optional[np.ndarray]:
    """Embed a single text into an L2-normalized 384-dim float32 vector."""
    results = embed_texts([text])
    if not results:
        return None

    return results[0]


def serialize_f32(vector) -> bytes:
    """Serialize an embedding vector into little-endian float32 bytes."""
    import numpy as np

    return np.asarray(vector, dtype=np.float32).tobytes()


def load_sqlite_vec(conn: sqlite3.Connection) -> bool:
    """Load the ``sqlite_vec`` extension into an open SQLite connection.

    Returns True on success, or False if extension loading is unsupported or
    fails.
    """
    try:
        import sqlite_vec
    except Exception as exc:
        logger.debug("sqlite_vec package is not available: %s", exc)
        return False

    if not hasattr(conn, "enable_load_extension"):
        logger.debug("SQLite connection does not support enable_load_extension")
        return False

    try:
        conn.enable_load_extension(True)
        sqlite_vec.load(conn)
        return True
    except Exception as exc:
        logger.debug("Failed to load sqlite-vec extension: %s", exc)
        return False
    finally:
        try:
            conn.enable_load_extension(False)
        except Exception:
            pass


def reset_embedder() -> None:
    """Clear the cached singleton embedder (primarily for tests)."""
    global _EMBEDDER

    with _LOCK:
        _EMBEDDER = None


class _Embedder:
    """Lazy wrapper around an ONNX Runtime session and HuggingFace tokenizer."""

    def __init__(self, model_dir: Path) -> None:
        import onnxruntime as ort
        from tokenizers import Tokenizer

        sess_options = ort.SessionOptions()
        sess_options.log_severity_level = 3

        self._session = ort.InferenceSession(
            str(model_dir / "model.onnx"),
            sess_options=sess_options,
            providers=["CPUExecutionProvider"],
        )
        self._input_names = {inp.name for inp in self._session.get_inputs()}

        tokenizer = Tokenizer.from_file(str(model_dir / "tokenizer.json"))
        tokenizer.enable_truncation(max_length=_MAX_SEQ_LENGTH)
        pad_id = tokenizer.token_to_id("[PAD]")
        tokenizer.enable_padding(pad_id=pad_id if pad_id is not None else 0, pad_token="[PAD]")
        self._tokenizer = tokenizer

    def embed(self, texts: list[str], batch_size: int = _DEFAULT_BATCH_SIZE) -> list[np.ndarray]:
        """Encode ``texts`` in batches with attention-masked mean pooling and L2 norm."""
        import numpy as np

        vectors: list[np.ndarray] = []

        for start in range(0, len(texts), batch_size):
            batch = texts[start : start + batch_size]
            encodings = self._tokenizer.encode_batch(batch)

            input_ids = np.array([enc.ids for enc in encodings], dtype=np.int64)
            attention_mask = np.array([enc.attention_mask for enc in encodings], dtype=np.int64)

            feed = {
                "input_ids": input_ids,
                "attention_mask": attention_mask,
            }
            if "token_type_ids" in self._input_names:
                feed["token_type_ids"] = np.array(
                    [enc.type_ids for enc in encodings], dtype=np.int64
                )

            token_embeddings = self._session.run(None, feed)[0]

            mask_expanded = np.expand_dims(attention_mask, axis=-1).astype(np.float32)
            sum_embeddings = np.sum(token_embeddings * mask_expanded, axis=1)
            sum_mask = np.clip(np.sum(mask_expanded, axis=1), a_min=1e-9, a_max=None)
            pooled = sum_embeddings / sum_mask

            norms = np.clip(np.linalg.norm(pooled, axis=1, keepdims=True), a_min=1e-12, a_max=None)
            normalized = (pooled / norms).astype(np.float32, copy=False)

            vectors.extend(row.copy() for row in normalized)

        return vectors


def _get_embedder() -> Optional[_Embedder]:
    """Return the lazily initialized singleton embedder, or None on failure."""
    global _EMBEDDER

    if _EMBEDDER is not None:
        return _EMBEDDER

    with _LOCK:
        if _EMBEDDER is not None:
            return _EMBEDDER

        try:
            model_dir = _ensure_model_files()
            _EMBEDDER = _Embedder(model_dir)
            return _EMBEDDER
        except Exception as exc:
            logger.debug("Failed to initialize ONNX embedder: %s", exc)
            return None


def _ensure_model_files() -> Path:
    """Resolve or download the ONNX model and tokenizer files.

    Reuses an existing Chroma ONNX cache when both ``model.onnx`` and
    ``tokenizer.json`` are already present. Otherwise downloads missing files
    into ``~/.cecli/caches/onnx/all-MiniLM-L6-v2`` atomically. Must be called
    while holding ``_LOCK``.
    """
    chroma_cache_dir = Path.home() / ".cache" / "chroma" / "onnx_models" / MODEL_NAME / "onnx"
    if _has_model_files(chroma_cache_dir):
        return chroma_cache_dir

    cache_dir = Path.home() / ".cecli" / "caches" / "onnx" / MODEL_NAME
    if _has_model_files(cache_dir):
        return cache_dir

    cache_dir.mkdir(parents=True, exist_ok=True)

    for filename, url in _MODEL_FILES:
        target_path = cache_dir / filename
        if not target_path.is_file():
            _download_file(url, target_path)

    return cache_dir


def _has_model_files(directory: Path) -> bool:
    """Return True if ``directory`` contains all required model artifacts."""
    return all((directory / filename).is_file() for filename, _ in _MODEL_FILES)


def _download_file(url: str, target_path: Path) -> None:
    """Download ``url`` to ``target_path`` atomically via a temp file."""
    import requests

    tmp_path: Optional[Path] = None

    try:
        with requests.get(url, stream=True, timeout=_DOWNLOAD_TIMEOUT) as response:
            response.raise_for_status()

            with tempfile.NamedTemporaryFile(
                dir=target_path.parent,
                prefix=f".{target_path.name}.",
                suffix=".tmp",
                delete=False,
            ) as tmp_file:
                tmp_path = Path(tmp_file.name)

                for chunk in response.iter_content(chunk_size=_DOWNLOAD_CHUNK_SIZE):
                    if chunk:
                        tmp_file.write(chunk)

        os.replace(tmp_path, target_path)
    except Exception:
        if tmp_path is not None and tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass

        raise
