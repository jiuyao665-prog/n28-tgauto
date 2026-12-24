# -*- coding: utf-8 -*-
"""长龙捕手 · 独立模块（与「跟投模式」并列，位于其下方一张卡片）

思路（与历史页「长龙预测」同源，复用 dragon_predict 的口径）：
  1. 把开奖按维度切形态：大小 bs / 单双 oe / 组合 combo / 龙虎 lh / 边中 edge
  2. 数「同一形态连续开出」的期数 = 当前龙长
  3. 连开期数 >= minLen（最低追几龙）→ 判定「有龙」，本期出手（顺势跟龙）

与其它模块的关系：
  - 与「普通下注 / 特殊杀组 / 自动追号」完全独立，各自独立开关、独立金额
  - 与「跟投模式」并列但互不影响：跟投是复制别人的注，本卡是自己按龙势出注
  - 「跟投开了就不发」的互斥只针对 chase（跟投），本卡不受影响

配置：dragon_config.json
"""
import json
import os
import time

try:
    import betfmt                       # 【mk101】分隔符统一出口（读 betFormat）
except Exception:
    betfmt = None

try:
    import refund_rules as _rr          # 【mk336】统一返本判定
except Exception:
    _rr = None
# 【mk417】形态识别引擎（loop / alt / abb / odds 四种）
try:
    import dragon_patterns as _dp
except Exception:
    _dp = None

HERE = os.path.dirname(os.path.abspath(__file__))
try:
    import user_ctx as _uc
except Exception:
    _uc = None

BIG_AT = 14
LABEL = "长龙捕手"
MAX_LEVEL = 20

KIND_SHAPE = "shape"      # 形态注（大/小/单/双/龙/虎/边/中）
KIND_COMBO = "combo"      # 组合注（大单/大双/小单/小双）

# 维度 → odds_model 盘口键（赔率表按盘口分区存放）
ODDS_KEY = {
    "bs": "base",           # 大小 → 大小单双盘
    "oe": "base",           # 单双 → 大小单双盘
    "combo": "combo",       # 组合盘
    "lh": "lh",             # 龙虎合盘
    "edge": "edge",         # 边中盘
    KIND_SHAPE: "base",     # 兜底
    KIND_COMBO: "combo",    # 兜底
}

# 维度定义：(key, 中文名, 候选值列表, 出注单类)
DIMS = [
    ("bs", "大小", ["大", "小"], KIND_SHAPE),
    ("oe", "单双", ["单", "双"], KIND_SHAPE),
    ("combo", "组合", ["大单", "大双", "小单", "小双"], KIND_COMBO),
    ("lh", "龙虎", ["龙", "虎"], KIND_SHAPE),
    ("edge", "边中", ["边", "中"], KIND_SHAPE),
]
DIM_KEYS = [d[0] for d in DIMS]
DIM_NAME = {d[0]: d[1] for d in DIMS}
DIM_CANDS = {d[0]: d[2] for d in DIMS}
DIM_KIND = {d[0]: d[3] for d in DIMS}

# 出击方向：cut=砍龙（反打：下该维度除预测延续项外的全部）/ follow=追龙（顺势下延续项）
PLAY_MODES = [
    ("cut", "砍龙"),
    ("follow", "追龙"),
]
PLAY_MODE_KEYS = [m[0] for m in PLAY_MODES]

# 大小/单双下注方式：single=直接下（大/小/单/双） / combo=拆组合（大→大单+大双，小→小单+小双，单/双同理）
SHAPE_BET_MODES = [
    ("single", "直接下（大/小/单/双）"),
    ("combo", "拆组合（如 大单+大双）"),
]
SHAPE_BET_MODE_KEYS = [m[0] for m in SHAPE_BET_MODES]

SPLIT_TO_COMBO = {
    "大": ["大单", "大双"],
    "小": ["小单", "小双"],
    "单": ["大单", "小单"],
    "双": ["大双", "小双"],
}


def _expand_bet_targets(dim, targets, shape_bet_mode):
    """按 shape_bet_mode 决定是否把大小/单双拆成对应双组合。
    返回 (expanded_targets, is_split_combo)
    """
    if shape_bet_mode == "combo" and dim in ("bs", "oe"):
        out = []
        split_used = False
        for t in targets:
            sub = SPLIT_TO_COMBO.get(t)
            if sub:
                out.extend(sub)
                split_used = True
            else:
                out.append(t)
        return out, split_used
    return list(targets), False

# 砍龙未中策略：once=只砍1期（默认，同条龙没中就停手等新龙） / retry=没中继续砍（最多 cutMaxTries 期，0=不限）
CUT_MODES = [
    ("once", "只砍 1 期"),
    ("retry", "没中继续砍"),
]
CUT_MODE_KEYS = [m[0] for m in CUT_MODES]


def _cut_limit(d):
    """返回同一条龙最多允许砍几期：1=只砍1期；>1=最多连砍N期；0=不限直到砍中。"""
    cm = (d.get("cutMode") if isinstance(d, dict) else None) or "once"
    if cm != "retry":
        return 1
    try:
        n = int(float(d.get("cutMaxTries") if d.get("cutMaxTries") is not None else 3))
    except Exception:
        n = 3
    return max(0, min(20, n))


def _dragon_sig(dim, pat, got, issues):
    """生成某条龙的唯一签名：同条龙每延续一期，其起始期号不变，断龙后新龙起始期号必然变化。"""
    if not issues or got <= 0:
        return "%s:%s:0" % (dim, pat)
    idx = max(0, len(issues) - int(got))
    return "%s:%s:%s" % (dim, pat, issues[idx])


def _dragon_attempts(d, dim, sig):
    """查询同一条龙（同维度、同签名）已砍过几期。"""
    if not isinstance(d, dict) or not sig:
        return 0
    st = d.get("state") or {}
    trk = st.get("dragonTrack")
    if not isinstance(trk, dict):
        return 0
    rec = trk.get(dim)
    if not isinstance(rec, dict):
        return 0
    if rec.get("sig") == sig:
        try:
            return max(0, int(rec.get("attempts") or 0))
        except Exception:
            return 0
    return 0

# 龙形
SHAPES = [("long", "长龙"), ("jump", "跳龙"), ("any", "任意龙")]
SHAPE_KEYS = [s[0] for s in SHAPES]

# 停龙策略
STOP_MODES = [
    ("none", "不设上限"),
    ("periods", "追满 N 期停"),
    ("onbreak", "龙断即停"),
]


# ---------------------------------------------------------------------------
# 用户隔离
# ---------------------------------------------------------------------------
def _rr_net(draw, content, amt, odds):
    """【mk336】按返本规则算净盈亏。返回 (profit, state, reason)
    state: lose / win / refund
    如果 refund_rules 不可用，退回原来的朴素算法。
    """
    if _rr is not None:
        try:
            return _rr.settle_item(draw, content, amt, odds)
        except Exception:
            pass
    # 兜底：原算法
    try:
        amt = float(amt or 0); odds = float(odds or 0)
    except Exception:
        return 0.0, "lose", ""
    if odds > 0:
        return round(amt * (odds - 1.0), 2), "win", ""
    return -amt, "lose", ""


def _store():
    """当前用户的长龙捕手配置文件路径。"""
    if _uc is not None:
        try:
            return _uc.path_of("dragon_config.json")
        except Exception:
            pass
    return os.path.join(HERE, "dragon_config.json")


def _datasets():
    """开奖数据集路径候选（按当前彩种模式隔离）。"""
    mode = "jnd28"
    if _uc is not None:
        try:
            mode = _uc.get_mode()
        except Exception:
            mode = "jnd28"
    fname = "hash28_dataset.json" if mode == "hash28" else "pc28_dataset.json"
    out = []
    for p in (os.path.join(HERE, "..", fname),
              os.path.join(HERE, fname)):
        out.append(os.path.abspath(p))
    return out


# ---------------------------------------------------------------------------
# 形态判定（与 dragon_predict / mk40_play 同口径）
# ---------------------------------------------------------------------------
def _sum_of(r):
    try:
        v = r.get("sum")
        if v is not None:
            return int(v)
    except Exception:
        pass
    try:
        v = r.get("s")
        if v is not None:
            return int(v)
    except Exception:
        pass
    try:
        return int(r.get("a")) + int(r.get("b")) + int(r.get("c"))
    except Exception:
        return None


def shape_of(dim, r):
    """取某条开奖在某维度上的形态；取不到返回 None。"""
    s = _sum_of(r)
    if dim == "lh":
        try:
            a = int(r.get("a") if r.get("a") is not None else r.get("num1"))
            c = int(r.get("c") if r.get("c") is not None else r.get("num3"))
        except Exception:
            return None
        return "龙" if a > c else ("虎" if a < c else "合")
    if s is None:
        return None
    if dim == "bs":
        return "大" if s >= BIG_AT else "小"
    if dim == "oe":
        return "单" if (s % 2) else "双"
    if dim == "combo":
        return ("大" if s >= BIG_AT else "小") + ("单" if (s % 2) else "双")
    if dim == "edge":
        # 与 custom_play.hit 权威口径一致：中 = 10~17（占比 56%），边 = 两端（占比 44%）
        return "中" if 10 <= s <= 17 else "边"
    return None


def _hist_rows():
    """读历史开奖（旧→新）。优先复用 n28_engine 内存缓存，避免每次请求重复解析 2MB JSON。"""
    try:
        import sys as _s
        _root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        if _root not in _s.path:
            _s.path.insert(0, _root)
        import n28_engine as _E
        rows = _E.load_dataset()
        if rows:
            return rows[-200:]
    except Exception:
        pass
    for p in _datasets():
        try:
            with open(p, encoding="utf-8") as f:
                d = json.load(f)
            rows = d if isinstance(d, list) else (d.get("rows") or d.get("list") or [])
            if rows:
                return rows[-200:]
        except Exception:
            continue
    return []


def _seq_with_issues(rows, dim):
    """该维度的形态序列与对应期号（旧→新，两者等长），剔除取不到值的。"""
    seq = []
    issues = []
    for idx, r in enumerate(rows):
        v = shape_of(dim, r)
        if v:
            seq.append(v)
            iss = str(r.get("issue") or r.get("qihao") or r.get("expect") or ("#%d" % idx))
            issues.append(iss)
    return seq, issues


def _seq(rows, dim):
    """该维度的形态序列（旧→新），剔除取不到值的。"""
    return _seq_with_issues(rows, dim)[0]


def _cur_run(seq, shape):
    """当前从最新往回数的连开长度。

    long : 同形态连续期数（龙越长越长）
    jump : 交替跳龙长度（连续一正一反的期数）
    any  : 同 long
    返回 (命中与否所需的最长长度, 当前押的形态)
    """
    if not seq:
        return 0, None
    cur = seq[-1]
    if shape == "jump":
        alt = 1
        for i in range(len(seq) - 1, 0, -1):
            if seq[i] != seq[i - 1]:
                alt += 1
            else:
                break
        return alt, cur
    run = 1
    for i in range(len(seq) - 2, -1, -1):
        if seq[i] == cur:
            run += 1
        else:
            break
    return run, cur


def _runs_of(seq, value):
    """某形态的历史连开长度列表（旧→新）。"""
    runs = []
    cur = 0
    for v in seq:
        if v == value:
            cur += 1
        else:
            if cur:
                runs.append(cur)
            cur = 0
    if cur:
        runs.append(cur)
    return runs


# ---------------------------------------------------------------------------
# 龙势分析（供卡片预览与实时牌路监控）
# ---------------------------------------------------------------------------
def scan(rows=None, dims=None, min_len=5, d=None):
    """扫描各维度当前牌路与形态命中情况。返回 list（已命中优先，其次按期数降序）。"""
    rows = rows if rows is not None else _hist_rows()
    dims = dims or DIM_KEYS
    pats = _norm_patterns(d.get("patterns")) if isinstance(d, dict) else _blank_patterns()
    enabled = {k: bool(v.get("on")) for k, v in pats.items()}
    needs = {k: v.get("need") for k, v in pats.items()}
    play_mode = (d.get("playMode") if isinstance(d, dict) else None) or "cut"
    if play_mode not in PLAY_MODE_KEYS:
        play_mode = "cut"
    shape_bet_mode = (d.get("shapeBetMode") if isinstance(d, dict) else None) or "single"
    if shape_bet_mode not in SHAPE_BET_MODE_KEYS:
        shape_bet_mode = "single"
    cut_lim = _cut_limit(d) if isinstance(d, dict) else 1
    active_set = set(_active_dims(d)) if isinstance(d, dict) else set(DIM_KEYS)
    pat_order = _dp.PATTERN_KEYS if _dp is not None else ["loop", "alt", "abb", "odds"]
    out = []
    for dim in dims:
        if dim not in DIM_CANDS:
            continue
        seq, issues = _seq_with_issues(rows, dim)
        if len(seq) < 2:
            continue
        cands = DIM_CANDS[dim]
        run, cur = _cur_run(seq, "long")
        if _dp is not None:
            alt, _alt_t = _dp.run_alt(seq)
            raw_hits = _dp.scan_all(seq, enabled=enabled, needs=needs)
            valid_hits = [h for h in raw_hits if h[3] in cands]
        else:
            alt, _c2 = _cur_run(seq, "jump")
            valid_hits = ([("loop", run, int(min_len), cur)]
                          if cur in cands and run >= int(min_len) else [])
        best_pat = best_pname = best_target = None
        best_got = 0
        best_need = int(min_len)
        will_bet = []
        hit = False
        cut_attempts = 0
        cut_exhausted = False
        if valid_hits:
            best_pat, best_got, best_need, best_target = max(
                valid_hits,
                key=lambda x: (x[1], -(pat_order.index(x[0]) if x[0] in pat_order else 99)))
            best_pname = _dp.PATTERN_NAME.get(best_pat, best_pat) if _dp is not None else best_pat
            hit = True
            sig = _dragon_sig(dim, best_pat, best_got, issues)
            cut_attempts = _dragon_attempts(d, dim, sig)
            if cut_lim > 0 and cut_attempts >= cut_lim:
                cut_exhausted = True
            raw_bet = ([c for c in cands if c != best_target]
                       if play_mode == "cut" else [best_target])
            will_bet, _ = _expand_bet_targets(dim, raw_bet, shape_bet_mode)
            if cut_exhausted:
                will_bet = []
        else:
            # 未达阈值时，展示当前最明显的形态进度（优先连出或严格交替）
            if alt >= run and alt >= 3 and _dp is not None:
                best_pat = "alt"
                best_pname = _dp.PATTERN_NAME.get("alt", "ABAB 交替")
                best_got = alt
                best_need = int(needs.get("alt", 5))
                best_target = _alt_t if _alt_t in cands else None
            else:
                best_pat = "loop"
                best_pname = _dp.PATTERN_NAME.get("loop", "连出长龙") if _dp is not None else "连出长龙"
                best_got = run
                best_need = int(needs.get("loop", min_len))
                best_target = cur if cur in cands else None

        runs = _runs_of(seq, cur)
        hist = runs[:-1] if (runs and runs[-1] == run) else runs[:]
        max_ever = max(hist) if hist else 0
        stay = brk = 0
        n = 0
        for i, v in enumerate(seq):
            if v == cur:
                n += 1
                if n == run and i + 1 < len(seq):
                    if seq[i + 1] == cur:
                        stay += 1
                    else:
                        brk += 1
            else:
                n = 0
        denom = stay + brk
        follow = round(stay * 100.0 / denom, 1) if denom else 0.0
        eff_len = max(run, best_got)
        if eff_len >= 8:
            level, level_txt = "extreme", "超长龙"
        elif eff_len >= 6:
            level, level_txt = "long", "长龙"
        elif eff_len >= 4:
            level, level_txt = "mid", "中龙"
        else:
            level, level_txt = "short", "短龙"
        out.append({
            "dim": dim, "dimName": DIM_NAME[dim],
            "active": dim in active_set,
            "value": cur, "len": run, "alt": alt,
            "pattern": best_pat, "patternName": best_pname,
            "got": best_got, "need": best_need,
            "target": best_target, "willBet": will_bet,
            "playMode": play_mode,
            "cutAttempts": cut_attempts,
            "cutLimit": cut_lim,
            "cutExhausted": cut_exhausted,
            "maxEver": max_ever, "samples": denom,
            "stayCnt": stay, "breakCnt": brk,
            "followRate": follow,
            "breakRate": round(100.0 - follow, 1) if denom else 0.0,
            "level": level, "levelText": level_txt,
            "hit": hit and (not cut_exhausted),
            "patternHit": hit,
            "recent": seq[-12:],
        })
    out.sort(key=lambda x: (
        0 if (x["hit"] and x["active"]) else (1 if x["hit"] else 2),
        -int(x.get("got") or x.get("len") or 0),
        DIM_KEYS.index(x["dim"]) if x["dim"] in DIM_KEYS else 99,
    ))
    return out


# ---------------------------------------------------------------------------
# 配置结构
# ---------------------------------------------------------------------------
# 配置版本号：用于「旧配置一次性迁移」
#   v1 → v2：全维度扫龙 + 最小龙长 2 + 龙断即停
#   v2 → v3：大简化（任何龙都追、只填金额、反倍投）
#   v3 → v4：修复 v3 清空 dims 导致不出手；默认砍龙（反打其余全部）+ 连出/ABAB 5期 + 马丁倍投
CFG_VERSION = 4

ANY_MIN_LEN = 5          # 默认成龙阈值：5 期
REVERSE_MODE = "reverse" # 反倍投标识


def _migrate(d):
    """【mk147】把旧配置升级到「全维度扫龙 + 龙断即停」语义。"""
    try:
        ver = int(d.get("cfgVersion") or 0)
    except Exception:
        ver = 0
    if ver >= 2:
        return d, False
    changed = []
    if not d.get("multiDims"):
        d["multiDims"] = True
        changed.append("多维度扫龙")
    try:
        _ml = int(d.get("minLen") or 3)
    except Exception:
        _ml = 3
    if _ml > 2:
        d["minLen"] = 2
        changed.append("最小龙长→2")
    if (d.get("stopMode") or "none") == "none":
        d["stopMode"] = "onbreak"
        changed.append("停龙→龙断即停")
    d["cfgVersion"] = 2
    return d, bool(changed)


def _migrate_v3(d):
    """【mk148】v2 → v3：大简化（保留历史兼容，随后由 _migrate_v4 接管）。"""
    try:
        ver = int(d.get("cfgVersion") or 0)
    except Exception:
        ver = 0
    if ver >= 3:
        return d, False
    if not d.get("multiDims"):
        d["multiDims"] = True
    d["dims"] = []
    d["shape"] = "any"
    try:
        _ml = int(d.get("minLen") or 3)
    except Exception:
        _ml = 3
    d["minLen"] = 2 if _ml > 2 else _ml
    d["stopMode"] = "onbreak"
    ch = d.get("chase")
    if not isinstance(ch, dict):
        ch = {}
    if ch.get("model") not in ("martin", "reverse"):
        ch["model"] = "reverse"
    d["chase"] = ch
    d["cfgVersion"] = 3
    return d, True


def _migrate_v4(d):
    """v3 → v4：升级为可用版砍龙捕手。

    修复以下线上旧配置问题（只在 cfgVersion < 4 时执行一次，不覆盖用户之后的手改）：
      1. v3 曾把 dims 清成 []，后来 _active_dims 改成空=不扫，导致老配置永远不出手 → 恢复 5 维度
      2. 默认出击方向设为 cut（砍龙：下注除预测延续项以外的全部）
      3. 默认倍投模型改为 martin（输了加倍，赢了归零，贴合砍龙）
      4. 把旧默认阈值 loop=2 / alt=3 提升到 5 期，并开启 ABAB 交替形态
    """
    try:
        ver = int(d.get("cfgVersion") or 0)
    except Exception:
        ver = 0
    if ver >= CFG_VERSION:
        return d, False
    if not d.get("dims"):
        d["dims"] = list(DIM_KEYS)
    if d.get("playMode") not in PLAY_MODE_KEYS:
        d["playMode"] = "cut"
    ch = d.get("chase")
    if not isinstance(ch, dict):
        ch = _blank_chase()
    # v3 强制写了 reverse，升到 v4 时切回更适合砍龙的 martin
    ch["model"] = "martin"
    d["chase"] = ch
    pats = _norm_patterns(d.get("patterns"))
    if int(pats["loop"].get("need") or 0) <= 2:
        pats["loop"]["need"] = 5
    if int(pats["alt"].get("need") or 0) <= 3:
        pats["alt"]["need"] = 5
    if not pats["alt"].get("on"):
        pats["alt"]["on"] = True
    d["patterns"] = pats
    if int(d.get("minLen") or 0) <= 2:
        d["minLen"] = ANY_MIN_LEN
    d["cfgVersion"] = CFG_VERSION
    return d, True


def _blank_chase():
    """倍投配置。
    model: 'martin'（马丁：输了加倍，适合砍龙）/ 'reverse'（反倍投：赢了加倍，适合追龙）
    """
    return {"enabled": False, "factor": 2.0, "maxLevel": 5,
            "maxStake": 0, "resetOnHit": True,
            "model": "martin"}


def _blank_state():
    return {
        "status": "idle", "level": 0, "bets": 0, "lose": 0,
        "totalBet": 0.0, "profit": 0.0, "histProfit": 0.0, "hits": 0,
        "lastBet": None, "lastResult": None, "startedAt": None,
        "followPeriods": 0,      # 已连续跟了这条龙几期
        "lastDragon": None,      # 上次跟的形态
        "dragonKey": None,       # 兼容字段（保留）
        "dragonDim": None,       # 兼容字段（保留）
        "dragonShape": None,     # 兼容字段（保留）
        "waitingNew": False,     # 兼容字段（保留）
        "winStreak": 0,          # 反倍投连胜计数
        # 每维度当前正在砍的龙签名与已砍期数：{dim: {"sig": ..., "attempts": 1, "lastBetIssue": ...}}
        "dragonTrack": {},
        # mk261: 未结算注单挂起队列（防被下期 mark_sent 覆盖丢失）
        "pendingSettle": [],
    }


def _blank():
    """默认配置：砍龙（反打其余全部，默认同龙只砍 1 期）+ 连出/ABAB 5期 + 5维度全开 + 马丁倍投。"""
    return {
        "cfgVersion": CFG_VERSION,
        "enabled": False,
        "playMode": "cut",        # cut=砍龙（反打） / follow=追龙（顺追）
        "shapeBetMode": "single", # single=大小/单双直接下 / combo=拆组合(大→大单+大双等)
        "cutMode": "once",        # once=同龙只砍1期（默认） / retry=没中继续砍
        "cutMaxTries": 3,         # retry 模式下同龙最多连砍几期（0=不限直到砍中）
        "betAmount": 100,         # 形态维度每注金额（大小/单双/龙虎/边中，整数）
        "betCombo": 50,           # 组合维度每注金额（组合龙及大小/单双拆组合每组金额，整数）
        "chase": _blank_chase(),  # 倍投设置
        "state": _blank_state(),
        # 四种形态各自开关 + 阈值（期数）
        "patterns": _blank_patterns(),
        # ---- 兼容字段 ----
        "dim": "bs",
        "shape": "any",
        "minLen": ANY_MIN_LEN,
        "multiDims": True,
        "dims": list(DIM_KEYS),
        "stopMode": "onbreak",
        "maxPeriods": 5,
    }


def _blank_patterns():
    """四种形态的默认配置：默认开「连出长龙 5 期」与「ABAB 交替 5 期」。"""
    return {
        "loop": {"on": True, "need": 5},
        "alt": {"on": True, "need": 5},
        "abb": {"on": False, "need": 6},
        "odds": {"on": False, "need": 6},
    }


def _norm_patterns(raw):
    """把配置里的 patterns 收敛成合法结构，防脏数据。"""
    out = _blank_patterns()
    if not isinstance(raw, dict):
        return out
    for k in out:
        item = raw.get(k)
        if isinstance(item, dict):
            out[k]["on"] = bool(item.get("on"))
            need = item.get("need", out[k]["need"])
            if _dp is not None:
                out[k]["need"] = _dp.clamp_need(need, k)
            else:
                try:
                    out[k]["need"] = max(2, min(30, int(float(need))))
                except Exception:
                    pass
        elif isinstance(item, bool):
            out[k]["on"] = item
    return out


def _clamp(d):
    """夹紧字段，防脏数据（金额严格整数化）。"""
    d["patterns"] = _norm_patterns(d.get("patterns"))
    if d.get("playMode") not in PLAY_MODE_KEYS:
        d["playMode"] = "cut"
    if d.get("shapeBetMode") not in SHAPE_BET_MODE_KEYS:
        d["shapeBetMode"] = "single"
    if d.get("cutMode") not in CUT_MODE_KEYS:
        d["cutMode"] = "once"
    try:
        _cmt = d.get("cutMaxTries")
        d["cutMaxTries"] = max(0, min(20, int(float(3 if _cmt is None else _cmt))))
    except Exception:
        d["cutMaxTries"] = 3
    if d.get("dim") not in DIM_KEYS:
        d["dim"] = "bs"
    if d.get("shape") not in SHAPE_KEYS:
        d["shape"] = "any"
    if d.get("stopMode") not in [s[0] for s in STOP_MODES]:
        d["stopMode"] = "onbreak"
    try:
        d["minLen"] = max(2, min(30, int(float(d.get("minLen") or ANY_MIN_LEN))))
    except Exception:
        d["minLen"] = ANY_MIN_LEN
    try:
        d["betAmount"] = _int_stake(d.get("betAmount"), min_pos=0)
    except Exception:
        d["betAmount"] = 100
    try:
        d["betCombo"] = _int_stake(d.get("betCombo"), min_pos=0)
    except Exception:
        d["betCombo"] = 50
    try:
        d["maxPeriods"] = max(1, min(99, int(float(d.get("maxPeriods") or 5))))
    except Exception:
        d["maxPeriods"] = 5
    ds = d.get("dims")
    if not isinstance(ds, (list, tuple)):
        ds = []
    seen = set()
    clean_ds = []
    for x in ds:
        if x in DIM_KEYS and x not in seen:
            seen.add(x)
            clean_ds.append(x)
    d["dims"] = clean_ds
    d["multiDims"] = bool(d.get("multiDims"))
    d["enabled"] = bool(d.get("enabled"))
    ch = d.get("chase")
    if not isinstance(ch, dict):
        ch = _blank_chase()
    try:
        ch["factor"] = max(1.0, min(100.0, round(float(ch.get("factor") or 2.0), 3)))
    except Exception:
        ch["factor"] = 2.0
    try:
        ch["maxLevel"] = max(0, min(50, int(float(ch.get("maxLevel") or 0))))
    except Exception:
        ch["maxLevel"] = 5
    try:
        ch["maxStake"] = _int_stake(ch.get("maxStake"), min_pos=0)
    except Exception:
        ch["maxStake"] = 0
    ch["enabled"] = bool(ch.get("enabled"))
    ch["resetOnHit"] = bool(ch.get("resetOnHit", True))
    if ch.get("model") not in ("martin", "reverse"):
        ch["model"] = "martin"
    d["chase"] = ch
    st = d.get("state")
    if not isinstance(st, dict):
        st = _blank_state()
    for _k, _dv in (("dragonKey", None), ("dragonDim", None),
                    ("dragonShape", None), ("waitingNew", False),
                    ("winStreak", 0), ("pendingSettle", []),
                    ("dragonTrack", {})):
        if _k not in st:
            st[_k] = _dv
    if not isinstance(st.get("dragonTrack"), dict):
        st["dragonTrack"] = {}
    d["state"] = st
    return d


def load(_save_migrated=True):
    """读取配置。首次读取旧配置时会自动迁移到最新版本并写回磁盘。"""
    d = _blank()
    raw = None
    try:
        with open(_store(), encoding="utf-8") as f:
            raw = json.load(f)
    except Exception:
        raw = None
    if isinstance(raw, dict):
        try:
            _disk_ver = int(raw.get("cfgVersion") or 0)
        except Exception:
            _disk_ver = 0
        for k in d:
            if k in raw:
                d[k] = raw[k]
    else:
        # 全新用户：直接用 _blank() 的最新版默认值，不走旧版本迁移
        _disk_ver = CFG_VERSION
    d = _clamp(d)
    d["cfgVersion"] = _disk_ver

    _mig = False
    if _disk_ver < CFG_VERSION:
        for fn in (_migrate, _migrate_v3, _migrate_v4):
            try:
                d, _m = fn(d)
                _mig = _mig or _m
            except Exception:
                pass
    if _mig:
        try:
            d = _clamp(d)
        except Exception:
            pass
        if _save_migrated:
            try:
                save(d)
            except Exception:
                pass
    return d


def save(d):
    d = _clamp(d)
    # 【mk431 修复 · 原子写】原因同 report_store.save
    try:
        p = _store()
        tmp = p + ".tmp"
        try:
            _d = os.path.dirname(tmp)
            if _d:
                os.makedirs(_d, exist_ok=True)
        except Exception:
            pass
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(d, f, ensure_ascii=False, indent=2)
            f.flush()
            try:
                os.fsync(f.fileno())
            except Exception:
                pass
        os.replace(tmp, p)
        return True
    except Exception:
        try:
            _t = _store() + ".tmp"
            if os.path.exists(_t):
                os.remove(_t)
        except Exception:
            pass
        return False


# ---------------------------------------------------------------------------
# 金额 / 赔率
# ---------------------------------------------------------------------------
def odds_of(kind, content):
    """赔率查询。kind 用内部单类（shape/combo），映射到 odds_model 的盘口键：
       大小/单双 → base    组合 → combo    龙虎 → lh    边中 → edge
    """
    om_key = ODDS_KEY.get(str(kind))
    if not om_key:
        c = str(content or "")
        if c in ("大单", "大双", "小单", "小双"):
            om_key = "combo"
        elif c in ("龙", "虎", "合"):
            om_key = "lh"
        elif c in ("边", "中"):
            om_key = "edge"
        else:
            om_key = "base"
    try:
        import odds_model
        return float(odds_model.get(om_key, content) or 0)
    except Exception:
        return 0.0


def _int_stake(v, max_stake=0, min_pos=1):
    if betfmt is not None and hasattr(betfmt, "int_stake"):
        return betfmt.int_stake(v, max_stake=max_stake, min_pos=min_pos)
    import math as _m
    try:
        fv = float(v)
    except Exception:
        return 0
    if not _m.isfinite(fv) or fv <= 0:
        return 0
    n = max(int(min_pos), int(_m.floor(fv + 0.5 + 1e-9)))
    if max_stake and float(max_stake) > 0:
        cap = int(_m.floor(float(max_stake) + 1e-9))
        if cap > 0 and n > cap:
            n = cap
    return n


def _fmt_amt(v):
    return str(_int_stake(v, min_pos=0))


def _chase_mul(d, level):
    """倍投倍率。

    【mk148】level 的语义按 model 区分：
      · martin（马丁）：level = 连挂数 → 输了加倍，factor ** level
      · reverse（反倍投）：level = 连胜数 → 赢了加倍，factor ** level
    """
    ch = d.get("chase") or {}
    if not ch.get("enabled"):
        return 1.0
    try:
        f = float(ch.get("factor") or 2.0)
    except Exception:
        f = 2.0
    lv = max(0, int(level or 0))
    return f ** lv


def _base_amount(d, kind):
    if kind == KIND_COMBO:
        return float(d.get("betCombo") or 0)
    return float(d.get("betAmount") or 0)


def _amount_for(d, kind, level=None):
    """计算注额（严格取整，不允许小数点）。

    martin（马丁）：level = 连挂数，输了加倍；
    reverse（反倍投）：level = 连胜数，赢了加倍。
    """
    st = d.get("state") or {}
    ch = d.get("chase") or {}
    if level is None:
        if (ch.get("model") or "martin") == "reverse":
            level = int(st.get("winStreak") or 0)
        else:
            level = int(st.get("level") or 0)
    base = _base_amount(d, kind)
    if base <= 0:
        return 0
    amt = base * _chase_mul(d, level)
    ms = float(ch.get("maxStake") or 0)
    return _int_stake(amt, max_stake=ms, min_pos=1)


# ---------------------------------------------------------------------------
# 本期判定
# ---------------------------------------------------------------------------
def _active_dims(d):
    """返回本次要扫的维度。

    - 明确列了 dims → 只扫这些
    - dims 为空      → 不扫任何维度（本期不出手）
    - 缺省无 dims 键 → 全维度兜底
    """
    ds = [x for x in (d.get("dims") or []) if x in DIM_KEYS]
    if ds:
        return ds
    if "dims" not in d:
        return [x for x in DIM_KEYS if x in DIM_CANDS] or [d.get("dim") or "bs"]
    return []


def decide(d=None, rows=None):
    """本期判定：按四种形态扫描已勾选维度，根据 playMode 决定砍龙或追龙。

    playMode == 'cut'（砍龙 · 默认）：
      识别到某维度形态延续项 target（如 组合小单×5 → target='小单'；
      或 ABAB 大单/小双/大单/小双/大单 → 延续项 target='小双'），
      则下注该维度**除 target 以外的全部候选项**（如 大单、大双、小双）。
      大小/单双/龙虎/边中/组合、以及连出/ABAB/ABB/多形态循环全部同理。

    playMode == 'follow'（追龙）：
      顺势押延续项 target。

    同一维度若同时命中多种形态，仅取期数最长的一条，避免重复出注。
    返回 (items, notes)
    """
    d = d or load()
    notes = []
    rows = rows if rows is not None else _hist_rows()
    if not rows:
        return [], ["无开奖数据，无法判定龙势"]

    play_mode = d.get("playMode") or "cut"
    if play_mode not in PLAY_MODE_KEYS:
        play_mode = "cut"
    shape_bet_mode = d.get("shapeBetMode") or "single"
    if shape_bet_mode not in SHAPE_BET_MODE_KEYS:
        shape_bet_mode = "single"
    cut_lim = _cut_limit(d)

    pats = _norm_patterns(d.get("patterns"))
    enabled = {k: bool(v.get("on")) for k, v in pats.items()}
    needs = {k: v.get("need") for k, v in pats.items()}
    if not any(enabled.values()):
        notes.append("四种形态都关着，本期不出手")
        return [], notes

    dims = _active_dims(d)
    if not dims:
        notes.append("未勾选监控维度，本期不出手")
        return [], notes

    raw_items = []
    pat_order = _dp.PATTERN_KEYS if _dp is not None else ["loop", "alt", "abb", "odds"]
    for dim in dims:
        cands = DIM_CANDS.get(dim) or []
        if not cands:
            continue
        seq, issues = _seq_with_issues(rows, dim)
        if not seq:
            continue

        if _dp is not None:
            raw_hits = _dp.scan_all(seq, enabled=enabled, needs=needs)
        else:
            run, cur = _cur_run(seq, "any")
            ml = int(d.get("minLen") or ANY_MIN_LEN)
            raw_hits = [("loop", run, ml, cur)] if cur and run >= ml else []

        # 只接受属于该维度有效盘口候选的 target（过滤龙虎的「合」等非盘口项）
        hits = [h for h in raw_hits if h[3] in cands]
        if not hits:
            continue
        # 同一维度只取期数最长的一条（平手按形态优先级）
        pat, got, need, target = max(
            hits,
            key=lambda x: (x[1], -(pat_order.index(x[0]) if x[0] in pat_order else 99)))
        pname = _dp.PATTERN_NAME.get(pat, pat) if _dp is not None else pat
        sig = _dragon_sig(dim, pat, got, issues)
        act_word = "砍" if play_mode == "cut" else "追"
        attempts = _dragon_attempts(d, dim, sig)
        if cut_lim > 0 and attempts >= cut_lim:
            if cut_lim == 1:
                notes.append("%s：%s %d 期（本龙已%s 1 期，按「打 1 期就停」停手等新龙）" % (
                    DIM_NAME.get(dim, dim), pname, got, act_word))
            else:
                notes.append("%s：%s %d 期（本龙已连%s %d/%d 期达上限，停手等新龙）" % (
                    DIM_NAME.get(dim, dim), pname, got, act_word, attempts, cut_lim))
            continue

        raw_targets = ([c for c in cands if c != target]
                       if play_mode == "cut" else [target])
        bet_targets, is_split = _expand_bet_targets(dim, raw_targets, shape_bet_mode)
        if not bet_targets:
            continue

        eff_kind = KIND_COMBO if is_split else DIM_KIND.get(dim, KIND_SHAPE)
        amt = _amount_for(d, eff_kind)
        if amt <= 0:
            amt_lbl = "组合每注" if eff_kind == KIND_COMBO else "形态单注"
            notes.append("%s：%s为 0，跳过" % (DIM_NAME.get(dim, dim), amt_lbl))
            continue

        odds_domain = KIND_COMBO if is_split else (dim if dim in ODDS_KEY else eff_kind)
        for bt in bet_targets:
            raw_items.append({
                "content": bt, "kind": eff_kind,
                "odds": round(odds_of(odds_domain, bt), 2),
                "amount": int(amt), "dim": dim, "len": got,
                "pattern": pat, "patternName": pname, "need": need,
                "playMode": play_mode, "avoid": target if play_mode == "cut" else None,
                "target": target, "splitCombo": is_split,
                "dragonSig": sig, "dimSigs": {dim: sig},
            })
        split_tag = "拆组合" if is_split else ""
        try_tag = ""
        if attempts > 0:
            try_tag = "，第 %d/%s 期续%s" % (attempts + 1, str(cut_lim) if cut_lim > 0 else "∞", act_word)
        if play_mode == "cut":
            notes.append("%s：%s %d 期（防续「%s」%s）→ 砍龙%s下 %s" % (
                DIM_NAME.get(dim, dim), pname, got, target, try_tag, split_tag, "/".join(bet_targets)))
        else:
            notes.append("%s：%s %d 期%s → 追龙%s下 %s" % (
                DIM_NAME.get(dim, dim), pname, got, ("（" + try_tag[1:] + "）") if try_tag else "",
                split_tag, "/".join(bet_targets)))

    # 期数降序，同维度保持候选顺序；并合并多维度重合的同内容注项（防重复发单）
    dim_rank = {k: i for i, k in enumerate(DIM_KEYS)}
    raw_items.sort(key=lambda x: (
        -int(x.get("len") or 0),
        dim_rank.get(x.get("dim") or "", 99),
    ))
    items = []
    by_content = {}
    for it in raw_items:
        c = it["content"]
        if c in by_content:
            prev = by_content[c]
            prev["amount"] = int(prev["amount"]) + int(it["amount"])
            if int(it.get("len") or 0) > int(prev.get("len") or 0):
                prev["len"] = it["len"]
            if isinstance(it.get("dimSigs"), dict):
                prev.setdefault("dimSigs", {}).update(it["dimSigs"])
        else:
            by_content[c] = it
            items.append(it)

    if not items and not notes:
        on = [(_dp.PATTERN_NAME.get(k, k) if _dp else k) for k, v in enabled.items() if v]
        mode_txt = "砍龙" if play_mode == "cut" else "追龙"
        notes.append("当前没有达到阈值的%s，%s等待出手机会" % ("／".join(on or ["形态"]), mode_txt))
    return items, notes


def build(d=None):
    """引擎出单：返回 (text, amount, meta) 或 None。"""
    d = d or load()
    if not d.get("enabled"):
        return None
    items, notes = decide(d)
    if not items:
        return None
    amt = int(sum(_int_stake(it["amount"], min_pos=0) for it in items))
    if amt <= 0:
        return None
    pairs = [{"content": it["content"], "amount": it["amount"]} for it in items]
    if betfmt is not None:
        text = betfmt.join_pairs(pairs, fmt_amt=_fmt_amt)
    else:
        text = " ".join("%s/%s" % (p["content"], _fmt_amt(p["amount"])) for p in pairs)
    st = d.get("state") or {}
    ch = d.get("chase") or {}
    eff_lv = (int(st.get("winStreak") or 0)
              if (ch.get("model") or "martin") == "reverse"
              else int(st.get("level") or 0))
    meta = {
        "items": items,
        "amount": amt,
        "level": eff_lv,
        "playMode": d.get("playMode") or "cut",
        "round": int(st.get("bets") or 0) + 1,
        "dims": [it["dim"] for it in items],
        "contents": [it["content"] for it in items],
        "notes": notes,
    }
    return text, amt, meta


def mark_sent(issue, meta, d=None):
    """记录已发注单，并更新各维度当前龙的已砍期数。"""
    own = d is None
    d = d or load()
    st = d["state"]
    # mk261 防丢单：上一注还没结算就挂起，不能直接被覆盖
    _lb0 = st.get("lastBet")
    if isinstance(_lb0, dict) and _lb0.get("issue"):
        _li0 = str(_lb0.get("issue") or "")
        _lr0 = st.get("lastResult") or {}
        if _li0 and str(_lr0.get("issue") or "") != _li0:
            _q = st.get("pendingSettle")
            if not isinstance(_q, list):
                _q = []
            if not any(str(x.get("issue") or "") == _li0
                       for x in _q if isinstance(x, dict)):
                _q.append(_lb0)
            st["pendingSettle"] = _q[-20:]
    st["lastBet"] = {
        "issue": str(issue),
        "items": meta.get("items") or [],
        "amount": int(_int_stake(meta.get("amount"), min_pos=0)),
        "level": int(meta.get("level") or 0),
        "playMode": meta.get("playMode") or d.get("playMode") or "cut",
        "ts": time.time(),
    }
    st["bets"] = int(st.get("bets") or 0) + 1
    st["status"] = "running"
    st["followPeriods"] = int(st.get("followPeriods") or 0) + 1
    st["lastDragon"] = (meta.get("contents") or [None])[0]
    _mdims = meta.get("dims") or []
    _mcont = meta.get("contents") or []
    if _mdims and _mcont:
        st["dragonDim"] = _mdims[0]
        st["dragonShape"] = _mcont[0]
        st["dragonKey"] = "%s:%s" % (_mdims[0], _mcont[0])
        st["waitingNew"] = False
    # 记录本次每个维度砍的龙签名与已砍期数（防同龙超期继续砍）
    dim_sigs = {}
    for it in (meta.get("items") or []):
        if not isinstance(it, dict):
            continue
        if isinstance(it.get("dimSigs"), dict):
            for dm, sg in it["dimSigs"].items():
                if dm and sg:
                    dim_sigs[dm] = sg
        elif it.get("dim") and it.get("dragonSig"):
            dim_sigs[it["dim"]] = it["dragonSig"]
    if dim_sigs:
        trk = st.get("dragonTrack")
        if not isinstance(trk, dict):
            trk = {}
        iss_s = str(issue)
        for dm, sg in dim_sigs.items():
            prev = trk.get(dm)
            if isinstance(prev, dict) and prev.get("sig") == sg:
                if str(prev.get("lastBetIssue") or "") != iss_s:
                    prev["attempts"] = int(prev.get("attempts") or 0) + 1
                    prev["lastBetIssue"] = iss_s
            else:
                trk[dm] = {"sig": sg, "attempts": 1, "lastBetIssue": iss_s}
        st["dragonTrack"] = trk
    if st.get("startedAt") is None:
        st["startedAt"] = time.time()
    if own:
        save(d)
    return st["lastBet"]


def _draw_valid(draw):
    """开奖是否有效（防占位数据）。和值域 0~27，且三数齐全时须与 sum 自洽。"""
    if not isinstance(draw, dict):
        return False
    try:
        s = _sum_of(draw)
        if s is None or s < 0 or s > 27:
            return False
    except Exception:
        return False
    for k in ("a", "b", "c", "num1", "num2", "num3"):
        if k in draw and draw.get(k) in (None, "", "-"):
            return False
    try:
        _d = []
        for k in ("num1", "num2", "num3"):
            v = draw.get(k)
            if v is None or str(v) == "":
                v = draw.get({"num1": "a", "num2": "b", "num3": "c"}[k])
            if v is not None and str(v) != "":
                _d.append(int(v))
        if len(_d) == 3 and sum(_d) != s:
            return False
    except Exception:
        pass
    return True


def groups_of_sum(s):
    s = int(s)
    big = "大" if s >= BIG_AT else "小"
    odd = "单" if (s % 2) else "双"
    return big, odd, big + odd


def _norm_draw_for_rr(draw):
    """补齐 num1/num2/num3（兼容 a/b/c 字段），以便 refund_rules 准确判定返本。"""
    if not isinstance(draw, dict):
        return None
    out = dict(draw)
    for dst, src in (("num1", "a"), ("num2", "b"), ("num3", "c")):
        if out.get(dst) is None and out.get(src) is not None:
            out[dst] = out[src]
    if all(out.get(k) is not None for k in ("num1", "num2", "num3")):
        return out
    return None


def _settle_core(hist_map, log=None, _d=None):
    """mk261: 结算核心（支持返本规则、砍龙/追龙多注合并盈亏与马丁/反倍投档位）。"""
    d = _d or load()
    lb = d["state"].get("lastBet")
    if not isinstance(lb, dict):
        return None
    issue = str(lb.get("issue") or "")
    draw = (hist_map or {}).get(issue)
    if not draw or not _draw_valid(draw):
        return None
    s = _sum_of(draw)
    if s is None:
        return None
    big, odd, combo = groups_of_sum(s)
    items0 = list(lb.get("items") or [])
    if betfmt is not None:
        bet_text = betfmt.join_pairs(
            [{"content": x.get("content"), "amount": x.get("amount")} for x in items0
             if x.get("content")], fmt_amt=_fmt_amt)
    else:
        bet_text = " ".join("%s/%s" % (x.get("content"), _fmt_amt(x.get("amount")))
                            for x in items0 if x.get("content"))
    d["state"]["lastBet"] = None
    st = d["state"]
    draw_rr = _norm_draw_for_rr(draw)

    def _is_hit(content, kind):
        c = str(content or "")
        if kind == KIND_COMBO or c in ("大单", "大双", "小单", "小双"):
            return combo == c
        if c in ("单", "双"):
            return odd == c
        if c in ("大", "小"):
            return big == c
        if c in ("龙", "虎"):
            try:
                a = int(draw.get("a") if draw.get("a") is not None else draw.get("num1"))
                c3 = int(draw.get("c") if draw.get("c") is not None else draw.get("num3"))
            except Exception:
                return False
            if a == c3:
                return False
            return ("龙" if a > c3 else "虎") == c
        if c in ("边", "中"):
            return ("中" if 10 <= s <= 17 else "边") == c
        return False

    profit = 0.0
    hits = []
    refund_hits = []
    stake = 0.0
    payout = 0.0
    for it in items0:
        c = str(it.get("content") or "")
        kind = str(it.get("kind") or "")
        amt = float(it.get("amount") or 0)
        od = float(it.get("odds") or 0)
        stake += amt
        if draw_rr is not None and _rr is not None:
            item_p, state_i, _why = _rr_net(draw_rr, c, amt, od)
            profit += item_p
            if state_i == "win":
                hits.append(c)
                payout += amt + item_p
            elif state_i == "refund":
                refund_hits.append(c)
                payout += amt
        else:
            if _is_hit(c, kind):
                hits.append(c)
                if od > 0:
                    payout += amt * od
                    profit += amt * (od - 1.0)
                else:
                    profit += -amt
            else:
                profit += -amt
    profit = round(profit, 2)
    all_refund = bool(refund_hits) and (not hits) and abs(profit) < 1e-6
    win = (profit > 0) or (bool(hits) and profit >= -1e-6)
    st["profit"] = round(float(st.get("profit") or 0) + profit, 2)
    st["histProfit"] = round(float(st.get("histProfit") or 0) + profit, 2)
    st["totalBet"] = round(float(st.get("totalBet") or 0) + stake, 2)

    ch = d.get("chase") or {}
    model = (ch.get("model") or "martin")
    maxlv = int(ch.get("maxLevel") or 0) or 99
    if all_refund:
        # 全部返本：不升档、不归零，保留当前倍投状态
        pass
    elif win:
        st["hits"] = int(st.get("hits") or 0) + 1
        if model == "reverse":
            st["winStreak"] = min(int(st.get("winStreak") or 0) + 1, maxlv)
            st["level"] = 0
        else:
            if ch.get("resetOnHit", True):
                st["level"] = 0
            st["winStreak"] = 0
        st["waitingNew"] = False
    else:
        st["lose"] = int(st.get("lose") or 0) + 1
        if model == "reverse":
            st["winStreak"] = 0
        else:
            if ch.get("enabled"):
                st["level"] = min(int(st.get("level") or 0) + 1, maxlv)
            st["winStreak"] = 0
        st["dragonKey"] = None
        st["dragonDim"] = None
        st["dragonShape"] = None
        st["followPeriods"] = 0
    if not ch.get("enabled"):
        st["level"] = 0
        st["winStreak"] = 0
    st["lastResult"] = {
        "issue": issue, "sum": s, "combo": combo,
        "hit": hits, "refund": refund_hits,
        "win": win, "allRefund": all_refund, "profit": profit,
        "stake": round(stake, 2), "payout": round(payout, 2),
        "betText": bet_text, "level": int(lb.get("level") or 0),
    }
    st["status"] = "running" if d.get("enabled") else "idle"
    save(d)
    if log:
        try:
            tag = ("返本 " + "/".join(refund_hits)) if all_refund else (
                "命中 " + "/".join(hits) if hits else "未中")
            log("[长龙] 第%s期 和值%s → %s｜下注：%s｜盈亏 %s（档位%s）" % (
                issue, s, tag, bet_text, profit, lb.get("level")),
                "info" if (win or all_refund) else "warn")
        except Exception:
            pass
    return {
        "issue": issue, "number": s, "combo": combo,
        "hit": hits, "refund": refund_hits,
        "win": win, "allRefund": all_refund, "profit": profit,
        "stake": round(stake, 2), "payout": round(payout, 2),
        "betText": bet_text, "level": int(lb.get("level") or 0),
    }


def settle(hist_map, log=None):
    """mk261: 先补结算 pendingSettle 挂起队列，再结算 lastBet。"""
    d = load()
    st = d["state"]
    _q = st.get("pendingSettle")
    _ret = None
    if isinstance(_q, list) and _q:
        _rest = []
        for _it in _q:
            if not isinstance(_it, dict) or not _it.get("issue"):
                continue
            _ii = str(_it.get("issue") or "")
            _dr = hist_map.get(_ii)
            if not _dr or not _draw_valid(_dr):
                _rest.append(_it)
                continue
            _d2 = load()
            _lr2 = _d2["state"].get("lastResult") or {}
            if str(_lr2.get("issue") or "") == _ii:
                continue
            _keep_lb = _d2["state"].get("lastBet")
            _d2["state"]["lastBet"] = _it
            _r = _settle_core(hist_map, log, _d2)
            try:
                _d3 = load()
                if _keep_lb and str((_keep_lb or {}).get("issue") or "") != _ii:
                    _d3["state"]["lastBet"] = _keep_lb
                    save(_d3)
            except Exception:
                pass
            if _r:
                _ret = _r
                if log:
                    try:
                        log("%s 补结算挂起单 第%s期 → %s，盈亏 %+.2f（档位%d）" % (
                            LABEL, _ii, "中" if _r.get("win") else "输",
                            float(_r.get("profit") or 0),
                            int(_r.get("level") or 0)),
                            "success" if _r.get("win") else "warn")
                    except Exception:
                        pass
        d = load()
        d["state"]["pendingSettle"] = _rest[-20:]
        save(d)
    _r2 = _settle_core(hist_map, log)
    return _r2 or _ret


def reset_round(d=None):
    """清空倍投档位、连挂/连胜计数与已砍龙跟踪（不动累计盈亏）。"""
    own = d is None
    d = d or load()
    st = d["state"]
    st["level"] = 0
    st["winStreak"] = 0
    st["lose"] = 0
    st["followPeriods"] = 0
    st["lastBet"] = None
    st["pendingSettle"] = []
    st["dragonTrack"] = {}
    st["status"] = "running" if d.get("enabled") else "idle"
    if own:
        save(d)
    return st


# ---------------------------------------------------------------------------
# 视图
# ---------------------------------------------------------------------------
def view(d=None, with_preview=True):
    d = _clamp(d or load())
    st = d.get("state") or {}
    dim = d.get("dim") or "bs"
    shape = d.get("shape") or "any"
    play_mode = d.get("playMode") or "cut"
    shape_bet_mode = d.get("shapeBetMode") or "single"
    cut_mode = d.get("cutMode") or "once"
    cut_max_tries = int(d.get("cutMaxTries") if d.get("cutMaxTries") is not None else 3)
    items = []
    notes = []
    scan_out = []
    if with_preview:
        try:
            scan_out = scan(min_len=int(d.get("minLen") or ANY_MIN_LEN), d=d)
        except Exception:
            scan_out = []
        if d.get("enabled"):
            try:
                items, notes = decide(d)
            except Exception as e:
                notes = ["判定异常: %r" % (e,)]
        else:
            try:
                _tmp = dict(d)
                _tmp["enabled"] = True
                items, notes = decide(_tmp)
            except Exception as e:
                notes = ["预览异常: %r" % (e,)]
    amt_total = int(sum(_int_stake(it["amount"], min_pos=0) for it in items)) if items else 0
    pairs = [{"content": it["content"], "amount": it["amount"]} for it in items]
    if betfmt is not None and pairs:
        bet_text = betfmt.join_pairs(pairs, fmt_amt=_fmt_amt)
    else:
        bet_text = " ".join("%s/%s" % (p["content"], _fmt_amt(p["amount"])) for p in pairs)
    lvl = int(st.get("level") or 0)
    ws = int(st.get("winStreak") or 0)
    return {
        "enabled": bool(d.get("enabled")),
        "playMode": play_mode,
        "playModeName": dict(PLAY_MODES).get(play_mode, play_mode),
        "playModeOptions": [{"v": k, "label": lb} for k, lb in PLAY_MODES],
        "shapeBetMode": shape_bet_mode,
        "shapeBetModeName": dict(SHAPE_BET_MODES).get(shape_bet_mode, shape_bet_mode),
        "shapeBetModeOptions": [{"v": k, "label": lb} for k, lb in SHAPE_BET_MODES],
        "cutMode": cut_mode,
        "cutModeName": dict(CUT_MODES).get(cut_mode, cut_mode),
        "cutModeOptions": [{"v": k, "label": lb} for k, lb in CUT_MODES],
        "cutMaxTries": cut_max_tries,
        "dim": dim, "dimName": DIM_NAME.get(dim, dim),
        "dims": _active_dims(d), "multiDims": bool(d.get("multiDims")),
        "shape": shape,
        "shapeName": dict(SHAPES).get(shape, shape),
        "minLen": int(d.get("minLen") or ANY_MIN_LEN),
        "patterns": _norm_patterns(d.get("patterns")),
        "patternList": ([{"key": k, "name": n, "desc": ds} for k, n, ds in _dp.PATTERNS]
                        if _dp is not None else []),
        "betAmount": _int_stake(d.get("betAmount"), min_pos=0),
        "betCombo": _int_stake(d.get("betCombo"), min_pos=0),
        "amountNow": _amount_for(d, KIND_SHAPE),
        "amountComboNow": _amount_for(d, KIND_COMBO),
        "stopMode": d.get("stopMode") or "onbreak",
        "maxPeriods": int(d.get("maxPeriods") or 5),
        "chase": dict(d.get("chase") or {}),
        "willBet": [it["content"] for it in items],
        "items": items,
        "betText": bet_text,
        "amountTotal": amt_total,
        "betCount": len(items),
        "notes": notes,
        "dragons": scan_out,
        "dimsAll": DIM_CANDS,
        "shapeOptions": [{"v": k, "label": lb} for k, lb in SHAPES],
        "dimOptions": [{"v": k, "label": DIM_NAME[k]} for k in DIM_KEYS],
        "stopOptions": [{"v": k, "label": lb} for k, lb in STOP_MODES],
        "state": {
            "status": st.get("status") or "idle",
            "level": lvl,
            "winStreak": ws,
            "bets": int(st.get("bets") or 0),
            "lose": int(st.get("lose") or 0),
            "hits": int(st.get("hits") or 0),
            "totalBet": round(float(st.get("totalBet") or 0), 2),
            "profit": round(float(st.get("profit") or 0), 2),
            "histProfit": round(float(st.get("histProfit") or 0), 2),
            "followPeriods": int(st.get("followPeriods") or 0),
            "lastDragon": st.get("lastDragon"),
            "lastResult": st.get("lastResult"),
            "startedAt": st.get("startedAt"),
        },
        "hints": [
            "砍龙模式：检测到某形态成龙（如小单连开 5 期，或 ABAB/ABB/多形态循环），下注该维度除预测延续项外的全部（如 大单/大双/小双）",
            "大小/单双注法可选：支持直接下（如小龙→下大）或拆组合下（如小龙→下大单+大双；单双同理）",
            "未砍中策略：默认「只砍 1 期」（同条龙没中就停手等新龙），也可切「没中继续砍」并设最多连砍期数",
            "倍投可选：砍龙推荐「马丁（输了加倍，赢了归零）」；追龙可选「反倍投（赢了加倍，输了归零）」",
        ],
    }


# ---------------------------------------------------------------------------
# POST 处理
# ---------------------------------------------------------------------------
def apply_body(body, log=None):
    """POST /api/dragon 的处理。返回 (ok, msg, data)。"""
    body = body or {}
    d = load()
    changed = []

    for k in ("enabled", "multiDims"):
        if k in body:
            d[k] = bool(body.get(k))
            if k == "enabled":
                changed.append("开关→%s" % ("开" if d[k] else "关"))
                if d[k]:
                    d["state"]["startedAt"] = time.time()
                    d["state"]["status"] = "running"
                else:
                    d["state"]["status"] = "idle"

    if "playMode" in body:
        v = str(body.get("playMode") or "").strip()
        if v not in PLAY_MODE_KEYS:
            return False, "未知出击方向 %s" % v, None
        d["playMode"] = v
        changed.append("方向→%s" % dict(PLAY_MODES)[v])

    if "shapeBetMode" in body:
        v = str(body.get("shapeBetMode") or "").strip()
        if v not in SHAPE_BET_MODE_KEYS:
            return False, "未知大小/单双打法 %s" % v, None
        d["shapeBetMode"] = v
        changed.append("大小单双打法→%s" % dict(SHAPE_BET_MODES)[v])

    if "cutMode" in body:
        v = str(body.get("cutMode") or "").strip()
        if v not in CUT_MODE_KEYS:
            return False, "未知未砍中策略 %s" % v, None
        d["cutMode"] = v
        changed.append("未砍中策略→%s" % dict(CUT_MODES)[v])

    if "cutMaxTries" in body:
        try:
            v = int(float(body.get("cutMaxTries")))
        except Exception:
            return False, "最多连砍期数无效", None
        v = max(0, min(20, v))
        d["cutMaxTries"] = v
        changed.append("最多连砍→%s" % ("不限" if v == 0 else ("%d期" % v)))

    if "dim" in body:
        v = str(body.get("dim") or "")
        if v not in DIM_KEYS:
            return False, "未知维度 %s" % v, None
        d["dim"] = v
        changed.append("维度→%s" % DIM_NAME[v])

    if "dims" in body:
        raw = body.get("dims")
        if isinstance(raw, str):
            raw = [x.strip() for x in raw.replace("，", ",").split(",") if x.strip()]
        if not isinstance(raw, (list, tuple)):
            return False, "dims 需要是数组", None
        bad = [x for x in raw if x not in DIM_KEYS]
        if bad:
            return False, "未知维度 %s" % "/".join(map(str, bad)), None
        d["dims"] = list(raw)
        changed.append("启用维度→%s" % ("/".join(DIM_NAME[x] for x in raw) or "空"))

    if "shape" in body:
        v = str(body.get("shape") or "")
        if v not in SHAPE_KEYS:
            return False, "未知龙形 %s" % v, None
        d["shape"] = v
        changed.append("龙形→%s" % dict(SHAPES)[v])

    num_fields = (("minLen", 2, 30, "最低连开期数", int),
                  ("maxPeriods", 1, 99, "追满期数", int))
    for fn, lo, hi, label, cast in num_fields:
        if fn in body:
            try:
                v = cast(float(body.get(fn)))
            except Exception:
                return False, "%s无效" % label, None
            v = max(lo, min(hi, v))
            d[fn] = v
            changed.append("%s→%s" % (label, v))

    for fn, label in (("betAmount", "形态单注"), ("betCombo", "组合每注")):
        if fn in body:
            try:
                fv = float(body.get(fn))
            except Exception:
                return False, "%s无效" % label, None
            if fv < 0:
                return False, "%s不能为负" % label, None
            v = _int_stake(fv, min_pos=0)
            d[fn] = v
            changed.append("%s→%s" % (label, v))

    if "applySuggest" in body and body.get("applySuggest"):
        d["betCombo"] = _int_stake(float(d.get("betAmount") or 0) * 0.5, min_pos=0)
        changed.append("组合每注按建议→%s（形态单注 50%%）" % d["betCombo"])

    if isinstance(body.get("patterns"), dict):
        d["patterns"] = _norm_patterns(body["patterns"])
        ons = [(_dp.PATTERN_NAME.get(k, k) if _dp else k)
               for k, v in d["patterns"].items() if v.get("on")]
        changed.append("启用形态→%s" % ("／".join(ons) or "全关"))
    elif isinstance(body.get("pattern"), dict):
        pk = str(body["pattern"].get("key") or "")
        if pk and pk in d.get("patterns", {}):
            item = d["patterns"][pk]
            if "on" in body["pattern"]:
                item["on"] = bool(body["pattern"]["on"])
            if "need" in body["pattern"]:
                item["need"] = (_dp.clamp_need(body["pattern"]["need"], pk)
                                if _dp else item["need"])
            d["patterns"] = _norm_patterns(d["patterns"])
            changed.append("形态 %s→%s/%s期" % (
                (_dp.PATTERN_NAME.get(pk, pk) if _dp else pk),
                "开" if item["on"] else "关", item["need"]))

    if "stopMode" in body:
        v = str(body.get("stopMode") or "")
        if v not in [s[0] for s in STOP_MODES]:
            return False, "未知停龙策略 %s" % v, None
        d["stopMode"] = v
        changed.append("停龙→%s" % dict(STOP_MODES)[v])

    chp = body.get("chase")
    if isinstance(chp, dict):
        ch = d["chase"]
        if "enabled" in chp:
            ch["enabled"] = bool(chp["enabled"])
            changed.append("倍投→%s" % ("开" if ch["enabled"] else "关"))
            d["state"]["level"] = 0
            d["state"]["winStreak"] = 0
            d["state"]["lose"] = 0
        if "model" in chp:
            mv = str(chp["model"] or "").strip()
            if mv not in ("martin", "reverse"):
                return False, "未知倍投方式 %s" % mv, None
            ch["model"] = mv
            d["state"]["level"] = 0
            d["state"]["winStreak"] = 0
            changed.append("倍投方式→%s" % ("马丁(输了加倍)" if mv == "martin" else "反倍投(赢了加倍)"))
        if "factor" in chp:
            try:
                f = float(chp["factor"])
            except Exception:
                return False, "倍数无效", None
            if f < 1:
                return False, "倍数不能小于 1", None
            ch["factor"] = round(min(f, 100.0), 3)
            changed.append("倍数→%s" % ch["factor"])
        if "maxLevel" in chp:
            try:
                v = int(float(chp["maxLevel"] or 0))
            except Exception:
                return False, "最大档位无效", None
            ch["maxLevel"] = max(0, min(50, v))
            changed.append("最大档位→%s" % ch["maxLevel"])
        if "maxStake" in chp:
            try:
                fv = float(chp["maxStake"] or 0)
            except Exception:
                return False, "单注上限无效", None
            ch["maxStake"] = _int_stake(max(0.0, fv), min_pos=0)
            changed.append("单注上限→%s" % ch["maxStake"])
        if "resetOnHit" in chp:
            ch["resetOnHit"] = bool(chp["resetOnHit"])
            changed.append("命中归零→%s" % ("开" if ch["resetOnHit"] else "关"))

    if body.get("reset") or body.get("resetLevel"):
        reset_round(d)
        changed.append("已重置档位")

    save(d)
    if log and changed:
        try:
            log("[长龙] 配置更新：%s" % "；".join(changed), "info")
        except Exception:
            pass
    return True, ("已保存：" + "；".join(changed)) if changed else "无变更", view(d)


# ---------------------------------------------------------------------------
# 引擎调度接口（被 engine_dispatch 调用）
# ---------------------------------------------------------------------------
def settle_and_save(hist_map, log=None):
    return settle(hist_map, log) if hist_map else None