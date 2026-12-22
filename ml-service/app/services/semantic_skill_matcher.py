"""Combine exact skill matches with sentence-transformer similarity."""

import os
from typing import TYPE_CHECKING, Dict, List, Tuple

if TYPE_CHECKING:
    import numpy as np
    from sentence_transformers import SentenceTransformer

_model = None
MATCH_THRESHOLD = 0.90
PARTIAL_THRESHOLD = 0.80
PHRASE_PARTIAL_THRESHOLD = 0.60


def get_model() -> "SentenceTransformer":
    """Load and cache the existing sentence transformer only when needed."""
    global _model
    if _model is None:
        os.environ.setdefault("TRANSFORMERS_NO_TF", "1")
        from sentence_transformers import SentenceTransformer

        _model = SentenceTransformer("all-MiniLM-L6-v2")
    return _model


def compute_skill_embeddings(skills: List[str]) -> "np.ndarray":
    """Embed all supplied skill phrases in one batch."""
    if not skills:
        import numpy as np

        return np.array([])
    return get_model().encode(skills, convert_to_numpy=True)


def similarity_matrix(resume_skills: List[str], jd_skills: List[str]):
    """Return a cosine similarity for each resume-skill/job-skill pair."""
    from sklearn.metrics.pairwise import cosine_similarity

    return cosine_similarity(
        compute_skill_embeddings(resume_skills),
        compute_skill_embeddings(jd_skills),
    )


def match_single_skill(
    resume_skill: str,
    resume_embedding: "np.ndarray",
    jd_skills: List[str],
    jd_embeddings: "np.ndarray",
) -> Tuple[str | None, float, str]:
    """Return the best semantic match for one resume skill."""
    if not jd_skills:
        return None, 0.0, "missing"

    from sklearn.metrics.pairwise import cosine_similarity

    similarities = cosine_similarity(resume_embedding.reshape(1, -1), jd_embeddings)[0]
    index = int(similarities.argmax())
    score = float(similarities[index])
    label = semantic_match_type(resume_skill, jd_skills[index], score)
    return jd_skills[index], score, label


def semantic_match_type(resume_skill: str, job_skill: str, score: float) -> str:
    # Descriptive phrases are less lexically constrained than single technology
    # names. Give related phrases partial credit only; a high score is required
    # before treating two non-identical skills as equivalent.
    if score >= MATCH_THRESHOLD:
        return "matched"
    descriptive = len(resume_skill.split()) > 1 and len(job_skill.split()) > 1
    threshold = PHRASE_PARTIAL_THRESHOLD if descriptive else PARTIAL_THRESHOLD
    return "partial" if score >= threshold else "no_match"


def normalize_skill(skill: str) -> str:
    """Normalize case and whitespace while preserving C++, C#, and dots."""
    return " ".join(skill.casefold().split())


def unique_skills(skills: List[str]) -> Dict[str, str]:
    return {
        normalized: skill.strip()
        for skill in skills
        if (normalized := normalize_skill(skill))
    }


def semantic_skill_matching(resume_skills: List[str], jd_skills: List[str]) -> Dict:
    """Score each distinct job requirement once, prioritizing exact matches."""
    resume = unique_skills(resume_skills)
    required = unique_skills(jd_skills)
    exact = required.keys() & resume.keys()
    matched_resume = set(exact)
    partial_resume = set()
    missing = []
    matched_count = len(exact)
    partial_count = 0
    remaining = [skill for skill in required if skill not in exact]
    resume_keys = list(resume)

    if resume_keys and remaining:
        similarities = similarity_matrix(list(resume.values()), [required[key] for key in remaining])
        for column, requirement in enumerate(remaining):
            index = max(range(len(resume_keys)), key=lambda row: similarities[row][column])
            score = float(similarities[index][column])
            candidate = resume_keys[index]
            classification = semantic_match_type(resume[candidate], required[requirement], score)
            if classification == "matched":
                matched_count += 1
                matched_resume.add(candidate)
            elif classification == "partial":
                partial_count += 1
                partial_resume.add(candidate)
            else:
                missing.append(required[requirement])
    else:
        missing = [required[key] for key in remaining]

    return {
        "matched_skills": [name for key, name in resume.items() if key in matched_resume],
        "partial_matches": [name for key, name in resume.items() if key in partial_resume - matched_resume],
        "missing_skills": missing,
        "unmatched_resume_skills": [
            name for key, name in resume.items() if key not in matched_resume | partial_resume
        ],
        "matched_requirement_count": matched_count,
        "partial_requirement_count": partial_count,
        "total_requirement_count": len(required),
    }


def compute_skill_match_percentage(
    matched_count: int,
    partial_count: int,
    total_jd_skills: int,
    partial_weight: float = 0.5,
) -> float:
    """Return weighted coverage of the distinct job requirements."""
    if total_jd_skills == 0:
        return 100.0
    weighted_matches = matched_count + partial_count * partial_weight
    return min(round(weighted_matches / total_jd_skills * 100, 1), 100.0)
