"""Vercel 함수: GET /api/listings → 홈페이지에 보일 매물 (숨김 제외)"""
import os
import sys
from http.server import BaseHTTPRequestHandler

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _core  # noqa: E402
import _store  # noqa: E402


class handler(BaseHTTPRequestHandler):
    def do_GET(self):
        _core.send_json(self, 200, {"items": _store.load_public()}, "public, max-age=30, s-maxage=60")

    do_HEAD = do_GET
