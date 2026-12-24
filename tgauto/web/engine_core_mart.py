# -*- coding: utf-8 -*-
"""engine_core_mart.py —— 马丁策略执行器（策略大厅 → 引擎执行层）

作用：把「策略大厅」里选中的马丁策略真正变成下注文案，并跑状态机。

赔率口径（与 PC28 分析文档完全一致）：
  单位置命中：净赚  perBet × (9.98 − cover)
  单位置打偏：净亏  perBet × cover
  故「回本所需每注」= 累计亏损 ÷ (9.98 − cover)，与 strategy_catalog 的 diff 同源。

状态机：
  A / B / C 三个位置各跑一套（连挂升档、命中回基础档、超档停投）。
  每个位置独立，互不影响（对应 sullmu 实单「三位置注额经常不同」）。

安全边界：
  某位置档位跑满（下一档 c<=1，回不了本）即标记 exhausted 并停止该位下注；
  三位置全部 exhausted 时返回 allExhausted=True，由调度层停引擎。
"""
import json
import os
import sys
import time

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

_HERE = os.path.dirname(os.path.abspath(__file__))

try:
    import user_ctx as _uc
except Exception:
    _uc = None


def _state_file():
    """当前用户的引擎状态文件路径（多用户隔离）。"""
    if _uc is not None:
        try:
            return _uc.path_of("engine_state.json")
        except Exception:
            pass
    return os.path.join(_HERE, "engine_state.json")

ODDS = 9.98          # 定位数字赔率兜底值（1 赔 9.98）


def digit_odds():
    """单球数字赔率：优先取引擎页「赔率」设置的盘口表，取不到用 9.98。"""
    try:
        import odds_model
        v = odds_model.get("ballnum", "A0")
        if v > 0:
            return float(v)
    except Exception:
        pass
    return ODDS


# 每位覆盖顺序：前 cover 个即该位覆盖码（cover=7 时与 sullmu 实测排除集一致）
PRIORITY = {
    "A": [2, 3, 4, 5, 6, 7, 8, 1, 0, 9],   # 排除 0/1/9
    "B": [1, 2, 3, 4, 5, 6, 7, 0, 8, 9],   # 排除 0/8/9
    "C": [1, 2, 3, 4, 5, 7, 8, 0, 6, 9],   # 排除 0/6/9
}
POS_FIELD = {"A": "num1", "B": "num2", "C": "num3"}
POS_LABEL = {"A": "A 位", "B": "B 位", "C": "C 位"}

_LEGACY_5_LEVELS = [2000, 7000, 25800, 95000, 360000]
_LEGACY_7_BAD = [2000, 7000, 25800, 95000, 360000, 1000000, 1200000]
DEFAULT_7_LEVELS = [2000, 7000, 25800, 95000, 360000, 1350000, 5000000]

DEFAULTS = {
    "id": "martingale_7code",
    "enabled": False,
    "cover": 7,
    "baseBet": 2000,
    "levels": list(DEFAULT_7_LEVELS),
    "positions": ["A", "B", "C"],
    "tokenStyle": "raw",      # raw -> "A2 2000"（对齐真实注单）；ball -> 球A2/2000
    "state": {},              # pos -> {"level":int,"cum":float,"exhausted":bool}
    "lastBet": None,          # {"issue":..,"rows":{pos:{"codes":[..],"perBet":..,"total":..}}}
    "updatedAt": None,
}


# --------------------------------------------------------------------------
# 读写 core_strategy（只动该字段，绝不覆盖 engine_state.json 其它键）
# --------------------------------------------------------------------------
def load():
    d = dict(DEFAULTS)
    try:
        with open(_state_file(), encoding="utf-8") as f:
            raw = json.load(f)
        cs = raw.get("core_strategy")
        if isinstance(cs, dict):
            d.update(cs)
    except Exception:
        pass
    if not isinstance(d.get("state"), dict):
        d["state"] = {}
    if not d.get("levels"):
        d["levels"] = list(DEFAULTS["levels"])
    if not d.get("positions"):
        d["positions"] = list(DEFAULTS["positions"])
    return d


def save(cfg):
    """原子回写：只改 core_strategy 键。"""
    fp = _state_file()
    try:
        with open(fp, encoding="utf-8") as f:
            raw = json.load(f)
    except Exception:
        raw = {}
    cfg = dict(cfg)
    cfg["updatedAt"] = int(time.time())
    # 同步写入主站内存 STATE["core_strategy"]，防止后台线程 _save_state() 用内存旧值覆盖刚写入的 lastBet
    try:
        _m0 = sys.modules.get("__main__")
        _api = _m0 if (_m0 is not None and hasattr(_m0, "STATE")) else sys.modules.get("api")
        if _api is not None and hasattr(_api, "STATE"):
            _api.STATE["core_strategy"] = cfg
    except Exception:
        pass
    raw["core_strategy"] = cfg
    tmp = fp + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(raw, f, ensure_ascii=False, indent=2)
        os.replace(tmp, fp)
    except Exception as e:
        print("[mart] save failed:", repr(e), flush=True)


def reset_state(cfg=None, clear_pending=True):
    """重置各位置倍投档位与停投标记，避免上轮某位 exhausted 残留导致重启后漏投。"""
    c = dict(cfg) if isinstance(cfg, dict) else load()
    ps = c.get("positions") or list(DEFAULTS["positions"])
    c["state"] = {p: {"level": 0, "cum": 0.0, "exhausted": False} for p in ps}
    if clear_pending:
        c["lastBet"] = None
        c["pendingSettle"] = []
    save(c)
    return c


# --------------------------------------------------------------------------
# 覆盖码 / 状态
# --------------------------------------------------------------------------
_KILL3_CACHE = {}  # 按 (mode, pos, n) 隔离缓存


def _kill3_pos(pos):
    if pos == "B":
        return "b_kill_3"
    if pos == "C":
        return "c_kill_3"
    return "a_kill_3"


def algo_kill3_codes(pos, n):
    """A/B/C 覆盖码 = 当期该球「杀3码」位置中胜率最高算法的杀号取补集（按彩种模式隔离）。"""
    n = max(1, min(int(n or 7), 9))
    _mode = "jnd28"
    if _uc is not None:
        try:
            _mode = _uc.get_mode()
        except Exception:
            _mode = "jnd28"
    key = (_mode, str(pos), n)
    hit = _KILL3_CACHE.get(key)
    if hit and time.time() - float(hit.get("ts") or 0) < 60:
        return hit["codes"]
    codes = None
    try:
        import random_kill as rk
        best = None
        pool = rk._active_digit_algos(_mode) if hasattr(rk, "_active_digit_algos") else rk.ALGORITHMS
        for akey, _fn, _name in pool:
            try:
                row = rk.build_one(akey, _kill3_pos(pos))
            except Exception:
                continue
            if row and (best is None or
                        float(row.get("awardRate") or 0) > float(best.get("awardRate") or 0)):
                best = row
        if best:
            killed = str(best.get("prediction") or "")
            codes = sorted(int(d) for d in "0123456789" if d not in killed)
            codes = codes[:n]
    except Exception as _e:
        print("[mart] algo_kill3 fallback:", repr(_e), flush=True)
    if not codes or len(codes) < n:
        order = PRIORITY.get(pos) or PRIORITY["A"]      # 兜底：原优先序列
        codes = sorted(order[:n])
    _KILL3_CACHE[key] = {"codes": codes, "ts": time.time()}
    return codes


def codes_for(cfg, pos):
    """该位置覆盖码 = 当期该球「杀3码 × 最高胜率算法」的杀号补集。"""
    return algo_kill3_codes(pos, int(cfg.get("cover") or 7))


def _slot(cfg, pos):
    st = cfg.setdefault("state", {})
    s = st.get(pos)
    if not isinstance(s, dict):
        s = {"level": 0, "cum": 0.0, "exhausted": False}
        st[pos] = s
    s.setdefault("level", 0)
    s.setdefault("cum", 0.0)
    s.setdefault("exhausted", False)
    return s


def _int_stake(v, min_pos=1):
    try:
        import betfmt as _bf
        return _bf.int_stake(v, min_pos=min_pos)
    except Exception:
        pass
    import math as _m
    try:
        f = float(v)
    except Exception:
        return 0
    if not _m.isfinite(f) or f <= 0:
        return 0
    n = int(_m.floor(f + 0.5 + 1e-9))
    return max(int(min_pos), n)


def _fmt_amt(v):
    return str(_int_stake(v, min_pos=0))


def _levels(cfg):
    """实际每档注额 = 预设阶梯按「基础金额(baseBet)」等比缩放，并统一取整（不允许小数）。
    前 5 档严格保持原比例；若仍为旧版 5 档默认阶梯则自动升级为优化后的 7 档，
    并确保后两档在任意基础金额/盘口下满足回本安全系数 c > 1。"""
    import math as _m
    lv = cfg.get("levels") or DEFAULTS["levels"]
    try:
        lv = [float(x) for x in lv if float(x) > 0]
    except Exception:
        lv = list(DEFAULT_7_LEVELS)
    if not lv:
        lv = list(DEFAULT_7_LEVELS)
    _lv_int = [int(round(x)) for x in lv]
    if _lv_int == _LEGACY_5_LEVELS or _lv_int == _LEGACY_7_BAD:
        lv = [float(x) for x in DEFAULT_7_LEVELS]
    try:
        base = float(cfg.get("baseBet") or 0)
    except Exception:
        base = 0.0
    if base > 0 and lv[0] > 0 and abs(base - lv[0]) > 1e-9:
        factor = base / lv[0]
        lv = [_int_stake(x * factor, min_pos=1) for x in lv]
    else:
        lv = [_int_stake(x, min_pos=1) for x in lv]
    # 对后两档（第 6、7 档）做动态回本校验，确保取整或自定义盘口后依然满足 c > 1
    try:
        cov = int(cfg.get("cover") or 7)
        diff = float(digit_odds()) - cov
        if diff > 0 and len(lv) > 5:
            cum = 0.0
            for i in range(len(lv)):
                if i >= 5:
                    req = cum / diff
                    if lv[i] <= req:
                        lv[i] = max(lv[i], int(_m.ceil(req * 1.16)))
                cum += lv[i] * cov
    except Exception:
        pass
    return lv


def is_active(cfg):
    return bool(cfg and cfg.get("enabled"))


# --------------------------------------------------------------------------
# 组装本期投注
# --------------------------------------------------------------------------
def build(cfg):
    """按当前状态机生成 (text, amount, meta)。无可投位置时返回 None。"""
    levels = _levels(cfg)
    cover = int(cfg.get("cover") or 7)
    rows = {}
    tokens = []
    total_all = 0.0

    for pos in cfg.get("positions") or DEFAULTS["positions"]:
        s = _slot(cfg, pos)
        if s.get("exhausted"):
            continue
        idx = int(s.get("level") or 0)
        idx = max(0, min(idx, len(levels) - 1))
        per = int(levels[idx])
        codes = codes_for(cfg, pos)
        total = per * len(codes)
        rows[pos] = {"codes": codes, "perBet": per, "total": total,
                     "odds": digit_odds(),          # 记下当期赔率，结算按此算
                     "level": idx + 1, "cum": round(float(s.get("cum") or 0), 2)}
        amt_s = _fmt_amt(per)
        _st = str(cfg.get("tokenStyle") or "raw")
        for c in codes:
            if _st == "ball":
                tokens.append("球%s%d/%s" % (pos, c, amt_s))
            elif _st == "digit":
                tokens.append("定位%s%d/%s" % (pos, c, amt_s))
            else:                                  # raw：对齐真实注单 A2 2000
                tokens.append("%s%d %s" % (pos, c, amt_s))
        total_all += total

    if not rows:
        return None
    text = " ".join(tokens)
    total_all = int(total_all)
    meta = {
        "rows": rows, "total": total_all,
        "cover": cover, "levelsCount": len(levels),
        "activePositions": list(rows.keys()),
    }
    return text, total_all, meta


def mark_sent(cfg, issue, meta):
    """记录本期已发（供下期结算使用）；若上期未结算则压入 pendingSettle 防覆盖丢单。"""
    lb0 = cfg.get("lastBet")
    if isinstance(lb0, dict) and lb0.get("issue"):
        li0 = str(lb0.get("issue") or "")
        if li0 and li0 != str(issue):
            q = cfg.get("pendingSettle")
            if not isinstance(q, list):
                q = []
            if not any(str(x.get("issue") or "") == li0 for x in q if isinstance(x, dict)):
                q.append(lb0)
            cfg["pendingSettle"] = q[-20:]
    cfg["lastBet"] = {
        "issue": str(issue),
        "ts": time.time(),
        "rows": {p: {"codes": r["codes"], "perBet": r["perBet"], "total": r["total"],
                     "odds": r.get("odds"), "level": r.get("level")}
                 for p, r in (meta.get("rows") or {}).items()},
    }
    save(cfg)


# --------------------------------------------------------------------------
# 结算上一期
# --------------------------------------------------------------------------
def _settle_one(cfg, lb, hist_map, log=None):
    """结算单笔马丁注单并推进各位置状态机。"""
    if not isinstance(lb, dict):
        return None
    issue = str(lb.get("issue") or "")
    it = hist_map.get(issue)
    if not it:
        return None

    profit = 0.0
    details = []
    win_any = False
    for pos, row in (lb.get("rows") or {}).items():
        field = POS_FIELD.get(pos, "num1")
        try:
            actual_d = int(str(it.get(field)))
        except Exception:
            continue
        codes = row.get("codes") or []
        cover = len(codes) or int(cfg.get("cover") or 7)
        try:
            per = float(row.get("perBet") or 0)
        except Exception:
            per = 0.0
        hit = actual_d in codes
        try:
            od = float(row.get("odds") or 0)
        except Exception:
            od = 0.0
        if od <= 0:
            od = digit_odds()                       # 旧注单无记录 -> 取当前盘口
        s = _slot(cfg, pos)
        if hit:
            profit += per * (od - cover)            # 命中：净赚 per × (赔率 − cover)
            s["level"] = 0
            s["cum"] = 0.0
            s["exhausted"] = False
            win_any = True
        else:
            profit -= per * cover                   # 打偏：净亏 per × cover
            s["cum"] = round(float(s.get("cum") or 0) + per * cover, 2)
            s["level"] = int(s.get("level") or 0) + 1
            if s["level"] >= len(_levels(cfg)):
                s["exhausted"] = True
        details.append({"pos": pos, "actual": actual_d, "hit": hit,
                        "codes": codes, "perBet": per,
                        "level": s["level"], "cum": round(s["cum"], 2),
                        "exhausted": bool(s["exhausted"])})

    try:
        s_sum = int(it.get("sum"))
    except Exception:
        s_sum = None
    actual = None
    if s_sum is not None:
        actual = ("大" if s_sum >= 14 else "小") + ("单" if s_sum % 2 else "双")

    exhausted_pos = [p for p, s in (cfg.get("state") or {}).items()
                     if isinstance(s, dict) and s.get("exhausted")]
    all_ex = len(exhausted_pos) >= len(cfg.get("positions") or DEFAULTS["positions"])

    if log:
        try:
            log("马丁结算 第%s期 %s：%s，盈亏 %.2f" % (
                issue, actual, "命中" if win_any else "打偏", profit),
                "success" if win_any else "warn")
            for d in details:
                log("  %s 开 %s %s（档 %s，累计亏损 %s%s）" % (
                    POS_LABEL.get(d["pos"], d["pos"]), d["actual"],
                    "命中" if d["hit"] else "打偏", d["level"], d["cum"],
                    "｜已停投" if d["exhausted"] else ""), "info")
        except Exception:
            pass

    return {"profit": round(profit, 2), "win": win_any, "actual": actual,
            "sum": s_sum, "details": details, "allExhausted": all_ex,
            "exhaustedPositions": exhausted_pos}


def settle(cfg, hist_map, log=None):
    """按真实开奖结算挂起队列与上一期，推进各位置状态机。

    返回 dict(profit, win, actual, sum, details, allExhausted) 或 None（无可结算）。
    """
    q = cfg.get("pendingSettle")
    ret = None
    dirty = False
    if isinstance(q, list) and q:
        rest = []
        for it in q:
            if not isinstance(it, dict) or not it.get("issue"):
                continue
            r0 = _settle_one(cfg, it, hist_map, log)
            if r0:
                ret = r0
                dirty = True
            else:
                rest.append(it)
        cfg["pendingSettle"] = rest[-20:]
        if len(rest) != len(q):
            dirty = True

    lb = cfg.get("lastBet")
    r_cur = None
    if isinstance(lb, dict):
        r_cur = _settle_one(cfg, lb, hist_map, log)
        if r_cur:
            cfg["lastBet"] = None
            dirty = True

    if dirty:
        save(cfg)
    return r_cur or ret


def status(cfg):
    """给前端展示的汇总（不含 lastBet 全量，避免过大）。"""
    levels = _levels(cfg)
    state = {}
    for pos in cfg.get("positions") or DEFAULTS["positions"]:
        s = _slot(cfg, pos)
        idx = max(0, min(int(s.get("level") or 0), len(levels) - 1))
        cum = float(s.get("cum") or 0)
        diff = digit_odds() - len(codes_for(cfg, pos))
        required = (cum / diff) if diff > 0 else 0.0
        per = float(levels[idx])
        c = (per / required) if required > 0 else None
        state[pos] = {
            "label": POS_LABEL.get(pos, pos),
            "codes": codes_for(cfg, pos),
            "level": int(s.get("level") or 0) + 1,
            "cum": round(cum, 2),
            "perBet": per,
            "requiredPerBet": round(required, 2),
            "c": (round(c, 3) if c is not None else None),
            "exhausted": bool(s.get("exhausted")),
        }
    return {"enabled": bool(cfg.get("enabled")), "id": cfg.get("id"),
            "cover": cfg.get("cover"), "levels": levels,
            "baseBet": float(cfg.get("baseBet") or levels[0]),
            "positions": state, "lastBetIssue": (cfg.get("lastBet") or {}).get("issue")}


if __name__ == "__main__":
    c = load()
    print(json.dumps({"status": status(c)}, ensure_ascii=False, indent=2)[:1500])
    b = build(dict(c, enabled=True))
    print("build ->", (b[0][:100] + " ...") if b else None, "amount=", b[1] if b else None)