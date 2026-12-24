"""PC28 single-group adapters. All predictions consume only prior draws."""
import math
from decimal import Decimal, ROUND_HALF_UP
from functools import lru_cache

import emma_group_model as emma

ALGORITHMS = (
    ("tz_exclusive", "天真以为·独家杀组"),
)
PRIORITY = {key: index for index, (key, _) in enumerate(ALGORITHMS, 1)}
_SEQUENCE = {n: i for i, seq in enumerate((
    (0, 3, 9, 12, 15, 18, 21, 24, 27),
    (1, 4, 7, 10, 13, 16, 19, 22, 25),
    (2, 5, 8, 11, 14, 17, 20, 23, 26),
)) for n in seq}
_MISSING_GROUP = {
    True: {"小双": "小单", "小单": "小双", "大双": "大单", "大单": "大双"},
    False: {"小双": "大双", "小单": "大单", "大双": "小双", "大单": "小单"},
}
_MASK32 = (1 << 32) - 1
_EMMA_SOURCE_WINDOW = 100


def _mulberry32_first(seed):
    s = (seed + 0x6D2B79F5) & _MASK32
    t = ((s ^ (s >> 15)) * (s | 1)) & _MASK32
    t ^= (t + (t ^ (t >> 7)) * (t | 61)) & _MASK32
    return (t ^ (t >> 14)) / (1 << 32)


_QUANT = {d: Decimal(1).scaleb(-d) for d in range(1, 13)}


def _to_fixed(value, digits):
    # JS toFixed rounds the actual binary64 value, with decimal ties away from zero.
    q = Decimal.from_float(value).quantize(_QUANT.get(digits) or Decimal(1).scaleb(-digits), rounding=ROUND_HALF_UP)
    return format(q, "f")


def _digit_sum(text):
    return sum(int(c) for c in text if c in "0123456789")


def _nums(row):
    try:
        nums = tuple(int(row[k]) for k in "abc")
    except (KeyError, TypeError, ValueError):
        return None
    return nums if all(0 <= n <= 9 for n in nums) else None


def interval_kill(issue, total, low=2500, high=4500):
    """Return the original page's missing group, with its previous-issue seed."""
    low, high = low / 10000, high / 10000
    rand = _mulberry32_first(int(issue)) * (high - low) + low
    # The page converts the 3-place string back to Number, dropping trailing zeros.
    shape = emma.get_type(_digit_sum(_to_fixed(rand * total, 3)))
    rand_sum = _digit_sum(_to_fixed(rand, 8).split(".")[1][:3])
    same = rand_sum in _SEQUENCE and _SEQUENCE[rand_sum] == _SEQUENCE.get(total)
    return _MISSING_GROUP[same][shape]


def exclusive_kill(latest, third):
    """Use the original killType, not the effectiveKill used for double picks."""
    a, b, c = latest
    divisor = 100 * a + 10 * b + c
    if divisor == 0:
        return None
    x, y, z = third
    value = (100 * x + 10 * y + z) / 10 / divisor / (5 * math.pi)
    return emma.get_type(_digit_sum(_to_fixed(value, 12).split(".")[1][:3]))


_RECORD_CACHE = {
    (a, b, c): {"nums": (a, b, c), "sum": a + b + c, "type": emma.get_type(a + b + c)}
    for a in range(10) for b in range(10) for c in range(10)
}


def _record(nums):
    rec = _RECORD_CACHE.get(nums)
    if rec is not None:
        return rec
    total = sum(nums)
    return {"nums": nums, "sum": total, "type": emma.get_type(total)}


@lru_cache(maxsize=16384)
def _emma_dists(window):
    return emma.ensemble([_record(nums) for nums in window])["dists"]


@lru_cache(maxsize=512)
def _emma_kill_cached(history):
    if len(history) < emma.MIN_HISTORY or None in history:
        return None
    tracker = emma.WeightTracker()
    for i in range(emma.MIN_HISTORY, len(history)):
        window = history[max(0, i - emma.HISTORY_WINDOW):i]
        tracker.observe(_emma_dists(window), emma.get_type(sum(history[i])))
    dists = _emma_dists(history[-emma.HISTORY_WINDOW:])
    return emma.rank(emma.fuse_dist(dists, tracker.weights))[-1]


def emma_kill(history):
    """Replay the original models on a fixed 100-draw source window.

    The next draw is unknown. Fit on already settled draws, using at most the
    original 90 draws for each model prediction and observing each draw once.
    """
    return _emma_kill_cached(tuple(history[-_EMMA_SOURCE_WINDOW:]))


def predict(key, rows, end):
    if key == "qt_interval":
        desc = "默认区间 2500–4500；按大厅口径结算，13/14 不额外计为命中"
        if not end:
            return None, "历史数据不足"
        prior = rows[end - 1]
        nums = _nums(prior)
        try:
            return (interval_kill(prior["issue"], sum(nums)), desc) if nums else (None, "开奖数据不完整")
        except (KeyError, TypeError, ValueError):
            return None, "上期期号无效"
    if key == "tz_exclusive":
        if end < 3:
            return None, "历史数据不足 3 期"
        latest, third = _nums(rows[end - 1]), _nums(rows[end - 3])
        if latest is None or third is None:
            return None, "开奖数据不完整"
        killed = exclusive_kill(latest, third)
        return (killed, "使用原始杀组") if killed else (None, "最新开奖为 000，本期不出结果")
    if key == "emma_three":
        history = tuple(_nums(row) for row in rows[max(0, end - _EMMA_SOURCE_WINDOW):end])
        killed = emma_kill(history)
        return (killed, "四模型融合；只用已开奖期更新权重") if killed else (None, "有效历史数据不足")
    if key in ("qingshui_bit", "muhai_combo"):
        from new_html_group_algos import predict as html_predict
        return html_predict(key, rows, end)
    return None, ""
