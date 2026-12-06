# jd_adapter.py
# 京东联盟适配器（真实数据源），结构与 adapter.py 里的 TbkAdapter 保持一致：
# 输出同样的商品字段，决策引擎无需改动。
#
# 凭证只从环境变量或 config.json 的 "jd" 段读取，代码里不含任何真实密钥：
#   JD_APP_KEY / JD_APP_SECRET   必填
#   JD_UNION_ID / JD_SITE_ID / JD_POSITION_ID   生成推广链接时才会用到，先存着
#
# 注意：接口名、签名方式和返回字段是依据公开资料整理的，没有用你的账号实测过。
# 第一次请在本地运行 `python jd_adapter.py 保温杯`，如果报错或字段为空，
# 把（删除密钥和个人信息后的）返回内容发给我核对。
#
# 联盟接口不提供评论正文和历史价格；历史价需要自己定时采集后存库。
#
# 两种查询方式：
#   search(关键词)      需要联盟单独批准「关键词商品查询」权限，没有权限会报 403
#   item_info(链接/SKU) 普通联盟账号即可使用，可直接传京东商品链接

import hashlib
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

from adapter import (
    TbkAdapter,
    collect_products,
    identifier,
    mapping,
    read_config,
    records,
    text_value,
)
from engine import read_number, read_price

CST = timezone(timedelta(hours=8))  # 京东网关按北京时间校验时间戳，服务器是 UTC 也不会出错


def _checkout_price(price_info):
    """优先取券后最低价，其次取最低价；0 或缺失视为没有。"""
    for field in ("lowestCouponPrice", "lowestPrice"):
        value = read_price(price_info.get(field))
        if value is not None and value > 0:
            return value, field
    return None, ""


def _promotions(coupon_info):
    texts = []
    for coupon in records(mapping(coupon_info).get("couponList")):
        coupon = mapping(coupon)
        quota = read_number(coupon.get("quota"))
        discount = read_number(coupon.get("discount"))
        if quota is not None and discount is not None:
            texts.append(f"满{quota:g}减{discount:g}")
    return texts


def _category(category_info):
    """取最末级的非空品类名（三级 > 二级 > 一级），方便按末级品类筛选替代品。"""
    category_info = mapping(category_info)
    for field in ("cid3Name", "cid2Name", "cid1Name"):
        name = text_value(category_info.get(field))
        if name:
            return name
    return ""


def _first_image(image_info):
    images = records(mapping(image_info).get("imageList"))
    return text_value(mapping(images[0]).get("url")) if images else ""


def _normalize_url(value):
    url = text_value(value)
    if url.startswith("//"):
        return "https:" + url
    if url and "://" not in url:
        return "https://" + url
    return url


def _jd_product(item):
    price_info = mapping(item.get("priceInfo"))
    price = read_price(price_info.get("price"))
    checkout, price_source = _checkout_price(price_info)
    return {
        "id": identifier(item.get("skuId")),
        "name": text_value(item.get("skuName")),
        "platform": "京东",
        "price": price,
        "coupon_price": checkout,
        "price_source": price_source,
        # 京东的 commissionShare 本身就是百分数（如 20 表示 20%），与淘宝处理后的口径一致
        "commission_rate": read_number(mapping(item.get("commissionInfo")).get("commissionShare")),
        # 注意：京东给的是近 30 天订单数，淘宝给的是日推广销量，口径不同，
        # 跨平台直接比销量前，最好在引擎里先做归一化。
        "volume": read_number(item.get("inOrderCount30Days")),
        "url": _normalize_url(item.get("materialUrl")),
        "pict_url": _first_image(item.get("imageInfo")),
        "nick": text_value(mapping(item.get("shopInfo")).get("shopName")),
        "brand": text_value(item.get("brandName")),
        "category": _category(item.get("categoryInfo")),
        "promotions": _promotions(item.get("couponInfo")),
        # 京东额外提供的评价统计，可作为证据链的一部分
        "review_count": read_number(item.get("comments")),
        "good_rate": read_number(item.get("goodCommentsShare")),
    }


def _jd_sku_product(item):
    """jd.union.open.goods.promotiongoodsinfo.query（按 SKU 查询，不需要额外申请）的返回格式。

    这个接口不返回券后价和评价数据，只有标价、佣金比例和近 30 天引单量。
    字段名依据公开资料整理，未经真实账号验证。
    """
    category = ""
    for field in ("cid3Name", "cid2Name", "cidName"):
        category = text_value(item.get(field))
        if category:
            break
    return {
        "id": identifier(item.get("skuId")),
        "name": text_value(item.get("goodsName")),
        "platform": "京东",
        "price": read_price(item.get("unitPrice")),
        "coupon_price": None,
        "price_source": "",
        "commission_rate": read_number(item.get("commisionRatioPc")),  # 接口里的字段名就是这个拼写
        "volume": read_number(item.get("inOrderCount30Days")),
        "url": _normalize_url(item.get("materialUrl")),
        "pict_url": text_value(item.get("imgUrl")),
        "nick": "",
        "brand": "",
        "category": category,
        "promotions": [],
        "review_count": None,
        "good_rate": None,
    }


_SKU_PATTERNS = (
    r"item(?:\.m)?\.jd\.com/(?:product/)?(\d{5,})",
    r"[?&](?:sku|skuId|wareId)=(\d{5,})",
    r"jd\.com/[^\s?#]*?(\d{5,})\.html",
)


def parse_sku_id(text):
    """从京东商品链接或纯数字里取出 SKU ID；取不到返回 None。

    短链接（如 u.jd.com、3.cn）需要先跳转才能看到真实 SKU，这里不处理。
    """
    import re

    text = text_value(text) if isinstance(text, str) else str(text)
    if text.isdigit():
        return text
    for pattern in _SKU_PATTERNS:
        match = re.search(pattern, text)
        if match:
            return match.group(1)
    return None


def _jd_records(response, response_prefix):
    """解析京东响应。结果字段常常是一段 JSON 字符串，需要再解析一次。"""
    response = mapping(response)
    if "error_response" in response:
        error = mapping(response["error_response"])
        raise RuntimeError(
            f"京东联盟返回错误：code={error.get('code')} "
            f"{error.get('zh_desc') or error.get('en_desc') or ''}"
        )
    body = None
    for key, value in response.items():
        if key.startswith(response_prefix):
            body = mapping(value)
            break
    if body is None:
        raise RuntimeError("京东联盟响应结构异常")
    outer_code = body.get("code")
    if outer_code not in (None, "0", 0):
        raise RuntimeError(f"京东联盟返回错误：code={outer_code} {body.get('message') or body.get('msg') or ''}")
    result = body.get("queryResult", body.get("getResult", body.get("result")))
    if isinstance(result, str):
        try:
            result = json.loads(result)
        except ValueError as exc:
            raise RuntimeError("京东联盟结果无法解析") from exc
    result = mapping(result)
    inner_code = result.get("code")
    if inner_code is not None and str(inner_code) != "200":
        hint = "（当前联盟账号没有该接口的访问权限，需要先在京东联盟申请）" if str(inner_code) == "403" else ""
        raise RuntimeError(f"京东联盟返回错误：code={inner_code} {result.get('message') or ''}{hint}")
    return result.get("data")


class JdAdapter:
    """京东联盟官方 API 适配器。"""

    GATEWAY = "https://api.jd.com/routerjson"
    CACHE_SECONDS = 300  # 同一查询 5 分钟内走缓存，省调用额度

    def __init__(self, app_key=None, app_secret=None, union_id=None, site_id=None, position_id=None):
        self.app_key = app_key
        self.app_secret = app_secret
        self.union_id = str(union_id) if union_id else None
        self.site_id = str(site_id) if site_id else None
        self.position_id = str(position_id) if position_id else None
        self._cache = {}

    @classmethod
    def from_env(cls):
        return cls(
            app_key=os.environ.get("JD_APP_KEY"),
            app_secret=os.environ.get("JD_APP_SECRET"),
            union_id=os.environ.get("JD_UNION_ID"),
            site_id=os.environ.get("JD_SITE_ID"),
            position_id=os.environ.get("JD_POSITION_ID"),
        )

    @classmethod
    def from_config(cls, config_path=None):
        jd = read_config("jd", config_path)
        return cls(
            app_key=jd.get("app_key"),
            app_secret=jd.get("app_secret"),
            union_id=jd.get("union_id"),
            site_id=jd.get("site_id"),
            position_id=jd.get("position_id"),
        )

    @classmethod
    def load(cls):
        adapter = cls.from_env()
        return adapter if adapter.configured() else cls.from_config()

    def configured(self):
        return all([self.app_key, self.app_secret])

    def _sign(self, params):
        """京东签名：参数按名称排序，拼接「名称+值」，首尾加 secret，MD5 转大写。"""
        raw = self.app_secret + "".join(f"{k}{params[k]}" for k in sorted(params)) + self.app_secret
        return hashlib.md5(raw.encode("utf-8")).hexdigest().upper()

    def _call(self, method, biz_params):
        params = {
            "method": method,
            "app_key": self.app_key,
            "timestamp": datetime.now(CST).strftime("%Y-%m-%d %H:%M:%S"),
            "format": "json",
            "v": "1.0",
            "sign_method": "md5",
            "360buy_param_json": json.dumps(biz_params, ensure_ascii=False, separators=(",", ":")),
        }
        params["sign"] = self._sign(params)
        request = urllib.request.Request(
            self.GATEWAY,
            data=urllib.parse.urlencode(params).encode("utf-8"),
            headers={
                "User-Agent": "KanjiaX/1.0",
                "Content-Type": "application/x-www-form-urlencoded;charset=UTF-8",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=15) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except (urllib.error.URLError, TimeoutError, ValueError) as exc:
            # 统一成 RuntimeError，方便上层生成清晰的错误报告
            raise RuntimeError(f"京东联盟请求失败：{exc}") from exc

    def _cached(self, key, loader):
        now = time.monotonic()
        hit = self._cache.get(key)
        if hit and now - hit[0] < self.CACHE_SECONDS:
            return hit[1]
        value = loader()
        self._cache[key] = (now, value)
        return value

    def _require_config(self):
        if not self.configured():
            raise RuntimeError("京东联盟未配置，请设置 JD_APP_KEY / JD_APP_SECRET")

    def _query_goods(self, goods_req):
        data = self._call("jd.union.open.goods.query", {"goodsReqDTO": goods_req})
        items = _jd_records(data, "jd_union_open_goods_query")
        return collect_products(items, _jd_product, "京东联盟")

    def search(self, keyword, page_size=20):
        """关键词搜索京东商品，返回价格、券后价、佣金率、近 30 天订单数。

        接口：jd.union.open.goods.query（关键词商品查询）。
        这个接口在联盟里可能需要单独申请权限；没有权限时会返回权限相关错误。
        """
        self._require_config()
        page_size = max(1, min(int(page_size), 30))  # 单页上限以官方文档为准
        goods_req = {"keyword": keyword, "pageIndex": 1, "pageSize": page_size}
        return self._cached(("search", keyword, page_size), lambda: self._query_goods(goods_req))

    def item_info(self, sku_ids):
        """按 SKU ID 或商品链接查询商品（批量，最多 100 个）。

        接口：jd.union.open.goods.promotiongoodsinfo.query，普通联盟账号即可使用。
        可以直接传京东商品链接；解析不出 SKU 的项会被忽略。
        """
        self._require_config()
        if not isinstance(sku_ids, (list, tuple)):
            sku_ids = [sku_ids]
        ids = [sku for sku in (parse_sku_id(s) for s in sku_ids) if sku][:100]
        if not ids:
            raise RuntimeError("没有识别到有效的京东 SKU ID，请检查商品链接")
        biz = {"skuIds": ",".join(ids)}

        def load():
            data = self._call("jd.union.open.goods.promotiongoodsinfo.query", biz)
            items = _jd_records(data, "jd_union_open_goods_promotiongoodsinfo_query")
            return collect_products(items, _jd_sku_product, "京东联盟")

        return self._cached(("sku", tuple(ids)), load)


def get_live_adapters():
    """返回所有已配置好的真实适配器。

    一个都没配置时返回空列表，由调用方决定怎么办——
    如果要退回示例数据，务必在界面上明确标注「示例数据」，不要悄悄替换。
    """
    return [a for a in (TbkAdapter.load(), JdAdapter.load()) if a.configured()]


if __name__ == "__main__":
    import sys

    adapter = JdAdapter.load()
    print("京东已配置:", adapter.configured())
    if adapter.configured():
        if len(sys.argv) > 2 and sys.argv[1] == "sku":
            products = adapter.item_info(sys.argv[2:])
        else:
            products = adapter.search(sys.argv[1] if len(sys.argv) > 1 else "保温杯", 3)
        for product in products:
            print(product)
