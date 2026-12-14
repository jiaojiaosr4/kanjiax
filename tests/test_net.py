import io
import ssl
import unittest
import urllib.error
from unittest.mock import patch

import net
import web


class FakeResp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class FetchJsonTests(unittest.TestCase):
    def test_retries_then_succeeds(self):
        calls = [urllib.error.URLError(ssl.SSLError("handshake timed out")), FakeResp(b'{"ok": 1}')]

        def fake(req, timeout):
            r = calls.pop(0)
            if isinstance(r, Exception):
                raise r
            return r

        with patch("urllib.request.urlopen", fake):
            self.assertEqual(net.fetch_json("u", service="淘宝联盟", sleep=lambda s: None), {"ok": 1})

    def test_gives_friendly_error_after_retries(self):
        def fake(req, timeout):
            raise urllib.error.URLError(TimeoutError("timed out"))

        with patch("urllib.request.urlopen", fake):
            with self.assertRaisesRegex(RuntimeError, "已重试 2 次.*不是密钥问题"):
                net.fetch_json("u", service="淘宝联盟", sleep=lambda s: None)

    def test_4xx_not_retried(self):
        n = []

        def fake(req, timeout):
            n.append(1)
            raise urllib.error.HTTPError("u", 403, "no", {}, None)

        with patch("urllib.request.urlopen", fake):
            with self.assertRaisesRegex(RuntimeError, "HTTP 403"):
                net.fetch_json("u", service="京东联盟", sleep=lambda s: None)
        self.assertEqual(len(n), 1)


class CacheLimiterTests(unittest.TestCase):
    def test_cache_expires(self):
        c = web.TTLCache(ttl=-1)
        c.set("k", 1)
        self.assertIsNone(c.get("k"))
        c = web.TTLCache(ttl=60)
        c.set("k", 1)
        self.assertEqual(c.get("k"), 1)

    def test_rate_limit(self):
        lim = web.RateLimiter(limit=2, window=60)
        self.assertTrue(lim.allow("a"))
        self.assertTrue(lim.allow("a"))
        self.assertFalse(lim.allow("a"))
        self.assertTrue(lim.allow("b"))


if __name__ == "__main__":
    unittest.main()
