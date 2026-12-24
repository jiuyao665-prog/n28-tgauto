# -*- coding: utf-8 -*-
"""hash28_source.py —— KK哈希28 独立开奖数据源（高速 JSON 主接口 + 官方频道灾备）

主数据源（高速 JSON API）：https://api.jnd.xn--fiqs8s/api/kj?limit=<N>
  · 单次请求最高支持拉取 1000 期完整连续开奖记录（开启 gzip 仅约 18 KB，延迟 ~0.3~0.6 秒）
  · 实时性高于 Telegram 网页预览，避免刮页限流与延迟，周期中位数约 99 秒（96~102 秒）
灾备数据源（官方频道兜底）：https://t.me/s/hx28kjw
  · 主接口临时异常时自动无缝切换兜底并按期号单调合并，防止期号回退；主接口恢复后自动切回
安全约束：
  · 仅允许访问显式 HTTPS 白名单域名（api.jnd.xn--fiqs8s / t.me / telegram.me）
  · 严格校验重定向目标域名、限制网络字节与解压后体积，防范 SSRF 与 gzip 炸弹
"""
import gzip
import html as _html
import json
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

BJ_TZ = timezone(timedelta(hours=8))

PRIMARY_API_BASE = "https://api.jnd.xn--fiqs8s/api/kj"
PRIMARY_URL = PRIMARY_API_BASE + "?limit=1000"
FALLBACK_URL = "https://t.me/s/hx28kjw"

SOURCE_BY_MODE = {
    "hash28": ("kkhash_api", PRIMARY_API_BASE, 99),
}
FALLBACK_BY_MODE = {
    "hash28": ("hx28kjw", FALLBACK_URL, 99),
}
ALLOWED_HOSTS = frozenset({"api.jnd.xn--fiqs8s", "t.me", "telegram.me"})

PERIOD_SEC = 99
DEFAULT_LIVE_LIMIT = 100
MAX_API_LIMIT = 1000
_MAX_WIRE_BYTES = 2 * 1024 * 1024
_MAX_BODY_BYTES = 4 * 1024 * 1024

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/html;q=0.9, */*;q=0.8",
    "Accept-Encoding": "gzip",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
}

_LOCK = threading.Lock()
_CACHES = {}
_CACHE_TTL = 2.0
_STALE_MAX_SEC = 600.0
_FAILS = {}
_FAIL_COOLDOWN = 6.0
_PRIMARY_FAILS = {}
_PRIMARY_COOLDOWN = 15.0

_RE_BLOCK = re.compile(
    r'data-post="([^"]+)"(.*?)(?=data-post="|\Z)', re.S
)
_RE_TEXT = re.compile(
    r'class="tgme_widget_message_text[^"]*"[^>]*>(.*?)</div>', re.S
)
_RE_DT = re.compile(r'datetime="([^"]+)"')
_RE_DRAW = re.compile(
    r'(\d{6,14})\s*期\s+(\d)\s*\+\s*(\d)\s*\+\s*(\d)\s*=\s*(\d{1,2})'
)
_RE_ETH = re.compile(r'ETH\s*第\s*(\d+)\s*块哈希[：:]\s*(0x[0-9a-fA-F]+)')
_RE_TRON = re.compile(r'TRON\s*第\s*(\d+)\s*块\s*blockID[：:]\s*([0-9a-fA-F]+)')
_RE_MD5 = re.compile(r'MD5[：:]\s*([0-9a-fA-F]{32})')
_RE_NEXT_ISSUE = re.compile(r'(?:哈希28\s*)?第\s*(\d{6,14})\s*期\s*开始')
_RE_NEXT_TIME = re.compile(r'封盘\s*(\d{2}:\d{2}:\d{2})[^0-9]*约\s*(\d{2}:\d{2}:\d{2})\s*开奖')
_RE_KK_NEXT_DT = re.compile(r'开奖时间[：:]\s*(\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2})')
_RE_KK_ETH_BLK = re.compile(r'ETH区块高度[：:]\s*(\d+)')
_RE_KK_TRON_BLK = re.compile(r'TRON区块高度[：:]\s*(\d+)')


def _norm_hmode(mode="hash28"):
    m = str(mode or "hash28").strip().lower()
    return m if m in SOURCE_BY_MODE else "hash28"


def _clamp_limit(limit, default=DEFAULT_LIVE_LIMIT):
    try:
        v = int(limit) if limit is not None else int(default)
    except Exception:
        v = int(default)
    return max(1, min(v, MAX_API_LIMIT))


def _sum_color(s):
    """对齐 PC28 波色编码：0=绿, 1=红, 2=蓝。"""
    s = int(s)
    if s in (0, 13, 14, 27):
        return 0
    if s % 3 == 1:
        return 0
    if s % 3 == 2:
        return 2
    return 1


def _http_get(url, timeout=10, retries=2):
    parsed = urllib.parse.urlparse(url)
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "https" or host not in ALLOWED_HOSTS:
        raise ValueError("blocked hash28 url: %s" % url)
    last_err = None
    for attempt in range(max(1, int(retries))):
        try:
            req = urllib.request.Request(url, headers=HEADERS)
            with urllib.request.urlopen(req, timeout=timeout) as r:
                final_host = (urllib.parse.urlparse(getattr(r, "url", url)).hostname or "").lower()
                if final_host not in ALLOWED_HOSTS:
                    raise ValueError("blocked redirect host: %s" % final_host)
                raw = r.read(_MAX_WIRE_BYTES + 1)
                if len(raw) > _MAX_WIRE_BYTES:
                    raise ValueError("response too large")
                ce = (r.headers.get("Content-Encoding") or "").strip().lower()
                if ce == "gzip" or (len(raw) >= 2 and raw[0] == 0x1F and raw[1] == 0x8B):
                    body_bytes = gzip.decompress(raw)
                    if len(body_bytes) > _MAX_BODY_BYTES:
                        raise ValueError("decompressed response too large")
                else:
                    body_bytes = raw
                return body_bytes.decode("utf-8", "ignore")
        except Exception as e:
            last_err = e
            if attempt + 1 < retries:
                time.sleep(0.25 * (attempt + 1))
    raise last_err


def _estimate_period(ordered, default_period=PERIOD_SEC):
    """基于最近若干连续期开奖间隔中位数估计周期，限定在 [96, 102] 秒。"""
    diffs = []
    lim = min(len(ordered) - 1, 15)
    for i in range(lim):
        cur, prv = ordered[i], ordered[i + 1]
        try:
            if int(cur["qishu"]) - int(prv["qishu"]) == 1:
                dt = int(cur["ts"]) - int(prv["ts"])
                if 80 <= dt <= 130:
                    diffs.append(dt)
        except Exception:
            continue
    if len(diffs) >= 3:
        diffs.sort()
        med = diffs[len(diffs) // 2]
        return max(96, min(102, int(med)))
    return int(default_period)


def _parse_jnd_api_json(body, source_name="kkhash_api", period_sec=PERIOD_SEC):
    """解析 https://api.jnd.xn--fiqs8s/api/kj?limit=N 返回的 JSON 开奖列表。"""
    obj = json.loads(body or "{}")
    if not isinstance(obj, dict) or obj.get("code") != 0:
        raise ValueError("invalid kkhash_api code: %r" % (obj.get("code") if isinstance(obj, dict) else type(obj)))
    items = obj.get("data")
    if not isinstance(items, list) or not items:
        raise ValueError("kkhash_api empty data")

    draws = []
    for it in items:
        if not isinstance(it, dict):
            continue
        qh = str(it.get("qh") or "").strip()
        if not qh.isdigit():
            continue

        a = b = c = s = None
        try:
            if it.get("n1") is not None and it.get("n2") is not None and it.get("n3") is not None:
                a, b, c = int(it["n1"]), int(it["n2"]), int(it["n3"])
            else:
                parts = [p.strip() for p in str(it.get("hx28") or "").split("+")]
                if len(parts) == 3:
                    a, b, c = int(parts[0]), int(parts[1]), int(parts[2])
            if a is None:
                continue
            s = int(it["he"]) if it.get("he") is not None else (a + b + c)
        except Exception:
            continue

        if not (0 <= a <= 9 and 0 <= b <= 9 and 0 <= c <= 9 and s == a + b + c):
            continue

        d_str = str(it.get("date") or "").strip()
        t_hms = str(it.get("time") or "").strip()
        ts = 0
        t_str = ""
        if d_str and t_hms:
            try:
                bj_dt = datetime.strptime("%s %s" % (d_str, t_hms), "%Y-%m-%d %H:%M:%S").replace(tzinfo=BJ_TZ)
                ts = int(bj_dt.timestamp())
                t_str = bj_dt.strftime("%m-%d %H:%M:%S")
            except Exception:
                ts = 0
                t_str = ("%s %s" % (d_str[5:], t_hms)).strip() if len(d_str) >= 10 else t_hms
        if ts <= 0:
            now_bj = datetime.now(BJ_TZ)
            ts = int(now_bj.timestamp())
            if not t_str:
                t_str = now_bj.strftime("%m-%d %H:%M:%S")

        draws.append({
            "qishu": qh,
            "num1": str(a),
            "num2": str(b),
            "num3": str(c),
            "sum": "%02d" % s,
            "color": _sum_color(s),
            "time": t_str,
            "ts": ts,
            "next": ts + int(period_sec),
            "source": source_name,
        })

    if not draws:
        raise ValueError("kkhash_api 未解析到有效开奖记录")

    by_q = {}
    for d in draws:
        by_q[d["qishu"]] = d
    ordered = sorted(
        by_q.values(),
        key=lambda x: int(x["qishu"]) if str(x["qishu"]).isdigit() else 0,
        reverse=True,
    )
    eff_period = _estimate_period(ordered, default_period=period_sec)
    if ordered:
        ordered[0]["next"] = int(ordered[0]["ts"]) + eff_period
    next_info = {}
    if ordered:
        try:
            next_info = {
                "qishu": str(int(ordered[0]["qishu"]) + 1),
                "next": int(ordered[0]["next"]),
                "lock_at": int(ordered[0]["next"]) - 10,
                "post_ts": int(ordered[0]["ts"]),
            }
        except Exception:
            next_info = {}
    return ordered, next_info, eff_period


def _clean_tg_html(frag):
    s = re.sub(r"<br\s*/?>", "\n", frag or "", flags=re.I)
    s = re.sub(r"<[^>]+>", "", s)
    return _html.unescape(s).strip()


def _parse_iso_ts(iso_str):
    try:
        dt = datetime.fromisoformat(str(iso_str).replace("Z", "+00:00"))
        return dt.astimezone(BJ_TZ)
    except Exception:
        return None


def _parse_bj_hms_near(ref_dt, hms_str):
    """将 HH:MM:SS（北京时间）锚定到 ref_dt 附近的 unix 时间戳（自动处理跨零点）。"""
    try:
        hh, mm, ss = [int(x) for x in str(hms_str).split(":")]
        cand = ref_dt.replace(hour=hh, minute=mm, second=ss, microsecond=0)
        diff = (cand - ref_dt).total_seconds()
        if diff < -3600:
            cand += timedelta(days=1)
        elif diff > 12 * 3600:
            cand -= timedelta(days=1)
        return int(cand.timestamp())
    except Exception:
        return 0


def _parse_channel_html(body, source_name="hx28kjw", period_sec=PERIOD_SEC):
    """解析哈希28官方频道 HTML（hx28kjw KK哈希灾备兜底源）。"""
    draws = []
    next_info = {}
    min_post_id = None

    for post_ref, chunk in _RE_BLOCK.findall(body or ""):
        try:
            pid = int(post_ref.rsplit("/", 1)[-1])
            if min_post_id is None or pid < min_post_id:
                min_post_id = pid
        except Exception:
            pid = None

        tm = _RE_TEXT.search(chunk)
        if not tm:
            continue
        txt = _clean_tg_html(tm.group(1))
        dtm = _RE_DT.search(chunk)
        bj_dt = _parse_iso_ts(dtm.group(1)) if dtm else datetime.now(BJ_TZ)
        ts = int(bj_dt.timestamp()) if bj_dt else int(time.time())
        t_str = bj_dt.strftime("%m-%d %H:%M:%S") if bj_dt else ""

        dm = _RE_DRAW.search(txt)
        if dm:
            qishu, n1, n2, n3, sm = dm.groups()
            a, b, c, s = int(n1), int(n2), int(n3), int(sm)
            if 0 <= a <= 9 and 0 <= b <= 9 and 0 <= c <= 9 and s == a + b + c:
                rec = {
                    "qishu": str(qishu),
                    "num1": str(a),
                    "num2": str(b),
                    "num3": str(c),
                    "sum": "%02d" % s,
                    "color": _sum_color(s),
                    "time": t_str,
                    "ts": ts,
                    "next": ts + period_sec,
                    "source": source_name,
                }
                em = _RE_ETH.search(txt)
                if em:
                    rec["eth_block"] = int(em.group(1))
                    rec["eth_hash"] = em.group(2)
                trm = _RE_TRON.search(txt)
                if trm:
                    rec["tron_block"] = int(trm.group(1))
                    rec["tron_hash"] = trm.group(2)
                mm = _RE_MD5.search(txt)
                if mm:
                    rec["md5"] = mm.group(1).lower()
                draws.append(rec)
            continue

        nm = _RE_NEXT_ISSUE.search(txt)
        if nm:
            ni = nm.group(1)
            ntm = _RE_NEXT_TIME.search(txt)
            kdt = _RE_KK_NEXT_DT.search(txt)
            lock_ts = 0
            draw_ts = 0
            if ntm and bj_dt:
                lock_ts = _parse_bj_hms_near(bj_dt, ntm.group(1))
                draw_ts = _parse_bj_hms_near(bj_dt, ntm.group(2))
            elif kdt:
                try:
                    dt_obj = datetime.strptime(kdt.group(1), "%Y-%m-%d %H:%M:%S").replace(tzinfo=BJ_TZ)
                    draw_ts = int(dt_obj.timestamp())
                    lock_ts = draw_ts - 10
                except Exception:
                    draw_ts = 0
            if draw_ts <= 0:
                draw_ts = ts + period_sec
            next_info = {
                "qishu": str(ni),
                "next": draw_ts,
                "lock_at": lock_ts,
                "post_ts": ts,
            }
            keb = _RE_KK_ETH_BLK.search(txt)
            ktb = _RE_KK_TRON_BLK.search(txt)
            if keb:
                next_info["eth_block"] = int(keb.group(1))
            if ktb:
                next_info["tron_block"] = int(ktb.group(1))

    by_q = {}
    for d in draws:
        by_q[d["qishu"]] = d
    ordered = sorted(
        by_q.values(),
        key=lambda x: int(x["qishu"]) if str(x["qishu"]).isdigit() else 0,
        reverse=True,
    )
    if ordered and next_info.get("next"):
        try:
            if int(next_info["qishu"]) == int(ordered[0]["qishu"]) + 1:
                ordered[0]["next"] = int(next_info["next"])
                if next_info.get("lock_at"):
                    ordered[0]["lock_at"] = int(next_info["lock_at"])
        except Exception:
            pass
    return ordered, next_info, min_post_id


def _parse_fthxkj_html(body):
    return _parse_channel_html(body, source_name="hx28kjw", period_sec=PERIOD_SEC)


def _merge_draws_monotonic(new_draws, cached_payload):
    """按期号单调合并，避免灾备源落后 1 期时把最新开奖往回覆盖。"""
    if not cached_payload or not isinstance(cached_payload, dict):
        return new_draws
    old_draws = cached_payload.get("issue") or []
    if not old_draws:
        return new_draws
    by_q = {}
    for d in old_draws:
        q = str(d.get("qishu") or "")
        if q:
            by_q[q] = d
    for d in new_draws:
        q = str(d.get("qishu") or "")
        if q:
            by_q[q] = d
    return sorted(
        by_q.values(),
        key=lambda x: int(x["qishu"]) if str(x["qishu"]).isdigit() else 0,
        reverse=True,
    )[:MAX_API_LIMIT]


def fetch_primary(timeout=10, mode="hash28", limit=DEFAULT_LIVE_LIMIT):
    """从高速 JSON 主接口拉取最新开奖（https://api.jnd.xn--fiqs8s/api/kj?limit=N）。"""
    m = _norm_hmode(mode)
    src_name, base_url, psec = SOURCE_BY_MODE[m]
    lim = _clamp_limit(limit, DEFAULT_LIVE_LIMIT)
    url = "%s?limit=%d" % (base_url, lim)
    body = _http_get(url, timeout=timeout, retries=2)
    draws, next_info, eff_period = _parse_jnd_api_json(body, source_name=src_name, period_sec=psec)
    return {
        "type": m,
        "source": src_name,
        "period": eff_period,
        "issue": draws,
        "next_info": next_info,
        "time": int(time.time()),
    }


def fetch_fallback(timeout=12, mode="hash28"):
    """从 KK哈希官方频道（t.me/s/hx28kjw）拉取灾备开奖。"""
    m = _norm_hmode(mode)
    src_name, url, psec = FALLBACK_BY_MODE[m]
    html = _http_get(url, timeout=timeout, retries=2)
    draws, next_info, _min_id = _parse_channel_html(html, source_name=src_name, period_sec=psec)
    if not draws:
        raise ValueError("%s 未解析到开奖记录" % src_name)
    return {
        "type": m,
        "source": src_name,
        "period": psec,
        "issue": draws,
        "next_info": next_info,
        "time": int(time.time()),
    }


def fetch_history_backfill(target_count=1000, max_pages=35, timeout=12, mode="hash28"):
    """高速历史回填：优先单次请求主接口拉满 1000 期，异常时自动退回频道翻页。"""
    m = _norm_hmode(mode)
    want = _clamp_limit(target_count, MAX_API_LIMIT)
    try:
        d = fetch_primary(timeout=timeout, mode=m, limit=want)
        draws = d.get("issue") or []
        if draws:
            return draws
    except Exception:
        pass

    # 主接口不可用时的频道翻页灾备回填
    src_name, base_url, psec = FALLBACK_BY_MODE[m]
    by_q = {}
    before = None
    for _ in range(max(1, int(max_pages))):
        url = base_url if before is None else ("%s?before=%d" % (base_url, before))
        try:
            html = _http_get(url, timeout=timeout, retries=2)
            draws, _ni, min_id = _parse_channel_html(html, source_name=src_name, period_sec=psec)
        except Exception:
            break
        if not draws:
            break
        before_cnt = len(by_q)
        for d in draws:
            by_q[d["qishu"]] = d
        if len(by_q) >= target_count or min_id is None or (before is not None and min_id >= before):
            break
        if len(by_q) == before_cnt:
            break
        before = min_id
    return sorted(
        by_q.values(),
        key=lambda x: int(x["qishu"]) if str(x["qishu"]).isdigit() else 0,
        reverse=True,
    )[:MAX_API_LIMIT]


def fetch_issue(timeout=10, mode="hash28", limit=None):
    """获取 KK哈希28 开奖数据：主接口极速直连，异常自动切官方频道兜底并保持期号单调不回退。"""
    m = _norm_hmode(mode)
    src_name = SOURCE_BY_MODE[m][0]
    want_limit = _clamp_limit(limit, DEFAULT_LIVE_LIMIT)
    now = time.time()
    with _LOCK:
        c = _CACHES.setdefault(m, {"ts": 0.0, "data": None, "source": src_name})
        fl = _FAILS.setdefault(m, {"until": 0.0, "reason": ""})
        pf = _PRIMARY_FAILS.setdefault(m, {"until": 0.0, "reason": ""})
        hit = c.get("data")
        age = now - float(c.get("ts") or 0)
        cooling = now < float(fl.get("until") or 0)
        fail_left = max(0.0, float(fl.get("until") or 0) - now)
        primary_cooling = now < float(pf.get("until") or 0)
        hit_len = len((hit or {}).get("issue") or []) if isinstance(hit, dict) else 0

    if cooling:
        if hit and age <= _STALE_MAX_SEC:
            return hit
        raise IOError("%s开奖源熔断中（剩 %.0fs）" % (src_name, fail_left))
    if hit and age < _CACHE_TTL and hit_len >= min(want_limit, DEFAULT_LIVE_LIMIT) and (
        want_limit <= DEFAULT_LIVE_LIMIT or hit_len >= want_limit
    ):
        return hit

    errs = []
    d = None
    used_source = src_name

    # 1) 优先直连高速 JSON 主接口（limit=100 约 2.2KB/0.3s；limit=1000 约 18KB/0.5s）
    if not primary_cooling or want_limit > DEFAULT_LIVE_LIMIT:
        try:
            d = fetch_primary(timeout=timeout, mode=m, limit=want_limit)
            used_source = d.get("source") or src_name
            with _LOCK:
                pf = _PRIMARY_FAILS.setdefault(m, {"until": 0.0, "reason": ""})
                pf["until"] = 0.0
                pf["reason"] = ""
        except Exception as e:
            errs.append("kkhash_api: %r" % (e,))
            with _LOCK:
                pf = _PRIMARY_FAILS.setdefault(m, {"until": 0.0, "reason": ""})
                pf["until"] = time.time() + _PRIMARY_COOLDOWN
                pf["reason"] = repr(e)[:200]

    # 2) 主接口失败或冷却中时，自动切 KK哈希官方频道灾备，并与缓存期号单调合并
    if d is None:
        try:
            d = fetch_fallback(timeout=max(timeout, 10), mode=m)
            used_source = d.get("source") or FALLBACK_BY_MODE[m][0]
            if hit and age <= _STALE_MAX_SEC:
                d["issue"] = _merge_draws_monotonic(d.get("issue") or [], hit)
        except Exception as e:
            errs.append("hx28kjw: %r" % (e,))

    if d is not None:
        with _LOCK:
            c = _CACHES.setdefault(m, {"ts": 0.0, "data": None, "source": used_source})
            fl = _FAILS.setdefault(m, {"until": 0.0, "reason": ""})
            c["ts"] = time.time()
            c["data"] = d
            c["source"] = used_source
            fl["until"] = 0.0
            fl["reason"] = ""
        return d

    msg = "哈希28开奖源不可用(%s)" % ("; ".join(errs) or src_name)
    with _LOCK:
        fl = _FAILS.setdefault(m, {"until": 0.0, "reason": ""})
        fl["until"] = time.time() + _FAIL_COOLDOWN
        fl["reason"] = msg[:300]
        if hit and age <= _STALE_MAX_SEC:
            return hit
    raise IOError(msg)


def fail_state(mode="hash28"):
    m = _norm_hmode(mode)
    src_name = SOURCE_BY_MODE[m][0]
    with _LOCK:
        now = time.time()
        c = _CACHES.get(m) or {}
        fl = _FAILS.get(m) or {}
        return {
            "cooling": now < float(fl.get("until") or 0),
            "left": max(0.0, float(fl.get("until") or 0) - now),
            "reason": fl.get("reason") or "",
            "source": c.get("source") or src_name,
        }
