"""关键词相关性过滤与淘宝无结果/关键词拦截的离线单元测试。"""

import unittest
from unittest.mock import patch

import web
from adapter import TbkAdapter, TbkNoResults
from engine import analyze_search_results


def taobao_product(item_id, name, category="", brand="", platform="淘宝"):
    return {
        "id": item_id,
        "name": name,
        "category": category,
        "brand": brand,
        "platform": platform,
        "price": 100,
        "coupon_price": 80,
        "volume": 10,
        "commission_rate": 5,
        "url": "",
    }


class FakeItemTbk:
    def configured(self):
        return True

    def item_info(self, item_id):
        return [{
            "id": item_id,
            "name": "测试商品",
            "platform": "淘宝",
            "price": 199,
            "coupon_price": 129,
            "price_source": "final_promotion_price",
            "promotions": [],
        }]

    def search(self, keyword, page_size=20):
        return [{
            "id": "1",
            "name": f"{keyword} 测试商品",
            "platform": "淘宝",
            "category": "手机",
            "price": 100,
            "coupon_price": 80,
            "volume": 10,
            "commission_rate": 5,
            "url": "",
        }]


class RelevanceFilterTests(unittest.TestCase):
    def test_phone_keyword_filters_accessories_and_keeps_phones(self):
        products = [
            taobao_product("1", "苹果 iPhone 15 手机", category="手机", brand="Apple"),
            taobao_product("2", "华为 Mate 60 Pro 手机", category="手机", brand="华为"),
            taobao_product("3", "适用苹果手机贴膜", category="手机贴膜"),
            taobao_product("4", "硅胶手机保护套", category="手机保护套/壳"),
            taobao_product("5", "大容量移动电源", category="移动电源"),
            taobao_product("6", "穴位膏药贴", category="膏药贴（器械）"),
            taobao_product("7", "适用小米13手机电池", category="手机电池"),
            taobao_product("8", "适用苹果手机屏幕总成", category="手机屏幕"),
            taobao_product("9", "65W氮化镓充电头", category="充电器"),
        ]
        result = analyze_search_results("手机", products, filter_relevance=True)
        kept_names = [row["name"] for row in result["ranked"]]
        self.assertEqual(result["total"], 9)
        self.assertEqual(result["filtered"], 7)
        self.assertEqual(kept_names, ["苹果 iPhone 15 手机", "华为 Mate 60 Pro 手机"])

    def test_battery_keyword_keeps_battery_products(self):
        products = [taobao_product("1", "适用小米13手机电池", category="手机电池")]
        result = analyze_search_results("手机电池", products, filter_relevance=True)
        self.assertEqual(result["filtered"], 0)
        self.assertEqual(len(result["ranked"]), 1)

    def test_phone_case_keyword_keeps_case_products(self):
        products = [
            taobao_product("1", "苹果手机壳透明防摔", category="手机壳"),
            taobao_product("2", "磁吸手机壳", category="手机壳"),
        ]
        result = analyze_search_results("手机壳", products, filter_relevance=True)
        self.assertEqual(result["filtered"], 0)
        self.assertEqual(len(result["ranked"]), 2)

    def test_steel_film_keyword_keeps_film_products(self):
        products = [taobao_product("1", "苹果钢化膜", category="手机贴膜")]
        result = analyze_search_results("钢化膜", products, filter_relevance=True)
        self.assertEqual(result["filtered"], 0)
        self.assertEqual(len(result["ranked"]), 1)

    def test_noise_cancelling_earphone_not_miskilled(self):
        products = [taobao_product("1", "主动降噪耳机", category="耳机")]
        result = analyze_search_results("降噪耳机", products, filter_relevance=True)
        self.assertEqual(result["filtered"], 0)
        self.assertEqual(len(result["ranked"]), 1)

    def test_multi_word_query_requires_all_terms(self):
        products = [
            taobao_product("1", "华为 Mate 60 Pro 手机", category="手机", brand="华为"),
            taobao_product("2", "小米 14 手机", category="手机", brand="小米"),
        ]
        result = analyze_search_results("华为 手机", products, filter_relevance=True)
        self.assertEqual(result["filtered"], 1)
        self.assertEqual([row["name"] for row in result["ranked"]], ["华为 Mate 60 Pro 手机"])


class WebApiErrorMappingTests(unittest.TestCase):
    def test_api_tbk_maps_no_results_to_friendly_error(self):
        adapter = TbkAdapter("k", "s", "1")
        with patch.object(TbkAdapter, "load", return_value=adapter), \
                patch.object(adapter, "search", side_effect=TbkNoResults("淘宝联盟返回错误：code=15 50001 无结果")):
            res = web.api_tbk({"kw": ["手机"]})
        self.assertFalse(res["ok"])
        self.assertEqual(res["error"], "没有找到相关商品，换个关键词试试")

    def test_api_item_maps_no_results_to_friendly_error(self):
        adapter = TbkAdapter("k", "s", "1")
        with patch.object(TbkAdapter, "load", return_value=adapter), \
                patch.object(adapter, "item_info", side_effect=TbkNoResults("淘宝联盟返回错误：code=15 50001 无结果")):
            res = web.api_item({"id": ["1234567890"]})
        self.assertFalse(res["ok"])
        self.assertEqual(res["error"], "没有找到这个商品，请确认商品 ID 或链接正确，且该商品参与了淘宝客推广")

    def test_api_item_rejects_keyword_without_calling_api(self):
        adapter = TbkAdapter("k", "s", "1")
        with patch.object(TbkAdapter, "load", return_value=adapter), \
                patch.object(adapter, "item_info") as item_info:
            res = web.api_item({"id": ["手机壳"]})
        self.assertFalse(res["ok"])
        self.assertIn("关键词", res["error"])
        item_info.assert_not_called()

    def test_api_item_rejects_spaced_keyword_without_calling_api(self):
        adapter = TbkAdapter("k", "s", "1")
        with patch.object(TbkAdapter, "load", return_value=adapter), \
                patch.object(adapter, "item_info") as item_info:
            res = web.api_item({"id": ["降噪 耳机"]})
        self.assertFalse(res["ok"])
        item_info.assert_not_called()

    def test_api_item_accepts_numeric_id(self):
        with patch.object(TbkAdapter, "load", return_value=FakeItemTbk()):
            res = web.api_item({"id": ["1234567890"]})
        self.assertTrue(res["ok"])
        self.assertEqual(res["data"]["product"]["id"], "1234567890")


if __name__ == "__main__":
    unittest.main()
