# jd_adapter.py
# 砍价侠基础版 - 京东联盟 API 适配器
#
# 接口：京东联盟开放平台（union.jd.com/openplatform）
# 网关：https://router.jd.com/api
# 签名：secret + 按参数名排序的 k+v 拼接 + secret，MD5 大写
# 凭证：导购媒体（社交媒体推广）创建后自动生成的 appkey/secretkey
#
# ===== 权限边界（实测 2026-11-18，如实标注，不硬造）=====
# 个人「导购媒体」类型 appkey 只开通了基础权限包的一部分：
#   [可用] jd.union.open.goods.jingfen.query  京粉精选（按频道拉真实商品）-> 本适配器主通道
#   [403]  jd.union.open.goods.promotiongoodsinfo.query  按SKU查详情（需网站/APP 或更高等级）
#   [403]  jd.union.open.goods.query  关键词搜索（需 V2 等级：月3万单/3万UV，个人拿不到）
#   [2001701] jd.union.open.promotion.common.get  网站/APP 转链（导购媒体 siteId 不支持）
# 官方规则：网站/APP 类转链接口必须用对应媒体类型的 appkey；导购媒体用不了。
# 因此京东这环做到「精选真实商品 -> 比价 -> 买/等/换决策」，与淘宝 --tbk 对称。
# 关键词搜索、按链接查详情、转链拿佣金属路线图，需要网站/APP 资质或更高等级。

import hashlib
import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

from adapter import collect_products, identifier, mapping, read_config, records, text_value
from engine import read_number, read_price

GATEWAY = "https://router.jd.com/api"
CST = timezone(timedelta(hours=8))  # 京东网关按北京时间校验时间戳


class JdAdapter:
    """京东联盟 API 适配器（京粉精选真实商品）。"""

    def __init__(self, app_key, app_secret, union_id="", site_id="", position_id=""):
        self.app_key = app_key
        self.app_secret = app_secret
        self.union_id = str(union_id) if union_id else ""
        self.site_id = str(site_id) if site_id else ""
        self.position_id = str(position_id) if position_id else ""

    @classmethod
    def from_config(cls):
        """优先读取环境变量中的必填凭证，否则读取 config.json 的 jd 段。"""
        env = os.environ
        if env.get("JD_APP_KEY") and env.get("JD_APP_SECRET"):
            cfg = {
                "app_key": env.get("JD_APP_KEY", ""),
                "app_secret": env.get("JD_APP_SECRET", ""),
                "union_id": env.get("JD_UNION_ID", ""),
                "site_id": env.get("JD_SITE_ID", ""),
                "position_id": env.get("JD_POSITION_ID", ""),
            }
        else:
            cfg = read_config("jd")
        return cls(
            cfg.get("app_key", ""),
            cfg.get("app_secret", ""),
            cfg.get("union_id", ""),
            cfg.get("site_id", ""),
            cfg.get("position_id", ""),
        )

    @classmethod
    def load(cls):
        """与 TbkAdapter.load() 保持一致的加载入口。"""
        return cls.from_config()

    def configured(self):
        return bool(self.app_key and self.app_secret)

    # ---- 底层：签名 + 请求 ----
    def _sign(self, params):
        """京东签名：secret + 按参数名 ASCII 升序的 k+v 拼接 + secret，MD5 大写。"""
        items = sorted(params.items(), key=lambda x: x[0])
        raw = self.app_secret + "".join(f"{k}{v}" for k, v in items) + self.app_secret
        return hashlib.md5(raw.encode("utf-8")).hexdigest().upper()

    def _call(self, method, biz):
        params = {
            "app_key": self.app_key,
            "method": method,
            "format": "json",
            "v": "1.0",
            "sign_method": "md5",
            "timestamp": datetime.now(CST).strftime("%Y-%m-%d %H:%M:%S"),
            "param_json": json.dumps(biz, ensure_ascii=False, separators=(",", ":")),
        }
        params["sign"] = self._sign(params)
        url = GATEWAY + "?" + urllib.parse.urlencode(params)
        req = urllib.request.Request(url, headers={"User-Agent": "kanjiax/1.0"})
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except (urllib.error.URLError, TimeoutError, ValueError) as exc:
            raise RuntimeError(f"京东联盟请求失败：{exc}") from exc
        if not isinstance(data, dict):
            raise RuntimeError("京东联盟 API 返回结构异常")
        if "error_response" in data:
            er = mapping(data["error_response"])
            raise RuntimeError(
                f"京东联盟 API 错误：code={er.get('code')} zh_desc={er.get('zh_desc', '')} msg={er.get('en_desc', '')}"
            )
        resp_key = method.replace(".", "_") + "_response"
        payload = data.get(resp_key)
        if not isinstance(payload, dict):
            raise RuntimeError(f"京东联盟 API 返回结构异常：{list(data.keys())}")
        # 京东联盟把业务结果塞在 result 字符串里，这里统一解析
        result = payload.get("result")
        if isinstance(result, str):
            try:
                result = json.loads(result)
            except ValueError as exc:
                raise RuntimeError("京东联盟结果无法解析") from exc
        return result

    # ---- 业务：京粉精选（个人导购媒体可用通道）----
    def jingfen_select(self, elite_id=1, page_size=20, page_index=1):
        """按京粉精选频道拉真实京东商品。

        接口：jd.union.open.goods.jingfen.query（基础权限包内，实测可用）
        eliteId 常见频道：1=好券、2=京粉精选、3=更多；业务参数必须包在 goodsReq 里。
        返回：规整后的商品列表（字段口径对齐 adapter.py / engine.analyze_search_results）。
        """
        if not self.configured():
            raise RuntimeError("京东联盟未配置，请设置 JD_APP_KEY / JD_APP_SECRET")

        result = self._call(
            "jd.union.open.goods.jingfen.query",
            {"goodsReq": {"eliteId": int(elite_id), "pageIndex": int(page_index), "pageSize": int(page_size)}},
        )
        if not isinstance(result, dict):
            raise RuntimeError("京粉精选返回结构异常")
        if result.get("code") != 200:
            raise RuntimeError(f"京粉精选返回错误：code={result.get('code')} msg={result.get('message', '')}")

        return collect_products(result.get("data"), self._normalize, "京东联盟")

    def _normalize(self, it):
        """把京粉精选字段规整成砍价侠统一商品结构（+ 证据链用的真实扩展字段）。"""
        price_info = mapping(it.get("priceInfo"))
        price = read_price(price_info.get("price"))
        # 只使用接口明确提供的到手价，保留缺失状态。
        coupon_price = read_price(price_info.get("lowestCouponPrice")) or read_price(
            mapping(it.get("purchasePriceInfo")).get("purchasePrice")
        )

        # 优惠券明细（真实券面额 + 门槛）
        promotions = []
        coupon_quota = 0.0
        coupon_discount = 0.0
        for c in records(mapping(it.get("couponInfo")).get("couponList")):
            coupon = mapping(c)
            discount = read_number(coupon.get("discount")) or 0
            quota = read_number(coupon.get("quota")) or 0
            if discount > 0:
                promotions.append(f"满{quota:g}减{discount:g}元" if quota > 0 else f"减{discount:g}元")
                if discount > coupon_discount:
                    coupon_discount, coupon_quota = discount, quota

        # 主图
        img_info = mapping(it.get("imageInfo"))
        img_urls = (text_value(mapping(img).get("url")) for img in records(img_info.get("imageList")))
        pict = next(filter(None, img_urls), text_value(img_info.get("whiteImage")))

        # 推广落地页
        mat = text_value(it.get("materialUrl"))
        url = "https:" + mat if mat.startswith("//") else mat
        if url and not url.startswith(("http://", "https://")):
            url = "https://" + url

        comm = read_number(mapping(it.get("commissionInfo")).get("commissionShare"))
        shop = mapping(it.get("shopInfo"))
        tags = (text_value(mapping(tag).get("name")) for tag in records(it.get("skuTagList")))
        return {
            "id": identifier(it.get("skuId")) or identifier(it.get("itemId")) or identifier(it.get("spuid")),
            "name": text_value(it.get("skuName")),
            "platform": "京东",
            "price": price,
            "coupon_price": coupon_price,
            "commission_rate": comm,
            "volume": read_number(it.get("inOrderCount30Days")),
            "url": url,
            "pict_url": pict.replace("http://", "https://"),
            "promotions": promotions,
            # ==== 证据链用的真实扩展字段（全部来自接口，无编造）====
            "coupon_discount": coupon_discount,
            "coupon_quota": coupon_quota,
            "comments": read_number(it.get("comments")),
            "good_rate": read_number(it.get("goodCommentsShare")),
            "category_id": identifier(mapping(it.get("categoryInfo")).get("cid3")),
            "brand": text_value(it.get("brandName")),
            "shop": text_value(shop.get("shopName")),
            "shop_score": shop.get("userEvaluateScore") or "",
            "tags": list(filter(None, tags)),
            "elite_name": text_value(mapping(it.get("resourceInfo")).get("eliteName")),
        }


def extract_jd_sku(text):
    """从京东链接/纯数字里提取 SKU ID（保留工具，当前主模式用京粉精选不需要它）。"""
    raw = str(text).strip()
    if raw.isdigit():
        return raw
    match = re.search(r"item\.(?:m\.)?jd\.com/(?:product/)?(\d+)", raw)
    if match:
        return match.group(1)
    match = re.search(r"sku(?:Id|id)?[=:](\d+)", raw)
    if match:
        return match.group(1)
    match = re.search(r"(\d{6,})", raw)
    return match.group(1) if match else None
