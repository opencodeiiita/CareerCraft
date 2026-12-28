"""Keyword + Sentence-Transformer skill matching with a safe fallback.

The model is imported and loaded lazily.  If ``sentence-transformers`` is not
installed, the model cannot be downloaded, or encoding fails, the public
matching functions return their normal keyword-only result instead of raising.

Set ``DISABLE_SEMANTIC=1`` to force keyword-only matching.  The model and
thresholds can be configured with ``SEMANTIC_MODEL``,
``SEMANTIC_THRESHOLD_MATCH`` and ``SEMANTIC_THRESHOLD_PARTIAL``.
"""

import os

# Preserve the original service's TensorFlow workaround.  The import itself is
# still lazy so this module is safe to import without sentence-transformers.
os.environ.setdefault("TRANSFORMERS_NO_TF", "1")

import logging
import re
from typing import Dict, List, Optional, Tuple

import numpy as np
from sklearn.metrics.pairwise import cosine_similarity

logger = logging.getLogger(__name__)

_model = None
_model_load_failed = False


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


def _semantic_disabled() -> bool:
    value = os.environ.get("DISABLE_SEMANTIC", "").strip().lower()
    return value in {"1", "true", "yes", "on"}


MATCH_THRESHOLD = _env_float("SEMANTIC_THRESHOLD_MATCH", 0.90)
PARTIAL_THRESHOLD = _env_float("SEMANTIC_THRESHOLD_PARTIAL", 0.80)


def get_model():
    """Return the cached SentenceTransformer, or ``None`` if unavailable."""
    global _model, _model_load_failed

    if _semantic_disabled():
        return None
    if _model is not None:
        return _model
    if _model_load_failed:
        return None

    try:
        from sentence_transformers import SentenceTransformer

        model_name = os.environ.get("SEMANTIC_MODEL", "all-MiniLM-L6-v2")
        logger.info("Loading semantic model '%s'...", model_name)
        _model = SentenceTransformer(model_name)
        return _model
    except Exception as exc:  # Model availability is environment-dependent.
        _model_load_failed = True
        logger.warning(
            "Semantic model unavailable; using keyword matching: %s", exc
        )
        return None


def reset_model_cache() -> None:
    """Reset the lazy model cache (primarily useful for tests/reconfiguration)."""
    global _model, _model_load_failed
    _model = None
    _model_load_failed = False


def is_model_available() -> bool:
    """Whether semantic matching can currently use an embedding model."""
    return get_model() is not None


def _normalize_skill(skill: str) -> str:
    return (
        str(skill or "")
        .lower()
        .replace(".", "")
        .replace(" ", "")
        .replace("-", "")
    )


# A small, high-precision canonical vocabulary groups common phrasings for
# resume-only reference embeddings.  Job matching still requires an embedding
# similarity threshold; aliases never create a match by themselves.
SKILL_ALIASES = {
    "rest api": (
        "rest api",
        "restful api",
        "rest api development",
        "restful api development",
        "api integration",
        "api development",
        "api design",
    ),
    "node.js": ("node.js", "nodejs"),
    "next.js": ("next.js", "nextjs"),
    "c++": ("c++", "cpp"),
    "c#": ("c#", "csharp"),
    ".net": (".net", "dotnet"),
    "kubernetes": ("kubernetes", "k8s"),
    "ci/cd": ("ci/cd", "cicd"),
    "machine learning": ("machine learning", "ml"),
    "scikit-learn": ("scikit-learn", "sklearn"),
    "power bi": ("power bi", "powerbi"),
}

_ALIAS_TO_CANONICAL = {
    _normalize_skill(alias): canonical
    for canonical, aliases in SKILL_ALIASES.items()
    for alias in aliases
}


def canonical_skill(skill: str) -> Optional[str]:
    """Return a known canonical skill, or ``None`` for an unknown phrase."""
    return _ALIAS_TO_CANONICAL.get(_normalize_skill(skill))


def _rank(kind: str) -> int:
    return {"no_match": 0, "partial": 1, "matched": 2}.get(kind, 0)


def _append_unique(items: List[str], value: str) -> None:
    key = _normalize_skill(value)
    if key not in {_normalize_skill(item) for item in items}:
        items.append(value)


def _keyword_match_type(resume_skill: str, jd_skill: str) -> str:
    """Conservative keyword matching used when no semantic model is present."""
    resume = _normalize_skill(resume_skill)
    jd = _normalize_skill(jd_skill)
    if not resume or not jd:
        return "no_match"
    if resume == jd:
        return "matched"

    # Allow phrases such as "rest api" and "rest api development" to be
    # partial keyword matches, but do not let "java" match "javascript".
    # Use the original spacing for boundaries; normalized strings would make
    # a phrase look like one long token and miss these cases.
    resume_phrase = " ".join(str(resume_skill or "").lower().split())
    jd_phrase = " ".join(str(jd_skill or "").lower().split())
    if len(resume) >= 3 and len(jd) >= 3:
        resume_pattern = r"(?<![a-z0-9])" + re.escape(resume_phrase) + r"(?![a-z0-9])"
        jd_pattern = r"(?<![a-z0-9])" + re.escape(jd_phrase) + r"(?![a-z0-9])"
        if re.search(resume_pattern, jd_phrase) or re.search(jd_pattern, resume_phrase):
            return "partial"
    return "no_match"


def _classify_pairs(
    resume_skills: List[str],
    jd_skills: List[str],
    sim_matrix: Optional[np.ndarray],
) -> Tuple[List[str], List[str], List[str], List[str], List[str], List[str]]:
    """Classify resume skills and track coverage of every JD skill.

    Keyword and semantic signals are ORed: a semantic match can promote a
    keyword miss, while an exact keyword match is never downgraded by a low
    embedding score.  ``sim_matrix is None`` means keyword-only mode.
    """
    jd_status = ["missing"] * len(jd_skills)
    matched: List[str] = []
    partial: List[str] = []
    unmatched: List[str] = []

    for i, resume_skill in enumerate(resume_skills):
        best_kind = "no_match"
        best_similarity = -1.0

        for j, jd_skill in enumerate(jd_skills):
            kind = _keyword_match_type(resume_skill, jd_skill)
            similarity = 0.0

            if sim_matrix is not None:
                similarity = float(sim_matrix[i][j])
                if similarity >= MATCH_THRESHOLD:
                    kind = "matched"
                elif similarity >= PARTIAL_THRESHOLD and kind != "matched":
                    kind = "partial"

            if kind != "no_match" and _rank(kind) > _rank(jd_status[j]):
                jd_status[j] = kind

            # Choose the strongest result for this resume skill.  Similarity
            # breaks ties between equally strong keyword/semantic matches.
            if _rank(kind) > _rank(best_kind) or (
                _rank(kind) == _rank(best_kind)
                and kind != "no_match"
                and similarity > best_similarity
            ):
                best_kind = kind
                best_similarity = similarity

        if best_kind == "matched":
            _append_unique(matched, resume_skill)
        elif best_kind == "partial":
            _append_unique(partial, resume_skill)
        else:
            _append_unique(unmatched, resume_skill)

    missing = [
        skill for skill, status in zip(jd_skills, jd_status) if status == "missing"
    ]
    matched_jd = [
        skill for skill, status in zip(jd_skills, jd_status) if status == "matched"
    ]
    partial_jd = [
        skill for skill, status in zip(jd_skills, jd_status) if status == "partial"
    ]
    return matched, partial, unmatched, missing, matched_jd, partial_jd


def _build_result(
    matched: List[str],
    partial: List[str],
    unmatched: List[str],
    missing: List[str],
    semantic_available: bool,
    matched_jd_skills: Optional[List[str]] = None,
    partial_jd_skills: Optional[List[str]] = None,
) -> Dict:
    return {
        "matched_skills": matched,
        "partial_matches": partial,
        "missing_skills": missing,
        "unmatched_resume_skills": unmatched,
        "matched_jd_skills": matched_jd_skills or [],
        "partial_jd_skills": partial_jd_skills or [],
        "semantic_available": semantic_available,
        "method": "combined" if semantic_available else "keyword-only",
    }


def keyword_skill_matching(
    resume_skills: List[str], jd_skills: List[str]
) -> Dict:
    """Match skills using keywords only; this function never loads a model."""
    matched, partial, unmatched, missing, matched_jd, partial_jd = _classify_pairs(
        resume_skills, jd_skills, sim_matrix=None
    )
    return _build_result(
        matched, partial, unmatched, missing, False, matched_jd, partial_jd
    )


def compute_skill_embeddings(skills: List[str]) -> Optional[np.ndarray]:
    """Compute skill embeddings, returning ``None`` on model/encoding failure."""
    if not skills:
        return np.array([])
    model = get_model()
    if model is None:
        return None
    try:
        return np.asarray(model.encode(skills, convert_to_numpy=True))
    except Exception as exc:
        logger.warning("Semantic encoding failed; using keyword matching: %s", exc)
        return None


def match_single_skill(
    resume_skill: str,
    resume_embedding: np.ndarray,
    jd_skills: List[str],
    jd_embeddings: np.ndarray,
) -> Tuple[Optional[str], float, str]:
    """Semantic-only single-skill helper retained for API compatibility."""
    if not jd_skills:
        return None, 0.0, "missing"

    resume_embedding = np.asarray(resume_embedding).reshape(1, -1)
    jd_embeddings = np.atleast_2d(np.asarray(jd_embeddings))
    similarities = cosine_similarity(resume_embedding, jd_embeddings)[0]
    best_idx = int(np.argmax(similarities))
    best_score = float(similarities[best_idx])
    if best_score >= MATCH_THRESHOLD:
        match_type = "matched"
    elif best_score >= PARTIAL_THRESHOLD:
        match_type = "partial"
    else:
        match_type = "no_match"
    return jd_skills[best_idx], best_score, match_type


def semantic_skill_matching(
    resume_skills: List[str], jd_skills: List[str]
) -> Dict:
    """Combine keyword and embedding signals, with automatic fallback.

    The four original result lists are retained.  ``semantic_available`` and
    ``method`` are additive metadata so callers can explain the result without
    changing the existing matching fields.
    """
    if not resume_skills or not jd_skills:
        return keyword_skill_matching(resume_skills, jd_skills)

    model = get_model()
    if model is None:
        return keyword_skill_matching(resume_skills, jd_skills)

    try:
        resume_embeddings = np.atleast_2d(
            np.asarray(model.encode(resume_skills, convert_to_numpy=True))
        )
        jd_embeddings = np.atleast_2d(
            np.asarray(model.encode(jd_skills, convert_to_numpy=True))
        )
        sim_matrix = cosine_similarity(resume_embeddings, jd_embeddings)
        sim_matrix = np.nan_to_num(sim_matrix, nan=0.0)
        if sim_matrix.shape != (len(resume_skills), len(jd_skills)):
            raise ValueError("Embedding matrix shape does not match skills")
    except Exception as exc:
        logger.warning("Semantic matching failed; using keywords: %s", exc)
        return keyword_skill_matching(resume_skills, jd_skills)

    matched, partial, unmatched, missing, matched_jd, partial_jd = _classify_pairs(
        resume_skills, jd_skills, sim_matrix
    )
    return _build_result(
        matched, partial, unmatched, missing, True, matched_jd, partial_jd
    )


# Descriptive alias for callers that want to make the hybrid behavior explicit.
match_skills_combined = semantic_skill_matching


def compute_skill_match_percentage(
    matched_count: int,
    partial_count: int,
    total_jd_skills: int,
    partial_weight: float = 0.5,
) -> float:
    """Compute skill match percentage with partial matches weighted."""
    if total_jd_skills == 0:
        return 100.0
    weighted_matches = matched_count + (partial_count * partial_weight)
    percentage = (weighted_matches / total_jd_skills) * 100
    return min(round(percentage, 1), 100.0)
