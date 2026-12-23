import unittest

from src.schemas.document_review import GeneratedRuleSet, GeneratedSegmentRules
from src.services.clause_grouping import clauses_with_reference_context


class ClauseRuleGroupingTests(unittest.TestCase):
    def test_combines_subclauses_and_resolves_references_between_top_level_clauses(self):
        segments = clauses_with_reference_context(
            [
                {
                    "unit_id": "4",
                    "text": "4. Indemnification",
                    "heading_path": ["Indemnification"],
                    "references": [{"resolves_to": "5"}],
                },
                {
                    "unit_id": "4.1",
                    "text": "The Provider shall defend covered claims.",
                    "heading_path": ["Indemnification", "Defense"],
                    "references": [],
                },
                {
                    "unit_id": "4.2",
                    "text": "The Provider's liability is uncapped.",
                    "heading_path": ["Indemnification", "Liability"],
                    "references": [],
                },
                {
                    "unit_id": "5",
                    "text": "5. Limitation of Liability",
                    "heading_path": ["Limitation of Liability"],
                    "references": [],
                },
            ]
        )

        self.assertEqual([segment["segment_id"] for segment in segments], ["4", "5"])
        self.assertIn("The Provider shall defend covered claims.", segments[0]["text"])
        self.assertIn("The Provider's liability is uncapped.", segments[0]["text"])
        self.assertEqual(segments[0]["connected_clauses"][0]["unit_id"], "5")

    def test_rule_response_accepts_zero_or_multiple_rules(self):
        self.assertEqual(GeneratedRuleSet.model_validate({"rules": []}).rules, [])
        rules = [
            {
                "rule_instruction": "Verify the defense obligation.",
                "rule_description": "The Provider defends covered claims.",
                "source_clause_number": ["4.1"],
                "priority": "High",
            },
            {
                "rule_instruction": "Check the liability limit.",
                "rule_description": "The Provider's liability is capped.",
                "source_clause_number": ["4.2"],
                "priority": "High",
            },
        ]
        self.assertEqual(len(GeneratedRuleSet.model_validate({"rules": rules}).rules), 2)
        output_rules = [{"rule_title": "Indemnification", **rule} for rule in rules]
        self.assertEqual(
            len(GeneratedSegmentRules.model_validate({"segment_id": "4", "rules": output_rules}).rules),
            2,
        )
        self.assertEqual(
            GeneratedSegmentRules.model_validate({"segment_id": "4", "rules": output_rules}).rules[0].rule_title,
            "Indemnification",
        )


if __name__ == "__main__":
    unittest.main()
