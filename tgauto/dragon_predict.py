# -*- coding: utf-8 -*-
"""【mk99】长龙分析：把开奖序列按多种形态分类，统计当前连开长度 + 预测。

定义（与 mk40_play.play_dragon 同口径，保证全项目一致）：
- 大小 bs ：和值 >= 14 → 大，否则小
- 单双 oe ：和值 % 2 → 单/双
- 组合 combo：小双/小单/大双/大单（和值的 大小+单双）
- 龙虎 lh ：A球(num1) > C球(num3) → 龙；< → 虎；== → 合
- 边中 edge：和值 10~17 → 边，否则中

「长龙」= 同一形态连续开出。例如「大」连开 5 把 = 大龙 5 连。
"""
import json
import os

HERE = os.path.dirname(os.path.abspath(__file__))
DATASET = os.path.join(HERE, "pc28_dataset.json")
BIG = 14  # 和值 >= 14 记为大

# 形态维度定义：(key, 名称, 候选值列表)
DIMS = [
    ("bs", "大小", ["大", "小"]),
    ("oe", "单双", ["单", "双"]),
    ("combo", "组合", ["小双", "小单", "大双", "大单"]),
    ("lh", "龙虎", ["龙", "虎"]),
    ("edge", "边中", ["边", "中"]),
]


def _dataset_path(mode=None):
    try:
        import n28_engine as _ne
        return _ne.dataset_path(mode)
    except Exception:
        return DATASET


def _load_rows(mode=None):
    """读取开奖数据（旧→新，按当前彩种模式读取独立数据集）。"""
    path = _dataset_path(mode)
    try:
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
    except Exception:
        return []
    rows = d if isinstance(d, list) else (d.get("list") or d.get("rows") or [])
    out = []
    for r in rows:
        try:
            s = int(r.get("s") if r.get("s") is not None else r.get("sum"))
        except Exception:
            try:
                s = int(r.get("a")) + int(r.get("b")) + int(r.get("c"))
            except Exception:
                continue
        out.append({
            "issue": str(r.get("issue") or r.get("qishu") or ""),
            "t": r.get("t") or r.get("time") or "",
            "a": r.get("a"), "c": r.get("c"), "s": s,
        })
    return out


def _shape_bs(s):
    return "大" if s >= BIG else "小"


def _shape_oe(s):
    return "单" if s % 2 else "双"


def _shape_combo(s):
    return _shape_bs(s) + _shape_oe(s)


def _shape_lh(r):
    try:
        a, c = int(r.get("a")), int(r.get("c"))
    except Exception:
        return None
    if a > c:
        return "龙"
    if a < c:
        return "虎"
    return "合"


def _shape_edge(s):
    return "边" if 10 <= s <= 17 else "中"


def _shape_of(dim, r):
    s = r.get("s")
    if dim == "bs":
        return _shape_bs(s)
    if dim == "oe":
        return _shape_oe(s)
    if dim == "combo":
        return _shape_combo(s)
    if dim == "lh":
        return _shape_lh(r)
    if dim == "edge":
        return _shape_edge(s)
    return None


def _seq(rows, dim):
    """返回该维度的形态序列（旧→新），含期号。"""
    out = []
    for r in rows:
        v = _shape_of(dim, r)
        if v:
            out.append((r.get("issue"), v, r.get("s")))
    return out


def _runs(seq, value):
    """某形态的历史连开长度列表（旧→新）。"""
    runs = []
    cur = 0
    for _, v, _s in seq:
        if v == value:
            cur += 1
        else:
            if cur:
                runs.append(cur)
            cur = 0
    if cur:
        runs.append(cur)
    return runs


def analyze(lookback=1500, min_len=3, mode=None):
    """长龙分析主入口。

    返回 {
      issue / basedOn / rows / spanFrom / spanTo,
      dragons: [ 达到阈值的龙，按长度降序 ],
      dims:    [ 全部维度的当前状态（含只连开 1-2 期的）],
      trend:   [ 最近 30 期的各维度形态，供前端画走势 ]
    }
    """
    all_rows = _load_rows(mode)
    if not all_rows:
        return {"issue": "", "basedOn": "", "total": 0, "dragons": [], "dims": [], "error": "无开奖数据"}
    rows = all_rows[-max(100, int(lookback)):]
    based_on = rows[-1]["issue"]
    try:
        issue = str(int(based_on) + 1)
    except Exception:
        issue = "next"

    dragons = []
    dims_out = []
    for dim, dim_name, cands in DIMS:
        seq = _seq(rows, dim)
        if not seq:
            continue
        # 当前连开（从最新往回数）
        cur_v = seq[-1][1]
        cur_len = 1
        for i in range(len(seq) - 2, -1, -1):
            if seq[i][1] == cur_v:
                cur_len += 1
            else:
                break
        runs = _runs(seq, cur_v)
        # 历史统计（剔除当前这一轮，避免自我影响）
        hist = runs[:-1] if runs and runs[-1] == cur_len else runs[:]
        max_ever = max(hist) if hist else 0
        avg_len = round(sum(hist) / len(hist), 2) if hist else 0.0

        # 续龙/断龙：统计历史上该形态「连到 cur_len 期」的次数中，
        # 第 cur_len+1 期仍同形态（续）vs 转其它（断）
        stay2 = brk2 = 0
        run2 = 0
        for idx, (_i, v, _s) in enumerate(seq):
            if v == cur_v:
                run2 += 1
                if run2 == cur_len:
                    if idx + 1 < len(seq):
                        if seq[idx + 1][1] == cur_v:
                            stay2 += 1
                        else:
                            brk2 += 1
            else:
                run2 = 0
        denom = stay2 + brk2
        follow_rate = round(stay2 * 100.0 / denom, 1) if denom else 0.0
        break_rate = round(100.0 - follow_rate, 1) if denom else 0.0

        # 龙的长度等级
        if cur_len >= 8:
            level, level_txt = "extreme", "超长龙"
        elif cur_len >= 6:
            level, level_txt = "long", "长龙"
        elif cur_len >= 4:
            level, level_txt = "mid", "中龙"
        else:
            level, level_txt = "short", "短龙"

        gap = max_ever - cur_len
        note = "已连开 %d 期 · 历史最长 %d 期" % (cur_len, max_ever)
        if gap <= 0 and max_ever > 0:
            note += " · 已破历史记录"
        elif max_ever > 0:
            note += " · 距极值 %d 期" % gap

        # 下一期倾向（样本 < 5 时不给结论，避免误导）
        if denom < 5:
            nxt, nxt_txt = "", "历史同长度样本不足（%d 次），暂不预测" % denom
        elif follow_rate >= 55:
            nxt, nxt_txt = cur_v, "倾向续「%s」（%d/%d）" % (cur_v, stay2, denom)
        elif break_rate >= 55:
            opp = [x for x in cands if x != cur_v]
            nxt = opp[0] if len(opp) == 1 else ""
            nxt_txt = "倾向转「%s」（%d/%d）" % (nxt if nxt else "反向", brk2, denom)
        else:
            nxt, nxt_txt = "", "续/断接近（续%d 断%d），不建议单边" % (stay2, brk2)

        item = {
            "dim": dim, "dimName": dim_name,
            "value": cur_v, "len": cur_len,
            "issue": seq[-1][0], "sum": seq[-1][2],
            "maxEver": max_ever, "avgLen": avg_len,
            "totalRuns": len(runs), "samples": denom,
            "stayCnt": stay2, "breakCnt": brk2,
            "followRate": follow_rate, "breakRate": break_rate,
            "gap": gap, "level": level, "levelText": level_txt,
            "next": nxt, "nextText": nxt_txt,
            "note": note,
            "recent": [v for _i, v, _s in seq[-30:]],
        }
        dims_out.append(item)
        if cur_len >= max(2, int(min_len)):
            dragons.append(item)

    dragons.sort(key=lambda x: (-x["len"], x["dim"]))
    dims_out.sort(key=lambda x: (-x["len"], x["dim"]))
    # 近 30 期走势（按维度分组，前端画格子）
    trend = {}
    for dim, dim_name, _c in DIMS:
        seq = _seq(rows, dim)
        if seq:
            trend[dim] = {"name": dim_name, "values": [v for _i, v, _s in seq[-30:]],
                          "issues": [i for i, _v, _s in seq[-30:]]}
    return {
        "issue": issue, "basedOn": based_on,
        "total": len(dragons), "dragons": dragons, "dims": dims_out,
        "rows": len(rows), "allRows": len(all_rows),
        "spanFrom": rows[0]["issue"], "spanTo": based_on,
        "minLen": int(min_len), "trend": trend,
    }


if __name__ == "__main__":
    import sys
    lb = int(sys.argv[1]) if len(sys.argv) > 1 else 200
    ml = int(sys.argv[2]) if len(sys.argv) > 2 else 3
    r = analyze(lb, ml)
    print("预测期:", r["issue"], "基于:", r["basedOn"], "样本:", r["rows"], "条龙:", r["total"])
    for d in r["dragons"]:
        print("  [%s] %s 连开%d期(%s) 历史最长%d 均长%s 续龙%.1f%% 断龙%.1f%% | %s" % (
            d["levelText"], d["dimName"], d["len"], d["value"],
            d["maxEver"], d["avgLen"], d["followRate"], d["breakRate"], d["nextText"]))