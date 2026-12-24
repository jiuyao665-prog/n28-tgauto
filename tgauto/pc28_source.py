# -*- coding: utf-8 -*-
"""
pc28.cn 开奖数据源
真实站点: https://dexdsm34mds-dfj34cmbdovosdk-g4359fdklck33.com
接口:     GET /api/checkData?type=jnd28

字段说明(实测):
  qishu  期号
  time   开奖时间 "MM-DD HH:MM:SS"
  num1/2/3 三个骰子点数(字符串)
  color  0=绿 1=红 2=蓝 (按和值)
  sum    和值(字符串, 前导0) -> 玩法结果
  next   下一期开奖的 unix 时间戳

用法:
    from pc28_source import get_latest, get_next_issue_info, fetch_issue
"""
import time
import json
import re
import os
import socket
import ipaddress
import threading
import urllib.request
import urllib.error
import urllib.parse

# 显式可信上游域名白名单（可通过 N28_PC28_HOSTS 逗号分隔追加），彻底禁用不可信 HTML 抓取 SSRF
_EXTRA_HOSTS = [
    h.strip().lower() for h in (os.environ.get("N28_PC28_HOSTS") or "").split(",")
    if h.strip() and re.match(r"^[a-zA-Z0-9][a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}$", h.strip())
]
_MAX_RESP_BYTES = 2 * 1024 * 1024

# ---------------------------------------------------------------------------
# 多源容灾
#   1) 静态候选：历史已知的真实 API 域名（按可用性排序）
#   2) 自动发现：请求跳板页 pc28.cn -> 跟随跳转 -> 落地页里提取真实域名
#   3) 结果校验：必须拿到合法 issue 数组才算成功，否则继续试下一个源
#   4) 域名缓存：把跑通的域名落盘，下次优先用（避免每次都探测）
# ---------------------------------------------------------------------------

# 当前正在用（曾实测 200）
BASE = "https://dexdsm34mds-dfj34cmbdovosdk-g4359fdklck33.com/api"

# 历史已知 / 候选真实域名（不带 /api）
CANDIDATE_HOSTS = [
    "dexdsm34mds-dfj34cmbdovosdk-g4359fdklck33.com",
]

# 跳板页：会 301 到当前活跃域名，落地页里含真实 API 域名
RELAY_URLS = [
    "https://pc28.cn/",
]

# 从落地页 HTML 里提取候选域名的正则
_HOST_RE = re.compile(r'https?://([a-zA-Z0-9][a-zA-Z0-9.\-]+\.[a-zA-Z]{2,})')

# 已知的跳板/无效域名，提取时排除
_HOST_BLACKLIST = {
    "pc28.cn", "www.pc28.cn",
}

# 域名缓存文件（与脚本同目录）
_CACHE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                           "pc28_host_cache.json")

_lock = threading.Lock()
# 运行时已知可用域名（含自动发现的）
_known_hosts = list(CANDIDATE_HOSTS)
# 最近一次成功的 host
_active_host = CANDIDATE_HOSTS[0] if CANDIDATE_HOSTS else None

TYPES = ["jnd28", "hash28", "hk28", "twbg28", "jnd28a", "jnd28b"]
PERIOD_BY_TYPE = {"jnd28": 210, "hash28": 99}


def period_of(game_type="jnd28"):
    return int(PERIOD_BY_TYPE.get(str(game_type or "jnd28").lower(), PERIOD_SEC))

HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Linux; Android 13) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/120.0.0.0 Mobile Safari/537.36"),
    "Referer": "https://" + (_active_host or "") + "/",
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "zh-CN,zh;q=0.9",
}

COLOR_NAME = {0: "绿", 1: "红", 2: "蓝"}


# ---------------------------------------------------------------------------
# 域名发现与缓存
# ---------------------------------------------------------------------------

def _load_host_cache():
    """读取落盘的可用域名，失败静默返回空列表"""
    try:
        with open(_CACHE_FILE, "r", encoding="utf-8") as f:
            d = json.load(f)
        hosts = d.get("hosts") or []
        return [h for h in hosts if isinstance(h, str) and h]
    except Exception:
        return []


def _save_host_cache():
    """把当前已知域名列表原子落盘，失败静默"""
    try:
        tmp = "%s.%d.tmp" % (_CACHE_FILE, os.getpid())
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"ts": int(time.time()), "hosts": _known_hosts}, f)
        os.replace(tmp, _CACHE_FILE)
    except Exception:
        pass


_PUBLIC_HOST_CACHE = {}   # host -> (ts, bool)
_PUBLIC_HOST_TTL = 300.0


def _is_public_host(host):
    """校验主机名解析结果不含私网/回环/链路本地/保留 IP，防止 SSRF 与 DNS 重绑定（带 300s 缓存）。"""
    h = str(host or "").strip().lower()
    if not h or not re.match(r"^[a-z0-9][a-z0-9.\-]{1,250}\.[a-z]{2,24}$", h):
        return False
    now = time.time()
    hit = _PUBLIC_HOST_CACHE.get(h)
    if hit is not None and (now - hit[0]) < _PUBLIC_HOST_TTL:
        return hit[1]
    try:
        infos = socket.getaddrinfo(h, 443, type=socket.SOCK_STREAM)
    except Exception:
        return False
    if not infos:
        return False
    for fam, _, _, _, sockaddr in infos:
        ip_s = sockaddr[0]
        try:
            addr = ipaddress.ip_address(ip_s)
            if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
                addr = addr.ipv4_mapped
            if (addr.is_private or addr.is_loopback or addr.is_link_local
                    or addr.is_multicast or addr.is_reserved or addr.is_unspecified):
                _PUBLIC_HOST_CACHE[h] = (now, False)
                return False
        except ValueError:
            _PUBLIC_HOST_CACHE[h] = (now, False)
            return False
    _PUBLIC_HOST_CACHE[h] = (now, True)
    return True


def _extract_hosts_from_page(url, timeout=10):
    """安全加固：已禁用从外部跳板 HTML 动态抓取任意主机（防止 SSRF 与开奖数据投毒）。"""
    return []


def discover_hosts(timeout=10):
    """安全加固：仅使用显式白名单域名，不从外部网页动态抓取任意主机。"""
    return []


def get_candidate_hosts():
    """返回显式白名单内的候选域名（静态候选 + N28_PC28_HOSTS 环境变量）。"""
    ordered = []
    for h in list(CANDIDATE_HOSTS) + list(_EXTRA_HOSTS):
        hl = str(h or "").strip().lower()
        if hl and hl not in ordered:
            ordered.append(hl)
    if _active_host and _active_host in ordered:
        ordered.remove(_active_host)
        ordered.insert(0, _active_host)
    return ordered


def _set_active(host):
    global _active_host
    with _lock:
        _active_host = host
        _known_hosts_local = list(_known_hosts)
        if host not in _known_hosts_local:
            _known_hosts_local.insert(0, host)
            _known_hosts[:] = _known_hosts_local
    _save_host_cache()
    HEADERS["Referer"] = "https://%s/" % host

def is_settled(it):
    """【mk73】判断一条开奖记录是否为「真实已开奖」结果。

    背景：用户反馈「下注还没开奖就提示赢了/输了」。
    上游 checkData 在开奖前会返回**占位记录**（期号有了，但三个点数还没出来）。
    这些占位被下游当成真实开奖去判大小单双 → 立刻算出输赢并写记录，
    而此刻当期根本没开奖。前端「最近下注」于是出现提前显示结果、金额对不上。

    ⚠️ 实测校准（务必按真实数据结构判断，不能拍脑袋）：
      上游字段样例：{"qishu":"3492587","time":"10-11 08:02:00",
                     "num1":"6","num2":"1","num3":"2","sum":"09","next":...}
      · 骰子面是 **0~9**（不是 1~6），故和值合法范围是 **0~27**
      · sum 是**字符串且带前导零**（"09"/"05"），必须 int() 后再比
      · 三数全 0（和值 0）是**合法开奖**，不能当成未开奖
    因此判据只能落在「三个点数是否齐全且自洽」上：
      1) num1/num2/num3 必须都存在、可解析、且均在 0~9
      2) sum 必须存在且等于三数之和（防上游半更新状态）
      3) sum 落在 0~27
    任一不满足 → 视为「还没开奖」，调用方应跳过结算、等下一轮刷新。
    """
    if not isinstance(it, dict):
        return False
    # 1) 三个点数必须齐全且合法
    try:
        nums = []
        for k in ("num1", "num2", "num3"):
            v = it.get(k)
            if v is None or str(v).strip() == "":
                return False
            vi = int(v)
            if vi < 0 or vi > 9:
                return False
            nums.append(vi)
    except Exception:
        return False
    # 2) sum 必须存在且与三数一致
    try:
        s = it.get("sum")
        if s is None or str(s).strip() == "":
            return False
        s = int(s)
    except Exception:
        return False
    if s < 0 or s > 27:
        return False
    if s != sum(nums):
        return False
    return True


def _valid_payload(d):
    """校验返回是否是可用的开奖数据"""
    if not isinstance(d, dict):
        return False
    issues = d.get("issue")
    if not isinstance(issues, list) or not issues:
        return False
    first = issues[0]
    if not isinstance(first, dict):
        return False
    # 必须有期号和和值
    if not first.get("qishu") or first.get("sum") is None:
        return False
    return True


# ---------------------------------------------------------------------------
# 底层请求
# ---------------------------------------------------------------------------

class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(req.full_url, code, "redirects disabled", headers, fp)


_OPENER = urllib.request.build_opener(_NoRedirect())

_HTTP_SESSION = None
_HTTP_SESS_LOCK = threading.Lock()


def _get_session():
    """复用持久化 requests.Session（HTTP/1.1 Keep-Alive 连接池 + 共享 SSLContext，免每次重握手与重读 CA）。"""
    global _HTTP_SESSION
    if _HTTP_SESSION is not None:
        return _HTTP_SESSION
    with _HTTP_SESS_LOCK:
        if _HTTP_SESSION is None:
            try:
                import requests as _req
                from requests.adapters import HTTPAdapter
                s = _req.Session()
                ad = HTTPAdapter(pool_connections=6, pool_maxsize=12, max_retries=0)
                s.mount("https://", ad)
                s.mount("http://", ad)
                _HTTP_SESSION = s
            except Exception:
                _HTTP_SESSION = False
    return _HTTP_SESSION


def _get(url, timeout=12, headers=None):
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "https" or not _is_public_host(parsed.hostname):
        raise ValueError("blocked upstream url")
    sess = _get_session()
    if sess:
        r = sess.get(url, headers=headers or HEADERS, timeout=timeout, allow_redirects=False)
        if 300 <= r.status_code < 400:
            raise urllib.error.HTTPError(url, r.status_code, "redirects disabled", r.headers, None)
        r.raise_for_status()
        data = r.content
        if len(data) > _MAX_RESP_BYTES:
            raise ValueError("upstream response too large")
        return data.decode("utf-8", "ignore")
    req = urllib.request.Request(url, headers=headers or HEADERS)
    with _OPENER.open(req, timeout=timeout) as r:
        data = r.read(_MAX_RESP_BYTES + 1)
        if len(data) > _MAX_RESP_BYTES:
            raise ValueError("upstream response too large")
        return data.decode("utf-8", "ignore")


def _fetch_from_host(host, game_type, timeout):
    gt = str(game_type or "jnd28").strip()
    if gt not in TYPES:
        raise ValueError("unsupported game_type: %s" % gt)
    if not _is_public_host(host):
        raise ValueError("untrusted host: %s" % host)
    url = "https://%s/api/checkData?type=%s" % (host, urllib.parse.quote(gt, safe=""))
    raw = _get(url, timeout)
    d = json.loads(raw)
    if not _valid_payload(d):
        raise ValueError("invalid payload from %s" % host)
    return d


def fetch_issue(game_type="jnd28", timeout=12, limit=None):
    """多源容灾获取开奖结果（支持 jnd28 / hash28 双模式彻底隔离）。"""
    gt = str(game_type or "jnd28").strip().lower()
    if gt == "hash28":
        import hash28_source as _H28
        d = _H28.fetch_issue(timeout=timeout, limit=limit)
        issues = d.get("issue") or []
        if issues:
            _snapshot_ok(issues[0], game_type="hash28")
        return d

    _now = time.time()
    with _FETCH_LOCK:
        _hit = _FETCH_CACHE.get(gt)
    _hit_age = (_now - float(_hit.get("ts") or 0)) if _hit else 1e9
    if _fail_active(gt):
        if _hit and _hit_age <= STALE_MAX_SEC:
            return _hit.get("data")
        raise IOError("开奖源熔断中（剩 %.0fs），跳过本轮重试" % _fail_left(gt))
    if _hit and _hit_age < _FETCH_TTL:
        return _hit.get("data")

    errors = []

    hosts = get_candidate_hosts()
    if _active_host and hosts and hosts[0] != _active_host:
        hosts.insert(0, _active_host)
    for host in hosts:
        try:
            d = _fetch_from_host(host, gt, timeout)
            if host != _active_host:
                _set_active(host)
            _fail_clear(gt)
            with _FETCH_LOCK:
                _FETCH_CACHE[gt] = {"ts": time.time(), "data": d}
            return d
        except Exception as e:
            errors.append("%s: %r" % (host, e))

    msg = "所有开奖源均不可用: " + "; ".join(errors[:6]) if errors else "所有开奖源均不可用"
    _fail_mark(msg, gt)
    raise IOError(msg)


# ---------------------------------------------------------------------------
# pc28.ai 真实遗漏接口（来源：https://pc28.ai 网页 ajax.php）
#   POST /ajax.php  action=GetMissedData&cztype=xsjnd
#   返回 [{s0:226, s1:182, ..., s27:925, ...}] —— 每个和值距今多少期未开
#   这是站点自己统计的真实遗漏，与源站历史深度一致，远优于本地样本推断。
# ---------------------------------------------------------------------------
PC28AI_HOST = "pc28.ai"
PC28AI_CZTYPE = "xsjnd"          # 加拿大28（站点内部代号）


def fetch_missed(timeout=12, game_type="jnd28"):
    """取 0..27 遗漏表：jnd28 走 pc28.ai，hash28 走独立本地哈希28数据集计算。"""
    if str(game_type or "jnd28").strip().lower() == "hash28":
        return None
    url = "https://%s/ajax.php" % PC28AI_HOST
    body = ("action=GetMissedData&cztype=" + PC28AI_CZTYPE).encode("utf-8")
    req = urllib.request.Request(url, data=body, method="POST")
    for k, v in HEADERS.items():
        req.add_header(k, v)
    req.add_header("Content-Type", "application/x-www-form-urlencoded")
    req.add_header("X-Requested-With", "XMLHttpRequest")
    req.add_header("Referer", "https://%s/" % PC28AI_HOST)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read().decode("utf-8", "ignore")
    except Exception as e:
        print("pc28ai missed error:", repr(e))
        return None
    try:
        arr = json.loads(raw)
    except Exception:
        return None
    if not isinstance(arr, list) or not arr:
        return None
    item = arr[0]
    if not isinstance(item, dict):
        return None
    vals = {}
    for i in range(28):
        key = "s%d" % i
        if key in item:
            try:
                vals[i] = int(item[key])
            except Exception:
                pass
    if len(vals) < 28:
        return None
    return {"values": vals, "raw": item, "source": "pc28.ai"}


def get_latest(game_type="jnd28", timeout=12):
    """返回最新一期 dict (含 next 时间戳); 失败返回 None"""
    try:
        d = fetch_issue(game_type, timeout)
        issues = d.get("issue") or []
        if not issues:
            return None
        _snapshot_ok(issues[0], game_type=game_type)
        return issues[0]
    except Exception as e:
        print("pc28 fetch error[%s]:" % game_type, repr(e))
        return None


def get_history(game_type="jnd28", limit=100, timeout=12):
    """【mk73】返回历史开奖，并过滤掉「占位/未开奖」记录。"""
    try:
        d = fetch_issue(game_type, timeout, limit=limit)
        issues = d.get("issue") or []
        out = [x for x in issues if is_settled(x)]
        if issues and not out:
            return []
        return out[:limit]
    except Exception as e:
        print("pc28 fetch error[%s]:" % game_type, repr(e))
        return []


def get_next_issue_info(game_type="jnd28", timeout=12):
    """返回 (下一期期号, 距下期开奖剩余秒数)，按 game_type 独立周期外推。"""
    gt = str(game_type or "jnd28").strip().lower()
    per = period_of(gt)
    cur = get_latest(gt, timeout)
    if not cur:
        _ei, _el = _extrapolate(gt)
        if _ei:
            return _ei, _el
        return None, None
    try:
        nxt_issue = str(int(cur["qishu"]) + 1)
    except Exception:
        nxt_issue = "?"
    left = None
    try:
        left = int(cur["next"]) - int(time.time())
    except Exception:
        pass
    if left is None or left <= 0:
        try:
            _q = int(cur["qishu"])
            _nx = int(cur["next"])
            _now = int(time.time())
            guard = 0
            while _nx <= _now and guard < 100:
                _nx += per
                _q += 1
                guard += 1
            if _nx > _now:
                return str(_q + 1), int(_nx - _now)
        except Exception:
            pass
        _ei, _el = _extrapolate(gt)
        if _ei:
            return _ei, _el
    return nxt_issue, left


PERIOD_SEC = 210                      # jnd28 默认 210 秒；hash28 由 period_of("hash28")=99
_LAST_OK_BY_TYPE = {}                 # game_type -> {"qishu", "next", "ts"}
_LAST_OK = {"qishu": None, "next": None, "ts": 0.0}
_MAX_EXTRAPOLATE = 3
_OK_LOCK = threading.Lock()

FAIL_COOLDOWN = 20.0
_FAIL_LOCK = threading.Lock()
_FAIL_BY_TYPE = {}                    # game_type -> {"until", "reason"}
_FAIL_STATE = {"until": 0.0, "reason": ""}

_FETCH_TTL = 2.0
STALE_MAX_SEC = 600
_FETCH_LOCK = threading.Lock()
_FETCH_CACHE = {}


def _fail_bucket(game_type="jnd28"):
    gt = str(game_type or "jnd28").strip().lower()
    b = _FAIL_BY_TYPE.get(gt)
    if b is None:
        b = _FAIL_STATE if gt == "jnd28" else {"until": 0.0, "reason": ""}
        _FAIL_BY_TYPE[gt] = b
    return b


def _fail_active(game_type="jnd28"):
    if str(game_type or "jnd28").strip().lower() == "hash28":
        try:
            import hash28_source as _H28
            return bool(_H28.fail_state().get("cooling"))
        except Exception:
            return False
    with _FAIL_LOCK:
        return time.time() < float(_fail_bucket(game_type).get("until") or 0)


def _fail_left(game_type="jnd28"):
    if str(game_type or "jnd28").strip().lower() == "hash28":
        try:
            import hash28_source as _H28
            return float(_H28.fail_state().get("left") or 0.0)
        except Exception:
            return 0.0
    with _FAIL_LOCK:
        return max(0.0, float(_fail_bucket(game_type).get("until") or 0) - time.time())


def _fail_mark(reason, game_type="jnd28"):
    with _FAIL_LOCK:
        b = _fail_bucket(game_type)
        b["until"] = time.time() + FAIL_COOLDOWN
        b["reason"] = str(reason)[:300]


def _fail_clear(game_type="jnd28"):
    with _FAIL_LOCK:
        b = _fail_bucket(game_type)
        b["until"] = 0.0
        b["reason"] = ""


def fail_state(game_type="jnd28"):
    """供接口/页面展示当前模式的上游状态。"""
    if str(game_type or "jnd28").strip().lower() == "hash28":
        try:
            import hash28_source as _H28
            return _H28.fail_state()
        except Exception:
            pass
    with _FAIL_LOCK:
        b = _fail_bucket(game_type)
        return {"cooling": time.time() < float(b.get("until") or 0),
                "left": max(0.0, float(b.get("until") or 0) - time.time()),
                "reason": b.get("reason") or ""}


def _snapshot_ok(cur, game_type="jnd28"):
    """按模式记录一次成功的上游读数（供后续外推，双模式互不覆盖）。"""
    gt = str(game_type or "jnd28").strip().lower()
    try:
        q = int(cur.get("qishu"))
        nx = int(cur.get("next"))
    except Exception:
        return
    with _OK_LOCK:
        rec = _LAST_OK if gt == "jnd28" else _LAST_OK_BY_TYPE.setdefault(gt, {"qishu": None, "next": None, "ts": 0.0})
        rec["qishu"] = q
        rec["next"] = nx
        rec["ts"] = float(time.time())
        _LAST_OK_BY_TYPE[gt] = rec


def _cache_fresh(max_periods=_MAX_EXTRAPOLATE, game_type="jnd28"):
    gt = str(game_type or "jnd28").strip().lower()
    per = period_of(gt)
    with _OK_LOCK:
        rec = _LAST_OK_BY_TYPE.get(gt) or (_LAST_OK if gt == "jnd28" else None)
        if not rec:
            return None
        q, nx, ts = rec.get("qishu"), rec.get("next"), rec.get("ts")
    if q is None or nx is None or not ts:
        return None
    if time.time() - ts > per * max_periods + 60:
        return None
    return {"qishu": q, "next": nx, "snap_ts": ts}


def _extrapolate(game_type="jnd28"):
    """用该模式快照按模式周期外推到「当前时刻之后的下一期」。"""
    gt = str(game_type or "jnd28").strip().lower()
    per = period_of(gt)
    c = _cache_fresh(game_type=gt)
    if not c:
        return None, None
    now = int(time.time())
    nxt_issue = c["qishu"] + 1
    nx = int(c["next"])
    guard = 0
    while nx <= now and guard < 100:
        nx += per
        nxt_issue += 1
        guard += 1
    if nx <= now:
        return None, None
    return str(nxt_issue), int(nx - now)


def format_issue(it):
    """格式化成一行文本"""
    if not it:
        return "无数据"
    cn = COLOR_NAME.get(it.get("color"), "?")
    return "第%s期 %s 开奖 %s+%s+%s 和值%s [%s] 时间%s" % (
        it.get("qishu", "?"),
        cn,
        it.get("num1", "?"), it.get("num2", "?"), it.get("num3", "?"),
        it.get("sum", "?"),
        cn,
        it.get("time", "?"),
    )


def format_reply(it):
    """给 TG 群的简短播报格式"""
    if not it:
        return "暂无开奖数据"
    cn = COLOR_NAME.get(it.get("color"), "?")
    return ("🎲 pc28 开奖\n"
            "期号：%s\n"
            "结果：%s+%s+%s = %s\n"
            "单双：%s　大小：%s　颜色：%s\n"
            "时间：%s" % (
                it.get("qishu", "?"),
                it.get("num1", "?"), it.get("num2", "?"), it.get("num3", "?"),
                it.get("sum", "?"),
                _odd_even(it.get("sum")),
                _big_small(it.get("sum")),
                cn,
                it.get("time", "?"),
            ))


def _odd_even(s):
    try:
        return "单" if int(s) % 2 else "双"
    except Exception:
        return "?"


def _big_small(s):
    try:
        v = int(s)
        return "大" if v >= 14 else "小"
    except Exception:
        return "?"


if __name__ == "__main__":
    it = get_latest("jnd28")
    print(format_issue(it))
    print(format_reply(it))
    ni, left = get_next_issue_info("jnd28")
    print("下期:", ni, "剩余秒:", left)