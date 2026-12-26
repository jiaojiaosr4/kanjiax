"""关键词自动发现与自动池合并采集的离线单元测试（mock adapter，不联网）。"""

import json
import os
import tempfile
import unittest
from contextlib import contextmanager, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

import collect_prices
from collect_prices import (discover_products, load_keywords, merge_auto_watchlist)


@contextmanager
def chdir(folder):
    previous = Path.cwd()
    os.chdir(folder)
    try:
        yield
    finally:
        os.chdir(previous)


def product(item_id, name=None, price=100, coupon_price=70):
    return {
        "id": item_id,
        "name": name or item_id,
        "platform": "淘宝",
        "price": price,
        "coupon_price": coupon_price,
        "price_source": "final_promotion_price",
        "promotions": [],
    }


def entry(item_id):
    return {"item_id": item_id, "name": item_id, "specification": "", "eligibility": ""}


def tb_product(item_id, name, price=100, coupon_price=70, category="", brand="",
               volume=10, commission_rate=5):
    return {
        "id": item_id,
        "name": name,
        "category": category,
        "brand": brand,
        "platform": "淘宝",
        "price": price,
        "coupon_price": coupon_price,
        "volume": volume,
        "commission_rate": commission_rate,
        "url": "",
    }


class FakeDiscoverAdapter:
    """模拟适配器：按关键词返回搜索结果，按 ID 返回单品。"""

    def __init__(self, search_results=None, items=None, search_errors=None):
        self.search_results = search_results or {}
        self.items = items or {}
        self.search_errors = search_errors or {}
        self.search_calls = []

    def configured(self):
        return True

    def search(self, keyword, page_size=20):
        self.search_calls.append(keyword)
        if keyword in self.search_errors:
            raise RuntimeError(self.search_errors[keyword])
        return self.search_results.get(keyword, [])

    def item_info(self, item_id):
        return self.items.get(item_id, [])


class DiscoverTests(unittest.TestCase):
    def test_filters_accessories_and_takes_top_by_worth_score(self):
        adapter = FakeDiscoverAdapter({"手机": [
            tb_product("phone-a", "苹果 iPhone 15 手机", category="手机", price=100, coupon_price=80, volume=40),
            tb_product("phone-b", "华为 Mate 60 手机", category="手机", price=100, coupon_price=70, volume=10),
            tb_product("acc-1", "苹果手机贴膜", category="手机贴膜"),
            tb_product("acc-2", "大容量移动电源", category="移动电源"),
        ]})
        added, summary = discover_products(adapter, [{"keyword": "手机", "limit": 1}], set())
        self.assertEqual([row["item_id"] for row in added], ["phone-a"])
        self.assertEqual(summary[0]["filtered"], 2)
        self.assertEqual(summary[0]["added"], 1)

    def test_dedup_skips_existing_ids(self):
        adapter = FakeDiscoverAdapter({"手机": [
            tb_product("phone-a", "苹果手机", category="手机", volume=40),
            tb_product("phone-b", "华为手机", category="手机", volume=10),
        ]})
        added, _ = discover_products(adapter, [{"keyword": "手机", "limit": 5}], {"phone-a"})
        self.assertEqual([row["item_id"] for row in added], ["phone-b"])

    def test_keyword_failure_does_not_stop_other_keywords(self):
        adapter = FakeDiscoverAdapter(
            {"耳机": [tb_product("ear-a", "蓝牙耳机", category="耳机")]},
            search_errors={"手机": "接口超时"},
        )
        added, summary = discover_products(
            adapter, [{"keyword": "手机", "limit": 5}, {"keyword": "耳机", "limit": 5}], set())
        self.assertEqual([row["item_id"] for row in added], ["ear-a"])
        self.assertFalse(summary[0]["ok"])
        self.assertTrue(summary[1]["ok"])

    def test_keyword_without_results_is_not_a_failure(self):
        adapter = FakeDiscoverAdapter({"手机": []})
        added, summary = discover_products(adapter, [{"keyword": "手机", "limit": 5}], set())
        self.assertEqual(added, [])
        self.assertTrue(summary[0]["ok"])
        self.assertEqual(summary[0]["found"], 0)

    def test_merge_respects_cap_and_keeps_existing_entries(self):
        existing = [{"item_id": "keep", "name": "旧条目", "specification": "",
                     "eligibility": "", "source_keyword": "手机"}]
        discovered = [{"item_id": "new-a", "name": "新A", "specification": "", "eligibility": ""},
                      {"item_id": "new-b", "name": "新B", "specification": "", "eligibility": ""}]
        merged = merge_auto_watchlist(existing, discovered, max_auto=2)
        self.assertEqual([row["item_id"] for row in merged], ["keep", "new-a"])
        self.assertEqual(merged[0]["source_keyword"], "手机")

    def test_main_collects_manual_and_discovered_pool(self):
        with tempfile.TemporaryDirectory() as folder, chdir(folder), redirect_stdout(StringIO()):
            Path("watchlist.json").write_text(
                json.dumps([entry("manual-a")], ensure_ascii=False), encoding="utf-8")
            Path("collect_keywords.json").write_text(
                json.dumps([{"keyword": "手机", "limit": 2}], ensure_ascii=False), encoding="utf-8")
            adapter = FakeDiscoverAdapter(
                {"手机": [tb_product("auto-b", "手机B", category="手机"),
                          tb_product("auto-c", "手机C", category="手机")]},
                {"manual-a": [product("manual-a")],
                 "auto-b": [product("auto-b")],
                 "auto-c": [product("auto-c")]},
            )
            with patch.object(collect_prices, "load_adapter", return_value=adapter):
                code = collect_prices.main(["--archive-dir", "history", "--strict"])
            self.assertEqual(code, 0)
            auto = json.loads(Path("watchlist_auto.json").read_text(encoding="utf-8"))
            self.assertEqual([row["item_id"] for row in auto], ["auto-b", "auto-c"])
            archive, = Path("history").glob("*.json")
            quotes = json.loads(archive.read_text(encoding="utf-8"))
            self.assertEqual(sorted(q["item_id"] for q in quotes), ["auto-b", "auto-c", "manual-a"])
            self.assertTrue(all("response_id" in q for q in quotes))

    def test_no_discover_still_collects_existing_auto_pool(self):
        with tempfile.TemporaryDirectory() as folder, chdir(folder), redirect_stdout(StringIO()):
            Path("watchlist.json").write_text(
                json.dumps([entry("manual-a")], ensure_ascii=False), encoding="utf-8")
            Path("watchlist_auto.json").write_text(
                json.dumps([{"item_id": "auto-b", "name": "自动商品", "specification": "",
                             "eligibility": "", "source_keyword": "手机"}], ensure_ascii=False),
                encoding="utf-8")
            adapter = FakeDiscoverAdapter({}, {"manual-a": [product("manual-a")],
                                               "auto-b": [product("auto-b")]})
            with patch.object(collect_prices, "load_adapter", return_value=adapter):
                code = collect_prices.main(["--archive-dir", "history", "--strict", "--no-discover"])
            self.assertEqual(code, 0)
            self.assertEqual(adapter.search_calls, [])
            archive, = Path("history").glob("*.json")
            quotes = json.loads(archive.read_text(encoding="utf-8"))
            self.assertEqual(sorted(q["item_id"] for q in quotes), ["auto-b", "manual-a"])

    def test_discovery_off_without_archive_dir(self):
        adapter = FakeDiscoverAdapter({"手机": [tb_product("auto-b", "手机B")]},
                                      {"a": [product("a")]})
        with tempfile.TemporaryDirectory() as folder, chdir(folder), redirect_stdout(StringIO()):
            Path("watchlist.json").write_text(json.dumps([entry("a")]), encoding="utf-8")
            with patch.object(collect_prices, "load_adapter", return_value=adapter):
                code = collect_prices.main(["--db", "prices.sqlite3"])
            self.assertEqual(code, 0)
            self.assertEqual(adapter.search_calls, [])

    def test_dry_run_discover_validates_keywords_without_network(self):
        with tempfile.TemporaryDirectory() as folder, chdir(folder), redirect_stdout(StringIO()):
            Path("watchlist.json").write_text(json.dumps([entry("a")]), encoding="utf-8")
            Path("collect_keywords.json").write_text(
                json.dumps([{"keyword": "手机", "limit": 2}], ensure_ascii=False), encoding="utf-8")
            with patch.object(collect_prices, "load_adapter",
                              side_effect=AssertionError("dry-run 不应联网")):
                code = collect_prices.main(["--dry-run", "--discover"])
            self.assertEqual(code, 0)

    def test_invalid_keywords_config_is_rejected(self):
        with tempfile.TemporaryDirectory() as folder, chdir(folder), redirect_stdout(StringIO()):
            Path("watchlist.json").write_text(json.dumps([entry("a")]), encoding="utf-8")
            Path("collect_keywords.json").write_text('[{"limit": 2}]', encoding="utf-8")
            code = collect_prices.main(["--dry-run", "--discover"])
            self.assertEqual(code, 1)

    def test_load_keywords_validates_structure(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder, "keywords.json")
            path.write_text(json.dumps([
                {"keyword": "手机", "limit": 6},
                {"keyword": "耳机"},
            ]), encoding="utf-8")
            keywords = load_keywords(path)
            self.assertEqual(keywords, [{"keyword": "手机", "limit": 6},
                                        {"keyword": "耳机", "limit": 6}])
            path.write_text('[{"keyword": "手机", "limit": 0}]', encoding="utf-8")
            with self.assertRaises(ValueError):
                load_keywords(path)

    def test_discover_retries_transient_search_error(self):
        from types import SimpleNamespace

        from adapter import TbkTransientError

        calls = []

        def search(keyword, page_size=20):
            calls.append(keyword)
            if len(calls) == 1:
                raise TbkTransientError("淘宝联盟返回错误：code=15 40001 内部调用失败")
            return [tb_product("phone-a", "苹果手机", category="手机", volume=40)]

        adapter = SimpleNamespace(search=search)
        with patch("collect_prices.time.sleep") as sleep, redirect_stdout(StringIO()):
            added, summary = discover_products(adapter, [{"keyword": "手机", "limit": 5}], set())
        self.assertEqual([row["item_id"] for row in added], ["phone-a"])
        self.assertEqual(len(calls), 2)
        self.assertTrue(summary[0]["ok"])
        sleep.assert_called_once_with(2)

    def test_default_max_auto_and_keywords_support_1000_scale(self):
        self.assertEqual(collect_prices.DEFAULT_MAX_AUTO, 1000)
        repo_keywords = Path(__file__).resolve().parent.parent / "collect_keywords.json"
        keywords = load_keywords(repo_keywords)
        names = [item["keyword"] for item in keywords]
        self.assertEqual(len(names), len(set(names)))
        self.assertGreaterEqual(sum(item["limit"] for item in keywords), 1000)

    def test_discover_stops_early_when_max_total_reached(self):
        adapter = FakeDiscoverAdapter({
            "手机": [
                tb_product("p1", "手机1", category="手机"),
                tb_product("p2", "手机2", category="手机"),
                tb_product("p3", "手机3", category="手机"),
            ],
            "耳机": [tb_product("e1", "耳机1", category="耳机")],
        })
        with redirect_stdout(StringIO()):
            added, summary = discover_products(
                adapter,
                [{"keyword": "手机", "limit": 5}, {"keyword": "耳机", "limit": 5}],
                set(),
                max_total=2,
            )
        self.assertEqual(len(added), 2)
        self.assertEqual(adapter.search_calls, ["手机"])
        self.assertEqual(len(summary), 1)

    def test_main_skips_discovery_when_auto_pool_already_full(self):
        with tempfile.TemporaryDirectory() as folder, chdir(folder), redirect_stdout(StringIO()):
            Path("watchlist.json").write_text(json.dumps([entry("manual-a")]), encoding="utf-8")
            Path("watchlist_auto.json").write_text(
                json.dumps([entry("auto-1"), entry("auto-2")]), encoding="utf-8")
            Path("collect_keywords.json").write_text(
                json.dumps([{"keyword": "手机", "limit": 5}], ensure_ascii=False), encoding="utf-8")
            adapter = FakeDiscoverAdapter(
                {"手机": [tb_product("auto-3", "手机3", category="手机")]},
                {"manual-a": [product("manual-a")],
                 "auto-1": [product("auto-1")],
                 "auto-2": [product("auto-2")]},
            )
            with patch.object(collect_prices, "load_adapter", return_value=adapter):
                code = collect_prices.main(["--archive-dir", "history", "--strict", "--max-auto", "2"])
            self.assertEqual(code, 0)
            self.assertEqual(adapter.search_calls, [])
            archive, = Path("history").glob("*.json")
            quotes = json.loads(archive.read_text(encoding="utf-8"))
            self.assertEqual(sorted(q["item_id"] for q in quotes), ["auto-1", "auto-2", "manual-a"])

    def test_thousand_item_cap_dedup_and_single_failure_tolerance(self):
        keywords = [{"keyword": f"品类{i}", "limit": 10} for i in range(101)]
        search_results = {}
        items = {"manual-0": [product("manual-0")]}
        for i, item in enumerate(keywords):
            kw = item["keyword"]
            rows = []
            if i == 0:
                rows.append(tb_product("manual-0", f"{kw} 手动重复", category=kw))
                rows.append(tb_product("dup-shared", f"{kw} 跨词重复", category=kw))
            elif i == 1:
                rows.append(tb_product("dup-shared", f"{kw} 跨词重复", category=kw))
            for j in range(10):
                item_id = f"auto-{i}-{j}"
                rows.append(tb_product(item_id, f"{kw} 商品{j}", category=kw))
                if item_id != "auto-0-0":
                    items[item_id] = [product(item_id)]
            search_results[kw] = rows
        items["dup-shared"] = [product("dup-shared")]

        adapter = FakeDiscoverAdapter(search_results, items)
        with tempfile.TemporaryDirectory() as folder, chdir(folder), \
                redirect_stdout(StringIO()), patch("collect_prices.time.sleep"):
            Path("watchlist.json").write_text(json.dumps([entry("manual-0")]), encoding="utf-8")
            Path("collect_keywords.json").write_text(
                json.dumps(keywords, ensure_ascii=False), encoding="utf-8")
            with patch.object(collect_prices, "load_adapter", return_value=adapter):
                code = collect_prices.main(["--archive-dir", "history"])
            self.assertEqual(code, 0)
            auto = json.loads(Path("watchlist_auto.json").read_text(encoding="utf-8"))
            self.assertEqual(len(auto), 1000)
            self.assertEqual(len({row["item_id"] for row in auto}), 1000)
            self.assertNotIn("manual-0", {row["item_id"] for row in auto})
            # 达到 1000 件上限后提前停止，不会无谓搜索最后一个关键词（品类100）；
            # 第 101 次搜索来自单品 auto-0-0（名称「品类0 商品0」）无结果后的替换候选查询
            self.assertEqual(adapter.search_calls[:100], [f"品类{i}" for i in range(100)])
            self.assertEqual(adapter.search_calls[100:], ["品类0"])
            self.assertNotIn("品类100", adapter.search_calls)
            archive, = Path("history").glob("*.json")
            quotes = json.loads(archive.read_text(encoding="utf-8"))
            # 手动 1 + 自动 1000 - 单品失败 auto-0-0 (1) = 1000 条成功归档
            self.assertEqual(len(quotes), 1000)

    def test_negative_max_auto_is_rejected(self):
        with tempfile.TemporaryDirectory() as folder, chdir(folder), redirect_stdout(StringIO()):
            Path("watchlist.json").write_text(json.dumps([entry("a")]), encoding="utf-8")
            code = collect_prices.main(["--dry-run", "--max-auto", "-1"])
            self.assertEqual(code, 1)


if __name__ == "__main__":
    unittest.main()
