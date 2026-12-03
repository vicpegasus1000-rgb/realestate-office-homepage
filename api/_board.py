"""게시판: 공지(사장님만) + 손님 게시판(승인 후 공개). 로컬 server.py 와 Vercel 함수(api/board.py, api/admin.py)가 같이 씀.

저장 위치
- 공지: 매물과 같음. 내 PC api/_notices.json, Vercel 은 GitHub 저장소의 같은 파일 (커밋 → 자동 재배포)
- 손님 글: Vercel 은 Upstash Redis (Vercel Storage 에서 연결하면 KV_REST_API_URL / KV_REST_API_TOKEN 이 자동으로 들어옴)
          내 PC 는 api/_posts.json (개인정보라 깃·Vercel 에 안 올림)
"""
import hashlib
import hmac
import json
import os
import re
import secrets
import threading
import time
import urllib.error
import urllib.request
from collections import defaultdict, deque
from pathlib import Path

import _core
import _store

NOTICE_FILE = Path(__file__).with_name("_notices.json")
NOTICE_PATH_IN_REPO = "api/_notices.json"
POST_FILE = Path(__file__).with_name("_posts.json")
NOTICE_CATS = ("안내", "시장 소식")
MAX_NOTICES = 300

def _env_suffix(*suffixes):
    """Vercel 이 Redis 키 이름 앞에 저장소 이름을 붙이기도 해서(예: REDIS_X_KV_REST_API_URL) 끝부분으로 찾음"""
    for suf in suffixes:
        if os.environ.get(suf):
            return os.environ[suf]
    for k, v in sorted(os.environ.items()):
        if v and any(k.endswith("_" + suf) for suf in suffixes):
            return v
    return ""


REDIS_URL = _env_suffix("KV_REST_API_URL", "UPSTASH_REDIS_REST_URL").rstrip("/")
REDIS_TOKEN = _env_suffix("KV_REST_API_TOKEN", "UPSTASH_REDIS_REST_TOKEN")
if REDIS_URL and not REDIS_URL.startswith("https://"):
    REDIS_URL = ""  # 열쇠가 평문으로 나가지 않게 https 만
POSTS_KEY, SEQ_KEY = "board:posts", "board:seq"

LIMITS = {"name": 20, "title": 60, "body": 2000}
PW_MIN, PW_MAX = 4, 30
MAX_PENDING, MAX_POSTS = 50, 1000
WRITE_N, DEL_N, RATE_SEC = 3, 10, 600
STATUSES = {"pending", "public", "hidden"}

_file_lock = threading.Lock()
_hits = defaultdict(deque)


def posts_ready():
    return bool(REDIS_URL and REDIS_TOKEN) or bool(REDIS_TCP) or not _store.ON_VERCEL


# ── 손님 글 저장소 (Redis / 파일) ─────────────────────────
# Vercel Storage 의 Redis(REDIS_URL = redis:// 또는 rediss://) 직접 연결 — 기본 파이썬 socket 으로 최소 구현
REDIS_TCP = "" if (REDIS_URL and REDIS_TOKEN) else _env_suffix("REDIS_URL")
if REDIS_TCP and not REDIS_TCP.startswith(("redis://", "rediss://")):
    REDIS_TCP = ""


def _resp_read(f):
    line = f.readline()
    if not line:
        raise OSError("closed")
    kind, rest = line[:1], line[1:-2].decode("utf-8", "replace")
    if kind == b"+":
        return rest
    if kind == b"-":
        raise ValueError(rest[:80])
    if kind == b":":
        return int(rest)
    if kind == b"$":
        n = int(rest)
        if n < 0:
            return None
        data = f.read(n + 2)[:-2]
        return data.decode("utf-8", "replace")
    if kind == b"*":
        n = int(rest)
        return None if n < 0 else [_resp_read(f) for _ in range(n)]
    raise ValueError("bad reply")


def _redis_tcp(*cmd):
    import socket
    import ssl
    from urllib.parse import urlsplit, unquote
    u = urlsplit(REDIS_TCP)
    def pack(args):
        crlf = bytes([13, 10])
        out = [b"*" + str(len(args)).encode() + crlf]
        for a in args:
            v = str(a).encode()
            out.append(b"$" + str(len(v)).encode() + crlf + v + crlf)
        return b"".join(out)
    try:
        sock = socket.create_connection((u.hostname, u.port or 6379), timeout=8)
        if u.scheme == "rediss":
            sock = ssl.create_default_context().wrap_socket(sock, server_hostname=u.hostname)
        with sock:
            f = sock.makefile("rb")
            if u.password:
                sock.sendall(pack(["AUTH", unquote(u.username or "default"), unquote(u.password)]))
                _resp_read(f)
            sock.sendall(pack(cmd))
            return _resp_read(f)
    except (OSError, ValueError) as e:  # 비밀번호가 로그에 찍히지 않게 종류만
        print("[오류] 게시판 저장소 연결 실패:", type(e).__name__, flush=True)
        raise RuntimeError("게시판 저장소에 연결하지 못했습니다. 잠시 뒤 다시 해 주세요.")


def _redis(*cmd):
    if REDIS_TCP:
        return _redis_tcp(*cmd)
    req = urllib.request.Request(REDIS_URL, method="POST", data=json.dumps([str(c) for c in cmd]).encode(),
                                 headers={"Authorization": "Bearer " + REDIS_TOKEN, "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=8) as r:
            out = json.loads(r.read().decode() or "{}")
    except (urllib.error.URLError, ValueError, OSError) as e:  # 열쇠가 로그에 찍히지 않게 종류만
        print("[오류] 게시판 저장소 연결 실패:", type(e).__name__, flush=True)
        raise RuntimeError("게시판 저장소에 연결하지 못했습니다. 잠시 뒤 다시 해 주세요.")
    if "error" in out:
        print("[오류] 게시판 저장소:", str(out["error"])[:80], flush=True)
        raise RuntimeError("게시판 저장소 오류입니다. 잠시 뒤 다시 해 주세요.")
    return out.get("result")


def _file_all():
    try:
        d = json.loads(POST_FILE.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _file_write(d):
    tmp = POST_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(d, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(POST_FILE)


def all_posts():
    """{id: 글} 전체 (승인 대기 포함)"""
    if _store.ON_VERCEL:
        if not posts_ready():
            return {}
        raw = _redis("HGETALL", POSTS_KEY) or []
        pairs = zip(raw[0::2], raw[1::2])
    else:
        pairs = _file_all().get("posts", {}).items()
    out = {}
    for k, v in pairs:
        try:
            p = json.loads(v) if isinstance(v, str) else v
            out[int(k)] = p
        except (ValueError, TypeError):
            continue
    return out


def _put(post):
    if _store.ON_VERCEL:
        _redis("HSET", POSTS_KEY, post["id"], json.dumps(post, ensure_ascii=False))
        return
    with _file_lock:
        d = _file_all()
        d.setdefault("posts", {})[str(post["id"])] = post
        _file_write(d)


def _remove(pid):
    if _store.ON_VERCEL:
        _redis("HDEL", POSTS_KEY, pid)
        return
    with _file_lock:
        d = _file_all()
        d.get("posts", {}).pop(str(pid), None)
        _file_write(d)


def _next_id():
    if _store.ON_VERCEL:
        return int(_redis("INCR", SEQ_KEY))
    with _file_lock:
        d = _file_all()
        d["seq"] = int(d.get("seq") or 0) + 1
        _file_write(d)
        return d["seq"]


def _too_many(ip, kind, n):
    """같은 IP 10분에 n 번까지. Vercel 은 Redis 로 셈 (함수가 여러 개라도 같이 셈)"""
    key = kind + ":" + hashlib.sha256(_store._ip_key(ip).encode()).hexdigest()[:16]
    if _store.ON_VERCEL and posts_ready():
        c = int(_redis("INCR", "board:rl:" + key))
        if c == 1:
            _redis("EXPIRE", "board:rl:" + key, RATE_SEC)
        return c > n
    now = time.time()
    q = _hits[key]
    while q and now - q[0] > RATE_SEC:
        q.popleft()
    if len(q) >= n:
        return True
    q.append(now)
    return False


# ── 도움 함수 ────────────────────────────────────────────
def _clean(s, n, multiline=False):
    s = str(s or "")
    s = re.sub(r"[\x00-\x09\x0b-\x1f\x7f]" if multiline else r"[\x00-\x1f\x7f]", " " if not multiline else "", s)
    s = s.replace("\r", "").strip()
    return s[:n] if len(s) <= n else None


def _hash_pw(pw, salt=None):
    salt = salt or secrets.token_hex(8)
    return salt + "$" + hashlib.pbkdf2_hmac("sha256", pw.encode(), salt.encode(), 60_000).hex()


def _check_pw(pw, stored):
    try:
        salt, _h = stored.split("$", 1)
    except (AttributeError, ValueError):
        return False
    return hmac.compare_digest(_hash_pw(pw, salt), stored)


def mask(name):
    name = str(name or "")
    if len(name) <= 1:
        return name + "○"
    return name[0] + "○" * min(len(name) - 1, 3)


def _now():
    t = _core.kst()
    return time.strftime("%Y-%m-%d %H:%M", t)


def public_post(p):
    out = {"id": p["id"], "name": mask(p.get("name")), "title": p.get("title", ""), "body": p.get("body", ""),
           "date": p.get("date", "")[:10]}
    if p.get("reply"):
        out["reply"] = p["reply"]
    return out


def admin_post(p):
    return {k: p.get(k) for k in ("id", "name", "title", "body", "date", "status", "reply", "reply_at")}


# ── 공지 ─────────────────────────────────────────────────
def load_notices_public():
    items = _store._read_file(NOTICE_FILE)
    return sorted(items, key=lambda x: (not x.get("pin"), -(x.get("id") or 0)))


def _validate_notice(raw, used_ids):
    if not isinstance(raw, dict):
        raise ValueError("잘못된 공지입니다.")
    title = _clean(raw.get("title"), 80)
    body = _clean(raw.get("body"), 3000, multiline=True)
    if title is None or body is None:
        raise ValueError("제목은 80자, 내용은 3000자까지입니다.")
    if not title:
        raise ValueError("공지 제목을 적어 주세요.")
    try:
        nid = int(raw.get("id") or 0)
    except (TypeError, ValueError):
        nid = 0
    return {"id": nid, "title": title, "body": body,
            "cat": raw.get("cat") if raw.get("cat") in NOTICE_CATS else NOTICE_CATS[0], "pin": bool(raw.get("pin"))}


# ── 홈페이지 요청 (/api/board) ───────────────────────────
def get_public():
    posts, ready = [], posts_ready()
    if ready:
        try:
            posts = sorted((p for p in all_posts().values() if p.get("status") == "public"), key=lambda p: -p["id"])
        except RuntimeError:
            ready = False
    return {"notices": load_notices_public(), "posts": [public_post(p) for p in posts], "ready": ready}


def handle_public_post(headers, read_body, ip):
    """POST /api/board {action: write | delete}"""
    if "application/json" not in (headers.get("Content-Type") or ""):
        return 415, {"error": "잘못된 요청입니다."}
    origin = headers.get("Origin")
    host = headers.get("X-Forwarded-Host") or headers.get("Host")
    if origin and origin.split("//", 1)[-1] != host:
        return 403, {"error": "허용되지 않은 요청입니다."}
    try:
        n = int(headers.get("Content-Length") or 0)
    except ValueError:
        n = -1
    if n <= 0 or n > 12_000:
        return 413, {"error": "글이 너무 깁니다."}
    try:
        data = json.loads(read_body(n).decode("utf-8"))
        assert isinstance(data, dict)
    except Exception:
        return 400, {"error": "잘못된 요청입니다."}
    if not posts_ready():
        return 503, {"error": "손님 게시판을 준비하고 있습니다. 상담 신청이나 전화를 이용해 주세요."}
    try:
        if data.get("action") == "write":
            return _write(data, ip)
        if data.get("action") == "delete":
            return _delete_own(data, ip)
    except RuntimeError as e:
        return 503, {"error": str(e)}
    return 400, {"error": "알 수 없는 요청입니다."}


def _write(data, ip):
    if data.get("website"):  # 숨은 칸을 채우면 자동 프로그램 → 조용히 무시
        return 200, {"ok": True}
    f = {k: _clean(data.get(k), n, multiline=(k == "body")) for k, n in LIMITS.items()}
    if any(v is None for v in f.values()):
        return 400, {"error": "이름 20자, 제목 60자, 내용 2000자까지 쓸 수 있습니다."}
    if not f["name"] or not f["title"] or not f["body"]:
        return 400, {"error": "이름·제목·내용을 모두 적어 주세요."}
    pw = str(data.get("password") or "")
    if not PW_MIN <= len(pw) <= PW_MAX:
        return 400, {"error": f"글 비밀번호는 {PW_MIN}~{PW_MAX}자로 적어 주세요."}
    if _too_many(ip, "w", WRITE_N):
        return 429, {"error": "글을 너무 자주 올렸습니다. 10분 뒤에 다시 해 주세요."}
    posts = all_posts()
    if len(posts) >= MAX_POSTS or sum(1 for p in posts.values() if p.get("status") == "pending") >= MAX_PENDING:
        return 503, {"error": "지금은 글을 받을 수 없습니다. 상담 신청이나 전화를 이용해 주세요."}
    post = dict(f, id=_next_id(), pw=_hash_pw(pw), date=_now(), status="pending")
    _put(post)
    _core.send_telegram("[홈페이지 게시판 새 글 · 승인 대기]\n"
                        f"이름: {post['name']}\n제목: {post['title']}\n내용:\n{post['body'][:300]}\n"
                        f"시각: {post['date']}\n→ 관리 화면(/admin) 손님 글에서 승인해 주세요")
    return 200, {"ok": True}


def _delete_own(data, ip):
    if _too_many(ip, "d", DEL_N):
        return 429, {"error": "시도가 너무 많습니다. 10분 뒤에 다시 해 주세요."}
    try:
        pid = int(data.get("id"))
    except (TypeError, ValueError):
        return 400, {"error": "잘못된 글입니다."}
    p = all_posts().get(pid)
    if not p or not _check_pw(str(data.get("password") or ""), p.get("pw")):
        time.sleep(0.3)
        return 403, {"error": "비밀번호가 맞지 않습니다."}
    _remove(pid)
    return 200, {"ok": True}


# ── 관리 화면 요청 (/api/admin, 로그인 확인 뒤) ──────────
def handle_admin_action(action, data):
    if action == "board_list":
        notices, _sha = _store.load_admin(NOTICE_PATH_IN_REPO, NOTICE_FILE)
        try:
            posts = sorted(all_posts().values(), key=lambda p: -p["id"])
            err = ""
        except RuntimeError as e:
            posts, err = [], str(e)
        return 200, {"notices": notices, "posts": [admin_post(p) for p in posts], "postsReady": posts_ready(),
                     "postsError": err, "storage": "github" if _store.ON_VERCEL else "file"}

    if action in ("notice_save", "notice_delete"):
        items, sha = _store.load_admin(NOTICE_PATH_IN_REPO, NOTICE_FILE)
        ids = {x.get("id") for x in items if isinstance(x.get("id"), int)}
        if action == "notice_save":
            n = _validate_notice(data.get("item"), ids)
            old = next((x for x in items if x.get("id") == n["id"] and n["id"] > 0), None)
            if old:
                n["date"] = old.get("date") or _now()[:10]
                items = [n if x is old else x for x in items]
            else:
                n["id"] = max(ids | {0}) + 1
                n["date"] = _now()[:10]
                items.insert(0, n)
            _store.save_all(items, sha, ("공지 고침: " if old else "공지 추가: ") + n["title"],
                            NOTICE_PATH_IN_REPO, NOTICE_FILE, MAX_NOTICES, "공지")
            return 200, {"ok": True, "item": n}
        try:
            did = int(data.get("id"))
        except (TypeError, ValueError):
            return 400, {"error": "잘못된 공지입니다."}
        gone = [x for x in items if x.get("id") == did]
        items = [x for x in items if x.get("id") != did]
        _store.save_all(items, sha, "공지 지움: " + (gone[0].get("title", "") if gone else str(did)),
                        NOTICE_PATH_IN_REPO, NOTICE_FILE, MAX_NOTICES, "공지")
        return 200, {"ok": True}

    if action in ("post_status", "post_reply", "post_delete"):
        if not posts_ready():
            raise RuntimeError("손님 게시판 저장소(Upstash Redis)가 연결되지 않았습니다.")
        try:
            pid = int(data.get("id"))
        except (TypeError, ValueError):
            return 400, {"error": "잘못된 글입니다."}
        p = all_posts().get(pid)
        if not p:
            return 404, {"error": "이미 지워진 글입니다."}
        if action == "post_delete":
            _remove(pid)
            return 200, {"ok": True}
        if action == "post_status":
            st = data.get("status")
            if st not in STATUSES:
                return 400, {"error": "잘못된 상태입니다."}
            p["status"] = st
        else:
            reply = _clean(data.get("reply"), 2000, multiline=True)
            if reply is None:
                return 400, {"error": "답글은 2000자까지입니다."}
            p["reply"], p["reply_at"] = reply, (_now() if reply else "")
            if reply and p.get("status") == "pending":
                p["status"] = "public"  # 답글을 달면 같이 공개
        _put(p)
        return 200, {"ok": True}

    return 400, {"error": "알 수 없는 요청입니다."}
