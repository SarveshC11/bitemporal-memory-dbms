import unittest

from app.main import HTML, app
from app.results import recorded


class ResultsCardTests(unittest.TestCase):
    def test_card_sits_directly_below_original_sources(self):
        after = HTML.split('<div id="sources"></div></div></details>')[1]
        self.assertTrue(after.lstrip().startswith('<details class="card"><summary>Results'))

    def test_routes_are_registered(self):
        self.assertLessEqual({"/results.js", "/api/results", "/api/results/checks"}, set(app.openapi()["paths"]) | {"/results.js"})
        self.assertEqual(app.url_path_for("script"), "/results.js")

    def test_recorded_numbers_are_complete(self):
        data = recorded()
        self.assertEqual(data["dataset"]["violations"], 0)
        self.assertEqual(len(data["concurrency"]["rows"]), 6)
        for row in data["concurrency"]["rows"]:
            self.assertEqual(sum(row["outcomes"].values()), 2 * data["concurrency"]["trials"])
        for query in data["performance"]["queries"]:
            self.assertEqual(len(query["ms"]), len(data["performance"]["configs"]))


if __name__ == "__main__":
    unittest.main()
