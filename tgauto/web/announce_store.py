#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""announce_store.py —— 管理员公告弹窗存储（支持全体用户 / 指定用户定向弹窗 + 服务端已读回执）

设计要点：
  * 持久化到 announcements.json（与 sites.json / users.json 同级目录）
  * 写盘全程原子替换（.tmp + os.replace），线程安全
  * 管理端支持创建、启用/停用、重新推送（清空已读）、删除与查看指定用户已读状态
  * 用户端严格按已认证用户名过滤，仅返回发给「全体用户」或明确包含自己的生效公告，
    绝不泄露发给其他用户的定向公告内容或已读名单
"""
import json
import os
import re
import secrets
import threading
import time

_HERE = os.path.dirname(os.path.abspath(__file__))
_LOCK = threading.RLock()

try:
    import user_ctx as _uc
except Exception:
    _uc = None

_DATA_DIR = _HERE
try:
    if _uc is not None and getattr(_uc, "DATA_DIR", None):
        _DATA_DIR = os.path.dirname(_uc.DATA_DIR.rstrip("/\\")) or _HERE
except Exception:
    _DATA_DIR = _HERE

VALID_LEVELS = ("info", "warn", "danger")
VALID_TARGETS = ("all", "users")
MAX_ITEMS = 200
MAX_TITLE = 120
MAX_BODY = 4000
MAX_BTN = 24
MAX_TARGETS = 500


def _file():
    return os.path.join(_DATA_DIR, "announcements.json")


def _load_raw():
    p = _file()
    if not os.path.exists(p):
        return []
    try:
        with open(p, "r", encoding="utf-8") as f:
            d = json.load(f)
        if isinstance(d, dict) and isinstance(d.get("items"), list):
            return d["items"]
        if isinstance(d, list):
            return d
    except Exception:
        pass
    return []


def _save_raw(items):
    p = _file()
    os.makedirs(os.path.dirname(p) or ".", exist_ok=True)
    tmp = "%s.%d.%d.tmp" % (p, os.getpid(), threading.get_ident())
    payload = {"updated_at": int(time.time()), "items": items[:MAX_ITEMS]}
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    os.replace(tmp, p)


def parse_target_users(raw):
    """兼容数组或逗号/空格/换行分隔的字符串，去重保序返回用户名列表。"""
    if isinstance(raw, (list, tuple, set)):
        parts = [str(x or "").strip() for x in raw]
    else:
        parts = re.split(r"[\s,，;；\r\n]+", str(raw or "").strip())
    out = []
    seen = set()
    for p in parts:
        u = p.strip()
        if not u:
            continue
        k = u.lower()
        if k in seen:
            continue
        seen.add(k)
        out.append(u[:64])
        if len(out) >= MAX_TARGETS:
            break
    return out


def _norm_item(it):
    if not isinstance(it, dict):
        return None
    aid = str(it.get("id") or "").strip()
    if not aid:
        return None
    lvl = str(it.get("level") or "info").strip().lower()
    if lvl not in VALID_LEVELS:
        lvl = "info"
    tt = str(it.get("target_type") or "all").strip().lower()
    if tt not in VALID_TARGETS:
        tt = "all"
    tusers = parse_target_users(it.get("target_users") or []) if tt == "users" else []
    rb = it.get("read_by")
    if not isinstance(rb, dict):
        rb = {}
    return {
        "id": aid,
        "title": str(it.get("title") or "系统公告").strip()[:MAX_TITLE] or "系统公告",
        "body": str(it.get("body") or "").strip()[:MAX_BODY],
        "level": lvl,
        "target_type": tt,
        "target_users": tusers,
        "button_text": str(it.get("button_text") or "我知道了").strip()[:MAX_BTN] or "我知道了",
        "force_popup": bool(it.get("force_popup", False)),
        "active": bool(it.get("active", True)),
        "created_at": int(it.get("created_at") or 0),
        "updated_at": int(it.get("updated_at") or it.get("created_at") or 0),
        "created_by": str(it.get("created_by") or "admin")[:64],
        "read_by": {str(k): int(v or 0) for k, v in rb.items() if str(k).strip()},
    }


def _admin_view(it):
    rb = it.get("read_by") or {}
    rb_low = {k.lower(): v for k, v in rb.items()}
    t_status = []
    if it.get("target_type") == "users":
        for u in (it.get("target_users") or []):
            rt = rb.get(u) or rb_low.get(u.lower()) or 0
            t_status.append({"username": u, "read": bool(rt), "read_at": int(rt)})
    return {
        "id": it["id"],
        "title": it["title"],
        "body": it["body"],
        "level": it["level"],
        "target_type": it["target_type"],
        "target_users": list(it.get("target_users") or []),
        "button_text": it["button_text"],
        "force_popup": bool(it.get("force_popup")),
        "active": bool(it.get("active")),
        "created_at": it["created_at"],
        "updated_at": it["updated_at"],
        "created_by": it["created_by"],
        "read_count": len(rb),
        "target_status": t_status,
    }


def _user_view(it):
    """返回给普通用户的脱敏结构，严禁包含其他目标用户或已读名单。"""
    return {
        "id": it["id"],
        "title": it["title"],
        "body": it["body"],
        "level": it["level"],
        "target_type": it["target_type"],
        "button_text": it["button_text"],
        "force_popup": bool(it.get("force_popup")),
        "created_at": it["created_at"],
        "updated_at": it["updated_at"],
    }


def list_all(only_active=False):
    with _LOCK:
        items = [x for x in (_norm_item(r) for r in _load_raw()) if x]
        if only_active:
            items = [x for x in items if x["active"]]
        items.sort(key=lambda x: (x["created_at"], x["id"]), reverse=True)
        return [_admin_view(x) for x in items]


def create(title, body, level="info", target_type="all", target_users=None,
           button_text="我知道了", force_popup=False, created_by="admin"):
    title_s = str(title or "").strip()[:MAX_TITLE] or "系统公告"
    body_s = str(body or "").strip()[:MAX_BODY]
    if not body_s:
        return False, "公告内容不能为空", None

    lvl = str(level or "info").strip().lower()
    if lvl not in VALID_LEVELS:
        lvl = "info"

    tt = str(target_type or "all").strip().lower()
    if tt not in VALID_TARGETS:
        tt = "all"

    tusers = parse_target_users(target_users) if tt == "users" else []
    if tt == "users" and not tusers:
        return False, "请至少指定一个接收用户名", None

    btn_s = str(button_text or "我知道了").strip()[:MAX_BTN] or "我知道了"
    now = int(time.time())
    rec = {
        "id": "ann_%d_%s" % (now, secrets.token_hex(4)),
        "title": title_s,
        "body": body_s,
        "level": lvl,
        "target_type": tt,
        "target_users": tusers,
        "button_text": btn_s,
        "force_popup": bool(force_popup),
        "active": True,
        "created_at": now,
        "updated_at": now,
        "created_by": str(created_by or "admin")[:64],
        "read_by": {},
    }
    with _LOCK:
        items = [x for x in (_norm_item(r) for r in _load_raw()) if x]
        items.insert(0, rec)
        _save_raw(items[:MAX_ITEMS])
    return True, "公告弹窗已发布", _admin_view(rec)


def toggle(aid, active):
    aid_s = str(aid or "").strip()
    if not aid_s:
        return False, "缺少公告 ID", None
    with _LOCK:
        items = [x for x in (_norm_item(r) for r in _load_raw()) if x]
        for it in items:
            if it["id"] == aid_s:
                it["active"] = bool(active)
                it["updated_at"] = int(time.time())
                _save_raw(items)
                return True, ("公告已启用" if it["active"] else "公告已停用"), _admin_view(it)
    return False, "公告不存在", None


def repush(aid):
    """清空已读记录并重新启用，让目标用户再次收到弹窗。"""
    aid_s = str(aid or "").strip()
    if not aid_s:
        return False, "缺少公告 ID", None
    with _LOCK:
        items = [x for x in (_norm_item(r) for r in _load_raw()) if x]
        for it in items:
            if it["id"] == aid_s:
                it["read_by"] = {}
                it["active"] = True
                it["updated_at"] = int(time.time())
                _save_raw(items)
                return True, "已重新推送，目标用户将再次弹出公告", _admin_view(it)
    return False, "公告不存在", None


def delete(aid):
    aid_s = str(aid or "").strip()
    if not aid_s:
        return False, "缺少公告 ID"
    with _LOCK:
        items = [x for x in (_norm_item(r) for r in _load_raw()) if x]
        new_items = [x for x in items if x["id"] != aid_s]
        if len(new_items) == len(items):
            return False, "公告不存在"
        _save_raw(new_items)
    return True, "公告已删除"


def pending_for(username):
    """获取当前登录用户需要弹出的有效公告列表（按发布时间正序，先发先弹）。"""
    u = str(username or "").strip()
    if not u:
        return []
    u_low = u.lower()
    out = []
    with _LOCK:
        items = [x for x in (_norm_item(r) for r in _load_raw()) if x]
    for it in items:
        if not it["active"] or not it["body"]:
            continue
        if it["target_type"] == "users":
            if not any(t.lower() == u_low for t in (it.get("target_users") or [])):
                continue
        rb = it.get("read_by") or {}
        already_read = (u in rb) or any(k.lower() == u_low for k in rb)
        if already_read and not it.get("force_popup"):
            continue
        out.append(_user_view(it))
    out.sort(key=lambda x: (x["updated_at"], x["created_at"]))
    return out


def mark_read(aid, username):
    """记录用户已读该公告弹窗（防跨用户恶意标记：只允许目标用户自己标记）。"""
    aid_s = str(aid or "").strip()
    u = str(username or "").strip()
    if not aid_s or not u:
        return False
    u_low = u.lower()
    with _LOCK:
        items = [x for x in (_norm_item(r) for r in _load_raw()) if x]
        for it in items:
            if it["id"] != aid_s:
                continue
            if it["target_type"] == "users":
                if not any(t.lower() == u_low for t in (it.get("target_users") or [])):
                    return False
            rb = it.setdefault("read_by", {})
            rb[u] = int(time.time())
            _save_raw(items)
            return True
    return False
