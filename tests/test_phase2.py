import unittest
from datetime import datetime

from app.llm import demo_extract

from phase2.ambiguity import AmbiguityResolutionError
from phase2.extraction import EXTRACTION_PROMPT, ExtractionError, ExtractionPipeline
from phase2.normalization import EntityResolver, NormalizationError, normalize_predicate
from phase2.time_resolution import resolve_time_expression


class TimeResolutionTests(unittest.TestCase):
    reference = datetime(2026, 3, 10, 10, 0)

    def test_relative_month_uses_reference_time(self):
        result = resolve_time_expression("last month", self.reference)
        self.assertEqual(result.start, datetime(2026, 2, 1))
        self.assertEqual(result.end, datetime(2026, 3, 1))

    def test_month_without_year_uses_previous_occurrence(self):
        result = resolve_time_expression("August", self.reference)
        self.assertEqual(result.start, datetime(2025, 8, 1))

    def test_month_last_year_is_resolved(self):
        result = resolve_time_expression("June last year", self.reference)
        self.assertEqual(result.start, datetime(2025, 6, 1))

    def test_unknown_expression_is_not_silently_guessed(self):
        with self.assertRaises(ValueError):
            resolve_time_expression("sometime before college", self.reference)


class NormalizationTests(unittest.TestCase):
    def test_predicate_alias(self):
        self.assertEqual(normalize_predicate("based in", {"lives_in"}), "lives_in")

    def test_unknown_predicate_is_rejected(self):
        with self.assertRaises(NormalizationError):
            normalize_predicate("is married to", {"works_at"})

    def test_new_predicates_are_normalized_when_enabled(self):
        self.assertEqual(
            normalize_predicate("Annual Salary", {"works_at"}, allow_new=True),
            "annual_salary",
        )

    def test_investment_tenses_map_to_the_registered_predicate(self):
        self.assertEqual(
            normalize_predicate("invests_in", {"investing_in"}),
            "investing_in",
        )
        self.assertEqual(
            normalize_predicate("investing in", {"invests_in"}),
            "invests_in",
        )

    def test_new_predicates_reject_unsafe_names(self):
        with self.assertRaises(NormalizationError):
            normalize_predicate("salary; drop table facts", {"works_at"}, allow_new=True)

    def test_entity_alias_and_fuzzy_match(self):
        resolver = EntityResolver({"Blr": "Bengaluru"})
        self.assertEqual(resolver.resolve("blr"), "Bengaluru")
        self.assertEqual(resolver.resolve("Bengaluru"), "Bengaluru")
        self.assertEqual(resolver.resolve("Bangalore"), "Bengaluru")


class ExtractionTests(unittest.TestCase):
    def test_extraction_prompt_formats_json_example_and_predicates(self):
        prompt = EXTRACTION_PROMPT.format(predicates="likes, lives_in")

        self.assertIn('{"facts":[{"subject":"string"', prompt)
        self.assertIn("Prefer these predicates when they accurately describe a fact: likes, lives_in.", prompt)
        self.assertIn("do not omit", prompt)

    def test_coordinated_positive_and_negative_likes_become_separate_facts(self):
        pipeline = ExtractionPipeline(
            {"likes"},
            lambda _: demo_extract(
                "Priya likes pizza and not burgers.",
                "Priya",
                datetime(2026, 11, 22),
            ),
        )

        facts = pipeline.extract(
            "Priya likes pizza and not burgers.",
            datetime(2026, 11, 22),
        )

        self.assertEqual(
            {(fact.object, fact.negated) for fact in facts},
            {("pizza", False), ("burgers", True)},
        )

    def test_coordinated_positive_likes_split_into_separate_facts(self):
        pipeline = ExtractionPipeline(
            {"likes"},
            lambda _: {
                "facts": [{
                    "subject": "Priya",
                    "predicate": "likes",
                    "object": "pizza, burgers and tacos",
                    "confidence": 0.9,
                    "time_expression": "",
                }]
            },
        )

        facts = pipeline.extract("multiple likes", datetime(2026, 11, 22))

        self.assertEqual([fact.object for fact in facts], ["pizza", "burgers", "tacos"])

    def test_demo_extract_handles_negated_preference(self):
        result = demo_extract(
            "Priya does not like burgers.",
            "Priya",
            datetime(2026, 11, 22),
        )
        fact = result["facts"][0]
        self.assertEqual(fact["predicate"], "likes")
        self.assertEqual(fact["object"], "burgers")
        self.assertTrue(fact["negated"])

    def test_investment_statement_extracts_positive_and_negative_facts(self):
        result = demo_extract(
            "I am currently investing in XYZ and not in ABC company.",
            "Shyam",
            datetime(2026, 12, 28),
        )

        self.assertEqual(
            {(fact["predicate"], fact["object"], fact.get("negated", False))
             for fact in result["facts"]},
            {
                ("invests_in", "XYZ", False),
                ("invests_in", "ABC company", True),
            },
        )

    def test_coordinated_investments_keep_negation_on_the_correct_object(self):
        pipeline = ExtractionPipeline(
            {"invests_in"},
            lambda _: {
                "facts": [{
                    "subject": "Shyam",
                    "predicate": "invests_in",
                    "object": "XYZ and not in ABC company",
                    "confidence": 0.9,
                    "time_expression": "",
                }]
            },
        )

        facts = pipeline.extract(
            "I am investing in XYZ and not in ABC company.",
            datetime(2026, 12, 28),
        )

        self.assertEqual(
            {(fact.object, fact.negated) for fact in facts},
            {("XYZ", False), ("ABC company", True)},
        )

    def test_demo_extract_handles_joined_company_without_at(self):
        result = demo_extract(
            "I joined xyz company last week.",
            "Priya",
            datetime(2026, 11, 21),
        )
        facts = {fact["predicate"]: fact for fact in result["facts"]}
        self.assertEqual(facts["works_at"]["object"], "xyz company")
        self.assertEqual(facts["works_at"]["time_expression"], "last week")

    def test_demo_extract_handles_multiple_supported_statements(self):
        result = demo_extract(
            "I live in Mysuru. I work at TCS since July 2024. "
            "My favourite food is dosa. I like cricket.",
            "Priya",
            datetime(2026, 11, 21),
        )
        facts = {fact["predicate"]: fact for fact in result["facts"]}
        self.assertEqual(facts["lives_in"]["object"], "Mysuru")
        self.assertEqual(facts["works_at"]["object"], "TCS")
        self.assertEqual(facts["works_at"]["time_expression"], "since July 2024")
        self.assertEqual(facts["favourite_food"]["object"], "dosa")
        self.assertEqual(facts["likes"]["object"], "cricket")

    def test_structured_extraction_is_normalized(self):
        response = {
            "facts": [
                {
                    "subject": "Priya",
                    "predicate": "employer",
                    "object": "Zeta Labs",
                    "confidence": 0.9,
                    "time_expression": "last week",
                }
            ]
        }
        pipeline = ExtractionPipeline({"works_at"}, lambda _: response)
        facts = pipeline.extract("I joined Zeta Labs last week.", datetime(2026, 8, 20))
        self.assertEqual(facts[0].predicate, "works_at")
        self.assertEqual(facts[0].valid_from, datetime(2026, 8, 10))

    def test_salary_fact_with_new_predicate_and_single_valued_flag(self):
        response = {"facts": [{
            "subject": "Priya",
            "predicate": "salary",
            "object": "20000",
            "confidence": 0.95,
            "time_expression": "last year",
            "single_valued": True,
        }]}
        pipeline = ExtractionPipeline(
            {"works_at"},
            lambda _: response,
            allow_new_predicates=True,
        )

        facts = pipeline.extract("My salary was 20000 last year.", datetime(2026, 11, 22))

        self.assertEqual(len(facts), 1)
        self.assertEqual(facts[0].predicate, "salary")
        self.assertEqual(facts[0].object, "20000")
        self.assertTrue(facts[0].single_valued)
        self.assertEqual(facts[0].valid_from, datetime(2025, 1, 1))
        self.assertEqual(facts[0].valid_until, datetime(2026, 1, 1))

    def test_invalid_json_fails_loudly(self):
        pipeline = ExtractionPipeline({"works_at"}, lambda _: "not json")
        with self.assertRaises(ExtractionError):
            pipeline.extract("broken", datetime(2026, 8, 20))

    def test_ambiguity_resolver_can_reject_unknown_fact(self):
        response = {"facts": [{
            "subject": "Priya", "predicate": "works somewhere", "object": "X",
            "confidence": 0.5, "time_expression": "",
        }]}
        pipeline = ExtractionPipeline({"works_at"}, lambda _: response,
                                      ambiguity_resolver=lambda _: {
                                          "decision": "reject", "predicate": "",
                                          "reason": "not explicit"
                                      })
        self.assertEqual(pipeline.extract("unclear", datetime(2026, 8, 20)), [])

    def test_invalid_ambiguity_decision_fails_loudly(self):
        response = {"facts": [{
            "subject": "Priya", "predicate": "works somewhere", "object": "X",
            "confidence": 0.5, "time_expression": "",
        }]}
        pipeline = ExtractionPipeline({"works_at"}, lambda _: response,
                                      ambiguity_resolver=lambda _: {
                                          "decision": "maybe", "predicate": "works_at",
                                          "reason": "invalid"
                                      })
        with self.assertRaises(AmbiguityResolutionError):
            pipeline.extract("unclear", datetime(2026, 8, 20))


if __name__ == "__main__":
    unittest.main()
