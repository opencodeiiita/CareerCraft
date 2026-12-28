"""Focused tests for semantic ATS scoring and keyword fallback.

These tests deliberately do not download a sentence-transformer or spaCy model.
A deterministic fake encoder exercises the semantic branches instead.
"""

import importlib
import os
from pathlib import Path
import sys
import types
import unittest
from unittest.mock import patch
import zlib

import numpy as np

SERVICE_ROOT = Path(__file__).resolve().parents[1]
if str(SERVICE_ROOT) not in sys.path:
    sys.path.insert(0, str(SERVICE_ROOT))

from app.services import ats_scorer
from app.services import semantic_ats
from app.services import semantic_skill_matcher as matcher


REST_KEYS = {
    "restapi",
    "restfulapi",
    "restapidevelopment",
    "restfulapidevelopment",
    "apiintegration",
    "apidevelopment",
    "apidesign",
}
SEMANTIC_KEYS = {"naturallanguageprocessing", "nlp"}


def normalize(value):
    return str(value).lower().replace(".", "").replace(" ", "").replace("-", "")


class FakeModel:
    """Small deterministic encoder with controlled semantic neighborhoods."""

    def encode(self, values, convert_to_numpy=True):
        rows = []
        for value in values:
            key = normalize(value)
            vector = np.zeros(1024, dtype=float)
            if key in REST_KEYS or "restapi" in key or "apiintegration" in key:
                vector[0] = 1.0
            elif key in SEMANTIC_KEYS:
                vector[1] = 1.0
            else:
                vector[2 + zlib.crc32(key.encode("utf-8")) % 1000] = 1.0
            rows.append(vector)
        return np.asarray(rows)


def resume_analysis():
    return {
        "sections": {
            "skills": True,
            "education": True,
            "experience": True,
            "projects": True,
        },
        "raw_sections": {
            "skills": "Python",
            "education": "Degree",
            "experience": "Python and REST API development experience",
            "projects": "API integration project with Python",
        },
        "skills": ["python"],
        "education": ["Degree"],
        "experience": ["Engineer"],
        "projects": ["Project"],
    }


class SemanticScoringTests(unittest.TestCase):
    def setUp(self):
        matcher.reset_model_cache()
        semantic_ats._ONTOLOGY_MODEL = None
        semantic_ats._ONTOLOGY_EMBEDDINGS = None
        matcher._model = FakeModel()
        matcher._model_load_failed = False
        self.env = patch.dict(os.environ, {"DISABLE_SEMANTIC": ""})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        matcher.reset_model_cache()
        semantic_ats._ONTOLOGY_MODEL = None
        semantic_ats._ONTOLOGY_EMBEDDINGS = None

    def test_keyword_fallback_does_not_use_semantic_aliases(self):
        with patch.dict(os.environ, {"DISABLE_SEMANTIC": "1"}):
            result = matcher.semantic_skill_matching(
                ["REST API development"], ["API integration"]
            )
        self.assertEqual(result["missing_skills"], ["API integration"])
        self.assertEqual(result["unmatched_resume_skills"], ["REST API development"])
        self.assertFalse(result["semantic_available"])

    def test_keyword_phrase_boundaries(self):
        partial = matcher.keyword_skill_matching(
            ["rest api"], ["rest api development"]
        )
        self.assertEqual(partial["partial_matches"], ["rest api"])
        self.assertEqual(partial["missing_skills"], [])

        confusable = matcher.keyword_skill_matching(["java"], ["javascript"])
        self.assertEqual(confusable["unmatched_resume_skills"], ["java"])
        self.assertEqual(confusable["missing_skills"], ["javascript"])

    def test_hybrid_matcher_recognizes_equivalent_phrases(self):
        result = matcher.semantic_skill_matching(
            ["REST API development", "natural language processing"],
            ["API integration", "nlp"],
        )
        self.assertEqual(
            result["matched_skills"],
            ["REST API development", "natural language processing"],
        )
        self.assertEqual(result["missing_skills"], [])
        self.assertTrue(result["semantic_available"])

    def test_resume_semantics_expand_skills_and_ats_breakdown(self):
        content = (
            "SKILLS\nPython\n\n"
            "EXPERIENCE\nREST API development and API integration project. "
            "Python Python Python.\n\n"
            "PROJECTS\nBuilt an API integration project with Python."
        )
        recognition = semantic_ats.recognize_skills_semantically(content, ["python"])
        self.assertTrue(recognition["enabled"])
        self.assertIn("rest api", recognition["recognized"])

        with patch.dict(os.environ, {"DISABLE_SEMANTIC": "1"}):
            with patch.object(ats_scorer, "score_readability", return_value=10):
                legacy = ats_scorer.compute_ats_score(resume_analysis(), content)
        with patch.object(ats_scorer, "score_readability", return_value=10):
            result = ats_scorer.compute_ats_score(resume_analysis(), content)
        self.assertIn("rest api", result["skills"])
        self.assertTrue(result["breakdown"]["semantic_details"]["enabled"])
        self.assertGreater(result["breakdown"]["semantic"], 0)
        for key in ("sections", "skills", "keywords", "readability"):
            self.assertEqual(result["breakdown"][key], legacy["breakdown"][key])
        self.assertGreaterEqual(result["ats_score"], legacy["ats_score"])

    def test_short_known_skill_labels_are_not_dropped(self):
        recognition = semantic_ats.recognize_skills_semantically("Go", [])
        self.assertIn("go", recognition["recognized"])

    def test_ats_fallback_preserves_legacy_component_total(self):
        content = "Python Python project with REST API development."
        with patch.dict(os.environ, {"DISABLE_SEMANTIC": "1"}):
            with patch.object(ats_scorer, "score_readability", return_value=10):
                result = ats_scorer.compute_ats_score(resume_analysis(), content)
        legacy_total = sum(
            result["breakdown"][key]
            for key in ("sections", "skills", "keywords", "readability")
        )
        self.assertEqual(result["ats_score"], round(legacy_total))
        self.assertEqual(result["breakdown"]["semantic"], 0.0)
        self.assertFalse(result["breakdown"]["semantic_details"]["enabled"])

    def test_job_match_percentage_counts_jd_coverage_once(self):
        stub = types.ModuleType("app.services.job_skill_extractor")
        stub.extract_job_skills = lambda description: ["API integration", "Docker"]
        sys.modules.pop("app.services.job_matcher", None)
        with patch.dict(
            sys.modules, {"app.services.job_skill_extractor": stub}
        ):
            job_matcher = importlib.import_module("app.services.job_matcher")
        self.addCleanup(sys.modules.pop, "app.services.job_matcher", None)

        result = job_matcher.match_job_with_resume(
            {
                "skills": ["REST API development", "API development"],
                "ats_score": 50,
            },
            "API integration and Docker",
        )
        self.assertEqual(len(result["matched_skills"]), 2)
        self.assertEqual(result["missing_skills"], ["Docker"])
        self.assertEqual(result["skill_match_percentage"], 50.0)

    def test_job_match_uses_hybrid_results(self):
        # job_matcher's JD extractor imports spaCy at module import time.  Stub
        # only that extractor; the real job matcher and semantic matcher run.
        stub = types.ModuleType("app.services.job_skill_extractor")
        stub.extract_job_skills = lambda description: ["API integration", "nlp"]
        sys.modules.pop("app.services.job_matcher", None)
        with patch.dict(
            sys.modules, {"app.services.job_skill_extractor": stub}
        ):
            job_matcher = importlib.import_module("app.services.job_matcher")
        self.addCleanup(sys.modules.pop, "app.services.job_matcher", None)

        result = job_matcher.match_job_with_resume(
            {
                "skills": ["REST API development", "natural language processing"],
                "ats_score": 50,
            },
            "API integration and NLP",
        )
        self.assertEqual(
            result["matched_skills"],
            ["REST API development", "natural language processing"],
        )
        self.assertEqual(result["missing_skills"], [])
        self.assertEqual(result["skill_match_percentage"], 100.0)
        self.assertTrue(result["semantic_available"])
        self.assertEqual(result["match_method"], "combined")


if __name__ == "__main__":
    unittest.main()
