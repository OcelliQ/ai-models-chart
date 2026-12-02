import csv
import json
import tempfile
import unittest
from datetime import date, datetime, timezone
from pathlib import Path

from refresh_activity import LIVE_FIELDS, collect_activity, csv_text, refresh


END = date(2026, 12, 1)
NOW = datetime(2026, 12, 5, tzinfo=timezone.utc)
MODEL = {
    "id": "a/model",
    "canonical_slug": "a/model-20261130",
    "created": int(datetime(2026, 11, 30, tzinfo=timezone.utc).timestamp()),
    "pricing": {"prompt": "0.000001", "completion": "0.000002"},
}
FREE_MODEL = {
    **MODEL,
    "id": "a/model:free",
    "pricing": {"prompt": "0", "completion": "0"},
}


def record(day, variant="standard", prompt=12, completion=2):
    return {
        "model_permaslug": MODEL["canonical_slug"],
        "variant": variant,
        "date": day + " 00:00:00",
        "total_prompt_tokens": prompt,
        "total_completion_tokens": completion,
    }


def write_snapshot(directory, name, records, snapshot_day=2):
    snapshot = datetime(2026, 12, snapshot_day, 5, tzinfo=timezone.utc)
    payload = {"data": {"cachedAt": int(snapshot.timestamp() * 1000), "analytics": records}}
    (directory / name).write_text(json.dumps(payload))


class ActivityTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)
        self.raw = self.directory / "raw"
        self.raw.mkdir()

    def test_exact_catalog_aliases_merge_no_variants_and_exclude_snapshot_day(self):
        write_snapshot(self.raw, "teaching__point.json", [record("2026-12-01"), record("2026-12-02")])
        write_snapshot(self.raw, "a__model:free.json", [record("2026-12-01", "free", prompt=37)])
        aliased = {"canonical_id": "teaching/point", "openrouter_id": MODEL["canonical_slug"]}
        free = {"canonical_id": FREE_MODEL["id"]}
        absent = {"canonical_id": "a/model-preview"}
        standard_row, free_row, absent_row = collect_activity(
            [aliased, free, absent], [MODEL, FREE_MODEL], self.raw, END, NOW,
        )
        self.assertEqual(standard_row["openrouter_id"], MODEL["id"])
        self.assertEqual(standard_row["total_tokens"], 14)
        self.assertEqual(standard_row["observed_days"], 1)
        self.assertEqual(standard_row["missing_dates_since_listing"], "2026-11-30")
        self.assertEqual(free_row["total_tokens"], 39)
        self.assertEqual(free_row["variant"], "free")
        self.assertEqual(absent_row["status"], "absent_catalog")

    def test_rejects_stale_cache_invalid_counts_and_nonexact_responses(self):
        target = [{"canonical_id": MODEL["id"]}]
        for records, cache_day, error in (
            ([record("2026-12-01")], 1, "cannot validate"),
            ([record("2026-12-01")], 3, "cannot validate"),
            ([record("2026-12-01", variant="free")], 2, "different model or variant"),
            ([record("2026-12-01", prompt=-1)], 2, "Invalid token count"),
            ([record("2026-12-01"), record("2026-12-01")], 2, "Duplicate or future activity date"),
        ):
            with self.subTest(error=error, cache_day=cache_day):
                write_snapshot(self.raw, "a__model.json", records, cache_day)
                with self.assertRaisesRegex(ValueError, error):
                    collect_activity(target, [MODEL], self.raw, END, NOW)
        with self.assertRaisesRegex(ValueError, "completed UTC day"):
            collect_activity(target, [MODEL], self.raw, NOW.date(), NOW)

    def test_validates_before_replacing_evidence_volumes_and_provenance(self):
        rows = [{"canonical_id": model_id, "avg_monthly_tokens": old, "volume_rank": "18"}
                for model_id, old in (("a/model", "100"), ("a/delisted", "200"))]
        live = self.directory / "openrouter_live.csv"
        meta = self.directory / "refresh_meta.json"
        evidence = self.directory / "openrouter_activity.csv"
        initial_live = csv_text(LIVE_FIELDS, rows)
        initial_meta = '{"rankings_meta": {"end_date": "2026-10-27"}}'
        live.write_text(initial_live)
        meta.write_text(initial_meta)
        with self.assertRaisesRegex(ValueError, "No such file"):
            refresh(self.directory, [MODEL], self.raw, END, NOW, "saved_catalog")
        self.assertEqual(live.read_text(), initial_live)
        self.assertEqual(meta.read_text(), initial_meta)
        self.assertFalse(evidence.exists())

        write_snapshot(self.raw, "a__model.json", [record("2026-12-01")])
        refresh(self.directory, [MODEL], self.raw, END, NOW, "saved_catalog")
        with live.open(newline="") as stream:
            active, delisted = list(csv.DictReader(stream))
        self.assertEqual((active["avg_monthly_tokens"], active["volume_rank"]), ("14", ""))
        self.assertEqual((delisted["avg_monthly_tokens"], delisted["volume_status"]), ("0", "not_observed"))
        self.assertTrue(evidence.exists())
        metadata = json.loads(meta.read_text())
        self.assertEqual(metadata["rankings_meta"], {"end_date": "2026-10-27"})
        self.assertEqual(metadata["activity_refresh"]["window_end"], "2026-12-01")


if __name__ == "__main__":
    unittest.main()
