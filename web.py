# web.py
# 砍价侠 KanjiaX - 本地网页应用（实时购物决策）
#
# 双击「启动砍价侠.bat」即可启动：自动起本地服务并打开浏览器，
# 在页面里实时查询淘宝 / 京东联盟真实数据，输出 买 / 等 / 换 决策。
#
# 用法：
#   python web.py               # 启动并自动打开浏览器（默认端口 8765）
#   python web.py --port 9000   # 指定端口
#   python web.py --no-browser  # 不自动打开浏览器
#
# 只依赖 Python 标准库，复用 adapter.py / jd_adapter.py / engine.py，
# 凭证从 config.json 读取（密钥只在后端，绝不暴露到页面）。

import json
import sys
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit, urlparse

from adapter import TbkAdapter
from engine import analyze_search_results, taobao_price_decision
from jd_adapter import JdAdapter

DEFAULT_PORT = 8765


def format_metric(value, prefix="", suffix=""):
    """数值显示：缺失显示「未知」。"""
    return "未知" if value is None else f"{prefix}{value:g}{suffix}"


def taobao_item_id(text):
    """从商品 ID 或淘宝/天猫链接里解析出 item_id（与 main.py 逻辑一致）。"""
    raw = text.strip()
    parsed = urlsplit(raw)
    if not parsed.scheme and not parsed.netloc and raw:
        return raw
    if parsed.scheme in {"http", "https"} and parsed.hostname in {
        "uland.taobao.com", "item.taobao.com", "detail.tmall.com", "detail.tmall.hk",
    }:
        item_id = parse_qs(parsed.query).get("id", [""])[0]
        if item_id:
            return item_id
    raise ValueError("请输入淘宝商品 ID 或带 id 参数的淘宝、天猫商品链接")


def api_status(query=None):
    """返回淘宝/京东凭证是否已配置（供前端提示可用能力）。"""
    return {
        "ok": True,
        "tbk": TbkAdapter.load().configured(),
        "jd": JdAdapter.from_config().configured(),
    }


def api_tbk(query):
    """淘宝关键词搜索 → 划算度排序推荐。"""
    keyword = (query.get("kw", [""])[0]).strip()
    if not keyword:
        return {"ok": False, "error": "请输入搜索关键词"}
    adapter = TbkAdapter.load()
    if not adapter.configured():
        return {"ok": False, "error": "淘宝联盟凭证未配置，请填写 config.json 的 tbk 段"}
    products = adapter.search(keyword, page_size=20)
    if not products:
        return {"ok": False, "error": "淘宝联盟未返回匹配商品"}
    result = analyze_search_results(keyword, products)
    result["skipped"] = getattr(products, "skipped", 0)
    return {"ok": True, "data": result}


def api_item(query):
    """淘宝单品详情 → 买 / 等 / 换 决策。"""
    raw_id = (query.get("id", [""])[0]).strip()
    if not raw_id:
        return {"ok": False, "error": "请输入淘宝商品 ID 或链接"}
    adapter = TbkAdapter.load()
    if not adapter.configured():
        return {"ok": False, "error": "淘宝联盟凭证未配置，请填写 config.json 的 tbk 段"}
    item_id = taobao_item_id(raw_id)
    products = adapter.item_info(item_id)
    if not products:
        return {"ok": False, "error": "淘宝联盟未返回此商品的推广数据"}
    product = products[0]
    decision = taobao_price_decision(product)
    return {"ok": True, "data": {"product": product, "decision": decision}}


def api_jd(query):
    """京东京粉精选 → 买 / 等 / 换 决策 + 证据链。"""
    try:
        elite = int((query.get("elite", ["1"])[0]) or "1")
    except ValueError:
        elite = 1
    adapter = JdAdapter.from_config()
    if not adapter.configured():
        return {"ok": False, "error": "京东联盟凭证未配置，请填写 config.json 的 jd 段"}
    products = adapter.jingfen_select(elite_id=elite, page_size=20)
    if not products:
        return {"ok": False, "error": "该频道暂无商品，可换一个频道试试"}
    label = f"京东京粉精选 · 频道 {elite}"
    result = analyze_search_results(label, products)
    result["skipped"] = getattr(products, "skipped", 0)
    ranked = result["ranked"]
    if not ranked:
        result["top"] = None
        result["decision"] = None
        result["evidence"] = []
        return {"ok": True, "data": result}

    top = ranked[0]
    tp = top["product"]
    discount = top["discount_pct"]
    good = tp.get("good_rate")
    orders = top["volume"]
    category_id = tp.get("category_id")
    similar = [
        c for c in ranked[1:]
        if category_id and c["product"].get("category_id") == category_id
        and c["id"] and top["id"] and c["id"] != top["id"]
        and (c["coupon_price"] or 0) < (top["coupon_price"] or 0)
    ]
    alternative = min(similar, key=lambda c: c["coupon_price"], default=None) if similar else None

    if discount >= 40 and good is not None and good >= 95 and orders:
        action = "买"
        reason = f"券后省 {discount:g}%，好评率 {good:g}%，近 30 天 {orders:g} 单，可考虑入手。"
    elif discount < 15 and alternative:
        action = "换"
        reason = f"当前价较标价低 {discount:g}%，有到手价更低的同品类候选。选购前请核对型号和规格。"
    else:
        action = "等"
        reason = f"当前价较标价低 {discount:g}%，近 30 天订单 {format_metric(orders)}，好评率 {format_metric(good, suffix='%')}，可继续观察。"

    evidence = [
        f"价格：标价 ¥{top['price']:g} → 到手价 ¥{top['coupon_price']:g}（较标价低 {discount:g}%）",
        f"口碑：评论数 {format_metric(tp.get('comments'))}，好评率 {format_metric(good, suffix='%')}",
        f"近 30 天订单：{format_metric(orders)}",
    ]
    promotions = tp.get("promotions") or []
    if promotions:
        evidence.append("接口列出的优惠券（可用性与叠加条件以结算页为准）：" + "、".join(promotions))
    if alternative:
        evidence.append(f"同品类较低价候选：{alternative['name'][:32]}，到手价 ¥{alternative['coupon_price']:g}，请核对规格。")

    result["top"] = top
    result["decision"] = {"action": action, "reason": reason}
    result["evidence"] = evidence
    return {"ok": True, "data": result}


ROUTES = {
    "/api/status": api_status,
    "/api/tbk": api_tbk,
    "/api/item": api_item,
    "/api/jd": api_jd,
}


class Handler(BaseHTTPRequestHandler):
    """本地 HTTP 服务：返回前端页面 + 提供数据查询接口。"""

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path
        query = parse_qs(parsed.query)
        if path in ("/", "/index.html"):
            self._serve_html("index.html")
            return
        if path in ("/live", "/web.html"):
            self._serve_html("web.html")
            return
        handler = ROUTES.get(path)
        if handler is None:
            self._json({"ok": False, "error": "未知接口"}, status=404)
            return
        try:
            self._json(handler(query))
        except Exception as error:  # 网络 / 接口异常，转成友好 JSON 返回给前端
            self._json({"ok": False, "error": str(error)}, status=500)

    def _json(self, payload, status=200):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _serve_html(self, filename):
        page = Path(__file__).with_name(filename).read_text(encoding="utf-8")
        if filename == "index.html":
            page = page.replace("<body>", "<body data-local-api>", 1)
        body = page.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        """静默访问日志，避免刷屏。"""
        pass


def main(argv=None):
    args = list(sys.argv[1:] if argv is None else argv)
    port = DEFAULT_PORT
    open_browser = True
    if "--port" in args:
        port = int(args[args.index("--port") + 1])
    if "--no-browser" in args:
        open_browser = False

    server = HTTPServer(("127.0.0.1", port), Handler)
    url = f"http://127.0.0.1:{port}"
    print("=" * 52)
    print(f"砍价侠已启动：{url}")
    print("关闭本窗口或按 Ctrl+C 停止。")
    print("=" * 52)
    if open_browser:
        webbrowser.open(url + "/live")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
