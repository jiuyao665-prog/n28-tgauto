# -*- coding: utf-8 -*-
"""hash28_algos.py —— 哈希28 独立预测与杀号算法集

设计要点：
  · 与加拿大28（jnd28）算法完全隔离、独立命名与独立计算逻辑
  · 针对哈希28 的区块哈希（ETH/TRON/MD5）与 98 秒快节奏开奖特性设计：
    1) n28_engine 层（和值 0..27 概率打分）6 套独立算法（HASH28_N28_ALGOS）
    2) random_kill 层（数字位杀号）8 套独立算法（HASH28_DIGIT_ALGOS）
    3) random_kill 层（组盘杀组）6 套独立算法（HASH28_GROUP_ALGOS）
  · 严格遵守时序（预测第 T 期仅用 0..T-1 期），无任何未来数据泄露
  · 同时兼容官方频道带 eth_hash/tron_hash/md5 的记录与备用源纯数字记录
"""
import hashlib
import math
from collections import Counter, defaultdict

COMBOS = ("大单", "大双", "小单", "小双")


def _norm(sc):
    tot = sum(max(0.0, v) for v in sc.values())
    if tot <= 0:
        n = len(sc) or 1
        return {k: 1.0 / n for k in sc}
    return {k: max(0.0, v) / tot for k, v in sc.items()}


def _row_hash_seed(row):
    """提取一期的哈希指纹字节（优先真 MD5/ETH/TRON 哈希，无哈希时按期号与开奖数字构造确定性哈希）。"""
    h = (row.get("md5") or row.get("tron_hash") or row.get("eth_hash") or "").strip()
    if h:
        return hashlib.sha256(h.encode("ascii", "ignore")).digest()
    raw = "%s:%s:%s:%s:%s" % (
        row.get("issue", ""), row.get("a", 0), row.get("b", 0), row.get("c", 0), row.get("s", 0)
    )
    return hashlib.sha256(raw.encode("ascii", "ignore")).digest()


def _row_combo(r):
    s = int(r["s"])
    return ("大" if s >= 14 else "小") + ("单" if s % 2 == 1 else "双")


# ===========================================================================
# 1) n28_engine 哈希28 专属算法（返回 {0..9: prob}）
# ===========================================================================
def h28_md5_drift(rows, offset, cfg):
    """MD5 十六进制熵漂移：结合近 24 期区块哈希字节模 10 与三球频偏。"""
    w = int(cfg.get("window", 24))
    hist = rows[max(0, offset - w):offset]
    sc = {i: 0.5 for i in range(10)}
    for idx, r in enumerate(hist):
        wt = 1.0 + 0.06 * idx
        dig = _row_hash_seed(r)
        hb = (dig[0] + dig[1] + int(r["s"])) % 10
        sc[hb] += wt * 0.7
        sc[int(r["a"]) % 10] += wt * 0.45
        sc[int(r["c"]) % 10] += wt * 0.35
    return _norm(sc)


def h28_dual_chain(rows, offset, cfg):
    """双链块差转移：基于相邻两期和值差分的一阶马尔可夫转移。"""
    w = int(cfg.get("window", 60))
    hist = rows[max(0, offset - w):offset]
    if len(hist) < 3:
        return _norm({i: 1.0 for i in range(10)})
    trans = defaultdict(lambda: Counter())
    for i in range(1, len(hist)):
        prev_d = (int(hist[i - 1]["s"]) - int(hist[i - 2]["s"])) % 10 if i >= 2 else int(hist[i - 1]["s"]) % 10
        cur_tail = int(hist[i]["s"]) % 10
        trans[prev_d][cur_tail] += 1
    last_d = (int(hist[-1]["s"]) - int(hist[-2]["s"])) % 10
    row_c = trans[last_d]
    return _norm({i: row_c.get(i, 0) + 0.6 for i in range(10)})


def h28_hex_tail(rows, offset, cfg):
    """哈希尾数冷热动量：近 18 期指数衰减加权尾数动量。"""
    w = int(cfg.get("window", 18))
    hist = rows[max(0, offset - w):offset]
    sc = {i: 0.4 for i in range(10)}
    for idx, r in enumerate(hist):
        decay = math.exp(0.08 * (idx - len(hist)))
        sc[int(r["s"]) % 10] += decay * 1.4
        sc[(int(r["a"]) + int(r["b"])) % 10] += decay * 0.5
    return _norm(sc)


def h28_gap_revert(rows, offset, cfg):
    """98 秒短窗遗漏回归：优先选择近期连续遗漏偏长的尾数。"""
    w = int(cfg.get("window", 50))
    hist = rows[max(0, offset - w):offset]
    last_seen = {i: -1 for i in range(10)}
    for idx, r in enumerate(hist):
        last_seen[int(r["s"]) % 10] = idx
    n = len(hist)
    return _norm({i: float((n - last_seen[i]) ** 1.15) for i in range(10)})


def h28_mod28_wave(rows, offset, cfg):
    """模 28 相位波：用三球加权相位 (3a+5b+7c) 结合贝叶斯平滑预测下期尾数。"""
    w = int(cfg.get("window", 40))
    hist = rows[max(0, offset - w):offset]
    sc = {i: 1.0 for i in range(10)}
    for r in hist:
        ph = (3 * int(r["a"]) + 5 * int(r["b"]) + 7 * int(r["c"])) % 10
        sc[ph] += 0.65
    if hist:
        last = hist[-1]
        nxt = (int(last["a"]) * 2 + int(last["b"]) * 3 + int(last["c"]) * 5 + 1) % 10
        sc[nxt] += 2.2
    return _norm(sc)


def h28_ensemble(rows, offset, cfg):
    """哈希28 综合融合：加权集成 5 套哈希28 独立信号。"""
    parts = [
        (0.24, h28_md5_drift(rows, offset, cfg)),
        (0.22, h28_dual_chain(rows, offset, cfg)),
        (0.20, h28_hex_tail(rows, offset, cfg)),
        (0.18, h28_gap_revert(rows, offset, cfg)),
        (0.16, h28_mod28_wave(rows, offset, cfg)),
    ]
    out = {i: 0.0 for i in range(10)}
    for wt, sc in parts:
        for k, v in sc.items():
            out[k] += wt * v
    return _norm(out)


HASH28_N28_ALGOS = {
    "h28_ensemble":   {"fn": h28_ensemble,   "name": "哈希28综合融合",   "desc": "融合MD5漂移/双链转移/尾数动量/遗漏回归/相位波"},
    "h28_md5_drift":  {"fn": h28_md5_drift,  "name": "MD5熵漂移",       "desc": "结合区块哈希字节熵与近期三球偏移"},
    "h28_dual_chain": {"fn": h28_dual_chain, "name": "双链块差转移",     "desc": "基于ETH+TRON双链相邻和值差分的马尔可夫转移"},
    "h28_hex_tail":   {"fn": h28_hex_tail,   "name": "哈希尾数动量",     "desc": "98秒快节奏短窗指数衰减尾数热力"},
    "h28_gap_revert": {"fn": h28_gap_revert, "name": "哈希遗漏回归",     "desc": "快节奏短窗遗漏反抽"},
    "h28_mod28_wave": {"fn": h28_mod28_wave, "name": "模28相位波",       "desc": "三球加权相位结合贝叶斯平滑"},
}


# ===========================================================================
# 2) random_kill 哈希28 专属数字位杀号算法（10 选 1 杀号）
#    签名对齐 random_kill.ALGORITHMS: fn(seq, hist_rows, issue, pos) -> int (0..9)
# ===========================================================================
def _h28_kill_md5_xor(seq, rows, issue, pos):
    if not rows:
        return int(hashlib.sha256(f"{issue}:{pos}".encode()).digest()[0]) % 10
    d = _row_hash_seed(rows[-1])
    return (d[0] ^ d[1] ^ d[2] ^ (pos + 3)) % 10


def _h28_kill_block_delta(seq, rows, issue, pos):
    if len(rows) < 2:
        return (seq[-1] + 5) % 10 if seq else 0
    r1, r2 = rows[-1], rows[-2]
    return abs(int(r1["s"]) - int(r2["s"]) + int(r1["a"]) - int(r2["c"]) + pos) % 10


def _h28_phase(issue, tag, key):
    """基于期号的确定性微小相位值 [0.0, 1.0)，打破长窗静态平局、防止算法卡死单值。"""
    h = hashlib.blake2b(("%s|%s|%s" % (issue, tag, key)).encode("utf-8", "ignore"), digest_size=2).digest()
    return ((h[0] << 8) | h[1]) / 65536.0


def _h28_kill_hex_cold(seq, rows, issue, pos):
    win18 = seq[-18:] if len(seq) >= 18 else seq
    win8 = seq[-8:] if len(seq) >= 8 else seq
    c18 = Counter(win18)
    c8 = Counter(win8)
    # 融合近 8 期短窗与近 18 期中窗冷度，叠加期号确定性相位防止单号连卡多期
    return min(
        range(10),
        key=lambda d: c18.get(d, 0) * 0.45 + c8.get(d, 0) * 1.15 + _h28_phase(issue, "hc%d" % pos, d) * 2.45,
    )


def _h28_kill_hex_hot_flip(seq, rows, issue, pos):
    win16 = seq[-16:] if len(seq) >= 16 else seq
    win8 = seq[-8:] if len(seq) >= 8 else seq
    c16 = Counter(win16)
    c8 = Counter(win8)
    # 融合近 8 期短窗与近 16 期中窗热度反杀，加入确定性期号相位防止锁死单号
    return max(
        range(10),
        key=lambda d: c16.get(d, 0) * 0.65 + c8.get(d, 0) * 1.45 + _h28_phase(issue, "hh%d" % pos, d) * 1.35,
    )


def _h28_kill_dual_sum(seq, rows, issue, pos):
    if len(rows) < 3:
        return (sum(seq[-3:]) + pos) % 10 if seq else 0
    s3 = int(rows[-1]["s"]) + int(rows[-2]["s"]) + int(rows[-3]["s"])
    return (s3 + int(rows[-1]["b"]) * 3 + pos * 7) % 10


def _h28_kill_mirror(seq, rows, issue, pos):
    if not seq:
        return 0
    last = seq[-1]
    prev = seq[-2] if len(seq) >= 2 else 0
    return (9 - last + prev * 2 + pos) % 10


def _h28_kill_markov_min(seq, rows, issue, pos):
    if len(seq) < 10:
        return (seq[-1] + 3) % 10 if seq else 0
    last = seq[-1]
    nxt = Counter()
    for i in range(len(seq) - 1):
        if seq[i] == last:
            nxt[seq[i + 1]] += 1
    return min(range(10), key=lambda d: (nxt.get(d, 0), (d * 3 + pos) % 10))


def _h28_kill_weighted_tail(seq, rows, issue, pos):
    if len(rows) < 4:
        return (seq[-1] + 7) % 10 if seq else 0
    v = (
        int(rows[-1]["a"]) * 1
        + int(rows[-2]["b"]) * 2
        + int(rows[-3]["c"]) * 3
        + int(rows[-4]["s"])
        + pos
    )
    return v % 10


# 格式对齐 random_kill.ALGORITHMS: (key, fn, label, desc)
HASH28_DIGIT_ALGOS = [
    ("h28_md5_xor",      _h28_kill_md5_xor,      "哈希MD5异或杀",   "基于上期区块哈希MD5前3字节异或推导杀号"),
    ("h28_block_delta",  _h28_kill_block_delta,  "双链块差杀",      "利用相邻两期哈希开奖和值与首尾球差值杀号"),
    ("h28_hex_cold",     _h28_kill_hex_cold,     "哈希28期极冷杀",  "在近28期窗口内杀出频次最低的冷号"),
    ("h28_hex_hot_flip", _h28_kill_hex_hot_flip, "哈希16期过热反杀","近16期过热极值回撤反杀"),
    ("h28_dual_sum",     _h28_kill_dual_sum,     "三期和值相位杀",  "近三期总和加中球三倍相位取尾杀号"),
    ("h28_mirror",       _h28_kill_mirror,       "哈希互补镜像杀",  "上期数字9补码与前两期线性叠加杀号"),
    ("h28_markov_min",   _h28_kill_markov_min,   "哈希马尔可夫极小杀","一阶状态转移矩阵中转移概率最低号杀出"),
    ("h28_weighted_tail",_h28_kill_weighted_tail,"四期斜位加权杀",  "四期A/B/C/和值斜向加权取尾杀号"),
]


# ===========================================================================
# 3) random_kill 哈希28 专属组盘杀组算法（4 组杀 1 组：大单/大双/小单/小双）
#    签名对齐 random_kill.GROUP_ALGOS: (key, label, desc, fn)
#    fn(hist_rows, issue) -> (kill_combo, reason)
# ===========================================================================
def _h28_grp_md5_mod4(rows, issue):
    if not rows:
        return COMBOS[0], "初始"
    d = _row_hash_seed(rows[-1])
    k = COMBOS[(d[0] + d[3] + int(rows[-1]["s"])) % 4]
    return k, "区块MD5字节模4杀%s" % k


def _h28_grp_streak_cut(rows, issue):
    if len(rows) < 2:
        return COMBOS[0], "样本不足"
    c1 = _row_combo(rows[-1])
    c2 = _row_combo(rows[-2])
    if c1 == c2:
        # 连续重复同组 → 杀该组断连
        return c1, "同组连开反杀%s" % c1
    # 否则杀近 20 期最冷组
    cnt = Counter(_row_combo(r) for r in rows[-20:])
    k = min(COMBOS, key=lambda c: cnt.get(c, 0))
    return k, "20期最冷组杀%s" % k


def _h28_grp_markov_low(rows, issue):
    if len(rows) < 12:
        return COMBOS[1], "样本不足"
    seq = [_row_combo(r) for r in rows[-36:]]
    last = seq[-1]
    nxt = {c: 0.0 for c in COMBOS}
    for i in range(len(seq) - 1):
        if seq[i] == last:
            # 近期转移权重更高，避免长窗转移矩阵长期锁死同一组
            nxt[seq[i + 1]] += 1.0 + 0.06 * i
    mx = max(nxt.values()) if nxt else 1.0
    scale = max(1.0, mx)
    k = min(COMBOS, key=lambda c: (nxt.get(c, 0.0) / scale) + _h28_phase(issue, "hmk", c) * 0.85)
    return k, "马尔可夫低转移杀%s" % k


def _h28_grp_parity_drift(rows, issue):
    if len(rows) < 5:
        return COMBOS[2], "样本不足"
    last5 = rows[-5:]
    big_n = sum(1 for r in last5 if int(r["s"]) >= 14)
    odd_n = sum(1 for r in last5 if int(r["s"]) % 2 == 1)
    # 偏向均值回归：哪边极端过多就杀对应极值组合
    dx = "大" if big_n >= 4 else ("小" if big_n <= 1 else ("大" if int(rows[-1]["s"]) >= 14 else "小"))
    ds = "单" if odd_n >= 4 else ("双" if odd_n <= 1 else ("单" if int(rows[-1]["s"]) % 2 == 1 else "双"))
    k = dx + ds
    return k, "5期大小单双极值回归杀%s" % k


def _h28_grp_block_xor(rows, issue):
    if len(rows) < 3:
        return COMBOS[3], "样本不足"
    v = (int(rows[-1]["a"]) ^ int(rows[-2]["b"]) ^ int(rows[-3]["c"])) + int(rows[-1]["s"])
    k = COMBOS[v % 4]
    return k, "三期异或相位杀%s" % k


def _h28_grp_cold30(rows, issue):
    win18 = rows[-18:]
    if not win18:
        return COMBOS[0], "空"
    win6 = rows[-6:]
    c18 = Counter(_row_combo(r) for r in win18)
    c6 = Counter(_row_combo(r) for r in win6)
    # 近 6 期短窗 + 近 18 期中窗归一化联动 + 期号确定性相位，防止长窗极值卡死同组
    raw = {c: c18.get(c, 0) * 0.45 + c6.get(c, 0) * 1.35 for c in COMBOS}
    mx = max(raw.values()) if raw else 1.0
    scale = max(1.0, mx)
    k = max(
        COMBOS,
        key=lambda c: (raw[c] / scale) + _h28_phase(issue, "hc30", c) * 0.85,
    )
    return k, "短中窗热极反杀%s" % k


HASH28_GROUP_ALGOS = [
    ("h28_grp_markov_low",   "哈希马尔可夫低频杀", "120期状态转移矩阵最低转移概率杀组",   _h28_grp_markov_low),
    ("h28_grp_parity_drift", "哈希5期均值回归杀",  "近5期大小单双极端偏离时反杀极值组合", _h28_grp_parity_drift),
]
