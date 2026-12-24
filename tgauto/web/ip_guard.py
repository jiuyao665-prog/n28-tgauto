# -*- coding: utf-8 -*-
"""ip_guard.py —— 全站 IP 封禁与阶梯安全防护引擎

能力：
  1. 跨进程持久化（ip_bans.json，原子写 + (mtime_ns, size) 热重载），
     主站 (api.py) 与管理后台 (admin_site.py) 实时共享封禁表、阶梯记录与安全策略。
  2. 密码输错自动封禁 + 阶梯处罚（默认连续错 3 次自动封禁）：
     第 1 阶梯 15 分钟 → 第 2 阶梯 60 分钟 → 第 3 阶梯 6 小时 → 第 4 阶梯 24 小时 → 第 5 阶梯 永久封禁。
  3. 高频请求防刷（CC/洪泛）与 4xx/5xx 异常探测自动封禁。
  4. 管理员可自定义阈值、阶梯时长、IP 白名单，支持手动限时/永久封禁与解封清零阶梯。
"""
import ipaddress
import json
import os
import threading
import time

DEFAULT_BAN_SEC = 24 * 3600

DEFAULT_POLICY = {
    "enabled": True,
    "login_max_fails": 3,                       # 密码连续输错 3 次触发自动封禁
    "login_window_sec": 600,                    # 失败统计窗口（秒，默认 10 分钟）
    "ban_tiers_min": [15, 60, 360, 1440, 0],    # 阶梯封禁时长（分钟，0=永久）
    "strike_decay_hours": 168,                  # 无新违规多少小时后阶梯清零（默认 7 天）
    "rate_window_sec": 60,                      # 请求频控窗口（秒）
    "rate_max": 1800,                           # 窗口内最大请求数（放宽以兼容正常轮询/多标签页）
    "rate_ban_min": 5,                          # 触发频控封禁分钟数
    "err_window_sec": 300,                      # 异常探测窗口（秒）
    "err_max": 300,                             # 窗口内 4xx/5xx 最大次数（避免正常业务误封）
    "err_ban_min": 5,                           # 触发异常探测封禁分钟数
    "whitelist": [],                            # 自定义豁免 IP 列表
}

_DIR = os.path.dirname(os.path.abspath(__file__))
_FILE = os.path.join(_DIR, "ip_bans.json")

_LOCK = threading.RLock()
_CACHE = {"sig": None, "data": {}}

_WHITELIST_EXACT = {"127.0.0.1", "::1", "localhost", ""}
_WHITELIST_NETS = (
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("100.64.0.0/10"),
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("fc00::/7"),
    ipaddress.ip_network("fe80::/10"),
)

_HIT_LOCK = threading.RLock()
_HITS = {}          # ip -> [ts, ...]
_FAILS = {}         # ip -> [ts, ...]
_LOGIN_FAILS = {}   # ip -> [ts, ...]
_LAST_GC = [0.0]


def _blank():
    return {
        "bans": {},
        "strikes": {},
        "policy": dict(DEFAULT_POLICY),
        "updated_at": 0,
    }


def _norm_tiers(val):
    if isinstance(val, str):
        parts = [x.strip() for x in val.replace("，", ",").split(",") if x.strip() != ""]
    elif isinstance(val, (list, tuple)):
        parts = list(val)
    else:
        return list(DEFAULT_POLICY["ban_tiers_min"])
    out = []
    for p in parts[:10]:
        try:
            n = int(float(p))
            if n < 0:
                n = 0
            out.append(min(n, 365 * 24 * 60))
        except Exception:
            continue
    return out or list(DEFAULT_POLICY["ban_tiers_min"])


def _norm_whitelist(val):
    if isinstance(val, str):
        raw = [x.strip() for x in val.replace("，", ",").replace("\n", ",").split(",") if x.strip()]
    elif isinstance(val, (list, tuple)):
        raw = [str(x or "").strip() for x in val if str(x or "").strip()]
    else:
        return []
    out, seen = [], set()
    for item in raw[:200]:
        try:
            ip_s = str(ipaddress.ip_address(item))
        except ValueError:
            continue
        if ip_s not in seen:
            seen.add(ip_s)
            out.append(ip_s)
    return out


# 锁死不可更改的核心梯度处罚规则
LOCKED_POLICY_FIELDS = {
    "enabled": True,
    "login_max_fails": 3,
    "login_window_sec": 600,
    "ban_tiers_min": [15, 60, 360, 1440, 0],
    "strike_decay_hours": 168,
}


def _norm_policy(raw):
    p = dict(DEFAULT_POLICY)
    if isinstance(raw, dict):
        for k, lo, hi in (
            ("rate_window_sec", 10, 600),
            ("rate_max", 20, 10000),
            ("rate_ban_min", 1, 24 * 60 * 30),
            ("err_window_sec", 30, 3600),
            ("err_max", 10, 2000),
            ("err_ban_min", 1, 24 * 60 * 30),
        ):
            if k in raw and raw[k] not in (None, ""):
                try:
                    p[k] = max(lo, min(hi, int(float(raw[k]))))
                except Exception:
                    pass
        if "whitelist" in raw:
            p["whitelist"] = _norm_whitelist(raw["whitelist"])
    # 强制锁死核心梯度处罚参数，任何接口或外部修改均无法覆盖
    p["enabled"] = True
    p["login_max_fails"] = LOCKED_POLICY_FIELDS["login_max_fails"]
    p["login_window_sec"] = LOCKED_POLICY_FIELDS["login_window_sec"]
    p["ban_tiers_min"] = list(LOCKED_POLICY_FIELDS["ban_tiers_min"])
    p["strike_decay_hours"] = LOCKED_POLICY_FIELDS["strike_decay_hours"]
    p["locked_tiers"] = True
    return p


def _load():
    """读磁盘，带 (mtime_ns, size) 缓存，避免同秒跨进程写漏检。"""
    try:
        st = os.stat(_FILE)
    except FileNotFoundError:
        _CACHE["sig"] = None
        _CACHE["data"] = {}
        return _blank()
    except Exception:
        return _blank()
    sig = (getattr(st, "st_mtime_ns", st.st_mtime), st.st_size)
    if _CACHE["sig"] == sig and _CACHE["data"]:
        return _CACHE["data"]
    try:
        with open(_FILE, "r", encoding="utf-8") as f:
            d = json.load(f)
        if not isinstance(d, dict):
            d = _blank()
    except Exception:
        d = _blank()
    if not isinstance(d.get("bans"), dict):
        d["bans"] = {}
    if not isinstance(d.get("strikes"), dict):
        d["strikes"] = {}
    d["policy"] = _norm_policy(d.get("policy"))
    _CACHE["sig"] = sig
    _CACHE["data"] = d
    return d


def _save(d):
    """原子写。"""
    d["updated_at"] = int(time.time())
    tmp = "%s.%d.%d.tmp" % (_FILE, os.getpid(), threading.get_ident())
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(d, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, _FILE)
        try:
            os.chmod(_FILE, 0o600)
        except Exception:
            pass
        try:
            _st = os.stat(_FILE)
            _CACHE["sig"] = (getattr(_st, "st_mtime_ns", _st.st_mtime), _st.st_size)
            _CACHE["data"] = d
        except Exception:
            pass
        return True
    except Exception:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except Exception:
            pass
        return False


def _gc(d):
    """清掉已过期的封禁（永久封禁 expires=0 保留）和已过衰减期的违规阶梯。"""
    now = int(time.time())
    changed = 0
    dead = []
    for ip, it in (d.get("bans") or {}).items():
        try:
            exp = int(it.get("expires") or 0)
        except Exception:
            exp = 0
        if exp > 0 and exp <= now:
            dead.append(ip)
    for ip in dead:
        d["bans"].pop(ip, None)
        changed += 1

    decay_sec = int((d.get("policy") or {}).get("strike_decay_hours") or 168) * 3600
    old_st = []
    for ip, st in (d.get("strikes") or {}).items():
        if not isinstance(st, dict) or (now - int(st.get("last_ts") or 0)) > decay_sec:
            old_st.append(ip)
    for ip in old_st:
        d["strikes"].pop(ip, None)
        changed += 1
    return changed


def get_policy():
    with _LOCK:
        return dict(_load().get("policy") or DEFAULT_POLICY)


def save_policy(patch):
    with _LOCK:
        d = _load()
        cur = dict(d.get("policy") or DEFAULT_POLICY)
        if isinstance(patch, dict):
            cur.update(patch)
        d["policy"] = _norm_policy(cur)
        _save(d)
        return dict(d["policy"])


def _fmt_dur_min(mins):
    if mins <= 0:
        return "永久封禁"
    if mins < 60:
        return "%d 分钟" % mins
    if mins % 1440 == 0:
        return "%d 天" % (mins // 1440)
    if mins % 60 == 0:
        return "%d 小时" % (mins // 60)
    return "%d 分钟" % mins


def ban(ip, reason="", seconds=DEFAULT_BAN_SEC, tier=0):
    """封禁一个 IP。seconds<=0 表示永久。返回 (ok, msg)。"""
    ip = str(ip or "").strip()
    if not ip:
        return False, "IP 不能为空"
    try:
        sec = int(seconds)
    except Exception:
        sec = DEFAULT_BAN_SEC
    with _LOCK:
        d = _load()
        _gc(d)
        now = int(time.time())
        exp = 0 if sec <= 0 else now + sec
        d["bans"][ip] = {
            "ip": ip,
            "reason": str(reason or "管理员手动封禁"),
            "banned_at": now,
            "expires": exp,
            "permanent": exp == 0,
            "tier": int(tier or 0),
        }
        if not _save(d):
            return False, "写入失败"
    if exp == 0:
        return True, "已永久封禁 %s" % ip
    return True, "已封禁 %s（%s）" % (ip, _fmt_dur_min(max(1, sec // 60)))


def unban(ip, reset_strikes=True):
    """解封 IP（默认同时清零其阶梯处罚记录）。返回 (ok, msg)。"""
    ip = str(ip or "").strip()
    if not ip:
        return False, "IP 不能为空"
    with _LOCK:
        d = _load()
        had_ban = ip in (d.get("bans") or {})
        had_strike = ip in (d.get("strikes") or {})
        if not had_ban and not had_strike:
            return False, "该 IP 未被封禁"
        d["bans"].pop(ip, None)
        if reset_strikes:
            d["strikes"].pop(ip, None)
        if not _save(d):
            return False, "写入失败"
    with _HIT_LOCK:
        _LOGIN_FAILS.pop(ip, None)
    return True, "已解封 %s" % ip


def unban_all(include_permanent=False):
    """一键清空临时封禁（可选含永久封禁）。返回清理条数。"""
    with _LOCK:
        d = _load()
        bans = d.get("bans") or {}
        dead = [ip for ip, it in bans.items() if include_permanent or not it.get("permanent")]
        for ip in dead:
            bans.pop(ip, None)
            d.get("strikes", {}).pop(ip, None)
        if dead:
            _save(d)
    return len(dead)


def is_banned(ip):
    """查询是否被封。返回 (banned, reason)。"""
    ip = str(ip or "").strip()
    if not ip:
        return False, ""
    with _LOCK:
        d = _load()
        it = (d.get("bans") or {}).get(ip)
    if not it:
        return False, ""
    try:
        exp = int(it.get("expires") or 0)
    except Exception:
        exp = 0
    now = int(time.time())
    if exp > 0 and exp <= now:
        return False, ""
    return True, str(it.get("reason") or "已被限制访问")


def list_bans():
    """列出所有有效封禁。"""
    with _LOCK:
        d = _load()
        if _gc(d) > 0:
            _save(d)
        items = list((d.get("bans") or {}).values())
        strikes = d.get("strikes") or {}
    items.sort(key=lambda x: int(x.get("banned_at") or 0), reverse=True)
    now = int(time.time())
    out = []
    for it in items:
        ip = it.get("ip")
        exp = int(it.get("expires") or 0)
        st = strikes.get(ip) or {}
        out.append({
            "ip": ip,
            "reason": it.get("reason") or "",
            "banned_at": int(it.get("banned_at") or 0),
            "expires": exp,
            "permanent": exp == 0,
            "left_sec": 0 if exp == 0 else max(0, exp - now),
            "tier": int(it.get("tier") or st.get("count") or 0),
        })
    return out


def stats():
    """统计。"""
    items = list_bans()
    now = int(time.time())
    today0 = now - (now % 86400)
    perm = sum(1 for x in items if x.get("permanent"))
    today = sum(1 for x in items if int(x.get("banned_at") or 0) >= today0)
    with _LOCK:
        d = _load()
        st_cnt = len(d.get("strikes") or {})
    return {
        "total": len(items),
        "permanent": perm,
        "temporary": len(items) - perm,
        "today": today,
        "strikes_active": st_cnt,
    }


def _prune(lst, window, now):
    if lst:
        cut = now - window
        lst[:] = [t for t in lst if t > cut]
    return lst


def _auto_gc(now, pol):
    if now - _LAST_GC[0] < 300:
        return
    _LAST_GC[0] = now
    for d, win in (
        (_HITS, pol["rate_window_sec"]),
        (_FAILS, pol["err_window_sec"]),
        (_LOGIN_FAILS, pol["login_window_sec"]),
    ):
        cut = now - win
        for ip in list(d.keys()):
            arr = [t for t in (d.get(ip) or ()) if t > cut]
            if arr:
                d[ip] = arr
            else:
                d.pop(ip, None)


def _whitelisted(ip):
    """是否豁免自动封禁（本机 / 内网 / 管理员自定义白名单）。"""
    ip = str(ip or "").strip()
    if ip in _WHITELIST_EXACT:
        return True
    try:
        pol = get_policy()
        if ip in (pol.get("whitelist") or ()):
            return True
    except Exception:
        pass
    try:
        addr = ipaddress.ip_address(ip)
        if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
            addr = addr.ipv4_mapped
        return any(addr in net for net in _WHITELIST_NETS)
    except ValueError:
        return False


def hit(ip, path="", status=200):
    """记一次请求，超频控或异常探测阈值则自动封禁。返回 (是否刚被封, 原因)。"""
    ip = str(ip or "").strip()
    if not ip or _whitelisted(ip):
        return False, ""
    pol = get_policy()
    if not pol.get("enabled", True):
        return False, ""
    now = time.time()
    reason = ""
    ban_min = pol["rate_ban_min"]

    with _HIT_LOCK:
        _auto_gc(now, pol)
        lst = _prune(_HITS.setdefault(ip, []), pol["rate_window_sec"], now)
        lst.append(now)
        if len(lst) >= pol["rate_max"]:
            reason = "请求过于频繁（%d 次/%d 秒）" % (len(lst), pol["rate_window_sec"])
            ban_min = pol["rate_ban_min"]
            _HITS.pop(ip, None)
        if not reason and int(status or 0) >= 400:
            fl = _prune(_FAILS.setdefault(ip, []), pol["err_window_sec"], now)
            fl.append(now)
            if len(fl) >= pol["err_max"]:
                reason = "异常探测过多（%d 次/%d 秒）" % (len(fl), pol["err_window_sec"])
                ban_min = pol["err_ban_min"]
                _FAILS.pop(ip, None)

    if not reason:
        return False, ""
    ok, _msg = ban(ip, reason, ban_min * 60)
    if ok:
        try:
            print("[ip_guard] 自动封禁 %s：%s（%d 分钟）" % (ip, reason, ban_min), flush=True)
        except Exception:
            pass
        return True, reason
    return False, ""


def login_fail(ip, source=""):
    """记一次密码错误，达到阈值（默认 3 次）即按阶梯自动封禁 IP。
    返回 (是否刚被封, 原因)。
    """
    ip = str(ip or "").strip()
    if not ip or _whitelisted(ip):
        return False, ""
    pol = get_policy()
    if not pol.get("enabled", True):
        return False, ""
    now = time.time()
    max_fails = int(pol.get("login_max_fails") or 3)
    win_sec = int(pol.get("login_window_sec") or 600)

    with _HIT_LOCK:
        _auto_gc(now, pol)
        lst = _prune(_LOGIN_FAILS.setdefault(ip, []), win_sec, now)
        lst.append(now)
        n = len(lst)
        if n < max_fails:
            return False, ""
        _LOGIN_FAILS.pop(ip, None)

    # 跨进程持久化阶梯累计（同一 IP 多次触发，处罚逐级递增直至永久封禁）
    with _LOCK:
        d = _load()
        _gc(d)
        st = d["strikes"].get(ip) if isinstance(d["strikes"].get(ip), dict) else {}
        tier = int(st.get("count") or 0) + 1
        d["strikes"][ip] = {"count": tier, "last_ts": int(now)}
        tiers = pol.get("ban_tiers_min") or DEFAULT_POLICY["ban_tiers_min"]
        mins = tiers[min(tier - 1, len(tiers) - 1)]
        sec = 0 if mins <= 0 else int(mins) * 60
        src_txt = ("[%s] " % source) if source else ""
        reason = "%s密码连续错误 %d 次（第 %d 阶梯：%s）" % (src_txt, n, tier, _fmt_dur_min(mins))
        exp = 0 if sec <= 0 else int(now) + sec
        d["bans"][ip] = {
            "ip": ip,
            "reason": reason,
            "banned_at": int(now),
            "expires": exp,
            "permanent": exp == 0,
            "tier": tier,
        }
        ok = _save(d)

    if ok:
        try:
            print("[ip_guard] 阶梯封禁 %s：%s" % (ip, reason), flush=True)
        except Exception:
            pass
        return True, reason
    return False, ""


def login_ok(ip):
    """登录成功 → 清掉该 IP 当前窗口内的密码失败计数（不影响已有历史阶梯）。"""
    ip = str(ip or "").strip()
    if not ip:
        return
    with _HIT_LOCK:
        _LOGIN_FAILS.pop(ip, None)


def counters():
    with _HIT_LOCK:
        return {
            "hits": len(_HITS),
            "fails": len(_FAILS),
            "login_fails": len(_LOGIN_FAILS),
        }
