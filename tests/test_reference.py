import json
import tempfile
import unittest
from datetime import date
from pathlib import Path

from engine import apply_reference_history
from price_history import reference_history


class ReferenceHistoryTest(unittest.TestCase):
    def test_reads_archives_and_flags_high_price(self):
        with tempfile.TemporaryDirectory() as folder:
            for day, price in ((20, 17), (21, 37), (22, 37)):
                row = {"item_id": "a", "checkout_price": price,
                       "observed_at": f"2026-12-{day}T10:00:00+08:00"}
                Path(folder, f"{day}.json").write_text(json.dumps([row]), encoding="utf-8")
            Path(folder, "bad.json").write_text("{", encoding="utf-8")
            history = reference_history(folder, "a", today=date(2026, 12, 23))
        self.assertEqual([row["price"] for row in history], [17, 37, 37])
        base = {"action": "买", "label": "当前有折扣", "reason": "原因。"}
        self.assertEqual(apply_reference_history(base, history, 37)["action"], "等")
        self.assertEqual(apply_reference_history(base, history, 17)["action"], "买")
        self.assertEqual(apply_reference_history(base, history[:2], 37), base)

    def test_skips_expired_filename_prefix_but_reads_others(self):
        with tempfile.TemporaryDirectory() as folder:
            def write(name, day, price):
                row = {"item_id": "a", "checkout_price": price,
                       "observed_at": f"2026-12-{day:02d}T10:00:00+08:00"}
                Path(folder, name).write_text(json.dumps([row]), encoding="utf-8")

            write("2026-12-20T100000-1.json", 20, 10)   # 窗口内，照常读取
            write("2026-11-01T100000-2.json", 18, 99)   # 前缀早于 30 天窗口，整批跳过
            write("manual-export.json", 21, 20)          # 无法解析日期，向后兼容照读
            history = reference_history(folder, "a", today=date(2026, 12, 23))
        self.assertEqual([row["price"] for row in history], [10, 20])

    def test_matches_by_item_id_or_response_id(self):
        with tempfile.TemporaryDirectory() as folder:
            rows = [
                {"item_id": "list-id", "response_id": "resp-id", "checkout_price": 10,
                 "observed_at": "2026-12-20T10:00:00+08:00"},
                {"item_id": "other-list", "response_id": "other-resp", "checkout_price": 20,
                 "observed_at": "2026-12-21T10:00:00+08:00"},
            ]
            for index, row in enumerate(rows):
                Path(folder, f"{index}.json").write_text(json.dumps([row]), encoding="utf-8")
            today = date(2026, 12, 23)
            # 查询 ID 命中归档行的 response_id
            self.assertEqual([p["price"] for p in reference_history(folder, "resp-id", today=today)], [10])
            # 清单 item_id + 另一个 response_id，两行都命中
            self.assertEqual(
                [p["price"] for p in reference_history(folder, "list-id", response_id="other-resp", today=today)],
                [10, 20])
            # 提供的 response_id 命中归档行的 item_id
            self.assertEqual(
                [p["price"] for p in reference_history(folder, "x", response_id="other-list", today=today)],
                [20])
