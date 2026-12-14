# net.py
# 联盟接口共用的网络请求：超时自动重试 + 中文错误提示。
# 淘宝 / 京东适配器都走这里，避免一次 SSL 握手超时就整个查询失败。

import json
import socket
import ssl
import time
import urllib.error
import urllib.request


def describe_network_error(exc):
    """把底层网络异常翻译成用户看得懂的一句话。"""
    reason = getattr(exc, "reason", exc)
    if isinstance(reason, (TimeoutError, socket.timeout)) or "timed out" in str(reason):
        return "连接超时（多为网络或代理问题，不是密钥问题）"
    if isinstance(reason, ssl.SSLError):
        return "SSL 握手失败（多为网络或代理问题，不是密钥问题）"
    if isinstance(reason, socket.gaierror):
        return "域名解析失败，请检查网络"
    return str(reason)


def fetch_json(req, *, service, timeout=15, retries=2, sleep=time.sleep):
    """请求并解析 JSON；网络类错误和 5xx 自动重试，4xx 与坏 JSON 立即报错。"""
    last = None
    for attempt in range(retries + 1):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            if exc.code < 500:
                raise RuntimeError(f"{service}请求被拒绝：HTTP {exc.code}") from exc
            last = exc
        except ValueError as exc:
            raise RuntimeError(f"{service}返回的不是有效 JSON") from exc
        except (urllib.error.URLError, TimeoutError, socket.timeout, ssl.SSLError, ConnectionError) as exc:
            last = exc
        if attempt < retries:
            sleep(0.6 * 2 ** attempt)
    raise RuntimeError(f"{service}网络请求失败（已重试 {retries} 次）：{describe_network_error(last)}")
