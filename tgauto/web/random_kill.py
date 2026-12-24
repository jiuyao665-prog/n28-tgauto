# -*- coding: utf-8 -*-
"""random_kill.py —— 随机杀号引擎

用户要求：不搞复杂算法，就是「随机预测下期不可能开什么」。
- A/B/C 球杀 1-5 码：随机杀 N 个数字，该球下注时避开
- 组合杀 1-2 码：随机杀 N 个数字，三球都避开
- 每期（期号）重新随机，同一期结果固定可查
- 连中/连挂/胜率：用真实历史开奖逐期回放算出来（种子取上一期期号，不偷看）
"""
import hashlib
import json
import os
import random as _rnd
import threading
import time
import math
from collections import Counter, defaultdict
import group_kill_additions as _added_groups

HERE = os.path.dirname(os.path.abspath(__file__))
DATASET = os.path.join(HERE, "pc28_dataset.json")
HASH28_DATASET = os.path.join(HERE, "hash28_dataset.json")


def _cur_mode(mode=None):
    if mode is not None:
        return "hash28" if str(mode).strip().lower() == "hash28" else "jnd28"
    try:
        import user_ctx as _uc
        return _uc.get_mode()
    except Exception:
        return "jnd28"


def _dataset_path(mode=None):
    fname = "hash28_dataset.json" if _cur_mode(mode) == "hash28" else "pc28_dataset.json"
    p1 = os.path.join(HERE, fname)
    if os.path.isfile(p1):
        return p1
    p2 = os.path.join(os.path.dirname(HERE), fname)
    if os.path.isfile(p2):
        return p2
    return p1


# ---------------------------------------------------------------------------
# 历史最高连中 / 最高连挂 永久持久化存储（不限 100 期，只增不减，双模式隔离）
# ---------------------------------------------------------------------------
_PEAKS_LOCK = threading.RLock()
_PEAKS_BY_MODE = {}
_PEAKS_SEED_STARTED = set()


def _peaks_path(mode=None):
    m = _cur_mode(mode)
    base_dir = os.path.dirname(_dataset_path(m)) or HERE
    return os.path.join(base_dir, "algo_peaks_%s.json" % m)


def _load_peaks_slot(mode=None):
    m = _cur_mode(mode)
    p = _peaks_path(m)
    try:
        mt = os.path.getmtime(p) if os.path.isfile(p) else 0.0
    except Exception:
        mt = 0.0
    with _PEAKS_LOCK:
        slot = _PEAKS_BY_MODE.get(m)
        if slot is not None and slot.get("mtime") == mt:
            return slot
        peaks = {}
        seeded = False
        if os.path.isfile(p):
            try:
                with open(p, "r", encoding="utf-8") as f:
                    d = json.load(f) or {}
                raw_p = d.get("peaks") if isinstance(d, dict) else {}
                if isinstance(raw_p, dict):
                    for k, v in raw_p.items():
                        if isinstance(v, (list, tuple)) and len(v) >= 2:
                            peaks[str(k)] = [int(v[0] or 0), int(v[1] or 0)]
                seeded = bool(d.get("seeded", False)) if isinstance(d, dict) else False
            except Exception:
                peaks = {}
                seeded = False
        slot = {"peaks": peaks, "seeded": seeded, "mtime": mt}
        _PEAKS_BY_MODE[m] = slot
        return slot


def _save_peaks_slot(mode, slot):
    m = _cur_mode(mode)
    p = _peaks_path(m)
    tmp = "%s.%d.%d.tmp" % (p, os.getpid(), threading.get_ident())
    payload = {
        "version": 1,
        "mode": m,
        "seeded": bool(slot.get("seeded", False)),
        "updated_at": int(time.time()),
        "peaks": slot.get("peaks") or {},
    }
    try:
        os.makedirs(os.path.dirname(p) or ".", exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, separators=(",", ":"))
        os.replace(tmp, p)
        slot["mtime"] = os.path.getmtime(p)
    except Exception:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except Exception:
            pass


def _maybe_start_peak_seed(mode):
    m = _cur_mode(mode)
    with _PEAKS_LOCK:
        if m in _PEAKS_SEED_STARTED:
            return
        _PEAKS_SEED_STARTED.add(m)

    def _bg():
        try:
            seed_all_time_peaks(mode=m)
        except Exception:
            pass

    threading.Thread(target=_bg, daemon=True, name="rk-peak-seed-" + m).start()


def _apply_peaks(cards, mode=None, save=True):
    """将卡片中的 histMaxLg / histMaxLz 与永久历史峰值合并（只增不减），有新高立即落盘。"""
    if not cards:
        return cards
    m = _cur_mode(mode)
    slot = _load_peaks_slot(m)
    dirty = False
    with _PEAKS_LOCK:
        peaks = slot["peaks"]
        for c in cards:
            if not isinstance(c, dict):
                continue
            pos = str(c.get("position") or "").strip()
            alg = str(c.get("algo") or "").strip()
            if not pos or not alg:
                continue
            pk = "%s|%s" % (pos, alg)
            prev = peaks.get(pk)
            old_lg = int(prev[0]) if prev else 0
            old_lz = int(prev[1]) if prev else 0
            cur_lg = int(c.get("curLg") or 0)
            cur_lz = int(c.get("curLz") or 0)
            new_lg = max(old_lg, int(c.get("histMaxLg") or 0), cur_lg)
            new_lz = max(old_lz, int(c.get("histMaxLz") or 0), cur_lz)
            c["histMaxLg"] = new_lg
            c["histMaxLz"] = new_lz
            if prev is None or new_lg > old_lg or new_lz > old_lz:
                peaks[pk] = [new_lg, new_lz]
                dirty = True
        if dirty and save:
            _save_peaks_slot(m, slot)
        need_seed = not bool(slot.get("seeded"))
    if need_seed:
        _maybe_start_peak_seed(m)
    return cards


def _load_full_rows(mode=None):
    """读取完整未截断的历史数据集（仅供一次性历史峰值回填使用）。"""
    m = _cur_mode(mode)
    path = _dataset_path(m)
    try:
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
        rows = d.get("rows") or []
        rows = [r for r in rows if all(k in r for k in ("a", "b", "c"))]
        rows.sort(key=lambda x: int(x["issue"]) if str(x["issue"]).isdigit() else 0)
        return rows
    except Exception:
        return []


def seed_all_time_peaks(mode=None, max_builtin_rows=1000):
    """基于历史全量开奖数据一次性回填每个算法的真实历史最高连中/最高连挂，并与已存峰值取最大值永久保存。"""
    m = _cur_mode(mode)
    t0 = time.time()
    all_rows = _load_full_rows(m)
    if len(all_rows) < 35:
        return {"ok": False, "mode": m, "rows": len(all_rows)}

    merged = {}

    def _put(pos, alg, lg, lz):
        pk = "%s|%s" % (pos, alg)
        old = merged.get(pk)
        if old is None:
            merged[pk] = [int(lg or 0), int(lz or 0)]
        else:
            if lg > old[0]:
                old[0] = int(lg)
            if lz > old[1]:
                old[1] = int(lz)

    # 1) 1000 编号算法池：纯整数运算极快，直接扫完整全量历史（例如 jnd28 24000+ 期 / hash28 2000+ 期）
    rp = _rand_pool()
    if rp and hasattr(rp, "compute_all_time_peaks"):
        try:
            rp_peaks = rp.compute_all_time_peaks(all_rows, mode=m)
            for pk, vals in rp_peaks.items():
                if "|" in pk and isinstance(vals, (list, tuple)) and len(vals) >= 2:
                    pos, alg = pk.split("|", 1)
                    _put(pos, alg, vals[0], vals[1])
        except Exception:
            pass

    # 2) 内置数字杀号 / 杀组 / TG / 手写精选杀组：扫描最近 max_builtin_rows 期（默认 2000 期）
    sub_rows = all_rows[-max_builtin_rows:] if (max_builtin_rows and len(all_rows) > max_builtin_rows) else all_rows
    lb = max(100, len(sub_rows) - 31)

    try:
        import user_ctx as _uc
        _prev_mode = _uc.get_mode()
        _uc.set_mode(m)
    except Exception:
        _uc = None
        _prev_mode = None

    try:
        # 2a) 数字杀号算法
        for akey, _fn, _aname in _active_digit_algos(m):
            for pos, _label, _series, count, balls in KILL_POSITIONS:
                try:
                    ev = evaluate(sub_rows, pos, count, balls, algo=akey, lookback=lb)
                    _put(pos, akey, ev.get("histMaxLg", 0), ev.get("histMaxLz", 0))
                except Exception:
                    continue

        # 2b) 杀组算法（含 TG 与手写精选杀组）
        for akey, _aname in _active_group_algos(m):
            if akey in MANUAL_GROUP_ALGOS:
                try:
                    candidates = set(GROUP_CANDS["group_combo"])
                    flags = []
                    for end in range(30, len(sub_rows)):
                        killed, _ = _added_groups.predict(akey, sub_rows, end)
                        actual = _row_groups(sub_rows[end]) & candidates
                        if killed and actual:
                            flags.append(int(killed not in actual))
                    ev = _stats_flags(flags)
                    _put("group_combo", akey, ev.get("histMaxLg", 0), ev.get("histMaxLz", 0))
                except Exception:
                    continue
                continue
            for pos, _label, gkey, _cands, _kind in GROUP_DEFS:
                if akey in _TG_DIM:
                    if pos != _TG_DIM[akey]:
                        continue
                    try:
                        ev = _evaluate_tg_uncached(sub_rows, akey, gkey, pos, lookback=lb)
                        _put(pos, akey, ev.get("histMaxLg", 0), ev.get("histMaxLz", 0))
                    except Exception:
                        continue
                else:
                    try:
                        ev = evaluate_group(sub_rows, akey, gkey, pos, lookback=lb)
                        _put(pos, akey, ev.get("histMaxLg", 0), ev.get("histMaxLz", 0))
                    except Exception:
                        continue
    finally:
        if _uc is not None and _prev_mode is not None:
            try:
                _uc.set_mode(_prev_mode)
            except Exception:
                pass

    slot = _load_peaks_slot(m)
    with _PEAKS_LOCK:
        peaks = slot["peaks"]
        for pk, vals in merged.items():
            prev = peaks.get(pk)
            old_lg = int(prev[0]) if prev else 0
            old_lz = int(prev[1]) if prev else 0
            peaks[pk] = [max(old_lg, int(vals[0])), max(old_lz, int(vals[1]))]
        slot["seeded"] = True
        _save_peaks_slot(m, slot)
        # 清掉该模式的构建缓存，使下次读取立刻呈现全量历史峰值
        with _CACHE_LOCK:
            for ck in [k for k in list(_BUILD_CACHE.keys()) if isinstance(k, tuple) and k and k[0] == m]:
                _BUILD_CACHE.pop(ck, None)

    return {
        "ok": True,
        "mode": m,
        "full_rows": len(all_rows),
        "builtin_rows": len(sub_rows),
        "count": len(merged),
        "cost": round(time.time() - t0, 2),
    }


# ---------------------------------------------------------------------------
# 哈希28 专属算法池桥接（与加拿大28算法完全隔离）
# ---------------------------------------------------------------------------
_H28_LOADED = False
_H28_DIGIT_LIST = []
_H28_DIGIT_MAP = {}
_H28_GROUP_LIST = []
_H28_GROUP_MAP = {}


def _ensure_h28_algos():
    global _H28_LOADED, _H28_DIGIT_LIST, _H28_DIGIT_MAP, _H28_GROUP_LIST, _H28_GROUP_MAP
    if _H28_LOADED:
        return
    _H28_LOADED = True
    try:
        import hash28_algos as _ha
        _H28_DIGIT_LIST = [(k, fn, label) for (k, fn, label, _desc) in _ha.HASH28_DIGIT_ALGOS]
        _H28_DIGIT_MAP = {k: (fn, desc) for (k, fn, _label, desc) in _ha.HASH28_DIGIT_ALGOS}
        _H28_GROUP_LIST = [(k, label) for (k, label, _desc, _fn) in _ha.HASH28_GROUP_ALGOS]
        _H28_GROUP_MAP = {k: (fn, desc) for (k, _label, desc, fn) in _ha.HASH28_GROUP_ALGOS}
    except Exception:
        pass


def _active_digit_algos(mode=None):
    if _cur_mode(mode) == "hash28":
        _ensure_h28_algos()
        if _H28_DIGIT_LIST:
            return _H28_DIGIT_LIST
    return ALGORITHMS


def _active_group_algos(mode=None):
    if _cur_mode(mode) == "hash28":
        _ensure_h28_algos()
        if _H28_GROUP_LIST:
            return _H28_GROUP_LIST
    return GROUP_ALGOS


def _active_auto_group_algos(mode=None):
    if _cur_mode(mode) == "hash28":
        _ensure_h28_algos()
        if _H28_GROUP_LIST:
            return tuple(_H28_GROUP_LIST)
    return _AUTO_GROUP_ALGOS


def _h28_digit_scores(h28_fn, desc, rows_hist, ball, count, issue=""):
    """将哈希28单码算法适配为 random_kill 的 {数字: 应杀得分} 字典，兼容杀1~5码与组合杀。"""
    seq = [int(r.get(ball, 0)) % 10 for r in rows_hist[-120:]]
    pos_base = {"a": 0, "b": 1, "c": 2}.get(str(ball), 0)
    scores = {str(d): 0.0 for d in range(10)}
    # 多相位投影得到确定性排序得分（主相位权重最高）
    for step in range(max(count + 3, 6)):
        try:
            d = int(h28_fn(seq, rows_hist, str(issue or ""), pos_base + step * 3)) % 10
        except Exception:
            d = (pos_base + step) % 10
        scores[str(d)] += 1.0 / (1.0 + step * 0.35)
    return scores, (desc or "哈希28算法杀号")


def _h28_group_scores(h28_fn, desc, rows_hist, gkey, issue=""):
    """将哈希28组合杀组算法适配到所有杀组维度（大小/单双/组合/杀两组/龙虎/边中）。"""
    cands = GROUP_CANDS[gkey]
    try:
        k1, reason = h28_fn(rows_hist, str(issue or ""))
    except Exception:
        k1, reason = "大单", desc or "哈希28杀组"
    scores = {c: 0.0 for c in cands}
    if gkey in ("group_combo", "group_combo2"):
        if k1 in scores:
            scores[k1] += 2.0
        if len(rows_hist) >= 2:
            try:
                k2, _ = h28_fn(rows_hist[:-1], str(issue or ""))
                if k2 in scores and k2 != k1:
                    scores[k2] += 1.1
            except Exception:
                pass
        # 补足确定性次序（供杀两组稳定选2个）
        for idx, c in enumerate(cands):
            scores[c] += 0.01 * (4 - idx)
    elif gkey == "group_bs":
        t = "大" if str(k1).startswith("大") else "小"
        if t in scores:
            scores[t] = 1.5
    elif gkey == "group_oe":
        t = "单" if str(k1).endswith("单") else "双"
        if t in scores:
            scores[t] = 1.5
    elif gkey == "group_lh":
        t = "龙" if str(k1).startswith("大") else "虎"
        if t in scores:
            scores[t] = 1.5
    elif gkey == "group_edge":
        t = "边" if k1 in ("大单", "小双") else "中"
        if t in scores:
            scores[t] = 1.5
    return scores, (reason or desc or "哈希28杀组")


_DS_CACHE_BY_MODE = {}                         # 按彩种模式独立的数据集缓存
_BUILD_CACHE = {}                              # build 结果缓存（key 含 mode）
_EVAL_CACHE = {}                               # evaluate 结果缓存（key 含 mode）
_CACHE_LOCK = threading.Lock()
_CACHE_MAX = 128                               # 双模式上限


def _ds_key(mode=None):
    """数据集签名（mode+路径+mtime_ns+size）。文件变了就自动失效。"""
    m = _cur_mode(mode)
    path = _dataset_path(m)
    try:
        st = os.stat(path)
        return (m, path, getattr(st, "st_mtime_ns", st.st_mtime), st.st_size)
    except Exception:
        return None


def _cache_put(box, key, val):
    """写缓存；超出上限时丢掉最早一半。"""
    try:
        with _CACHE_LOCK:
            box[key] = val
            if len(box) > _CACHE_MAX:
                for k in list(box.keys())[: _CACHE_MAX // 2]:
                    box.pop(k, None)
    except Exception:
        pass


def _rand_pool():
    try:
        import random_algo_pool as _rp
        return _rp
    except Exception:
        return None


def is_pool_algo(algo_key):
    rp = _rand_pool()
    return bool(rp and rp.is_pool_algo(algo_key))


def pool_algo_name(algo_key):
    rp = _rand_pool()
    if rp:
        sp = rp.spec_of(algo_key)
        if sp:
            return sp[1]
    return None


def cache_clear(mode=None):
    """清空缓存（上游数据修正后可手动调用）。mode=None 清空全部。"""
    rp = _rand_pool()
    if rp:
        try:
            rp.clear_cache(mode)
        except Exception:
            pass
    with _CACHE_LOCK:
        if mode is None:
            _BUILD_CACHE.clear()
            _EVAL_CACHE.clear()
            try:
                _FLAG_CACHE.clear()
                _FLAG_INDEX_BY_MODE.clear()
            except Exception:
                pass
            _DS_CACHE_BY_MODE.clear()
        else:
            m = _cur_mode(mode)
            for k in [k for k in _BUILD_CACHE if isinstance(k, tuple) and k and k[0] == m]:
                _BUILD_CACHE.pop(k, None)
            for k in [k for k in _EVAL_CACHE if isinstance(k, tuple) and k and k[0] == m]:
                _EVAL_CACHE.pop(k, None)
            try:
                for k in [k for k in _FLAG_CACHE if isinstance(k, tuple) and k and k[0] == m]:
                    _FLAG_CACHE.pop(k, None)
                _FLAG_INDEX_BY_MODE.pop(m, None)
            except Exception:
                pass
            _DS_CACHE_BY_MODE.pop(m, None)


def cache_stats(mode=None):
    with _CACHE_LOCK:
        m = _cur_mode(mode)
        slot = _DS_CACHE_BY_MODE.get(m) or {}
        return {"mode": m, "build": len(_BUILD_CACHE), "evaluate": len(_EVAL_CACHE),
                "ds_key": str(slot.get("key"))}


def prewarm(mode=None):
    """【mk102】后台预热：把「全量算法」的当期结果先算好（按模式隔离）。"""
    try:
        t0 = time.time()
        if mode is not None:
            try:
                import user_ctx as _uc
                prev = _uc.get_mode()
                _uc.set_mode(mode)
                try:
                    build()
                finally:
                    _uc.set_mode(prev)
            except Exception:
                build()
        else:
            build()
        return {"ok": True, "mode": _cur_mode(mode), "cost": round(time.time() - t0, 3),
                "stats": cache_stats(mode)}
    except Exception as e:
        return {"ok": False, "err": str(e)}

# (position, label, series, 杀几个数字, 适用球)
KILL_POSITIONS = []
for _n in range(1, 6):
    KILL_POSITIONS.append(("a_kill_%d" % _n, "A球杀%d码" % _n, "a_kill", _n, ("a",)))
    KILL_POSITIONS.append(("b_kill_%d" % _n, "B球杀%d码" % _n, "b_kill", _n, ("b",)))
    KILL_POSITIONS.append(("c_kill_%d" % _n, "C球杀%d码" % _n, "c_kill", _n, ("c",)))
KILL_POSITIONS.append(("combo_kill_1", "组合杀1码", "combo_kill", 1, ("a", "b", "c")))
KILL_POSITIONS.append(("combo_kill_2", "组合杀2码", "combo_kill", 2, ("a", "b", "c")))

SERIES_LABEL = {"a_kill": "A球杀码", "b_kill": "B球杀码", "c_kill": "C球杀码",
                "combo_kill": "组合杀码"}
# ---------------------------------------------------------------------------
# 【杀组】和值形态层：杀大/杀小、杀单/杀双、杀组合(大单/大双/小单/小双)、
# 杀龙/杀虎、杀边/杀中。每期用近窗统计确定性判定杀哪一组（同期固定、每期变）。
# spec 直接给出"杀组之外"的下注项，可被自定义玩法直接引用。
# ---------------------------------------------------------------------------
GROUP_DEFS = [
    # (position, label, series(维度键), 候选组, 下注kind)
    ("group_combo", "杀组合", "group_combo", ("大单", "大双", "小单", "小双"), "combo"),
    # 【mk121】新增「杀两组」：一次杀掉 2 个组合形态（如 杀大单+小双 / 杀大单+小单），
    # 下注剩余 2 个组合。候选组与 group_combo 相同，靠 GROUP_KILL_N 决定杀几个。
    ("group_combo2", "杀两组", "group_combo2", ("大单", "大双", "小单", "小双"), "combo"),
]
GROUP_CANDS = {d[2]: d[3] for d in GROUP_DEFS}
# 【mk121】每个杀组维度一次杀几个组（缺省 1）
GROUP_KILL_N = {"group_combo2": 2}
SERIES_LABEL.update({"group_bs": "杀大小", "group_oe": "杀单双", "group_combo": "杀组合",
                     "group_combo2": "杀两组",
                     "group_lh": "杀龙虎", "group_edge": "杀边中"})
# 杀组 -> 下注组（杀掉的组之外）
GROUP_BETS = {
    "大": ["小"], "小": ["大"], "单": ["双"], "双": ["单"],
    "大单": ["大双", "小单", "小双"], "大双": ["大单", "小单", "小双"],
    "小单": ["大单", "大双", "小双"], "小双": ["大单", "大双", "小单"],
    "龙": ["虎"], "虎": ["龙"], "边": ["中"], "中": ["边"],
}
GROUP_ALGOS = [
    ("random", "随机杀组"),
    ("cold",   "冷组回杀"),
    ("flip",   "反转追杀"),
    # 【mk121】新增通用杀组算法
]
# ---------------------------------------------------------------------------
# 【TG 算法导入】从用户提供的 TG 算法 HTML 中提取、并逐期比对确认可复现的杀组算法。
#   - 原算法（杀组预测.html / 李商隐三套算法.html）用 JS 编写；
#     这里按相同公式在 Python 侧实现，输出「杀掉的和值形态」。
#   - 公式只使用最近三期的 a/b/c 球与和值 s，不含期号种子/随机数，
#     因此逐期结果是确定且可回测的（与 JS 原算法 100% 一致）。
#   - 维度：tg_sz2 → 大小；tg_sz3/4/5/lsy → 组合。
# ---------------------------------------------------------------------------
_TG_DIM = {
    "tg_sz2": "group_bs",
    "tg_sz3": "group_combo",
    "tg_sz4": "group_combo",
    "tg_sz5": "group_combo",
    "tg_lsy": "group_combo",
    # 【小盾】梭哈双杀：一次杀 2 个组合形态、下剩余 2 组 → 与 group_combo2 语义一致
    "xd_shaha": "group_combo2",
    # 【秋刀鱼】动态π：杀 1 个组合形态、下剩余 3 组 → group_combo 语义
    #   （原版命中口径「开奖类型 != 杀组 即命中」与该维度回测口径等价）
    "qdy_pi": "group_combo",
    # 【江萬·连除π】首尾对组精准版：上一期开奖连除π → 下一期杀一组组合
    "jm_pi": "group_combo",
    # 【JW·π衰减】三骰和 + 和值×π，放大后连除π至≤27，取整判杀组
    "jw_pi": "group_combo",
    # 【JW·π衰减·跨期版】a1+b2+c3（跨三期取位）+ 和值×π，连除π至≤27
    "jw_pi2": "group_combo",
    # 【衍生族】由小盾/秋刀鱼两母算法衍生，全部确定性、可逐期回测
    "xd_pi":     "group_combo2",   # 小盾三票框架 × π双候选（换球票→π票）
    "xd_deep":   "group_combo2",   # 换球深挖：近3个同4y参考期逐个换球投票
    "xd_flip":   "group_combo2",   # 换球推荐取对立组（反转追杀）再三票
    "xdqy_mix":  "group_combo2",   # 盾鱼融合：换球2票+π2票+冷热+趋势 六票
    "qdy_pi2":   "group_combo",    # πⅡ：base 改用和值比值
    "qdy_pi_bs": "group_bs",       # π投影大小：fs/ls 只取大小，杀1个大小组
    "qdy_pi_oe": "group_oe",       # π投影单双：fs/ls 只取单双，杀1个单双组
    # 【衍生族·第二批】小盾三票框架投影到各维度 + π 变体扩展
    "xd_one":    "group_combo",    # 小盾精简：三票取票王杀1组，下3组
    "xd_bs":     "group_bs",       # 小盾三票投影大小，杀1个大小组
    "xd_oe":     "group_oe",       # 小盾三票投影单双，杀1个单双组
    "xdqy_one":  "group_combo",    # 盾鱼融合六票取票王杀1组
    "qdy_pi_c2": "group_combo2",   # π双杀：π双候选全杀，下剩余2组
    "qdy_pi_3r": "group_combo",    # 三比深π：近3次转移比值几何平均×π
}
_TG_ALGOS = [
    ("tg_sz3", "TG·三和加中球"),
    ("tg_sz4", "TG·中前和尾"),
    ("tg_sz5", "TG·前和加中尾"),
    ("tg_lsy", "TG·李商隐K值"),
    ("xd_shaha", "小盾·梭哈双杀"),
    ("qdy_pi", "秋刀鱼·动态π"),
    ("jm_pi", "江萬·连除π"),
    ("jw_pi", "JW·π衰减"),
    ("jw_pi2", "JW·π衰减·跨期版"),
    ("qdy_pi2", "秋刀鱼·动态πⅡ"),
    ("xd_one", "小盾·精简杀一组"),
    ("xdqy_one", "盾鱼·融合杀一组"),
    ("qdy_pi_3r", "秋刀鱼·三比深π"),
]
GROUP_ALGOS += _TG_ALGOS
_AUTO_GROUP_ALGOS = tuple(GROUP_ALGOS)
MANUAL_GROUP_ALGOS = frozenset(_added_groups.PRIORITY)
GROUP_ALGOS += list(_added_groups.ALGORITHMS)
_TG_DIM.update(dict.fromkeys(MANUAL_GROUP_ALGOS, "group_combo"))
_OPP_TYPE = {"小单": "大双", "小双": "大单", "大单": "小双", "大双": "小单"}
def _tg_type(v):
    """和值 -> 形态（小/大 + 单/双）。"""
    v = int(v) % 28
    return ("小" if v < 14 else "大") + ("单" if v % 2 else "双")

# ---------------------------------------------------------------------------
# 【江萬·连除π】按用户提供脚本实现：上一期三数和值 ×π×e 后连除π 至 ≤27，
# 取整数位与小数位按规则相加，再以「首数形态 / 总和形态」查表得到杀组。
# 输出与本地杀组口径一致（group_combo 的四个组合之一）。
# ---------------------------------------------------------------------------
_JM_PI = math.pi
_JM_E = math.e
_JM_KILL_MAP = {"大双": "小单", "小单": "大双", "大单": "小双", "小双": "大单"}


def _jm_type(v):
    return ("小" if v < 14 else "大") + ("双" if v % 2 == 0 else "单")


def _jm_pi_calc(a, b, c):
    """返回 (杀值, 说明)。a/b/c 为该位点数；用三数和值参与运算。"""
    he = a + b + c
    abc = a * 100 + b * 10 + c
    if abc == 0:
        return "大单", "0+0+0 固定杀大单"
    step = (abc * (he * _JM_PI) * (abc * _JM_E)) / 27.0
    guard = 0
    while step > 27 and guard < 40:
        step /= _JM_PI
        guard += 1
    txt = "%.10f" % step
    ip, dp = txt.split(".")[0], txt.split(".")[1]
    if len(ip) == 1:
        first = int(ip)
        n = first + int(dp[0]) + int(dp[1])
        calc = "%d+%s+%s=%d" % (first, dp[0], dp[1], n)
    else:
        first = int(ip[0])
        n = int(ip[0]) + int(ip[1]) + int(dp[0])
        calc = "%s+%s+%s=%d" % (ip[0], ip[1], dp[0], n)
        if n > 27:
            n = int(ip)
            calc = "超过27直接用%s" % ip
    t1, t2 = _jm_type(first), _jm_type(n)
    if t1 == "小单" and t2 == "大双":
        kill = "小双"
    elif t1 == "小双" and t2 == "大单":
        kill = "小单"
    else:
        kill = _JM_KILL_MAP.get(t2, "小单")
    if kill not in ("大单", "大双", "小单", "小双"):
        kill = "小单"
    return kill, "连除π %s → 首%s/和%s 杀%s" % (calc, t1, t2, kill)


def _jm_pi_kill(rows, gi):
    """用第 gi-1 期（上一期）的开奖结果，预测第 gi 期杀组。"""
    if gi < 1 or gi > len(rows):
        return None, ""
    try:
        r = rows[gi - 1]
        a, b, c = int(r["a"]), int(r["b"]), int(r["c"])
    except Exception:
        return None, ""
    return _jm_pi_calc(a, b, c)

# ---------------------------------------------------------------------------
# 【JW·π衰减】作者 JW
#   用户原式：(a + b + c + 和值×π) × 7.30548851 → 连除 π 直到 ≤27 → 取整 → 判杀组
#   结构性说明：a + b + c 恒等于和值 d，故 (a+b+c+dπ) = d(1+π)，
#   实际是把「上一期三数和值」经 π 衰减后映射到 0~27 的一个和值，据此判形态。
#   已用 1000 种骰子组合与作者原式逐条比对：0 处不一致。
# ---------------------------------------------------------------------------
_JW_PI = 3.14159265358979
_JW_K = 7.30548851


def _jw_pi_calc(a, b, c):
    """返回 (要杀掉的组合形态, 说明)。a/b/c 为三位骰子点数。"""
    he = a + b + c
    v = (a + b + c + he * _JW_PI) * _JW_K
    guard = 0
    while v > 27 and guard < 40:
        v /= _JW_PI
        guard += 1
    iv = int(v)
    if iv > 27:
        iv = 27
    group = _tg_type(iv)
    # 杀组：把预测出来的形态作为「杀掉」的组（下注剩下的 3 组）
    return group, "π衰减 %.4f → %d → 杀%s" % (v, iv, group)


def _jw_pi_kill(rows, gi):
    """用第 gi-1 期（上一期）开奖，预测第 gi 期要杀的组合。"""
    if gi < 1 or gi > len(rows):
        return None, ""
    try:
        r = rows[gi - 1]
        a, b, c = int(r["a"]), int(r["b"]), int(r["c"])
    except Exception:
        return None, ""
    return _jw_pi_calc(a, b, c)


# ---------------------------------------------------------------------------
# 【JW·π衰减·跨期版】作者 JW
#   公式：(a1 + b2 + c3 + 最新开奖值×π) × 7.30548851 → 连除 π 至 ≤27 → 取整 → 判杀组
#   取位：a1=上期首位、b2=上上期次位、c3=上上上期第三位、和值=上期和值
#   已用作者样例 3496042/3496041/3496040 逐位验算，结果完全一致（杀小双）。
# ---------------------------------------------------------------------------
def _jw_pi2_calc(a1, b2, c3, he1):
    """返回 (要杀掉的组合形态, 说明)。

    a1  : 上期首位（第 1 个骰子）
    b2  : 上上期次位（第 2 个骰子）
    c3  : 上上上期第三位（第 3 个骰子）
    he1 : 上期和值
    """
    v = (a1 + b2 + c3 + he1 * _JW_PI) * _JW_K
    guard = 0
    while v > 27 and guard < 40:
        v /= _JW_PI
        guard += 1
    iv = int(v)
    if iv > 27:
        iv = 27
    group = _tg_type(iv)
    return group, "跨期π衰减 %.4f → %d → 杀%s" % (v, iv, group)


def _jw_pi2_kill(rows, gi):
    """用 gi-1 / gi-2 / gi-3 三期开奖，预测第 gi 期要杀的组合。

    rows 按时间从新到旧排列（rows[0] 最新）。
    gi 是「要预测的那一期」在 rows 里的位置，所以：
        rows[gi-1] = 上期
        rows[gi-2] = 上上期
        rows[gi-3] = 上上上期
    """
    if gi < 3 or gi > len(rows):
        return None, ""
    try:
        r1 = rows[gi - 1]      # 上期
        r2 = rows[gi - 2]      # 上上期
        r3 = rows[gi - 3]      # 上上上期
        a1 = int(r1["a"])
        # 数据行字段是 s（和值），不是 he；兼容两种写法
        he1 = int(r1.get("s", r1.get("he", 0)))
        b2 = int(r2["b"])
        c3 = int(r3["c"])
    except Exception:
        return None, ""
    return _jw_pi2_calc(a1, b2, c3, he1)


def _tg_kill_uncached(algo_key, rows, gi):
    """TG 算法：直接算出本期要杀的形态。返回 (杀掉组, 说明)；数据不足返回 (None, '')."""
    if gi < 3:
        return None, ""
    if algo_key == "jm_pi":
        return _jm_pi_kill(rows, gi)
    if algo_key == "jw_pi":
        return _jw_pi_kill(rows, gi)
    if algo_key == "jw_pi2":
        return _jw_pi2_kill(rows, gi)
    if algo_key == "xd_shaha":
        return _xd_shaha_kill(rows, gi)
    if algo_key == "qdy_pi":
        return _qdy_pi_kill(rows, gi)
    if algo_key == "xd_pi":
        return _xd_pi_kill(rows, gi)
    if algo_key == "xd_deep":
        return _xd_deep_kill(rows, gi)
    if algo_key == "xd_flip":
        return _xd_flip_kill(rows, gi)
    if algo_key == "xdqy_mix":
        return _xdqy_mix_kill(rows, gi)
    if algo_key == "qdy_pi2":
        return _qdy_pi2_kill(rows, gi)
    if algo_key == "qdy_pi_bs":
        return _qdy_pi_bs_kill(rows, gi)
    if algo_key == "qdy_pi_oe":
        return _qdy_pi_oe_kill(rows, gi)
    if algo_key == "xd_one":
        return _xd_one_kill(rows, gi)
    if algo_key == "xd_bs":
        return _xd_bs_kill(rows, gi)
    if algo_key == "xd_oe":
        return _xd_oe_kill(rows, gi)
    if algo_key == "xdqy_one":
        return _xdqy_one_kill(rows, gi)
    if algo_key == "qdy_pi_c2":
        return _qdy_pi_c2_kill(rows, gi)
    if algo_key == "qdy_pi_3r":
        return _qdy_pi_3r_kill(rows, gi)
    def gf(r, k):
        try:
            return int(r.get(k) or 0)
        except Exception:
            return 0
    r1, r2, r3 = rows[gi - 1], rows[gi - 2], rows[gi - 3]
    s1, s2, s3 = gf(r1, "s"), gf(r2, "s"), gf(r3, "s")
    b1, c1, c2, b2 = gf(r1, "b"), gf(r1, "c"), gf(r2, "c"), gf(r2, "b")
    if algo_key == "tg_sz2":
        v = ((2 * s1) % 10 + (2 * s2) % 10 + (2 * s3) % 10) % 28
        t = _tg_type(v)
        return ("小" if t.startswith("大") else "大"), "三期和值×2取尾(杀组预测)"
    if algo_key == "tg_sz3":
        v = (s1 + s2 + s3 + b2) % 27 or 27
        return _OPP_TYPE[_tg_type(v)], "三期和值+上期中球(杀组预测)"
    if algo_key == "tg_sz4":
        v = (b2 + s2 + c1) % 28 or 27
        return _tg_type(v), "上期中球+上期和值+本期C球(杀组预测)"
    if algo_key == "tg_sz5":
        v = (b2 + s1 + c2) % 27 or 27
        return _tg_type(v), "上期中球+本期和值+上期C球(杀组预测)"
    if algo_key == "tg_lsy":
        v = ((s1 % 10) + b1 + (s2 % 10) + 8) * 2
        while v > 27:
            v -= 27
        if v <= 0:
            v = 27
        return _tg_type(v), "K值杀组(李商隐三套算法)"
    return None, ""
# ---------------------------------------------------------------------------
# 【小盾·梭哈双杀】移植自「小盾极致梭哈版」并做完美化修正：
#   换球算法(同4y参考期交叉换球) + 冷热统计杀 + 趋势转移杀 → 三票合一取前 2 组杀，
#   下剩余 2 组。维度映射 group_combo2（杀两组）。
#   修正1：原版 trend_kill 构造转移键时把同一期重复 order 次
#          （`tuple(history[i-order]['type'] for _ in range(order))`），
#          本实现改为真正的最近 order 期滑动窗口（标准马尔可夫链）。
#   修正2：原版 probs.get 写法已按注释修复，此处用 probs[g] 直取。
#   全部输入只用 gi 期之前的历史，无未来函数，可逐期回测。
# ---------------------------------------------------------------------------
XD_GROUPS = ("大单", "大双", "小单", "小双")


def _xd_hist_uncached(rows, gi):
    """把数据集 rows[0:gi] 转成小盾格式历史 [{period, nums, sum, type}]。"""
    hist = []
    for r in rows[:gi]:
        try:
            a, b, c = int(r["a"]), int(r["b"]), int(r["c"])
        except Exception:
            continue
        s = a + b + c
        hist.append({"period": str(r.get("issue", "")), "nums": [a, b, c],
                     "sum": s, "type": _tg_type(s)})
    return hist


def _xd_ball_by_3y(nums, y3):
    """0=最小 1=中 2=最大"""
    return sorted(nums)[y3]


def _xd_other_balls(nums, y3):
    lo, mid, hi = sorted(nums)
    if y3 == 0:
        return hi, mid
    if y3 == 1:
        return hi, lo
    return mid, lo


def _xd_predict_double(history):
    """换球算法：向上找同 (和值%4) 的参考期，交叉换球得两个候选和值形态。"""
    if len(history) < 2:
        return [], []
    cur = history[-1]
    c4, c3 = cur["sum"] % 4, cur["sum"] % 3
    ref = None
    for i in range(len(history) - 2, -1, -1):
        if history[i]["sum"] % 4 == c4:
            ref = history[i]
            break
    if ref is None:
        return [], []
    r3 = ref["sum"] % 3
    cur_pick = _xd_ball_by_3y(cur["nums"], c3)
    cur_o1, cur_o2 = _xd_other_balls(cur["nums"], c3)
    ref_pick = _xd_ball_by_3y(ref["nums"], r3)
    ref_o1, ref_o2 = _xd_other_balls(ref["nums"], r3)
    sums = [min(27, max(0, ref_pick + cur_o1 + cur_o2)),
            min(27, max(0, cur_pick + ref_o1 + ref_o2))]
    types = [_tg_type(v) for v in sums]
    if types[0] == types[1]:
        other = {"小双": "小单", "小单": "小双",
                 "大双": "大单", "大单": "大双"}[types[0]]
        return [types[0], other], sums
    return types, sums


def _xd_hotcold_kill(history, lookback=50):
    """冷热统计杀：近50期出现次数最少的组（并列看全史更冷者）。"""
    if len(history) < 10:
        return None
    cnt = Counter(r["type"] for r in history[-lookback:])
    if not cnt:
        return None
    mn = min(cnt.values())
    coldest = [g for g, c in cnt.items() if c == mn]
    if len(coldest) == 1:
        return coldest[0]
    total = Counter(r["type"] for r in history)
    return min(coldest, key=lambda g: total.get(g, 0))


def _xd_trend_kill(history, order=3):
    """趋势转移杀：3阶马尔可夫，上一形态序列后继概率最低的形态杀掉。"""
    n = len(history)
    if n < order + 1:
        return None
    if order == 3:
        t0 = history[n - 3]["type"]
        t1 = history[n - 2]["type"]
        t2 = history[n - 1]["type"]
        cnt = {}
        hit = 0
        for i in range(3, n):
            if (history[i - 3]["type"] == t0
                    and history[i - 2]["type"] == t1
                    and history[i - 1]["type"] == t2):
                nxt = history[i]["type"]
                cnt[nxt] = cnt.get(nxt, 0) + 1
                hit += 1
        if hit == 0:
            return None
        total = hit + 4
        probs = {g: (cnt.get(g, 0) + 1) / total for g in XD_GROUPS}
        return min(probs, key=lambda g: probs[g])
    last = tuple(history[j]["type"] for j in range(n - order, n))
    cnt = {}
    hit = 0
    for i in range(order, n):
        if tuple(history[j]["type"] for j in range(i - order, i)) == last:
            nxt = history[i]["type"]
            cnt[nxt] = cnt.get(nxt, 0) + 1
            hit += 1
    if hit == 0:
        return None
    total = hit + 4
    probs = {g: (cnt.get(g, 0) + 1) / total for g in XD_GROUPS}
    return min(probs, key=lambda g: probs[g])


def _xd_shaha_kill(rows, gi):
    """小盾·梭哈双杀主入口：返回 (杀组串 '大单+小双', 说明)。"""
    hist = _xd_hist(rows, gi)
    if len(hist) < 10:
        return None, ""
    votes = Counter()
    parts = []
    dbl, _sums = _xd_predict_double(hist)
    for g in dbl:
        if g in XD_GROUPS:
            votes[g] += 1
    if dbl:
        parts.append("换球杀" + "/".join(dbl))
    g1 = _xd_hotcold_kill(hist)
    if g1:
        votes[g1] += 1
        parts.append("冷热杀" + g1)
    g2 = _xd_trend_kill(hist)
    if g2:
        votes[g2] += 1
        parts.append("趋势杀" + g2)
    if not votes:
        return None, ""
    killed = _xd_top2(votes)
    return "+".join(killed), "小盾三票(" + " ".join(parts) + ")"


def _xd_top2(votes):
    """票选前2杀；同票按固定形态序，保证同期确定性。"""
    idx = {g: i for i, g in enumerate(XD_GROUPS)}
    order = sorted(votes, key=lambda g: (-votes[g], idx.get(g, 9)))
    return sorted(order[:2], key=lambda g: idx.get(g, 9))


def _xd_deep_swap_votes(hist):
    """深域换球：向上找最近 3 个同 (和值%4) 参考期，逐个交叉换球得形态票。"""
    votes = Counter()
    parts = []
    if len(hist) < 2:
        return votes, parts
    cur = hist[-1]
    c4, c3 = cur["sum"] % 4, cur["sum"] % 3
    refs = []
    for i in range(len(hist) - 2, -1, -1):
        if hist[i]["sum"] % 4 == c4:
            refs.append(hist[i])
            if len(refs) >= 3:
                break
    for ref in refs:
        r3 = ref["sum"] % 3
        cur_pick = _xd_ball_by_3y(cur["nums"], c3)
        cur_o1, cur_o2 = _xd_other_balls(cur["nums"], c3)
        ref_pick = _xd_ball_by_3y(ref["nums"], r3)
        ref_o1, ref_o2 = _xd_other_balls(ref["nums"], r3)
        sums = [min(27, max(0, ref_pick + cur_o1 + cur_o2)),
                min(27, max(0, cur_pick + ref_o1 + ref_o2))]
        types = [_tg_type(v) for v in sums]
        if types[0] == types[1]:
            other = {"小双": "小单", "小单": "小双",
                     "大双": "大单", "大单": "大双"}[types[0]]
            votes[types[0]] += 1
            votes[other] += 1
        else:
            for t in types:
                votes[t] += 1
        parts.append("换@%s" % str(ref.get("period", ""))[-4:])
    return votes, parts


def _xd_pi_kill(rows, gi):
    """小盾·π梭哈双杀（衍生）：小盾三票框架，换球票替换为 π 双候选。"""
    hist = _xd_hist(rows, gi)
    if len(hist) < 10:
        return None, ""
    votes = Counter()
    parts = []
    core = _qdy_pi_core(rows, gi, use_sum=False)
    if core:
        _d, _f, _l, ga, gb = core
        votes[ga] += 1
        votes[gb] += 1
        parts.append("π%s/%s" % (ga, gb))
    g1 = _xd_hotcold_kill(hist)
    if g1:
        votes[g1] += 1
        parts.append("冷热杀" + g1)
    g2 = _xd_trend_kill(hist)
    if g2:
        votes[g2] += 1
        parts.append("趋势杀" + g2)
    if not votes:
        return None, ""
    killed = _xd_top2(votes)
    return "+".join(killed), "小盾π三票(" + " ".join(parts) + ")"


def _xd_deep_kill(rows, gi):
    """小盾·深域双杀（衍生）：近3个同4y参考期换球投票 + 冷热30 + 趋势4阶。"""
    hist = _xd_hist(rows, gi)
    if len(hist) < 10:
        return None, ""
    votes, parts = _xd_deep_swap_votes(hist)
    g1 = _xd_hotcold_kill(hist, lookback=30)
    if g1:
        votes[g1] += 1
        parts.append("冷热30杀" + g1)
    g2 = _xd_trend_kill(hist, order=4)
    if g2:
        votes[g2] += 1
        parts.append("趋势4杀" + g2)
    if not votes:
        return None, ""
    killed = _xd_top2(votes)
    return "+".join(killed), "小盾深域(" + " ".join(parts) + ")"


def _xd_flip_kill(rows, gi):
    """小盾·反转双杀（衍生）：换球推荐取对立组参与投票（反转追杀），+冷热+趋势。"""
    hist = _xd_hist(rows, gi)
    if len(hist) < 10:
        return None, ""
    votes = Counter()
    parts = []
    dbl, _sums = _xd_predict_double(hist)
    opps = [_OPP_TYPE.get(g, g) for g in dbl if g in XD_GROUPS]
    for g in opps:
        votes[g] += 1
    if opps:
        parts.append("换球反转杀" + "/".join(opps))
    g1 = _xd_hotcold_kill(hist)
    if g1:
        votes[g1] += 1
        parts.append("冷热杀" + g1)
    g2 = _xd_trend_kill(hist)
    if g2:
        votes[g2] += 1
        parts.append("趋势杀" + g2)
    if not votes:
        return None, ""
    killed = _xd_top2(votes)
    return "+".join(killed), "小盾反转(" + " ".join(parts) + ")"


def _xdqy_mix_kill(rows, gi):
    """盾鱼·融合双杀（衍生）：换球2票+π2票+冷热1票+趋势1票，取前2杀。"""
    hist = _xd_hist(rows, gi)
    if len(hist) < 10:
        return None, ""
    votes = Counter()
    parts = []
    dbl, _sums = _xd_predict_double(hist)
    for g in dbl:
        if g in XD_GROUPS:
            votes[g] += 1
    if dbl:
        parts.append("换球" + "/".join(dbl))
    core = _qdy_pi_core(rows, gi, use_sum=False)
    if core:
        _d, _f, _l, ga, gb = core
        votes[ga] += 1
        votes[gb] += 1
        parts.append("π%s/%s" % (ga, gb))
    g1 = _xd_hotcold_kill(hist)
    if g1:
        votes[g1] += 1
        parts.append("冷热杀" + g1)
    g2 = _xd_trend_kill(hist)
    if g2:
        votes[g2] += 1
        parts.append("趋势杀" + g2)
    if not votes:
        return None, ""
    killed = _xd_top2(votes)
    return "+".join(killed), "盾鱼融合(" + " ".join(parts) + ")"


# ---------------------------------------------------------------------------
# 【衍生族·第二批】小盾三票框架投影到各下注维度：
#   杀一组：三票只取票王（1 组），下剩余 3 组；
#   杀大小/杀单双：把三票的形态组投影到大小/单双子维度后累加，杀投影票王。
#   全部复用母算法组件（换球/冷热/趋势/π），确定性、可逐期回测。
# ---------------------------------------------------------------------------
_XD_BS_ORDER = ("大", "小")
_XD_OE_ORDER = ("单", "双")


def _xd_three_votes(hist, rows, gi):
    """小盾标准三票：换球+冷热+趋势。返回 (votes, parts)。"""
    votes = Counter()
    parts = []
    dbl, _s = _xd_predict_double(hist)
    for g in dbl:
        if g in XD_GROUPS:
            votes[g] += 1
    if dbl:
        parts.append("换球杀" + "/".join(dbl))
    g1 = _xd_hotcold_kill(hist)
    if g1:
        votes[g1] += 1
        parts.append("冷热杀" + g1)
    g2 = _xd_trend_kill(hist)
    if g2:
        votes[g2] += 1
        parts.append("趋势杀" + g2)
    return votes, parts


def _xd_six_votes(hist, rows, gi):
    """盾鱼融合六票：换球2+π2+冷热+趋势。返回 (votes, parts)。"""
    votes = Counter()
    parts = []
    dbl, _s = _xd_predict_double(hist)
    for g in dbl:
        if g in XD_GROUPS:
            votes[g] += 1
    if dbl:
        parts.append("换球" + "/".join(dbl))
    core = _qdy_pi_core(rows, gi, use_sum=False)
    if core:
        _d, _f, _l, ga, gb = core
        votes[ga] += 1
        votes[gb] += 1
        parts.append("π%s/%s" % (ga, gb))
    g1 = _xd_hotcold_kill(hist)
    if g1:
        votes[g1] += 1
        parts.append("冷热杀" + g1)
    g2 = _xd_trend_kill(hist)
    if g2:
        votes[g2] += 1
        parts.append("趋势杀" + g2)
    return votes, parts


def _xd_pick_one(votes, order):
    """票选第 1 名；同票按给定固定序取先者（确定性）。"""
    mx = max(votes.values())
    for g in order:
        if votes.get(g, 0) == mx:
            return g
    return None


def _xd_one_kill(rows, gi):
    """小盾·精简杀一组（衍生）：三票取票王杀 1 个组合组，下 3 组。"""
    hist = _xd_hist(rows, gi)
    if len(hist) < 10:
        return None, ""
    votes, parts = _xd_three_votes(hist, rows, gi)
    if not votes:
        return None, ""
    kill = _xd_pick_one(votes, XD_GROUPS)
    return kill, "小盾杀一组(" + " ".join(parts) + ")"


def _xd_proj_kill(rows, gi, proj, order, dim_name):
    """小盾三票投影子维度杀组通用入口。"""
    hist = _xd_hist(rows, gi)
    if len(hist) < 10:
        return None, ""
    votes, parts = _xd_three_votes(hist, rows, gi)
    if not votes:
        return None, ""
    pv = Counter()
    for g, w in votes.items():
        pv[proj(g)] += w
    kill = _xd_pick_one(pv, order)
    return kill, "小盾投影杀%s(%s)" % (dim_name, " ".join(parts))


def _xd_bs_kill(rows, gi):
    """小盾·投影杀大小（衍生）：三票投影大小，杀 1 个大小组。"""
    return _xd_proj_kill(rows, gi, lambda t: t[0], _XD_BS_ORDER, "大小")


def _xd_oe_kill(rows, gi):
    """小盾·投影杀单双（衍生）：三票投影单双，杀 1 个单双组。"""
    return _xd_proj_kill(rows, gi, lambda t: t[1], _XD_OE_ORDER, "单双")


def _xdqy_one_kill(rows, gi):
    """盾鱼·融合杀一组（衍生）：六票取票王杀 1 个组合组，下 3 组。"""
    hist = _xd_hist(rows, gi)
    if len(hist) < 10:
        return None, ""
    votes, parts = _xd_six_votes(hist, rows, gi)
    if not votes:
        return None, ""
    kill = _xd_pick_one(votes, XD_GROUPS)
    return kill, "盾鱼杀一组(" + " ".join(parts) + ")"


# ---------------------------------------------------------------------------
# 【秋刀鱼·动态π】移植自「秋刀鱼公益杀组」动态π算法版：
#   末两期号码拼值比值 × π 再乘比值，取小数前 6 位；前3位/后3位数字和各映射
#   一个形态组（两候选组）；近10期最冷组（并列按固定循环序取后者）参与杀组，
#   否则两候选中杀近10期出现次数更少者；推荐下注2组按原版 next_in_cycle +
#   fix_combo 兜底逻辑生成，写入卡片说明。
#   命中口径与 group_combo 回测口径等价（开奖组 != 杀组即赢），无未来函数。
#   说明：原版返回结构里的 confidence（85+当前毫秒%10）为时间随机数、与预测
#   无关且不可复现，移植时舍弃；其余公式逐位保留（含 .10f 取小数位写法）。
# ---------------------------------------------------------------------------
_QDY_PI = 3.14159265
_QDY_CYCLE = ("小单", "小双", "大双", "大单")
_QDY_CONFLICT = {"大单": "大双", "大双": "大单", "小单": "小双", "小双": "小单"}
_QDY_ALL = ("小单", "小双", "大单", "大双")


def _qdy_weak_group(recent):
    """近10期最冷组；并列按固定循环序取后者（与原版一致）。"""
    cnt = Counter(recent)
    min_f = min(cnt.get(g, 0) for g in _QDY_CYCLE)
    cands = [g for g in _QDY_CYCLE if cnt.get(g, 0) == min_f]
    if len(cands) > 1:
        cands.sort(key=lambda g: _QDY_CYCLE.index(g))
        return cands[-1]
    return cands[0]


def _qdy_next_in_cycle(group):
    i = _QDY_CYCLE.index(group)
    return _QDY_CYCLE[(i + 1) % 4]


def _qdy_fix_combo(combo, kill):
    """原版 fix_combo 逐行移植：把推荐修正为 2 个 != 杀组的下注组。"""
    combo = list(dict.fromkeys(combo))
    if len(combo) == 1:
        kill_size = "大" if kill in ("大单", "大双") else "小"
        combo = ["小单", "小双"] if kill_size == "大" else ["大单", "大双"]
    else:
        combo = [_QDY_CONFLICT[g] if g == kill else g for g in combo]
    combo = list(dict.fromkeys(combo))
    if len(combo) == 1:
        partner = _QDY_CONFLICT.get(combo[0])
        if partner and partner != kill and partner not in combo:
            combo.append(partner)
        else:
            for g in _QDY_ALL:
                if g != combo[0] and g != kill and g not in combo:
                    combo.append(g)
                    break
    final = []
    for g in combo:
        if g == kill:
            g = _QDY_CONFLICT[g]
        if g not in final and g != kill:
            final.append(g)
    if len(final) < 2:
        for g in _QDY_ALL:
            if g != kill and g not in final:
                final.append(g)
            if len(final) >= 2:
                break
    return final[:2]


def _qdy_pi_core(rows, gi, use_sum=False):
    """π 核心：末两期比值 × π 再乘比值 → 小数前6位 → (dec, fs, ls, ga, gb)。
    use_sum=False：号码拼值比值（原版）；use_sum=True：和值比值（衍生πⅡ）。
    数据不足/异常返回 None。"""
    if gi < 12:
        return None
    try:
        prev, curr = rows[gi - 2], rows[gi - 1]
        if use_sum:
            pv = _row_sum(prev)
            cv = _row_sum(curr)
            if pv is None or cv is None:
                return None
        else:
            pv = int(prev["a"]) * 100 + int(prev["b"]) * 10 + int(prev["c"])
            cv = int(curr["a"]) * 100 + int(curr["b"]) * 10 + int(curr["c"])
    except Exception:
        return None
    base = 1.0 if pv == 0 else float(cv) / float(pv)
    step2 = base * (_QDY_PI * base)
    # 与原版一致：:.10f 取小数部分前 6 位，不足补 0
    dec = ("%0.10f" % step2).split(".")[1][:6].ljust(6, "0")
    fs = sum(int(ch) for ch in dec[:3])
    ls = sum(int(ch) for ch in dec[3:])
    # 原版 _value_to_group(0..27) 与 _tg_type 逐值等价
    return dec, fs, ls, _tg_type(fs), _tg_type(ls)


def _qdy_pick_kill(ga, gb, recent, cycle=_QDY_CYCLE):
    """π 家族杀组选择：近10期最冷组参与杀组，否则两候选中杀近10期更少者。"""
    cnt = Counter(recent)
    weak = _qdy_weak_group(recent) if cycle is _QDY_CYCLE else None
    if weak is None:
        min_f = min(cnt.get(g, 0) for g in cycle)
        cands = [g for g in cycle if cnt.get(g, 0) == min_f]
        if len(cands) > 1:
            cands.sort(key=lambda g: cycle.index(g))
            weak = cands[-1]
        else:
            weak = cands[0]
    cands = {ga, gb}
    if weak in cands:
        return weak
    return ga if cnt.get(ga, 0) <= cnt.get(gb, 0) else gb


def _qdy_pi_kill(rows, gi):
    """秋刀鱼·动态π主入口：返回 (杀掉组, 说明)。"""
    core = _qdy_pi_core(rows, gi, use_sum=False)
    if core is None:
        return None, ""
    dec, fs, ls, ga, gb = core
    recent = []
    for r in rows[max(0, gi - 10):gi]:
        s = _row_sum(r)
        if s is not None:
            recent.append(_tg_type(s))
    if not recent:
        return None, ""
    kill = _qdy_pick_kill(ga, gb, recent)
    cands = {ga, gb}
    # 推荐下注组：候选余组 + 循环序下一组，fix_combo 兜底修正为 2 组
    recs = [g for g in cands if g != kill]
    curr_s = _row_sum(rows[gi - 1])
    if curr_s is None:
        return kill, "动态π(小数%s fs%d ls%d)" % (dec, fs, ls)
    nxt = _qdy_next_in_cycle(_tg_type(curr_s))
    if nxt not in recs:
        recs.append(nxt)
    if len(recs) < 2:
        nn = _qdy_next_in_cycle(nxt)
        if nn not in recs:
            recs.append(nn)
    final = _qdy_fix_combo(recs[:2], kill)
    return kill, "动态π(小数%s fs%d ls%d) 推荐下注:%s" % (
        dec, fs, ls, "/".join(final))


# ---------------------------------------------------------------------------
# 【衍生·π家族】母算法「秋刀鱼·动态π」的三个变体，共用 _qdy_pi_core：
#   πⅡ：base 由号码拼值比值改为和值比值（更平滑，消除百位跳变）；
#   π杀大小 / π杀单双：把 fs/ls 的形态映射投影到大小/单双子维度，
#   杀对应维度 1 个组（候选退化为 2 元时杀组逻辑与原版一致）。
# ---------------------------------------------------------------------------
_QDY_CYCLE_BS = ("小", "大")
_QDY_CYCLE_OE = ("双", "单")


def _qdy_recent_types(rows, gi, n=10, proj=None):
    """近 n 期形态序列（proj 可投影：str->str，如取首字得大小）。"""
    out = []
    for r in rows[max(0, gi - n):gi]:
        s = _row_sum(r)
        if s is not None:
            t = _tg_type(s)
            out.append(proj(t) if proj else t)
    return out


def _qdy_pi2_kill(rows, gi):
    """秋刀鱼·动态πⅡ（衍生）：和值比值版 π，杀 1 个组合组。"""
    core = _qdy_pi_core(rows, gi, use_sum=True)
    if core is None:
        return None, ""
    dec, fs, ls, ga, gb = core
    recent = _qdy_recent_types(rows, gi)
    if not recent:
        return None, ""
    kill = _qdy_pick_kill(ga, gb, recent)
    return kill, "动态πⅡ和值比(小数%s fs%d ls%d)" % (dec, fs, ls)


def _qdy_pi_dim_kill(rows, gi, cycle, proj, dim_name):
    """π 投影子维度杀组通用入口。"""
    core = _qdy_pi_core(rows, gi, use_sum=False)
    if core is None:
        return None, ""
    dec, fs, ls, _ga, _gb = core
    ga, gb = proj(_ga), proj(_gb)
    recent = _qdy_recent_types(rows, gi, proj=proj)
    if not recent:
        return None, ""
    kill = _qdy_pick_kill(ga, gb, recent, cycle=cycle)
    return kill, "π杀%s(小数%s fs%d ls%d)" % (dim_name, dec, fs, ls)


def _qdy_pi_bs_kill(rows, gi):
    """秋刀鱼·π杀大小（衍生）：fs/ls 投影大小，杀 1 个大小组。"""
    return _qdy_pi_dim_kill(rows, gi, _QDY_CYCLE_BS, lambda t: t[0], "大小")


def _qdy_pi_oe_kill(rows, gi):
    """秋刀鱼·π杀单双（衍生）：fs/ls 投影单双，杀 1 个单双组。"""
    return _qdy_pi_dim_kill(rows, gi, _QDY_CYCLE_OE, lambda t: t[1], "单双")


def _qdy_pi_c2_kill(rows, gi):
    """秋刀鱼·π双杀（衍生）：π 双候选全杀、下剩余 2 组；
    候选退化为同组时用近10期最冷组补足第 2 杀（同票按 _QDY_ALL 固定序）。"""
    core = _qdy_pi_core(rows, gi, use_sum=False)
    if core is None:
        return None, ""
    dec, fs, ls, ga, gb = core
    killed = [ga]
    if gb != ga:
        killed.append(gb)
    else:
        recent = _qdy_recent_types(rows, gi)
        cnt = Counter(recent)
        mn = min(cnt.get(g, 0) for g in _QDY_ALL if g != ga)
        for g in _QDY_ALL:
            if g != ga and cnt.get(g, 0) == mn:
                killed.append(g)
                break
    idx = {g: i for i, g in enumerate(XD_GROUPS)}
    killed = sorted(set(killed), key=lambda g: idx.get(g, 9))
    return "+".join(killed), "π双杀(小数%s fs%d ls%d)" % (dec, fs, ls)


def _qdy_pi_3r_kill(rows, gi):
    """秋刀鱼·三比深π（衍生）：近 3 次转移比值几何平均 × π 再乘平均，
    取小数前6位映射形态，杀组逻辑与母算法一致。"""
    if gi < 14:
        return None, ""
    ratios = []
    for j in (1, 2, 3):
        try:
            prev = rows[gi - j - 1]
            curr = rows[gi - j]
            pv = int(prev["a"]) * 100 + int(prev["b"]) * 10 + int(prev["c"])
            cv = int(curr["a"]) * 100 + int(curr["b"]) * 10 + int(curr["c"])
        except Exception:
            return None, ""
        ratios.append(1.0 if pv == 0 else float(cv) / float(pv))
    base = (ratios[0] * ratios[1] * ratios[2]) ** (1.0 / 3.0)
    step2 = base * (_QDY_PI * base)
    dec = ("%0.10f" % step2).split(".")[1][:6].ljust(6, "0")
    fs = sum(int(ch) for ch in dec[:3])
    ls = sum(int(ch) for ch in dec[3:])
    ga, gb = _tg_type(fs), _tg_type(ls)
    recent = _qdy_recent_types(rows, gi)
    if not recent:
        return None, ""
    kill = _qdy_pick_kill(ga, gb, recent)
    return kill, "三比深π(比值%.4f 小数%s fs%d ls%d)" % (base, dec, fs, ls)


def _row_sum(r):
    try:
        return int(r.get("sum"))
    except Exception:
        try:
            return int(r["a"]) + int(r["b"]) + int(r["c"])
        except Exception:
            return None

def _row_groups(r):
    """该期开奖所属的形态组集合 {大小, 单双, 组合, 边中, 龙虎合}"""
    s = _row_sum(r)
    if s is None:
        return set()
    big = s >= 14
    odd = (s % 2 == 1)
    bs = "大" if big else "小"
    oe = "单" if odd else "双"
    g = {bs, oe, bs + oe, ("中" if 10 <= s <= 17 else "边")}
    try:
        n1, n3 = int(r["a"]), int(r["c"])
        g.add("龙" if n1 > n3 else ("虎" if n1 < n3 else "合"))
    except Exception:
        pass
    return g

def _gfreq(rows, gi, gkey, window=40):
    """近 window 期（gi 之前）各候选组出现次数"""
    cands = GROUP_CANDS[gkey]
    seg = rows[max(0, gi - window):gi]
    cnt = {c: 0 for c in cands}
    for r in seg:
        gs = _row_groups(r)
        for c in cands:
            if c in gs:
                cnt[c] += 1
    return cnt

def _gstreak(rows, gi, gkey):
    """各候选组截至 gi 的当前连续开出期数"""
    cands = GROUP_CANDS[gkey]
    st = {c: 0 for c in cands}
    alive = set(cands)
    i = gi - 1
    while i >= 0 and alive:
        gs = _row_groups(rows[i])
        for c in list(alive):
            if c in gs:
                st[c] += 1
            else:
                alive.discard(c)
        i -= 1
    return st

def _gprev(rows, gi, gkey):
    """上期该维度开出的组（开出"合"等候选之外的组时返回 None）"""
    if gi <= 0:
        return None
    gs = _row_groups(rows[gi - 1])
    for c in GROUP_CANDS[gkey]:
        if c in gs:
            return c
    return None

def _gmiss(rows, gi, gkey, window=80):
    """【mk121】各候选组截至 gi 的遗漏期数（上一期开出 = 0）"""
    cands = GROUP_CANDS[gkey]
    miss = {c: window for c in cands}
    for k in range(1, min(gi, window) + 1):
        gs = _row_groups(rows[gi - k])
        for c in cands:
            if c in gs and miss[c] == window:
                miss[c] = k - 1
    return miss

def _stats_flags(flags):
    """【mk121】统一回测统计：近100期胜率、近20期胜率、当前连中/连挂、
    史最高连中(histMaxLg)、史最高连挂(histMaxLz)。
    胜率 = 命中数 / 样本数；连中/连挂取末尾连续段；最高连中/连挂取历史最长段。
    """
    if not flags:
        return {"awardRate": 0.0, "awardRate20": 0.0, "curLg": 0, "curLz": 0,
                "histMaxLz": 0, "histMaxLg": 0, "rounds": 0, "rounds20": 0}
    seg20 = flags[-20:]
    cur_lg = cur_lz = 0
    for f in reversed(flags):
        if f and not cur_lz:
            cur_lg += 1
        elif not f and not cur_lg:
            cur_lz += 1
        else:
            break
    max_lz = run_lz = 0
    max_lg = run_lg = 0
    for f in flags:
        if f:
            run_lg += 1
            run_lz = 0
        else:
            run_lz += 1
            run_lg = 0
        if run_lg > max_lg:
            max_lg = run_lg
        if run_lz > max_lz:
            max_lz = run_lz
    return {"awardRate": round(sum(flags) / len(flags) * 100, 1),
            "awardRate20": round(sum(seg20) / len(seg20) * 100, 1),
            "curLg": cur_lg, "curLz": cur_lz,
            "histMaxLz": max_lz, "histMaxLg": max_lg,
            "rounds": len(flags), "rounds20": len(seg20)}

_GROUP_EXP_RATE = {
    "group_edge": {"中": 0.632, "边": 0.368},
}


def _norm_score_map(raw):
    """把任意得分字典归一化到 [0.0, 1.0]，避免不同算法量纲不一致导致抖动过大或失效。"""
    if not raw:
        return {}
    vals = [float(v) for v in raw.values()]
    lo, hi = min(vals), max(vals)
    if hi - lo <= 1e-12:
        return {k: 0.5 for k in raw}
    span = hi - lo
    return {k: (float(v) - lo) / span for k, v in raw.items()}


def _group_scores(algo_key, rows, gi, gkey, issue=""):
    """返回 ({候选组: 得分}, 说明)。得分越高越倾向杀该组。"""
    _ensure_h28_algos()
    if algo_key in _H28_GROUP_MAP:
        fn, desc = _H28_GROUP_MAP[algo_key]
        return _h28_group_scores(fn, desc, rows[:gi], gkey, issue=issue)
    cands = GROUP_CANDS[gkey]
    exp_map = _GROUP_EXP_RATE.get(gkey)
    def_exp = 1.0 / max(1, len(cands))
    if algo_key in ("hot", "cold", "balance"):
        # 融合近 10 期短窗(0.6) + 近 30 期中窗(0.4)，并按理论基准概率校准（消除边中 63.2%/36.8% 永久偏置）
        c10 = _gfreq(rows, gi, gkey, window=10)
        c30 = _gfreq(rows, gi, gkey, window=30)
        t10 = max(1.0, float(sum(c10.values())))
        t30 = max(1.0, float(sum(c30.values())))
        excess = {}
        for c in cands:
            base = exp_map.get(c, def_exp) if exp_map else def_exp
            r10 = c10[c] / t10
            r30 = c30[c] / t30
            excess[c] = 0.60 * (r10 - base) + 0.40 * (r30 - base)
        if algo_key == "hot":
            return _norm_score_map(excess), "短中窗超热组追杀"
        if algo_key == "cold":
            return _norm_score_map({c: -excess[c] for c in cands}), "短中窗超冷组回杀"
        return _norm_score_map({c: abs(excess[c]) for c in cands}), "短中窗均衡回归（超热/超冷均杀）"
    if algo_key == "flip":
        prev = _gprev(rows, gi, gkey)
        return {c: (1.0 if c == prev else 0.0) for c in cands}, "上期开的组反转杀"
    if algo_key == "streak":
        st = _gstreak(rows, gi, gkey)
        mx = max(st.values()) if st else 1
        return {c: float(st[c]) / (mx + 1.0) for c in cands}, "连开越多越杀"
    # 【mk121】新增：长漏追杀（遗漏越久越杀，log 压缩防极端漏值永久锁死）
    if algo_key == "gap":
        ms = _gmiss(rows, gi, gkey)
        return _norm_score_map({c: math.log1p(float(ms[c])) for c in cands}), "近80期长漏追杀"
    return {c: 0.5 for c in cands}, "随机杀组"

def _killed_group(rows, algo_key, gi, gkey, issue, position):
    """确定性判定本期杀哪一组：算法得分 + 期号种子抖动 → 取最高分。
    统一口径：TG 专用杀组算法（_TG_DIM）与手写精选算法直接走确定性公式，
    通用统计杀组算法按归一化得分 + 适度期号确定性抖动，既保留趋势又防止连卡 20+ 期同一组。"""
    if algo_key in MANUAL_GROUP_ALGOS and gkey == "group_combo":
        try:
            _mk, _md = _added_groups.predict(algo_key, rows, gi)
            if _mk:
                return _mk, (_md or "TG手工杀组")
        except Exception:
            pass
    if algo_key in _TG_DIM:
        _tk, _td = _tg_kill(algo_key, rows, gi)
        _ks = [x for x in str(_tk or "").split("+") if x]
        if _ks and all(k in GROUP_CANDS.get(gkey, ()) for k in _ks):
            return _tk, _td
    scores, desc = _group_scores(algo_key, rows, gi, gkey, issue=issue)
    n_c = max(1, len(scores))
    # 统计类算法使用归一化得分 [0,1]，适度确定性抖动防止平缓窗口长期锁死同组；
    # 哈希28/反转类得分差 >=1.0，抖动不覆盖主信号，仅打破平局。
    jw = 0.24 if n_c <= 2 else 0.28
    seed = int(hashlib.sha256(("g|%s|%s|%s" % (issue, position, algo_key)).encode()).hexdigest()[:12], 16)
    r = _rnd.Random(seed)
    scored = {c: float(scores.get(c, 0.0)) + r.uniform(0.0, jw) for c in scores}
    # 【mk121】按维度决定一次杀几个组（如「杀两组」杀 2 个 → 下剩余 2 个）；
    # 最多杀到候选数-1，保证至少还剩 1 注可下。
    kn = int(GROUP_KILL_N.get(gkey, 1) or 1)
    kn = max(1, min(kn, max(1, len(scored) - 1)))
    if kn <= 1:
        best = max(scored, key=lambda c: (scored[c], r.random()))
        return best, desc
    order = sorted(scored, key=lambda c: (-scored[c], r.random()))[:kn]
    _idx = {c: i for i, c in enumerate(GROUP_CANDS.get(gkey, ()))}
    order.sort(key=lambda c: _idx.get(c, 99))
    return "+".join(order), desc


# ---------------------------------------------------------------------------
# 【增量回测】每一期的判定只依赖「该期之前的历史」，因此结果一旦算出即永久有效。
# 原来数据每刷新一次（rows 是新对象），100 期回测全部重算；
# 现在按 (算法, 维度, 位置, 期号) 缓存单期结果，新一期到来只补算 1 期。
# ---------------------------------------------------------------------------
_FLAG_CACHE = {}
_FLAG_MAX = 400000
_FLAG_INDEX_BY_MODE = {}


def _flag_index(rows):
    """期号 → 行下标；按彩种模式独立缓存，避免双模式交替调用时互相淘汰。"""
    m = _cur_mode()
    key = (len(rows), str(rows[-1].get("issue")) if rows else "")
    slot = _FLAG_INDEX_BY_MODE.get(m)
    if not slot or slot.get("key") != key:
        idx = {str(r.get("issue")): i for i, r in enumerate(rows)}
        _FLAG_INDEX_BY_MODE[m] = {"key": key, "idx": idx, "rows": rows}
        return idx
    return slot["idx"]


def _flag_put(key, val):
    if len(_FLAG_CACHE) > _FLAG_MAX:
        try:
            for k in list(_FLAG_CACHE.keys())[: _FLAG_MAX // 2]:
                _FLAG_CACHE.pop(k, None)
        except Exception:
            _FLAG_CACHE.clear()
    _FLAG_CACHE[key] = val


def _eval_tg_flags(rows, algo_key, gkey, position, lookback, warm):
    """返回逐期命中标记列表；已算过的期直接命中缓存（按模式隔离）。
    严格对齐实盘口径：第 i 期用 rows[:i] 预测并直接核对 rows[i]（覆盖至最新一期 total-1）。"""
    m = _cur_mode()
    total = len(rows)
    start = max(warm, total - lookback)
    flags = []
    for i in range(start, total):
        issue = str(rows[i].get("issue"))
        ck = (m, "tg2", algo_key, gkey, position, issue)
        hit = _FLAG_CACHE.get(ck)
        if hit is not None:
            if hit != -1:
                flags.append(hit)
            continue
        killed, _d = _tg_kill_uncached(algo_key, rows, i)
        _ks = [x for x in str(killed or "").split("+") if x]
        if not _ks or any(k not in GROUP_CANDS[gkey] for k in _ks):
            _flag_put(ck, -1)
            continue
        gs = _row_groups(rows[i])
        bets = [c for c in GROUP_CANDS[gkey] if c not in _ks]
        flag = 1 if any(c in gs for c in bets) else 0
        _flag_put(ck, flag)
        flags.append(flag)
    return flags


def _eval_group_flags(rows, algo_key, gkey, position, lookback, warm):
    """返回逐期杀组命中标记列表；严格对齐实盘口径：第 i 期用 rows[:i] 与目标期号 rows[i]['issue'] 预测并核对 rows[i]。"""
    m = _cur_mode()
    total = len(rows)
    start = max(warm, total - lookback)
    flags = []
    for i in range(start, total):
        issue = str(rows[i].get("issue"))
        ck = (m, "grp2", algo_key, gkey, position, issue)
        hit = _FLAG_CACHE.get(ck)
        if hit is not None:
            if hit != -1:
                flags.append(hit)
            continue
        killed, _d = _killed_group(rows, algo_key, i, gkey, issue, position)
        gs = _row_groups(rows[i])
        _ks = [x for x in str(killed or "").split("+") if x]
        bets = [c for c in GROUP_CANDS[gkey] if c not in _ks]
        flag = 1 if any(c in gs for c in bets) else 0
        _flag_put(ck, flag)
        flags.append(flag)
    return flags

def evaluate_group(rows, algo_key, gkey, position, lookback=100, warm=30):
    """组杀回测：每期用之前历史决定杀组，赢 = 开奖组在"下注组"里。"""
    return _stats_flags(_eval_group_flags(rows, algo_key, gkey, position, lookback, warm))

def _evaluate_tg_uncached(rows, algo_key, gkey, position, lookback=100, warm=30):
    """TG 算法回测：每期用「该期之前」的历史按公式算杀组，赢 = 开奖组落在下注组里。
    与 evaluate_group 同口径（lookback 100 期、warm 30 期），保证胜率可比。"""
    return _stats_flags(_eval_tg_flags(rows, algo_key, gkey, position, lookback, warm))

def _eval_manual_flags(rows, algo_key, lookback=100, warm=30):
    """手写精选杀组逐期命中标记（带按期 _FLAG_CACHE 增量缓存，换期只算 1 期）。"""
    m = _cur_mode()
    total = len(rows)
    start = max(warm, total - lookback)
    candidates = set(GROUP_CANDS["group_combo"])
    flags = []
    _misses = 0
    for end in range(start, total):
        issue = str(rows[end].get("issue"))
        ck = (m, "man2", algo_key, issue)
        hit = _FLAG_CACHE.get(ck)
        if hit is not None:
            if hit != -1:
                flags.append(hit)
            continue
        _misses += 1
        if (_misses & 3) == 0:
            time.sleep(0.002)
        killed, _ = _added_groups.predict(algo_key, rows, end)
        actual = _row_groups(rows[end]) & candidates
        if killed and actual:
            flag = int(killed not in actual)
            _flag_put(ck, flag)
            flags.append(flag)
        else:
            _flag_put(ck, -1)
    return flags


def _added_group_card(rows, issue, algo_key):
    pos = "group_combo"
    name = dict(_added_groups.ALGORITHMS)[algo_key]
    prediction, desc = _added_groups.predict(algo_key, rows, len(rows))
    ev = _stats_flags(_eval_manual_flags(rows, algo_key, lookback=100, warm=30))
    spec = spec_for(pos, prediction) if prediction else {"note": desc}
    return {
        "algo": algo_key, "algoName": name, "planName": name,
        "position": pos, "label": SERIES_LABEL[pos], "series": pos,
        "seriesLabel": SERIES_LABEL[pos], "prediction": prediction, "issue": str(issue),
        **ev, "note": spec["note"], "spec": spec, "group": True,
        "trend": {"freq": _gfreq(rows, len(rows), pos), "desc": desc},
        "hallPriority": _added_groups.PRIORITY[algo_key],
    }


# 【兼容】杀大小/杀单双/杀龙虎/杀边中 四个维度的候选组（已从 GROUP_DEFS 剔除，
#   但用户历史投注任务仍在用这些维度，需要仍能算出杀值）
_LEGACY_GROUP_CANDS = {
    "group_bs": ("大", "小"),
    "group_oe": ("单", "双"),
    "group_lh": ("龙", "虎"),
    "group_edge": ("边", "中"),
}


def kill_group_legacy(algo_key, position):
    """按 position（含已剔除的历史维度）取该算法当前期杀值。返回 (killed, desc)。"""
    m = _cur_mode()
    rows = _load_rows(m)
    if not rows:
        return None, ""
    gi = len(rows)
    try:
        issue = str(int(rows[-1]["issue"]) + 1)
    except Exception:
        issue = "next"
    gkey = position if position in GROUP_CANDS else position
    if gkey in _LEGACY_GROUP_CANDS and gkey not in GROUP_CANDS:
        # 临时把候选组补进 GROUP_CANDS，让 _group_scores 能算
        GROUP_CANDS[gkey] = _LEGACY_GROUP_CANDS[gkey]
    return _killed_group(rows, algo_key, gi, gkey, issue, position)


def build_groups(issue=None, algo=None):
    """全部杀组卡片：当前模式杀组算法 × GROUP_DEFS + 1000 编号随机算法池。"""
    m = _cur_mode()
    rows = _load_rows(m)
    if not issue:
        issue = str(int(rows[-1]["issue"]) + 1) if rows else "next"
    rp = _rand_pool()
    if algo is not None and rp and rp.is_pool_algo(algo):
        return _apply_peaks(rp.build_cards(rows, issue, mode=m, algo=algo), mode=m)
    pool = _active_group_algos(m)
    algos = [a for a in pool if algo is None or a[0] == algo]
    gi = len(rows)
    out = []
    for akey, aname in algos:
        if akey in MANUAL_GROUP_ALGOS:
            out.append(_added_group_card(rows, issue, akey))
            continue
        for pos, label, gkey, cands, kind in GROUP_DEFS:
            if akey in _TG_DIM:
                # TG 算法：自带维度，只在自己对应的 position 出卡
                if pos != _TG_DIM[akey]:
                    continue
                killed2, desc2 = _tg_kill(akey, rows, gi)
                _ks2 = [x for x in str(killed2 or "").split("+") if x]
                if not _ks2 or any(k not in GROUP_CANDS[gkey] for k in _ks2):
                    continue
                ev = evaluate_tg(rows, akey, gkey, pos)
                spec = spec_for(pos, killed2)
                freq = _gfreq(rows, gi, gkey)
                out.append({
                    "algo": akey, "algoName": aname,
                    "position": pos, "label": label, "series": gkey,
                    "seriesLabel": SERIES_LABEL[gkey],
                    "planName": aname, "prediction": killed2,
                    "issue": str(issue),
                    "awardRate": ev["awardRate"], "awardRate20": ev.get("awardRate20", 0.0),
                    "curLg": ev["curLg"], "curLz": ev["curLz"],
                    "histMaxLz": ev["histMaxLz"], "histMaxLg": ev.get("histMaxLg", 0),
                    "note": spec.get("note") or "", "spec": spec,
                    "trend": {"freq": freq, "desc": desc2}, "group": True,
                })
                continue
            killed, desc = _killed_group(rows, akey, gi, gkey, str(issue), pos)
            ev = evaluate_group(rows, akey, gkey, pos)
            spec = spec_for(pos, killed)
            freq = _gfreq(rows, gi, gkey)
            out.append({
                "algo": akey, "algoName": aname,
                "position": pos, "label": label, "series": gkey,
                "seriesLabel": SERIES_LABEL[gkey],
                "planName": aname, "prediction": killed,
                "issue": str(issue),
                "awardRate": ev["awardRate"], "awardRate20": ev.get("awardRate20", 0.0),
                "curLg": ev["curLg"], "curLz": ev["curLz"],
                "histMaxLz": ev["histMaxLz"], "histMaxLg": ev.get("histMaxLg", 0),
                "note": spec.get("note") or "", "spec": spec,
                "trend": {"freq": freq, "desc": desc}, "group": True,
            })
        time.sleep(0.005)
    if algo is None and rp:
        try:
            out.extend(rp.build_cards(rows, issue, mode=m))
        except Exception:
            pass
        # 【胜率过滤】大厅全量列表：剔除 100 期或 20 期胜率 < 50% 的卡片
        # 单算法查询（algo 非空）不过滤，保证下注配置引用不受影响
        out = [c for c in out
               if (c.get("awardRate") or 0) >= 50.0
               and (c.get("awardRate20") or 0) >= 50.0]
    _apply_peaks(out, mode=m)
    return out

def group_algorithms(mode=None):
    """杀组算法目录（按模式返回独立算法列表，含 1000 编号随机算法）"""
    m = _cur_mode(mode)
    if m == "hash28":
        out = [{"key": a[0], "label": a[1]} for a in _active_group_algos("hash28")]
    else:
        out = [{"key": a[0], "label": a[1]} for a in
               sorted(GROUP_ALGOS, key=lambda a: _added_groups.PRIORITY.get(a[0], 99))]
    rp = _rand_pool()
    if rp:
        out += [{"key": k, "label": lbl} for k, lbl, _pos in rp.list_algos(m)]
    return out


# 【性能】回测只取最近 N 期历史。
# 原实现把全部 6800+ 期都传给每个算法、每期回测都重新按整段历史计算，
# 单次全量构建 85 秒，用户点进大厅必然超时。
# 任何回测/预测都只用「最近 _HIST_WINDOW 期」，单次计算量降到约 1/7，
# 且窗口内数据按原顺序保留、最后一期仍是最新期，期号与结果不错位。
_HIST_WINDOW = int(os.environ.get("N28_HIST_WINDOW") or 1000)

def _load_rows(mode=None):
    """读开奖数据集（按彩种模式独立缓存，避免双模式交替调用时互相冲刷）。"""
    m = _cur_mode(mode)
    path = _dataset_path(m)
    key = _ds_key(m)
    slot = _DS_CACHE_BY_MODE.get(m)
    if key is not None and slot and slot.get("key") == key:
        return slot["rows"]
    try:
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
        rows = d.get("rows") or []
        rows = [r for r in rows if all(k in r for k in ("a", "b", "c"))]
        rows.sort(key=lambda x: int(x["issue"]) if str(x["issue"]).isdigit() else 0)
    except Exception:
        return []
    if _HIST_WINDOW > 0 and len(rows) > _HIST_WINDOW:
        rows = rows[-_HIST_WINDOW:]
    if key is not None:
        _DS_CACHE_BY_MODE[m] = {"key": key, "rows": rows}
        # 数据集变更时立即清理该模式的过期构建与评估缓存，防止旧期数据滞留
        with _CACHE_LOCK:
            for _bk in [k for k in list(_BUILD_CACHE.keys()) if isinstance(k, tuple) and k and k[0] == m]:
                _BUILD_CACHE.pop(_bk, None)
            for _ek in [k for k in list(_EVAL_CACHE.keys()) if isinstance(k, tuple) and k and k[0] == m]:
                _EVAL_CACHE.pop(_ek, None)
    return rows


def _rnd_for(issue, position):
    seed = int(hashlib.sha256(("%s|%s" % (issue, position)).encode()).hexdigest()[:12], 16)
    return _rnd.Random(seed)


def _digits(seed, count):
    """从给定随机源抽 count 个数字并升序"""
    r = _rnd.Random(seed)
    return "".join(sorted(r.sample("0123456789", count)))


def kill_digits(issue, position, count):
    """该期该位置随机杀的数字（升序字符串，如 '07'）—— 算法: 随机"""
    return _digits(int(hashlib.sha256(("%s|%s|random" % (issue, position)).encode()).hexdigest()[:12], 16), count)


# ---------------------------------------------------------------------------
# 多算法杀号（每个算法是一种独立的"预测下期不杀什么"策略）
#   每个算法输出：该球该期杀哪 N 个数字。全部用真实历史统计 + 当期期号做种子，
#   保证每期会变、同期固定可查。真实回测胜率由 evaluate 对每种算法单独算。
# ---------------------------------------------------------------------------
_TRANS_TABLE_CACHE = {}
_SCORE_MEMO = {}


def _get_ball_trans_table(rows, ball):
    """为 algo_markov / algo_cycle 预构建 O(1) 前缀转移表，避免每期重复扫描 25000 行。
    使用 (mode, len, 首期期号, 末期期号, ball) 作键，杜绝 CPython 内存地址复用导致的旧表串读。"""
    n = len(rows)
    first_iss = str(rows[0].get("issue")) if n else ""
    last_iss = str(rows[-1].get("issue")) if n else ""
    key = (_cur_mode(), n, first_iss, last_iss, ball)
    hit = _TRANS_TABLE_CACHE.get(key)
    if hit is not None:
        return hit
    vals = []
    all_digits = True
    for r in rows:
        s = str(r[ball])
        vals.append(s)
        if not (len(s) == 1 and "0" <= s <= "9"):
            all_digits = False
    base_end = max(1, n - 220)
    base_mat = None
    if all_digits and base_end > 1:
        iv = [int(x) for x in vals]
        mat = [[0] * 10 for _ in range(10)]
        for k in range(1, base_end):
            mat[iv[k - 1]][iv[k]] += 1
        base_mat = (mat, iv)
    info = (vals, base_end, base_mat)
    if len(_TRANS_TABLE_CACHE) >= 16:
        _TRANS_TABLE_CACHE.clear()
    _TRANS_TABLE_CACHE[key] = info
    return info


def _freq(rows, ball, window, end=None):
    """近 window 期该球各数字出现频次 {d: n}（避免全量 rows[:i] 列表拷贝）。"""
    n = len(rows) if end is None else min(len(rows), int(end))
    start = max(0, n - window) if window else 0
    cnt = {str(d): 0 for d in range(10)}
    for idx in range(start, n):
        v = rows[idx].get(ball)
        if v is not None:
            cnt[str(v)] += 1
    return cnt


def _miss(rows, ball, end=None):
    """各数字当前遗漏期数 {d: n}（原地倒序扫描，零拷贝）。"""
    n = len(rows) if end is None else min(len(rows), int(end))
    last = {d: n for d in "0123456789"}
    found = 0
    lo = max(0, n - 500)
    for idx in range(n - 1, lo - 1, -1):
        v = rows[idx].get(ball)
        if v is not None:
            sv = str(v)
            if last.get(sv) == n:
                last[sv] = idx
                found += 1
                if found >= 10:
                    break
    return {d: (n - 1 - last[d]) for d in "0123456789"}


# ---------------------------------------------------------------------------
# 每个算法返回"应杀得分"字典 {数字: 得分}（得分越高越倾向被杀）。
# 再由 _killed_with_issue 用当期期号做种子，对得分加确定性抖动后排序取前 N，
# 从而：真正用算法逻辑算（得分体现冷/热/周期倾向）+ 每期结果不同 + 同期固定。
# ---------------------------------------------------------------------------
def algo_cold(rows, i, ball, n, window=30):
    c30 = _freq(rows, ball, window, end=i)
    c10 = _freq(rows, ball, 10, end=i)
    mx30 = max(c30.values()) if c30 else 1
    mx10 = max(c10.values()) if c10 else 1
    # 融合近 10 期短窗 + 近 30 期中窗冷度，越冷得分越高，同时避免单一长漏号锁死数十期
    return {
        d: 0.45 * (float(mx30 - c30[d]) / (mx30 + 1.0)) + 0.55 * (float(mx10 - c10[d]) / (mx10 + 1.0))
        for d in c30
    }, "短中窗冷号回补"


def algo_hot(rows, i, ball, n, window=30):
    c30 = _freq(rows, ball, window, end=i)
    c10 = _freq(rows, ball, 10, end=i)
    mx30 = max(c30.values()) if c30 else 1
    mx10 = max(c10.values()) if c10 else 1
    # 融合近 10 期短窗 + 近 30 期中窗热度，热极必反
    return {
        d: 0.45 * (float(c30[d]) / (mx30 + 1.0)) + 0.55 * (float(c10[d]) / (mx10 + 1.0))
        for d in c30
    }, "短中窗热号追踪"


def algo_overdue(rows, i, ball, n):
    m = _miss(rows, ball, end=i)
    # 对遗漏值做 log1p 压缩，防止某号极端遗漏 40 期时把其余 9 个号全部压扁导致连卡几十期
    lm = {d: math.log1p(float(m[d])) for d in m}
    mx = max(1e-9, max(lm.values()) if lm else 1.0)
    return {d: lm[d] / (mx + 0.25) for d in lm}, "长遗漏回补"


def algo_coldhot(rows, i, ball, n, window=30):
    # 修正原实现 cold_s + hot_s 恒为常数导致永远输出 0/01/012 的缺陷：
    # 改为偏离均值的极端冷热混合评分（越极冷或越极热得分越高）
    c30 = _freq(rows, ball, window, end=i)
    c12 = _freq(rows, ball, 12, end=i)
    m30 = sum(c30.values()) / 10.0
    m12 = sum(c12.values()) / 10.0
    return {
        d: 0.45 * abs(c30[d] - m30) / (m30 + 1.0) + 0.55 * abs(c12[d] - m12) / (m12 + 1.0)
        for d in c30
    }, "冷热极值混合"


def algo_overdue_cold(rows, i, ball, n, window=30):
    c30 = _freq(rows, ball, window, end=i)
    c10 = _freq(rows, ball, 10, end=i)
    m = _miss(rows, ball, end=i)
    lm = {d: math.log1p(float(m[d])) for d in m}
    mx = max(1e-9, max(lm.values()) if lm else 1.0)
    score = {
        d: 0.50 * (lm[d] / (mx + 0.25))
        + 0.25 * (1.0 / (c30[d] + 1.0))
        + 0.25 * (1.0 / (c10[d] + 1.0))
        for d in c30
    }
    return score, "遗漏+冷混合"


def algo_weighted(rows, i, ball, n, window=60):
    """近 12 期 + 近 60 期频率加权：频率越低得分越高，兼顾短期波动防止单号锁死"""
    c60 = _freq(rows, ball, window, end=i)
    c12 = _freq(rows, ball, 12, end=i)
    return {d: 0.45 / (c60[d] + 1.0) + 0.55 / (c12[d] + 0.8) for d in c60}, "频率加权随机"


def algo_markov(rows, i, ball, n):
    """马尔可夫转移：用上期号码，统计该号历史上下一期开出各数字的频次，杀出现最少的转移"""
    lim = min(len(rows), int(i))
    up = str(rows[lim - 1][ball])
    vals, base_end, base_mat = _get_ball_trans_table(rows, ball)
    if base_mat is not None and (lim - 1) >= base_end and len(up) == 1 and "0" <= up <= "9":
        mat, iv = base_mat
        ui = int(up)
        row_c = list(mat[ui])
        for k in range(base_end, lim - 1):
            if iv[k - 1] == ui:
                row_c[iv[k]] += 1
        if sum(row_c) == 0:
            return algo_weighted(rows, lim, ball, n)
        return {str(d): float(row_c[d]) for d in range(10)}, "马尔可夫转移"
    cnt = {d: 0 for d in "0123456789"}
    for k in range(1, lim - 1):
        if vals[k - 1] == up:
            cnt[vals[k]] += 1
    if sum(cnt.values()) == 0:
        return algo_weighted(rows, lim, ball, n)
    return {d: float(cnt[d]) for d in cnt}, "马尔可夫转移"


def algo_cycle(rows, i, ball, n):
    """周期回算：以"周期相位"为回归键，相位相似度加权 + 冷回补，杀相位下走向最少的号"""
    lim = min(len(rows), int(i))
    up = str(rows[lim - 1][ball]) if lim else ""
    vals, base_end, base_mat = _get_ball_trans_table(rows, ball)
    if base_mat is not None and (lim - 1) >= base_end and len(up) == 1 and "0" <= up <= "9":
        mat, iv = base_mat
        ui = int(up)
        acc = [0.0] * 10
        lo_p = max(0, ui - 2)
        hi_p = min(10, ui + 3)
        for p in range(lo_p, hi_p):
            w = 1.5 if p == ui else 1.0
            mp = mat[p]
            for d in range(10):
                acc[d] += mp[d] * w
        for k in range(base_end, lim - 1):
            pv = iv[k - 1]
            if lo_p <= pv < hi_p:
                acc[iv[k]] += (1.5 if pv == ui else 1.0)
        cnt = {str(d): acc[d] for d in range(10)}
    else:
        cnt = {d: 0 for d in "0123456789"}
        for k in range(1, lim - 1):
            prev = vals[k - 1]
            if prev == up or (prev and up and abs(int(prev) - int(up)) <= 2):
                weight = 1.5 if prev == up else 1.0
                cnt[vals[k]] += weight
    if sum(cnt.values()) < n * 2:
        cold = {d: 0 for d in "0123456789"}
        for k in range(max(0, lim - 30), lim):
            cold[vals[k]] += 1
        for d in "0123456789":
            cnt[d] += 10.0 + (30.0 - cold.get(d, 0))
    if sum(cnt.values()) == 0:
        return algo_weighted(rows, lim, ball, n)
    return dict(cnt), "周期相位回算"


def algo_bigsmall(rows, i, ball, n, window=40):
    """大小区：结合近 12 期与近 36 期大小偏离，偏大倾向杀大区活跃号（赌回小），偏小反之。"""
    c36 = _freq(rows, ball, min(window, 36), end=i)
    c12 = _freq(rows, ball, 12, end=i)
    b_bias = 0.6 * (sum(c12[d] for d in "56789") - sum(c12[d] for d in "01234")) / 12.0 + \
             0.4 * (sum(c36[d] for d in "56789") - sum(c36[d] for d in "01234")) / 36.0
    zone = "56789" if b_bias >= 0 else "01234"
    mx12 = max(c12.values()) if c12 else 1
    score = {}
    for d in "0123456789":
        # 保留大小区倾向的同时，引入区内近期活跃度，避免 5 个号同分永远锁死 0/5
        base = 0.75 if d in zone else 0.15
        score[d] = base + 0.25 * (float(c12[d]) / (mx12 + 1.0))
    return score, "大小区切换"


def algo_oddeven(rows, i, ball, n, window=40):
    """奇偶区：结合近 12 期与近 36 期奇偶偏离，偏奇倾向杀奇区活跃号（赌回偶），偏偶反之。"""
    c36 = _freq(rows, ball, min(window, 36), end=i)
    c12 = _freq(rows, ball, 12, end=i)
    o_bias = 0.6 * (sum(c12[d] for d in "13579") - sum(c12[d] for d in "02468")) / 12.0 + \
             0.4 * (sum(c36[d] for d in "13579") - sum(c36[d] for d in "02468")) / 36.0
    zone = "13579" if o_bias >= 0 else "02468"
    mx12 = max(c12.values()) if c12 else 1
    score = {}
    for d in "0123456789":
        base = 0.75 if d in zone else 0.15
        score[d] = base + 0.25 * (float(c12[d]) / (mx12 + 1.0))
    return score, "奇偶区切换"


# 算法目录：key -> (函数, 显示名, 是否需要上一期记录以便评估)
ALGORITHMS = [
    ("random",  kill_digits,      "随机杀号"),
    ("cold",    algo_cold,        "冷号回补"),
    ("hot",     algo_hot,         "热号追踪"),
    ("overdue", algo_overdue,     "长遗漏回补"),
    ("coldhot", algo_coldhot,     "冷热混合"),
    ("odcold",  algo_overdue_cold,"遗漏+冷混合"),
    ("weighted",algo_weighted,    "频率加权"),
    ("markov",  algo_markov,      "马尔可夫"),
    ("cycle",   algo_cycle,       "周期回算"),
    ("bigsmall",algo_bigsmall,    "大小区切换"),
    ("oddeven", algo_oddeven,     "奇偶区切换"),
]
ALGO_FN = {a[0]: a[1] for a in ALGORITHMS}

def _scores_of(fn, rows, i, ball, count):
    """调用算法，返回 (得分字典, 说明)。原地传入 rows + i 避免全量切片，并对历史期号持久化复用得分。"""
    last_iss = rows[i - 1]["issue"] if (i > 0 and i <= len(rows)) else ""
    mkey = ("std", _cur_mode(), fn.__name__, ball, i, last_iss, count if fn is algo_cycle else 0)
    hit = _SCORE_MEMO.get(mkey)
    if hit is not None:
        return hit
    res = fn(rows, i, ball, count)
    if isinstance(res, tuple) and len(res) == 2 and isinstance(res[0], dict):
        if len(_SCORE_MEMO) >= 32768:
            # 丢弃最早一半，保留近期 100 期热点缓存
            for _k in list(_SCORE_MEMO.keys())[:16384]:
                _SCORE_MEMO.pop(_k, None)
        _SCORE_MEMO[mkey] = res
        return res
    # 容错：若某算法仍返回旧字符串格式，转成等分字典
    return {d: 1.0 for d in "0123456789"}, "算法杀号"



def _select(scores, count, rng=None, jitter=0.35):
    """确定性选出应杀号：将算法得分归一化至 [0,1]，叠加期号确定性扰动并打破平局。
    保证：保留算法核心排序特征、同期固定可复现、绝不因同分或慢窗口卡死单号。"""
    norm = _norm_score_map(scores)
    if rng is not None:
        order = sorted(
            norm,
            key=lambda d: (-(norm[d] + rng.uniform(0.0, jitter)), rng.random()),
        )
    else:
        order = sorted(norm, key=lambda d: (-norm[d], int(d)))
    picked = [d for d in order[:count]]
    return "".join(sorted(picked))


def _killed_digit(rows, algo_key, gi, ball, count, issue, position):
    """统一数字杀号入口（实盘预测与历史回测共用同一逻辑，100% 同源无错位）。
    仅使用 rows[:gi] 历史数据 + 目标期号 issue，绝不偷看未来。"""
    _ensure_h28_algos()
    iss_s = str(issue or "")
    seed = int(hashlib.sha256(("%s|%s|%s|c=%d" % (algo_key, iss_s, ball, count)).encode()).hexdigest()[:12], 16)
    if algo_key in _H28_DIGIT_MAP:
        if not gi or not rows:
            return kill_digits(iss_s, "h28|%s|%d" % (ball, count), count), "哈希28"
        fn, desc = _H28_DIGIT_MAP[algo_key]
        last_iss = rows[gi - 1]["issue"] if gi <= len(rows) else ""
        steps = max(count + 3, 6)
        hkey = ("h28", algo_key, ball, gi, last_iss, iss_s, steps)
        hit = _SCORE_MEMO.get(hkey)
        if hit is not None:
            scores, d2 = hit
        else:
            rows_hist = rows[:gi]
            scores, d2 = _h28_digit_scores(fn, desc, rows_hist, ball, count, issue=iss_s)
            if len(_SCORE_MEMO) >= 32768:
                for _k in list(_SCORE_MEMO.keys())[:16384]:
                    _SCORE_MEMO.pop(_k, None)
            _SCORE_MEMO[hkey] = (scores, d2)
        if not scores:
            return kill_digits(iss_s, "h28|%s|%d" % (ball, count), count), d2
        return _select(scores, count, _rnd.Random(seed), jitter=0.22), d2
    fn = ALGO_FN.get(algo_key) or kill_digits
    if algo_key == "random" or fn is kill_digits:
        return kill_digits(iss_s, "p|%s|%d" % (ball, count), count), "纯随机"
    if not gi or not rows:
        return kill_digits(iss_s, "p|%s|%d" % (ball, count), count), "随机"
    scores, desc = _scores_of(fn, rows, gi, ball, count)
    if not scores:
        return kill_digits(iss_s, "p|%s|%d" % (ball, count), count), desc or "随机"
    return _select(scores, count, _rnd.Random(seed), jitter=0.35), (desc or "算法杀号")


def kill_by_algo(rows, algo_key, issue_idx, ball, count):
    """用指定算法杀第 issue_idx 期（使用 rows[:issue_idx] 与目标期号）。"""
    issue = rows[issue_idx]["issue"] if (rows and issue_idx < len(rows)) else ""
    return _killed_digit(rows, algo_key, issue_idx, ball, count, issue, "")


def _kill_at(rows, algo_key, issue_idx, ball, count, position):
    """统一按算法杀第 issue_idx 期（evaluate 用），返回 (杀号字符串, 说明)。"""
    issue = rows[issue_idx]["issue"] if (rows and issue_idx < len(rows)) else ""
    return _killed_digit(rows, algo_key, issue_idx, ball, count, issue, position)


def _killed_with_issue(rows, algo_key, ball, count, issue, position):
    """当期杀号：基于完整已开历史 rows[:len(rows)] 与目标期号 issue 算出杀号，与回测 100% 同源。"""
    return _killed_digit(rows, algo_key, len(rows), ball, count, issue, position)


def spec_for(position, killed):
    """杀号 -> 下注规格 {kind, items, note}"""
    gentry = next((x for x in GROUP_DEFS if x[0] == position), None)
    if gentry:
        _pos, label, gkey, cands, kind = gentry
        # 【mk121】killed 可能是 "大单+小双" 形式（杀两组）
        ks = [x for x in str(killed).split("+") if x]
        if not ks or any(k not in cands for k in ks):
            return {"kind": "custom", "items": [], "note": "未知杀组"}
        if len(ks) == 1:
            bets = list(GROUP_BETS.get(ks[0]) or [c for c in cands if c != ks[0]])
        else:
            bets = [c for c in cands if c not in ks]
        items = [{"content": c} for c in bets]
        if len(ks) == 1:
            note = "%s：杀「%s」→ 下 %s（%d 注）" % (label, ks[0], "/".join(bets), len(bets))
        else:
            note = "%s：杀「%s」→ 下 %s（%d 注）" % (label, " + ".join(ks), "/".join(bets), len(bets))
        return {"kind": kind, "items": items, "note": note}
    if position.startswith(("a_kill", "b_kill", "c_kill")):
        ball = position[0].upper()
        cover = [n for n in "0123456789" if n not in killed]
        items = [{"content": "%s%s" % (ball, n)} for n in cover]
        note = "杀 %s → %s 位不下 %s，覆盖 %s（%d 码）" % (
            ",".join(killed), ball, ",".join(killed), "".join(cover), len(cover))
        return {"kind": "ballnum", "items": items, "note": note}
    if position.startswith("combo_kill"):
        items = []
        for ball in "ABC":
            for n in "0123456789":
                if n not in killed:
                    items.append({"content": "%s%s" % (ball, n)})
        note = "组合杀 %s → 三球均不下 %s（%d 码）" % (
            ",".join(killed), ",".join(killed), len(items))
        return {"kind": "ballnum", "items": items, "note": note}
    return {"kind": "custom", "items": [], "note": "未知位置"}


def ball_trend(rows, ball, window=30):
    """该球近 window 期的冷/热/遗漏走势标签：
    返回 {cold:[..], hot:[..], overdue:[..], last:[{d,n}]}
    - cold      : 出现次数最少的 3 个号（冷号）
    - hot       : 出现次数最多的 3 个号（热号）
    - overdue   : 距上次开出最久的 3 个号（长遗漏）
    - miss      : 每号当前遗漏期数
    """
    seg = rows[-window:] or rows
    cnt = {str(d): 0 for d in range(10)}
    for r in seg:
        val = r.get(ball)
        if val is not None:
            cnt[str(val)] += 1
    order = sorted(cnt, key=lambda d: (-cnt[d], d))
    cold = sorted(cnt, key=lambda d: (cnt[d], d))[:3]
    hot = order[:3]
    # 遗漏：从尾部往回数，找到每号上次出现位置
    last = {}
    n = len(rows)
    for d in map(str, range(10)):
        last[d] = n
    for i in range(n - 1, max(0, n - 300) - 1, -1):
        v = rows[i].get(ball)
        if v is not None and last[str(v)] == n:
            last[str(v)] = i
    miss = {d: (n - 1 - last[d]) for d in map(str, range(10))}
    overdue = sorted(miss, key=lambda d: -miss[d])[:3]
    return {"cold": cold, "hot": hot, "overdue": overdue, "miss": miss}


def evaluate(rows, position, count, balls, algo="random", lookback=100, warm=30):
    """用真实历史回放该位置，对指定算法单独回测（按彩种模式 + 按期增量 _FLAG_CACHE 缓存，严格对齐实盘口径覆盖至最新一期）。"""
    m = _cur_mode()
    tballs = tuple(balls)
    _ck = (m, _ds_key(m), "ev2", algo, position, count, tballs, lookback, warm)
    _hit = _EVAL_CACHE.get(_ck)
    if _hit is not None:
        return _hit
    total = len(rows)
    start = max(warm, total - lookback)
    flags = []
    b0 = tballs[0]
    _emiss = 0
    for i in range(start, total):
        issue = str(rows[i].get("issue"))
        fck = (m, "dig2", algo, position, count, tballs, issue)
        fhit = _FLAG_CACHE.get(fck)
        if fhit is not None:
            flags.append(fhit)
            continue
        _emiss += 1
        if (_emiss & 3) == 0:
            time.sleep(0.004)
        killed, _d = _kill_at(rows, algo, i, b0, count, position)
        drawn = [rows[i][b] for b in tballs]
        flag = 1 if all(str(x) not in killed for x in drawn) else 0
        _flag_put(fck, flag)
        flags.append(flag)
    _res = _stats_flags(flags)
    _cache_put(_EVAL_CACHE, _ck, _res)
    return _res


_BUILD_INFLIGHT_LOCK = threading.Lock()
_BUILD_INFLIGHT = {}
_LAST_BUILD_BY_MODE = {}


def build(issue=None, algo=None):
    """生成当期预测卡片：当前模式专属算法 × 每个位置 一张独立卡（按模式与数据集签名隔离缓存 + single-flight 防并发击穿）。"""
    m = _cur_mode()
    rows = _load_rows(m)
    based_on = str(rows[-1]["issue"]) if rows else ""
    if not issue:
        issue = str(int(rows[-1]["issue"]) + 1) if rows else "next"
    _bkey = (m, "issue", str(issue), based_on, _ds_key(m), algo)
    _bhit = _BUILD_CACHE.get(_bkey)
    if _bhit is not None:
        return _bhit

    # single-flight：同一 _bkey 已有线程在计算时直接等待复用结果，避免多请求重复烧 CPU/GIL
    _wait_ev = None
    _owner_ev = None
    with _BUILD_INFLIGHT_LOCK:
        _bhit = _BUILD_CACHE.get(_bkey)
        if _bhit is not None:
            return _bhit
        _wait_ev = _BUILD_INFLIGHT.get(_bkey)
        if _wait_ev is None:
            _owner_ev = threading.Event()
            _BUILD_INFLIGHT[_bkey] = _owner_ev
    if _wait_ev is not None:
        _wait_ev.wait(timeout=30.0)
        _bhit = _BUILD_CACHE.get(_bkey)
        if _bhit is not None:
            return _bhit

    try:
        pool = _active_digit_algos(m)
        algos = [a for a in pool if algo is None or a[0] == algo]
        out = []
        # 预先按球缓存走势标签（17 位置共用 a/b/c 三个球，避免重复扫描 187 次）
        _ball_tr = {b: ball_trend(rows, b) for b in ("a", "b", "c")}
        for akey, _fn, aname in algos:
            for _pi, (pos, label, series, count, balls) in enumerate(KILL_POSITIONS):
                if (_pi & 3) == 3:
                    time.sleep(0.005)
                # 每期(期号)决定杀号：保留算法特色 + 确定性抽取，保证每期变、同期固定
                killed, _d = _killed_with_issue(rows, akey, balls[0], count, str(issue), pos)
                ev = evaluate(rows, pos, count, balls, algo=akey)
                spec = spec_for(pos, killed)
                # 走势标签
                trend = {}
                if series == "combo_kill":
                    tr = [_ball_tr.get(b) or ball_trend(rows, b) for b in balls]
                    trend = {"cold": sorted(set(sum([t["cold"] for t in tr], [])), key=int)[:4],
                             "hot": sorted(set(sum([t["hot"] for t in tr], [])), key=int)[:4],
                             "overdue": sorted(set(sum([t["overdue"] for t in tr], [])), key=int)[:4]}
                else:
                    trend = _ball_tr.get(balls[0]) or ball_trend(rows, balls[0])
                out.append({
                    "algo": akey, "algoName": aname,
                    "position": pos, "label": label, "series": series,
                    "seriesLabel": SERIES_LABEL[series],
                    "planName": aname, "prediction": killed,
                    "issue": str(issue),
                    "awardRate": ev["awardRate"], "awardRate20": ev.get("awardRate20", 0.0),
                    "curLg": ev["curLg"], "curLz": ev["curLz"],
                    "histMaxLz": ev["histMaxLz"], "histMaxLg": ev.get("histMaxLg", 0),
                    "note": spec["note"],
                    "trend": trend,
                    "spec": spec,
                })
            # 主动让出 4ms GIL，确保并发 HTTP 请求与 TG 异步循环保持毫秒级响应
            time.sleep(0.004)
        try:
            out.extend(build_groups(issue, algo))
        except Exception:
            pass
        _apply_peaks(out, mode=m)
        out.sort(key=lambda x: (x["algo"], x["series"], x["position"]))
        _bval = {"issue": str(issue), "basedOn": rows[-1]["issue"] if rows else None,
                 "algos": [a[0] for a in algos],
                 "algoNames": {a[0]: a[2] for a in algos},
                 "total": len(out), "list": out}
        _cache_put(_BUILD_CACHE, _bkey, _bval)
        if algo is None:
            _LAST_BUILD_BY_MODE[m] = _bval
        return _bval
    finally:
        if _owner_ev is not None:
            with _BUILD_INFLIGHT_LOCK:
                if _BUILD_INFLIGHT.get(_bkey) is _owner_ev:
                    _BUILD_INFLIGHT.pop(_bkey, None)
            _owner_ev.set()


def build_one(algo_key, position):
    """只算「指定算法 × 指定位置」的单张卡（自定义玩法联调用，避免全量 170 位置回测拖慢）。
    返回卡片 dict 或 None。"""
    rows = _load_rows()
    if not rows:
        return None
    issue = str(int(rows[-1]["issue"]) + 1)
    rp = _rand_pool()
    if rp and rp.is_pool_algo(algo_key):
        gentry_p = next((x for x in GROUP_DEFS if x[0] == position), None)
        if gentry_p:
            _c1 = rp.build_card_one(algo_key, position, rows, issue)
            if _c1:
                _apply_peaks([_c1])
            return _c1
        entry_p = next((x for x in KILL_POSITIONS if x[0] == position), None)
        if entry_p:
            _pos, label, series, count, balls = entry_p
            killed, desc = rp.predict_digit_kill(algo_key, rows, count, issue, ball=balls[0])
            spec = spec_for(position, killed)
            lbl = pool_algo_name(algo_key) or algo_key
            # 补齐真实 100/20 期回测指标，避免自定义玩法选用编号算法杀数字时指标全为 0
            flags_p = []
            start_p = max(3, len(rows) - 100)
            for idx_p in range(start_p, len(rows)):
                kp, _ = rp.predict_digit_kill(algo_key, rows[:idx_p], count, rows[idx_p].get("issue"), ball=balls[0])
                if kp:
                    drawn_p = [rows[idx_p][b] for b in balls]
                    flags_p.append(1 if all(str(x) not in kp for x in drawn_p) else 0)
            ev_p = _stats_flags(flags_p)
            _cp = {
                "algo": algo_key, "algoName": lbl, "planName": lbl,
                "position": position, "label": label, "series": series,
                "seriesLabel": SERIES_LABEL[series], "prediction": killed, "issue": issue,
                "awardRate": ev_p["awardRate"], "awardRate20": ev_p.get("awardRate20", 0.0),
                "curLg": ev_p["curLg"], "curLz": ev_p["curLz"],
                "histMaxLz": ev_p["histMaxLz"], "histMaxLg": ev_p.get("histMaxLg", 0),
                "note": spec["note"], "trend": {"desc": desc}, "spec": spec,
            }
            _apply_peaks([_cp])
            return _cp
        return None
    if algo_key in MANUAL_GROUP_ALGOS:
        _mc = _added_group_card(rows, issue, algo_key) if position == "group_combo" else None
        if _mc:
            _apply_peaks([_mc])
        return _mc
    entry = next((x for x in KILL_POSITIONS if x[0] == position), None)
    gentry_probe = next((x for x in GROUP_DEFS if x[0] == position), None)
    if not entry and not gentry_probe:
        return None
    gentry = next((x for x in GROUP_DEFS if x[0] == position), None)
    if gentry:
        _pos, label, gkey, cands, kind = gentry
        if algo_key in _TG_DIM:
            if position != _TG_DIM[algo_key]:
                return None
            killed, _d = _tg_kill(algo_key, rows, len(rows))
            _ks2 = [x for x in str(killed or "").split("+") if x]
            if not _ks2 or any(k not in GROUP_CANDS.get(gkey, ()) for k in _ks2):
                return None
            ev = evaluate_tg(rows, algo_key, gkey, position)
        else:
            killed, _d = _killed_group(rows, algo_key, len(rows), gkey, issue, position)
            ev = evaluate_group(rows, algo_key, gkey, position)
        spec = spec_for(position, killed)
        freq = _gfreq(rows, len(rows), gkey)
        _gpool = _active_group_algos()
        _gname = next((a[1] for a in _gpool if a[0] == algo_key),
                      next((a[1] for a in GROUP_ALGOS if a[0] == algo_key), algo_key))
        _card_g = {
            "algo": algo_key,
            "algoName": _gname,
            "position": position, "label": label, "series": gkey,
            "seriesLabel": SERIES_LABEL[gkey],
            "planName": _gname,
            "prediction": killed, "issue": issue,
            "awardRate": ev["awardRate"], "awardRate20": ev.get("awardRate20", 0.0),
            "curLg": ev["curLg"], "curLz": ev["curLz"],
            "histMaxLz": ev["histMaxLz"], "histMaxLg": ev.get("histMaxLg", 0),
            "note": spec.get("note") or "", "spec": spec,
            "trend": {"freq": freq, "desc": _d}, "group": True,
        }
        _apply_peaks([_card_g])
        return _card_g
    _pos, label, series, count, balls = entry
    killed, _d = _killed_with_issue(rows, algo_key, balls[0], count, issue, position)
    ev = evaluate(rows, position, count, balls, algo=algo_key)
    spec = spec_for(position, killed)
    # 走势标签
    if series == "combo_kill":
        tr = [ball_trend(rows, b) for b in balls]
        trend = {"cold": sorted(set(sum([t["cold"] for t in tr], [])), key=int)[:4],
                 "hot": sorted(set(sum([t["hot"] for t in tr], [])), key=int)[:4],
                 "overdue": sorted(set(sum([t["overdue"] for t in tr], [])), key=int)[:4]}
    else:
        trend = ball_trend(rows, balls[0])
    _dpool = _active_digit_algos()
    _dname = next((a[2] for a in _dpool if a[0] == algo_key),
                  next((a[2] for a in ALGORITHMS if a[0] == algo_key), algo_key))
    _card_d = {
        "algo": algo_key,
        "algoName": _dname,
        "position": position, "label": label, "series": series,
        "seriesLabel": SERIES_LABEL[series],
        "planName": _dname,
        "prediction": killed, "issue": issue,
        "awardRate": ev["awardRate"], "awardRate20": ev.get("awardRate20", 0.0),
        "curLg": ev["curLg"], "curLz": ev["curLz"],
        "histMaxLz": ev["histMaxLz"], "histMaxLg": ev.get("histMaxLg", 0),
        "note": spec["note"], "trend": trend, "spec": spec,
    }
    _apply_peaks([_card_d])
    return _card_d


# ---------------------------------------------------------------------------
# 【mk122】「自动选算法」模式表：算法大厅实时筛选。
#   metric=rate → 按近 N 期胜率挑最高；metric=hit → 按连胜挑最高。
#   key 直接存在 bet_config / pair_config 的 algo 字段里，向后兼容旧值
#   （auto / rate / best / "" 等价 rate100）。
# ---------------------------------------------------------------------------
AUTO_SPECS = {
    "rate20":  {"metric": "rate", "lookback": 20,  "label": "近 20 期胜率最高"},
    "rate50":  {"metric": "rate", "lookback": 50,  "label": "近 50 期胜率最高"},
    "rate100": {"metric": "rate", "lookback": 100, "label": "近 100 期胜率最高"},
    "hitmax":  {"metric": "hit",  "lookback": 100, "label": "连胜最高"},
}
# 旧值 → 新 key（历史配置兼容）
AUTO_ALIAS = {"": "rate100", "auto": "rate100", "rate": "rate100", "best": "rate100"}

def auto_spec(mode):
    """【mk122】模式 key → spec；未知模式返回 None（表示按自定义算法处理）。"""
    k = AUTO_ALIAS.get(str(mode or "").strip(), None)
    if k:
        return AUTO_SPECS[k], k
    k2 = str(mode or "").strip()
    if k2 in AUTO_SPECS:
        return AUTO_SPECS[k2], k2
    return None, None

def _metric_value(ev, metric):
    """【mk122】从回测结果取排序指标：
    rate → 近 N 期胜率优先，再比连中/最高连中；hit → 当前连中优先，最高连中次之。
    """
    if metric == "hit":
        return (
            float(ev.get("curLg") or 0),
            float(ev.get("histMaxLg") or 0),
            float(ev.get("awardRate20") or 0),
            float(ev.get("awardRate") or 0),
        )
    return (
        float(ev.get("awardRate") or 0),
        float(ev.get("awardRate20") or 0),
        float(ev.get("curLg") or 0),
        float(ev.get("histMaxLg") or 0),
    )

def best_algo(position, lookback=100, metric="rate"):
    """【mk89/mk122/mk184】自动选最优算法（完整覆盖内置算法、手写精选杀组与 1000 编号算法池）。
    position : 杀号位置（数字位或组盘位）
    lookback : 回测口径期数（20 / 50 / 100）
    metric   : rate=按胜率最高 / hit=按连胜最高
    返回 (algo_key, value)；value 为胜率(%) 或连胜期数。
    """
    m = _cur_mode()
    rows = _load_rows(m)
    if not rows:
        return None, 0.0
    try:
        gentry = next((x for x in GROUP_DEFS if x[0] == position), None)
        if gentry:
            gkey = gentry[2]
            best, best_v = None, None
            # lookback=20 / 100 或 metric=hit：直接复用 _BUILD_CACHE 缓存的 build()，
            # 1ms 内完成全量择优（内置 + TG + 精选杀组 + 1000编号池），与算法大厅排序 100% 同源！
            if metric == "hit" or lookback <= 20 or lookback >= 100:
                # 优先命中当期缓存，若正在预热中则立即复用上一期缓存（<1ms），绝不阻塞 HTTP 请求 60 秒
                _b_fast = None
                try:
                    _iss_b = str(int(rows[-1]["issue"]) + 1) if rows else "next"
                    _bk_f = (m, "issue", _iss_b, str(rows[-1]["issue"]) if rows else "", _ds_key(m), None)
                    _b_fast = _BUILD_CACHE.get(_bk_f) or _LAST_BUILD_BY_MODE.get(m)
                except Exception:
                    _b_fast = None
                _cards_src = (_b_fast or {}).get("list") if isinstance(_b_fast, dict) else None
                if not _cards_src:
                    _cards_src = build_groups()
                for c in (_cards_src or []):
                    if c.get("position") != position:
                        continue
                    if metric == "hit":
                        v = (
                            float(c.get("curLg") or 0),
                            float(c.get("histMaxLg") or 0),
                            float(c.get("awardRate20") or 0),
                            float(c.get("awardRate") or 0),
                        )
                    elif lookback <= 20:
                        v = (
                            float(c.get("awardRate20") or 0),
                            float(c.get("awardRate") or 0),
                            float(c.get("curLg") or 0),
                            float(c.get("histMaxLg") or 0),
                        )
                    else:
                        v = (
                            float(c.get("awardRate") or 0),
                            float(c.get("awardRate20") or 0),
                            float(c.get("curLg") or 0),
                            float(c.get("histMaxLg") or 0),
                        )
                    if best_v is None or v > best_v:
                        best, best_v = c.get("algo"), v
                return best, (float(best_v[0]) if best_v else 0.0)

            # 中间窗口（如 lookback=50）：覆盖全部内置/TG/手写精选杀组 + 1000 编号池
            for a in _active_group_algos(m):
                akey50 = a[0]
                if akey50 in MANUAL_GROUP_ALGOS:
                    if position != "group_combo":
                        continue
                    try:
                        ev = _stats_flags(_eval_manual_flags(rows, akey50, lookback=lookback, warm=30))
                        v = _metric_value(ev, metric)
                    except Exception:
                        continue
                    if best_v is None or v > best_v:
                        best, best_v = akey50, v
                    continue
                _d = _TG_DIM.get(akey50)
                if _d and _d != gkey:
                    continue
                try:
                    if akey50 in _TG_DIM:
                        ev = evaluate_tg(rows, akey50, gkey, position, lookback=lookback)
                    else:
                        ev = evaluate_group(rows, akey50, gkey, position, lookback=lookback)
                    v = _metric_value(ev, metric)
                except Exception:
                    continue
                if best_v is None or v > best_v:
                    best, best_v = akey50, v

            rp = _rand_pool()
            if rp:
                try:
                    issue_str = str(int(rows[-1]["issue"]) + 1) if str(rows[-1].get("issue", "")).isdigit() else "next"
                    for c in rp.build_cards(rows, issue_str, mode=m):
                        if c.get("position") != position:
                            continue
                        r_lb = float(c.get("awardRate50") or c.get("awardRate") or 0)
                        v = (
                            r_lb,
                            float(c.get("awardRate") or 0),
                            float(c.get("curLg") or 0),
                            float(c.get("histMaxLg") or 0),
                        )
                        if best_v is None or v > best_v:
                            best, best_v = c.get("algo"), v
                except Exception:
                    pass
            return best, (float(best_v[0]) if best_v else 0.0)
        entry = next((x for x in KILL_POSITIONS if x[0] == position), None)
        if not entry:
            return None, 0.0
        _pos, _label, _series, count, balls = entry
        best, best_v = None, None
        if metric == "hit" or lookback <= 20 or lookback >= 100:
            for c in ((build() or {}).get("list") or []):
                if c.get("position") != position:
                    continue
                if metric == "hit":
                    v = (
                        float(c.get("curLg") or 0),
                        float(c.get("histMaxLg") or 0),
                        float(c.get("awardRate20") or 0),
                        float(c.get("awardRate") or 0),
                    )
                elif lookback <= 20:
                    v = (
                        float(c.get("awardRate20") or 0),
                        float(c.get("awardRate") or 0),
                        float(c.get("curLg") or 0),
                        float(c.get("histMaxLg") or 0),
                    )
                else:
                    v = (
                        float(c.get("awardRate") or 0),
                        float(c.get("awardRate20") or 0),
                        float(c.get("curLg") or 0),
                        float(c.get("histMaxLg") or 0),
                    )
                if best_v is None or v > best_v:
                    best, best_v = c.get("algo"), v
            return best, (float(best_v[0]) if best_v else 0.0)
        for a in _active_digit_algos(m):
            try:
                ev = evaluate(rows, position, count, balls, algo=a[0], lookback=lookback)
                v = _metric_value(ev, metric)
            except Exception:
                continue
            if best_v is None or v > best_v:
                best, best_v = a[0], v
        return best, (float(best_v[0]) if best_v else 0.0)
    except Exception:
        return None, 0.0

def best_algo_of(position, mode):
    """【mk122】按「自动模式」选算法。
    mode 为 AUTO_SPECS 的 key（含旧别名）；非自动模式返回 (None, 0.0, None)。
    返回 (algo_key, value, label)。
    """
    spec, key = auto_spec(mode)
    if not spec:
        return None, 0.0, None
    algo, v = best_algo(position, lookback=spec["lookback"], metric=spec["metric"])
    return algo, v, spec["label"]

def auto_modes():
    """【mk122】自动模式目录（前端下拉分区块用）。"""
    return [{"key": k, "label": v["label"], "metric": v["metric"],
             "lookback": v["lookback"]} for k, v in AUTO_SPECS.items()]

def is_auto(mode):
    """【mk122】判断是否自动模式（含旧别名）。"""
    return auto_spec(mode)[1] is not None

# ---------------------------------------------------------------------------
# 【mk123】双下拉：模式（胜率最高/连胜最高/自定义）+ 参数（期数 / 具体算法）
#   存储值仍是一个 key（rate20/rate50/rate100/hitmax/具体算法），
#   只是前端拆成两个窗口，选「连胜最高」时第二个窗口不出现。
# ---------------------------------------------------------------------------
_RATE_PARAMS = [
    {"key": "rate20", "label": "近 20 期"},
    {"key": "rate50", "label": "近 50 期"},
    {"key": "rate100", "label": "近 100 期"},
]

def auto_ui_modes():
    """【mk123】模式列表（前端第一个下拉）。params 为第二个下拉的可选项，
    空列表 = 不需要第二个下拉（如「连胜最高」）。
    """
    return [
        {"key": "rate", "label": "胜率最高", "paramLabel": "统计期数",
         "params": [dict(x) for x in _RATE_PARAMS], "paramType": "period"},
        {"key": "hit", "label": "连胜最高", "paramLabel": "",
         "params": [], "paramType": None},
        {"key": "custom", "label": "自定义算法", "paramLabel": "选择算法",
         "params": [], "paramType": "algo"},   # params 由调用方填入具体算法
    ]

def split_mode(v):
    """【mk123】存储值 → (模式, 参数)。
    rate20/rate50/rate100 → ("rate", 原值)；hitmax → ("hit", "")；其余 → ("custom", 算法key)。
    旧值（auto/rate/best/空）等价 rate100。
    """
    _spec, key = auto_spec(v)
    if key in ("rate20", "rate50", "rate100"):
        return "rate", key
    if key == "hitmax":
        return "hit", ""
    return "custom", str(v or "").strip()

def join_mode(mode, param):
    """【mk123】(模式, 参数) → 存储值。非法组合回退到 rate100。"""
    mode = str(mode or "").strip()
    param = str(param or "").strip()
    if mode == "rate":
        return param if param in ("rate20", "rate50", "rate100") else "rate100"
    if mode == "hit":
        return "hitmax"
    return param or "rate100"


def catalog():
    """随机杀号的系列 -> 玩法 两级目录（自定义玩法编辑器的下拉数据）"""
    series = []
    for skey in ("a_kill", "b_kill", "c_kill", "combo_kill"):
        positions = [{"position": p, "label": l} for p, l, s, _n, _b in KILL_POSITIONS if s == skey]
        series.append({"key": skey, "label": SERIES_LABEL[skey], "positions": positions})
    for gpos, glabel, gkey, _c, _k in GROUP_DEFS:
        series.append({"key": gkey, "label": SERIES_LABEL[gkey],
                       "positions": [{"position": gpos, "label": glabel}]})
    return series


def algorithms(mode=None):
    """算法目录（按当前彩种模式返回独立算法池，含 1000 编号随机算法）"""
    m = _cur_mode(mode)
    rp = _rand_pool()
    if m == "hash28":
        out = [{"key": a[0], "label": a[2]} for a in _active_digit_algos("hash28")]
        out += [{"key": a[0], "label": a[1]} for a in _active_group_algos("hash28")]
        if rp:
            out += [{"key": k, "label": lbl} for k, lbl, _pos in rp.list_algos("hash28")]
        return out
    out = [{"key": k, "label": label} for k, label in _added_groups.ALGORITHMS]
    out += [{"key": a[0], "label": a[2]} for a in ALGORITHMS]
    # 【TG 算法导入】TG 杀组算法也进下拉，便于用户单独筛选（否则只能靠"全部算法"里翻卡片）
    out += [{"key": a[0], "label": a[1]} for a in _AUTO_GROUP_ALGOS if a[0] in _TG_DIM]
    if rp:
        out += [{"key": k, "label": lbl} for k, lbl, _pos in rp.list_algos("jnd28")]
    return out


if __name__ == "__main__":
    import sys
    r = build(sys.argv[1] if len(sys.argv) > 1 else None)
    print("期号:", r["issue"], "基于:", r["basedOn"], "算法数:", len(r["algos"]), "卡片数:", r["total"])
    for x in r["list"]:
        print("  [%s] %-10s %s  胜率%5.1f%% 连中%d 连挂%d 史挂%d" % (
            x["algoName"], x["label"], x["prediction"], x["awardRate"], x["curLg"], x["curLz"], x["histMaxLz"]))
    if "--catalog" in sys.argv:
        print("catalog:", json.dumps(catalog(), ensure_ascii=False))
# Same immutable dataset and prefix share pure computations across hall/report readers.
from functools import lru_cache as _perf_lru
_PERF_ROWS = {}
_PERF_LOCK = threading.RLock()
def _perf_rows_key(rows):
    key=(id(rows),len(rows),str(rows[0].get('issue') if rows else ''),str(rows[-1].get('issue') if rows else ''))
    with _PERF_LOCK:
        if key not in _PERF_ROWS:
            if len(_PERF_ROWS)>=4:
                _hist_full_cached.cache_clear();_kill_cached.cache_clear();_eval_cached.cache_clear()
                _PERF_ROWS.clear()
            _PERF_ROWS[key]=rows
    return key
@_perf_lru(maxsize=8)
def _hist_full_cached(key):
    rows = _PERF_ROWS[key]
    return _xd_hist_uncached(rows, len(rows))
def _xd_hist(rows,gi):
    return _hist_full_cached(_perf_rows_key(rows))[:gi]
@_perf_lru(maxsize=8192)
def _kill_cached(key,algo,gi):
    return _tg_kill_uncached(algo,_PERF_ROWS[key],gi)
def _tg_kill(algo_key,rows,gi):
    return _kill_cached(_perf_rows_key(rows),algo_key,gi)
@_perf_lru(maxsize=1024)
def _eval_cached(key,algo,gkey,position,lookback,warm):
    return _evaluate_tg_uncached(_PERF_ROWS[key],algo,gkey,position,lookback,warm)
def evaluate_tg(rows,algo_key,gkey,position,lookback=100,warm=30):
    return dict(_eval_cached(_perf_rows_key(rows),algo_key,gkey,position,lookback,warm))

# A cold build must run once, rather than each concurrent request rebuilding it.
import functools as _perf_ft
# 增量缓存后单次计算已降到毫秒级，不再用全局锁串行化：
# 全局锁会让冷启动时所有大厅请求排队等待，反而造成“卡一辈子”。
# 这里只在「同一 key 正在计算」时去重，其余请求并行读缓存。
_INFLIGHT = {}
_INFLIGHT_LK = threading.RLock()


def _dedup_compute(fn):
    @_perf_ft.wraps(fn)
    def wrapped(*args, **kwargs):
        key = (_cur_mode(), getattr(fn, "__name__", "f"),) + tuple(map(str, args)) + tuple(
            "%s=%s" % (k, kwargs[k]) for k in sorted(kwargs))
        with _INFLIGHT_LK:
            ev = _INFLIGHT.get(key)
            if ev is None:
                ev = threading.Event()
                _INFLIGHT[key] = ev
                owner = True
            else:
                owner = False
        if not owner:
            ev.wait()
            try:
                return fn(*args, **kwargs)
            except Exception:
                raise
        try:
            return fn(*args, **kwargs)
        finally:
            with _INFLIGHT_LK:
                _INFLIGHT.pop(key, None)
            ev.set()
    return wrapped


build = _dedup_compute(build)
build_groups = _dedup_compute(build_groups)
best_algo = _dedup_compute(best_algo)
# All derived algorithms use the same transition/cold votes for a given prefix.
_hist_refs = {}
def _memo_hist_vote(fn):
    cache = {}
    @_perf_ft.wraps(fn)
    def wrapped(history,*args,**kwargs):
        first_p = history[0].get("period") if history else ""
        last_p = history[-1].get("period") if history else ""
        key=(len(history),first_p,last_p,args,tuple(sorted(kwargs.items())))
        hit=cache.get(key)
        if hit is not None:
            return hit
        value=fn(history,*args,**kwargs)
        if len(cache)>2048:cache.clear()
        cache[key]=value
        return value
    return wrapped
_xd_trend_kill = _memo_hist_vote(_xd_trend_kill)
_xd_hotcold_kill = _memo_hist_vote(_xd_hotcold_kill)
