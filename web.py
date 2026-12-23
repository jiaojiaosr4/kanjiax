# web.py
# 砍价侠 KanjiaX - 本地网页应用（实时购物决策）
#
# 双击「启动砍价侠.bat」即可启动：自动起本地服务并打开浏览器，
# 在页面里实时查询淘宝 / 京东联盟真实数据，输出 买 / 等 / 换 决策，
# 并支持管理 watchlist.json 每日采集清单与一键采集。
#
# 用法：
#   python web.py               # 启动并自动打开浏览器（默认端口 8765）
#   python web.py --port 9000   # 指定端口
#   python web.py --no-browser  # 不自动打开浏览器
#
# 只依赖 Python 标准库，复用 adapter.py / jd_adapter.py / engine.py / collect_prices.py，
# 凭证从 config.json 读取（密钥只在后端，绝不暴露到页面）。

import json
import os
import re
import sys
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit, urlparse

from adapter import TbkAdapter, TbkNoResults
from collect_prices import collect as collect_watchlist_prices, load_watchlist
from engine import (analyze_search_results, apply_reference_history, jd_elite_decision,
                    taobao_price_decision)
from jd_adapter import JdAdapter
from price_history import reference_history, write_json_atomic

DEFAULT_PORT = 8765
MAX_BODY_BYTES = 1024 * 1024
BASE_DIR = Path(__file__).resolve().parent
WATCHLIST_PATH = BASE_DIR / "watchlist.json"
PRICE_DB_PATH = BASE_DIR / "price_history.sqlite3"
HISTORY_DIR = BASE_DIR / "history"
WATCHLIST_LOCK = threading.Lock()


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


def _looks_like_item_id(text):
    """判断输入是否像商品 ID（纯数字或联盟动态长 ID），关键词或其它文本返回 False。"""
    raw = str(text or "").strip()
    if not raw:
        return False
    if re.fullmatch(r"\d{6,}", raw):
        return True
    if re.fullmatch(r"[A-Za-z0-9_]{20,}-[A-Za-z0-9_-]{12,}", raw):
        return True
    return False


def _save_watchlist(entries, path=None):
    write_json_atomic(Path(path or WATCHLIST_PATH), entries)


def _read_watchlist(path=None):
    target = Path(path or WATCHLIST_PATH)
    if not target.is_file():
        return []
    return load_watchlist(target)


def api_status(query=None):
    """返回淘宝/京东凭证是否已配置（供前端提示可用能力）。"""
    return {
        "ok": True,
        "tbk": TbkAdapter.load().configured(),
        "jd": JdAdapter.load().configured(),
    }


def api_tbk(query):
    """淘宝关键词搜索 → 划算度排序推荐。"""
    keyword = (query.get("kw", [""])[0]).strip()
    if not keyword:
        return {"ok": False, "error": "请输入搜索关键词"}
    adapter = TbkAdapter.load()
    if not adapter.configured():
        return {"ok": False, "error": "淘宝联盟凭证未配置，请填写 config.json 的 tbk 段"}
    try:
        products = adapter.search(keyword, page_size=20)
    except TbkNoResults:
        return {"ok": False, "error": "没有找到相关商品，换个关键词试试"}
    if not products:
        return {"ok": False, "error": "淘宝联盟未返回匹配商品"}
    result = analyze_search_results(keyword, products, filter_relevance=True)
    result["skipped"] = getattr(products, "skipped", 0)
    return {"ok": True, "data": result}


def api_item(query):
    """淘宝单品详情 → 买 / 等 / 换 决策。"""
    raw_id = (query.get("id", [""])[0]).strip()
    if not raw_id:
        return {"ok": False, "error": "请输入淘宝商品 ID 或淘宝/天猫商品链接"}
    try:
        item_id = taobao_item_id(raw_id)
    except ValueError:
        return {"ok": False, "error": "请输入淘宝商品 ID 或带 id 参数的淘宝/天猫商品链接"}
    if not raw_id.lower().startswith(("http://", "https://")) and not _looks_like_item_id(item_id):
        return {"ok": False, "error": f"「{raw_id}」看起来是关键词，不是商品 ID 或链接。单品查询请输入淘宝商品 ID 或淘宝/天猫链接，搜索关键词请用「淘宝搜索」"}
    adapter = TbkAdapter.load()
    if not adapter.configured():
        return {"ok": False, "error": "淘宝联盟凭证未配置，请填写 config.json 的 tbk 段"}
    try:
        products = adapter.item_info(item_id)
    except TbkNoResults:
        return {"ok": False, "error": "没有找到这个商品，请确认商品 ID 或链接正确，且该商品参与了淘宝客推广"}
    if not products:
        return {"ok": False, "error": "淘宝联盟未返回此商品的推广数据"}
    product = products[0]
    history = reference_history(HISTORY_DIR, product.get("id") or item_id,
                                response_id=product.get("response_id"))
    decision = apply_reference_history(
        taobao_price_decision(product), history, product.get("coupon_price"))
    return {"ok": True, "data": {"product": product, "decision": decision,
                                 "reference_history": history}}


def api_jd(query):
    """京东京粉精选 → 买 / 等 / 换 决策 + 证据链。"""
    try:
        elite = int((query.get("elite", ["1"])[0]) or "1")
    except ValueError:
        elite = 1
    if elite < 1:
        elite = 1
    adapter = JdAdapter.load()
    if not adapter.configured():
        return {"ok": False, "error": "京东联盟凭证未配置，请填写 config.json 的 jd 段"}
    products = adapter.jingfen_select(elite_id=elite, page_size=20)
    if not products:
        return {"ok": False, "error": "该频道暂无商品，可换一个频道试试"}
    label = f"京东京粉精选 · 频道 {elite}"
    result = analyze_search_results(label, products)
    result["skipped"] = getattr(products, "skipped", 0)
    jd_decision = jd_elite_decision(result["ranked"])
    if not jd_decision:
        result["top"] = None
        result["decision"] = None
        result["evidence"] = []
        return {"ok": True, "data": result}

    result["top"] = jd_decision["top"]
    result["decision"] = jd_decision["decision"]
    result["evidence"] = jd_decision["evidence"]
    return {"ok": True, "data": result}


def api_watchlist(query=None):
    """查看 watchlist.json 每日采集清单。"""
    entries = _read_watchlist()
    return {"ok": True, "data": {"items": entries}}


def _write_watchlist_entry(payload, *, update):
    if not isinstance(payload, dict):
        return {"ok": False, "error": "请求格式错误"}
    raw_id = str(payload.get("item_id") or "").strip()
    if not raw_id:
        return {"ok": False, "error": "请输入淘宝商品 ID 或链接"}
    item_id = taobao_item_id(raw_id)
    name = str(payload.get("name") or "").strip()
    specification = str(payload.get("specification") or "").strip()
    eligibility = str(payload.get("eligibility") or "").strip()
    if bool(specification) != bool(eligibility):
        return {"ok": False, "error": "规格与优惠条件必须同时填写或同时留空"}

    entry = {
        "item_id": item_id,
        "name": name,
        "specification": specification,
        "eligibility": eligibility,
    }
    with WATCHLIST_LOCK:
        entries = _read_watchlist()
        index = next((i for i, row in enumerate(entries) if row["item_id"] == item_id), None)
        if update:
            if index is None:
                return {"ok": False, "error": "商品已被移除，请刷新清单"}
            entries[index] = entry
        else:
            if index is not None:
                return {"ok": False, "error": f"商品 {item_id} 已在采集清单中"}
            entries.append(entry)
        _save_watchlist(entries)
    return {"ok": True, "data": {"items": entries}}


def api_watchlist_add(payload):
    return _write_watchlist_entry(payload, update=False)


def api_watchlist_update(payload):
    return _write_watchlist_entry(payload, update=True)


def api_watchlist_delete(payload):
    """从 watchlist.json 移除指定商品。"""
    if not isinstance(payload, dict):
        return {"ok": False, "error": "请求格式错误"}
    item_id = str(payload.get("item_id") or "").strip()
    if not item_id:
        return {"ok": False, "error": "缺少要删除的商品 ID"}
    with WATCHLIST_LOCK:
        entries = _read_watchlist()
        remaining = [entry for entry in entries if entry["item_id"] != item_id]
        if len(remaining) == len(entries):
            return {"ok": False, "error": f"清单中未找到商品 {item_id}"}
        _save_watchlist(remaining)
    return {"ok": True, "data": {"items": remaining}}


def api_watchlist_collect(payload=None):
    """一键触发 watchlist.json 内全部商品的价格采集。"""
    entries = _read_watchlist()
    if not entries:
        return {"ok": False, "error": "采集清单为空，请先添加商品"}
    adapter = TbkAdapter.load()
    if not adapter.configured():
        return {"ok": False, "error": "淘宝联盟凭证未配置，请填写 config.json 的 tbk 段"}
    results = collect_watchlist_prices(entries, adapter, str(PRICE_DB_PATH))
    succeeded = sum(1 for item in results if item["ok"])
    failed = len(results) - succeeded
    return {
        "ok": succeeded > 0,
        "error": "" if succeeded else "全部商品采集失败，请查看各商品的失败原因",
        "data": {
            "total": len(results),
            "succeeded": succeeded,
            "failed": failed,
            "results": results,
        },
    }


def api_health(query=None):
    """健康检查端点（供 Render 等托管平台探活）。"""
    return {"ok": True}


class TTLCache:
    """线程安全的简易内存缓存：同一查询短时间内不重复消耗联盟接口额度。"""

    def __init__(self, ttl=600, max_items=200):
        self.ttl, self.max_items, self._data = ttl, max_items, {}
        self._lock = threading.Lock()

    def get(self, key):
        with self._lock:
            hit = self._data.get(key)
            if hit and hit[0] > time.time():
                return hit[1]
            self._data.pop(key, None)
        return None

    def set(self, key, value):
        with self._lock:
            if len(self._data) >= self.max_items:
                self._data.pop(next(iter(self._data)))
            self._data[key] = (time.time() + self.ttl, value)


class RateLimiter:
    """按 IP 的滑动窗口限流，保护公网站点的联盟接口额度。"""

    def __init__(self, limit=20, window=60):
        self.limit, self.window, self._hits = limit, window, {}
        self._lock = threading.Lock()

    def allow(self, ip):
        now = time.time()
        with self._lock:
            hits = [t for t in self._hits.get(ip, []) if now - t < self.window]
            if len(hits) >= self.limit:
                self._hits[ip] = hits
                return False
            hits.append(now)
            self._hits[ip] = hits
            return True


CACHE = TTLCache()
LIMITER = RateLimiter()
LIVE_PATHS = {"/api/tbk", "/api/item", "/api/jd"}


def read_only():
    """公网部署时设 KANJIAX_READONLY=1，禁止匿名访客改清单、触发采集。"""
    return os.environ.get("KANJIAX_READONLY") == "1"


GET_ROUTES = {
    "/healthz": api_health,
    "/api/status": api_status,
    "/api/tbk": api_tbk,
    "/api/item": api_item,
    "/api/jd": api_jd,
    "/api/watchlist": api_watchlist,
}

POST_ROUTES = {
    "/api/watchlist/add": api_watchlist_add,
    "/api/watchlist/update": api_watchlist_update,
    "/api/watchlist/delete": api_watchlist_delete,
    "/api/watchlist/collect": api_watchlist_collect,
}


class Handler(BaseHTTPRequestHandler):
    """本地 HTTP 服务：返回前端页面 + 提供数据查询与清单管理接口。"""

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
        handler = GET_ROUTES.get(path)
        if handler is None:
            self._json({"ok": False, "error": "未知接口"}, status=404)
            return
        if path in LIVE_PATHS:
            ip = (self.headers.get("X-Forwarded-For") or self.client_address[0]).split(",")[0].strip()
            if not LIMITER.allow(ip):
                self._json({"ok": False, "error": "查询太频繁，请一分钟后再试"}, status=429)
                return
            cache_key = (path, tuple(sorted((k, tuple(v)) for k, v in query.items())))
            cached = CACHE.get(cache_key)
            if cached is not None:
                self._json(cached)
                return
        try:
            result = handler(query)
        except Exception as error:  # 网络 / 接口异常，转成友好 JSON 返回给前端
            self._json({"ok": False, "error": str(error)}, status=500)
            return
        if path in LIVE_PATHS and isinstance(result, dict) and result.get("ok"):
            CACHE.set(cache_key, result)
        self._json(result)

    def do_POST(self):
        parsed = urlparse(self.path)
        handler = POST_ROUTES.get(parsed.path)
        if handler is None:
            self._json({"ok": False, "error": "未知接口"}, status=404)
            return
        if read_only():
            self._json({"ok": False, "error": "线上演示站为只读模式，清单管理请在本地运行"}, status=403)
            return
        try:
            length = int(self.headers.get("Content-Length") or "0")
        except ValueError:
            self._json({"ok": False, "error": "无效的请求长度"}, status=400)
            return
        if length > MAX_BODY_BYTES:
            self._json({"ok": False, "error": "请求内容过大"}, status=413)
            return
        raw = self.rfile.read(length) if length > 0 else b"{}"
        try:
            payload = json.loads(raw.decode("utf-8")) if raw else {}
        except ValueError:
            self._json({"ok": False, "error": "请求体必须是合法 JSON"}, status=400)
            return
        try:
            self._json(handler(payload))
        except ValueError as error:
            self._json({"ok": False, "error": str(error)}, status=400)
        except Exception as error:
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


def parse_server_args(argv=None):
    args = list(sys.argv[1:] if argv is None else argv)
    host = os.environ.get("HOST", "127.0.0.1")
    port = int(os.environ.get("PORT", str(DEFAULT_PORT)))
    open_browser = True
    if "--host" in args:
        host = args[args.index("--host") + 1]
    if "--port" in args:
        port = int(args[args.index("--port") + 1])
    if "--no-browser" in args:
        open_browser = False
    return host, port, open_browser


def main(argv=None):
    host, port, open_browser = parse_server_args(argv)

    server = ThreadingHTTPServer((host, port), Handler)
    display_host = "127.0.0.1" if host == "0.0.0.0" else host
    url = f"http://{display_host}:{port}"
    print("=" * 52)
    print(f"砍价侠已启动：{url}（监听 {host}:{port}）")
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
