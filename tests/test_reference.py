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
