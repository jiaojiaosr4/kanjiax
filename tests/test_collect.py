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
from adapter import TbkAdapter, TbkNoResults, TbkTransientError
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


class ScriptedItemAdapter:
    """按脚本顺序返回商品或抛异常，用于测试瞬时错误重试。"""

    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = 0

    def item_info(self, item_id):
        self.calls += 1
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


class CollectTests(unittest.TestCase):
    def test_permission_error_is_not_retried_as_empty_result(self):
        adapter = TbkAdapter("test", "test", "1")
        denied = {"error_response": {"code": 11, "sub_code": "permission-denied", "sub_msg": "无权限"}}
        with patch.object(adapter, "_call", return_value=denied) as call, \
                patch("collect_prices.time.sleep") as sleep:
            with self.assertRaisesRegex(RuntimeError, "无权限"):
                collect_prices.query_item(adapter, "12345")
            call.assert_called_once()
            sleep.assert_not_called()

    def test_transient_error_once_then_success(self):
        message = "淘宝联盟返回错误：code=15 40001 内部调用失败"
        adapter = ScriptedItemAdapter([
            TbkTransientError(message),
            [product("a")],
        ])
        with tempfile.TemporaryDirectory() as folder, redirect_stdout(StringIO()), \
                patch("collect_prices.time.sleep") as sleep:
            results = collect_prices.collect([entry("a")], adapter, Path(folder, "db.sqlite3"))
        self.assertTrue(results[0]["ok"])
        self.assertEqual(adapter.calls, 2)
        sleep.assert_called_once_with(2)

    def test_persistent_transient_error_retries_then_fails_with_message(self):
        message = "淘宝联盟返回错误：code=15 40001 内部调用失败"
        adapter = ScriptedItemAdapter([TbkTransientError(message) for _ in range(3)])
        with tempfile.TemporaryDirectory() as folder, redirect_stdout(StringIO()), \
                patch("collect_prices.time.sleep") as sleep:
            results = collect_prices.collect([entry("a")], adapter, Path(folder, "db.sqlite3"))
        self.assertFalse(results[0]["ok"])
        self.assertEqual(results[0]["error"], message)
        self.assertEqual(adapter.calls, 3)
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [2, 5])

    def test_no_results_subcode_uses_one_second_recheck(self):
        adapter = ScriptedItemAdapter([TbkNoResults("无结果"), [product("a")]])
        with tempfile.TemporaryDirectory() as folder, redirect_stdout(StringIO()), \
                patch("collect_prices.time.sleep") as sleep:
            results = collect_prices.collect([entry("a")], adapter, Path(folder, "db.sqlite3"))
        self.assertTrue(results[0]["ok"])
        self.assertEqual(adapter.calls, 2)
        sleep.assert_called_once_with(1)

    def test_transient_subcodes_are_classified_separately(self):
        adapter = TbkAdapter("test", "test", "1")

        def raised_type(payload):
            with patch.object(adapter, "_call", return_value=payload):
                with self.assertRaises(RuntimeError) as caught:
                    adapter.item_info("12345")
            return type(caught.exception)

        for sub_code in ("40001", "40002", "50002"):
            payload = {"error_response": {"code": 15, "sub_code": sub_code, "sub_msg": "瞬时错误"}}
            self.assertIs(raised_type(payload), TbkTransientError)
        no_result = {"error_response": {"code": 15, "sub_code": "50001", "sub_msg": "暂无商品"}}
        self.assertIs(raised_type(no_result), TbkNoResults)
        unknown = {"error_response": {"code": 15, "sub_code": "12345", "sub_msg": "未知"}}
        self.assertIs(raised_type(unknown), RuntimeError)
        denied = {"error_response": {"code": 11, "sub_code": "permission-denied", "sub_msg": "无权限"}}
        self.assertIs(raised_type(denied), RuntimeError)

    def test_recheck_no_result_then_record_rotated_id(self):
        requested = "xWbeg99sktqad9x5yOiQbxsAt9-djGP3KNH0Pkr4wRvHW3"
        returned = "6GNedK5f8tGR358y2ri4RbSot3-zDAodoZyFBVkPK3OQUJo"
        item = {"item_id": returned, "item_basic_info": {"title": "洗衣皂"},
                "price_promotion_info": {"final_promotion_price": "6.88"}}
        empty = {"error_response": {"code": 15, "sub_code": "50001", "sub_msg": "暂无商品"}}
        valid = {"tbk_item_info_upgrade_get_response": {"results": {"tbk_item_detail": [item]}}}
        adapter = TbkAdapter("test", "test", "1")
        with tempfile.TemporaryDirectory() as folder, redirect_stdout(StringIO()), \
                patch("collect_prices.time.sleep"), patch.object(adapter, "_call", side_effect=[empty, valid]) as call:
            results = collect_prices.collect([entry(requested)], adapter, Path(folder, "db.sqlite3"))
            self.assertEqual([c.args[1]["item_id"] for c in call.call_args_list], [requested, requested])
            self.assertTrue(results[0]["ok"])
            self.assertEqual(results[0]["observation"]["item_id"], requested)
            self.assertEqual(results[0]["observation"]["response_id"], returned)
            self.assertEqual(results[0]["observation"]["checkout_price"], 6.88)

    def test_stale_product_keeps_history_and_does_not_publish_old_file(self):
        adapter = TbkAdapter("test", "test", "1")
        empty = {"error_response": {"code": 15, "sub_code": 50001, "sub_msg": "无结果"}}
        with tempfile.TemporaryDirectory() as folder, chdir(folder), redirect_stdout(StringIO()), \
                patch.dict(os.environ, {"GITHUB_OUTPUT": "outputs"}), patch("collect_prices.time.sleep"), \
                patch.object(collect_prices, "load_adapter", return_value=adapter), \
                patch.object(adapter, "_call", return_value=empty) as call, \
                patch.object(adapter, "search", return_value=[product("other")]) as search:
            old = archive_observations("history", [make_observation(product("old"))])
            watchlist = [{**entry("old"), "name": "儿童牙刷 F2"}]
            Path("watchlist.json").write_text(json.dumps(watchlist), encoding="utf-8")
            Path("outputs").touch()
            self.assertEqual(collect_prices.main(["--archive-dir", "history", "--strict", "--no-discover"]), 1)
            self.assertEqual(call.call_count, 2)
            search.assert_called_once_with("儿童牙刷", page_size=5)
            self.assertEqual(list(Path("history").glob("*.json")), [old])
            self.assertEqual(Path("outputs").read_text(), "")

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
            with patch.object(collect_prices, "load_adapter", return_value=FakeAdapter()), \
                    patch("collect_prices.time.sleep"):
                code = collect_prices.main(["--archive-dir", "history", "--no-discover"])
            self.assertNotEqual(code, 0)
            self.assertFalse(Path("history").exists())

    def test_strict_mode_keeps_successes_without_claiming_conditions(self):
        item = {**product("a"), "promotions": ["满100减30"], "url": "excluded"}
        adapter = FakeAdapter({"a": [item]}, errors={"b": "接口超时"})
        with tempfile.TemporaryDirectory() as folder, chdir(folder), redirect_stdout(StringIO()):
            Path("watchlist.json").write_text(json.dumps([entry("a"), entry("b")]), encoding="utf-8")
            with patch.object(collect_prices, "load_adapter", return_value=adapter), \
                    patch.dict(os.environ, {"GITHUB_OUTPUT": "outputs"}):
                code = collect_prices.main(["--archive-dir", "history", "--strict", "--no-discover"])
            self.assertNotEqual(code, 0)
            archive, = Path("history").glob("*.json")
            self.assertEqual(Path("outputs").read_text().strip(), f"archive_name={archive.name}")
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
            with patch.object(collect_prices, "load_adapter", return_value=adapter), \
                    patch.dict(os.environ, {"GITHUB_OUTPUT": ""}):
                code = collect_prices.main(["--archive-dir", "history", "--strict", "--no-discover"])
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
