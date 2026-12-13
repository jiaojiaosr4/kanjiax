"""Vercel Python Serverless API 公共辅助工具。"""

import json
import sys
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from urllib.parse import parse_qs, urlparse

ROOT = str(Path(__file__).resolve().parents[1])
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)


def make_handler(fn):
    """把 web.py 中的查询函数包装为 Vercel Python Handler。"""

    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            query = parse_qs(urlparse(self.path).query)
            try:
                payload = fn(query)
                status = 200
            except ValueError as error:
                payload = {"ok": False, "error": str(error)}
                status = 400
            except Exception as error:
                payload = {"ok": False, "error": str(error)}
                status = 500
            self._send_json(payload, status)

        def _send_json(self, payload, status=200):
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    return _Handler
