"""
Semantic Skill Matcher Service
Uses Sentence Transformers to semantically match resume skills with job skills.
Falls back gracefully to keyword-only matching if the model cannot be loaded.
"""

# Disable TensorFlow to avoid Keras 3 compatibility issues
import os
os.environ['TRANSFORMERS_NO_TF'] = '1'

import logging
import re
from typing import List, Tuple, Dict, Optional

import numpy as np
from sklearn.metrics.pairwise import cosine_similarity

logger = logging.getLogger(__name__)

# Cache the model in memory (preloaded on startup or lazily loaded on first use)
_model = None
_model_load_failed = False

MODEL_NAME = "all-MiniLM-L6-v2"

# Similarity thresholds
MATCH_THRESHOLD = 0.90  # Almost exact match
PARTIAL_THRESHOLD = 0.80  # Strict partial match to ensure Java != JavaScript
RELATED_THRESHOLD = 0.58  # Related skill match (e.g., "REST API development" <-> "API integration")

# Hybrid scoring weights
KEYWORD_WEIGHT = 0.4
SEMANTIC_WEIGHT = 0.6


def get_model():
    """
    Get or load the Sentence Transformer model (cached).

    Returns:
        SentenceTransformer model instance, or None if loading fails.
    """
    global _model, _model_load_failed
    if _model is not None:
        return _model
    if _model_load_failed:
        return None

    try:
        from sentence_transformers import SentenceTransformer
        _model = SentenceTransformer(MODEL_NAME)
        return _model
    except Exception as exc:
        _model_load_failed = True
        logger.warning(
            "Failed to load SentenceTransformer model '%s': %s. "
            "Falling back to keyword-only scoring.",
            MODEL_NAME,
            exc,
        )
        return None


def preload_model() -> bool:
    """Attempt to load the embedding model once (e.g., on FastAPI startup)."""
    return get_model() is not None


def _normalize_text(text: str) -> str:
    """Normalize skill text for reliable keyword comparisons."""
    if not text:
        return ""
    cleaned = text.lower()
    cleaned = re.sub(r"[^\w\s.+#-]", " ", cleaned)
    return " ".join(cleaned.split()).strip(".-")


def compute_skill_embeddings(skills: List[str]) -> np.ndarray:
    """
    Compute embeddings for a list of skills.

    Args:
        skills: List of skill strings

    Returns:
        Numpy array of embeddings (empty array if skills empty or model unavailable)
    """
    if not skills:
        return np.array([])

    model = get_model()
    if model is None:
        return np.array([])

    embeddings = model.encode(skills, convert_to_numpy=True)
    return embeddings


def compute_keyword_overlap_score(
    resume_skills: List[str],
    jd_skills: List[str],
    resume_text: str = ""
) -> float:
    """
    Compute keyword-based overlap score (0-100) between resume skills/text and JD skills.
    """
    if not jd_skills:
        return 0.0
    if not resume_skills and not (resume_text and resume_text.strip()):
        return 0.0

    norm_resume_skills = {_normalize_text(s) for s in resume_skills if _normalize_text(s)}
    norm_resume_text = _normalize_text(resume_text)
    resume_tokens = set(norm_resume_text.split())
    for skill in norm_resume_skills:
        resume_tokens.update(skill.split())

    score_sum = 0.0
    for jd_skill in jd_skills:
        norm_jd = _normalize_text(jd_skill)
        if not norm_jd:
            continue

        if norm_jd in norm_resume_skills:
            score_sum += 1.0
        elif norm_resume_text and re.search(r"\b" + re.escape(norm_jd) + r"\b", norm_resume_text):
            score_sum += 1.0
        else:
            jd_tokens = [t for t in norm_jd.split() if len(t) > 1]
            if jd_tokens:
                overlap = sum(1 for t in jd_tokens if t in resume_tokens) / len(jd_tokens)
                if overlap >= 0.5:
                    score_sum += 0.5 * overlap

    return round(min(100.0, (score_sum / len(jd_skills)) * 100.0), 1)


def compute_hybrid_score(
    keyword_score: float,
    semantic_score: Optional[float],
    keyword_weight: float = KEYWORD_WEIGHT,
    semantic_weight: float = SEMANTIC_WEIGHT,
) -> float:
    """
    Combine keyword and semantic scores (0-100) into a weighted hybrid score.
    Falls back to keyword-only score when semantic_score is None.
    """
    kw = max(0.0, min(100.0, float(keyword_score)))
    if semantic_score is None:
        return round(kw, 1)

    sem = max(0.0, min(100.0, float(semantic_score)))
    hybrid = (kw * keyword_weight) + (sem * semantic_weight)
    return round(max(0.0, min(100.0, hybrid)), 1)


def match_single_skill(
    resume_skill: str,
    resume_embedding: np.ndarray,
    jd_skills: List[str],
    jd_embeddings: np.ndarray
) -> Tuple[Optional[str], float, str]:
    """
    Match a single resume skill against all job description skills.

    Args:
        resume_skill: Resume skill text
        resume_embedding: Embedding for resume skill
        jd_skills: List of job description skills
        jd_embeddings: Embeddings for JD skills

    Returns:
        Tuple of (best_match_skill, similarity_score, match_type)
    """
    if len(jd_skills) == 0:
        return (None, 0.0, "missing")

    # Compute cosine similarities
    resume_embedding = resume_embedding.reshape(1, -1)
    similarities = cosine_similarity(resume_embedding, jd_embeddings)[0]

    # Find best match
    best_idx = np.argmax(similarities)
    best_score = similarities[best_idx]
    best_jd_skill = jd_skills[best_idx]

    # Classify match type
    if best_score >= MATCH_THRESHOLD:
        match_type = "matched"
    elif best_score >= PARTIAL_THRESHOLD:
        match_type = "partial"
    else:
        match_type = "no_match"

    return (best_jd_skill, float(best_score), match_type)


def _keyword_only_skill_matching(
    resume_skills: List[str],
    jd_skills: List[str],
    resume_text: str = ""
) -> Dict:
    """Fallback skill matching using normalized keyword/token overlap only."""
    norm_resume_map = {
        _normalize_text(s): s for s in resume_skills if _normalize_text(s)
    }
    norm_resume_text = _normalize_text(resume_text)
    resume_tokens = set(norm_resume_text.split())
    for norm_s in norm_resume_map:
        resume_tokens.update(norm_s.split())

    matched_skills = []
    partial_matches = []
    missing_skills = []
    matched_resume_norms = set()

    for jd_skill in jd_skills:
        norm_jd = _normalize_text(jd_skill)
        if not norm_jd:
            continue

        if norm_jd in norm_resume_map:
            matched_skills.append(norm_resume_map[norm_jd])
            matched_resume_norms.add(norm_jd)
        elif norm_resume_text and re.search(r"\b" + re.escape(norm_jd) + r"\b", norm_resume_text):
            matched_skills.append(jd_skill)
        else:
            jd_tokens = [t for t in norm_jd.split() if len(t) > 1]
            overlap = (
                sum(1 for t in jd_tokens if t in resume_tokens) / len(jd_tokens)
                if jd_tokens else 0.0
            )
            if overlap >= 0.5:
                partial_matches.append(jd_skill)
            else:
                missing_skills.append(jd_skill)

    unmatched_resume_skills = [
        orig for norm_s, orig in norm_resume_map.items()
        if norm_s not in matched_resume_norms
    ]

    return {
        "matched_skills": matched_skills,
        "partial_matches": partial_matches,
        "missing_skills": missing_skills,
        "unmatched_resume_skills": unmatched_resume_skills,
        "related_skills": [],
        "semantic_score": None,
        "scoring_mode": "keyword_fallback",
    }


def semantic_skill_matching(
    resume_skills: List[str],
    jd_skills: List[str],
    resume_text: str = ""
) -> Dict:
    """
    Perform semantic matching between resume skills/text and job description skills.
    Falls back to keyword-only matching if the embedding model is unavailable.

    Args:
        resume_skills: Skills from resume
        jd_skills: Skills from job description
        resume_text: Optional raw resume text for broader semantic comparison

    Returns:
        Dictionary with matched, partial, missing, related skills, and semantic_score
    """
    has_resume_text = bool(resume_text and resume_text.strip())

    # Handle edge cases
    if not jd_skills:
        return {
            "matched_skills": [],
            "partial_matches": [],
            "missing_skills": [],
            "unmatched_resume_skills": list(resume_skills) if resume_skills else [],
            "related_skills": [],
            "semantic_score": 0.0,
            "scoring_mode": "hybrid" if get_model() is not None else "keyword_fallback",
        }

    if not resume_skills and not has_resume_text:
        return {
            "matched_skills": [],
            "partial_matches": [],
            "missing_skills": list(jd_skills),
            "unmatched_resume_skills": [],
            "related_skills": [],
            "semantic_score": 0.0,
            "scoring_mode": "hybrid" if get_model() is not None else "keyword_fallback",
        }

    model = get_model()
    if model is None:
        return _keyword_only_skill_matching(resume_skills, jd_skills, resume_text)

    try:
        jd_embeddings = model.encode(jd_skills, convert_to_numpy=True)
        resume_embeddings = (
            model.encode(resume_skills, convert_to_numpy=True)
            if resume_skills else np.array([])
        )
        text_embedding = (
            model.encode([resume_text.strip()], convert_to_numpy=True)
            if has_resume_text else None
        )
    except Exception as exc:
        logger.warning(
            "Embedding computation failed (%s). Falling back to keyword-only scoring.",
            exc,
        )
        return _keyword_only_skill_matching(resume_skills, jd_skills, resume_text)

    # Track which JD skills have been matched
    jd_matched = set()
    jd_partial = set()

    matched_skills = []
    partial_matches = []
    unmatched_resume_skills = []

    exact_pairs = set()
    related_skills = []
    seen_related = set()

    if resume_skills:
        similarity_matrix = cosine_similarity(resume_embeddings, jd_embeddings)

        # Match each resume skill (preserves existing classification logic)
        for i, resume_skill in enumerate(resume_skills):
            similarities = similarity_matrix[i]
            best_idx = int(np.argmax(similarities))
            best_score = float(similarities[best_idx])
            best_jd_skill = jd_skills[best_idx]

            if best_score >= MATCH_THRESHOLD:
                matched_skills.append(resume_skill)
                jd_matched.add(best_jd_skill)
                exact_pairs.add((_normalize_text(resume_skill), _normalize_text(best_jd_skill)))
            elif best_score >= PARTIAL_THRESHOLD:
                partial_matches.append(resume_skill)
                jd_partial.add(best_jd_skill)
            else:
                unmatched_resume_skills.append(resume_skill)

        # Collect related skill matches (excluding exact/near-exact duplicates)
        for i, resume_skill in enumerate(resume_skills):
            norm_r = _normalize_text(resume_skill)
            for j, jd_skill in enumerate(jd_skills):
                norm_j = _normalize_text(jd_skill)
                if norm_r == norm_j or (norm_r, norm_j) in exact_pairs:
                    continue
                if jd_skill in jd_matched:
                    continue

                sim = float(similarity_matrix[i][j])
                if RELATED_THRESHOLD <= sim < MATCH_THRESHOLD:
                    pair_key = (norm_r, norm_j)
                    if pair_key not in seen_related:
                        seen_related.add(pair_key)
                        related_skills.append({
                            "resume_skill": resume_skill,
                            "jd_skill": jd_skill,
                            "similarity": round(sim, 3),
                        })

        related_skills.sort(key=lambda item: item["similarity"], reverse=True)

        # Best semantic similarity per JD skill from resume skills
        best_jd_sims = np.max(similarity_matrix, axis=0)
    else:
        best_jd_sims = np.zeros(len(jd_skills), dtype=float)

    # Incorporate full resume text similarity when provided
    if text_embedding is not None:
        text_sims = cosine_similarity(text_embedding, jd_embeddings)[0]
        best_jd_sims = np.maximum(best_jd_sims, text_sims)

    # Compute overall semantic score (0-100)
    clipped_sims = np.clip(best_jd_sims, 0.0, 1.0)
    semantic_score = round(float(np.mean(clipped_sims)) * 100.0, 1)

    # Identify missing skills (JD skills with no good resume match)
    missing_skills = [
        skill for skill in jd_skills
        if skill not in jd_matched and skill not in jd_partial
    ]

    return {
        "matched_skills": matched_skills,
        "partial_matches": partial_matches,
        "missing_skills": missing_skills,
        "unmatched_resume_skills": unmatched_resume_skills,
        "related_skills": related_skills,
        "semantic_score": semantic_score,
        "scoring_mode": "hybrid",
    }


def compute_skill_match_percentage(
    matched_count: int,
    partial_count: int,
    total_jd_skills: int,
    partial_weight: float = 0.5
) -> float:
    """
    Compute skill match percentage with partial matches weighted.

    Args:
        matched_count: Number of matched skills
        partial_count: Number of partially matched skills
        total_jd_skills: Total skills in job description
        partial_weight: Weight for partial matches (default 0.5)

    Returns:
        Match percentage (0-100)
    """
    if total_jd_skills == 0:
        return 100.0

    weighted_matches = matched_count + (partial_count * partial_weight)
    percentage = (weighted_matches / total_jd_skills) * 100

    return min(round(percentage, 1), 100.0)
