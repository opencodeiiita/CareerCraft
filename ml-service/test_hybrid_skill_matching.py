import unittest
from unittest.mock import patch

from app.services.semantic_skill_matcher import (
    compute_skill_match_percentage,
    semantic_skill_matching,
    semantic_match_type,
)
from app.services.skill_extractor import extract_skills_from_section


class HybridMatchingTests(unittest.TestCase):
    def test_exact_normalized_match_does_not_load_model(self):
        with patch("app.services.semantic_skill_matcher.similarity_matrix") as matrix:
            result = semantic_skill_matching([" Python ", "PYTHON"], ["python", "Python"])
        matrix.assert_not_called()
        self.assertEqual(result["matched_requirement_count"], 1)
        self.assertEqual(result["total_requirement_count"], 1)
        self.assertEqual(result["missing_skills"], [])

    def test_related_phrase_and_unrelated_requirement(self):
        with patch("app.services.semantic_skill_matcher.similarity_matrix", return_value=[[0.6026053, 0.20]]):
            result = semantic_skill_matching(["REST API development"], ["API integration", "Kubernetes"])
        self.assertEqual(result["partial_matches"], ["REST API development"])
        self.assertEqual(result["missing_skills"], ["Kubernetes"])
        self.assertEqual(compute_skill_match_percentage(
            result["matched_requirement_count"], result["partial_requirement_count"], result["total_requirement_count"]
        ), 25.0)

    def test_single_technology_keeps_strict_threshold(self):
        self.assertEqual(semantic_match_type("Java", "JavaScript", 0.603), "no_match")
        self.assertEqual(semantic_match_type("C++", "C#", 0.536), "no_match")

    def test_two_resume_aliases_do_not_double_count_one_requirement(self):
        with patch("app.services.semantic_skill_matcher.similarity_matrix", return_value=[[0.95], [0.91]]):
            result = semantic_skill_matching(["API design", "REST API development"], ["API integration"])
        self.assertEqual(result["matched_requirement_count"], 1)
        self.assertEqual(result["total_requirement_count"], 1)

    def test_empty_resume_preserves_missing_requirements(self):
        result = semantic_skill_matching([], ["Python", "python", "SQL"])
        self.assertEqual(result["missing_skills"], ["python", "SQL"])
        self.assertEqual(result["matched_requirement_count"], 0)

    def test_skill_extraction_retains_api_phrase_and_avoids_substrings(self):
        skills = extract_skills_from_section("REST API development, JavaScript, Python")
        self.assertIn("rest api development", skills)
        self.assertIn("javascript", skills)
        self.assertNotIn("c", skills)

    def test_c_and_cplusplus_remain_distinct(self):
        self.assertEqual(extract_skills_from_section("C++ and C#"), ["c#", "c++"])


if __name__ == "__main__":
    unittest.main()
