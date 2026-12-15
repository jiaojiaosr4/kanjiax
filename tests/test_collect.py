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
from adapter import TbkAdapter
from price_history import CHINA_TIME, archive_observations, make_observation, record_price, restore_recent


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
    def test_single_dynamic_taobao_id_stays_stable_when_reencoded(self):
        requested = "xWbeg99sktqad9x5yOiQbxsAt9-djGP3KNH0Pkr4wRvHW3"
        item = {"item_id": "response-id", "item_basic_info": {"title": "洗衣皂"},
                "price_promotion_info": {"final_promotion_price": "6.88"}}
        items = [item]
        response = {"tbk_item_info_upgrade_get_response": {"results": {"tbk_item_detail": items}}}
        adapter = TbkAdapter("test", "test", "1")
        with patch.object(adapter, "_call", return_value=response):
            quote = make_observation(adapter.item_info(requested)[0])
            self.assertEqual(quote["item_id"], requested)
            self.assertEqual(quote["response_id"], "response-id")
            self.assertEqual(adapter.item_info("12345")[0]["id"], "response-id")
            items.append({**item, "item_id": "another"})
            self.assertEqual([p["id"] for p in adapter.item_info(requested)], ["response-id", "another"])

    def test_invalid_quotes_never_count_as_writes(self):
        adapter = FakeAdapter({
            "empty": [product("empty", coupon_price=None)],
            "wrong": [product("another")],
            "missing": [product("")],
            "partial": [product("partial")],
        })
        items = [entry("empty"), entry("wrong"), entry("missing"), entry("partial", "套装")]
        with tempfile.TemporaryDirectory() as folder, redirect_stdout(StringIO()):
            db = Path(folder, "test.sqlite3")
            results = collect_prices.collect(items, adapter, db)
            self.assertEqual([r["ok"] for r in results], [False] * 4)
            self.assertFalse(db.exists())

    def test_total_failure_returns_error_without_archive(self):
        with tempfile.TemporaryDirectory() as folder, chdir(folder), redirect_stdout(StringIO()):
            Path("watchlist.json").write_text(json.dumps([entry("a")]), encoding="utf-8")
            with patch.object(collect_prices, "load_adapter", return_value=FakeAdapter()):
                code = collect_prices.main(["--archive-dir", "history"])
            self.assertNotEqual(code, 0)
            self.assertFalse(Path("history").exists())

    def test_strict_mode_keeps_successes_without_claiming_conditions(self):
        item = {**product("a"), "promotions": ["满100减30"], "url": "excluded"}
        adapter = FakeAdapter({"a": [item]}, errors={"b": "接口超时"})
        with tempfile.TemporaryDirectory() as folder, chdir(folder), redirect_stdout(StringIO()):
            Path("watchlist.json").write_text(json.dumps([entry("a"), entry("b")]), encoding="utf-8")
            with patch.object(collect_prices, "load_adapter", return_value=adapter):
                code = collect_prices.main(["--archive-dir", "history", "--strict"])
            self.assertNotEqual(code, 0)
            archive, = Path("history").glob("*.json")
            quote, = json.loads(archive.read_text(encoding="utf-8"))
            self.assertEqual(quote["item_id"], "a")
            self.assertEqual(quote["promotions"], ["满100减30"])
            self.assertEqual(quote["eligibility"], "")
            self.assertNotIn("url", quote)
            results = collect_prices.collect([entry("a")], adapter, "price_history.sqlite3")
            self.assertEqual(results[0]["history"], 0)
            self.assertTrue(results[0]["ok"])

    def test_fresh_runner_restores_history_and_keeps_conditions_separate(self):
        now = datetime.now(CHINA_TIME)
        conditions = dict(specification="500ml", eligibility="普通会员")
        previous = [
            make_observation(product("a"), observed_at=now - timedelta(days=2), **conditions),
            make_observation(product("a"), observed_at=now - timedelta(days=1), **conditions),
            make_observation(product("a"), observed_at=now - timedelta(days=3)),
        ]
        with tempfile.TemporaryDirectory() as folder, chdir(folder), redirect_stdout(StringIO()):
            archive_observations("history", previous)
            Path("watchlist.json").write_text(json.dumps([entry("a", **conditions)]), encoding="utf-8")
            adapter = FakeAdapter({"a": [product("a", coupon_price=80)]})
            with patch.object(collect_prices, "load_adapter", return_value=adapter):
                code = collect_prices.main(["--archive-dir", "history", "--strict"])
            self.assertEqual(code, 0)
            self.assertEqual(len(list(Path("history").glob("*.json"))), 2)
            for database in ["price_history.sqlite3", "fresh.sqlite3"]:
                restore_recent("history", database)
                with closing(sqlite3.connect(database)) as conn:
                    rows = conn.execute(
                        "SELECT checkout_price FROM price_observations WHERE price_context != '' ORDER BY day"
                    ).fetchall()
                self.assertEqual(rows, [(70,), (70,), (80,)])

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
