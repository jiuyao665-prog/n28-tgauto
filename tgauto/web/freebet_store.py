# -*- coding: utf-8 -*-
"""freebet_store.py —— 引擎独立模块「自定义玩法」（多任务并行版）

允许用户创建多个自定义命名的下注任务并同时并行运行，完全不依靠算法：
- 每个任务独立配置：名称、开关、任意下注内容（单组/双组/龙虎合/极值/边中/特殊盘/单球/和值/自定义文本）、
  首期金额、倍投方式（平注/自定义阶梯/翻倍/固定加成）、独立连输状态与独立结算。
- 向下兼容旧版单任务 freebet_config.json（自动迁移为 tasks[0]）。

存储：freebet_config.json（按用户 + 彩种模式自动隔离）
"""
import json
import math
import os
import threading
import time

try:
    import user_ctx as _uc
except Exception:
    _uc = None

try:
    import betfmt
except Exception:
    betfmt = None

try:
    import custom_play as _cp
except Exception:
    _cp = None

try:
    import refund_rules as _rr
except Exception:
    _rr = None

HERE = os.path.dirname(os.path.abspath(__file__))
_LOCK = threading.RLock()
_CHASE_MODES = ("none", "custom", "double", "fixed")
_FORBID = ("押",)
LOOP_MAX = 999999
MAX_TASKS = 20
_SEQ = [0]


def _new_id():
    _SEQ[0] = (_SEQ[0] + 1) % 100000
    return "fbt%d%05d" % (int(time.time() * 1000), _SEQ[0])


def _store():
    if _uc is not None:
        try:
            return _uc.path_of("freebet_config.json")
        except Exception:
            pass
    return os.path.join(HERE, "freebet_config.json")


def _int_stake(v, min_pos=1):
    if betfmt is not None and hasattr(betfmt, "int_stake"):
        return betfmt.int_stake(v, min_pos=min_pos)
    try:
        fv = float(v)
    except Exception:
        return 0
    if not math.isfinite(fv) or fv <= 0:
        return 0
    return max(int(min_pos), int(math.floor(fv + 0.5 + 1e-9)))


def _fmt_amt(v):
    return str(_int_stake(v, min_pos=0))


def _parse_tokens(raw):
    if isinstance(raw, list):
        src = []
        for x in raw:
            s = str((x.get("content") if isinstance(x, dict) else x) or "").strip()
            if s:
                src.append(s)
    else:
        txt = str(raw or "")
        for sep in ("\uff0c", "\u3001", "\uff1b", ",", ";", "\n", "\t"):
            txt = txt.replace(sep, " ")
        src = [t.strip() for t in txt.split() if t.strip()]
    out, seen = [], set()
    for t in src:
        if any(f in t for f in _FORBID):
            continue
        if t in seen:
            continue
        seen.add(t)
        out.append(t)
    return out[:50]


def _parse_levels(raw):
    if isinstance(raw, str):
        for sep in ("\uff0c", "\u3001", "\uff1b", ";", "\n", "\t", " "):
            raw = raw.replace(sep, ",")
        raw = raw.split(",")
    if not isinstance(raw, list):
        return []
    out = []
    for x in raw:
        try:
            v = _int_stake(float(str(x).strip()), min_pos=1)
            if v > 0:
                out.append(v)
        except Exception:
            continue
    return out[:30]


def _blank_task(idx=1):
    return {
        "id": _new_id(),
        "name": "投注任务%d" % idx,
        "enabled": True,
        "items": [],
        "amount": 100,
        "chase": {
            "enabled": False,
            "mode": "none",
            "value": 2.0,
            "levels": [],
            "maxStake": 0,
            "maxLose": 11,
            "triggerLose": 1,
        },
        "state": {"lose": 0, "level": 0, "cum": 0.0},
        "lastBet": None,
        "pendingSettle": [],
    }


def _norm_task(raw, idx=1):
    t = _blank_task(idx)
    if isinstance(raw, dict):
        if raw.get("id"):
            t["id"] = str(raw["id"])[:40]
        nm = str(raw.get("name") or "").strip()
        if nm:
            t["name"] = nm[:24]
        if "enabled" in raw:
            t["enabled"] = bool(raw.get("enabled"))
        t["items"] = _parse_tokens(raw.get("items") or [])
        t["amount"] = _int_stake(raw.get("amount") or 100, min_pos=1) or 100
        if isinstance(raw.get("chase"), dict):
            t["chase"].update(raw["chase"])
        if isinstance(raw.get("state"), dict):
            t["state"].update(raw["state"])
        if isinstance(raw.get("lastBet"), dict):
            t["lastBet"] = raw["lastBet"]
        if isinstance(raw.get("pendingSettle"), list):
            t["pendingSettle"] = [x for x in raw["pendingSettle"] if isinstance(x, dict)][-20:]
    ch = t["chase"]
    if ch.get("mode") not in _CHASE_MODES:
        ch["mode"] = "none"
    ch["enabled"] = (ch["mode"] != "none")
    ch["levels"] = _parse_levels(ch.get("levels") or [])
    try:
        ch["value"] = max(0.1, float(ch.get("value") or 2.0))
    except Exception:
        ch["value"] = 2.0
    try:
        ms = float(ch.get("maxStake") or 0)
        ch["maxStake"] = _int_stake(ms, min_pos=0) if ms > 0 else 0
    except Exception:
        ch["maxStake"] = 0
    if ch["mode"] == "custom" and ch["levels"]:
        t["amount"] = ch["levels"][0]
        ch["maxLose"] = LOOP_MAX
        ch["maxStake"] = 0
    else:
        ch["maxLose"] = max(1, int(ch.get("maxLose") or 11))
    ch["triggerLose"] = max(1, int(ch.get("triggerLose") or 1))
    st = t["state"]
    st["lose"] = max(0, int(st.get("lose") or 0))
    st["level"] = max(0, int(st.get("level") or 0))
    st["cum"] = round(float(st.get("cum") or 0.0), 2)
    return t


def _blank():
    return {
        "enabled": False,
        "tasks": [],
        "lastBet": None,
        "updatedAt": 0,
    }


def load():
    d = _blank()
    try:
        with open(_store(), encoding="utf-8") as f:
            raw = json.load(f)
        if isinstance(raw, dict):
            d["enabled"] = bool(raw.get("enabled"))
            d["updatedAt"] = int(raw.get("updatedAt") or 0)
            if isinstance(raw.get("tasks"), list):
                d["tasks"] = [_norm_task(x, i + 1) for i, x in enumerate(raw["tasks"][:MAX_TASKS])]
            elif raw.get("items"):
                # 向下兼容旧版单任务结构：自动迁为 tasks[0]
                t0 = _norm_task({
                    "name": "投注任务1",
                    "enabled": True,
                    "items": raw.get("items"),
                    "amount": raw.get("amount"),
                    "chase": raw.get("chase"),
                    "state": raw.get("state"),
                    "lastBet": raw.get("lastBet"),
                    "pendingSettle": raw.get("pendingSettle"),
                }, 1)
                d["tasks"] = [t0]
            if isinstance(raw.get("lastBet"), dict):
                d["lastBet"] = raw["lastBet"]
    except Exception:
        pass
    return d


def save(d):
    fp = _store()
    tmp = fp + ".tmp"
    d["updatedAt"] = int(time.time())
    with _LOCK:
        try:
            os.makedirs(os.path.dirname(fp), exist_ok=True)
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(d, f, ensure_ascii=False, indent=2)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, fp)
        except Exception as e:
            print("[freebet] save failed:", repr(e), flush=True)


def _mult_t(t, lose=None):
    ch = t.get("chase") or {}
    if not ch.get("enabled") or ch.get("mode") == "none":
        return 1.0
    if lose is None:
        lose = int((t.get("state") or {}).get("lose") or 0)
    trg = int(ch.get("triggerLose") or 1)
    if lose < trg:
        return 1.0
    steps = lose - trg + 1
    m = str(ch.get("mode") or "none")
    if m == "fixed":
        return 1.0 + float(ch.get("value") or 1.0) * steps
    if m == "custom":
        lv = ch.get("levels") or []
        if not lv:
            return 1.0
        base = lv[0]
        cur = lv[lose % len(lv)]
        return (cur / float(base)) if base > 0 else 1.0
    if m == "double":
        return float(ch.get("value") or 2.0) ** steps
    return 1.0


def _stake_t(t, lose=None):
    ch = t.get("chase") or {}
    if lose is None:
        lose = int((t.get("state") or {}).get("lose") or 0)
    lose = max(0, lose)
    base = int(t.get("amount") or 100)
    m = str(ch.get("mode") or "none")
    lv = ch.get("levels") or []
    if m == "custom" and lv:
        return _int_stake(lv[lose % len(lv)], min_pos=1)
    if m == "none" or not ch.get("enabled"):
        return _int_stake(base, min_pos=1)
    return _int_stake(base * _mult_t(t, lose), min_pos=1)


def _stop_reason_t(t, lose=None):
    ch = t.get("chase") or {}
    m = str(ch.get("mode") or "none")
    if m == "none" or not ch.get("enabled"):
        return None
    if lose is None:
        lose = int((t.get("state") or {}).get("lose") or 0)
    if m == "custom" and (ch.get("levels") or []):
        return None
    ml = int(ch.get("maxLose") or 11)
    if lose > ml:
        return "连输 %d 超上限 %d" % (lose, ml)
    cap = int(ch.get("maxStake") or 0)
    if cap > 0 and _stake_t(t, lose) > cap:
        return "单注 %d 超上限 %d" % (_stake_t(t, lose), cap)
    return None


def _item_odds(content):
    if _cp is not None:
        try:
            v = _cp.odds_of("custom", content)
            if v and v > 0:
                return float(v)
        except Exception:
            pass
    return 1.998


def _item_hit(content, draw):
    if _cp is not None:
        try:
            return _cp.hit("custom", content, draw)
        except Exception:
            pass
    return None


def _build_task(t):
    if not t.get("enabled"):
        return None
    items = t.get("items") or []
    if not items or _stop_reason_t(t):
        return None
    stake = _stake_t(t)
    if stake <= 0:
        return None
    toks, rows, total = [], [], 0
    for c in items:
        if betfmt is not None:
            toks.append(betfmt.pair(c, stake, fmt_amt=_fmt_amt))
        else:
            toks.append("%s/%d" % (c, stake))
        total += stake
        rows.append({"content": c, "amount": stake, "odds": _item_odds(c)})
    if not toks:
        return None
    return " ".join(toks), total, {"taskId": t["id"], "name": t["name"], "rows": rows, "total": total, "text": " ".join(toks)}


def build(d=None):
    """并行汇总全部已启用任务，返回 (text, total, meta) 或 None。"""
    d = d if isinstance(d, dict) else load()
    if not d.get("enabled"):
        return None
    all_toks, total_all, task_metas = [], 0, []
    for t in (d.get("tasks") or []):
        b = _build_task(t)
        if b:
            txt, tot, m = b
            all_toks.append(txt)
            total_all += tot
            task_metas.append(m)
    if not task_metas:
        return None
    merged = " ".join(all_toks)
    meta = {"tasks": task_metas, "total": total_all, "text": merged}
    return merged, total_all, meta


def mark_sent(issue, meta):
    d = load()
    tmap = {t["id"]: t for t in (d.get("tasks") or [])}
    for tm in ((meta or {}).get("tasks") or []):
        t = tmap.get(tm.get("taskId"))
        if not t:
            continue
        lb0 = t.get("lastBet")
        if isinstance(lb0, dict) and lb0.get("issue") and str(lb0.get("issue")) != str(issue):
            q = t.get("pendingSettle") or []
            if not any(str(x.get("issue") or "") == str(lb0["issue"]) for x in q if isinstance(x, dict)):
                q.append(lb0)
            t["pendingSettle"] = q[-20:]
        t["lastBet"] = {
            "issue": str(issue),
            "ts": time.time(),
            "rows": tm.get("rows") or [],
            "text": tm.get("text") or "",
            "total": tm.get("total") or 0,
        }
    d["lastBet"] = {
        "issue": str(issue),
        "ts": time.time(),
        "text": (meta or {}).get("text") or "",
        "total": (meta or {}).get("total") or 0,
    }
    save(d)


def _settle_one_task(t, lb, hist_map, log=None):
    if not isinstance(lb, dict):
        return None
    issue = str(lb.get("issue") or "")
    draw = hist_map.get(issue)
    if not draw:
        return None
    try:
        import pc28_source as _ps
        if not _ps.is_settled(draw):
            return None
    except Exception:
        try:
            _ns = [int(draw.get(k)) for k in ("num1", "num2", "num3")]
            _s = int(draw.get("sum"))
            if any(x < 0 or x > 9 for x in _ns) or not (0 <= _s <= 27) or _s != sum(_ns):
                return None
        except Exception:
            return None

    profit, total_stake, win_any, refund_any, hits = 0.0, 0.0, False, False, []
    for r in (lb.get("rows") or []):
        c = str(r.get("content") or "").strip()
        amt = float(r.get("amount") or 0)
        if not c or amt <= 0:
            continue
        total_stake += amt
        od = float(r.get("odds") or 0) or _item_odds(c)
        res = _item_hit(c, draw)
        if res is None:
            continue
        if _rr is not None:
            try:
                _pp, _st, _why = _rr.settle_item(draw, c, amt, od)
                if _st == "refund":
                    refund_any = True
                    continue
                if res:
                    profit += _pp if _st == "win" else amt * (od - 1.0)
                    win_any = True
                    hits.append(c)
                else:
                    profit -= amt
                continue
            except Exception:
                pass
        if res:
            profit += amt * (od - 1.0)
            win_any = True
            hits.append(c)
        else:
            profit -= amt

    profit = round(profit, 2)
    all_refund = refund_any and (not win_any) and abs(profit) < 1e-6
    is_win = (profit > 0) or (win_any and profit >= -1e-6)

    st = t.setdefault("state", {"lose": 0, "level": 0, "cum": 0.0})
    if is_win:
        st["lose"] = 0
        st["level"] = 0
        st["cum"] = 0.0
    elif not all_refund:
        st["lose"] = int(st.get("lose") or 0) + 1
        st["level"] = int(st.get("level") or 0) + 1
        st["cum"] = round(float(st.get("cum") or 0) + abs(profit), 2)

    try:
        s_val = int(draw.get("sum"))
    except Exception:
        s_val = 0
    if log:
        try:
            _lbl = "命中" if is_win else ("返本" if all_refund else "打偏")
            log("自定义任务「%s」第%s期 和值%s：%s，盈亏 %.2f（连输 %s）" % (
                t.get("name"), issue, s_val, _lbl, profit, st["lose"]),
                "success" if is_win else ("info" if all_refund else "warn"))
        except Exception:
            pass
    return {
        "issue": issue,
        "betText": lb.get("text") or "",
        "stake": round(total_stake, 2),
        "profit": profit,
        "win": is_win,
        "refund": bool(all_refund),
        "sum": s_val,
        "hit": hits,
    }


def settle(hist_map, log=None):
    d = load()
    dirty = False
    agg_issue, agg_sum = None, 0
    agg_stake, agg_profit = 0.0, 0.0
    agg_texts, agg_hits = [], []
    any_settled, any_win, all_ref = False, False, True

    for t in (d.get("tasks") or []):
        q = t.get("pendingSettle") or []
        if q:
            rest = []
            for it in q:
                r0 = _settle_one_task(t, it, hist_map, log)
                if r0:
                    dirty = True
                    any_settled = True
                    agg_issue = r0["issue"]
                    agg_sum = r0["sum"]
                    agg_stake += r0["stake"]
                    agg_profit += r0["profit"]
                    if r0["betText"]:
                        agg_texts.append(r0["betText"])
                    agg_hits.extend(r0["hit"])
                    any_win = any_win or r0["win"]
                    all_ref = all_ref and r0["refund"]
                else:
                    rest.append(it)
            t["pendingSettle"] = rest[-20:]
        lb = t.get("lastBet")
        if isinstance(lb, dict):
            r_cur = _settle_one_task(t, lb, hist_map, log)
            if r_cur:
                t["lastBet"] = None
                dirty = True
                any_settled = True
                agg_issue = r_cur["issue"]
                agg_sum = r_cur["sum"]
                agg_stake += r_cur["stake"]
                agg_profit += r_cur["profit"]
                if r_cur["betText"]:
                    agg_texts.append(r_cur["betText"])
                agg_hits.extend(r_cur["hit"])
                any_win = any_win or r_cur["win"]
                all_ref = all_ref and r_cur["refund"]

    if any_settled and isinstance(d.get("lastBet"), dict) and str(d["lastBet"].get("issue") or "") == str(agg_issue):
        d["lastBet"] = None
    if dirty:
        save(d)
    if not any_settled:
        return None
    agg_profit = round(agg_profit, 2)
    agg_stake = round(agg_stake, 2)
    is_win = (agg_profit > 0) or (any_win and agg_profit >= -1e-6)
    return {
        "issue": agg_issue,
        "betText": " ".join(agg_texts),
        "stake": agg_stake,
        "payout": round(max(0.0, agg_stake + agg_profit), 2),
        "profit": agg_profit,
        "win": is_win,
        "refund": bool(all_ref and not is_win),
        "sum": agg_sum,
        "hit": agg_hits,
    }


def apply_body(body):
    body = body if isinstance(body, dict) else {}
    d = load()
    old_map = {t["id"]: t for t in (d.get("tasks") or [])}

    if "tasks" in body and isinstance(body.get("tasks"), list):
        new_tasks = []
        for i, raw_t in enumerate(body["tasks"][:MAX_TASKS]):
            t = _norm_task(raw_t, i + 1)
            prev = old_map.get(t["id"])
            if prev:
                # 保留运行态与待结算单，除非显式 resetState
                if not raw_t.get("resetState"):
                    t["state"] = prev.get("state") or t["state"]
                t["lastBet"] = prev.get("lastBet")
                t["pendingSettle"] = prev.get("pendingSettle") or []
            new_tasks.append(t)
        d["tasks"] = new_tasks

    if body.get("resetTaskId"):
        rid = str(body.get("resetTaskId"))
        for t in d["tasks"]:
            if t["id"] == rid:
                t["state"] = {"lose": 0, "level": 0, "cum": 0.0}

    if body.get("resetState"):
        for t in d["tasks"]:
            t["state"] = {"lose": 0, "level": 0, "cum": 0.0}

    if "enabled" in body:
        d["enabled"] = bool(body.get("enabled"))

    # 校验：开启总开关时至少需要一个已启用且有注码的任务
    if d["enabled"]:
        valid = [t for t in d["tasks"] if t.get("enabled") and t.get("items")]
        if not valid:
            d["enabled"] = False
            save(d)
            return False, "请至少添加一个已启用且包含注码的任务", view(d)
        for t in valid:
            ch = t.get("chase") or {}
            if ch.get("mode") == "custom" and not (ch.get("levels") or []):
                d["enabled"] = False
                save(d)
                return False, "任务「%s」使用自定义阶梯时请填写金额阶梯" % t.get("name"), view(d)

    save(d)
    return True, "已保存", view(d)


def view(d=None):
    d = d if isinstance(d, dict) else load()
    tasks_v = []
    enabled_cnt = 0
    total_round = 0
    for t in (d.get("tasks") or []):
        st = t.get("state") or {"lose": 0, "level": 0, "cum": 0.0}
        b = _build_task(dict(t, enabled=True)) if t.get("items") else None
        if t.get("enabled") and t.get("items"):
            enabled_cnt += 1
            if b:
                total_round += int(b[1])
        tasks_v.append({
            "id": t["id"],
            "name": t["name"],
            "enabled": bool(t.get("enabled")),
            "items": list(t.get("items") or []),
            "amount": int(t.get("amount") or 100),
            "chase": t.get("chase") or {},
            "state": {
                "lose": int(st.get("lose") or 0),
                "level": int(st.get("level") or 0),
                "cum": round(float(st.get("cum") or 0), 2),
            },
            "stake": _stake_t(t),
            "perRound": int(b[1]) if b else 0,
            "preview": b[0] if b else "",
            "stopped": _stop_reason_t(t),
        })
    return {
        "enabled": bool(d.get("enabled")),
        "tasks": tasks_v,
        "taskCount": len(tasks_v),
        "enabledCount": enabled_cnt,
        "maxTasks": MAX_TASKS,
        "perRound": total_round,
    }
