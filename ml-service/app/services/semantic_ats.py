"""Resume-only semantic signals for the standalone ATS score.

There is no job description in ``/analyze``.  These helpers therefore compare
resume phrases with a curated canonical skill vocabulary using Sentence-
Transformer embeddings.  Recognized canonical skills are added to the existing
``skills`` list, which also lets the subsequent ``/job-match`` request use them.

All model access is lazy and all failures fall back to the legacy keyword
score.  Set ``DISABLE_SEMANTIC=1`` to force that fallback explicitly.
"""

import os
import re
import logging
from typing import Dict, List, Optional

import numpy as np
from sklearn.metrics.pairwise import cosine_similarity

from app.services.semantic_skill_matcher import (
    SKILL_ALIASES,
    canonical_skill,
    get_model,
    is_model_available,
)

logger = logging.getLogger(__name__)


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


# Canonical skills used as semantic references for resume-only analysis.  The
# alias map in semantic_skill_matcher groups equivalent phrasings under one
# canonical skill (for example REST API development -> rest api).
SKILL_ONTOLOGY: List[str] = [
    # Programming languages
    "java", "python", "c", "c++", "c#", ".net", "rust", "golang", "go",
    "swift", "kotlin", "php", "ruby", "scala", "typescript", "javascript",
    # Frontend
    "react", "angular", "vue", "next.js", "html", "css", "sass", "tailwind",
    # Backend and APIs
    "node.js", "express", "django", "flask", "fastapi", "spring boot",
    "spring", "graphql", "rest api",
    # Databases
    "sql", "mysql", "postgresql", "mongodb", "redis", "elasticsearch",
    "firebase",
    # Cloud and DevOps
    "aws", "azure", "gcp", "docker", "kubernetes", "terraform", "ansible",
    "jenkins", "ci/cd", "linux", "bash",
    # Data and ML
    "pytorch", "tensorflow", "keras", "pandas", "numpy", "scikit-learn",
    "machine learning",
    # Tools and testing
    "git", "github", "gitlab", "jira", "confluence", "figma", "postman",
    "excel", "power bi", "tableau", "selenium", "jest", "pytest", "junit",
]

# Build one reference per alias while retaining its canonical skill.  This lets
# a phrase such as "API integration" provide evidence for canonical "rest api".
_REFERENCE_BY_LABEL: Dict[str, str] = {}
for _canonical in SKILL_ONTOLOGY:
    for _alias in SKILL_ALIASES.get(_canonical, (_canonical,)):
        _REFERENCE_BY_LABEL.setdefault(_alias, _canonical)
_REFERENCE_LABELS = list(_REFERENCE_BY_LABEL)
_REFERENCE_CANONICAL = [_REFERENCE_BY_LABEL[label] for label in _REFERENCE_LABELS]

# Thresholds and weights are environment-overridable for experimentation.
RECOGNITION_THRESHOLD = _env_float("SEMANTIC_RECOGNITION_THRESHOLD", 0.60)
PRESENCE_THRESHOLD = _env_float("SEMANTIC_PRESENCE_THRESHOLD", 0.50)
SEMANTIC_MAX = _env_float("SEMANTIC_MAX", 10.0)
TARGET_RECOGNIZED = _env_float("SEMANTIC_TARGET_RECOGNIZED", 8.0)
MAX_RECOGNIZED_SKILLS = _env_int("SEMANTIC_MAX_SKILLS", 20)
W_REC = 0.6   # Extra canonical skills recognized beyond keyword extraction.
W_PRES = 0.4  # Semantic presence of the resume's technical keywords.

_ONTOLOGY_MODEL = None
_ONTOLOGY_EMBEDDINGS: Optional[np.ndarray] = None

_FALLBACK_NOTE = (
    "Semantic scoring disabled or model unavailable; using keyword-only scoring."
)


def _normalize(skill: str) -> str:
    return str(skill or "").lower().replace(".", "").replace(" ", "").replace("-", "")


_SHORT_SKILL_KEYS = {
    _normalize(label) for label in _REFERENCE_LABELS if len(label) <= 3
}


def _disabled_result(base_skills: List[str], note: str = _FALLBACK_NOTE) -> Dict:
    return {
        "enabled": False,
        "recognized": [],
        "equivalences": [],
        "expanded_skills": list(base_skills or []),
        "count": 0,
        "note": note,
    }


def _split_chunks(text: str) -> List[str]:
    """Split resume text into short phrases suitable for skill embeddings."""
    parts = re.split(r"[\r\n.!?;•]+|\s+,\s+|\s+\|\s+", text or "")
    chunks = []
    for part in parts:
        cleaned = part.strip(" \t-•")
        if len(cleaned) >= 3 or _normalize(cleaned) in _SHORT_SKILL_KEYS:
            chunks.append(cleaned)
    # Avoid sending an entire large resume to the embedding model at once.
    return chunks[:200]


def _get_reference_embeddings(model) -> np.ndarray:
    global _ONTOLOGY_MODEL, _ONTOLOGY_EMBEDDINGS
    if _ONTOLOGY_MODEL is not model or _ONTOLOGY_EMBEDDINGS is None:
        _ONTOLOGY_EMBEDDINGS = np.asarray(
            model.encode(_REFERENCE_LABELS, convert_to_numpy=True)
        )
        _ONTOLOGY_MODEL = model
    return _ONTOLOGY_EMBEDDINGS


def recognize_skills_semantically(
    resume_text: str, base_skills: List[str]
) -> Dict:
    """Recognize canonical skills beyond the fixed keyword vocabulary.

    Returns ``enabled=False`` and the original skills when the model is absent
    or encoding fails.  Otherwise ``expanded_skills`` contains the original
    skills plus recognized canonical skills.
    """
    base = list(base_skills or [])
    if not resume_text or not resume_text.strip():
        return _disabled_result(base)
    if not is_model_available():
        return _disabled_result(base)

    chunks = _split_chunks(resume_text)
    if not chunks:
        return {
            "enabled": True,
            "recognized": [],
            "equivalences": [],
            "expanded_skills": list(base),
            "count": 0,
        }

    model = get_model()
    if model is None:
        return _disabled_result(base)

    try:
        chunk_embeddings = np.atleast_2d(
            np.asarray(model.encode(chunks, convert_to_numpy=True))
        )
        reference_embeddings = np.atleast_2d(_get_reference_embeddings(model))
        similarities = cosine_similarity(chunk_embeddings, reference_embeddings)
        similarities = np.nan_to_num(similarities, nan=0.0)
        if similarities.shape != (len(chunks), len(_REFERENCE_LABELS)):
            raise ValueError("Resume embedding matrix has an unexpected shape")
    except Exception as exc:
        logger.warning("Resume semantic recognition failed: %s", exc)
        return _disabled_result(
            base, "Semantic encoding failed; using keyword-only scoring."
        )

    # Do not duplicate a skill that is already represented by an alias.
    base_keys = {
        _normalize(canonical_skill(skill) or skill) for skill in base
    }
    candidates = []
    for canonical in SKILL_ONTOLOGY:
        if _normalize(canonical) in base_keys:
            continue
        reference_indices = [
            i for i, value in enumerate(_REFERENCE_CANONICAL) if value == canonical
        ]
        if not reference_indices:
            continue

        best_score = -1.0
        best_reference = reference_indices[0]
        best_chunk = 0
        for reference_idx in reference_indices:
            column = similarities[:, reference_idx]
            chunk_idx = int(np.argmax(column))
            score = float(column[chunk_idx])
            if score > best_score:
                best_score = score
                best_reference = reference_idx
                best_chunk = chunk_idx

        if best_score >= RECOGNITION_THRESHOLD:
            candidates.append(
                (
                    canonical,
                    _REFERENCE_LABELS[best_reference],
                    best_score,
                    chunks[best_chunk][:120],
                )
            )

    # Keep the strongest matches if a resume is unusually broad.
    candidates.sort(key=lambda item: item[2], reverse=True)
    candidates = candidates[:max(0, MAX_RECOGNIZED_SKILLS)]
    recognized = [item[0] for item in candidates]
    equivalences = [
        {
            "skill": canonical,
            "matched_skill": matched_skill,
            "score": round(score, 3),
            "evidence": evidence,
        }
        for canonical, matched_skill, score, evidence in candidates
    ]

    expanded = []
    seen = set()
    for skill in list(base) + recognized:
        key = _normalize(skill)
        if key not in seen:
            seen.add(key)
            expanded.append(skill)

    return {
        "enabled": True,
        "recognized": recognized,
        "equivalences": equivalences,
        "expanded_skills": expanded,
        "count": len(recognized),
    }


def semantic_keyword_presence(
    content: str, keywords: List[str]
) -> Optional[float]:
    """Return the fraction of keywords semantically present in resume text.

    ``None`` means semantics could not be evaluated and the caller should use
    its keyword fallback.
    """
    if not is_model_available():
        return None

    model = get_model()
    if model is None:
        return None

    chunks = _split_chunks(content)
    labels = []
    seen = set()
    for keyword in keywords or []:
        label = canonical_skill(keyword) or str(keyword).strip().lower()
        key = _normalize(label)
        if label and key not in seen:
            seen.add(key)
            labels.append(label)

    if not chunks or not labels:
        return 0.0

    try:
        keyword_embeddings = np.atleast_2d(
            np.asarray(model.encode(labels, convert_to_numpy=True))
        )
        chunk_embeddings = np.atleast_2d(
            np.asarray(model.encode(chunks, convert_to_numpy=True))
        )
        similarities = cosine_similarity(keyword_embeddings, chunk_embeddings)
        similarities = np.nan_to_num(similarities, nan=0.0)
        if similarities.shape != (len(labels), len(chunks)):
            raise ValueError("Keyword embedding matrix has an unexpected shape")
        present = similarities.max(axis=1) >= PRESENCE_THRESHOLD
        return float(present.mean())
    except Exception as exc:
        logger.warning("Semantic keyword presence failed: %s", exc)
        return None


def score_semantic(
    analysis: Dict,
    content: str,
    base_skills: Optional[List[str]] = None,
    recognition: Optional[Dict] = None,
) -> tuple[float, Dict]:
    """Return a 0..10 semantic sub-score and its supporting details.

    The score combines newly recognized skills with semantic keyword presence.
    If semantics cannot be evaluated, it returns zero and ``enabled=False`` so
    the caller can retain the exact legacy keyword score.
    """
    if base_skills is None:
        base_skills = list((analysis or {}).get("skills", []))
    base = list(base_skills or [])

    if recognition is None:
        recognition = recognize_skills_semantically(content, base)
    if not recognition.get("enabled"):
        details = dict(recognition or _disabled_result(base))
        details.update(
            {
                "enabled": False,
                "semantic_keyword_presence": None,
                "score": 0.0,
            }
        )
        return 0.0, details

    keywords = list(base) + list(recognition.get("recognized", []))
    presence = semantic_keyword_presence(content, keywords)
    if presence is None:
        return 0.0, _disabled_result(
            base, "Semantic encoding failed; using keyword-only scoring."
        )

    recognized_count = len(recognition.get("recognized", []))
    recognition_component = min(
        recognized_count / max(TARGET_RECOGNIZED, 1.0), 1.0
    )
    raw_score = W_REC * recognition_component + W_PRES * presence
    semantic_score = round(
        min(10.0, max(0.0, SEMANTIC_MAX)) * raw_score, 1
    )

    details = dict(recognition)
    details.update(
        {
            "enabled": True,
            "semantic_keyword_presence": round(presence, 3),
            "score": semantic_score,
        }
    )
    return semantic_score, details
