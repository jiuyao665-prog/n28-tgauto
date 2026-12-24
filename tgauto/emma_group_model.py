HISTORY_WINDOW = 90          # 参与计算的历史期数
MIN_HISTORY = 10             # 少于这个期数不出推荐
GROUPS = ["小单", "小双", "大单", "大双"]

# 原杀号映射
KILL_MAP = {"小单": "大单", "小双": "大双", "大单": "小单", "大双": "小双"}
# 原双组映射
DOUBLE_MAP = {
    "大单": ["大双", "小单"],
    "大双": ["大单", "小双"],
    "小双": ["大双", "小单"],
    "小单": ["大单", "小双"],
}

def get_type(s):
    return ("大" if s >= 14 else "小") + ("单" if s % 2 == 1 else "双")


def uniform():
    return {g: 0.25 for g in GROUPS}


def normalize(p):
    total = sum(p.values())
    if total <= 0:
        return uniform()
    return {g: p[g] / total for g in GROUPS}


def rank(p):
    return sorted(GROUPS, key=lambda g: -p[g])


def shrink(p, k=0.60):
    """向均匀分布收缩，避免单个模型过度自信。"""
    return normalize({g: k * p[g] + (1 - k) * 0.25 for g in GROUPS})

def model_iter(hist):
    """原「跨度积和迭代」公式。"""
    if len(hist) < 3:
        return uniform()
    a0, b0, c0 = hist[-1]["nums"]
    a1, b1, c1 = hist[-2]["nums"]
    a2, b2, c2 = hist[-3]["nums"]

    k0 = max(a0, b0, c0) - min(a0, b0, c0)
    p0 = a0 * b0 + a0 * c0 + b0 * c0
    p1 = a1 * b1 + a1 * c1 + b1 * c1
    m = (k0 + p0 + p1) % 28

    x = (m // 10 + a2) % 10
    y = (m % 10 + b2) % 10
    z = (k0 + c2) % 10
    s = x + y + z

    single = get_type(s)
    kill = KILL_MAP[single]

    p = {g: 0.22 for g in GROUPS}
    p[single] += 0.30
    p[kill] -= 0.13
    for g in DOUBLE_MAP[kill]:
        if g != single:
            p[g] += 0.09
    return normalize(p)


def model_markov(hist, window=150):
    """转移链：统计「上期类型 → 下期类型」的历史转移频率。"""
    if len(hist) < 12:
        return uniform()
    seg = hist[-window:]
    trans = {a: {b: 1.0 for b in GROUPS} for a in GROUPS}  # 拉普拉斯平滑
    for i in range(1, len(seg)):
        trans[seg[i - 1]["type"]][seg[i]["type"]] += 1.0
    row = trans[seg[-1]["type"]]
    total = sum(row.values())
    return normalize({g: row[g] / total for g in GROUPS})


def model_decay(hist, window=50, alpha=0.93):
    """衰减频率：近期的 大小 / 单双 结构，越近权重越高。"""
    if len(hist) < 8:
        return uniform()
    seg = hist[-window:]
    w_big = w_small = w_odd = w_even = 0.0
    for i, r in enumerate(reversed(seg)):
        w = alpha ** i
        if r["sum"] >= 14:
            w_big += w
        else:
            w_small += w
        if r["sum"] % 2 == 1:
            w_odd += w
        else:
            w_even += w
    tb = w_big + w_small
    to = w_odd + w_even
    pb = (w_big / tb) if tb > 0 else 0.5
    po = (w_odd / to) if to > 0 else 0.5
    p = {
        "小单": (1 - pb) * po,
        "小双": (1 - pb) * (1 - po),
        "大单": pb * po,
        "大双": pb * (1 - po),
    }
    return shrink(p, 0.60)


def model_meanrev(hist, window=36):
    """均值回归：近期和值偏离 13.5 越远，越倾向往回收。"""
    if len(hist) < 8:
        return uniform()
    seg = hist[-window:]
    mu = sum(r["sum"] for r in seg) / float(len(seg))
    pb = 0.5 + max(-0.18, min(0.18, (13.5 - mu) * 0.045))

    tail = seg[-14:]
    odd_ratio = sum(1 for r in tail if r["sum"] % 2 == 1) / float(len(tail))
    po = 0.5 + max(-0.12, min(0.12, (0.5 - odd_ratio) * 0.35))

    p = {
        "小单": (1 - pb) * po,
        "小双": (1 - pb) * (1 - po),
        "大单": pb * po,
        "大双": pb * (1 - po),
    }
    return shrink(p, 0.55)


MODELS = [
    ("iter",    "跨度积和", model_iter),
    ("markov",  "转移链",   model_markov),
    ("decay",   "衰减频率", model_decay),
    ("meanrev", "均值回归", model_meanrev),
]


# ==================== 权重 & 融合 ====================

def weights_from(per):
    """根据各模型的滚动回测成绩算权重（超额表现 = 高权重）。"""
    n_model = len(MODELS)
    scores = {}
    for mid, _, _ in MODELS:
        d = per.get(mid)
        if not d or d["n"] < 12:
            scores[mid] = 0.5
            continue
        r1 = d["t1"] / d["n"]          # 单挑命中率，理论 0.25
        r2 = d["t2"] / d["n"]          # 双组命中率，理论 0.50
        e1 = (r1 - 0.25) / 0.25
        e2 = (r2 - 0.50) / 0.50
        s = 0.55 * e1 + 0.45 * e2
        scores[mid] = max(0.08, 0.5 + 0.5 * s)

    total = sum(scores.values())
    w = {}
    for mid, _, _ in MODELS:
        w[mid] = 0.55 * (scores[mid] / total) + 0.45 / n_model
    return w


def fuse_dist(dists, weights):
    p = {g: 0.0 for g in GROUPS}
    default = 1.0 / max(1, len(dists))
    for mid, d in dists.items():
        w = weights.get(mid, default)
        for g in GROUPS:
            p[g] += w * d[g]
    return normalize(p)


def ensemble(hist, weights=None):
    dists = {}
    for mid, _, fn in MODELS:
        try:
            dists[mid] = normalize(fn(hist))
        except Exception:
            dists[mid] = uniform()
    if weights is None:
        weights = {mid: 1.0 / len(MODELS) for mid, _, _ in MODELS}

    p = fuse_dist(dists, weights)
    order = rank(p)
    single = order[0]
    kill = order[-1]
    triple = [g for g in order if g != kill]
    double = order[:2]
    return {
        "p": p,
        "dists": dists,
        "order": order,
        "single": single,
        "kill": kill,
        "triple": triple,
        "double": double,
        "conf": p[single],
    }


class WeightTracker:
    """在线权重跟踪：每结算一期就更新一次各模型成绩。"""

    def __init__(self):
        self.per = {mid: {"n": 0.0, "t1": 0.0, "t2": 0.0, "t3": 0.0} for mid, _, _ in MODELS}
        self.weights = {mid: 1.0 / len(MODELS) for mid, _, _ in MODELS}

    def observe(self, dists, actual):
        for mid, d in dists.items():
            order = rank(d)
            e = self.per[mid]
            e["n"] += 1
            e["t1"] += 1 if order[0] == actual else 0
            e["t2"] += 1 if actual in order[:2] else 0
            e["t3"] += 1 if actual in order[:3] else 0
        self._decay()
        self.weights = weights_from(self.per)

    def _decay(self):
        """样本攒到 240 期就对半折一次，让近期表现说话。"""
        n = self.per[MODELS[0][0]]["n"]
        if n >= 240:
            for e in self.per.values():
                e["n"] = 120.0
                e["t1"] *= 0.5
                e["t2"] *= 0.5
                e["t3"] *= 0.5

    def rate(self, mid, key):
        d = self.per.get(mid)
        if not d or d["n"] <= 0:
            return 0.0
        return d[key] / d["n"] * 100.0
