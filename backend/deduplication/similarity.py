"""Text similarity with graceful degradation.

Three backends, best first (spec section 12):

1. **sentence-transformers** - semantic embeddings, catches "RIL bags order"
   vs "Reliance wins contract"
2. **TF-IDF** (scikit-learn) - character n-grams, robust to wording changes
3. **rapidfuzz** - token-set ratio, always available and fast

``similarity_backend: auto`` in config picks the best installed one and says
which in the log. The core system works with only rapidfuzz, so no heavy
optional dependency is ever required - it just gets better if present.
"""

from __future__ import annotations

import abc
from dataclasses import dataclass
from functools import lru_cache
from typing import Any, Sequence

from backend.normalization.text import normalize_for_matching
from backend.utils.logging_setup import get_logger

logger = get_logger(__name__)


@dataclass(frozen=True, slots=True)
class SimilarityScore:
    """One pairwise comparison."""

    score: float
    backend: str

    def __float__(self) -> float:  # pragma: no cover - convenience
        return self.score


class SimilarityBackend(abc.ABC):
    """Computes text similarity in ``[0.0, 1.0]``."""

    name: str = "unnamed"

    @abc.abstractmethod
    def similarity(self, a: str, b: str) -> float: ...

    def best_match(
        self, text: str, candidates: Sequence[str]
    ) -> tuple[int, float] | None:
        """``(index, score)`` of the closest candidate, or ``None`` if empty."""
        if not candidates:
            return None
        scores = self.similarities(text, candidates)
        best_index = max(range(len(scores)), key=scores.__getitem__)
        return best_index, scores[best_index]

    def similarities(self, text: str, candidates: Sequence[str]) -> list[float]:
        """Scores against every candidate. Overridden for vectorised backends."""
        return [self.similarity(text, candidate) for candidate in candidates]

    @classmethod
    def available(cls) -> bool:
        return True


class RapidFuzzBackend(SimilarityBackend):
    """Token-set ratio. Always available; no model download, no training."""

    name = "rapidfuzz"

    def __init__(self) -> None:
        from rapidfuzz import fuzz

        self._fuzz = fuzz

    @classmethod
    def available(cls) -> bool:
        try:
            import rapidfuzz  # noqa: F401
        except ImportError:
            return False
        return True

    def similarity(self, a: str, b: str) -> float:
        if not a or not b:
            return 0.0
        # token_set_ratio ignores word order and duplicated words, which is
        # what differs most between two outlets' wording of one story.
        return float(self._fuzz.token_set_ratio(a, b)) / 100.0


class TfidfBackend(SimilarityBackend):
    """TF-IDF cosine similarity over word and character n-grams.

    Character n-grams matter here: "1,250 crore" vs "1250 crore" and
    "Reliance" vs "Reliance's" stay close.
    """

    name = "tfidf"

    def __init__(self) -> None:
        from sklearn.feature_extraction.text import TfidfVectorizer

        self._make_vectorizer = lambda: TfidfVectorizer(
            analyzer="char_wb",
            ngram_range=(3, 5),
            min_df=1,
            sublinear_tf=True,
        )
        self._fallback = RapidFuzzBackend()

    @classmethod
    def available(cls) -> bool:
        try:
            import sklearn  # noqa: F401
        except ImportError:
            return False
        return True

    def similarity(self, a: str, b: str) -> float:
        if not a or not b:
            return 0.0
        result = self.similarities(a, [b])
        return result[0] if result else 0.0

    def similarities(self, text: str, candidates: Sequence[str]) -> list[float]:
        if not text or not candidates:
            return [0.0] * len(candidates)
        corpus = [text, *candidates]
        try:
            from sklearn.metrics.pairwise import cosine_similarity

            matrix = self._make_vectorizer().fit_transform(corpus)
            scores = cosine_similarity(matrix[0:1], matrix[1:])[0]
            return [float(score) for score in scores]
        except Exception as exc:
            # A degenerate corpus (single character, all stopwords) can make
            # the vectorizer raise. Falling back keeps clustering working.
            logger.debug("tfidf comparison failed (%s); using rapidfuzz", exc)
            return self._fallback.similarities(text, candidates)


class SentenceTransformerBackend(SimilarityBackend):
    """Semantic embeddings. Optional, and never required.

    Catches paraphrases the lexical backends miss, at the cost of a model
    download on first use. Not installed by default, and on the newest Python
    versions wheels may not exist yet - which is why the fallbacks matter.
    """

    name = "sentence_transformers"
    #: Small, fast, good enough for headline matching.
    model_name = "sentence-transformers/all-MiniLM-L6-v2"

    def __init__(self, model_name: str | None = None) -> None:
        from sentence_transformers import SentenceTransformer

        self._model = SentenceTransformer(model_name or self.model_name)
        self._fallback = RapidFuzzBackend()

    @classmethod
    def available(cls) -> bool:
        try:
            import sentence_transformers  # noqa: F401
        except Exception:
            # Import can fail for reasons other than absence (torch mismatch).
            return False
        return True

    def similarity(self, a: str, b: str) -> float:
        result = self.similarities(a, [b])
        return result[0] if result else 0.0

    def similarities(self, text: str, candidates: Sequence[str]) -> list[float]:
        if not text or not candidates:
            return [0.0] * len(candidates)
        try:
            from sentence_transformers import util

            embeddings = self._model.encode(
                [text, *candidates], convert_to_tensor=True, show_progress_bar=False
            )
            scores = util.cos_sim(embeddings[0:1], embeddings[1:])[0]
            return [float(score) for score in scores]
        except Exception as exc:  # pragma: no cover - model runtime issues
            logger.warning("embedding comparison failed (%s); using rapidfuzz", exc)
            return self._fallback.similarities(text, candidates)


class CombinedBackend(SimilarityBackend):
    """Maximum of several backends.

    Two headlines can be lexically close *or* semantically close and still be
    the same story, so taking the strongest signal loses fewer real matches
    than averaging. The clustering rules above this add the independent
    evidence (entity, value, category, time) that prevents false positives.
    """

    name = "combined"

    def __init__(self, backends: Sequence[SimilarityBackend]) -> None:
        self.backends = list(backends)
        self.name = "+".join(backend.name for backend in self.backends)

    def similarity(self, a: str, b: str) -> float:
        return max((backend.similarity(a, b) for backend in self.backends), default=0.0)

    def similarities(self, text: str, candidates: Sequence[str]) -> list[float]:
        if not candidates:
            return []
        totals = [0.0] * len(candidates)
        for backend in self.backends:
            for index, score in enumerate(backend.similarities(text, candidates)):
                if score > totals[index]:
                    totals[index] = score
        return totals


#: Backends in preference order for ``similarity_backend: auto``.
_PREFERENCE = (
    ("sentence_transformers", SentenceTransformerBackend),
    ("tfidf", TfidfBackend),
    ("rapidfuzz", RapidFuzzBackend),
)


def available_backends() -> list[str]:
    """Names of the backends that can actually run here."""
    return [name for name, cls in _PREFERENCE if cls.available()]


def build_backend(preference: str = "auto") -> SimilarityBackend:
    """Construct the requested backend, degrading with a logged reason."""
    if preference != "auto":
        for name, cls in _PREFERENCE:
            if name == preference:
                if not cls.available():
                    logger.warning(
                        "similarity backend %r is not installed; falling back to "
                        "the best available one",
                        preference,
                    )
                    break
                try:
                    built = cls()
                except Exception as exc:
                    logger.warning(
                        "similarity backend %r failed to initialise (%s); falling back",
                        preference,
                        exc,
                    )
                    break
                logger.info("similarity backend: %s", built.name)
                return built
        else:
            logger.warning("unknown similarity backend %r; using auto", preference)

    # auto: combine the strongest available lexical and semantic backends.
    chosen: list[SimilarityBackend] = []
    for name, cls in _PREFERENCE:
        if not cls.available():
            continue
        try:
            chosen.append(cls())
        except Exception as exc:
            logger.debug("similarity backend %s unavailable: %s", name, exc)
        if len(chosen) == 2:
            break

    if not chosen:
        # rapidfuzz is a hard dependency, so this should be unreachable.
        raise RuntimeError(
            "no similarity backend available - install rapidfuzz "
            "(pip install -r requirements.txt)"
        )

    backend = chosen[0] if len(chosen) == 1 else CombinedBackend(chosen)
    logger.info(
        "similarity backend: %s (available: %s)",
        backend.name,
        ", ".join(available_backends()),
    )
    return backend


@lru_cache(maxsize=4)
def get_backend(preference: str = "auto") -> SimilarityBackend:
    """Cached backend, so a model is loaded at most once per preference."""
    return build_backend(preference)


def compare(a: str | None, b: str | None, *, preference: str = "auto") -> float:
    """Similarity of two raw strings, normalising both first."""
    return get_backend(preference).similarity(
        normalize_for_matching(a), normalize_for_matching(b)
    )


__all__ = [
    "SimilarityScore",
    "SimilarityBackend",
    "RapidFuzzBackend",
    "TfidfBackend",
    "SentenceTransformerBackend",
    "CombinedBackend",
    "available_backends",
    "build_backend",
    "get_backend",
    "compare",
]
