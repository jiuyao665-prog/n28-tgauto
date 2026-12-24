# -*- coding: utf-8 -*-
"""dragon_patterns.py —— 长龙捕手的「形态识别」引擎（mk417）

背景
----
原来 dragon_store 只会认一种形态：同内容连续开出（AAAA）。
真实牌路上还有两类高频结构抓不到：
    · 交替：  A B A B A B
    · ABB：   A B B A B B A B B
这两类在长龙断掉后的震荡段里非常常见，漏掉等于漏一半机会。

本模块把「最近 N 期是什么结构」抽象成 4 种形态，每种独立开关 + 独立阈值：

  loop  循环连出   A A A A A          阈值 = 连续期数
  alt   交替连出   A B A B A（A≠B）   阈值 = 交替期数
  abb   ABB 循环   A B B A B B        阈值 = 3 的倍数期数（按组算更直观）
  odds  赔率循环   A B C D A B C D    阈值 = 循环期数
        「多 token 大循环」我的理解：近期出现过的不同内容按首次出现顺序
        排成一个环，新开奖沿着这个环一轮一轮往下走。例如最近是
        大 → 小 → 单 → 双 → 大 → 小 → 单 → 双 ……
        环的长度 >= 2 才算成立（长度 1 就退化成 loop 了）。
        这一档我做成保守判定：只有环长 >= 3 且已经走完至少一整圈才认，
        避免把随机噪声误判成循环。

设计原则
--------
1. **纯函数**：不读写文件、不碰全局状态，方便单测。
2. **宁可漏判，不可误判**：长龙捕手直接决定出注，判错是真金白银。
   所以每个形态都要求「结构完整」才返回命中，缺一期就返回 None。
3. **阈值语义统一**：都表示「至少要看到的连续期数」，
   调用方拿到的是 `got`（实际连续期数）和 `need`（阈值），自己比较。
"""
from collections import OrderedDict


# 形态 key ↔ 中文名（前端展示用）
PATTERNS = [
    ("loop", "连出长龙", "同形态连续 N 期（如 小单×5）"),
    ("alt", "ABAB 交替", "两形态严格交替（如 A B A B A）"),
    ("abb", "ABB 循环", "A B B 周期重复"),
    ("odds", "多形态循环", "3+ 形态按固定顺序循环"),
]
PATTERN_KEYS = [k for k, _n, _d in PATTERNS]
PATTERN_NAME = {k: n for k, n, _d in PATTERNS}
PATTERN_DESC = {k: d for k, _n, d in PATTERNS}

# 每种形态的默认阈值（期数）
DEFAULT_NEED = {
    "loop": 5,
    "alt": 5,
    "abb": 6,     # 6 = 2 组 ABB
    "odds": 6,
}

MIN_NEED = 2
MAX_NEED = 30


def clamp_need(v, pattern="loop"):
    """阈值夹紧。abb 必须是 3 的倍数（不足则向上取）。"""
    try:
        n = int(float(v))
    except Exception:
        n = DEFAULT_NEED.get(pattern, 5)
    if n < MIN_NEED:
        n = MIN_NEED
    if n > MAX_NEED:
        n = MAX_NEED
    if pattern == "abb":
        # ABB 以 3 为一组，阈值取整组
        n = max(3, (n + 2) // 3 * 3)
    return n


# ---------------------------------------------------------------------------
# 四种形态的「当前连开长度」计算
# ---------------------------------------------------------------------------

def run_loop(seq):
    """循环连出：从最新往回数，同内容连续几期。

    A A A A → 4, 'A'
    A A B   → 1, 'B'（最新是 B，只有 1 期）
    """
    if not seq:
        return 0, None
    cur = seq[-1]
    n = 1
    for i in range(len(seq) - 2, -1, -1):
        if seq[i] == cur:
            n += 1
        else:
            break
    return n, cur


def run_alt(seq):
    """交替连出（严格两符号 A B A B）：从最新往回数，严格在最后两个符号之间交替。

    A B A B     → (4, 'A')（规律延续下一期是 A；砍龙即下除 A 以外的全部）
    A B A B A   → (5, 'B')
    A B C D     → (2, 'C')（4 符号各不相同，不是 ABAB，绝不误报 4 期）
    A B A A     → (0, None)（最后两期相同，交替已断）
    """
    if len(seq) < 2:
        return 0, None
    b = seq[-1]
    a = seq[-2]
    if not a or not b or a == b:
        return 0, None
    n = 2
    for k in range(2, len(seq)):
        want = b if (k % 2 == 0) else a
        if seq[len(seq) - 1 - k] == want:
            n += 1
        else:
            break
    # 规律延续下一期应为 a（与最新一期 b 交替）
    return n, a


def run_abb(seq):
    """ABB 循环：X Y Y 重复（从末尾锚定严格验证）。"""
    n = len(seq)
    if n < 3:
        return 0, None

    best = None      # (got, ph, X, Y)
    for ph in (0, 1, 2):
        assign = {}      # "X" / "Y" → 符号
        cnt = 0
        for k in range(0, n):
            i = n - 1 - k
            pos = (ph - k) % 3
            key = "X" if pos == 0 else "Y"
            v = seq[i]
            if key in assign:
                if assign[key] != v:
                    break
            else:
                assign[key] = v
            cnt += 1
        # 必须同时知道 X 和 Y，且 X != Y（否则退化成 loop / 不是 ABB）
        if "X" not in assign or "Y" not in assign:
            continue
        if assign["X"] == assign["Y"]:
            continue
        if cnt < 3:
            continue
        if best is None or cnt > best[0]:
            best = (cnt, ph, assign["X"], assign["Y"])

    if best is None:
        return 0, None
    got, ph, bx, by = best

    # 下一期处在周期第 (ph + 1) % 3 位：0 → X，1/2 → Y
    target = bx if (ph + 1) % 3 == 0 else by
    if not target:
        return 0, None
    return got, target


def run_odds(seq):
    """多形态循环（从末尾锚定）：检查最近是否正在走 3~8 长度的固定周期环。

    例：
      ... A B C A B C           → m=3, got=6, target='A'
      ... A B C D A B C D       → m=4, got=8, target='A'
      ... A B C D A B C D A     → m=4, got=9, target='B'

    要求：
      1. 环长 m ∈ [3, 8]，且末尾 m 期元素互不相同（排除 loop/alt）
      2. 至少完整走完 2 圈（got >= 2 * m），避免随机噪声误报
      3. 从末尾锚定，不受数万期前历史出现顺序影响
    """
    n = len(seq)
    if n < 6:
        return 0, None
    best_got = 0
    best_target = None
    max_m = min(8, n // 2)
    for m in range(3, max_m + 1):
        tail = seq[n - m:]
        if len(set(tail)) != m:
            continue
        matched = 0
        for i in range(n - m - 1, -1, -1):
            if seq[i] == seq[i + m]:
                matched += 1
            else:
                break
        got = m + matched
        if got >= 2 * m:
            nxt = seq[n - m]
            if nxt and nxt != seq[-1] and got > best_got:
                best_got = got
                best_target = nxt
    if best_got <= 0 or not best_target:
        return 0, None
    return best_got, best_target


# 分发表
RUNNERS = {
    "loop": run_loop,
    "alt": run_alt,
    "abb": run_abb,
    "odds": run_odds,
}


def detect(seq, pattern):
    """统一入口：返回 (got, target)。got=0 表示结构不成立。"""
    fn = RUNNERS.get(pattern)
    if fn is None:
        return 0, None
    try:
        return fn(seq)
    except Exception:
        return 0, None


def scan_all(seq, enabled=None, needs=None):
    """一次扫所有已启用形态，返回命中列表。

    enabled: {"loop": True, ...}，缺省按全开
    needs:   {"loop": 2, ...}，缺省用 DEFAULT_NEED
    返回 [(pattern, got, need, target), ...]，按 got 降序
    """
    enabled = enabled or {k: True for k in PATTERN_KEYS}
    needs = needs or {}
    out = []
    for k in PATTERN_KEYS:
        if not enabled.get(k):
            continue
        need = clamp_need(needs.get(k, DEFAULT_NEED.get(k, 2)), k)
        got, target = detect(seq, k)
        if got <= 0 or not target:
            continue
        if got < need:
            continue
        out.append((k, got, need, target))
    out.sort(key=lambda x: (-x[1], x[0]))
    return out