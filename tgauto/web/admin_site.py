#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""admin_site.py —— 精简高性能独立管理员后台（双彩种 jnd28 + hash28 支持）

架构：
    浏览器 → 127.0.0.1:8898/admin/ → 本应用
    · 独立管理员账号体系（admins.json / adm_store.py），与主站 users.json 完全隔离
    · 独立持久化会话（adm_sessions.json，0600 原子写）
    · 精简保留核心管理功能，移除全部无用/冗余/高危接口：
        1. 总览 & 健康状态（含双彩种运行统计）
        2. 用户管理（增/改/封禁/VIP/余额/踢下线/删号）
        3. 卡密管理（统计/批量生成/停用/删除）
        4. 双彩种实时监控（加拿大28 & 哈希28 引擎/报数监控与强停）
        5. 站点配置 & 维护模式（一键全停双彩种全部自动任务）
        6. 安全与管理员（管理员账号/在线会话/IP封禁/审计日志）
"""
import datetime as _dt
import functools
import ipaddress
import json
import os
import secrets
import shutil
import sys
import threading
import time

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

from flask import Flask, jsonify, redirect, request, send_file, send_from_directory  # noqa: E402

import adm_store as AS
import api as main_api
import card_store as CS
import site_store as SS
import user_ctx as uc

ADMIN_DIR = os.path.join(os.path.dirname(_HERE), "admin-frontend")
MODES = tuple(getattr(uc, "VALID_MODES", ("jnd28", "hash28")))
MODE_NAMES = {"jnd28": "加拿大28", "hash28": "哈希28"}

ADM_SESSIONS = {}
_ADM_SESS_FILE = os.path.join(_HERE, "adm_sessions.json")
_ADM_SESS_LOCK = threading.RLock()
ADM_TTL = 8 * 3600
AUDIT = []
_SEC_LOCK = threading.RLock()
_SEC_FAILS = {}
_SEC_DIR = os.path.join(_HERE, "security_private")
START_TS = time.time()

# 轻量级 3 秒读缓存（降低多用户场景下后台轮询的磁盘 I/O）
_CACHE_LOCK = threading.RLock()
_CACHE = {}
_CACHE_TTL = 3.0


def _cache_get(key):
    with _CACHE_LOCK:
        slot = _CACHE.get(key)
        if slot and (time.time() - slot[0]) < _CACHE_TTL:
            return slot[1]
    return None


def _cache_set(key, val):
    with _CACHE_LOCK:
        _CACHE[key] = (time.time(), val)
    return val


def _cache_drop(*keys):
    with _CACHE_LOCK:
        if not keys:
            _CACHE.clear()
        else:
            for k in keys:
                _CACHE.pop(k, None)


def _adm_sess_load():
    global ADM_SESSIONS
    try:
        if not os.path.exists(_ADM_SESS_FILE):
            return
        with open(_ADM_SESS_FILE, encoding="utf-8") as f:
            raw = json.load(f)
        if not isinstance(raw, dict):
            return
        now = time.time()
        ADM_SESSIONS = {
            k: v for k, v in raw.items()
            if isinstance(v, dict) and float(v.get("expires") or 0) > now
        }
    except Exception:
        ADM_SESSIONS = {}


def _adm_sess_save():
    try:
        with _ADM_SESS_LOCK:
            tmp = "%s.%d.%d.tmp" % (_ADM_SESS_FILE, os.getpid(), threading.get_ident())
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(ADM_SESSIONS, f, ensure_ascii=False)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, _ADM_SESS_FILE)
            try:
                os.chmod(_ADM_SESS_FILE, 0o600)
            except Exception:
                pass
    except Exception:
        pass


def _adm_sess_gc():
    now = time.time()
    dead = [
        k for k, v in ADM_SESSIONS.items()
        if not isinstance(v, dict) or float(v.get("expires") or 0) <= now
    ]
    if dead:
        for k in dead:
            ADM_SESSIONS.pop(k, None)
        _adm_sess_save()


app = Flask(__name__, static_folder=None)
app.config["MAX_CONTENT_LENGTH"] = 4 * 1024 * 1024
_adm_sess_load()


# ==========================================================================
# 安全基础：IP 解析 / 封禁 / 限流 / 审计 / 安全响应头
# ==========================================================================
_TRUSTED_PROXIES = set(
    x.strip() for x in (os.environ.get("N28_TRUSTED_PROXIES") or "127.0.0.1,::1").split(",") if x.strip()
)
_LOCAL_NETS = (
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("100.64.0.0/10"),
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("fc00::/7"),
    ipaddress.ip_network("fe80::/10"),
)


def _valid_ip(val):
    s = str(val or "").strip()
    if not s or len(s) > 64:
        return ""
    try:
        return str(ipaddress.ip_address(s))
    except ValueError:
        return ""


def _ip():
    try:
        remote = (request.remote_addr or "").strip()
        if remote in _TRUSTED_PROXIES:
            for cand in (
                (request.headers.get("CF-Connecting-IP") or "").strip(),
                (request.headers.get("X-Real-IP") or "").strip(),
                ((request.headers.get("X-Forwarded-For") or "").split(",")[0].strip()),
            ):
                ip = _valid_ip(cand)
                if ip:
                    return ip
        return _valid_ip(remote) or remote[:64]
    except Exception:
        return ""


def _client_is_local():
    ip = _ip()
    if ip in ("127.0.0.1", "::1", "localhost"):
        return True
    try:
        addr = ipaddress.ip_address(ip)
        if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
            addr = addr.ipv4_mapped
        return any(addr in net for net in _LOCAL_NETS)
    except ValueError:
        return False


def _audit(what, detail=""):
    rec = {
        "ts": int(time.time()),
        "who": getattr(request, "adm_user", "") or "-",
        "what": str(what),
        "detail": str(detail)[:300],
        "ip": _ip(),
        "ua": (request.headers.get("User-Agent") or "")[:200],
    }
    with _SEC_LOCK:
        AUDIT.append(rec)
        del AUDIT[:-500]
        try:
            os.makedirs(_SEC_DIR, mode=0o700, exist_ok=True)
            p = os.path.join(_SEC_DIR, "audit.jsonl")
            fd = os.open(p, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
            with os.fdopen(fd, "a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
                f.flush()
        except Exception:
            pass


@app.before_request
def _admin_ip_ban_guard():
    try:
        if (request.path or "") == "/admin/api/ping":
            return None
        import ip_guard as _IGB
        banned, reason = _IGB.is_banned(_ip())
        if banned:
            return jsonify({"code": 403, "msg": "访问被限制：%s" % reason}), 403
    except Exception:
        pass
    try:
        import security_shield as _SH_ADM
        _qs_a = (request.query_string or b"").decode("utf-8", errors="ignore")
        _bd_a = ""
        if request.method in ("POST", "PUT", "PATCH", "DELETE") and (request.content_length or 0) <= 65536:
            _ct_a = (request.content_type or "").lower()
            if "json" in _ct_a or "form" in _ct_a or "text" in _ct_a:
                _bd_a = request.get_data(cache=True, as_text=True) or ""
        _sb, _sr, _sk = _SH_ADM.inspect_request(
            _ip(),
            request.path or "",
            request.headers.get("User-Agent") or "",
            request.method,
            query=_qs_a,
            body=_bd_a,
            host_origin=(request.host_url or "").rstrip("/"),
            origin=(request.headers.get("Origin") or "").strip().rstrip("/"),
        )
        if _sb:
            _sc_code = 429 if _sk == "cc_flood" else 403
            return jsonify({"code": _sc_code, "msg": _sr or "访问已被安全防护拦截"}), _sc_code
    except Exception:
        pass
    return None


@app.before_request
def _admin_net_guard():
    try:
        if os.environ.get("N28_ADMIN_LOCAL_ONLY", "").strip() not in ("1", "true", "yes"):
            return None
        p = request.path or ""
        if p == "/admin/api/ping":
            return None
        if _client_is_local():
            return None
        return jsonify({"code": 403, "msg": "后台仅允许内网访问"}), 403
    except Exception:
        return None


@app.before_request
def _security_rate_guard():
    if request.path not in ("/admin/api/login", "/admin/api/user/del"):
        return None
    key = (request.path, _ip())
    now = time.time()
    with _SEC_LOCK:
        attempts = [t for t in _SEC_FAILS.get(key, []) if now - t < 600]
        _SEC_FAILS[key] = attempts
        if len(attempts) >= 10:
            return jsonify({"code": 429, "msg": "尝试过于频繁，请 10 分钟后重试"}), 429
    return None


def _security_note_fail():
    try:
        key = (request.path, _ip())
        now = time.time()
        with _SEC_LOCK:
            attempts = [t for t in _SEC_FAILS.get(key, []) if now - t < 600]
            attempts.append(now)
            _SEC_FAILS[key] = attempts
    except Exception:
        pass


def _security_clear():
    try:
        with _SEC_LOCK:
            _SEC_FAILS.pop((request.path, _ip()), None)
    except Exception:
        pass


@app.after_request
def _sec_headers(resp):
    resp.headers["Server"] = "Protected"
    resp.headers["X-Frame-Options"] = "DENY"
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    resp.headers["Permissions-Policy"] = "geolocation=(), microphone=(), camera=()"
    resp.headers["Cross-Origin-Opener-Policy"] = "same-origin"
    resp.headers["Cross-Origin-Resource-Policy"] = "same-origin"
    resp.headers["X-Permitted-Cross-Domain-Policies"] = "none"
    resp.headers["X-DNS-Prefetch-Control"] = "off"
    resp.headers["Content-Security-Policy"] = (
        "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data:; connect-src 'self'; object-src 'none'; base-uri 'self'; frame-ancestors 'none'"
    )
    try:
        _proto = (request.headers.get("X-Forwarded-Proto") or request.scheme or "").lower()
    except Exception:
        _proto = ""
    if _proto == "https":
        resp.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
    if (request.path or "").startswith("/admin/api/"):
        resp.headers["Cache-Control"] = "no-store, private"
        resp.headers["Pragma"] = "no-cache"
    return resp


def _extract_adm_token():
    auth = (request.headers.get("Authorization") or "").strip()
    tk = auth[7:].strip() if auth.lower().startswith("bearer ") else auth
    if not tk:
        tk = (request.headers.get("X-Adm-Token") or "").strip()
    return tk.strip("\"'")


def require_adm(fn):
    @functools.wraps(fn)
    def wrapper(*a, **kw):
        tk = _extract_adm_token()
        _adm_sess_gc()
        s = ADM_SESSIONS.get(tk)
        if not s or s["expires"] < time.time():
            if tk and tk in ADM_SESSIONS:
                ADM_SESSIONS.pop(tk, None)
                _adm_sess_save()
            return jsonify({"code": 401, "msg": "后台登录已过期，请重新登录"}), 401
        u = AS.get(s["username"])
        if not u or not u.get("enabled", True):
            ADM_SESSIONS.pop(tk, None)
            _adm_sess_save()
            return jsonify({"code": 403, "msg": "该后台账号已失效"}), 403
        request.adm_user = s["username"]
        request.adm_token = tk
        return fn(*a, **kw)
    return wrapper


# ==========================================================================
# 数据读取（带 3 秒缓存 + 双彩种 jnd28 / hash28 支持）
# ==========================================================================
def _live_users(force=False):
    if not force:
        hit = _cache_get("users")
        if hit is not None:
            return hit
    try:
        with open(main_api.USERS_FILE, "r", encoding="utf-8") as f:
            d = json.load(f)
        if isinstance(d, dict):
            main_api.USERS.clear()
            main_api.USERS.update(d)
    except Exception:
        pass
    return _cache_set("users", main_api.USERS)


def _live_sessions(force=False):
    if not force:
        hit = _cache_get("sessions")
        if hit is not None:
            return hit
    try:
        with open(main_api.SESSIONS_FILE, "r", encoding="utf-8") as f:
            d = json.load(f)
        if isinstance(d, dict):
            now = time.time()
            cur = {}
            for tk, v in d.items():
                try:
                    if float(v.get("expires") or 0) > now and v.get("username"):
                        cur[str(tk)] = {
                            "username": str(v["username"]),
                            "expires": float(v["expires"]),
                            "issued_at": float(v.get("issued_at") or 0),
                        }
                except Exception:
                    continue
            main_api.SESSIONS.clear()
            main_api.SESSIONS.update(cur)
    except Exception:
        pass
    return _cache_set("sessions", main_api.SESSIONS)


def _read_json(path):
    try:
        if not path or not os.path.isfile(path):
            return {}
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _write_json(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = "%s.%d.%d.tmp" % (path, os.getpid(), threading.get_ident())
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def _live_state(name, mode="jnd28"):
    return _read_json(uc.path_of("engine_state.json", name, create=False, mode=mode))


def _live_all_states(force=False):
    """返回 {(username, mode): engine_state}，覆盖 jnd28 与 hash28。"""
    if not force:
        hit = _cache_get("states")
        if hit is not None:
            return hit
    out = {}
    for name in list(_live_users(force=force).keys()):
        for m in MODES:
            st = _live_state(name, m)
            if st:
                out[(name, m)] = st
    return _cache_set("states", out)


def _num(v, d=0.0):
    try:
        return float(v or 0)
    except Exception:
        return d


def _vip_alive(exp):
    s = str(exp or "").strip()
    if not s or s in ("—", "-", "None"):
        return False
    for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            dt = _dt.datetime.strptime(s, fmt)
            if fmt == "%Y-%m-%d":
                dt = dt.replace(hour=23, minute=59, second=59)
            return dt > _dt.datetime.now()
        except Exception:
            continue
    return False


def _cs_norm(r):
    if isinstance(r, dict):
        return {"ok": bool(r.get("ok", True)), "msg": r.get("msg") or "", "raw": r}
    if isinstance(r, (tuple, list)):
        return {"ok": bool(r[0]) if r else False, "msg": str(r[1]) if len(r) > 1 and r[1] else "", "raw": r}
    return {"ok": bool(r), "msg": "", "raw": r}


def _kick_user(username, save_users=True):
    """踢出用户全部会话，并写入 revoked_before 确保主站进程立即失效其内存 token。"""
    sess = _live_sessions(force=True)
    dead = [tk for tk, v in sess.items() if v.get("username") == username]
    for tk in dead:
        sess.pop(tk, None)
    if dead:
        main_api._save_sessions()
        _cache_drop("sessions")
    if save_users:
        users = _live_users(force=True)
        if username in users and isinstance(users[username], dict):
            users[username]["revoked_before"] = time.time()
            main_api._save_users()
            _cache_drop("users")
    return len(dead)


def _midnight_ts():
    lt = time.localtime()
    return time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 0, 0, 0, 0, 0, -1))


def _settle_stats(recs):
    recs = [r for r in (recs or []) if isinstance(r, dict)]
    settle = [r for r in recs if r.get("status") in ("win", "lose")]
    win = sum(1 for r in settle if r.get("status") == "win")
    profit = sum(_num(r.get("profit")) for r in settle)
    mid = _midnight_ts()
    td = [r for r in settle if _num(r.get("ts")) >= mid]
    twin = sum(1 for r in td if r.get("status") == "win")
    tprofit = sum(_num(r.get("profit")) for r in td)
    last = recs[-1] if recs else None
    return {
        "bets": len(settle),
        "win": win,
        "lose": len(settle) - win,
        "win_rate": round(win / len(settle) * 100, 1) if settle else 0.0,
        "profit": round(profit, 2),
        "today_bets": len(td),
        "today_win": twin,
        "today_profit": round(tprofit, 2),
        "last": last,
    }


# ==========================================================================
# 静态 SPA 托管（精简 3 文件后台前端）
# ==========================================================================
@app.route("/")
def index_root():
    return redirect("/admin/")


@app.route("/admin/")
@app.route("/admin/index.html")
def index():
    p = os.path.join(ADMIN_DIR, "index.html")
    if not os.path.isfile(p):
        return "admin-frontend/index.html 不存在", 500
    return send_file(p)


@app.route("/admin/assets/<path:fn>")
def assets(fn):
    safe_ext = (".js", ".css", ".png", ".svg", ".ico", ".webp")
    if ".." in fn or not fn.lower().endswith(safe_ext):
        return "not found", 404
    return send_from_directory(os.path.join(ADMIN_DIR, "assets"), fn)


@app.route("/admin/<path:sub>")
def spa_fallback(sub):
    if sub.startswith("api/"):
        return jsonify({"code": 404, "msg": "接口不存在"}), 404
    return send_file(os.path.join(ADMIN_DIR, "index.html"))


# ==========================================================================
# 认证 & 会话
# ==========================================================================
@app.route("/admin/api/ping")
def ping():
    return jsonify({"code": 0, "ok": True, "ts": int(time.time())})


@app.route("/admin/api/login", methods=["POST"])
def login():
    b = request.get_json(silent=True) or {}
    un = str(b.get("username") or "").strip()
    pw = str(b.get("password") or "")
    ip_addr = _ip()
    ua_str = (request.headers.get("User-Agent") or "")[:200]
    ok, _rec, msg = AS.verify(un, pw)
    if not ok:
        try:
            AS.mark_fail(un, ip_addr, ua_str, msg)
        except Exception:
            pass
        _ig_ban, _ig_rsn = False, ""
        try:
            import ip_guard as _IG_ADM
            _ig_ban, _ig_rsn = _IG_ADM.login_fail(ip_addr, source="管理后台")
        except Exception:
            pass
        _security_note_fail()
        _audit("login_fail", "%s: %s%s" % (un, msg, (" | " + _ig_rsn) if _ig_ban else ""))
        if _ig_ban:
            return jsonify({"code": 403, "msg": "IP 已被自动封禁：%s" % _ig_rsn}), 403
        return jsonify({"code": 1, "msg": msg or "账号或密码错误"}), 401
    try:
        AS.mark_login(un, ip_addr, ua_str)
    except Exception:
        pass
    try:
        import ip_guard as _IG_ADM_OK
        _IG_ADM_OK.login_ok(ip_addr)
    except Exception:
        pass
    _security_clear()
    tk = secrets.token_urlsafe(32)
    ADM_SESSIONS[tk] = {
        "username": un,
        "expires": time.time() + ADM_TTL,
        "ip": _ip(),
        "ua": (request.headers.get("User-Agent") or "")[:200],
        "ts": int(time.time()),
    }
    _adm_sess_save()
    request.adm_user = un
    _audit("login", un)
    return jsonify({"code": 0, "data": {"token": tk, "username": un, "expires": int(ADM_SESSIONS[tk]["expires"])}})


@app.route("/admin/api/logout", methods=["POST"])
def logout():
    tk = _extract_adm_token()
    s = ADM_SESSIONS.pop(tk, None)
    if s:
        _adm_sess_save()
        request.adm_user = s.get("username")
        _audit("logout", s.get("username"))
    return jsonify({"code": 0, "msg": "已退出"})


@app.route("/admin/api/me")
@require_adm
def me():
    u = AS.get(request.adm_user) or {}
    return jsonify({
        "code": 0,
        "data": {
            "username": request.adm_user,
            "note": u.get("note") or "",
            "last_login": u.get("last_login") or 0,
            "login_count": u.get("login_count") or 0,
        },
    })


# ==========================================================================
# 总览 & 健康状态（支持双彩种 jnd28 + hash28）
# ==========================================================================
@app.route("/admin/api/overview")
@require_adm
def overview():
    users = _live_users()
    sess = _live_sessions()
    states = _live_all_states()
    total_users = len(users)
    vip_users = sum(1 for u in users.values() if _vip_alive(u.get("vip_expire")))
    banned_users = sum(1 for u in users.values() if u.get("banned"))
    online_users = len({v.get("username") for v in sess.values() if v.get("username")})

    eng_by_mode = {m: 0 for m in MODES}
    rep_by_mode = {m: 0 for m in MODES}
    today_bets = 0
    today_profit = 0.0

    for (uname, m), st in states.items():
        if st.get("engine_running"):
            eng_by_mode[m] = eng_by_mode.get(m, 0) + 1
        agg = _settle_stats(st.get("records") or [])
        today_bets += agg["today_bets"]
        today_profit += agg["today_profit"]

    for uname in users.keys():
        rc = _read_json(uc.path_of("report_config.json", uname, create=False, mode="jnd28"))
        if rc.get("enabled"):
            rep_by_mode["jnd28"] = rep_by_mode.get("jnd28", 0) + 1

    cstats = CS.stats() or {}
    site = SS.get() or {}
    return jsonify({
        "code": 0,
        "data": {
            "users": {
                "total": total_users,
                "vip": vip_users,
                "banned": banned_users,
                "online": online_users,
            },
            "engines": {
                "total": sum(eng_by_mode.values()),
                "jnd28": eng_by_mode.get("jnd28", 0),
                "hash28": eng_by_mode.get("hash28", 0),
            },
            "reports": {
                "total": sum(rep_by_mode.values()),
                "jnd28": rep_by_mode.get("jnd28", 0),
                "hash28": rep_by_mode.get("hash28", 0),
            },
            "today": {
                "bets": today_bets,
                "profit": round(today_profit, 2),
            },
            "cards": cstats,
            "maintenance": bool(site.get("maintenance_mode")),
            "site_name": site.get("site_name") or "419FT 控制台",
            "uptime": int(time.time() - START_TS),
            "admin_sessions": len(ADM_SESSIONS),
        },
    })


@app.route("/admin/api/health")
@require_adm
def health():
    return jsonify({
        "code": 0,
        "data": {
            "ok": True,
            "uptime": int(time.time() - START_TS),
            "ts": int(time.time()),
            "modes": list(MODES),
            "users_count": len(_live_users()),
            "admin_sessions": len(ADM_SESSIONS),
        },
    })


# ==========================================================================
# 用户管理
# ==========================================================================
@app.route("/admin/api/users")
@require_adm
def users_list():
    users = _live_users()
    sess = _live_sessions()
    states = _live_all_states()
    kw = (request.args.get("kw") or "").strip().lower()
    flt = (request.args.get("filter") or "all").strip().lower()
    online_set = {v.get("username") for v in sess.values() if v.get("username")}

    rows = []
    for name, u in users.items():
        if kw and kw not in name.lower():
            continue
        is_vip = _vip_alive(u.get("vip_expire"))
        is_ban = bool(u.get("banned"))
        is_on = name in online_set
        eng_modes = [m for m in MODES if (states.get((name, m)) or {}).get("engine_running")]

        if flt == "vip" and not is_vip:
            continue
        if flt == "banned" and not is_ban:
            continue
        if flt == "online" and not is_on:
            continue
        if flt == "running" and not eng_modes:
            continue

        rows.append({
            "username": name,
            "vip_expire": u.get("vip_expire") or "",
            "vip_ok": is_vip,
            "balance": round(_num(u.get("balance")), 2),
            "banned": is_ban,
            "is_admin": bool(u.get("is_admin")),
            "online": is_on,
            "running_modes": eng_modes,
            "created_at": u.get("created_at") or "",
            "last_login": u.get("last_login") or "",
            "login_count": int(u.get("login_count") or 0),
        })
    rows.sort(key=lambda x: (not bool(x["running_modes"]), not x["online"], x["username"]))
    return jsonify({"code": 0, "data": {"total": len(rows), "list": rows}})


@app.route("/admin/api/user/save", methods=["POST"])
@require_adm
def user_save():
    b = request.get_json(silent=True) or {}
    un = str(b.get("username") or "").strip()
    pw = str(b.get("password") or "")
    if not un or len(un) < 2 or len(un) > 32:
        return jsonify({"code": 1, "msg": "用户名需 2~32 个字符"}), 400
    users = _live_users(force=True)
    if un in users:
        pw_changed = False
        if pw:
            if len(pw) < 6:
                return jsonify({"code": 1, "msg": "密码至少 6 位"}), 400
            salt = secrets.token_hex(16)
            users[un]["salt"] = salt
            users[un]["pwd_hash"] = main_api._hash_pwd(pw, salt)
            users[un]["pwd_algo"] = "pbkdf2"
            users[un]["revoked_before"] = time.time()
            pw_changed = True
        if "vip_expire" in b:
            users[un]["vip_expire"] = str(b.get("vip_expire") or "").strip() or None
        if "balance" in b and b.get("balance") not in (None, ""):
            users[un]["balance"] = round(_num(b.get("balance")), 2)
        main_api._save_users()
        if pw_changed:
            _kick_user(un, save_users=False)
        _cache_drop("users", "sessions")
        _audit("user_edit", un)
        return jsonify({"code": 0, "msg": "已更新用户 %s" % un})
    if len(pw) < 6:
        return jsonify({"code": 1, "msg": "新建用户密码至少 6 位"}), 400
    rec = main_api._new_user(un, pw)
    if b.get("vip_expire"):
        rec["vip_expire"] = str(b.get("vip_expire")).strip()
    if b.get("balance") not in (None, ""):
        rec["balance"] = round(_num(b.get("balance")), 2)
    users[un] = rec
    main_api._save_users()
    _cache_drop("users")
    _audit("user_create", un)
    return jsonify({"code": 0, "msg": "已创建用户 %s" % un})


@app.route("/admin/api/user/vip", methods=["POST"])
@require_adm
def user_vip():
    b = request.get_json(silent=True) or {}
    un = str(b.get("username") or "").strip()
    users = _live_users(force=True)
    if un not in users:
        return jsonify({"code": 1, "msg": "用户不存在"}), 404
    if b.get("clear"):
        users[un]["vip_expire"] = None
        msg = "已清空 %s 的 VIP" % un
    elif b.get("days") not in (None, ""):
        days = int(float(b.get("days")))
        base = _dt.datetime.now()
        cur = str(users[un].get("vip_expire") or "").strip()
        if _vip_alive(cur):
            for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
                try:
                    base = _dt.datetime.strptime(cur, fmt)
                    break
                except Exception:
                    continue
        nxt = base + _dt.timedelta(days=days)
        users[un]["vip_expire"] = nxt.strftime("%Y-%m-%d %H:%M")
        msg = "%s VIP 已延长 %d 天（至 %s）" % (un, days, users[un]["vip_expire"])
    else:
        exp = str(b.get("vip_expire") or "").strip()
        users[un]["vip_expire"] = exp or None
        msg = "%s VIP 已设为 %s" % (un, exp or "空")
    main_api._save_users()
    _cache_drop("users")
    _audit("user_vip", msg)
    return jsonify({"code": 0, "msg": msg, "data": {"vip_expire": users[un]["vip_expire"]}})


@app.route("/admin/api/user/balance", methods=["POST"])
@require_adm
def user_balance():
    b = request.get_json(silent=True) or {}
    un = str(b.get("username") or "").strip()
    users = _live_users(force=True)
    if un not in users:
        return jsonify({"code": 1, "msg": "用户不存在"}), 404
    if b.get("delta") not in (None, ""):
        bal = round(_num(users[un].get("balance")) + _num(b.get("delta")), 2)
    else:
        bal = round(_num(b.get("balance")), 2)
    users[un]["balance"] = bal
    main_api._save_users()
    _cache_drop("users")
    _audit("user_balance", "%s -> %.2f" % (un, bal))
    return jsonify({"code": 0, "msg": "余额已更新为 %.2f" % bal, "data": {"balance": bal}})


@app.route("/admin/api/user/ban", methods=["POST"])
@require_adm
def user_ban():
    b = request.get_json(silent=True) or {}
    un = str(b.get("username") or "").strip()
    banned = bool(b.get("banned", True))
    reason = str(b.get("reason") or "").strip()[:120]
    users = _live_users(force=True)
    if un not in users:
        return jsonify({"code": 1, "msg": "用户不存在"}), 404
    users[un]["banned"] = banned
    if banned:
        users[un]["ban_reason"] = reason or "管理员封禁"
        users[un]["revoked_before"] = time.time()
    else:
        users[un].pop("ban_reason", None)
    main_api._save_users()
    if banned:
        _kick_user(un, save_users=False)
        try:
            import maintenance as _MT
            _MT.halt_user(un, reason=reason or "管理员封禁")
        except Exception:
            pass
    _cache_drop("users", "states", "sessions")
    _audit("user_ban", "%s banned=%s %s" % (un, banned, reason))
    return jsonify({"code": 0, "msg": "已封禁 %s" % un if banned else "已解封 %s" % un})


@app.route("/admin/api/user/kick", methods=["POST"])
@require_adm
def user_kick():
    b = request.get_json(silent=True) or {}
    un = str(b.get("username") or "").strip()
    n = _kick_user(un)
    _audit("user_kick", "%s (%d sessions)" % (un, n))
    return jsonify({"code": 0, "msg": "已踢出 %s（%d 个会话）" % (un, n)})


@app.route("/admin/api/user/del", methods=["POST"])
@require_adm
def user_del():
    b = request.get_json(silent=True) or {}
    un = str(b.get("username") or "").strip()
    users = _live_users(force=True)
    if un not in users or un == "admin":
        _security_note_fail()
        return jsonify({"code": 1, "msg": "用户不存在或不可删除"}), 400
    _kick_user(un)
    try:
        import maintenance as _MT
        _MT.halt_user(un, reason="管理员删除账号")
    except Exception:
        pass
    users.pop(un, None)
    main_api._save_users()
    if b.get("purge_files"):
        try:
            ud = uc.user_root_dir(un, create=False)
            if ud and os.path.isdir(ud):
                shutil.rmtree(ud, ignore_errors=True)
        except Exception:
            pass
    _cache_drop("users", "states")
    _audit("user_del", un)
    return jsonify({"code": 0, "msg": "已删除用户 %s" % un})


# ==========================================================================
# 卡密管理
# ==========================================================================
@app.route("/admin/api/cards")
@require_adm
def cards_list():
    a = request.args
    try:
        page = max(1, int(a.get("page") or 1))
        size = max(1, min(200, int(a.get("size") or 50)))
    except Exception:
        page, size = 1, 50
    res = CS.list_cards(
        kw=(a.get("kw") or "").strip(),
        status=(a.get("status") or "").strip(),
        kind=(a.get("kind") or "").strip(),
        page=page,
        size=size,
    )
    return jsonify({"code": 0, "data": res})


@app.route("/admin/api/cards/stats")
@require_adm
def cards_stats():
    return jsonify({"code": 0, "data": CS.stats()})


@app.route("/admin/api/cards/create", methods=["POST"])
@require_adm
def cards_create():
    b = request.get_json(silent=True) or {}
    kind = str(b.get("kind") or "vip").strip()
    days = int(float(b.get("days") or 30))
    amount = float(b.get("amount") or 0)
    count = max(1, min(500, int(float(b.get("count") or 10))))
    memo = str(b.get("memo") or "").strip()[:80]
    res = CS.create_batch(kind=kind, days=days, amount=amount, count=count, memo=memo)
    if not isinstance(res, dict) or not res.get("ok"):
        return jsonify({"code": 1, "msg": (res.get("msg") if isinstance(res, dict) else "") or "生成卡密失败"}), 400
    _audit("cards_create", "kind=%s days=%d amount=%.2f count=%d" % (kind, days, amount, count))
    return jsonify({"code": 0, "msg": "已生成 %d 张卡密" % int(res.get("count") or count), "data": res})


@app.route("/admin/api/cards/disable", methods=["POST"])
@require_adm
def cards_disable():
    b = request.get_json(silent=True) or {}
    code = str(b.get("code") or "").strip()
    r = _cs_norm(CS.disable(code, bool(b.get("disabled", True))))
    _audit("cards_disable", "%s -> %s" % (code, r["ok"]))
    return jsonify({"code": 0 if r["ok"] else 1, "msg": r["msg"] or ("操作成功" if r["ok"] else "操作失败")})


@app.route("/admin/api/cards/del", methods=["POST"])
@require_adm
def cards_del():
    b = request.get_json(silent=True) or {}
    code = str(b.get("code") or "").strip()
    r = _cs_norm(CS.del_card(code))
    _audit("cards_del", code)
    return jsonify({"code": 0 if r["ok"] else 1, "msg": r["msg"] or ("已删除" if r["ok"] else "删除失败")})


# ==========================================================================
# 双彩种实时监控（加拿大28 + 哈希28 引擎与自动报数）
# ==========================================================================
@app.route("/admin/api/betting/live")
@require_adm
def betting_live():
    mode_flt = (request.args.get("mode") or "all").strip().lower()
    only_running = str(request.args.get("running") or "").lower() in ("1", "true", "yes")
    users = _live_users()
    sess = _live_sessions()
    states = _live_all_states()
    online_set = {v.get("username") for v in sess.values() if v.get("username")}

    rows = []
    for (uname, m), st in states.items():
        if mode_flt in MODES and m != mode_flt:
            continue
        running = bool(st.get("engine_running"))
        if only_running and not running:
            continue
        agg = _settle_stats(st.get("records") or [])
        if not running and agg["bets"] == 0:
            continue
        u = users.get(uname) or {}
        ci = st.get("current_issue") if isinstance(st.get("current_issue"), dict) else {}
        rows.append({
            "username": uname,
            "mode": m,
            "mode_name": MODE_NAMES.get(m, m),
            "running": running,
            "online": uname in online_set,
            "issue": str(ci.get("qishu") or ""),
            "balance": round(_num((st.get("user") or {}).get("balance") or u.get("balance")), 2),
            "bets": agg["bets"],
            "win_rate": agg["win_rate"],
            "profit": agg["profit"],
            "today_bets": agg["today_bets"],
            "today_profit": agg["today_profit"],
            "windows": len([w for w in (st.get("windows") or []) if isinstance(w, dict) and w.get("enabled", True)]),
        })
    rows.sort(key=lambda x: (not x["running"], -x["today_bets"], x["username"], x["mode"]))
    return jsonify({"code": 0, "data": {"total": len(rows), "list": rows}})


@app.route("/admin/api/engine/stop", methods=["POST"])
@require_adm
def engine_stop():
    b = request.get_json(silent=True) or {}
    un = str(b.get("username") or b.get("user") or "").strip()
    mode = str(b.get("mode") or "all").strip().lower()
    if not un:
        return jsonify({"code": 1, "msg": "缺少用户名"}), 400
    targets = [mode] if mode in MODES else list(MODES)
    stopped = []
    for m in targets:
        p = uc.path_of("engine_state.json", un, create=False, mode=m)
        d = _read_json(p)
        if d:
            d["engine_running"] = False
            d["engine_started_at"] = None
            d["stop_requested_at"] = time.time()
            rt = d.get("runtime") if isinstance(d.get("runtime"), dict) else {}
            rt["stopped_reason"] = "管理员后台强制停止"
            d["runtime"] = rt
            _write_json(p, d)
            stopped.append(MODE_NAMES.get(m, m))
    _cache_drop("states")
    _audit("engine_stop", "%s (%s)" % (un, ",".join(stopped) or mode))
    return jsonify({"code": 0, "msg": "已下发停止信号：%s（%s）" % (un, "、".join(stopped) or "无运行状态")})


@app.route("/admin/api/report/live")
@require_adm
def report_live():
    mode_flt = (request.args.get("mode") or "all").strip().lower()
    users = _live_users()
    rows = []
    if mode_flt in ("all", "jnd28"):
        for uname in users.keys():
            m = "jnd28"
            rc = _read_json(uc.path_of("report_config.json", uname, create=False, mode=m))
            if not rc:
                continue
            enabled = bool(rc.get("enabled"))
            rules = rc.get("rules") or []
            st = rc.get("state") or {}
            if not enabled and not rules:
                continue
            rows.append({
                "username": uname,
                "mode": m,
                "mode_name": MODE_NAMES.get(m, m),
                "enabled": enabled,
                "rules": len(rules),
                "count": int(st.get("count") or 0),
                "last_issue": str(st.get("lastIssue") or ""),
            })
    rows.sort(key=lambda x: (not x["enabled"], -x["count"], x["username"], x["mode"]))
    return jsonify({"code": 0, "data": {"total": len(rows), "list": rows}})


@app.route("/admin/api/report/stop", methods=["POST"])
@require_adm
def report_stop():
    b = request.get_json(silent=True) or {}
    un = str(b.get("user") or b.get("username") or "").strip()
    mode = str(b.get("mode") or "all").strip().lower()
    if not un:
        return jsonify({"code": 1, "msg": "缺少用户名"}), 400
    targets = [mode] if mode in MODES else list(MODES)
    stopped = []
    for m in targets:
        p = uc.path_of("report_config.json", un, create=False, mode=m)
        d = _read_json(p)
        if d and d.get("enabled"):
            d["enabled"] = False
            _write_json(p, d)
            stopped.append(MODE_NAMES.get(m, m))
    _audit("report_stop", "%s (%s)" % (un, ",".join(stopped) or mode))
    return jsonify({"code": 0, "msg": "已停止自动报数：%s（%s）" % (un, "、".join(stopped) or "未开启")})


# ==========================================================================
# 站点配置 & 维护模式（支持一键全停双彩种全部自动功能）
# ==========================================================================
@app.route("/admin/api/tg-creds", methods=["GET", "POST"])
@require_adm
def tg_creds_api():
    """读取/配置 Telegram API_ID & API_HASH（落盘到 security_private/tg_creds.json，0600 权限，免重启即时生效）。"""
    p = os.path.join(_SEC_DIR, "tg_creds.json")
    if request.method == "GET":
        aid = int(os.environ.get("TG_API_ID") or 0)
        ahash = (os.environ.get("TG_API_HASH") or "").strip()
        src = "env" if (aid and ahash) else "none"
        if not (aid and ahash) and os.path.isfile(p):
            try:
                with open(p, "r", encoding="utf-8") as f:
                    d = json.load(f) or {}
                aid = int(d.get("api_id") or 0)
                ahash = str(d.get("api_hash") or "").strip()
                if aid and ahash:
                    src = "file"
            except Exception:
                pass
        masked = (ahash[:4] + "****" + ahash[-4:]) if len(ahash) >= 8 else ("已配置" if ahash else "")
        return jsonify({"code": 0, "data": {"configured": bool(aid and ahash), "api_id": aid or "", "api_hash_masked": masked, "source": src}})
    b = request.get_json(silent=True) or {}
    try:
        aid = int(str(b.get("api_id") or "").strip())
    except Exception:
        return jsonify({"code": 1, "msg": "API_ID 必须为正整数"}), 400
    ahash = str(b.get("api_hash") or "").strip()
    if aid <= 0 or len(ahash) < 16:
        return jsonify({"code": 1, "msg": "请填写有效的 Telegram API_ID 和 32 位 API_HASH"}), 400
    os.makedirs(_SEC_DIR, mode=0o700, exist_ok=True)
    tmp = "%s.%d.tmp" % (p, os.getpid())
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump({"api_id": aid, "api_hash": ahash, "updated_at": int(time.time())}, f, indent=2)
    os.replace(tmp, p)
    try:
        os.chmod(p, 0o600)
    except Exception:
        pass
    _audit("tg_creds_save", "api_id=%d" % aid)
    return jsonify({"code": 0, "msg": "Telegram API 凭证已保存并即时生效"})


@app.route("/admin/api/site")
@require_adm
def site_get():
    return jsonify({"code": 0, "data": SS.get()})


@app.route("/admin/api/site/save", methods=["POST"])
@require_adm
def site_save():
    b = request.get_json(silent=True) or {}
    before = SS.get() or {}
    saved, _changed = SS.patch(b)
    halt_res = None
    if bool(saved.get("maintenance_mode")) and not bool(before.get("maintenance_mode")):
        try:
            import maintenance as _MT
            halt_res = _MT.halt_all(reason="管理员开启维护模式")
            _cache_drop("states")
        except Exception as e:
            halt_res = {"ok": False, "error": str(e)}
    _audit("site_save", "maintenance=%s" % bool(saved.get("maintenance_mode")))
    msg = "站点配置已保存"
    if isinstance(halt_res, dict) and halt_res.get("totalFlags"):
        msg += "，并已自动停止 %d 个用户的 %d 项功能" % (halt_res.get("changedUsers", 0), halt_res.get("totalFlags", 0))
    return jsonify({"code": 0, "msg": msg, "data": saved, "halt": halt_res})


# ==========================================================================
# 公告弹窗推送（支持全体用户 / 指定用户定向发送、实时已读追踪与重新推送）
# ==========================================================================
@app.route("/admin/api/announcements")
@require_adm
def announcements_list():
    import announce_store as ANS
    only_active = (request.args.get("active") or "").strip().lower() in ("1", "true", "yes")
    items = ANS.list_all(only_active=only_active)
    return jsonify({
        "code": 0,
        "data": {
            "total": len(items),
            "active_count": sum(1 for x in items if x.get("active")),
            "list": items,
        },
    })


@app.route("/admin/api/announcements/create", methods=["POST"])
@require_adm
def announcements_create():
    import announce_store as ANS
    b = request.get_json(silent=True) or {}
    title = b.get("title") or "系统公告"
    body = b.get("body") or ""
    level = b.get("level") or "info"
    target_type = b.get("target_type") or "all"
    target_users = b.get("target_users")
    button_text = b.get("button_text") or "我知道了"
    force_popup = bool(b.get("force_popup", False))

    missing = []
    if str(target_type).strip().lower() == "users":
        parsed = ANS.parse_target_users(target_users)
        live_u = _live_users() or {}
        low_map = {k.lower(): k for k in live_u.keys()}
        norm_targets = []
        for u in parsed:
            if u.lower() in low_map:
                norm_targets.append(low_map[u.lower()])
            else:
                missing.append(u)
                norm_targets.append(u)
        target_users = norm_targets

    ok, msg, item = ANS.create(
        title=title,
        body=body,
        level=level,
        target_type=target_type,
        target_users=target_users,
        button_text=button_text,
        force_popup=force_popup,
        created_by=getattr(request, "adm_user", "admin"),
    )
    if not ok:
        return jsonify({"code": 1, "msg": msg})
    if missing:
        msg = "%s（提示：以下账号暂未注册，注册后若命中同样生效：%s）" % (msg, ", ".join(missing[:10]))
    _audit(
        "announce_create",
        "id=%s target=%s users=%d title=%s"
        % (item["id"], item["target_type"], len(item.get("target_users") or []), item["title"][:40]),
    )
    return jsonify({"code": 0, "msg": msg, "data": item, "missing_users": missing})


@app.route("/admin/api/announcements/toggle", methods=["POST"])
@require_adm
def announcements_toggle():
    import announce_store as ANS
    b = request.get_json(silent=True) or {}
    aid = b.get("id") or ""
    active = bool(b.get("active"))
    ok, msg, item = ANS.toggle(aid, active)
    if ok:
        _audit("announce_toggle", "id=%s active=%s" % (aid, active))
    return jsonify({"code": 0 if ok else 1, "msg": msg, "data": item})


@app.route("/admin/api/announcements/repush", methods=["POST"])
@require_adm
def announcements_repush():
    import announce_store as ANS
    b = request.get_json(silent=True) or {}
    aid = b.get("id") or ""
    ok, msg, item = ANS.repush(aid)
    if ok:
        _audit("announce_repush", "id=%s" % aid)
    return jsonify({"code": 0 if ok else 1, "msg": msg, "data": item})


@app.route("/admin/api/announcements/del", methods=["POST"])
@require_adm
def announcements_del():
    import announce_store as ANS
    b = request.get_json(silent=True) or {}
    aid = b.get("id") or ""
    ok, msg = ANS.delete(aid)
    if ok:
        _audit("announce_del", "id=%s" % aid)
    return jsonify({"code": 0 if ok else 1, "msg": msg})


# ==========================================================================
# 安全与管理员（管理员账号 / 在线会话 / IP 封禁 / 审计日志）
# ==========================================================================
@app.route("/admin/api/admins")
@require_adm
def admins():
    items = []
    for a in AS.list_admins():
        items.append({
            "username": a.get("username"),
            "note": a.get("note") or "",
            "enabled": bool(a.get("enabled", True)),
            "last_login": a.get("last_login") or 0,
            "login_count": a.get("login_count") or 0,
            "created_at": a.get("created_at") or 0,
        })
    return jsonify({"code": 0, "data": items})


@app.route("/admin/api/adm-save", methods=["POST"])
@require_adm
def adm_save():
    b = request.get_json(silent=True) or {}
    un = str(b.get("username") or "").strip()
    if un != AS.DEFAULT_USER:
        return jsonify({"code": 1, "msg": "系统已锁定单管理员模式，永久禁止添加新管理员"}), 403
    if b.get("enabled") is False:
        return jsonify({"code": 1, "msg": "单管理员模式下禁止停用唯一管理员账号"}), 403
    pw = str(b.get("password") or "")
    note = str(b.get("note") or "") if "note" in b else None
    ok, msg = AS.save(AS.DEFAULT_USER, pwd=pw, note=note, enabled=True)
    if ok and pw:
        for tk in [k for k, v in ADM_SESSIONS.items() if v.get("username") == AS.DEFAULT_USER and k != request.adm_token]:
            ADM_SESSIONS.pop(tk, None)
        _adm_sess_save()
    _audit("adm_save", "%s ok=%s" % (AS.DEFAULT_USER, ok))
    return jsonify({"code": 0 if ok else 1, "msg": msg})


@app.route("/admin/api/adm-del", methods=["POST"])
@require_adm
def adm_del():
    return jsonify({"code": 1, "msg": "系统已锁定单管理员模式，禁止删除管理员"}), 403


@app.route("/admin/api/adm-sessions")
@require_adm
def adm_sessions():
    _adm_sess_gc()
    out = []
    for tk, v in ADM_SESSIONS.items():
        out.append({
            "id": tk[:12],
            "username": v.get("username"),
            "ip": v.get("ip") or "",
            "ua": (v.get("ua") or "")[:80],
            "ts": int(v.get("ts") or 0),
            "expires": int(v.get("expires") or 0),
            "current": (tk == request.adm_token),
        })
    out.sort(key=lambda x: -x["ts"])
    return jsonify({"code": 0, "data": out})


@app.route("/admin/api/adm-sessions/kick", methods=["POST"])
@require_adm
def adm_kick():
    b = request.get_json(silent=True) or {}
    sid = str(b.get("id") or "").strip()
    hit = [tk for tk in ADM_SESSIONS if tk.startswith(sid) and tk != request.adm_token]
    for tk in hit:
        ADM_SESSIONS.pop(tk, None)
    if hit:
        _adm_sess_save()
    _audit("adm_kick", sid)
    return jsonify({"code": 0, "msg": "已强制下线 %d 个会话" % len(hit)})


@app.route("/admin/api/ipban", methods=["GET", "POST", "DELETE"])
@require_adm
def ip_ban_api():
    import ip_guard as IG
    if request.method == "GET":
        return jsonify({"code": 0, "data": IG.list_bans()})
    b = request.get_json(silent=True) or {}
    ip = _valid_ip(b.get("ip") or request.args.get("ip") or "")
    if not ip:
        return jsonify({"code": 1, "msg": "IP 格式无效"}), 400
    if request.method == "DELETE":
        ok, msg = IG.unban(ip)
        _audit("ip_unban", "%s ok=%s" % (ip, ok))
        return jsonify({"code": 0 if ok else 1, "msg": msg})
    if ip == _ip():
        return jsonify({"code": 1, "msg": "不能封禁当前管理员自己的 IP"}), 400
    reason = str(b.get("reason") or "管理员手动封禁")[:120]
    try:
        hours_raw = float(b.get("hours")) if b.get("hours") not in (None, "") else 24.0
    except Exception:
        hours_raw = 24.0
    if hours_raw <= 0:
        seconds = 0
        dur_txt = "永久"
    else:
        hours = max(1, min(24 * 365, int(hours_raw)))
        seconds = hours * 3600
        dur_txt = "%d 小时" % hours
    ok, msg = IG.ban(ip, reason=reason, seconds=seconds)
    _audit("ip_ban", "%s (%s) %s" % (ip, dur_txt, reason))
    return jsonify({"code": 0 if ok else 1, "msg": msg})


@app.route("/admin/api/security/policy", methods=["GET", "POST"])
@require_adm
def security_policy_api():
    import ip_guard as IG
    if request.method == "GET":
        return jsonify({
            "code": 0,
            "data": {
                "policy": IG.get_policy(),
                "stats": IG.stats(),
                "counters": IG.counters(),
            },
        })
    b = request.get_json(silent=True) or {}
    saved = IG.save_policy(b)
    _audit("security_policy", "enabled=%s max_fails=%s tiers=%s" % (
        saved.get("enabled"), saved.get("login_max_fails"), saved.get("ban_tiers_min")
    ))
    return jsonify({"code": 0, "msg": "安全防护策略已保存并全站生效", "data": {"policy": saved, "stats": IG.stats()}})


@app.route("/admin/api/security/kick-all", methods=["POST"])
@require_adm
def security_kick_all():
    """紧急应急：一键踢出全站所有主站用户会话。"""
    users = _live_users(force=True)
    now = time.time()
    for _u, uobj in users.items():
        if isinstance(uobj, dict):
            uobj["revoked_before"] = now
    main_api._save_users()
    sess = _live_sessions(force=True)
    cnt = len(sess)
    sess.clear()
    main_api._save_sessions()
    _cache_drop("users", "sessions")
    _audit("security_kick_all", "users=%d sessions=%d" % (len(users), cnt))
    return jsonify({"code": 0, "msg": "已强制下线全站 %d 个用户会话" % cnt})


@app.route("/admin/api/security/unban-all", methods=["POST"])
@require_adm
def security_unban_all():
    import ip_guard as IG
    b = request.get_json(silent=True) or {}
    inc_perm = bool(b.get("include_permanent", False))
    n = IG.unban_all(include_permanent=inc_perm)
    _audit("security_unban_all", "count=%d include_permanent=%s" % (n, inc_perm))
    return jsonify({"code": 0, "msg": "已清理 %d 条 IP 封禁记录" % n})


@app.route("/admin/api/security/shield", methods=["GET", "POST"])
@require_adm
def security_shield_api():
    import security_shield as SH
    import ip_guard as IG
    try:
        import captcha as CAP
        cap_stats = CAP.stats()
    except Exception:
        cap_stats = {}
    if request.method == "POST":
        b = request.get_json(silent=True) or {}
        cfg = SH.save_config(b)
        _audit("security_shield_cfg", json.dumps(cfg, ensure_ascii=False))
        ov = SH.overview()
        ov["captcha"] = cap_stats
        ov["ip_stats"] = IG.stats()
        return jsonify({"code": 0, "msg": "网站安全防护开关已更新", "data": ov})
    ov = SH.overview()
    ov["captcha"] = cap_stats
    ov["ip_stats"] = IG.stats()
    return jsonify({"code": 0, "data": ov})


@app.route("/admin/api/security/fim/check", methods=["POST"])
@require_adm
def security_fim_check():
    import security_shield as SH
    res = SH.check_integrity()
    _audit("fim_check", "status=%s tampered=%d missing=%d" % (res["status"], res["tampered_count"], res["missing_count"]))
    msg = "巡检完成：全部 %d 个核心文件完好" % res["total"] if res["status"] == "ok" else (
        "⚠ 发现异常：%d 个文件被篡改，%d 个缺失！" % (res["tampered_count"], res["missing_count"])
    )
    return jsonify({"code": 0, "msg": msg, "data": res})


@app.route("/admin/api/security/fim/rebuild", methods=["POST"])
@require_adm
def security_fim_rebuild():
    import security_shield as SH
    snap = SH.build_baseline()
    res = SH.check_integrity()
    _audit("fim_rebuild", "count=%d" % snap.get("count", 0))
    return jsonify({"code": 0, "msg": "已重建 %d 个核心文件的合法 SHA-256 基线" % snap.get("count", 0), "data": res})


@app.route("/admin/api/audit")
@require_adm
def audit_list():
    try:
        limit = max(1, min(300, int(request.args.get("limit") or 100)))
    except Exception:
        limit = 100
    rows = list(reversed(AUDIT[-limit:]))
    return jsonify({"code": 0, "data": rows})


# ==========================================================================
# 服务器信息监控 & 手动/定期优化
# ==========================================================================
_CPU_PREV = [None]  # (ts, vals)
_CPU_LOCK = threading.Lock()
_MAIN_API_BASE = os.environ.get("N28_MAIN_API_URL", "http://127.0.0.1:8899").rstrip("/")


def _read_proc_cpu():
    try:
        with open("/proc/stat", "r", encoding="utf-8") as f:
            line = f.readline()
        if line.startswith("cpu "):
            parts = [int(x) for x in line.split()[1:9]]
            while len(parts) < 8:
                parts.append(0)
            return parts  # user, nice, system, idle, iowait, irq, softirq, steal
    except Exception:
        pass
    return None


def _sample_cpu():
    with _CPU_LOCK:
        prev = _CPU_PREV[0]
        cur = _read_proc_cpu()
        now = time.monotonic()
        if cur is None:
            return {"total_pct": 0.0, "user_pct": 0.0, "sys_pct": 0.0, "steal_pct": 0.0, "iowait_pct": 0.0, "idle_pct": 100.0}
        if prev is None or (now - prev[0]) < 0.15 or (now - prev[0]) > 120.0:
            time.sleep(0.12)
            cur2 = _read_proc_cpu() or cur
            a, b = cur, cur2
            _CPU_PREV[0] = (time.monotonic(), cur2)
        else:
            a, b = prev[1], cur
            _CPU_PREV[0] = (now, cur)
    diff = [max(0, b[i] - a[i]) for i in range(8)]
    tot = sum(diff) or 1
    user_p = round((diff[0] + diff[1]) * 100.0 / tot, 1)
    sys_p = round((diff[2] + diff[5] + diff[6]) * 100.0 / tot, 1)
    idle_p = round(diff[3] * 100.0 / tot, 1)
    iowait_p = round(diff[4] * 100.0 / tot, 1)
    steal_p = round(diff[7] * 100.0 / tot, 1)
    total_p = round(max(0.0, min(100.0, 100.0 - idle_p)), 1)
    return {
        "total_pct": total_p,
        "user_pct": user_p,
        "sys_pct": sys_p,
        "steal_pct": steal_p,
        "iowait_pct": iowait_p,
        "idle_pct": idle_p,
    }


def _read_meminfo():
    info = {}
    try:
        with open("/proc/meminfo", "r", encoding="utf-8") as f:
            for line in f:
                if ":" in line:
                    k, v = line.split(":", 1)
                    info[k.strip()] = int(v.strip().split()[0])  # kB
    except Exception:
        pass
    total = info.get("MemTotal", 0)
    avail = info.get("MemAvailable", info.get("MemFree", 0))
    free = info.get("MemFree", 0)
    cached = info.get("Cached", 0) + info.get("Buffers", 0)
    used = max(0, total - avail)
    swap_total = info.get("SwapTotal", 0)
    swap_used = max(0, swap_total - info.get("SwapFree", 0))
    return {
        "total_mb": round(total / 1024.0, 1),
        "used_mb": round(used / 1024.0, 1),
        "avail_mb": round(avail / 1024.0, 1),
        "free_mb": round(free / 1024.0, 1),
        "cached_mb": round(cached / 1024.0, 1),
        "used_pct": round(used * 100.0 / total, 1) if total > 0 else 0.0,
        "swap_total_mb": round(swap_total / 1024.0, 1),
        "swap_used_mb": round(swap_used / 1024.0, 1),
    }


def _self_proc_metrics():
    rss = 0.0
    try:
        with open("/proc/self/status", "r", encoding="utf-8") as f:
            for line in f:
                if line.startswith("VmRSS:"):
                    rss = round(int(line.split()[1]) / 1024.0, 1)
                    break
    except Exception:
        pass
    fds = 0
    try:
        fds = len(os.listdir("/proc/self/fd"))
    except Exception:
        pass
    return {
        "pid": os.getpid(),
        "uptime_sec": int(time.time() - START_TS),
        "rss_mb": rss,
        "threads": threading.active_count(),
        "fds": fds,
    }


def _api_internal_req(path, method="GET", payload=None, timeout=5):
    import urllib.request as _ur
    url = _MAIN_API_BASE + path
    data = None
    headers = {"Accept": "application/json"}
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = _ur.Request(url, data=data, headers=headers, method=method)
    with _ur.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8", "replace")
        return json.loads(raw)


def _collect_server_info():
    import platform as _pf
    import socket as _sk
    cpu = _sample_cpu()
    try:
        l1, l5, l15 = os.getloadavg()
        cpu["load1"] = round(l1, 2)
        cpu["load5"] = round(l5, 2)
        cpu["load15"] = round(l15, 2)
    except Exception:
        cpu["load1"] = cpu["load5"] = cpu["load15"] = 0.0
    cpu["cores"] = os.cpu_count() or 1

    mem = _read_meminfo()
    du = shutil.disk_usage("/")
    disk = {
        "total_gb": round(du.total / (1024.0 ** 3), 2),
        "used_gb": round(du.used / (1024.0 ** 3), 2),
        "free_gb": round(du.free / (1024.0 ** 3), 2),
        "used_pct": round(du.used * 100.0 / du.total, 1) if du.total > 0 else 0.0,
    }

    sys_uptime = 0
    try:
        with open("/proc/uptime", "r", encoding="utf-8") as f:
            sys_uptime = int(float(f.read().split()[0]))
    except Exception:
        pass

    api_status = None
    api_err = ""
    try:
        r = _api_internal_req("/api/_internal/sys_status", method="GET", timeout=4)
        if isinstance(r, dict) and r.get("code") == 0:
            api_status = r.get("data")
        else:
            api_err = str((r or {}).get("msg") or "主服务响应异常")
    except Exception as e:
        api_err = str(e)

    return {
        "ts": int(time.time()),
        "host": {
            "hostname": _sk.gethostname(),
            "kernel": _pf.release(),
            "python": _pf.python_version(),
            "uptime_sec": sys_uptime,
        },
        "cpu": cpu,
        "mem": mem,
        "disk": disk,
        "admin_proc": _self_proc_metrics(),
        "api_proc": api_status,
        "api_online": api_status is not None,
        "api_error": api_err,
    }


@app.route("/admin/api/server/info")
@require_adm
def server_info():
    return jsonify({"code": 0, "data": _collect_server_info()})


@app.route("/admin/api/server/optimize", methods=["POST"])
@require_adm
def server_optimize():
    import gc as _gc
    b = request.get_json(silent=True) or {}
    force_reap = bool(b.get("force_reap"))
    deep = bool(b.get("deep"))

    # 先优化管理后台自身缓存与 GC
    _cache_drop("users", "sessions", "states")
    adm_gc = _gc.collect()
    try:
        import ctypes as _ct
        _ct.CDLL("libc.so.6").malloc_trim(0)
    except Exception:
        pass

    # 触发主服务 n28-api 内部优化
    try:
        r = _api_internal_req(
            "/api/_internal/optimize",
            method="POST",
            payload={"trigger": "manual", "force_reap": force_reap, "deep": deep},
            timeout=20,
        )
    except Exception as e:
        return jsonify({"code": 1, "msg": "连接主服务失败: %s" % e}), 502

    if not isinstance(r, dict) or r.get("code") != 0:
        return jsonify({"code": 1, "msg": (r or {}).get("msg") or "优化失败"}), 500

    res = r.get("data") or {}
    _audit("server_optimize", "deep=%s force_reap=%s freed=%.1fMB cost=%dms" % (
        deep, force_reap, float(res.get("freed_mb") or 0), int(res.get("cost_ms") or 0)))
    return jsonify({
        "code": 0,
        "msg": "优化完成：%s（释放 %.1f MB，耗时 %dms）" % (
            res.get("summary") or "已完成",
            float(res.get("freed_mb") or 0),
            int(res.get("cost_ms") or 0),
        ),
        "data": {
            "result": res,
            "admin_gc": adm_gc,
            "server": _collect_server_info(),
        },
    })


@app.route("/admin/api/server/optimize/config", methods=["POST"])
@require_adm
def server_optimize_config():
    b = request.get_json(silent=True) or {}
    payload = {"action": "config"}
    if "enabled" in b:
        payload["enabled"] = bool(b.get("enabled"))
    if "interval_min" in b:
        try:
            payload["interval_min"] = max(10, min(1440, int(b.get("interval_min") or 30)))
        except Exception:
            return jsonify({"code": 1, "msg": "优化间隔格式错误"}), 400
    try:
        r = _api_internal_req("/api/_internal/optimize", method="POST", payload=payload, timeout=8)
    except Exception as e:
        return jsonify({"code": 1, "msg": "保存定期优化配置失败: %s" % e}), 502
    if not isinstance(r, dict) or r.get("code") != 0:
        return jsonify({"code": 1, "msg": (r or {}).get("msg") or "保存失败"}), 500
    cfg = r.get("data") or {}
    _audit("server_opt_cfg", "enabled=%s interval=%smin" % (cfg.get("enabled"), cfg.get("interval_min")))
    return jsonify({"code": 0, "msg": "定期优化设置已保存", "data": cfg})


if __name__ == "__main__":
    _adm_host = os.environ.get("N28_ADMIN_HOST", "127.0.0.1")
    _adm_port = int(os.environ.get("N28_ADMIN_PORT", "8898"))
    try:
        from waitress import serve as _waitress_serve
        _ath = max(4, int(os.environ.get("N28_ADMIN_THREADS", "8") or 8))
        print("[admin] starting (waitress/%d threads) http://%s:%d/admin/" % (_ath, _adm_host, _adm_port), flush=True)
        _waitress_serve(
            app, host=_adm_host, port=_adm_port,
            threads=_ath, connection_limit=128, backlog=256,
            channel_timeout=60, ident="419FT-Admin",
        )
    except ImportError:
        print("[admin] starting (werkzeug) http://%s:%d/admin/" % (_adm_host, _adm_port), flush=True)
        app.run(host=_adm_host, port=_adm_port, debug=False, threaded=True)
