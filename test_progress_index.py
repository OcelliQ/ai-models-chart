import csv
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import make_chart


HERE = Path(__file__).parent
ERGO = "amazon/ergo-1.0"


def read_rows(name):
    with (HERE / name).open(newline="") as stream:
        return {row["canonical_id"]: row for row in csv.DictReader(stream)}


class ProgressIndexTests(unittest.TestCase):
    def test_curated_scores_join_separately_from_intelligence_index(self):
        progress = read_rows("progress_index_v1.csv")
        models = read_rows("models.csv")
        self.assertEqual(set(progress), {key for key, row in models.items() if row["progress_index_v1"]})
        for key, score in progress.items():
            with self.subTest(model=key):
                row = models[key]
                self.assertRegex(score["progress_index_v1"], r"^[0-9]+\.[0-9]$")
                self.assertEqual(row["progress_index_v1"], score["progress_index_v1"])
                self.assertEqual(row["open_weights"], score["open_weights"])
        self.assertEqual(models[ERGO]["progress_index_v1"], "323.4")
        self.assertEqual(models[ERGO]["aaii"], "38.0")
        self.assertEqual(models[ERGO]["open_weights"], "true")
        self.assertEqual(models["stepfun/step-5"]["progress_index_v1"], "")
        self.assertTrue(models["stepfun/step-5"]["aaii"])
        self.assertEqual(progress["moonshotai/kimi-k3"]["evaluated_model"], "Kimi K3 (Max)")
        self.assertEqual(progress["moonshotai/kimi-k3"]["progress_index_v1"], "319.8")
        self.assertEqual(read_rows("aaii_v5.csv")["moonshotai/kimi-k3"]["evaluated_model"], "Kimi K3 (Low)")
        self.assertEqual(models["mistralai/mistral-large-2512"]["open_weights"], "true")

    def test_prepared_rows_require_progress_and_positive_price(self):
        template = {
            "canonical_id": "test/open-weight-model",
            "price_per_task_100k_in_8k_out": "0.12",
            "open_weights": "true",
            "progress_index_v1": "310.5",
            "aaii": "",
            "volume_status": "observed",
            "avg_monthly_tokens": "1000",
        }
        rows = [
            dict(template),
            dict(template, canonical_id=ERGO, volume_status="not_observed", avg_monthly_tokens="0"),
            dict(template, canonical_id="test/free:free", price_per_task_100k_in_8k_out="0"),
            dict(template, canonical_id="test/intelligence-only", progress_index_v1="", aaii="65"),
            dict(template, canonical_id="test/unknown-volume", volume_status="not_observed"),
        ]
        with patch.object(make_chart, "load_rows", return_value=rows):
            plotted = make_chart.prepare_rows()
        self.assertEqual([row["canonical_id"] for row in plotted], [template["canonical_id"], ERGO])
        self.assertLess(plotted[1]["_size"], plotted[0]["_size"])
        self.assertEqual(plotted[0]["_progress_index_v1"], 310.5)

    def test_all_five_render_calls_use_the_curated_progress_cohort(self):
        progress = read_rows("progress_index_v1.csv")
        actual = {}

        def capture(rows, _labels, groups, stem, **_kwargs):
            self.assertNotIn(stem, actual)
            actual[stem] = {row["canonical_id"]: row["_progress_index_v1"] for row in rows}
            if groups:
                for row in rows:
                    matching_groups = sum(matches(row) for matches, _color, _label in groups)
                    self.assertEqual(matching_groups, 1, (stem, row["canonical_id"]))

        with tempfile.TemporaryDirectory() as directory:
            with (
                patch.object(make_chart, "DIST", Path(directory)),
                patch.object(make_chart, "render", side_effect=capture),
                patch.object(make_chart, "PdfPages"),
                patch("build_hardware.main"),
                patch("sys.argv", ["make_chart.py"]),
            ):
                make_chart.main()
        self.assertEqual(set(actual), {
            make_chart.STEM_WEIGHTS,
            make_chart.STEM_LAB,
            make_chart.STEM_LAB_OPEN,
            make_chart.STEM_AGE,
            make_chart.STEM_HARDWARE,
        })
        models = read_rows("models.csv")
        expected = {
            key: float(row["progress_index_v1"]) for key, row in progress.items()
            if float(models[key]["price_per_task_100k_in_8k_out"]) > 0
            and (models[key]["volume_status"] == "observed" or key == ERGO)
        }
        for rendered in actual.values():
            self.assertEqual(rendered, expected)


if __name__ == "__main__":
    unittest.main()
