# -*- coding: utf-8 -*-
"""n28_engine.py —— N28 内置预测算法引擎

设计原则（重要）：
  1. 严格时序：预测第 T 期时，只允许用第 0..T-1 期的数据，绝不偷看未来。
  2. 数据说话：每个算法都必须经过回测，胜率是实测值，不是编的。
  3. 诚实：算法不改变数学期望。本引擎的价值在于「用统计手段选覆盖/控方差」，
     不是「预测随机数」。回测结果会如实暴露哪些算法没用。

提供的算法（都是真实可解释的统计方法）：
  - uniform   均匀下注（对照组，代表真正的随机基线）
  - freq_hot  近期热号
  - freq_cold 近期冷号
  - miss_long 长遗漏优先
  - markov    一阶马尔可夫转移
  - bayes     贝叶斯平滑频率
  - ensemble  综合投票（多信号融合）
"""
import json
import math
import os
import threading
from collections import Counter, defaultdict

# 数据集读写锁（开奖轮询逐期追加 + 定时全量刷新 会并发写同一文件）
_DS_LOCK = threading.RLock()

HERE = os.path.dirname(os.path.abspath(__file__))

# ---------------------------------------------------------------------------
# 和值理论分布（a,b,c 独立均匀 0-9）
# ---------------------------------------------------------------------------
def sum_dist():
    c = Counter()
    for a in range(10):
        for b in range(10):
            for cc in range(10):
                c[a + b + cc] += 1
    return {k: v / 1000.0 for k, v in c.items()}


SUM_DIST = sum_dist()
SERIES = [r.strip() for r in os.environ.get("N28_ANALOG_SERIES", "").split(",") if r.strip()]


# ---------------------------------------------------------------------------
# 数据
# ---------------------------------------------------------------------------
DATASET = os.path.join(HERE, "pc28_dataset.json")
HASH28_DATASET = os.path.join(HERE, "hash28_dataset.json")


def _cur_mode(mode=None):
    if mode:
        m = str(mode).strip().lower()
        return m if m in ("jnd28", "hash28") else "jnd28"
    try:
        import user_ctx as _uc
        return _uc.get_mode()
    except Exception:
        return "jnd28"


def dataset_path(mode=None):
    return HASH28_DATASET if _cur_mode(mode) == "hash28" else DATASET


_DS_LOAD_LOCK = __import__("threading").RLock()
_DS_LOAD_CACHE = {}   # path -> (sig, rows_tuple)
_DS_META_CACHE = {}   # path -> (sig, meta_dict)


def load_dataset(path=None, mode=None):
    """加载指定模式的开奖数据，按时间正序返回 [{issue,t,a,b,c,s,...}]（带 (mtime_ns,size) 内存缓存）。"""
    if path in ("jnd28", "hash28") and mode is None:
        mode = path
        path = None
    path = path or dataset_path(mode)
    try:
        st = os.stat(path)
        sig = (getattr(st, "st_mtime_ns", st.st_mtime), st.st_size)
    except FileNotFoundError:
        return []
    except Exception:
        return []
    with _DS_LOAD_LOCK:
        hit = _DS_LOAD_CACHE.get(path)
        if hit is not None and hit[0] == sig:
            return list(hit[1])
    with open(path, encoding="utf-8") as f:
        d = json.load(f)
    rows = d.get("rows") if isinstance(d, dict) else d
    rows = [r for r in (rows or []) if all(k in r for k in ("a", "b", "c", "s"))]
    rows.sort(key=lambda x: int(x["issue"]) if str(x["issue"]).isdigit() else 0)
    with _DS_LOAD_LOCK:
        _DS_LOAD_CACHE[path] = (sig, tuple(rows))
        if isinstance(d, dict):
            _DS_META_CACHE[path] = (sig, {
                "count": len(rows),
                "from": rows[0]["issue"] if rows else None,
                "to": rows[-1]["issue"] if rows else None,
                "updatedAt": d.get("updatedAt"),
            })
    return rows


def dataset_meta(mode=None):
    """数据集概况：条数、期号范围、上次刷新时间（带内存缓存）。"""
    p = dataset_path(mode)
    try:
        st = os.stat(p)
        sig = (getattr(st, "st_mtime_ns", st.st_mtime), st.st_size)
    except Exception:
        return {"count": 0, "from": None, "to": None, "updatedAt": None}
    with _DS_LOAD_LOCK:
        mhit = _DS_META_CACHE.get(p)
        if mhit is not None and mhit[0] == sig:
            return dict(mhit[1])
    try:
        with open(p, encoding="utf-8") as f:
            d = json.load(f)
    except Exception:
        return {"count": 0, "from": None, "to": None, "updatedAt": None}
    rows = d.get("rows") or []
    meta = {
        "count": len(rows),
        "from": rows[0]["issue"] if rows else None,
        "to": rows[-1]["issue"] if rows else None,
        "updatedAt": d.get("updatedAt"),
    }
    with _DS_LOAD_LOCK:
        _DS_META_CACHE[p] = (sig, dict(meta))
    return meta


def _norm_rows(raw):
    """把各种格式的开奖记录统一成 {issue,t,a,b,c,s}（保留哈希28可选哈希元数据）。"""
    out = []
    for it in (raw or []):
        if not isinstance(it, dict):
            continue
        iss = it.get("id") or it.get("qishu") or it.get("issue")
        a = it.get("yi", it.get("num1"))
        b = it.get("er", it.get("num2"))
        c = it.get("san", it.get("num3"))
        s = it.get("he", it.get("sum"))
        try:
            a, b, c = int(a), int(b), int(c)
        except Exception:
            continue
        if s is None:
            s = a + b + c
        rec = {"issue": str(iss),
               "t": it.get("shijian") or it.get("time") or "",
               "a": a, "b": b, "c": c, "s": int(s)}
        for extra in ("md5", "eth_hash", "tron_hash", "eth_block", "tron_block", "source"):
            if it.get(extra) not in (None, ""):
                rec[extra] = it[extra]
        out.append(rec)
    return out


def refresh_dataset(mode=None):
    """拉取对应模式的最新开奖并合并进该模式独立数据集。"""
    import sys as _sys
    if HERE not in _sys.path:
        _sys.path.insert(0, HERE)
    m = _cur_mode(mode)
    p = dataset_path(m)
    got = []
    err = None

    try:
        with open(p, encoding="utf-8") as f:
            d = json.load(f)
        old = d.get("rows") or []
    except Exception:
        old = []

    try:
        import pc28_source as S
        if m == "hash28":
            try:
                import hash28_source as H28
                # 直接通过高速主接口单次拉取最新 1000 期（自动补缺与冷启动回填，异常自动退回频道翻页）
                bf = H28.fetch_history_backfill(target_count=1000, max_pages=30)
                got = _norm_rows(bf)
                if not got:
                    h = S.get_history(game_type="hash28", limit=1000)
                    got = _norm_rows(h)
            except Exception as e:
                err = repr(e)
        else:
            for lim in (500, 200, 100):
                try:
                    h = S.get_history(game_type="jnd28", limit=lim)
                    got = _norm_rows(h if isinstance(h, list) else (h or {}).get("data"))
                    if got:
                        break
                except Exception as e:
                    err = repr(e)
    except Exception as e:
        err = "导入 pc28_source 失败: %r" % (e,)

    seen = {}
    for r in old + got:
        seen[str(r["issue"])] = r
    merged = sorted(seen.values(),
                    key=lambda x: int(x["issue"]) if str(x["issue"]).isdigit() else 0)
    added = max(0, len(merged) - len(old))
    changed = (added > 0) or (bool(merged) and (not old or str(merged[-1].get("issue")) != str(old[-1].get("issue"))))
    if changed:
        with _DS_LOCK:
            _write_dataset(merged, mode=m)
    return {"fetched": len(got), "added": added, "changed": changed, "total": len(merged), "err": err, "mode": m}


def _write_dataset(rows, mode=None):
    """原子写数据集（.tmp + os.replace），并即时同步内存缓存，避免并发读到旧数据或反复重载。"""
    import time as _t
    p = dataset_path(mode)
    ts = int(_t.time())
    tmp = "%s.%d.%d.tmp" % (p, os.getpid(), threading.get_ident())
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"count": len(rows), "updatedAt": ts, "rows": rows},
                  f, ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp, p)
    try:
        st = os.stat(p)
        sig = (getattr(st, "st_mtime_ns", st.st_mtime), st.st_size)
        with _DS_LOAD_LOCK:
            _DS_LOAD_CACHE[p] = (sig, tuple(rows))
            _DS_META_CACHE[p] = (sig, {
                "count": len(rows),
                "from": rows[0]["issue"] if rows else None,
                "to": rows[-1]["issue"] if rows else None,
                "updatedAt": ts,
            })
    except Exception:
        pass


def append_row(row, mode=None):
    """把刚开的一期追加进对应模式的数据集（按期号去重，优先复用内存缓存，毫秒级原子写）。"""
    if not isinstance(row, dict):
        return False
    iss = row.get("issue")
    if iss in (None, ""):
        return False
    try:
        a, b, c = int(row.get("a")), int(row.get("b")), int(row.get("c"))
    except Exception:
        return False
    s = row.get("s")
    if s is None:
        s = a + b + c
    try:
        s = int(s)
    except Exception:
        s = a + b + c
    rec = {"issue": str(iss), "t": row.get("t") or "",
           "a": a, "b": b, "c": c, "s": s}
    for extra in ("md5", "eth_hash", "tron_hash", "eth_block", "tron_block", "source"):
        if row.get(extra) not in (None, ""):
            rec[extra] = row[extra]
    m = _cur_mode(mode)
    p = dataset_path(m)
    iss_s = str(iss)
    with _DS_LOCK:
        old = None
        try:
            st = os.stat(p)
            sig = (getattr(st, "st_mtime_ns", st.st_mtime), st.st_size)
            with _DS_LOAD_LOCK:
                hit = _DS_LOAD_CACHE.get(p)
                if hit is not None and hit[0] == sig:
                    old = list(hit[1])
        except Exception:
            old = None
        if old is None:
            try:
                with open(p, encoding="utf-8") as f:
                    d = json.load(f)
                old = d.get("rows") or []
            except Exception:
                old = []
        # 快路径：最新一期直接顺序追加，避免每次重建 25000 条 dict 与全量排序
        if old and str(old[-1].get("issue")) == iss_s:
            return False
        if old and iss_s.isdigit() and str(old[-1].get("issue", "")).isdigit() and int(iss_s) > int(old[-1]["issue"]):
            merged = list(old)
            merged.append(rec)
        else:
            seen = {str(r.get("issue")): r for r in old}
            if iss_s in seen:
                return False
            seen[iss_s] = rec
            merged = sorted(seen.values(),
                            key=lambda x: int(x["issue"]) if str(x["issue"]).isdigit() else 0)
        _write_dataset(merged, mode=m)
    return True




# ---------------------------------------------------------------------------
# 算法：每个都返回 {选项: 得分}，得分越高表示越看好
# 约定：scores 需归一化为概率（sum=1），便于统一比较和计算期望
# ---------------------------------------------------------------------------
def _norm(sc):
    tot = sum(max(0.0, v) for v in sc.values())
    if tot <= 0:
        n = len(sc) or 1
        return {k: 1.0 / n for k in sc}
    return {k: max(0.0, v) / tot for k, v in sc.items()}


def alg_uniform(rows, offset, cfg):
    """均匀 —— 对照组。代表「随机数没有可利用信息」这个真实基线。"""
    return _norm({i: 1.0 for i in range(10)})


def alg_freq_hot(rows, offset, cfg):
    """热号：统计窗口内某数字出现次数，越多越看好"""
    w = cfg.get("window", 30)
    hist = rows[max(0, offset - w):offset]
    cnt = Counter(r["a"] for r in hist)
    return _norm({i: cnt.get(i, 0) + 1.0 for i in range(10)})


def alg_freq_cold(rows, offset, cfg):
    """冷号：窗口内出现越少越看好（逆势逻辑）"""
    w = cfg.get("window", 30)
    hist = rows[max(0, offset - w):offset]
    cnt = Counter(r["a"] for r in hist)
    return _norm({i: (w + 10) - cnt.get(i, 0) for i in range(10)})


def alg_miss_long(rows, offset, cfg):
    """长遗漏：越久没出越看好"""
    hist = rows[max(0, offset - 200):offset]
    miss = {i: 0 for i in range(10)}
    for r in reversed(hist):
        for i in range(10):
            if i == r["a"]:
                pass
    miss = {i: 0 for i in range(10)}
    found = set()
    for r in reversed(hist):
        for i in range(10):
            if i not in found:
                miss[i] += 1
        if r["a"] not in found:
            found.add(r["a"])
            miss[r["a"]] = 0
    return _norm({i: miss[i] + 1.0 for i in range(10)})


def alg_markov(rows, offset, cfg):
    """一阶马尔可夫：看上期数字之后历史上最常跟出什么"""
    hist = rows[max(0, offset - 400):offset]
    if len(hist) < 30:
        return alg_uniform(rows, offset, cfg)
    trans = defaultdict(Counter)
    for i in range(1, len(hist)):
        trans[hist[i - 1]["a"]][hist[i]["a"]] += 1
    cur = hist[-1]["a"]
    row = trans.get(cur) or {}
    if not row:
        return _norm({i: 1.0 for i in range(10)})
    return _norm({i: row.get(i, 0) + 0.5 for i in range(10)})


def alg_bayes(rows, offset, cfg):
    """贝叶斯平滑频率：Laplace 平滑，避免小样本极端值"""
    w = cfg.get("window", 60)
    hist = rows[max(0, offset - w):offset]
    cnt = Counter(r["a"] for r in hist)
    alpha = cfg.get("alpha", 1.0)
    return _norm({i: cnt.get(i, 0) + alpha for i in range(10)})


def alg_ensemble(rows, offset, cfg):
    """融合：热号 + 冷号 + 遗漏 + 马尔可夫 的加权投票"""
    parts = [
        (alg_freq_hot(rows, offset, {"window": 20}), 0.25),
        (alg_freq_cold(rows, offset, {"window": 30}), 0.20),
        (alg_miss_long(rows, offset, cfg), 0.25),
        (alg_markov(rows, offset, cfg), 0.30),
    ]
    acc = {i: 0.0 for i in range(10)}
    for sc, w in parts:
        for i, v in sc.items():
            acc[i] += v * w
    return _norm(acc)


ALGOS = {
    "uniform":   {"name": "均匀基线", "fn": alg_uniform, "desc": "随机对照，检验其他算法是否真的更优"},
    "freq_hot":  {"name": "热号追踪", "fn": alg_freq_hot, "desc": "近期出现最多的数字"},
    "freq_cold": {"name": "冷号回补", "fn": alg_freq_cold, "desc": "近期出现最少的数字"},
    "miss_long": {"name": "长遗漏", "fn": alg_miss_long, "desc": "遗漏最久的数字"},
    "markov":    {"name": "马尔可夫", "fn": alg_markov, "desc": "根据上期数字的转移规律"},
    "bayes":     {"name": "贝叶斯平滑", "fn": alg_bayes, "desc": "平滑后的频率估计"},
    "ensemble":  {"name": "融合投票", "fn": alg_ensemble, "desc": "多信号加权融合"},
}


# ---------------------------------------------------------------------------
# 选号策略：从得分里挑出「覆盖哪几个数」
# ---------------------------------------------------------------------------
def pick_numbers(scores, cover):
    """按得分从高到低取 cover 个数字"""
    ranked = sorted(scores.items(), key=lambda x: -x[1])
    return sorted(int(k) for k, _v in ranked[:cover])


# ---------------------------------------------------------------------------
# 回测：严格滚动，只用历史
# ---------------------------------------------------------------------------
def backtest(algo_key, rows, cover=7, start_frac=0.3, min_window=50, cfg=None, mode=None):
    """滚动回测：对第 T 期预测，只用 0..T-1 期数据

    返回 dict：命中率、期望收益、盈亏曲线等
    """
    cfg = cfg or {}
    pool = algos_for(mode)
    if algo_key in pool:
        fn = pool[algo_key]["fn"]
    elif algo_key in ALGOS:
        fn = ALGOS[algo_key]["fn"]
    else:
        fn = alg_uniform
    n = len(rows)
    begin = max(min_window, int(n * start_frac))

    hits = 0
    total = 0
    profit = 0.0
    bet = 1.0
    odds = 9.98
    curve = []
    hit_flags = []

    for offset in range(begin, n):
        scores = fn(rows, offset, cfg)
        nums = pick_numbers(scores, cover)
        actual = rows[offset]["a"]
        ok = actual in nums
        hits += 1 if ok else 0
        total += 1
        hit_flags.append(1 if ok else 0)
        # 覆盖 cover 个号，每个下注 1 单位；命中则中奖号赔 9.98，其余全亏
        pnl = (odds - cover) if ok else (-cover)
        profit += pnl * bet
        if total % 10 == 0:
            curve.append(round(profit, 2))

    hit_rate = hits / total if total else 0.0
    theo = cover / 10.0                      # 理论上随机覆盖 cover/10 的命中率
    se = math.sqrt(theo * (1 - theo) / total) if total else 0
    z = (hit_rate - theo) / se if se else 0.0

    # 最大回撤
    peak = 0.0
    mdd = 0.0
    for p in curve:
        peak = max(peak, p)
        mdd = min(mdd, p - peak)

    # 连中 / 连挂
    cur_lg = 0
    for f in reversed(hit_flags):
        if f:
            cur_lg += 1
        else:
            break
    cur_lz = 0
    for f in reversed(hit_flags):
        if not f:
            cur_lz += 1
        else:
            break
    hist_lz = 0
    run_lz = 0
    for f in hit_flags:
        if f:
            run_lz = 0
        else:
            run_lz += 1
            hist_lz = max(hist_lz, run_lz)

    # 当前该算法看好的号码
    cur_nums = pick_numbers(fn(rows, len(rows), cfg), cover)

    # 理论EV校验：覆盖 cover 码，命中概率 cover/10
    ev_per_round = (cover / 10.0) * (odds - cover) + (1 - cover / 10.0) * (-cover)

    return {
        "algo": algo_key,
        "name": (pool.get(algo_key) or ALGOS.get(algo_key) or {}).get("name", algo_key),
        "cover": cover,
        "rounds": total,
        "hits": hits,
        "hitRate": round(hit_rate, 4),
        "theoryRate": round(theo, 4),
        "z": round(z, 3),
        "significant": abs(z) > 1.96,
        "profit": round(profit, 2),
        "evPerRound": round(ev_per_round, 4),
        "curLg": cur_lg,
        "curLz": cur_lz,
        "histMaxLz": hist_lz,
        "numbers": cur_nums,
        "numbersText": "".join(str(n) for n in cur_nums),
        "roi": round(profit / (total * bet) / cover * 100, 3) if total else 0.0,
        "maxDrawdown": round(mdd, 2),
        "curve": curve,
    }


def algos_for(mode=None):
    """按模式返回专属算法表（jnd28 与 hash28 使用完全独立的算法集）。"""
    if _cur_mode(mode) == "hash28":
        try:
            import hash28_algos as _HA
            return _HA.HASH28_N28_ALGOS
        except Exception:
            pass
    return ALGOS


def compare(rows, cover=7, start_frac=0.3, cfg=None, min_window=50, mode=None):
    """把当前模式的所有算法放在同一份数据上比"""
    out = []
    pool = algos_for(mode)
    for k in pool:
        out.append(backtest(k, rows, cover=cover, start_frac=start_frac,
                            min_window=min_window, cfg=cfg, mode=mode))
    out.sort(key=lambda x: -x["hitRate"])
    return out


# ---------------------------------------------------------------------------
# 当期预测
# ---------------------------------------------------------------------------
def predict(rows, algo_key="ensemble", cover=7, cfg=None, mode=None):
    """用全部历史预测下一期（返回推荐覆盖的数字 + 每个数字的概率）"""
    cfg = cfg or {}
    pool = algos_for(mode)
    default_key = next(iter(pool.keys()))
    if algo_key not in pool:
        algo_key = default_key
    fn = pool[algo_key]["fn"]
    scores = fn(rows, len(rows), cfg)
    ranked = sorted(scores.items(), key=lambda x: -x[1])
    nums = sorted(int(k) for k, _ in ranked[:cover])
    return {
        "algo": algo_key,
        "name": pool.get(algo_key, {}).get("name", algo_key),
        "cover": cover,
        "numbers": nums,
        "scores": [{"n": int(k), "p": round(float(v), 4)} for k, v in ranked],
        "basedOnIssue": rows[-1]["issue"] if rows else None,
        "basedOnCount": len(rows),
    }


def predict_by_issue(rows, issue, algo_key="ensemble", cover=7, cfg=None, mode=None):
    """按「期号」产生预测 —— 保证每期都不一样，且同一期结果可复现。"""
    import hashlib
    import random as _rnd
    cfg = cfg or {}
    pool = algos_for(mode)
    default_key = next(iter(pool.keys()))
    if algo_key not in pool:
        algo_key = default_key
    fn = pool[algo_key]["fn"]
    scores = fn(rows, len(rows), cfg)

    seed_src = "%s|%s|%s|%d|%s" % (_cur_mode(mode), issue, algo_key, cover, rows[-1]["issue"] if rows else "")
    seed = int(hashlib.sha256(seed_src.encode()).hexdigest()[:16], 16)
    rnd = _rnd.Random(seed)

    jitter = cfg.get("jitter", 0.05)
    adj = {}
    for k, v in scores.items():
        adj[k] = max(0.0, float(v) + rnd.uniform(-jitter, jitter))

    ranked = sorted(adj.items(), key=lambda x: -x[1])
    nums = sorted(int(k) for k, _v in ranked[:cover])

    raw_ranked = sorted(scores.items(), key=lambda x: -x[1])
    return {
        "algo": algo_key,
        "name": pool.get(algo_key, {}).get("name", algo_key),
        "cover": cover,
        "issue": str(issue),
        "numbers": nums,
        "scores": [{"n": int(k), "p": round(float(v), 4)} for k, v in raw_ranked],
        "seed": seed,
        "jitter": jitter,
        "basedOnIssue": rows[-1]["issue"] if rows else None,
        "basedOnCount": len(rows),
    }


if __name__ == "__main__":
    rows = load_dataset()
    print("数据 %d 条 (期号 %s ~ %s)" % (len(rows), rows[0]["issue"], rows[-1]["issue"]))
    print()
    print("=" * 78)
    print("回测对比（覆盖 7 码，赔率 9.98，从 30% 处开始滚动）")
    print("=" * 78)
    print("%-12s %6s %8s %8s %7s %9s %10s" % (
        "算法", "期数", "命中率", "理论", "z值", "盈亏", "最大回撤"))
    for r in compare(rows, cover=7):
        flag = "★" if r["significant"] else " "
        print("%-12s %6d %7.2f%% %7.2f%% %+6.2f%s %+9.1f %10.1f" % (
            r["name"], r["rounds"], r["hitRate"] * 100, r["theoryRate"] * 100,
            r["z"], flag, r["profit"], r["maxDrawdown"]))
    print()
    print("理论EV/期(覆盖7码) = %.4f  <- 负值说明长期必亏，这是抽水决定的" % (
        backtest("uniform", rows, cover=7)["evPerRound"]))