# -*- coding: utf-8 -*-
"""多用户上下文 —— 每用户一份独立数据目录。

目录结构：
    web/data/users/<username>/
        engine_state.json     引擎状态（余额/记录/策略/窗口）
        bet_config.json       杀组算法
        chase_config.json     自动追号
        pair_config.json      特殊杀组
        my_tg.session         TG 登录会话（阶段 B 使用）

设计要点：
- 不改变原有各 store 的 load()/save() 签名，靠「当前用户」上下文决定落盘位置。
- Web 请求：从 Flask request.username 取（由 api.py 的 _auth 装饰器写入）。
- 引擎线程：不在请求上下文里，用 set_current(username) 显式切换。
- 兜底：取不到用户名时回落 admin（保证老数据仍可读，不会崩）。
"""
import os
import re
import threading

HERE = os.path.dirname(os.path.abspath(__file__))
# Tests and isolated deployments may override the user-data root before import.
USERS_DIR = os.path.abspath(os.environ.get(
    "TGAUTO_USERDATA_DIR", os.path.join(HERE, "data", "users")
))

DEFAULT_USER = "admin"
DEFAULT_MODE = "jnd28"
VALID_MODES = ("jnd28", "hash28")

_tls = threading.local()


def norm_mode(mode=None):
    """归一化游戏模式，非法值一律安全回落 jnd28。"""
    m = str(mode or "").strip().lower()
    if m in VALID_MODES:
        return m
    return DEFAULT_MODE


def set_mode(mode):
    """显式设置当前线程的游戏模式（jnd28 / hash28）。"""
    _tls.mode = norm_mode(mode)


def clear_mode():
    _tls.mode = None


def get_mode():
    """取当前游戏模式：线程局部 > Flask 请求上下文 > 默认 jnd28。"""
    m = getattr(_tls, "mode", None)
    if m in VALID_MODES:
        return m
    try:
        from flask import request, has_request_context
        if has_request_context():
            rm = getattr(request, "game_mode", None)
            if rm in VALID_MODES:
                return rm
    except Exception:
        pass
    return DEFAULT_MODE


# ---------------------------------------------------------------------------
# 用户名 -> 目录名（安全化，防目录穿越）
# ---------------------------------------------------------------------------
def safe_name(username):
    u = str(username or "").strip()
    # 只保留字母数字和 . _ - @，其余替换成 _
    u = re.sub(r"[^0-9A-Za-z._@\-]", "_", u)
    u = u.strip(".")            # 防止 ".." 之类
    return u or "_anonymous"


def user_root_dir(username=None, create=True):
    """返回用户根目录 data/users/<user>/（忽略模式，用于 TG 会话等共享资产）。"""
    u = safe_name(username if username is not None else get_current())
    p = os.path.join(USERS_DIR, u)
    if create:
        try:
            os.makedirs(p, exist_ok=True)
        except Exception:
            pass
    return p


def root_path_of(filename, username=None, create=True):
    """用户根目录下的共享文件路径（如 my_tg.session、service_notice.json，双模式共用）。"""
    fn = str(filename or "").strip()
    if (not fn or "/" in fn or "\\" in fn or "\x00" in fn
            or fn in (".", "..") or ".." in fn):
        raise ValueError("invalid filename: %r" % (filename,))
    return os.path.join(user_root_dir(username, create=create), fn)


def user_dir(username=None, create=True, mode=None):
    """返回该用户在当前模式（或指定模式）下的隔离数据目录。
    - jnd28 : data/users/<user>/               （100% 兼容历史数据）
    - hash28: data/users/<user>/modes/hash28/  （与 jnd28 完全隔离、互不干扰）
    """
    u = safe_name(username if username is not None else get_current())
    m = norm_mode(mode) if mode is not None else get_mode()
    if m == DEFAULT_MODE:
        p = os.path.join(USERS_DIR, u)
    else:
        p = os.path.join(USERS_DIR, u, "modes", m)
    if create:
        try:
            os.makedirs(p, exist_ok=True)
        except Exception:
            pass
    return p


def path_of(filename, username=None, create=True, mode=None):
    """该用户在当前模式下的数据文件路径。"""
    fn = str(filename or "").strip()
    if (not fn or "/" in fn or "\\" in fn or "\x00" in fn
            or fn in (".", "..") or ".." in fn):
        raise ValueError("invalid filename: %r" % (filename,))
    return os.path.join(user_dir(username, create=create, mode=mode), fn)


def ensure_all(username=None, mode=None):
    """确保用户目录存在。"""
    return user_dir(username, create=True, mode=mode)


# ---------------------------------------------------------------------------
# 当前用户上下文
# ---------------------------------------------------------------------------
def set_current(username):
    """显式设置当前线程的用户（引擎线程用）。"""
    _tls.username = safe_name(username)


def clear_current():
    _tls.username = None


def get_current():
    """取当前用户：线程局部 > Flask 请求上下文 > 匿名/默认。

    安全加固：在 Flask 请求上下文中若未登录（request.username 为空），
    绝不回落到 DEFAULT_USER ("admin")，避免匿名请求读写 admin 的私有目录。
    """
    u = getattr(_tls, "username", None)
    if u:
        return u
    try:
        from flask import request, has_request_context
        if has_request_context():
            rn = getattr(request, "username", None)
            if rn:
                return safe_name(rn)
            return "_anonymous"
    except Exception:
        pass
    return DEFAULT_USER


# ---------------------------------------------------------------------------
# 迁移：把老的全局文件搬进 admin 目录（只做一次，不覆盖已存在的）
# ---------------------------------------------------------------------------
GLOBAL_FILES = [
    "engine_state.json",
    "bet_config.json",
    "chase_config.json",
    "pair_config.json",
    "engine_settings.json",
    "engine_plays.json",
    "custom_plays.json",
    "odds_config.json",
    "algos_store.json",
    "follow_config.json",
    # TG 会话（登录凭证）也属于「用户隐私数据」，必须跟着用户走
    "my_tg.session",
    "my_tg.session-journal",
    "qr_login_session.session",
    "qr_login_session.session-journal",
    "phone_code_hash.json",
]


def migrate_global_to_user(username=DEFAULT_USER):
    """把 web/ 根目录与父目录（tgauto/）下的全局状态文件复制到该用户目录。

    仅当目标文件不存在时才复制；源文件保留（不删，作为离线备份）。
    返回已迁移的文件名列表。

    注意：TG 会话（my_tg.session 等）历史上放在 tgauto/ 父目录，
    而 engine_state.json 等放在 web/ 下，所以两个目录都要找。
    """
    import shutil
    moved = []
    dst_dir = user_dir(username, create=True)
    parent = os.path.dirname(HERE)

    for fn in GLOBAL_FILES:
        dst = os.path.join(dst_dir, fn)
        if os.path.exists(dst):
            continue
        for base in (HERE, parent):
            src = os.path.join(base, fn)
            if not os.path.exists(src):
                continue
            try:
                shutil.copy2(src, dst)
                moved.append(fn)
            except Exception:
                pass
            break
    return moved