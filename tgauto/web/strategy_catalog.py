# -*- coding: utf-8 -*-
"""
strategy_catalog.py —— 核心策略目录（v2，依据最新分析修正）

关键修正（相对上一版）：
1. sullmu 用的是「动态回本公式 + 取整」，不是固定倍数
     本档注额 = (累计亏损 ÷ (赔率 − 押码数)) × 安全系数 c ，再取整
     其中 赔率 − 押码数 = 9.98 − 7 = 2.98
2. 引入安全系数 c：c = 本档注额 ÷ 回本所需注额，c > 1 才能回本
     sullmu 第 6/7 档 c = 0.869 / 0.343 → 已破线（资金不足，硬接但接不回）
     有效边界只到第 5 档
3. 真实倍率分布：中位 3.500，均值 4.474，含 ×12.9 跳档
"""
ODDS_DIGIT = 9.98
import copy


def _ladder_detail(ladder, cover, odds=ODDS_DIGIT):
    """按「动态回本公式」还原每一档：累计亏损 / 回本所需 / 安全系数 c"""
    diff = odds - cover            # 9.98 - 7 = 2.98
    rows = []
    cum = 0.0
    for i, per in enumerate(ladder):
        total = per * cover
        required = (cum / diff) if diff > 0 else 0.0     # 回本所需「每码」注额
        c = (per / required) if required > 0 else None
        rows.append({
            "lv": i + 1,
            "perBet": int(per),
            "total": int(round(total)),
            "cumBefore": int(round(cum)),
            "requiredPerBet": int(round(required)),
            "c": (round(c, 3) if c is not None else None),
            "ok": (True if c is None else c > 1),
        })
        cum += total
    return rows


# ---- 优化 7 档阶梯（前 5 档沿用原比例，后两档按动态回本公式 c≈1.16 优化，7 档全部可回本）----
_SULL_LADDER = [2000, 7000, 25800, 95000, 360000, 1350000, 5000000]
_SULL_DETAIL = _ladder_detail(_SULL_LADDER, 7)
_SULL_EFFECTIVE = max((r["lv"] for r in _SULL_DETAIL if r["ok"]), default=0)

STRATEGIES = [
    {
        "id": "martingale_7code",
        "name": "七码覆盖马丁（动态回本）",
        "author": "@sullmu",
        "type": "martingale",
        "risk": "medium",
        "riskText": "7 码覆盖 · 动态回本公式 · 7 档全可回本（按基础金额自动适配）",
        "summary": "三个位置各独立跑状态机，各押 7 码（命中率 70%）。打偏后按「动态回本公式」重算注额，非固定倍数。",
        "positions": [
            {"pos": "A 位", "codes": [2, 3, 4, 5, 6, 7, 8], "exclude": [0, 1, 9]},
            {"pos": "B 位", "codes": [1, 2, 3, 4, 5, 6, 7], "exclude": [0, 8, 9]},
            {"pos": "C 位", "codes": [1, 2, 3, 4, 5, 7, 8], "exclude": [0, 6, 9]},
        ],
        "params": {
            "coverPerPosition": 7,
            "hitRate": 0.70,
            "baseBet": 2000,
            "diff": 2.98,
            "formula": "本档注额 = (累计亏损 ÷ 2.98) × 安全系数c → 取整",
            "resetRule": "命中回基础档",
            "raiseRule": "打偏按动态公式重算",
            "levelCount": 7,
            "effectiveLevels": _SULL_EFFECTIVE,
            "medianMult": 3.500,
            "meanMult": 4.474,
        },
        "ladder": _SULL_LADDER,
        "ladderDetail": _SULL_DETAIL,
        "multDist": [
            {"mult": "×3.500", "count": 255, "pct": "68.2%", "note": "主倍率"},
            {"mult": "×3.686", "count": 63, "pct": "16.8%", "note": "7千→25800 段"},
            {"mult": "×3.682", "count": 16, "pct": "4.3%", "note": "主倍率"},
            {"mult": "×12.900", "count": 12, "pct": "3.2%", "note": "跳档（连输两次合并）"},
            {"mult": "×1.500", "count": 5, "pct": "1.3%", "note": "试探性加码"},
            {"mult": "×3.789", "count": 4, "pct": "1.1%", "note": "—"},
            {"mult": "其它", "count": 19, "pct": "5.1%", "note": "1.163 ~ 62.016"},
        ],
        "evidence": {
            "window": "8 天",
            "roi": "+14.67%",
            "net": "+2352 万 KK ≈ 1680 元",
            "caution": "蒙特卡洛落在第 91.19 百分位（z=+1.14），统计不显著；该账户真实收入来自承兑返点。",
            "extra": "三位置独立：284/471 期（60%）注额不同，如 {A:2000, B:7000, C:95000}。",
        },
    },
]



def _algo_codes_for(pos_key, cover):
    """取该位置当前的算法大厅覆盖码（杀号补集）。

    pos_key: "A" / "B" / "C"
    返回 (codes, info)：codes 为覆盖码列表；info 记录来源（算法名/杀号/期号）。
    取不到时 codes 为 None，调用方回退静态值。
    """
    try:
        import engine_core_mart as em
        import random_kill as rk
        codes = em.algo_kill3_codes(pos_key, cover)
        # 反查是哪张卡/哪个算法给出的（只为展示，失败不影响 codes）
        info = {"source": "算法大厅", "position": "%s球杀3码" % pos_key}
        try:
            best, best_name = None, ""
            _d_list = rk._active_digit_algos() if hasattr(rk, "_active_digit_algos") else rk.ALGORITHMS
            for akey, _fn, name in _d_list:
                row = rk.build_one(akey, "%s_kill_3" % pos_key.lower())
                if row and (best is None or
                            float(row.get("awardRate") or 0) > float(best.get("awardRate") or 0)):
                    best, best_name = row, name
            if best:
                info["algo"] = best.get("algo")
                info["algoName"] = best_name or best.get("algoName") or best.get("algo")
                info["killed"] = str(best.get("prediction") or "")
                info["awardRate"] = best.get("awardRate")
                info["issue"] = best.get("issue")
        except Exception:
            pass
        return list(codes or []), info
    except Exception as _e:
        print("[catalog] algo codes fallback:", repr(_e), flush=True)
        return None, None


def _live_positions():
    """把 STRATEGIES 里的静态 positions 换成算法大厅实时值。"""
    _cs = STRATEGIES[0].get("positions") or []
    cover = int(((STRATEGIES[0].get("params") or {}).get("coverPerPosition")) or 7)
    out = []
    for p in _cs:
        label = str(p.get("pos") or "")
        key = label.replace(" ", "")[:1].upper() or "A"      # "A 位" -> "A"
        codes, info = _algo_codes_for(key, cover)
        item = dict(p)
        if codes and len(codes) >= cover:
            item["codes"] = codes[:cover]
            item["exclude"] = sorted(set(range(10)) - set(item["codes"]))
            item["live"] = info or {"source": "算法大厅"}
        else:
            item["live"] = None      # 取不到 -> 前端显示静态兜底值
        out.append(item)
    return out


def _patch_hunter_text(strategies):
    """把 hunter_all 的文案改成用户当前设定的连输次数。

    策略大厅是**按用户隔离**的（hunter_config.json 每用户一份），
    所以不同用户看到的风险文案会不一样，这是预期行为。

    ⚠ 必须 deepcopy 后再改：catalog() 用的是浅拷贝 `dict(x)`，
      直接改 params/ladderDetail 会**污染全局 STRATEGIES**，
      导致一个用户的设置影响所有人（且进程重启前不会恢复）。
    """
    try:
        import hunter_store as HS
        need = int(HS.load().get("triggerLose") or 4)
    except Exception:
        need = 4
    for idx, s in enumerate(strategies):
        if s.get("id") != "hunter_all":
            continue
        s = copy.deepcopy(s)
        strategies[idx] = s
        s["riskText"] = ("52 条独立线 · 连挂 %d 次触发 · 最多 2 注（第 2 注 ×2）" % need)
        s["summary"] = ("一次性监控算法大厅全部「杀一组」与「A/B/C 球杀 3 码」算法（约 52 条），"
                        "每条独立统计连挂：连输 %d 次开始下注，赢一次立即停；"
                        "输了就下第 2 注（金额 ×2），第 2 注仍输也停，然后继续监听。" % need)
        p = s.get("params") or {}
        p["formula"] = ("连挂 N 次触发（当前 N=%d）→ 第 1 注 = 基础额 → 输 → "
                        "第 2 注 = 基础额 × 2 → 输则停" % need)
        p["raiseRule"] = "连输 %d 次后开始，第 2 注翻倍（N 可在引擎页自定义）" % need
        p["mixRule"] = ("4 个位置 × 各自全部算法 = 约 52 条独立监控线，互不干扰；"
                        "多条线同时到 %d 挂会同时下单。" % need)
        s["params"] = p
        lad = copy.deepcopy(s.get("ladderDetail") or [])
        if len(lad) >= 1:
            lad[0]["note"] = "连挂 %d 次后的第 1 注，金额 = 基础额" % need
        s["ladderDetail"] = lad
        return s
    return None


def catalog():
    # 【mk457】必须 deepcopy：下面会按用户改文案与阶梯，
    #   浅拷贝 `dict(x)` 会直接改到全局 STRATEGIES 上 → 一个用户的设置污染所有人。
    _strategies = copy.deepcopy(STRATEGIES)
    try:
        _strategies[0]["positions"] = _live_positions()
        _strategies[0]["positionsLive"] = True
    except Exception as _e:
        print("[catalog] live positions failed:", repr(_e), flush=True)
    # 按当前用户的基础金额（baseBet）与盘口实时生成适配的 7 档阶梯及资金建议
    try:
        import sys as _sys
        import engine_core_mart as em
        _ucfg = em.load()
        _cov = int(_ucfg.get("cover") or 7)
        _odds = float(em.digit_odds() or ODDS_DIGIT)
        _lv = em._levels(_ucfg)
        _det = _ladder_detail(_lv, _cov, _odds)
        _eff = max((r["lv"] for r in _det if r["ok"]), default=0)
        _cap1 = sum(int(r.get("total") or 0) for r in _det)
        _base = int(_lv[0]) if _lv else int(_ucfg.get("baseBet") or 2000)
        _bal = 0.0
        try:
            _m0 = _sys.modules.get("__main__")
            _api = _m0 if (_m0 is not None and hasattr(_m0, "STATE")) else _sys.modules.get("api")
            if _api is not None and hasattr(_api, "STATE"):
                _st = _api.STATE
                _b = _st.get("balance")
                if not _b and isinstance(_st.get("runtime"), dict):
                    _b = _st["runtime"].get("post_balance") or _st["runtime"].get("pre_balance")
                if _b:
                    _bal = float(_b)
        except Exception:
            pass
        _s0 = _strategies[0]
        _s0["ladder"] = _lv
        _s0["ladderDetail"] = _det
        _p = _s0.get("params") or {}
        _p["coverPerPosition"] = _cov
        _p["baseBet"] = _base
        _p["diff"] = round(_odds - _cov, 2)
        _p["levelCount"] = len(_lv)
        _p["effectiveLevels"] = _eff
        _p["totalCapital1Pos"] = _cap1
        if _bal > 0 and _cap1 > 0 and _base > 0:
            _ratio = _cap1 / float(_base)
            _p["userBalance"] = round(_bal, 2)
            _p["suggestedBaseBet"] = max(1, int(_bal // _ratio))
        _s0["params"] = _p
        if _eff >= len(_lv):
            _s0["riskText"] = "7 码覆盖 · 动态回本公式 · %d/%d 档全可回本（已按基础金额 %d 适配）" % (_eff, len(_lv), _base)
    except Exception as _e:
        print("[catalog] user ladder adapt failed:", repr(_e), flush=True)
    return {
        "strategies": _strategies,
        "math": {
            "breakevenFormula": "m > n / (9.98 - n)",
            "dynamicFormula": "本档注额 = (累计亏损 ÷ (9.98 - n)) × 安全系数c",
            "safetyFormula": "c = 本档注额 ÷ 回本所需注额　（c > 1 才能回本）",
            "note": "倍投不改变期望，只改变盈亏分布；超过有效档位的「加码」已丧失回本能力（c<1）。",
            "breakevenTable": [
                {"cover": 7, "hitRate": "70%", "breakeven": 3.35},
                {"cover": 8, "hitRate": "80%", "breakeven": 5.04},
                {"cover": 9, "hitRate": "90%", "breakeven": 10.18},
            ],
        },
    }