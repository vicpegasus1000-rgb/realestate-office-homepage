"""Vercel 함수: GET /api/board → 공지·공개된 손님 글 / POST /api/board → 손님 글 쓰기·지우기"""
import os
import sys
from http.server import BaseHTTPRequestHandler

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _board  # noqa: E402
import _core  # noqa: E402


class handler(BaseHTTPRequestHandler):
    def do_GET(self):
        _core.send_json(self, 200, _board.get_public(), "public, max-age=0, s-maxage=15")

    do_HEAD = do_GET

    def do_POST(self):
        ip = _core.client_ip(self.headers, self.client_address[0] if self.client_address else "")
        code, obj = _board.handle_public_post(self.headers, self.rfile.read, ip)
        _core.send_json(self, code, obj)
