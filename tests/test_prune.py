"""历史归档 30 天清理逻辑的离线单元测试（不联网）。"""

import json
import os
import tempfile
import unittest
from contextlib import contextmanager, redirect_stdout
from datetime import date, datetime, timedelta
from io import StringIO
from pathlib import Path
from unittest.mock import patch

import collect_prices
from price_history import CHINA_TIME


@contextmanager
def chdir(folder):
    previous = Path.cwd()
    os.chdir(folder)
    try:
        yield
    finally:
        os.chdir(previous)


def entry(item_id):
    return {"item_id": item_id, "name": item_id, "specification": "", "eligibility": ""}


class FakeAdapter:
    """模拟适配器：不联网、不需要凭证。"""

    def configured(self):
        return True

    def item_info(self, item_id):
        return [{
            "id": item_id,
            "name": item_id,
            "platform": "淘宝",
            "price": 100,
            "coupon_price": 70,
            "price_source": "final_promotion_price",
            "promotions": [],
        }]


class PruneTests(unittest.TestCase):
    def _archive(self, folder, day):
        path = Path(folder, f"{day.isoformat()}T120000-000000.json")
        path.write_text("[]", encoding="utf-8")
        return path

    def test_keeps_recent_thirty_days_and_deletes_older(self):
        today = date(2026, 12, 25)
        with tempfile.TemporaryDirectory() as folder:
            fresh = self._archive(folder, today)
            edge = self._archive(folder, today - timedelta(days=29))
            old = self._archive(folder, today - timedelta(days=30))
            older = self._archive(folder, today - timedelta(days=31))
            with redirect_stdout(StringIO()):
                deleted, unrecognized = collect_prices.prune_old_archives(
                    folder, today=today, retention_days=30)
            names = {p.name for p in Path(folder).glob("*.json")}
            self.assertIn(fresh.name, names)
            self.assertIn(edge.name, names)
            self.assertNotIn(old.name, names)
            self.assertNotIn(older.name, names)
            self.assertEqual(deleted, 2)
            self.assertEqual(unrecognized, 0)

    def test_keeps_unparseable_filenames(self):
        today = date(2026, 12, 25)
        with tempfile.TemporaryDirectory() as folder:
            old = self._archive(folder, today - timedelta(days=40))
            weird = Path(folder, "manual-export.json")
            weird.write_text("[]", encoding="utf-8")
            with redirect_stdout(StringIO()):
                deleted, unrecognized = collect_prices.prune_old_archives(
                    folder, today=today, retention_days=30)
            names = {p.name for p in Path(folder).glob("*.json")}
            self.assertNotIn(old.name, names)
            self.assertIn(weird.name, names)
            self.assertEqual(deleted, 1)
            self.assertEqual(unrecognized, 1)

    def test_dry_run_does_not_delete(self):
        today = date(2026, 12, 25)
        with tempfile.TemporaryDirectory() as folder:
            old = self._archive(folder, today - timedelta(days=40))
            with redirect_stdout(StringIO()):
                deleted, _ = collect_prices.prune_old_archives(
                    folder, today=today, retention_days=30, dry_run=True)
            self.assertEqual(deleted, 1)
            self.assertTrue(old.exists())

    def test_does_not_delete_todays_new_archive(self):
        today = date(2026, 12, 25)
        with tempfile.TemporaryDirectory() as folder:
            fresh = self._archive(folder, today)
            with redirect_stdout(StringIO()):
                collect_prices.prune_old_archives(folder, today=today, retention_days=30)
            self.assertTrue(fresh.exists())

    def test_invalid_retention_days_is_rejected(self):
        with tempfile.TemporaryDirectory() as folder:
            with self.assertRaises(ValueError):
                collect_prices.prune_old_archives(folder, retention_days=0)
            with self.assertRaises(ValueError):
                collect_prices.prune_old_archives(folder, retention_days=-5)
            with self.assertRaises(ValueError):
                collect_prices.prune_old_archives(folder, retention_days=True)

    def test_main_prunes_after_writing_new_archive(self):
        today = datetime.now(CHINA_TIME).date()
        with tempfile.TemporaryDirectory() as folder, chdir(folder), \
                redirect_stdout(StringIO()):
            history = Path("history")
            history.mkdir()
            stale = history / f"{(today - timedelta(days=40)).isoformat()}T120000-000000.json"
            stale.write_text("[]", encoding="utf-8")
            Path("watchlist.json").write_text(json.dumps([entry("a")]), encoding="utf-8")
            with patch.object(collect_prices, "load_adapter", return_value=FakeAdapter()):
                code = collect_prices.main(["--archive-dir", "history", "--no-discover"])
            self.assertEqual(code, 0)
            archives = list(history.glob("*.json"))
            self.assertEqual(len(archives), 1)
            self.assertFalse(stale.exists())
            self.assertTrue(archives[0].name.startswith(today.isoformat()))


if __name__ == "__main__":
    unittest.main()
