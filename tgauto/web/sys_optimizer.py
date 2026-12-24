#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""sys_optimizer.py —— 主服务定期自动优化与运行时状态采集模块

职责：
  1. 采集当前进程（n28-api）的实时指标：PID / 运行时长 / RSS 内存 / 线程数 / 打开 FD / TG Worker 数 / 缓存规模。
  2. 提供安全的内存与缓存优化（run_optimize）：
       - 回收空闲 TG worker（可按 force_reap 控制轻度/深度）
       - 裁剪持续增长的内存缓存（_PERF_ROWS 旧数据集快照、_FLAG_CACHE 超限条目、_ODDS_CACHE）
       - 深度优化或高内存时清理可重建 LRU 缓存（如 new_html_group_algos._muhai / _groups）
       - 清理 15 分钟前的残留 .tmp 临时文件
       - 触发 Python 全代 gc.collect() + Linux glibc malloc_trim(0) 真正归还空闲堆内存给操作系统
  3. 后台定期自动优化守护线程（默认开启，每 30 分钟执行一次，可在管理后台实时调整开关与间隔）。
"""
import ctypes
import gc
import glob
import json
import os
import sys
import threading
import time

_HERE = os.path.dirname(os.path.abspath(__file__))
_TGAUTO_DIR = os.path.dirname(_HERE)
_CFG_FILE = os.path.join(_HERE, "sys_opt_config.json")
_START_TS = time.time()

_LOCK = threading.RLock()
_RUN_LOCK = threading.Lock()
_DAEMON_STARTED = False
_HISTORY = []  # 最近 25 条优化记录（新→旧）
_LAST_RUN_TS = 0.0

_DEFAULT_CFG = {
    "enabled": True,
    "interval_min": 30,
    "rss_deep_mb": 380,
}


def _rss_mb():
    """读取当前进程真实物理内存占用（VmRSS，单位 MB）。"""
    try:
        with open("/proc/self/status", "r", encoding="utf-8") as f:
            for line in f:
                if line.startswith("VmRSS:"):
                    kb = int(line.split()[1])
                    return round(kb / 1024.0, 1)
    except Exception:
        pass
    return 0.0


def _fd_count():
    try:
        return len(os.listdir("/proc/self/fd"))
    except Exception:
        return 0


def _malloc_trim():
    """通知 glibc 将空闲 arena 内存归还给操作系统。"""
    try:
        libc = ctypes.CDLL("libc.so.6")
        return bool(libc.malloc_trim(0))
    except Exception:
        return False


def load_config():
    cfg = dict(_DEFAULT_CFG)
    try:
        if os.path.isfile(_CFG_FILE):
            with open(_CFG_FILE, "r", encoding="utf-8") as f:
                raw = json.load(f)
            if isinstance(raw, dict):
                if "enabled" in raw:
                    cfg["enabled"] = bool(raw["enabled"])
                if "interval_min" in raw:
                    iv = int(raw["interval_min"] or 30)
                    cfg["interval_min"] = max(10, min(1440, iv))
                if "rss_deep_mb" in raw:
                    rm = int(raw["rss_deep_mb"] or 380)
                    cfg["rss_deep_mb"] = max(200, min(1600, rm))
    except Exception:
        pass
    return cfg


def save_config(patch):
    with _LOCK:
        cfg = load_config()
        if isinstance(patch, dict):
            if "enabled" in patch:
                cfg["enabled"] = bool(patch["enabled"])
            if "interval_min" in patch:
                iv = int(patch["interval_min"] or 30)
                cfg["interval_min"] = max(10, min(1440, iv))
            if "rss_deep_mb" in patch:
                rm = int(patch["rss_deep_mb"] or 380)
                cfg["rss_deep_mb"] = max(200, min(1600, rm))
        tmp = _CFG_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
        os.replace(tmp, _CFG_FILE)
        return cfg


def _cache_stats():
    out = {
        "flag_cache": 0,
        "perf_rows": 0,
        "odds_cache": 0,
        "tg_workers": 0,
        "muhai_cache": 0,
        "groups_cache": 0,
    }
    try:
        import random_kill as rk
        fc = getattr(rk, "_FLAG_CACHE", None)
        if isinstance(fc, dict):
            out["flag_cache"] = len(fc)
        pr = getattr(rk, "_PERF_ROWS", None)
        if isinstance(pr, dict):
            out["perf_rows"] = len(pr)
    except Exception:
        pass
    try:
        import odds_model as om
        oc = getattr(om, "_ODDS_CACHE", None)
        if isinstance(oc, dict):
            out["odds_cache"] = len(oc)
    except Exception:
        pass
    try:
        import tg_api as tgm
        wm = getattr(tgm, "_WORKERS", None)
        if isinstance(wm, dict):
            out["tg_workers"] = len(wm)
    except Exception:
        pass
    try:
        nh = sys.modules.get("new_html_group_algos")
        if nh is not None:
            if hasattr(nh, "_muhai") and hasattr(nh._muhai, "cache_info"):
                out["muhai_cache"] = nh._muhai.cache_info().currsize
            if hasattr(nh, "_groups") and hasattr(nh._groups, "cache_info"):
                out["groups_cache"] = nh._groups.cache_info().currsize
    except Exception:
        pass
    return out


def _clean_stale_tmp(max_age_sec=900):
    removed = 0
    now = time.time()
    patterns = (
        os.path.join(_HERE, "*.tmp"),
        os.path.join(_TGAUTO_DIR, "*.tmp"),
        os.path.join(_TGAUTO_DIR, "users", "*", "*.tmp"),
        os.path.join(_TGAUTO_DIR, "users", "*", "*", "*.tmp"),
    )
    for pat in patterns:
        for p in glob.glob(pat):
            try:
                if os.path.isfile(p) and (now - os.path.getmtime(p)) >= max_age_sec:
                    os.remove(p)
                    removed += 1
            except Exception:
                pass
    return removed


def run_optimize(trigger="manual", force_reap=False, deep=False, log_fn=None):
    """执行一次安全的运行时优化，返回前后对比报告。"""
    global _LAST_RUN_TS
    if not _RUN_LOCK.acquire(blocking=False):
        return {
            "ok": False,
            "busy": True,
            "msg": "优化正在进行中，请稍候",
        }
    t0 = time.time()
    try:
        cfg = load_config()
        rss_before = _rss_mb()
        threads_before = threading.active_count()
        fds_before = _fd_count()
        is_deep = bool(deep or force_reap
                       or rss_before >= float(cfg.get("rss_deep_mb") or 380))

        details = []
        reaped_tg = 0
        trimmed_caches = 0

        # 1. 回收空闲 TG worker
        try:
            import tg_api as tgm
            r = tgm.reap_idle_workers(force=bool(force_reap or fds_before >= 700))
            closed = r.get("closed") or []
            reaped_tg = len(closed)
            if reaped_tg:
                details.append("回收空闲TG连接 %d 个" % reaped_tg)
        except Exception:
            pass

        # 2. 裁剪 random_kill 历史快照与超限标志缓存（两份可能并存的模块都检查）
        for mod_name in ("random_kill",):
            rk = sys.modules.get(mod_name)
            if rk is None:
                continue
            try:
                pr = getattr(rk, "_PERF_ROWS", None)
                if isinstance(pr, dict) and len(pr) > 3:
                    # 仅保留最近 2 份数据集快照，释放历史大列表引用
                    keys = list(pr.keys())[:-2]
                    for k in keys:
                        pr.pop(k, None)
                    trimmed_caches += len(keys)
                    details.append("清理旧数据集快照 %d 份" % len(keys))
            except Exception:
                pass
            try:
                fc = getattr(rk, "_FLAG_CACHE", None)
                max_fc = 80000 if is_deep else 150000
                if isinstance(fc, dict) and len(fc) > max_fc:
                    drop_n = len(fc) - (max_fc // 2)
                    for k in list(fc.keys())[:drop_n]:
                        fc.pop(k, None)
                    trimmed_caches += drop_n
                    details.append("裁剪算法标志缓存 %d 条" % drop_n)
            except Exception:
                pass
            if is_deep:
                for fn_name in ("_hist_full_cached", "_kill_cached", "_eval_cached"):
                    fn = getattr(rk, fn_name, None)
                    if fn is not None and hasattr(fn, "cache_clear"):
                        try:
                            sz = fn.cache_info().currsize
                            if sz > 0:
                                fn.cache_clear()
                                trimmed_caches += sz
                        except Exception:
                            pass

        # 3. 清理赔率缓存（下次读自动按需重建）
        try:
            om = sys.modules.get("odds_model")
            oc = getattr(om, "_ODDS_CACHE", None) if om is not None else None
            if isinstance(oc, dict) and oc:
                n_oc = len(oc)
                oc.clear()
                trimmed_caches += n_oc
        except Exception:
            pass

        # 4. 深度/高内存时清理可重建的大 LRU 缓存
        if is_deep:
            try:
                nh = sys.modules.get("new_html_group_algos")
                if nh is not None:
                    cleared = 0
                    for fn_name in ("_muhai", "_groups"):
                        fn = getattr(nh, fn_name, None)
                        if fn is not None and hasattr(fn, "cache_clear"):
                            sz = fn.cache_info().currsize
                            if sz > 0:
                                fn.cache_clear()
                                cleared += sz
                    if cleared:
                        trimmed_caches += cleared
                        details.append("清理算法LRU缓存 %d 条" % cleared)
            except Exception:
                pass

        # 5. 清理残留 .tmp 文件
        tmp_removed = _clean_stale_tmp(900)
        if tmp_removed:
            details.append("清理残留临时文件 %d 个" % tmp_removed)

        # 6. Python GC + glibc malloc_trim 归还内存给操作系统
        collected = 0
        for gen in (0, 1, 2):
            collected += gc.collect(gen)
        trimmed_os = _malloc_trim()

        rss_after = _rss_mb()
        threads_after = threading.active_count()
        fds_after = _fd_count()
        freed_mb = round(rss_before - rss_after, 1)
        cost_ms = int((time.time() - t0) * 1000)

        if not details:
            details.append("GC回收 %d 对象%s" % (collected, " / 已归还OS内存" if trimmed_os else ""))
        else:
            details.append("GC回收 %d 对象" % collected)

        rec = {
            "ok": True,
            "ts": int(time.time()),
            "trigger": str(trigger),
            "deep": is_deep,
            "rss_before_mb": rss_before,
            "rss_after_mb": rss_after,
            "freed_mb": freed_mb,
            "threads_before": threads_before,
            "threads_after": threads_after,
            "fds_before": fds_before,
            "fds_after": fds_after,
            "reaped_tg": reaped_tg,
            "trimmed_caches": trimmed_caches,
            "tmp_removed": tmp_removed,
            "gc_collected": collected,
            "malloc_trimmed": trimmed_os,
            "cost_ms": cost_ms,
            "summary": "；".join(details),
        }
        with _LOCK:
            _LAST_RUN_TS = time.time()
            _HISTORY.insert(0, rec)
            del _HISTORY[25:]
        if callable(log_fn):
            try:
                log_fn("[系统优化][%s] 内存 %.1fMB→%.1fMB（释放 %.1fMB）| %s | %dms"
                       % (trigger, rss_before, rss_after, freed_mb, rec["summary"], cost_ms), "info")
            except Exception:
                pass
        return rec
    finally:
        _RUN_LOCK.release()


def get_status(extra=None):
    cfg = load_config()
    with _LOCK:
        hist = list(_HISTORY[:15])
        last_ts = _LAST_RUN_TS
    iv_sec = int(cfg.get("interval_min") or 30) * 60
    next_ts = 0
    if cfg.get("enabled"):
        base = last_ts if last_ts > 0 else _START_TS
        next_ts = int(base + iv_sec)
    data = {
        "pid": os.getpid(),
        "uptime_sec": int(time.time() - _START_TS),
        "rss_mb": _rss_mb(),
        "threads": threading.active_count(),
        "fds": _fd_count(),
        "caches": _cache_stats(),
        "optimizer": {
            "enabled": bool(cfg.get("enabled")),
            "interval_min": int(cfg.get("interval_min") or 30),
            "rss_deep_mb": int(cfg.get("rss_deep_mb") or 380),
            "last_run": hist[0] if hist else None,
            "next_run_ts": next_ts,
            "history": hist,
        },
    }
    if isinstance(extra, dict):
        data.update(extra)
    return data


def start_daemon(log_fn=None):
    global _DAEMON_STARTED
    with _LOCK:
        if _DAEMON_STARTED:
            return False
        _DAEMON_STARTED = True

    def _loop():
        # 启动后至少等待 10 分钟或配置的间隔再执行首次自动优化
        last_chk = time.time()
        while True:
            time.sleep(30)
            try:
                cfg = load_config()
                if not cfg.get("enabled"):
                    continue
                iv_sec = max(600, int(cfg.get("interval_min") or 30) * 60)
                with _LOCK:
                    ref_ts = _LAST_RUN_TS if _LAST_RUN_TS > 0 else last_chk
                if (time.time() - ref_ts) >= iv_sec:
                    run_optimize(trigger="auto", force_reap=False, deep=False, log_fn=log_fn)
                    last_chk = time.time()
            except Exception:
                pass

    t = threading.Thread(target=_loop, name="sys-optimizer", daemon=True)
    t.start()
    return True
