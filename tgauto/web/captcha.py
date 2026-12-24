# -*- coding: utf-8 -*-
"""captcha.py —— 注册人机验证（mk449）

用户要求（原话）：
  「注册账户的时候加一个人机验证码呀，然后注册人机验证码安全性搞高一点，
    不要让人家直接就拆一下就读到了」

--------------------------------------------------------------------------
安全设计（为什么"拆一下"读不到）
--------------------------------------------------------------------------
1. **答案永不出现在前端**
   服务端生成 4 位随机码，只把**图片**给前端；答案只存在服务端内存里，
   前端源码、接口响应里都拿不到明文答案。
   （很多简单实现会把答案塞进 HTML 的 data-answer 或 base64 里，抓包就破。）

2. **一次性 + 短时效**
   每次校验成功/失败都立即销毁该 token；3 分钟过期。
   所以同一个验证码不能被拿去爆破，也不能重放。

3. **失败次数限制**
   同一个 IP + 同一 token 连续错 5 次就作废，必须重新取图。
   防"用 OCR 反复试"。

4. **图片本身带干扰**
   - 4 位字符：去掉了 0/O/1/I/L 等易混淆字符
   - 每个字符独立的随机旋转 / 上下偏移
   - 随机噪点 + 干扰曲线 + 背景网格
   - 字符用 3x5 点阵"手绘"出来再叠加抖动，不是标准字体
     → 简单模板匹配 / 字符切割很难稳定识别

5. **不落盘**
   全部是内存字典 + 定时清理，不写任何文件，避免答案被从磁盘捞走。

--------------------------------------------------------------------------
为什么不用 PIL
--------------------------------------------------------------------------
项目部署环境只装了 flask/requests/telethon，没有 Pillow。
为了不增加部署依赖（服务器上装包要联网、要审），这里用**纯 Python**
直接生成 PNG —— zlib + struct 就够了，标准库自带。
--------------------------------------------------------------------------
用法
--------------------------------------------------------------------------
    c = captcha.new()            # {"token": "...", "png": b"..."}
    ok = captcha.check(tok, ans) # True/False，一次性
"""
import math
import hashlib
import hmac
import io
import os
import random
import secrets
import struct
import threading
import time
import zlib

# 去掉易混淆：0 O 1 I L
_CHARS = "23456789ABCDEFGHJKMNPQRSTUVWXYZ"

_LEN = 5            # 升级为 5 位强人机验证码（31^5 ≈ 2860 万组合）
_TTL = 180          # 3 分钟有效
_MIN_SOLVE_SEC = 0.8  # 最小人工交互耗时（小于 0.8 秒视为机器脚本秒填）
_MAX_FAIL = 3       # 同 token 最多错 3 次
_MAX_PER_IP = 30    # 同 IP 10 分钟内最多取图 30 次（防刷图）
_MAX_STORE = 10000  # 全局活跃验证码上限（防内存耗尽）

_LOCK = threading.RLock()
_STORE = {}         # token -> {"ans": str, "ts": float, "ip": str, "fail": int}
_IP_HITS = {}       # ip -> [ts, ts, ...]
_METRICS = {"issued": 0, "passed": 0, "failed": 0, "bot_fast": 0, "ip_mismatch": 0}

# 3x5 点阵（手写），只覆盖用到的字符
_FONT7 = {
    "2": ["01110", "10001", "00010", "00100", "01000", "10000", "11111"],
    "3": ["11110", "00001", "00001", "01110", "00001", "00001", "11110"],
    "4": ["00010", "00110", "01010", "10010", "11111", "00010", "00010"],
    "5": ["11111", "10000", "11110", "00001", "00001", "10001", "01110"],
    "6": ["00110", "01000", "10000", "11110", "10001", "10001", "01110"],
    "7": ["11111", "00001", "00010", "00100", "01000", "01000", "01000"],
    "8": ["01110", "10001", "10001", "01110", "10001", "10001", "01110"],
    "9": ["01110", "10001", "10001", "01111", "00001", "00010", "01100"],
    "A": ["01110", "10001", "10001", "11111", "10001", "10001", "10001"],
    "B": ["11110", "10001", "10001", "11110", "10001", "10001", "11110"],
    "C": ["01110", "10001", "10000", "10000", "10000", "10001", "01110"],
    "D": ["11110", "10001", "10001", "10001", "10001", "10001", "11110"],
    "E": ["11111", "10000", "10000", "11110", "10000", "10000", "11111"],
    "F": ["11111", "10000", "10000", "11110", "10000", "10000", "10000"],
    "G": ["01110", "10001", "10000", "10111", "10001", "10001", "01111"],
    "H": ["10001", "10001", "10001", "11111", "10001", "10001", "10001"],
    "J": ["00111", "00010", "00010", "00010", "00010", "10010", "01100"],
    "K": ["10001", "10010", "10100", "11000", "10100", "10010", "10001"],
    "M": ["10001", "11011", "10101", "10101", "10001", "10001", "10001"],
    "N": ["10001", "11001", "10101", "10011", "10001", "10001", "10001"],
    "P": ["11110", "10001", "10001", "11110", "10000", "10000", "10000"],
    "Q": ["01110", "10001", "10001", "10001", "10101", "10010", "01101"],
    "R": ["11110", "10001", "10001", "11110", "10100", "10010", "10001"],
    "S": ["01111", "10000", "10000", "01110", "00001", "00001", "11110"],
    "T": ["11111", "00100", "00100", "00100", "00100", "00100", "00100"],
    "U": ["10001", "10001", "10001", "10001", "10001", "10001", "01110"],
    "V": ["10001", "10001", "10001", "10001", "10001", "01010", "00100"],
    "W": ["10001", "10001", "10001", "10101", "10101", "11011", "10001"],
    "X": ["10001", "10001", "01010", "00100", "01010", "10001", "10001"],
    "Y": ["10001", "10001", "01010", "00100", "00100", "00100", "00100"],
    "Z": ["11111", "00001", "00010", "00100", "01000", "10000", "11111"],
}

_FONT3 = {
    "2": ["111", "001", "111", "100", "111"],
    "3": ["111", "001", "111", "001", "111"],
    "4": ["101", "101", "111", "001", "001"],
    "5": ["111", "100", "111", "001", "111"],
    "6": ["111", "100", "111", "101", "111"],
    "7": ["111", "001", "001", "001", "001"],
    "8": ["111", "101", "111", "101", "111"],
    "9": ["111", "101", "111", "001", "111"],
    "A": ["010", "101", "111", "101", "101"],
    "B": ["110", "101", "110", "101", "110"],
    "C": ["011", "100", "100", "100", "011"],
    "D": ["110", "101", "101", "101", "110"],
    "E": ["111", "100", "110", "100", "111"],
    "F": ["111", "100", "110", "100", "100"],
    "G": ["011", "100", "101", "101", "011"],
    "H": ["101", "101", "111", "101", "101"],
    "J": ["001", "001", "001", "101", "010"],
    "K": ["101", "101", "110", "101", "101"],
    "M": ["101", "111", "111", "101", "101"],
    "N": ["101", "111", "111", "111", "101"],
    "P": ["110", "101", "110", "100", "100"],
    "Q": ["010", "101", "101", "110", "011"],
    "R": ["110", "101", "110", "101", "101"],
    "S": ["011", "100", "010", "001", "110"],
    "T": ["111", "010", "010", "010", "010"],
    "U": ["101", "101", "101", "101", "111"],
    "V": ["101", "101", "101", "101", "010"],
    "W": ["101", "101", "111", "111", "101"],
    "X": ["101", "101", "010", "101", "101"],
    "Y": ["101", "101", "010", "010", "010"],
    "Z": ["111", "001", "010", "100", "111"],
}


# ==========================================================================
# 极简 PNG 编码（RGB → PNG，标准库实现）
# ==========================================================================
def _png(width, height, rgb_rows):
    """rgb_rows: [[(r,g,b), ...], ...] 长度 = height，每行 width 个像素。"""
    raw = bytearray()
    for row in rgb_rows:
        raw.append(0)                      # filter type 0
        for (r, g, b) in row:
            raw.append(r & 0xFF)
            raw.append(g & 0xFF)
            raw.append(b & 0xFF)

    def chunk(tag, data):
        c = struct.pack(">I", len(data)) + tag + data
        c += struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
        return c

    png = b"\x89PNG\r\n\x1a\n"
    png += chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
    png += chunk(b"IDAT", zlib.compress(bytes(raw), 9))
    png += chunk(b"IEND", b"")
    return png


def _rand_color(lo=0, hi=120):
    return (random.randint(lo, hi),
            random.randint(lo, hi),
            random.randint(lo, hi))


# ==========================================================================
# 画验证码图
# ==========================================================================
def _render(text, w=228, h=56):
    """高强度防 OCR 图形验证码（5 位字符 + 波形扭曲 + 多彩深色墨迹 + 弧线干扰 + 渐变底噪）。"""
    # 1) 柔和浅色渐变背景
    c1 = (random.randint(242, 252), random.randint(244, 253), random.randint(248, 255))
    c2 = (random.randint(232, 245), random.randint(236, 248), random.randint(242, 252))
    rows = []
    for y in range(h):
        t = y / max(1, h - 1)
        row_bg = (
            int(c1[0] * (1 - t) + c2[0] * t),
            int(c1[1] * (1 - t) + c2[1] * t),
            int(c1[2] * (1 - t) + c2[2] * t),
        )
        rows.append([row_bg for _ in range(w)])

    # 2) 多色调背景噪点（2.8%）
    total = int(w * h * 0.028)
    for _ in range(total):
        x = random.randint(0, w - 1)
        y = random.randint(0, h - 1)
        nc = (random.randint(150, 210), random.randint(150, 210), random.randint(155, 215))
        rows[y][x] = nc

    # 3) 字符：5 位、独立深色墨迹、随机斜切 + 正弦波扭曲 + 竖直抖动
    n = len(text)
    fs = int(h * 0.58)
    gap = w // max(1, n)
    wave_amp = random.uniform(1.2, 2.2)
    wave_freq = random.uniform(0.11, 0.17)
    wave_phase = random.uniform(0, 6.28)
    for i, ch in enumerate(text):
        pat = _FONT7.get(ch) or _FONT3.get(ch)
        if not pat:
            continue
        ph = len(pat)
        pw = len(pat[0])
        scale = max(1, fs // ph)
        cellw = pw * scale
        ox = i * gap + (gap - cellw) // 2 + random.randint(-2, 2)
        oy = (h - ph * scale) // 2 + random.randint(-4, 4)
        shear = random.uniform(-0.20, 0.20)
        ink = (random.randint(18, 88), random.randint(22, 92), random.randint(35, 115))
        for ry, line in enumerate(pat):
            for rx, bit in enumerate(line):
                if bit != "1":
                    continue
                shift = int((ry - ph / 2.0) * shear * scale)
                for dy in range(scale):
                    for dx in range(scale):
                        py = oy + ry * scale + dy
                        wx = int(math.sin(py * wave_freq + wave_phase) * wave_amp)
                        px = ox + rx * scale + dx + shift + wx
                        if 0 <= px < w and 0 <= py < h:
                            rows[py][px] = ink

    # 4) 3 条正弦弧线干扰（贯穿字符但不遮死笔画）
    for _ in range(3):
        amp = random.uniform(4.0, 10.0)
        freq = random.uniform(0.03, 0.065)
        phase = random.uniform(0, 6.28)
        y0 = random.randint(12, h - 12)
        lc = (random.randint(120, 175), random.randint(125, 180), random.randint(135, 190))
        for px in range(w):
            py = int(y0 + math.sin(px * freq + phase) * amp)
            if 0 <= py < h:
                rows[py][px] = lc

    return _png(w, h, rows)


# ==========================================================================
# 对外接口
# ==========================================================================
def _gc():
    """清理过期 token 与 IP 计数。"""
    now = time.time()
    for k in [k for k, v in list(_STORE.items())
              if now - (v.get("ts") or 0) > _TTL]:
        _STORE.pop(k, None)
    for ip in list(_IP_HITS.keys()):
        arr = [t for t in _IP_HITS[ip] if now - t < 600]
        if arr:
            _IP_HITS[ip] = arr
        else:
            _IP_HITS.pop(ip, None)


def new(ip=""):
    """生成一个新验证码。返回 {"ok", "token", "png"} 或 {"ok":False,"msg"}。"""
    with _LOCK:
        _gc()
        ip = str(ip or "")[:64]
        if ip:
            arr = _IP_HITS.setdefault(ip, [])
            if len(arr) >= _MAX_PER_IP:
                return {"ok": False, "msg": "请求过于频繁，请稍后再试"}
            arr.append(time.time())

        if len(_STORE) >= _MAX_STORE:
            # 淘汰最老的 10% 防止无界增长
            oldest = sorted(_STORE.items(), key=lambda kv: kv[1].get("ts") or 0)[:max(1, _MAX_STORE // 10)]
            for k, _ in oldest:
                _STORE.pop(k, None)

        text = "".join(secrets.choice(_CHARS) for _ in range(_LEN))
        tok = secrets.token_hex(16)
        _STORE[tok] = {"ans": text.upper(), "ts": time.time(), "ip": ip, "fail": 0}
        _METRICS["issued"] += 1
        return {"ok": True, "token": tok, "png": _render(text)}


def check(token, answer, ip=""):
    """强校验：一次性 + IP 绑定 + 最小人工耗时（防脚本秒填）。"""
    tok = str(token or "").strip()
    ans = str(answer or "").strip().upper()
    cur_ip = str(ip or "")[:64]
    with _LOCK:
        _gc()
        rec = _STORE.get(tok)
        if not rec:
            _METRICS["failed"] += 1
            return False, "验证码已失效，请点图片重新获取"
        now = time.time()
        age = now - (rec.get("ts") or 0)
        if age > _TTL:
            _STORE.pop(tok, None)
            _METRICS["failed"] += 1
            return False, "验证码已过期，请重新获取"
        # IP 绑定校验：签发与提交必须来自同一客户端 IP
        want_ip = str(rec.get("ip") or "")
        if want_ip and cur_ip and want_ip != cur_ip:
            _STORE.pop(tok, None)
            _METRICS["ip_mismatch"] += 1
            _METRICS["failed"] += 1
            return False, "验证环境异常（IP 变更），请重新获取验证码"
        # 最小人工耗时检测（< 0.8s 视为机器脚本自动提交）
        if age < _MIN_SOLVE_SEC:
            _STORE.pop(tok, None)
            _METRICS["bot_fast"] += 1
            _METRICS["failed"] += 1
            return False, "提交过快，请人工核对后重新输入验证码"
        rec["fail"] = int(rec.get("fail") or 0) + 1
        if rec["fail"] > _MAX_FAIL:
            _STORE.pop(tok, None)
            _METRICS["failed"] += 1
            return False, "错误次数过多，请重新获取验证码"
        if ans and hmac.compare_digest(ans, str(rec.get("ans") or "")):
            _STORE.pop(tok, None)
            _METRICS["passed"] += 1
            return True, "ok"
        _STORE.pop(tok, None)
        _METRICS["failed"] += 1
        return False, "验证码错误，请重新输入"


def stats():
    with _LOCK:
        _gc()
        return {
            "active": len(_STORE),
            "ips": len(_IP_HITS),
            "ttl": _TTL,
            "length": _LEN,
            "min_solve_sec": _MIN_SOLVE_SEC,
            **dict(_METRICS),
        }
