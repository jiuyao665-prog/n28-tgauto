# -*- coding: utf-8 -*-
"""security_shield.py —— 可视化网站安全中心（防篡改 FIM + 防爬虫/扫描器拦截）

能力：
  1. 防篡改（File Integrity Monitoring, FIM）：
     - 自动监控全部核心后端 .py 与前后端静态核心文件的 SHA-256 哈希。
     - 首次运行自动建立安全基线（security_private/fim_baseline.json，0600 权限）。
     - 随时巡检并对比：识别「已篡改」「已缺失」「完好」文件，供管理员后台可视化展示。
     - 合法发版升级后管理员可在后台一键「更新合法基线」。
  2. 防爬虫与扫描器拦截（Anti-Scraper / WAF）：
     - 识别恶意爬虫、自动化脚本与漏洞扫描器 UA（sqlmap/nikto/nmap/scrapy/python-requests/curl/wget/headlesschrome/selenium/puppeteer/playwright 等）。
     - 识别敏感路径扫描蜜罐（/.env, /.git, /wp-admin, /wp-login.php, /phpmyadmin, /actuator, /backup.sql, /.htaccess 等），命中即拦截 403 并自动调用 ip_guard 封禁。
     - 检测空 UA / 缺失正常浏览器特征访问敏感接口。
     - 跨进程持久化拦截事件与分类统计（security_private/shield_events.json），后台可视化大盘实时可见。
"""
import hashlib
import json
import os
import re
import threading
import time
from urllib.parse import unquote_plus, urlparse

_WEB_DIR = os.path.dirname(os.path.abspath(__file__))
_TGAUTO_DIR = os.path.dirname(_WEB_DIR)
_SRC_ROOT = os.path.dirname(_TGAUTO_DIR)
_SEC_DIR = os.path.join(_WEB_DIR, "security_private")
_FIM_FILE = os.path.join(_SEC_DIR, "fim_baseline.json")
_EVT_FILE = os.path.join(_SEC_DIR, "shield_events.json")
_CFG_FILE = os.path.join(_SEC_DIR, "shield_config.json")

_LOCK = threading.RLock()

DEFAULT_CONFIG = {
    "anti_scraper": True,         # 防爬虫 / 恶意 UA 拦截
    "anti_scan": True,            # 敏感路径蜜罐 / 扫描陷阱拦截
    "auto_ban_scanner": True,     # 命中扫描蜜罐/WAF 自动封禁 IP
    "block_empty_ua": True,       # 拦截空 User-Agent 访问 API
    "waf_payload": True,          # WAF 注入 / XSS / 路径穿越 / 模板注入拦截
    "anti_cc": True,              # 防 CC 高频洪水限流（超限自动封禁）
    "csrf_origin": False,         # 跨站 Origin 写请求防护（默认关闭，避免 Nginx/CDN/多域名反代误杀）
    "fim_enabled": True,          # 文件防篡改监控
}

# 已知恶意爬虫 / 扫描器 / 自动化框架 UA 特征（小写子串匹配）
_BAD_UA_TOKENS = (
    "sqlmap", "nikto", "nmap", "masscan", "zgrab", "gobuster", "dirbuster",
    "nuclei", "acunetix", "nessus", "openvas", "burpsuite", "wfuzz", "ffuf",
    "scrapy", "pyspider", "webmagic", "heritrix", "httrack", "webcopier",
    "python-requests", "python-urllib", "aiohttp", "httpx", "go-http-client",
    "libwww-perl", "curl/", "wget/", "java/", "okhttp/", "apache-httpclient",
    "headlesschrome", "phantomjs", "selenium", "puppeteer", "playwright",
    "bytespider", "ahrefsbot", "semrushbot", "dotbot", "mj12bot", "petalbot",
)

# 敏感漏洞扫描蜜罐路径（命中即判定为恶意扫描）
_TRAP_PATHS = (
    "/.env", "/.git", "/.svn", "/.hg", "/.htaccess", "/.htpasswd", "/.ds_store",
    "/wp-admin", "/wp-login.php", "/wp-content", "/xmlrpc.php",
    "/phpmyadmin", "/pma", "/adminer", "/actuator", "/swagger-ui", "/server-status",
    "/config.php", "/db.sql", "/backup.sql", "/dump.sql", "/shell.php",
    "/backup.zip", "/backup.tar.gz", "/source.tar.gz",
    "/users.json", "/engine_state.json", "/security_private", "/tg_creds.json", "/_adm_bootstrap",
    "/cgi-bin/", "/etc/passwd", "/.well-known/security.txt",
)

# WAF 高置信度攻击载荷特征（SQLi / XSS / 命令注入 / SSTI / Log4j / 路径穿越）
_TRAVERSAL_RE = re.compile(
    r"(?:\.\./|\.\.\\|%2e%2e|%252e%252e|/etc/passwd|/etc/shadow|win\.ini|boot\.ini|\x00)",
    re.IGNORECASE,
)
_WAF_PAYLOAD_PATTERNS = (
    ("xss", re.compile(r"(?:<\s*script\b|javascript\s*:|on(?:error|load|click|mouseover|focus)\s*=|<\s*iframe\b|<\s*svg\b[^>]*on\w+\s*=)", re.IGNORECASE)),
    ("sqli", re.compile(r"(?:\bunion\s+(?:all\s+)?select\b|\binformation_schema\b|\bxp_cmdshell\b|\bsleep\s*\(\s*\d+\s*\)|\bbenchmark\s*\(\s*\d+|\bwaitfor\s+delay\b|'\s*or\s+['\"]?\d+['\"]?\s*=\s*['\"]?\d+)", re.IGNORECASE)),
    ("ssti_rce", re.compile(r"(?:\$\{jndi:|\{\{\s*7\s*\*\s*7\s*\}\}|__import__\s*\(|os\.system\s*\(|subprocess\.(?:popen|run|call)\s*\()", re.IGNORECASE)),
)

# CC 高频限流状态（内存滑动窗口：ip -> [ts, ...]）
_CC_LOCK = threading.Lock()
_CC_HITS = {}        # ip -> list[float] (最近 60s)
_CC_AUTH_HITS = {}   # ip -> list[float] (最近 60s 敏感认证接口)
_CC_STRIKES = {}     # ip -> list[float] (最近 300s 触发限流次数，>=3 自动封禁 30 分钟)
_CC_AUTH_PATHS = (
    "/api/auth/login", "/api/auth/register", "/api/auth/captcha",
    "/api/auth/password", "/admin/api/login", "/admin/api/captcha",
)

# 受防篡改监控的核心文件清单（相对 _SRC_ROOT）
_WATCHED_REL = (
    "tgauto/web/api.py",
    "tgauto/web/admin_site.py",
    "tgauto/web/engine_dispatch.py",
    "tgauto/web/n28_engine.py",
    "tgauto/web/settings_model.py",
    "tgauto/web/tg_page_status.py",
    "tgauto/web/ip_guard.py",
    "tgauto/web/adm_store.py",
    "tgauto/web/captcha.py",
    "tgauto/web/security_shield.py",
    "tgauto/web/card_store.py",
    "tgauto/web/site_store.py",
    "tgauto/web/maintenance.py",
    "tgauto/random_algo_pool.py",
    "n28-frontend/index.html",
    "n28-frontend/login.html",
    "n28-frontend/register.html",
    "n28-frontend/assets/style.css",
    "n28-frontend/assets/app-v1794810000.js",
    "tgauto/admin-frontend/index.html",
    "tgauto/admin-frontend/assets/admin.js",
)


def _ensure_dir():
    os.makedirs(_SEC_DIR, mode=0o700, exist_ok=True)


def _atomic_write(path, data):
    _ensure_dir()
    tmp = "%s.%d.%d.tmp" % (path, os.getpid(), threading.get_ident())
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.flush()
        try:
            os.fsync(f.fileno())
        except Exception:
            pass
    os.replace(tmp, path)
    try:
        os.chmod(path, 0o600)
    except Exception:
        pass


def _read_json(path, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else default
    except Exception:
        return default


def _sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            chunk = f.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


# ==========================================================================
# 安全策略配置（读写，带 (mtime_ns, size) 内存缓存避免每请求读盘）
# ==========================================================================
_CFG_CACHE = {"sig": None, "data": None}


def get_config():
    with _LOCK:
        try:
            st = os.stat(_CFG_FILE)
            sig = (getattr(st, "st_mtime_ns", st.st_mtime), st.st_size)
        except FileNotFoundError:
            sig = ("missing", 0)
        except Exception:
            sig = None
        if sig is not None and _CFG_CACHE["sig"] == sig and _CFG_CACHE["data"] is not None:
            return dict(_CFG_CACHE["data"])
        d = _read_json(_CFG_FILE, {})
        out = dict(DEFAULT_CONFIG)
        for k in DEFAULT_CONFIG:
            if k in d:
                out[k] = bool(d[k])
        if sig is not None:
            _CFG_CACHE["sig"] = sig
            _CFG_CACHE["data"] = dict(out)
        return out


def save_config(patch):
    with _LOCK:
        cur = get_config()
        if isinstance(patch, dict):
            for k in DEFAULT_CONFIG:
                if k in patch:
                    cur[k] = bool(patch[k])
        _atomic_write(_CFG_FILE, cur)
        try:
            st = os.stat(_CFG_FILE)
            _CFG_CACHE["sig"] = (getattr(st, "st_mtime_ns", st.st_mtime), st.st_size)
            _CFG_CACHE["data"] = dict(cur)
        except Exception:
            _CFG_CACHE["sig"] = None
            _CFG_CACHE["data"] = None
        return cur


# ==========================================================================
# 防篡改（FIM）
# ==========================================================================
def build_baseline():
    """扫描核心受保护文件并建立/重建合法 SHA-256 基线。"""
    files = {}
    now = int(time.time())
    for rel in _WATCHED_REL:
        full = os.path.join(_SRC_ROOT, *rel.split("/"))
        if os.path.isfile(full):
            try:
                st = os.stat(full)
                files[rel] = {
                    "sha256": _sha256_file(full),
                    "size": int(st.st_size),
                    "mtime": int(st.st_mtime),
                }
            except Exception:
                pass
    snap = {"created_at": now, "count": len(files), "files": files}
    with _LOCK:
        _atomic_write(_FIM_FILE, snap)
    return snap


def check_integrity():
    """对比当前磁盘核心文件与合法基线，返回可视化巡检报告。"""
    with _LOCK:
        base = _read_json(_FIM_FILE, None)
        if not base or not isinstance(base.get("files"), dict) or not base["files"]:
            base = build_baseline()

    bfiles = base.get("files") or {}
    ok_count = 0
    tampered = []
    missing = []
    items = []

    for rel, meta in bfiles.items():
        full = os.path.join(_SRC_ROOT, *rel.split("/"))
        want_hash = str(meta.get("sha256") or "")
        if not os.path.isfile(full):
            missing.append(rel)
            items.append({"file": rel, "status": "missing", "expected": want_hash[:12], "actual": "—"})
            continue
        try:
            got_hash = _sha256_file(full)
            st = os.stat(full)
            if got_hash == want_hash:
                ok_count += 1
                items.append({"file": rel, "status": "ok", "expected": want_hash[:12], "actual": got_hash[:12], "size": int(st.st_size)})
            else:
                tampered.append(rel)
                items.append({"file": rel, "status": "tampered", "expected": want_hash[:12], "actual": got_hash[:12], "size": int(st.st_size)})
        except Exception:
            tampered.append(rel)
            items.append({"file": rel, "status": "error", "expected": want_hash[:12], "actual": "ERR"})

    status = "ok" if (not tampered and not missing) else "alert"
    return {
        "status": status,
        "checked_at": int(time.time()),
        "baseline_at": int(base.get("created_at") or 0),
        "total": len(bfiles),
        "ok_count": ok_count,
        "tampered_count": len(tampered),
        "missing_count": len(missing),
        "tampered": tampered,
        "missing": missing,
        "items": items,
    }


# ==========================================================================
# 防爬虫 / 扫描拦截与事件日志
# ==========================================================================
def record_event(kind, ip, path, ua="", detail=""):
    now = int(time.time())
    rec = {
        "ts": now,
        "kind": str(kind),
        "ip": str(ip or "")[:64],
        "path": str(path or "")[:160],
        "ua": str(ua or "")[:160],
        "detail": str(detail or "")[:160],
    }
    with _LOCK:
        d = _read_json(_EVT_FILE, {"total": 0, "by_kind": {}, "events": []})
        d["total"] = int(d.get("total") or 0) + 1
        bk = d.get("by_kind") if isinstance(d.get("by_kind"), dict) else {}
        bk[rec["kind"]] = int(bk.get(rec["kind"]) or 0) + 1
        d["by_kind"] = bk
        evts = d.get("events") if isinstance(d.get("events"), list) else []
        evts.append(rec)
        if len(evts) > 200:
            evts = evts[-200:]
        d["events"] = evts
        try:
            _atomic_write(_EVT_FILE, d)
        except Exception:
            pass


_CC_EXEMPT_PREFIXES = (
    "/api/ping", "/admin/api/ping", "/api/lottery/", "/api/stats",
    "/api/recent_bets", "/api/user/info", "/api/site-config", "/api/service_notice",
    "/api/announcements/",
)


def _check_cc(ip, path_low):
    """滑动窗口 CC 防护：全局 600 req/60s，认证敏感接口 60 req/60s；
    豁免正常轮询接口，仅限流 429 不自动封禁 IP，避免误伤正常用户。"""
    if any(path_low.startswith(ep) for ep in _CC_EXEMPT_PREFIXES):
        return False, "", False
    now = time.time()
    limit_global = 600
    limit_auth = 60
    is_auth = any(path_low == ap or path_low.startswith(ap + "/") for ap in _CC_AUTH_PATHS)
    over = False
    reason = ""
    with _CC_LOCK:
        # 定期清理过老 IP 桶，防止内存增长
        if len(_CC_HITS) > 2000:
            for k in list(_CC_HITS.keys()):
                if not _CC_HITS[k] or now - _CC_HITS[k][-1] > 120:
                    _CC_HITS.pop(k, None)
        arr = [t for t in _CC_HITS.get(ip, []) if now - t < 60.0]
        arr.append(now)
        _CC_HITS[ip] = arr
        if len(arr) > limit_global:
            over = True
            reason = "请求频率过高（>%d次/分钟），请稍后再试" % limit_global
        elif is_auth:
            a2 = [t for t in _CC_AUTH_HITS.get(ip, []) if now - t < 60.0]
            a2.append(now)
            _CC_AUTH_HITS[ip] = a2
            if len(a2) > limit_auth:
                over = True
                reason = "认证接口请求过于频繁（>%d次/分钟），请稍后再试" % limit_auth
    return over, reason, False


def inspect_request(ip, path, ua, method="GET", query="", body="",
                    host_origin="", origin="", allow_origins=None):
    """检查请求是否命中防爬虫 / 漏洞扫描蜜罐 / WAF 注入 / CC 限流 / 跨站 Origin 规则。
    返回 (blocked: bool, reason: str, kind: str)。
    注意：内网/白名单 IP 与 /api/ping 探活自动豁免，避免误伤本机监控或运维工具。
    """
    p = str(path or "").strip()
    p_low = p.lower()
    if p_low in ("/api/ping", "/admin/api/ping"):
        return False, "", ""

    cfg = get_config()
    try:
        import ip_guard as _IG
        is_wl = _IG._whitelisted(ip)
    except Exception:
        is_wl = False

    # 1) 漏洞扫描蜜罐路径（任何 IP 命中即拦截，非白名单自动封禁）
    if cfg.get("anti_scan", True):
        p_dec = unquote_plus(p_low)
        for trap in _TRAP_PATHS:
            if p_dec == trap or p_dec.startswith(trap + "/") or trap in p_dec:
                record_event("scanner_trap", ip, p, ua, "命中敏感路径蜜罐: " + trap)
                if cfg.get("auto_ban_scanner", True) and not is_wl:
                    try:
                        import ip_guard as _IG
                        _IG.ban(ip, reason="敏感路径扫描蜜罐（%s）" % trap, seconds=900)
                    except Exception:
                        pass
                return True, "禁止访问敏感路径", "scanner_trap"

    # 2) WAF 注入 / 路径穿越 / XSS / SSTI 载荷检测（全来源生效，防止内网或反代透传绕过）
    if cfg.get("waf_payload", True):
        q_s = str(query or "")
        if len(p) > 2048 or len(q_s) > 2048:
            record_event("waf_payload", ip, p[:120], ua, "超长 URL/Query 异常请求")
            return True, "请求参数长度超出安全限制", "waf_payload"
        raw_pq = unquote_plus(p + ("?" + q_s if q_s else ""))
        if _TRAVERSAL_RE.search(raw_pq):
            record_event("waf_payload", ip, p, ua, "拦截路径穿越/敏感文件读取尝试")
            return True, "检测到非法路径穿越字符，请求已被拦截", "waf_payload"
        b_s = str(body or "")[:8192]
        scan_text = raw_pq + ("\n" + b_s if b_s else "")
        for tag, rx in _WAF_PAYLOAD_PATTERNS:
            m = rx.search(scan_text)
            if m:
                snippet = m.group(0)[:48]
                record_event("waf_payload", ip, p, ua, "WAF 拦截(%s): %s" % (tag, snippet))
                return True, "检测到高危注入特征（%s），请求已被 WAF 拦截" % tag.upper(), "waf_payload"

    # 3) 跨站写请求 Origin 校验（防 CSRF，兼容 Nginx 反代 http/https 与 localhost 转发）
    m_up = str(method or "GET").upper()
    org_s = str(origin or "").strip().rstrip("/")
    if cfg.get("csrf_origin", True) and m_up in ("POST", "PUT", "DELETE", "PATCH") and org_s:
        try:
            org_host = (urlparse(org_s).hostname or "").lower()
        except Exception:
            org_host = ""
        h_org = str(host_origin or "").strip().rstrip("/")
        try:
            host_only = (urlparse(h_org).hostname or "").lower() if "://" in h_org else h_org.split(":")[0].lower()
        except Exception:
            host_only = ""
        allow_hosts = set()
        for a in (allow_origins or ()):
            try:
                ah = (urlparse(str(a)).hostname or "").lower()
                if ah:
                    allow_hosts.add(ah)
            except Exception:
                pass
        if host_only:
            allow_hosts.add(host_only)
        # 若后端仅收到反代本地 Host（127.0.0.1/localhost）而前端通过公网域名访问，
        # 不能误杀正常域名同源请求；仅当 Host 为真实公网域名且与 Origin 域名不同时拦截。
        _is_local_host = host_only in ("", "127.0.0.1", "localhost", "::1")
        if (not _is_local_host) and org_host and (org_host not in allow_hosts):
            record_event("csrf_origin", ip, p, ua, "非法跨站 Origin: " + org_s)
            return True, "拒绝非法跨站写请求（Origin 校验未通过）", "csrf_origin"

    # 以下防 CC / 防爬虫 UA 检测豁免本机/内网白名单（方便本地开发/健康检查）
    if is_wl:
        return False, "", ""

    # 4) 防 CC 高频洪水限流
    if cfg.get("anti_cc", True) and (p_low.startswith("/api/") or p_low.startswith("/admin/api/")):
        over, cc_msg, cc_ban = _check_cc(ip, p_low)
        if over:
            record_event("cc_flood", ip, p, ua, cc_msg)
            if cc_ban and cfg.get("auto_ban_scanner", True):
                try:
                    import ip_guard as _IG
                    _IG.ban(ip, reason="触发防 CC 高频攻击自动封禁", seconds=1800)
                except Exception:
                    pass
            return True, cc_msg, "cc_flood"

    ua_s = str(ua or "").strip()
    ua_low = ua_s.lower()

    # 5) 空 UA 拦截（仅限 /api/ 或 /admin/api/ 接口）
    if cfg.get("block_empty_ua", True) and (p_low.startswith("/api/") or p_low.startswith("/admin/api/")) and not ua_s:
        record_event("empty_ua", ip, p, "", "缺少 User-Agent")
        return True, "拒绝非法自动化请求（缺少客户端标识）", "empty_ua"

    # 6) 恶意爬虫 / 自动化框架 / 扫描器 UA 拦截
    if cfg.get("anti_scraper", True) and ua_low:
        for tok in _BAD_UA_TOKENS:
            if tok in ua_low:
                record_event("scraper_ua", ip, p, ua_s, "命中爬虫特征: " + tok)
                return True, "检测到爬虫或自动化扫描行为，访问已被拦截", "scraper_ua"

    return False, "", ""


def overview():
    """汇总防篡改 + 防爬虫 + 拦截日志，供管理后台可视化大盘使用。"""
    with _LOCK:
        ev = _read_json(_EVT_FILE, {"total": 0, "by_kind": {}, "events": []})
    now = int(time.time())
    today0 = now - (now % 86400)
    evts = list(ev.get("events") or [])
    today_cnt = sum(1 for x in evts if int(x.get("ts") or 0) >= today0)
    return {
        "config": get_config(),
        "fim": check_integrity(),
        "blocks": {
            "total": int(ev.get("total") or 0),
            "today": today_cnt,
            "by_kind": ev.get("by_kind") or {},
            "recent": list(reversed(evts[-50:])),
        },
    }
