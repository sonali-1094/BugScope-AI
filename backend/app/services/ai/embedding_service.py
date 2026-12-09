"""Centralized semantic embedding and FAISS similarity search service.

Reused across both Similar Bug Detection (Screen 3) and Historical Intelligence
(Screen 4) so embeddings are generated through a single pipeline.
"""

from __future__ import annotations

from functools import lru_cache
from typing import Any, Callable, Sequence

import numpy as np

from app.core.logger import get_logger

logger = get_logger(__name__)

DEFAULT_MODEL_NAME = "all-MiniLM-L6-v2"
DEFAULT_EMBEDDING_DIM = 384
MAX_TEXT_CHARS = 2000

EncoderFn = Callable[[list[str]], np.ndarray]


def format_issue_text(issue: dict[str, Any]) -> str:
    """Build a consistent text representation for a bug or issue record."""
    title = str(issue.get("title") or "").strip()
    body = str(issue.get("body") or issue.get("description") or "").strip()
    labels = [
        str(label).strip()
        for label in (issue.get("labels") or [])
        if isinstance(label, str) and label.strip()
    ]
    parts = [part for part in (title, body) if part]
    if labels:
        parts.append(f"Labels: {', '.join(labels)}")
    combined = "\n".join(parts).strip()
    if len(combined) > MAX_TEXT_CHARS:
        return combined[:MAX_TEXT_CHARS]
    return combined


def issue_identifier(issue: dict[str, Any], fallback_index: int = 0) -> int | str:
    """Return a stable display identifier for an issue dict."""
    number = issue.get("issue_number")
    if isinstance(number, int) and not isinstance(number, bool):
        return number
    number = issue.get("number")
    if isinstance(number, int) and not isinstance(number, bool):
        return number
    return issue.get("entity_id") or f"item-{fallback_index}"


def normalize_vectors(vectors: np.ndarray) -> np.ndarray:
    """L2-normalize a 2D embedding array so inner product equals cosine similarity."""
    arr = np.asarray(vectors, dtype=np.float32)
    if arr.ndim == 1:
        arr = arr.reshape(1, -1)
    if arr.size == 0:
        return arr.reshape(0, DEFAULT_EMBEDDING_DIM)
    norms = np.linalg.norm(arr, axis=1, keepdims=True)
    norms = np.where(norms == 0.0, 1.0, norms)
    return (arr / norms).astype(np.float32)


@lru_cache(maxsize=2)
def get_sentence_transformer(model_name: str = DEFAULT_MODEL_NAME):
    """Lazily load and cache the SentenceTransformer model."""
    from sentence_transformers import SentenceTransformer

    logger.info("Loading SentenceTransformer model '%s'", model_name)
    return SentenceTransformer(model_name)


class FaissVectorIndex:
    """FAISS inner-product index over L2-normalized bug embeddings with NumPy fallback."""

    def __init__(self, embeddings: np.ndarray):
        normalized = normalize_vectors(embeddings)
        self.embeddings = normalized
        self.dimension = normalized.shape[1] if normalized.ndim == 2 and normalized.shape[0] > 0 else DEFAULT_EMBEDDING_DIM
        self.index = None
        self.backend_name = "numpy_cosine_fallback"

        try:
            import faiss

            self.index = faiss.IndexFlatIP(self.dimension)
            if normalized.shape[0] > 0:
                self.index.add(np.ascontiguousarray(normalized, dtype=np.float32))
            self.backend_name = "FAISS IndexFlatIP"
        except (ImportError, OSError) as exc:
            logger.warning("FAISS unavailable (%s); using NumPy inner-product fallback", exc)

    def search(
        self,
        query_vector: np.ndarray,
        top_k: int = 5,
        min_similarity: float = 0.0,
        exclude_index: int | None = None,
    ) -> list[tuple[int, float]]:
        """Return (row_index, cosine_similarity) pairs sorted descending."""
        total = self.embeddings.shape[0]
        if total == 0 or top_k <= 0:
            return []
        query = normalize_vectors(query_vector)
        k = min(total, top_k + (1 if exclude_index is not None else 0))

        if self.index is not None:
            scores, indices = self.index.search(np.ascontiguousarray(query, dtype=np.float32), k)
            raw_pairs = zip(indices[0], scores[0])
        else:
            sim_scores = (self.embeddings @ query[0]).astype(np.float32)
            top_indices = np.argsort(sim_scores)[::-1][:k]
            raw_pairs = ((int(i), float(sim_scores[i])) for i in top_indices)

        matches: list[tuple[int, float]] = []
        for idx, score in raw_pairs:
            if idx < 0 or idx == exclude_index:
                continue
            sim = float(np.clip(score, -1.0, 1.0))
            if sim >= min_similarity:
                matches.append((int(idx), sim))
            if len(matches) >= top_k:
                break
        return matches


class EmbeddingService:
    """Centralized embedding and semantic search service."""

    def __init__(
        self,
        model_name: str = DEFAULT_MODEL_NAME,
        encoder: EncoderFn | None = None,
    ):
        self.model_name = model_name
        self._encoder = encoder

    def encode_texts(self, texts: Sequence[str]) -> np.ndarray:
        """Encode text strings into L2-normalized float32 embeddings."""
        cleaned = [text.strip() if isinstance(text, str) and text.strip() else "empty bug report" for text in texts]
        if not cleaned:
            return np.zeros((0, DEFAULT_EMBEDDING_DIM), dtype=np.float32)
        if self._encoder is not None:
            raw = self._encoder(cleaned)
            return normalize_vectors(raw)
        model = get_sentence_transformer(self.model_name)
        raw = model.encode(cleaned, normalize_embeddings=True, show_progress_bar=False)
        return normalize_vectors(raw)

    def encode_issues(self, issues: Sequence[dict[str, Any]]) -> np.ndarray:
        """Encode issue/bug dicts using any precomputed valid embeddings when available."""
        if not issues:
            return np.zeros((0, DEFAULT_EMBEDDING_DIM), dtype=np.float32)

        precomputed: list[np.ndarray | None] = []
        missing_indices: list[int] = []
        missing_texts: list[str] = []

        for idx, issue in enumerate(issues):
            existing = issue.get("embedding")
            if isinstance(existing, (list, np.ndarray)) and len(existing) > 0:
                precomputed.append(np.asarray(existing, dtype=np.float32))
            else:
                precomputed.append(None)
                missing_indices.append(idx)
                missing_texts.append(format_issue_text(issue))

        if missing_texts:
            computed = self.encode_texts(missing_texts)
            for pos, vector in zip(missing_indices, computed):
                precomputed[pos] = vector

        dim = next((vec.shape[0] for vec in precomputed if vec is not None), DEFAULT_EMBEDDING_DIM)
        stacked = np.vstack([vec if vec is not None else np.zeros(dim, dtype=np.float32) for vec in precomputed])
        return normalize_vectors(stacked)

    def similarity_matrix(self, embeddings: np.ndarray) -> np.ndarray:
        """Compute pairwise cosine similarity matrix for normalized embeddings."""
        from sklearn.metrics.pairwise import cosine_similarity

        if embeddings.shape[0] == 0:
            return np.zeros((0, 0), dtype=np.float32)
        matrix = cosine_similarity(embeddings)
        return np.clip(matrix, -1.0, 1.0).astype(np.float32)

    def find_similar_for_query(
        self,
        query_text: str,
        issues: Sequence[dict[str, Any]],
        top_k: int = 5,
        min_similarity: float = 0.35,
        embeddings: np.ndarray | None = None,
    ) -> list[dict[str, Any]]:
        """Find historically similar bugs/issues for an arbitrary text query via FAISS."""
        if not issues or not query_text.strip():
            return []
        issue_vectors = embeddings if embeddings is not None else self.encode_issues(issues)
        index = FaissVectorIndex(issue_vectors)
        query_vec = self.encode_texts([query_text])
        hits = index.search(query_vec, top_k=top_k, min_similarity=min_similarity)
        results = []
        for idx, score in hits:
            issue = issues[idx]
            results.append(
                {
                    "issue_number": issue_identifier(issue, idx),
                    "title": issue.get("title") or "Untitled issue",
                    "state": issue.get("state"),
                    "labels": issue.get("labels") or [],
                    "created_at": issue.get("created_at") or issue.get("source_created_at"),
                    "url": issue.get("html_url") or issue.get("url") or issue.get("source_url"),
                    "similarity_score": round(score, 4),
                }
            )
        return results

    def find_similar_pairs(
        self,
        issues: Sequence[dict[str, Any]],
        top_k: int = 5,
        min_similarity: float = 0.45,
        embeddings: np.ndarray | None = None,
    ) -> dict[int | str, list[dict[str, Any]]]:
        """Use FAISS to retrieve the top similar bugs for each issue in the repository."""
        if len(issues) < 2:
            return {}
        issue_vectors = embeddings if embeddings is not None else self.encode_issues(issues)
        index = FaissVectorIndex(issue_vectors)
        similar_by_issue: dict[int | str, list[dict[str, Any]]] = {}

        for idx, issue in enumerate(issues):
            key = issue_identifier(issue, idx)
            hits = index.search(
                issue_vectors[idx],
                top_k=top_k,
                min_similarity=min_similarity,
                exclude_index=idx,
            )
            similar_by_issue[key] = [
                {
                    "issue_number": issue_identifier(issues[hit_idx], hit_idx),
                    "title": issues[hit_idx].get("title") or "Untitled issue",
                    "state": issues[hit_idx].get("state"),
                    "created_at": issues[hit_idx].get("created_at") or issues[hit_idx].get("source_created_at"),
                    "url": issues[hit_idx].get("html_url") or issues[hit_idx].get("url") or issues[hit_idx].get("source_url"),
                    "similarity_score": round(score, 4),
                }
                for hit_idx, score in hits
            ]
        return similar_by_issue


_default_service: EmbeddingService | None = None


def get_embedding_service() -> EmbeddingService:
    """Return the shared singleton EmbeddingService instance."""
    global _default_service
    if _default_service is None:
        _default_service = EmbeddingService()
    return _default_service


def vector_index_backend() -> str:
    """Report whether FAISS native index or NumPy cosine fallback is active."""
    try:
        import faiss  # noqa: F401
        return "FAISS IndexFlatIP"
    except (ImportError, OSError):
        return "NumPy cosine similarity (FAISS fallback)"
