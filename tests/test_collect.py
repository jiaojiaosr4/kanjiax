import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing, contextmanager, redirect_stdout
from datetime import datetime, timedelta
from io import StringIO
from pathlib import Path
from unittest.mock import patch

import collect_prices
from price_history import CHINA_TIME, record_price


@contextmanager
def chdir(folder):
    previous = Path.cwd()
    os.chdir(folder)
    try:
        yield
    finally:
        os.chdir(previous)


def product(item_id, price=100, coupon_price=70):
    return {
        "id": item_id,
        "name": item_id,
        "platform": "淘宝",
        "price": price,
        "coupon_price": coupon_price,
        "price_source": "final_promotion_price",
        "promotions": [],
    }


def entry(item_id, specification="", eligibility=""):
    return {"item_id": item_id, "name": item_id,
            "specification": specification, "eligibility": eligibility}


class FakeAdapter:
    """模拟适配器：不联网、不需要凭证。"""

    def __init__(self, products=None, errors=None):
        self.products = products or {}
        self.errors = errors or {}

    def configured(self):
        return True

    def item_info(self, item_id):
        if item_id in self.errors:
            raise RuntimeError(self.errors[item_id])
        return self.products.get(item_id, [])


class CollectTests(unittest.TestCase):
    def test_collect_writes_one_record_per_product(self):
        watchlist = [entry("a"), entry("b"), entry("c")]
        adapter = FakeAdapter({"a": [product("a")], "b": [product("b")], "c": [product("c")]})
        with tempfile.TemporaryDirectory() as folder:
            db = Path(folder, "prices.sqlite3")
            with redirect_stdout(StringIO()):
                results = collect_prices.collect(watchlist, adapter, database=db)
            self.assertTrue(all(r["ok"] for r in results))
            with closing(sqlite3.connect(db)) as connection:
                count = connection.execute(
                    "SELECT COUNT(*) FROM price_observations").fetchone()[0]
            self.assertEqual(count, 3)

    def test_failure_of_one_product_keeps_others_and_exits_zero(self):
        watchlist = [entry("a"), entry("b"), entry("c")]
        adapter = FakeAdapter(
            {"a": [product("a")], "c": [product("c")]},
            errors={"b": "接口超时"},
        )
        with tempfile.TemporaryDirectory() as folder, chdir(folder), \
                redirect_stdout(StringIO()):
            Path("watchlist.json").write_text(
                json.dumps(watchlist, ensure_ascii=False), encoding="utf-8")
            db = Path("prices.sqlite3")
            with patch.object(collect_prices, "load_adapter", return_value=adapter):
                exit_code = collect_prices.main(["--db", str(db)])
            self.assertEqual(exit_code, 0)
            with closing(sqlite3.connect(db)) as connection:
                count = connection.execute(
                    "SELECT COUNT(*) FROM price_observations").fetchone()[0]
            self.assertEqual(count, 2)

    def test_dry_run_creates_no_database(self):
        with tempfile.TemporaryDirectory() as folder, chdir(folder):
            Path("watchlist.json").write_text(
                json.dumps([entry("a"), entry("b")], ensure_ascii=False), encoding="utf-8")
            output = StringIO()
            with redirect_stdout(output), \
                    patch.object(collect_prices, "load_adapter",
                                 side_effect=AssertionError("dry-run 不应联网")):
                exit_code = collect_prices.main(["--dry-run"])
            self.assertEqual(exit_code, 0)
            self.assertFalse(Path("price_history.sqlite3").exists())
            self.assertIn("共 2 件", output.getvalue())
            self.assertIn("未核对规格/条件", output.getvalue())

    def test_filled_conditions_enter_comparable_series(self):
        now = datetime.now(CHINA_TIME)
        item = entry("a", specification="型号A 黑色", eligibility="普通用户")
        adapter = FakeAdapter({"a": [product("a")]})
        with tempfile.TemporaryDirectory() as folder:
            db = Path(folder, "prices.sqlite3")
            for days_ago in (2, 1):
                record_price(product("a"), specification=item["specification"],
                             eligibility=item["eligibility"], database=db,
                             observed_at=now - timedelta(days=days_ago))
            with redirect_stdout(StringIO()):
                results = collect_prices.collect([item], adapter, database=db)
            self.assertEqual(results[0]["history"], 3)


if __name__ == "__main__":
    unittest.main()
