"""매물 저장·관리자 로그인 (로컬 server.py 와 Vercel 함수가 같이 씀).

저장 위치
- 내 PC: api/_listings.json 파일 (api 폴더는 주소로 직접 열리지 않아 숨김 매물이 새지 않음)
- Vercel: GitHub 저장소의 api/_listings.json (GITHUB_TOKEN 으로 커밋 → Vercel 이 자동 재배포)
  환경변수: GITHUB_TOKEN (이 저장소 Contents 읽기·쓰기만 허락한 토큰), GITHUB_REPO (예: 계정/저장소)

관리자 비밀번호
- 환경변수 ADMIN_PASSWORD, 없으면 프로젝트 폴더 admin_config.json {"password": "..."} (깃에 안 올라감)
- 로그인하면 12시간짜리 서명 토큰을 줌 (서버 비밀값 ADMIN_SECRET, 없으면 비밀번호에서 만듦)
"""
import base64
import hashlib
import hmac
import json
import os
import re
import threading
import time
import urllib.error
import urllib.request
from collections import defaultdict, deque
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ON_VERCEL = bool(os.environ.get("VERCEL"))
DATA_FILE = Path(__file__).with_name("_listings.json")
DATA_PATH_IN_REPO = "api/_listings.json"

ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "")
_ACFG = ROOT / "admin_config.json"
if not ADMIN_PASSWORD and _ACFG.exists():
    try:
        ADMIN_PASSWORD = str(json.loads(_ACFG.read_text(encoding="utf-8")).get("password") or "")
    except (OSError, ValueError):
        pass
MIN_PASSWORD = 10
# 토큰 서명 열쇠: ADMIN_SECRET 이 있으면 그것, 없으면 비밀번호 + GitHub 토큰(둘 다 비밀)에서 만듦.
# 비밀번호가 없거나 짧으면 관리 기능 전체를 막음 (아무나 열쇠를 계산해 토큰을 위조하지 못하게)
ADMIN_READY = len(ADMIN_PASSWORD) >= MIN_PASSWORD
_SECRET = (os.environ.get("ADMIN_SECRET") or hashlib.sha256(
    ("listing-admin:" + ADMIN_PASSWORD + ":" + os.environ.get("GITHUB_TOKEN", "")).encode()).hexdigest()).encode()
TOKEN_TTL = 12 * 3600

GITHUB_TOKEN = os.environ.get("GITHUB_TOKEN", "")
GITHUB_REPO = os.environ.get("GITHUB_REPO", "")
GITHUB_BRANCH = os.environ.get("GITHUB_BRANCH", "main")

_lock = threading.Lock()
_fails = defaultdict(deque)   # 로그인 실패 기록 (IP 별)
LOGIN_FAILS, LOGIN_WINDOW = 5, 600
_all_fails = deque()          # 모든 IP 합친 실패 기록 (많으면 모든 로그인을 느리게 → IP 를 바꿔 찍기 어렵게)
GLOBAL_FAILS = 20
_rl_lock = threading.Lock()     # 실패 기록을 읽고 쓰는 짧은 잠금
_gate = {"last": 0.0}            # 전체 실패가 많을 때 마지막으로 받은 시각
GATE_GAP = 2.0

# ── 매물 항목 검사 ──────────────────────────────────────
TYPES = {"apt", "villa", "shop", "land"}
DEALS = {"매매", "전세", "월세"}
TEXT_LIMITS = {"title": 40, "place": 60, "area": 60, "rooms": 60, "move": 30, "tags": 80, "desc": 500, "complex": 30}
MAX_LISTINGS = 200


def _clean(s, n):
    s = re.sub(r"[\x00-\x1f\x7f]", " ", str(s or "")).strip()
    return s[:n]


def _num(v, lo=0, hi=10_000_000):
    """만원 단위 정수 또는 None(가격 상담)"""
    if v in (None, ""):
        return None
    try:
        n = int(str(v).replace(",", "").strip())
    except ValueError:
        raise ValueError("가격은 숫자(만원)로 적어 주세요.")
    if not lo <= n <= hi:
        raise ValueError("가격이 너무 크거나 작습니다.")
    return n


def validate(item, used_ids):
    """화면에서 온 매물 하나를 검사해서 깨끗한 dict 로"""
    if not isinstance(item, dict):
        raise ValueError("잘못된 매물입니다.")
    out = {k: _clean(item.get(k), n) for k, n in TEXT_LIMITS.items()}
    if not out["title"]:
        raise ValueError("매물 이름을 적어 주세요.")
    out["type"] = item.get("type") if item.get("type") in TYPES else "apt"
    out["deal"] = item.get("deal") if item.get("deal") in DEALS else "매매"
    out["price"] = _num(item.get("price"))
    out["rent"] = _num(item.get("rent"), 0, 100_000) or 0
    out["hidden"] = bool(item.get("hidden"))
    try:
        iid = int(item.get("id") or 0)
    except ValueError:
        iid = 0
    if iid <= 0 or iid in used_ids:
        iid = max(used_ids | {0}) + 1
    out["id"] = iid
    return out


# ── 저장소 (파일 / GitHub) ───────────────────────────────
def _gh(method, url, body=None):
    req = urllib.request.Request(url, method=method, data=json.dumps(body).encode() if body is not None else None, headers={
        "Authorization": "Bearer " + GITHUB_TOKEN, "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "listing-admin"})
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.loads(r.read().decode() or "{}")


def _gh_url(path_in_repo=DATA_PATH_IN_REPO):
    return f"https://api.github.com/repos/{GITHUB_REPO}/contents/{path_in_repo}"


def storage_ready():
    if ON_VERCEL:
        return bool(GITHUB_TOKEN and GITHUB_REPO)
    return True


def load_public():
    """홈페이지용: 숨김 아닌 매물만 (Vercel 에서는 배포에 들어 있는 파일)"""
    items = _read_file()
    return [x for x in items if not x.get("hidden")]


def _read_file(local=DATA_FILE):
    try:
        data = json.loads(local.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except (OSError, ValueError):
        return []


def load_admin(path_in_repo=DATA_PATH_IN_REPO, local=DATA_FILE):
    """관리 화면용: 전체 목록과 버전(sha). 매물·공지가 같이 씀"""
    if ON_VERCEL and GITHUB_TOKEN and GITHUB_REPO:
        try:
            r = _gh("GET", _gh_url(path_in_repo) + "?ref=" + GITHUB_BRANCH)
            return json.loads(base64.b64decode(r["content"]).decode("utf-8")), r["sha"]
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return [], None
            raise
    return _read_file(local), None


def save_all(items, sha=None, note="매물 수정", path_in_repo=DATA_PATH_IN_REPO, local=DATA_FILE, limit=MAX_LISTINGS, what="매물"):
    if len(items) > limit:
        raise ValueError(f"{what}은 {limit}개까지 저장할 수 있습니다.")
    text = json.dumps(items, ensure_ascii=False, indent=1) + "\n"
    if ON_VERCEL:
        if not (GITHUB_TOKEN and GITHUB_REPO):
            raise RuntimeError("Vercel 에 GITHUB_TOKEN / GITHUB_REPO 환경변수가 없어 저장할 수 없습니다.")
        body = {"message": "관리 화면: " + note, "content": base64.b64encode(text.encode()).decode(), "branch": GITHUB_BRANCH}
        if sha:
            body["sha"] = sha
        _gh("PUT", _gh_url(path_in_repo), body)
        return
    local.parent.mkdir(exist_ok=True)
    tmp = local.with_suffix(".tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(local)


# ── 로그인 ───────────────────────────────────────────────
def _sign(exp, kind="admin"):
    msg = f"{kind}.{exp}".encode()
    return f"{exp}.{hmac.new(_SECRET, msg, hashlib.sha256).hexdigest()}"


DEVICE_TTL = 90 * 24 * 3600


def _known_device(tok):
    """한 번 로그인에 성공한 기기 표시 (90일). 비밀번호를 알아야만 받을 수 있음"""
    try:
        exp = int(str(tok or "").split(".", 1)[0])
    except ValueError:
        return False
    return ADMIN_READY and exp > time.time() and hmac.compare_digest(str(tok), _sign(exp, "device"))


def check_token(auth_header):
    if not ADMIN_READY:
        return False
    tok = (auth_header or "").removeprefix("Bearer ").strip()
    try:
        exp_s, _sig = tok.split(".", 1)
        exp = int(exp_s)
    except ValueError:
        return False
    return exp > time.time() and hmac.compare_digest(tok, _sign(exp))


def _ip_key(ip):
    """IPv6 는 /64 대역을 한 사람으로 봄 (주소를 바꿔 가며 찍는 것 막기)"""
    if ":" in ip:
        return ":".join((ip.split(":") + ["0"] * 4)[:4]) + "::/64"
    return ip


def login(password, ip, device=None):
    """비밀번호 확인. 순서: (잠금 안에서) 제한 검사 + 실패로 미리 기록 → (잠금 밖에서) 비교 → 맞으면 기록 지움"""
    key = _ip_key(ip)
    with _rl_lock:  # 짧게만 잡음 (안에서 기다리지 않음)
        now = time.time()
        q = _fails[key]
        for d in (q, _all_fails):
            while d and now - d[0] > LOGIN_WINDOW:
                d.popleft()
        if len(q) >= LOGIN_FAILS:  # 같은 IP(IPv6 는 /64) 는 10분 잠금
            return 429, {"error": "로그인 시도가 너무 많습니다. 10분 뒤에 다시 해 주세요."}
        if len(_all_fails) >= GLOBAL_FAILS and not _known_device(device):
            # 전체 실패가 많으면 모든 IP 를 서버 하나당 2초에 한 번으로 제한 (나머지는 바로 거절)
            # 예외: 전에 로그인에 성공한 기기(기기 표시) → 공격 중에도 관리자는 바로 들어옴
            if now - _gate["last"] < GATE_GAP:
                return 429, {"error": "잠시 뒤에 다시 시도해 주세요."}
            _gate["last"] = now
        if not ADMIN_READY:
            return 503, {"error": f"관리자 비밀번호가 설정되지 않았거나 너무 짧습니다 (ADMIN_PASSWORD, {MIN_PASSWORD}자 이상)."}
        q.append(now)            # 비교 전에 실패로 먼저 기록 (동시에 보내 제한을 빠져나가는 것 막기)
        _all_fails.append(now)
    ok = hmac.compare_digest(str(password or "").encode(), ADMIN_PASSWORD.encode())
    if not ok:
        time.sleep(0.5)
        return 401, {"error": "비밀번호가 맞지 않습니다."}
    with _rl_lock:  # 맞았으면 미리 적은 실패 기록을 지움
        q.clear()
        try:
            _all_fails.remove(now)
        except ValueError:
            pass
    t = time.time()
    return 200, {"token": _sign(int(t + TOKEN_TTL)), "device": _sign(int(t + DEVICE_TTL), "device")}


def handle_admin(headers, read_body, ip):
    """POST /api/admin {action: login | list | save | delete}"""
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
    if n <= 0 or n > 20_000:
        return 413, {"error": "요청이 너무 큽니다."}
    try:
        data = json.loads(read_body(n).decode("utf-8"))
        assert isinstance(data, dict)
    except Exception:
        return 400, {"error": "잘못된 요청입니다."}

    action = data.get("action")
    if action == "login":
        return login(data.get("password"), ip, data.get("device"))
    if not check_token(headers.get("Authorization")):
        return 401, {"error": "다시 로그인해 주세요."}
    if str(action).startswith(("notice_", "post_", "board_")):  # 게시판 (공지·손님 글)
        import _board
        try:
            with _lock:
                return _board.handle_admin_action(action, data)
        except ValueError as e:
            return 400, {"error": str(e)}
        except RuntimeError as e:
            return 503, {"error": str(e)}
        except urllib.error.HTTPError as e:
            print("[오류] GitHub 저장 실패:", e.code, flush=True)
            return 502, {"error": (f"GitHub 토큰 권한이 부족합니다 ({e.code}). 토큰에 이 저장소 선택 + Contents 쓰기(Read and write) 권한을 주세요." if e.code in (401, 403, 404) else f"GitHub 에 저장하지 못했습니다 ({e.code}). 잠시 뒤 다시 해 주세요.")}
    try:
        with _lock:
            items, sha = load_admin()
            if action == "list":
                return 200, {"items": items, "storage": "github" if ON_VERCEL else "file", "ready": storage_ready()}
            if action == "save":
                ids = {x.get("id") for x in items if isinstance(x.get("id"), int)}
                raw = data.get("item") or {}
                try:
                    old_id = int(raw.get("id") or 0)
                except (ValueError, AttributeError):
                    old_id = 0
                exists = any(x.get("id") == old_id for x in items)
                item = validate(raw, ids - {old_id} if exists else ids)
                if exists:
                    items = [item if x.get("id") == old_id else x for x in items]
                else:
                    items.insert(0, item)
                save_all(items, sha, ("고침: " if exists else "추가: ") + item["title"])
                return 200, {"ok": True, "item": item}
            if action == "delete":
                try:
                    did = int(data.get("id"))
                except (TypeError, ValueError):
                    return 400, {"error": "잘못된 매물입니다."}
                gone = [x for x in items if x.get("id") == did]
                items = [x for x in items if x.get("id") != did]
                save_all(items, sha, "지움: " + (gone[0].get("title", "") if gone else str(did)))
                return 200, {"ok": True}
            if action == "move":
                try:
                    mid, step = int(data.get("id")), (-1 if data.get("dir") == "up" else 1)
                except (TypeError, ValueError):
                    return 400, {"error": "잘못된 요청입니다."}
                i = next((k for k, x in enumerate(items) if x.get("id") == mid), -1)
                j = i + step
                if 0 <= i < len(items) and 0 <= j < len(items):
                    items[i], items[j] = items[j], items[i]
                    save_all(items, sha, "순서 바꿈")
                return 200, {"ok": True}
    except ValueError as e:
        return 400, {"error": str(e)}
    except RuntimeError as e:
        return 503, {"error": str(e)}
    except urllib.error.HTTPError as e:
        print("[오류] GitHub 저장 실패:", e.code, flush=True)
        return 502, {"error": (f"GitHub 토큰 권한이 부족합니다 ({e.code}). 토큰에 이 저장소 선택 + Contents 쓰기(Read and write) 권한을 주세요." if e.code in (401, 403, 404) else f"GitHub 에 저장하지 못했습니다 ({e.code}). 잠시 뒤 다시 해 주세요.")}
    return 400, {"error": "알 수 없는 요청입니다."}
