# -*- coding: utf-8 -*-
"""
战神飞投 - 真实 Telegram 登录/绑定模块（telethon）

设计要点：
- Flask 是同步多线程的，telethon 是 asyncio 的，两者不能混在一个循环里。
  所以这里在**独立线程**里跑一个常驻 asyncio loop，所有 TG 操作通过
  run_coroutine_threadsafe 提交进去，Flask 侧只做同步等待（带超时）。
- 会话文件复用 /sdcard/Download/tgauto/my_tg.session（已授权）。
- 登录两阶段：send_code -> verify_code，2FA 走 SessionPasswordNeededError 分支。
- 扫码登录用 client.qr_login()，同一套 client，返回 tg:// 链接 + 轮询状态。
"""
import json
import os
import re
import sys
import time
import asyncio
import concurrent.futures
import threading
import sqlite3
import tempfile
from pathlib import Path

HERE = os.path.dirname(os.path.abspath(__file__))
TG_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

try:
    import user_ctx as _uc
except Exception:
    _uc = None

# 【mk86】消息自毁失败队列：FLOOD_WAIT 等原因删不掉的消息先记账，
#   由后台兜底线程定期重删，避免「刚开始有效、后面全部静默失效」。
_PENDING_DELETES = []
_PENDING_DEL_LOCK = threading.Lock()
_PENDING_DEL_MAX_AGE = 3600   # 超过 1 小时的待删项放弃


def _pending_deletes_enqueue(owner, target, msg_id, msg=""):
    try:
        with _PENDING_DEL_LOCK:
            _PENDING_DELETES.append({
                "owner": owner, "target": target, "msg_id": msg_id,
                "ts": time.time(), "msg": str(msg or "")[:200],
            })
            del _PENDING_DELETES[:-200]
    except Exception:
        pass


def _pending_deletes_drain(max_n=10):
    """取出待重删队列（同时清掉过期项）。返回 [(owner,target,msg_id), ...]"""
    out = []
    now = time.time()
    try:
        with _PENDING_DEL_LOCK:
            keep = []
            for it in _PENDING_DELETES:
                if now - it.get("ts", 0) > _PENDING_DEL_MAX_AGE:
                    continue
                keep.append(it)
            _PENDING_DELETES[:] = keep
            take = keep[:max_n]
            _PENDING_DELETES[:] = keep[max_n:]
            out = [(it.get("owner"), it.get("target"), it.get("msg_id")) for it in take]
    except Exception:
        pass
    return out


def _code_type_label(t):
    """翻译 Telegram 的验证码投递方式。

    【为什么需要】Telegram 对「已注册过 TG 的号码」默认把验证码发到
    已登录的 TG 客户端（SentCodeTypeApp），而不是短信。用户一直等短信
    就会以为「收不到验证码」。把投递方式明确告诉用户，能直接消除这个误解。
    """
    if t is None:
        return "未知方式"
    n = type(t).__name__
    return {
        "SentCodeTypeApp": "已发送到你的 Telegram App（请打开任意已登录的 TG 设备查看，不是短信）",
        "SentCodeTypeSms": "已通过短信发送",
        "SentCodeTypeCall": "将通过语音电话播报",
        "SentCodeTypeFlashCall": "闪信（手机会自动弹出）",
        "SentCodeTypeMissedCall": "未接来电（尾号即验证码）",
        "SentCodeTypeEmailCode": "已发送到邮箱",
        "SentCodeTypeFirebaseSms": "已通过 Firebase 短信发送",
        "SentCodeTypeSmsWord": "已通过短信发送（文字验证）",
        "SentCodeTypeSmsPhrase": "已通过短信发送（短语验证）",
    }.get(n, n)


def _cc_set():
    """全部合法国际区号（E.164 country calling codes），用于精确剥离号码前导 0。

    【为什么必须用区号表】原来的正则 r"^(\\+\\d{1,4})0+(\\d+)$" 靠贪婪匹配猜区号，
    对「区号本身以 0 结尾」的号码会切错：
        +8801710918515（孟加拉,区号880）被切成 +88 + 0 + 1710918515
        -> +881710918515（印度号段），号码变废，用户永远收不到验证码。
    有区号表后可以按「最长匹配」正确切分 +880，再决定是否剥离紧随的 0。
    """
    global _CC_CACHE
    if _CC_CACHE is not None:
        return _CC_CACHE
    codes = set()
    # 从 cc_list.js 同源的数据里取（前端已内置 255 条全球区号）
    try:
        p = os.path.join(os.path.dirname(os.path.abspath(__file__)), "cc_codes.txt")
        if os.path.exists(p):
            for ln in open(p, encoding="utf-8"):
                ln = ln.strip()
                if ln and not ln.startswith("#"):
                    codes.add(ln.lstrip("+"))
    except Exception:
        pass
    _CC_CACHE = codes
    return codes


_CC_CACHE = None


def _split_cc(digits):
    """把纯数字串切成 (区号, 其余号码)，按最长区号优先。

    digits 形如 "8801710918515"，返回 ("880", "1710918515")。
    找不到已知区号时返回 (None, digits)，调用方保持原样不猜。
    """
    codes = _cc_set()
    if codes:
        for n in (4, 3, 2, 1):
            cc = digits[:n]
            if cc in codes:
                return cc, digits[n:]
        return None, digits
    # 没有区号表时的保守回退：只认 1~3 位，且要求剩余部分 >= 6 位
    for n in (3, 2, 1):
        if len(digits) - n >= 6:
            return digits[:n], digits[n:]
    return None, digits


def _dbg(msg, level="info"):
    """【mk459】TGWorker 内部的轻量日志。

    背景：类里原来直接调 self.log(...)，但 TGWorker 根本没有 log 方法，
    导致取账号信息（含头像）整条链路抛 AttributeError 被吞，
    前端就显示「明明登录着却提示未登录」。
    这里给一个模块级函数替代，并做最大兜底——日志失败绝不能再影响主流程。
    """
    try:
        print("[tg][%s] %s" % (level, msg), flush=True)
    except Exception:
        pass


def _norm_phone_number(phone):
    """号码规范化（修正版）。

    正确处理「区号 + 前导 0 + 号码」的本地写法：
        孟加拉 +880 01710918515 -> +8801710918515
        印尼   +62  08123456789 -> +628123456789
        中国   +86  013800138000 -> +8613800138000
    同时**不破坏**本来就正确的号码：
        +8801710918515（880 后的 1 不是前导 0）保持原样
    """
    p = re.sub(r"[\s\-()（）]", "", str(phone or "")).strip()
    if not p:
        return "", "请填写手机号"
    plus = p.startswith("+")
    digits = re.sub(r"\D", "", p)
    if not digits:
        return "", "手机号只能包含数字"
    cc, rest = _split_cc(digits)
    if cc:
        # 区号后面紧跟的 0 才是「本国前导 0」，剥掉一个（多个只留一个处理）
        rest = re.sub(r"^0+", "", rest)
        out = "+" + cc + rest
    else:
        # 认不出区号：不猜，原样保留（避免把合法号码改坏）
        out = ("+" if plus else "+") + digits
    # 长度校验（E.164：总数字 7~15 位）
    _d = re.sub(r"\D", "", out)
    if len(_d) < 7:
        return out, "号码太短（%s）：请检查是否漏填，或区号是否选对" % out
    if len(_d) > 15:
        return out, "号码太长（%s）：E.164 最多 15 位数字" % out
    return out, None


# ---------------------------------------------------------------------------
# 【mk131】TG 多账号槽位（每用户最多 3 个）
#   slot 0 → my_tg.session              （兼容旧的单账号数据）
#   slot 1 → my_tg_1.session
#   slot 2 → my_tg_2.session
# ---------------------------------------------------------------------------
TG_SLOT_MAX = 1
_slot_tls = threading.local()


def set_slot(slot):
    """设置当前线程的 TG 槽位（由 api.py 的 TG 路由按请求参数设置）。"""
    try:
        n = int(slot or 0)
    except Exception:
        n = 0
    _slot_tls.slot = max(0, min(TG_SLOT_MAX - 1, n))
    return _slot_tls.slot


def get_slot():
    """取当前线程的 TG 槽位，默认 0。"""
    try:
        return int(getattr(_slot_tls, "slot", 0) or 0)
    except Exception:
        return 0


def _slot_suffix(slot):
    """槽位 → 文件名后缀。slot 0 无后缀（兼容旧文件）。"""
    try:
        n = int(slot or 0)
    except Exception:
        n = 0
    n = max(0, min(TG_SLOT_MAX - 1, n))
    return "" if n == 0 else ("_%d" % n)


def _own(username=None):
    """TGWorker 归属的用户名（默认取当前上下文）。"""
    if username:
        return str(username)
    if _uc is not None:
        try:
            return _uc.get_current()
        except Exception:
            pass
    return "admin"


def _path_of(base, username=None, slot=0):
    """拼出该用户该槽位的文件前缀（含 slot 后缀）。TG 会话按用户根目录共享（跨 jnd28/hash28 共用同一 TG 登录）。"""
    sfx = _slot_suffix(slot)
    if _uc is not None:
        try:
            return _uc.root_path_of(base + sfx, _own(username))
        except Exception:
            pass
    return os.path.join(TG_DIR, base + sfx)


def session_path_of(username=None, slot=0):
    """该用户该槽位的 TG 会话文件前缀（不含 .session 后缀）。"""
    return _path_of("my_tg", username, slot)


def qr_session_path_of(username=None, slot=0):
    """该用户该槽位的扫码会话文件前缀。

    扫码会话与已登录会话分开，否则对已授权会话调用 qr_login() 会被
    Telegram 拒绝（AuthRestartError）。
    """
    return _path_of("qr_login_session", username, slot)


def codehash_path_of(username=None, slot=0):
    """该用户该槽位的验证码 hash 文件路径。"""
    return _path_of("phone_code_hash", username, slot)


def slot_has_session(username=None, slot=0):
    """该槽位是否已有登录会话文件。"""
    try:
        return os.path.exists(session_path_of(username, slot) + ".session")
    except Exception:
        return False



# 兼容旧引用（模块级默认值，指向 admin）
SESSION_PATH = os.path.join(TG_DIR, "my_tg")
QR_SESSION_PATH = os.path.join(TG_DIR, "qr_login_session")
CODEHASH_PATH = os.path.join(TG_DIR, "phone_code_hash.json")
# 【安全加固】Telegram MTProto 凭证必须通过环境变量注入，移除源码硬编码及默认手机号
API_ID = int(os.environ.get("TG_API_ID") or 0)
API_HASH = (os.environ.get("TG_API_HASH") or "").strip()
_TG_CREDS_FILE = os.path.join(HERE, "security_private", "tg_creds.json")


def _get_tg_creds():
    """读取 Telegram API_ID / API_HASH：优先环境变量，其次 0600 凭据文件（支持后台热更新）。"""
    aid = int(os.environ.get("TG_API_ID") or API_ID or 0)
    ahash = (os.environ.get("TG_API_HASH") or API_HASH or "").strip()
    if aid and ahash:
        return aid, ahash
    try:
        if os.path.isfile(_TG_CREDS_FILE):
            with open(_TG_CREDS_FILE, "r", encoding="utf-8") as f:
                d = json.load(f) or {}
            aid = int(d.get("api_id") or 0)
            ahash = str(d.get("api_hash") or "").strip()
            if aid and ahash:
                return aid, ahash
    except Exception:
        pass
    return 0, ""


_MISSING_CREDS_MSG = (
    "服务端尚未配置 Telegram API_ID / API_HASH，请前往管理后台「站点与维护」填写，"
    "或设置环境变量 TG_API_ID / TG_API_HASH"
)


def _get_tg_proxy():
    """自动解析 Telegram 代理：优先环境变量 TG_PROXY，其次自动读取系统代理（如 Clash 127.0.0.1:7890）。
    若无代理或未安装 python-socks，则返回 None（直连）。
    """
    try:
        import urllib.request
        from urllib.parse import urlparse
        raw = (os.environ.get("TG_PROXY") or os.environ.get("ALL_PROXY") or "").strip()
        if not raw:
            sys_p = urllib.request.getproxies() or {}
            raw = (sys_p.get("socks5") or sys_p.get("socks") or sys_p.get("https") or sys_p.get("http") or "").strip()
        if not raw:
            return None
        if "://" not in raw:
            raw = "http://" + raw
        u = urlparse(raw)
        if not u.hostname or not u.port:
            return None
        scheme = (u.scheme or "http").lower()
        ptype = "socks5" if "socks5" in scheme else ("socks4" if "socks4" in scheme else "http")
        try:
            import python_socks
            _ = python_socks
            if u.username:
                return (ptype, u.hostname, int(u.port), True, u.username, u.password or "")
            return (ptype, u.hostname, int(u.port))
        except ImportError:
            return None
    except Exception:
        return None
DEFAULT_PHONE = ""
# 【修复】登录验证码 hash 持久化：Telegram 对同一号码「重复申请全新验证码」
# 会抛 SendCodeUnavailableError，但对「重发已有验证码」(ResendCodeRequest) 是
# 放行的。telethon 依据内存里的 _phone_code_hash 决定走哪条路，服务一重启
# 内存就丢，于是每次都变成全新申请 -> 必被拒。把 hash 落盘即可修复。
# 路径见 codehash_path_of()（按用户隔离）。
# 【修复】本地发送冷却：连点会让 Telegram 限流越来越严（每次都是全新申请）。
# 冷却期内直接回可读提示，不再打扰 Telegram。
SEND_COOLDOWN = 45

try:
    from telethon import TelegramClient, events
    from telethon.errors import PasswordHashInvalidError, SessionPasswordNeededError
    TELETHON_OK = True
    TELETHON_ERR = ""
except Exception as _e:  # pragma: no cover
    TELETHON_OK = False
    TELETHON_ERR = str(_e)
    events = None


def _norm_target(target):
    """【mk2】把用户填写的群标识归一成 telethon 可解析的形式。

    支持：https://t.me/xxx 、t.me/xxx 、tg://resolve?domain=xxx 、
          @username 、数字 chat_id（含负数）、标题（原样交给 telethon）
    实测用户窗口里存的是「https://t.me/SGgame217」这种完整链接，
    telethon 对裸链接解析不稳定，导致第一个窗口必失败 → 后面的群全不发。
    """
    if not isinstance(target, str):
        return target
    t = target.strip()
    if not t:
        return t
    _low = t.lower()
    if "t.me/" in _low:
        _tail = t.split("t.me/", 1)[1]
        _tail = _tail.split("?", 1)[0].split("/", 1)[0].strip()
        if _tail.startswith("+"):
            return t                      # 邀请链接保持原样
        if _tail:
            return _tail if _tail.startswith("@") else ("@" + _tail)
        return t
    if "tg://resolve" in _low:
        try:
            import urllib.parse as _up
            _q = _up.parse_qs(_up.urlparse(t).query)
            _dom = (_q.get("domain") or [""])[0]
            if _dom:
                return _dom if _dom.startswith("@") else ("@" + _dom)
        except Exception:
            pass
        return t
    if t.lstrip("-").isdigit():
        try:
            return int(t)
        except Exception:
            return t
    return t


# ==========================================================================
# 【mk489b】@ 提醒（邮件通知）
#
# 放在类定义之前（模块级），不改动 TGWorker 任何代码。
# ==========================================================================
_MENTION_STATE = {
    "installed": False,
    "last": {},
}
_MENTION_LOCK = threading.Lock()


def _mention_cfg_of(owner=None):
    """【mk491】读「某个用户」的 @ 提醒配置。

    返回 (enabled, email)
      enabled: 该用户的 mentionAlert
      email  : 该用户自己填的 notifyEmail

    为什么要传 owner：
      report_store.load() 依赖线程局部 user_ctx。异步回调线程里
      user_ctx 未必是这位 client 的主人，必须显式切过去再读。
    """
    if not owner:
        return False, ""
    try:
        import user_ctx as _uc2
        _uc2.set_current(owner)
    except Exception:
        pass
    try:
        import report_store as _rs
        d = _rs.load() or {}
        return bool(d.get("mentionAlert")), str(d.get("notifyEmail") or "").strip()
    except Exception:
        return False, ""


def mention_enabled(owner=None):
    """@ 提醒是否开启（兼容旧调用）。"""
    ok, _em = _mention_cfg_of(owner)
    return ok


def install_mention_watcher(client=None, log=None, owner=None):
    """给 client 挂 @ 监听（幂等，只挂一次）。

    必须在 client 所在的 loop 里调用。
    """
    if client is None:
        return False
    # 【mk491】记下这个 client 属于谁
    if not owner:
        try:
            owner = _own(None)
        except Exception:
            owner = None
    with _MENTION_LOCK:
        if _MENTION_STATE.get("installed"):
            return False
        _MENTION_STATE["installed"] = True

    try:
        from telethon import events
        import asyncio
    except Exception:
        with _MENTION_LOCK:
            _MENTION_STATE["installed"] = False
        return False

    me_holder = {"id": None}

    async def _on_mention(event):
        try:
            if not (event.is_private or event.is_group):
                return
            ents = getattr(event.message, "entities", None) or []
            hit = False
            tid = None
            for e in ents:
                nm = type(e).__name__
                if nm == "MessageEntityMentionName":
                    tid = getattr(e, "user_id", None)
                    hit = True
                elif nm == "MessageEntityMention":
                    hit = True
            if not hit:
                return
            if tid is not None and me_holder["id"] is not None:
                try:
                    if int(tid) != int(me_holder["id"]):
                        return
                except Exception:
                    pass
            txt = (getattr(event, "raw_text", "") or "").strip()
            if not txt:
                return
            try:
                snd = await event.get_sender()
                who = (getattr(snd, "username", None)
                       or getattr(snd, "first_name", None)
                       or str(getattr(snd, "id", "")))
            except Exception:
                who = "未知"
            try:
                ch = await event.get_chat()
                grp = (getattr(ch, "title", None)
                       or getattr(ch, "username", None) or "私聊")
            except Exception:
                grp = "-"
            k = str(who)
            now = time.time()
            with _MENTION_LOCK:
                if now - float(_MENTION_STATE["last"].get(k) or 0) < 60:
                    return
                _MENTION_STATE["last"][k] = now
            # 【mk491】用「这个 client 的主人」的配置和邮箱
            _on, _to = _mention_cfg_of(owner)
            if not _on:
                return
            if not _to:
                if log:
                    try:
                        log("@ 提醒：%s 未填写通知邮箱，跳过" % (owner or "?"), "warn")
                    except Exception:
                        pass
                return
            try:
                import mailer
                mailer.notify_mention(who=who, group=grp, text=txt[:500], to=_to)
            except Exception as e:
                if log:
                    log("@ 提醒发信失败: %r" % (e,), "warn")
            if log:
                try:
                    log("@ 提醒：%s 在 %s 提到你" % (who, grp), "info")
                except Exception:
                    pass
        except Exception:
            pass

    async def _setup():
        try:
            me = await client.get_me()
            me_holder["id"] = getattr(me, "id", None)
        except Exception:
            me_holder["id"] = None
        client.add_event_handler(_on_mention,
                                 events.NewMessage(incoming=True))
        if log:
            try:
                log("@ 提醒监听已挂载", "info")
            except Exception:
                pass

    try:
        asyncio.ensure_future(_setup())
        return True
    except Exception:
        with _MENTION_LOCK:
            _MENTION_STATE["installed"] = False
        return False



# 【mk500】TG 账号名缓存：{username: "@xxx"}
#   后台「报数监控」要靠这个显示「TG 是谁」。
#   这里只在 status() 成功拿到 me 时回填，不主动发起网络请求。
_ME_CACHE = {}

# 【mk502】账号名落盘：n28-api 和 n28-admin 是两个进程，内存缓存不互通。
#   主站拿到 me 后写进 me_cache.json，后台读这个文件即可。
_ME_FILE = os.path.join(HERE, "me_cache.json")
_ME_LOCK = threading.Lock()


def me_save(username, label):
    """把某用户的 TG 账号名写进 me_cache.json（{username: '@xxx'}）。"""
    u = str(username or "").strip()
    v = str(label or "").strip()
    if not u or not v:
        return
    try:
        with _ME_LOCK:
            d = {}
            try:
                if os.path.exists(_ME_FILE):
                    with open(_ME_FILE, encoding="utf-8") as f:
                        d = json.load(f) or {}
            except Exception:
                d = {}
            if d.get(u) == v:
                return
            d[u] = v
            tmp = _ME_FILE + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(d, f, ensure_ascii=False, indent=1)
            os.replace(tmp, _ME_FILE)
    except Exception:
        pass


def me_load():
    """读 me_cache.json。供后台进程调用。"""
    try:
        with open(_ME_FILE, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _norm_peer_id(v):
    """把 Telegram peer id 归一成纯实体 id：群/频道去掉 -100 前缀。"""
    try:
        n = int(v)
    except Exception:
        return None
    if n < 0:
        n = -n
    if n >= 1000000000000:
        n -= 1000000000000
    return n


def _is_private_entity(ent):
    """判断目标会话是否为与机器人的 1 对 1 私聊（仅私聊才不存在其他群成员）。"""
    if ent is None:
        return False
    cls_name = type(ent).__name__
    if cls_name == "User":
        return True
    if getattr(ent, "megagroup", False) or getattr(ent, "broadcast", False) or getattr(ent, "gigagroup", False):
        return False
    if cls_name in ("Chat", "Channel", "ChatForbidden", "ChannelForbidden"):
        return False
    return bool(getattr(ent, "bot", False) and not hasattr(ent, "participants_count"))


def _msg_reply_to_id(msg):
    """从 Telethon Message 或 Event 提取 reply_to_msg_id。"""
    if msg is None:
        return None
    for obj in (msg, getattr(msg, "message", None)):
        if obj is None:
            continue
        rid = getattr(obj, "reply_to_msg_id", None)
        if rid:
            try:
                return int(rid)
            except Exception:
                pass
        rto = getattr(obj, "reply_to", None)
        if rto is not None:
            rid2 = getattr(rto, "reply_to_msg_id", None)
            if rid2:
                try:
                    return int(rid2)
                except Exception:
                    pass
    return None


def _msg_mention_user_ids(msg):
    """提取 Telethon 消息 entities 中的可点击艾特目标 user_id（MessageEntityMentionName）。"""
    out = []
    if msg is None:
        return out
    for obj in (msg, getattr(msg, "message", None)):
        if obj is None:
            continue
        ents = getattr(obj, "entities", None) or []
        for e in ents:
            uid = getattr(e, "user_id", None)
            if uid:
                s = str(uid).strip()
                if s and s != "None" and s not in out:
                    out.append(s)
        if out:
            break
    return out


def _receipt_belongs_to_me(txt, my_ids=None, me_username="", msg_id=None,
                           reply_to_msg_id=None, entity_user_ids=None,
                           sent_msg_id=None, is_private=False):
    """严格校验一条余额/下注回执是否属于当前登录的 TG 账号，彻底杜绝抢到别人回执。

    返回 (ok: bool, reason: str, matched_id: str)。
    核心规则：
      1. 只要 sent_msg_id 已知且 msg_id <= sent_msg_id → 一律拒收（发注前的旧消息）。
      2. 只要回执中显式出现他人数字 ID（【ID】 / ID: xxx / 艾特 user_id）且不在 my_ids 中 → 一律拒收。
      3. 只要 sent_msg_id 已知且机器人显式回复了别的 msg_id（reply_to_msg_id != sent_msg_id）→ 拒收。
      4. 必须满足至少一条正向归属证明（本人 ID 命中 / 回复了我刚发的那条消息 / 艾特了 @me_username / 1v1 私聊）才通过；
         在多人大群里绝不猜测或放行无主消息。
    """
    import re as _re
    try:
        from balance_parse import extract_owner_ids
    except Exception:
        def extract_owner_ids(_t):
            return _re.findall(r"【\s*(\d{5,})\s*】", str(_t or ""))

    mine = set()
    for x in (my_ids or []):
        sx = str(x or "").strip()
        if sx and sx != "None":
            mine.add(sx)

    # ① 时序硬闸：发注之前/同条的消息不可能是本次回执
    if sent_msg_id is not None and msg_id is not None:
        try:
            if int(msg_id) <= int(sent_msg_id):
                return False, "older_than_sent", ""
        except Exception:
            pass

    # ② 提取回执中所有显式标注的用户 ID（文本 + Telegram 艾特实体）
    explicit_ids = []
    for uid in extract_owner_ids(txt):
        if uid not in explicit_ids:
            explicit_ids.append(uid)
    for uid in (entity_user_ids or []):
        su = str(uid or "").strip()
        if su and su != "None" and su not in explicit_ids:
            explicit_ids.append(su)
    explicit_set = set(explicit_ids)

    # 显式 ID 硬校验：出现他人 ID 无条件拒绝
    if explicit_set:
        if mine:
            hits = [u for u in explicit_ids if u in mine]
            if not hits:
                return False, "foreign_id:%s" % ",".join(explicit_ids), ""
            # 若机器人显式回复了一条比 sent_msg_id 更早的消息，说明是上一把的迟到回执
            if sent_msg_id is not None and reply_to_msg_id is not None:
                try:
                    if int(reply_to_msg_id) < int(sent_msg_id):
                        return False, "reply_to_older_msg", ""
                except Exception:
                    pass
            return True, "explicit_id_match", hits[0]
        else:
            # 极端情况拿不到 me_id：仅当机器人直接回复了我们刚发的 sent_msg_id 才信任
            if sent_msg_id is not None and reply_to_msg_id is not None:
                try:
                    if int(reply_to_msg_id) == int(sent_msg_id):
                        return True, "reply_to_sent_msg", explicit_ids[0]
                except Exception:
                    pass
            return False, "unknown_self_id", ""

    # ③ 回复目标校验：机器人直接回复某条消息时，必须等于 sent_msg_id
    if sent_msg_id is not None and reply_to_msg_id is not None:
        try:
            if int(reply_to_msg_id) == int(sent_msg_id):
                return True, "reply_to_sent_msg", (next(iter(mine)) if mine else "")
            return False, "reply_to_other_msg:%s!=%s" % (reply_to_msg_id, sent_msg_id), ""
        except Exception:
            pass

    # ④ @username 艾特匹配（精确边界，避免子串误伤）
    uname = str(me_username or "").strip().lstrip("@")
    if uname and txt:
        if _re.search(r"(?<![A-Za-z0-9_])@" + _re.escape(uname) + r"(?![A-Za-z0-9_])",
                      str(txt), _re.IGNORECASE):
            return True, "mention_username", (next(iter(mine)) if mine else "")

    # ⑤ 1 对 1 私聊机器人（群聊绝不走此分支）
    if is_private:
        return True, "private_chat", (next(iter(mine)) if mine else "")

    return False, "unverified_group_msg", ""


class TGWorker:
    """常驻 asyncio 线程 + 同步调用封装。

    【多用户】每个实例绑定一个用户名（self.owner），会话文件与验证码 hash
    都落在该用户自己的目录下，互不干扰。
    """
    def __init__(self, owner=None, slot=0):
        self.owner = _own(owner)      # 归属用户名
        try:
            self.slot = max(0, min(TG_SLOT_MAX - 1, int(slot or 0)))
        except Exception:
            self.slot = 0
        self.loop = None
        self.thread = None
        self.client = None
        self.ready = False
        self._lock = threading.Lock()
        # 登录过程态
        self.phone = ""
        self.phone_code_hash = ""
        self.need_2fa = False
        self._last_send_ts = 0.0   # 上次发送验证码时间戳（本地冷却用）
        # 【修复】从磁盘恢复上次的验证码 hash（跨重启 resend）
        try:
            self._codehash = self._load_code_hash()
            self._last_send_ts = float(self._codehash.get("__ts__") or 0.0)
        except Exception:
            self._codehash = {}
        self.last_error = ""
        # 扫码态
        self.qr = None
        self.qr_status = "idle"      # idle|pending|need_2fa|connected|expired
        self.qr_task = None
        self.qr_lock = asyncio.Lock()
        self.qr_dir = None
        self.qr_account = None
        # 扫码专用 client（独立 session，避免与已登录会话冲突）
        self.qr_client = None
        self.qr_last_error = ""
        self._session_revive_tried = False
        self._last_retry = 0.0        # 上次尝试重连时间戳
        self._retrying = False        # 防止并发重连

    # ---------- 多用户 / 多账号路径 ----------
    def session_path(self):
        """本实例的 TG 会话文件前缀（该用户该槽位专属）。

        【mk460】若因锁冲突启用了 session 副本，则返回副本前缀。
        """
        _ov = getattr(self, "_session_override", None)
        if _ov:
            return _ov
        return session_path_of(self.owner, self.slot)

    def qr_session_path(self):
        """本实例的扫码会话文件前缀（该用户该槽位专属）。"""
        return qr_session_path_of(self.owner, self.slot)

    def codehash_path(self):
        """本实例的验证码 hash 文件路径（该用户该槽位专属）。"""
        return codehash_path_of(self.owner, self.slot)

    # ---------- 生命周期 ----------
    def start(self):
        if self.thread and self.thread.is_alive():
            return True
        self.thread = threading.Thread(target=self._run, name="tg-loop", daemon=True)
        self.thread.start()
        for _ in range(100):
            if self.ready:
                return True
            time.sleep(0.05)
        return self.ready

    def _run(self):
        self.loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self.loop)
        # 加固 1：任何后台任务（含 telethon 自动重连）的未捕获异常
        # 只记录日志，绝不允许冒泡到线程外把 Flask 进程带崩。
        def _loop_exc_handler(loop, context):
            msg = context.get("exception") or context.get("message")
            self.last_error = "loop 异常: %s" % (msg,)
            try:
                print("[tg] loop exception: %r" % (msg,), flush=True)
            except Exception:
                pass
        self.loop.set_exception_handler(_loop_exc_handler)
        # 加固 2：_boot 即使抛 BaseException 也不让线程死透
        try:
            self.loop.run_until_complete(self._boot())
        except Exception as e:
            self.last_error = "boot 崩溃: %s" % e
            try:
                print("[tg] boot crashed: %r" % (e,), flush=True)
            except Exception:
                pass
        self.loop.run_forever()

    async def _boot(self):
        """建立 Telethon 客户端。

        【mk460 修复】针对 `database is locked` 的自动恢复。

        背景（这是本轮真正的病根）：
            mk265 引入了空闲 worker 回收（WORKER_MAX_COUNT=40 / 空闲 900s）。
            回收时 `hard_close()` 用 `submit(..., timeout=10)` 去 await
            `client.disconnect()`，一旦这 10 秒没等到，就直接把
            `self.client = None` 扔掉 —— 但 Telethon 的 SQLite session
            可能还持着一个**未提交事务**，于是留下 `xxx.session-journal`。
            下一次该用户再来（新建 worker → _boot → TelegramClient）时，
            SQLite 判定被锁，抛 `database is locked`，客户端永远起不来
            → 前端就显示「TG 连接已断开（boot failed: database is locked）」。

        修复策略（三重）：
          1) 启动失败若是「锁」类错误 → 主动回收残留 journal 后再重试，
             最多 3 次，间隔递增。
          2) 每次失败都**打印日志**（原来只写 last_error，日志里完全看不到，
             这是本轮排查最痛苦的一点）。
          3) 兜底：若重试仍失败，临时把 session 复制一份给 Telethon 用
             （只读副本，避免锁），保证用户至少能连上。
        """
        if not TELETHON_OK:
            self.ready = True
            return

        _max_try = 3
        for _attempt in range(1, _max_try + 1):
            # 【mk477】关键修复：用**局部变量**持有 client。
            #   原来直接 self.client = TelegramClient(...)，
            #   connect() 抛异常后 except 里只做 self.client = None，
            #   **旧对象和它内部的 SQLiteSession 连接从未被关闭**，
            #   一直握着 session 文件的写锁 → 下一轮重建必然又 locked。
            #   线上日志已证实：连续 3 次都是 database is locked。
            _cli = None
            try:
                _aid, _ahash = _get_tg_creds()
                if not _aid or not _ahash:
                    self.last_error = _MISSING_CREDS_MSG
                    self.ready = False
                    return
                _tg_px = _get_tg_proxy()
                _cli = TelegramClient(self.session_path(), _aid, _ahash,
                                      proxy=_tg_px,
                                      device_model="Samsung SM-G998B",
                                      system_version="13",
                                      app_version="1.0.0")
                # 性能优化：开启 SQLite WAL + 禁用高频群消息实体落盘（避免大群每秒几十次 fsync 拖垮整机 CPU）
                try:
                    _sess = getattr(_cli, "session", None)
                    if _sess is not None:
                        _sess.save_entities = False
                        _conn = getattr(_sess, "_conn", None)
                        if _conn is not None:
                            _conn.execute("PRAGMA journal_mode=WAL")
                            _conn.execute("PRAGMA synchronous=NORMAL")
                            _conn.execute("PRAGMA temp_store=MEMORY")
                            _conn.execute("PRAGMA busy_timeout=5000")
                except Exception:
                    pass
                await _cli.connect()
                # 【mk477】修 AttributeError：
                #   只对确定存在的对象调 is_connected()。
                #   原来在 client 已置 None 的分支里还去访问，
                #   抛 "'NoneType' object has no attribute 'is_connected'"
                #   把真正的 locked 原因完全盖掉（线上日志已证实）。
                if not _cli.is_connected():
                    await _cli.connect()
                if not _cli.is_connected():
                    raise RuntimeError("connect() 返回但链路未就绪")

                # 确认连上后才交给 self.client
                self.client = _cli
                self.ready = True
                # 【mk489c】挂 @ 提醒监听（幂等，内部只执行一次）
                try:
                    install_mention_watcher(_cli, _dbg, owner=self.owner)
                except Exception:
                    pass
                self.last_error = ""
                if _attempt > 1:
                    _dbg("boot 第 %d 次尝试成功（owner=%s slot=%s）"
                         % (_attempt, self.owner, self.slot))
                return
            except Exception as e:
                _emsg = str(e)
                self.last_error = "boot failed: %s" % _emsg
                self.ready = False
                _dbg("boot 失败(第 %d/%d 次) owner=%s slot=%s: %r"
                     % (_attempt, _max_try, self.owner, self.slot, e), "warn")

                # 【mk477】把这个失败的 client 彻底释放：
                #   disconnect + 关掉底层 SQLite 连接 + 清 journal/wal，
                #   否则 fd 泄漏且写锁不释放 → 连环 locked。
                if _cli is not None:
                    try:
                        await self._release_client(_cli)
                    except Exception as _re:
                        _dbg("释放失败 client 异常: %r" % (_re,), "warn")
                try:
                    self.client = None
                except Exception:
                    pass

                _is_lock = ("locked" in _emsg.lower()
                            or "database" in _emsg.lower())
                if not _is_lock or _attempt >= _max_try:
                    if _is_lock:
                        if self._use_session_copy():
                            _dbg("boot 改用 session 副本重试", "warn")
                            continue
                    return

                # 锁冲突：清残留 journal/wal/shm，等待后重试
                self._purge_stale_journal()
                await asyncio.sleep(0.6 * _attempt)

    async def _release_client(self, cli):
        """【mk477】彻底释放一个 TelegramClient，连底层 SQLite 连接一起关。

        为什么必须单独写：
          Telethon 的 disconnect() **只断网络，不关闭 SQLiteSession 的
          数据库连接**。那个连接会一直握着 session 文件的写锁，
          于是下一个 client 打开同一文件必然 database is locked。
          线上「22:26 回收空闲 worker → 22:38 该用户登录即锁死」
          就是这条因果链。

        执行顺序：
          1) await cli.disconnect()   断开网络
          2) 关掉 session 里的 sqlite 连接（释放文件锁）
          3) 清理残留 journal / wal / shm
        """
        if cli is None:
            return
        try:
            await cli.disconnect()
        except Exception:
            pass
        try:
            _sess = getattr(cli, "session", None)
            if _sess is not None:
                for _attr in ("_conn", "conn"):
                    _c = getattr(_sess, _attr, None)
                    if _c is not None:
                        try:
                            _c.close()
                        except Exception:
                            pass
                _cl = getattr(_sess, "close", None)
                if callable(_cl):
                    try:
                        _cl()
                    except Exception:
                        pass
        except Exception:
            pass
        try:
            self._purge_stale_journal()
        except Exception:
            pass

    def _purge_stale_journal(self):
        """删除该 session 的残留 journal / wal / shm。

        SQLite 三种附属文件都会让下一个连接判定「被锁」：
          .session-journal  回滚日志（崩溃 / 未提交事务）
          .session-wal      WAL 预写日志
          .session-shm      WAL 共享内存索引

        【mk477】原来只清 journal，实测线上残留 wal/shm 时照样锁死。
        删不掉（仍被占用）就跳过，不影响主流程。
        """
        base = self.session_path() + ".session"
        n = 0
        for suf in ("-journal", "-wal", "-shm"):
            p = base + suf
            try:
                if os.path.exists(p):
                    _sz = os.path.getsize(p)
                    os.remove(p)
                    _dbg("已清理残留 %s（%d bytes）: %s"
                         % (suf, _sz, p), "warn")
                    n += 1
            except Exception as e:
                _dbg("清理 %s 失败: %r" % (suf, e), "warn")
        return n > 0

    def _use_session_copy(self):
        """把 session 复制成一个临时副本并切换使用（绕开原文件的锁）。

        只在多次重试仍锁死时使用。副本是**独立文件**，
        Telethon 对它的读写不会再和原文件抢锁。
        注意：副本上的写入不会回写原文件，但对「已经授权」的会话
        来说只要能连上就够用（授权信息已经在副本里）。
        """
        try:
            import shutil
            src = self.session_path() + ".session"
            if not os.path.exists(src):
                return False
            dst = self.session_path() + "_lockfix"
            shutil.copy2(src, dst + ".session")
            self._session_override = dst
            _dbg("session 锁死，改用副本: %s" % dst, "warn")
            return True
        except Exception as e:
            _dbg("创建 session 副本失败: %r" % (e,), "warn")
            return False

    def try_reconnect(self, min_interval=20):
        """网络恢复后自动重连：client 为空且距上次尝试超过 min_interval 秒时，
        重新执行一次 _boot（在 loop 里异步跑）。"""
        if not TELETHON_OK or self.qr_status == "saving":
            return False
        now = time.time()
        if self._retrying or (now - self._last_retry) < min_interval:
            return False
        self._last_retry = now
        self._retrying = True
        try:
            if self.loop and self.loop.is_running():
                async def _rec():
                    try:
                        await self._boot()
                    except Exception as e:
                        self.last_error = "reconnect failed: %s" % e
                    finally:
                        self._retrying = False
                asyncio.run_coroutine_threadsafe(_rec(), self.loop)
                return True
            else:
                # loop 未跑，直接重启线程
                self._retrying = False
                self.start()
                return True
        except Exception as e:
            self._retrying = False
            self.last_error = "reconnect error: %s" % e
            return False

    # ---------- 验证码 hash 持久化（跨重启 resend） ----------
    def _load_code_hash(self):
        """读出 {phone: hash} 映射；文件不存在/损坏时返回 {}"""
        import json
        try:
            with open(self.codehash_path(), encoding="utf-8") as f:
                d = json.load(f)
            return d if isinstance(d, dict) else {}
        except Exception:
            return {}
    def _save_code_hash(self, phone, phash):
        """记下 (号码 -> hash)，供重启后走 resend 而不是重新申请"""
        import json
        try:
            fp = self.codehash_path()
            self._codehash = self._load_code_hash()
            self._codehash[phone] = phash
            # 【修复】冷却时间点一并落盘，重启后仍能拦截连点
            self._codehash["__ts__"] = time.time()
            tmp = fp + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(json.dumps(self._codehash, ensure_ascii=False))
            os.replace(tmp, fp)
        except Exception as e:
            self.last_error = "hash 落盘失败: %s" % e
    def _drop_code_hash(self, phone=None):
        """清除持久化 hash（验证成功 / 登出后调用）"""
        import json
        try:
            fp = self.codehash_path()
            d = self._load_code_hash()
            if phone and phone in d:
                d.pop(phone, None)
            else:
                d = {}
            self._codehash = d
            with open(fp, "w", encoding="utf-8") as f:
                f.write(json.dumps(d, ensure_ascii=False))
        except Exception:
            pass

    def _norm_phone(self, phone):
        """号码规范化：去空格/连字符/括号、去前导 0，补 + 号。

        修「发送验证码失败」：用户常按本地写法填 081313580948，
        或区号选错导致拼出无效号码（如 +8681313580948）。
        返回 (规范化号码, 错误消息 or None)。
        """
        p = str(phone or "").strip()
        p = re.sub(r"[\s\-()（）]", "", p)
        if not p:
            return "", "请填写手机号"
        if not p.startswith("+"):
            p = "+" + p
        # 区号后跟前导 0（+6208..., +8608...）-> 去掉区号后的那个 0
        m = re.match(r"^(\+\d{1,4})0+(\d+)$", p)
        if m:
            p = m.group(1) + m.group(2)
        digits = re.sub(r"\D", "", p)
        if len(digits) < 7:
            return p, "号码太短（%s）：请检查是否漏填，或区号是否选对" % p
        if len(digits) > 15:
            return p, "号码太长（%s）：E.164 最多 15 位数字" % p
        return p, None

    def _is_alive(self):
        """底层连接是否真的活着（同步、绝不抛异常）。

        为什么需要它：log_out() 之后再 client.connect() 会造出
        「client 非 None 但未连接」的僵尸对象，仅靠 `if not self.client`
        无法识别，导致自动重连失效、发请求抛
        'Cannot send requests while disconnected'。
        """
        try:
            if not self.client:
                return False
            return bool(self.client.is_connected())
        except Exception:
            return False

    def _wait_alive(self, timeout=10.0, step=0.2):
        """轮询等待底层连接恢复，最多 timeout 秒。返回最终是否连通。

        用于退出登录后立刻发验证码的场景：try_reconnect 是异步的，
        不等待的话第二次检测仍会看到 disconnected。
        """
        import time as _t
        end = _t.time() + max(0.0, float(timeout))
        while _t.time() < end:
            if self._is_alive():
                return True
            _t.sleep(step)
        return self._is_alive()

    def _purge_session_files(self):
        """删除本地 session 落盘文件（退出登录用，符合「退出即清凭证」要求）。

        返回被删除的文件列表。
        """
        import os
        removed = []
        for base in (self.session_path(), self.qr_session_path()):
            for suf in (".session", ".session-journal"):
                p = base + suf
                try:
                    if os.path.exists(p):
                        os.remove(p)
                        removed.append(p)
                except Exception:
                    pass
        return removed

    async def _ctx_bound(self, coro, owner, mode=None):
        """【mk105】在 loop 线程内先恢复用户上下文与彩种模式，再执行协程。"""
        if _uc is not None and owner:
            try:
                _uc.set_current(owner)
                if mode is not None:
                    _uc.set_mode(mode)
            except Exception:
                pass
        previous_slot = get_slot()
        set_slot(self.slot)
        try:
            return await coro
        finally:
            set_slot(previous_slot)
            if _uc is not None:
                try:
                    _uc.clear_mode()
                    _uc.clear_current()
                except Exception:
                    pass

    def submit(self, coro, timeout=30):
        """把协程提交到常驻 loop 并同步等待结果；异常一律吞掉并记录，
        避免 TG 网络抖动把整个 Flask 进程带崩。

        【mk105】提交时把调用方的用户上下文与彩种模式带进协程（见 _ctx_bound）。
        """
        if not self.loop:
            self.last_error = "TG loop 未启动"
            return {"ok": False, "error": self.last_error}
        _cur_mode = None
        if _uc is not None:
            try:
                _cur_mode = _uc.get_mode()
            except Exception:
                _cur_mode = None
        try:
            fut = asyncio.run_coroutine_threadsafe(
                self._ctx_bound(coro, self.owner, _cur_mode), self.loop)
            return fut.result(timeout=timeout)
        except concurrent.futures.TimeoutError:
            try:
                fut.cancel()
            except Exception:
                pass
            self.last_error = "TG 请求超时(%ss)：网络不通" % timeout
            try:
                print("[tg] submit timeout %ss" % timeout, flush=True)
            except Exception:
                pass
            return {"ok": False, "error": self.last_error, "msg": self.last_error, "timeout": True}
        except Exception as e:
            self.last_error = "TG 调用异常: %s" % e
            try:
                print("[tg] submit error: %r" % (e,), flush=True)
            except Exception:
                pass
            return {"ok": False, "error": self.last_error}

    # ---------- 基础信息 ----------
    async def _is_authorized(self):
        """【tgfix】返回是否已授权。

        坑：telethon 的 `client._authorized` 一旦被写成 False 就**永久** False
        （`users.py:219 if self._authorized is None` 只在首次才去探测），
        一次超时/网络抖动就会让这个账号从此一直报「TG 未授权，请先登录」，
        直到进程重启才恢复。

        这里做两件事：
          1) 缓存为 False 时不直接信，清回 None 让它重新探测（最多 2 次）；
          2) 仍失败则返回 False，但**不把 False 留在缓存里**。
        """
        if not self.client:
            return False
        try:
            ok = await self.client.is_user_authorized()
        except Exception:
            try:
                self.client._authorized = None
            except Exception:
                pass
            return False
        if ok:
            return True
        # 缓存说 False —— 清掉并立刻重新探测一次，避免超时造成的误判被永久记住
        try:
            self.client._authorized = None
            ok2 = await self.client.is_user_authorized()
        except Exception:
            ok2 = False
        if not ok2:
            try:
                self.client._authorized = None
            except Exception:
                pass
        return bool(ok2)

    async def _me_dict(self, include_avatar=True):
        me = await self.client.get_me()
        phone = me.phone or ""
        masked = ("+" + phone[:3] + "****" + phone[-4:]) if len(phone) >= 7 else phone
        if include_avatar:
            avatar = await self._fetch_avatar(me)
        else:
            cached_avatar = os.path.join(HERE, "avatars", "u_%s.jpg" % me.id)
            avatar = "/avatars/u_%s.jpg" % me.id if os.path.isfile(cached_avatar) else ""
        return {
            "tg_id": me.id,
            "username": me.username or "",
            "first_name": me.first_name or "",
            "last_name": me.last_name or "",
            "nickname": (me.first_name or "") + (me.last_name or ""),
            "phone": phone,
            "phone_masked": masked,
            "avatar": avatar,
        }
    async def _fetch_avatar(self, ent):
        """【mk97】通用 TG 头像下载：支持用户 / 群 / 频道 / 机器人。

        下载到 web/avatars/<kind>_<id>.jpg，返回可访问 URL（/avatars/xxx.jpg）；
        无头像或失败返回空串。已缓存文件按 TTL 复用，避免每次轮询都下载。
        """
        try:
            import os, time as _t
            if not ent or not getattr(ent, "photo", None):
                return ""
            _kind = "u"
            if getattr(ent, "broadcast", False) or getattr(ent, "megagroup", False):
                _kind = "c"
            elif not getattr(ent, "first_name", None) and not getattr(ent, "username", None):
                _kind = "c"
            av_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "avatars")
            os.makedirs(av_dir, exist_ok=True)
            fname = "%s_%s.jpg" % (_kind, ent.id)
            fpath = os.path.join(av_dir, fname)
            # 已缓存且未过期 → 直接复用（默认 3 天）
            _ttl = 3 * 24 * 3600
            if os.path.exists(fpath) and os.path.getsize(fpath) > 0:
                if (_t.time() - os.path.getmtime(fpath)) < _ttl:
                    return "/avatars/" + fname
            buf = await self.client.download_profile_photo(ent, file=bytes)
            if not buf:
                # 下载不到但本地有旧图 → 继续用旧的，避免头像闪烁
                if os.path.exists(fpath) and os.path.getsize(fpath) > 0:
                    return "/avatars/" + fname
                return ""
            with open(fpath, "wb") as f:
                f.write(buf)
            # 【mk459 修复】原来这里写 self.log(...)，但 TGWorker 类里**没有** log 方法
            #   → 抛 AttributeError('TGWorker' object has no attribute 'log')
            #   → 被 _fetch_avatar 的 except 吞掉 → 走"失败"分支返回 ""
            #   → 更严重的是：_me_dict() 整个调用被 submit() 判为异常，
            #     前端拿不到账号信息，表现就是"明明登录着却显示未登录"。
            _dbg("TG 头像已下载: %s (%d bytes)" % (fname, len(buf)))
            return "/avatars/" + fname
        except Exception as e:
            _dbg("TG 头像下载失败: %s" % e)
            try:
                import os
                fpath = os.path.join(os.path.dirname(os.path.abspath(__file__)), "avatars", "%s_%s.jpg" % ("u", ent.id))
                if os.path.exists(fpath) and os.path.getsize(fpath) > 0:
                    return "/avatars/" + os.path.basename(fpath)
            except Exception:
                pass
            return ""


    # ---------- 对外同步 API ----------
    def page_status_probe(self):
        """Refresh display state off the HTTP thread, without downloading avatars."""
        if self.qr_status == "saving":
            return {"connected": False, "authorized": None, "reconnecting": True}
        if self.loop is None or not self.ready:
            self.start()
        if self.client is None or not self._is_alive():
            self.try_reconnect()
            return {"connected": False, "authorized": None, "reconnecting": True}
        return self.submit(self._page_status_async(), timeout=6)

    async def _page_status_async(self):
        # Revoked/unregistered auth keys must immediately resolve to authorized=False
        # instead of trapping the user on "正在恢复 Telegram 连接" forever.
        try:
            auth = await self.client.is_user_authorized()
            if not auth:
                return {"connected": True, "authorized": False}
            account = await self._me_dict(include_avatar=False)
            return {"connected": True, "authorized": True, "account": account}
        except Exception as e:
            if type(e).__name__ in (
                "AuthKeyUnregisteredError", "AuthKeyInvalidError", "AuthKeyDuplicatedError",
                "SessionRevokedError", "SessionExpiredError", "UserDeactivatedError",
                "UserDeactivatedBanError", "UnauthorizedError",
            ):
                return {"connected": True, "authorized": False}
            raise

    def status(self):
        if self.qr_status == "saving":
            return {"connected": False, "authorized": False, "telethon": TELETHON_OK,
                    "reconnecting": True, "error": "正在保存扫码登录"}
        # 兜底：确保事件循环 / client 已创建，避免重启后首次调用因 loop 为 None 误报未连接
        if self.loop is None or not self.ready:
            try:
                self.start()
            except Exception as e:
                self.last_error = str(e)
        if not self.client:
            # 自动重连：网络恢复后无需重启后端
            self.try_reconnect()
            return {"connected": False, "authorized": False,
                    "error": self.last_error or "TG 未连接：网络不通，请开启全局 VPN 或配置代理",
                    "telethon": TELETHON_OK, "reconnecting": self._retrying}
        # 【修复】client 存在但底层已断开（僵尸连接，如退出登录后再 connect 造成的）
        # 同样必须走重连，否则状态会永远卡在未连接、且发请求必报
        # 'Cannot send requests while disconnected'。
        if not self._is_alive():
            self.try_reconnect()
            return {"connected": False, "authorized": False,
                    "error": self.last_error or "TG 连接已断开，正在自动重连…",
                    "telethon": TELETHON_OK, "reconnecting": self._retrying}
        try:
            auth = self.submit(self._is_authorized(), timeout=15)
        except Exception as e:
            return {"connected": False, "authorized": False,
                    "error": self.last_error or str(e), "telethon": TELETHON_OK}
        # submit() returns an error dict on timeout; a nonempty dict is not authorization.
        auth = (auth is True)
        if not auth and self.last_error:
            return {"connected": False, "authorized": False,
                    "error": self.last_error, "telethon": TELETHON_OK}
        out = {"connected": True, "authorized": bool(auth),
               "telethon": TELETHON_OK, "error": TELETHON_ERR}
        if auth:
            try:
                out["account"] = self.submit(self._me_dict(), timeout=15)
                # 【mk500】顺手把账号名缓存起来，供后台「报数监控」读取
                try:
                    _acc = out.get("account") or {}
                    _un = str(_acc.get("username") or "").lstrip("@")
                    if _un:
                        _ME_CACHE[self.owner] = "@" + _un
                        me_save(self.owner, "@" + _un)
                    elif _acc.get("id"):
                        _ME_CACHE[self.owner] = "id:%s" % _acc.get("id")
                        me_save(self.owner, "id:%s" % _acc.get("id"))
                except Exception:
                    pass
            except Exception as e:
                out["error"] = str(e)
        return out

    def send_code(self, phone):
        _aid, _ahash = _get_tg_creds()
        if not _aid or not _ahash:
            return {"ok": False, "msg": _MISSING_CREDS_MSG}
        if not self.start():
            return {"ok": False, "msg": "TG 引擎未就绪"}
        if not TELETHON_OK:
            return {"ok": False, "msg": "telethon 未安装: %s" % TELETHON_ERR}
        # 【修复】发送验证码前先确认底层连接。
        # 之前直接进 _send_code_async，僵尸连接会抛
        # ConnectionError('Cannot send requests while disconnected') 给用户。
        if not self._is_alive():
            self.try_reconnect(min_interval=5)
            # 异步重连需要时间，等一会儿再判定，避免「刚退出就发码」误报未连接
            if not self._wait_alive(12):
                return {"ok": False, "connected": False,
                        "msg": "TG 未连接：%s" % (self.last_error or
                               "正在自动重连，请稍后重试（若持续失败请检查 VPN）")}
        phone = (phone or "").strip()
        if not phone:
            return {"ok": False, "msg": "请填写完整的手机号（含国家区号，例如 +86...）"}
        # 【修复】号码规范化 + 格式预校验（原来直接拼就发，手机号写错
        # 只会抛 PhoneNumberInvalidError 给用户，看不出哪里错）
        phone, _perr = _norm_phone_number(phone)
        if _perr:
            return {"ok": False, "msg": _perr}
        # 【修复】本地冷却：避免连点导致 Telegram 限流升级
        _now = time.time()
        _el = _now - getattr(self, "_last_send_ts", 0.0)
        _cd = getattr(sys.modules[__name__], "SEND_COOLDOWN", 45)
        # 已有 hash 时（= 刚发过）才拦；没有 hash 说明是首次发起，放行
        _has_h = bool((self._codehash or {}).get(phone))
        if _has_h and _el < _cd:
            _remain = int(_cd - _el) + 1
            return {"ok": False, "need_wait": True, "remain": _remain,
                    "msg": "刚刚已经发过一次验证码了，请等 %d 秒后再重试"
                           "（连点会让 Telegram 限流变严）。"
                           "如果已经收到验证码，可以直接填下面的输入框。" % _remain}
        try:
            # 已是本机已授权会话 -> 直接复用
            if self.submit(self._is_authorized(), timeout=15):
                self.phone = phone
                return {"ok": True, "mode": "reuse",
                        "account": self.submit(self._me_dict(), timeout=15)}
            res = self.submit(self._send_code_async(phone), timeout=60)
            return res
        except Exception as e:
            return {"ok": False, "msg": "发送验证码失败: %s" % e}

    async def _send_code_async(self, phone):
        if not self.client:
            return {"ok": False, "connected": False,
                    "msg": "TG 未连接：网络不通，请开启全局 VPN 或配置代理（%s）"
                           % (self.last_error or "client 未初始化")}
        # 【修复】僵尸连接（非 None 但未连接）也要给可读提示，而不是抛原始异常
        try:
            if not self.client.is_connected():
                return {"ok": False, "connected": False,
                        "msg": "TG 连接已断开（%s），正在自动重连，请稍后重试"
                               % (self.last_error or "disconnected")}
        except Exception:
            return {"ok": False, "connected": False, "msg": "TG 连接状态异常，请稍后重试"}
        # 【修复】把持久化的 hash 注入 telethon，让它走 ResendCodeRequest
        # 而不是「全新申请」（全新申请会被 TG 拒为 SendCodeUnavailableError）
        _cached = (self._codehash or {}).get(phone)
        if _cached:
            try:
                self.client._phone_code_hash[phone] = _cached
            except Exception:
                pass
        try:
            # 【fixb·C】同 water 侧：显式 allow_app_hash=False，避免验证码
            # 被投进「已登录的 TG 客户端」导致用户以为没收到。
            # 线上实证：主站验证码请求 22/22 次都是 SentCodeTypeApp。
            # 【fixb·I】同 water 侧：传完整 CodeSettings 打开所有投递通道。
            # 标准 send_code_request 传 CodeSettings() 全默认，
            # Telegram 不会启用 flashcall/missed_call/firebase。
            try:
                from telethon import functions as _tlf3
                from telethon.tl import types as _tlt3
                _cs3 = _tlt3.CodeSettings(
                    allow_flashcall=True, current_number=True,
                    allow_app_hash=False, allow_missed_call=True,
                    allow_firebase=True, unknown_number=False)
                _aid3, _ahash3 = _get_tg_creds()
                sent = await self.client(_tlf3.auth.SendCodeRequest(
                    phone, _aid3, _ahash3, _cs3))
                try:
                    self.client._phone_code_hash[phone] = sent.phone_code_hash
                except Exception:
                    pass
            except Exception as _e3:
                print("[warn] 完整 CodeSettings 发码失败，回退标准: %r"
                      % (_e3,), flush=True)
                sent = await self.client.send_code_request(phone)
        except Exception as _e:
            _n = type(_e).__name__
            # 【修复】"所有发送方式已用完" -> 用已有 hash 显式 resend
            if "SendCodeUnavailable" in _n or ("ResendCode" in _n):
                if _cached:
                    try:
                        from telethon.tl.functions.auth import ResendCodeRequest
                        sent = await self.client(ResendCodeRequest(phone, _cached))
                        self.phone = phone
                        self.phone_code_hash = sent.phone_code_hash
                        self._save_code_hash(phone, sent.phone_code_hash)
                        self.need_2fa = False
                        return {"ok": True, "mode": "code", "need_code": True,
                                "phone": phone, "resent": True,
                                "hint": "验证码已重新发送到 TG 客户端"}
                    except Exception as _e2:
                        return {"ok": False, "connected": True, "need_wait": True,
                                "msg": "Telegram 暂时限制了验证码下发（%s）。"
                                       "请等待 5~30 分钟后重试；期间可在 Telegram 客户端里"
                                       "直接查看已收到的验证码。"
                                       "（重发也失败：%s）" % (phone, _e2)}
                return {"ok": False, "connected": True, "need_wait": True,
                        "msg": "Telegram 暂时限制了该号码的验证码下发（%s）。"
                               "多为短时间反复申请导致，请等待 5~30 分钟后重试。"
                               "如果之前已经收到过验证码，可直接填入使用。" % phone}
            if "PhoneNumberInvalid" in _n:
                return {"ok": False, "connected": True,
                        "msg": "号码无效（%s）：请确认①区号是否选对（当前号码以该区号开头）"
                               "②号码不要带本国前导 0。Telegram 会对无效号码直接拒绝。" % phone}
            if "FloodWait" in _n:
                _w = getattr(_e, "seconds", 0) or 0
                if not _w:
                    _m = re.search(r"(\d+)\s*seconds", str(_e))
                    _w = int(_m.group(1)) if _m else 0
                _h = _w / 3600.0
                if _w >= 3600:
                    _tip = ("Telegram 已限制该号码验证码下发，剩余约 %.1f 小时。"
                            "这是短时间内反复点「发送验证码」触发的风控，"
                            "请停止重试、等待计时结束；"
                            "若急需登录，改用「扫码登录」更稳妥（不涉及发码）。" % _h)
                else:
                    _tip = "请求过于频繁，请等待 %s 秒后重试" % _w
                return {"ok": False, "connected": True, "need_wait": True,
                        "wait_seconds": _w, "msg": _tip}
            if "ApiIdInvalid" in _n:
                return {"ok": False, "connected": True, "msg": "API ID 无效，请检查配置"}
            return {"ok": False, "connected": True, "msg": "发送失败：%s" % _e}
        self.phone = phone
        self.phone_code_hash = sent.phone_code_hash
        self._last_send_ts = time.time()   # 【修复】记冷却时间点
        # 【修复】落盘，服务重启后仍能 resend
        self._save_code_hash(phone, sent.phone_code_hash)
        self.need_2fa = False
        # 【新增】把 Telegram 的投递方式告诉用户。
        # 对已注册过 TG 的号码，TG 默认把码发到已登录的 TG App（而非短信），
        # 用户一直等短信会误以为「收不到验证码」。
        _ct = getattr(sent, "type", None)
        _ctype = type(_ct).__name__ if _ct is not None else ""
        _clabel = _code_type_label(_ct)
        try:
            # 【mk476】tg_api 模块里没有 log()，这行原来必然 NameError 被吞掉，
            #   等价于验证码发送日志从来没打出来过。改用 print 落 stdout。
            print("[info] TG 验证码已发送 -> %s 方式=%s"
                  % (phone, _ctype or "?"), flush=True)
        except Exception:
            pass
        return {"ok": True, "mode": "code", "need_code": True,
                "phone": phone,
                "code_type": _ctype,
                "code_type_label": _clabel,
                "hint": _clabel}

    def verify_code(self, code):
        if not TELETHON_OK:
            return {"ok": False, "msg": "telethon 未安装"}
        if not self.phone_code_hash:
            # 【修复】内存 hash 丢了（比如服务重启）就从磁盘恢复
            _ph = (self._codehash or {}).get(self.phone) if self.phone else None
            if _ph:
                self.phone_code_hash = _ph
        if not self.phone_code_hash:
            return {"ok": False, "msg": "请先获取验证码"}
        try:
            return self.submit(self._verify_async(code), timeout=60)
        except Exception as e:
            return {"ok": False, "msg": "验证失败: %s" % e}

    async def _verify_async(self, code):
        if not self.client:
            return {"ok": False, "connected": False,
                    "msg": "TG 未连接：网络不通，请开启全局 VPN 或配置代理"}
        try:
            await self.client.sign_in(self.phone, code=str(code).strip(),
                                      phone_code_hash=self.phone_code_hash)
        except SessionPasswordNeededError:
            self.need_2fa = True
            return {"ok": False, "need_2fa": True, "msg": "该账号已开启二级密码，请输入二级密码"}
        except Exception as e:
            return {"ok": False, "msg": "验证码错误或已过期: %s" % e}
        self.need_2fa = False
        # 【修复】登录成功，清掉持久化的验证码 hash（已无 resend 需求）
        self._drop_code_hash(self.phone)
        self.phone_code_hash = ""
        return {"ok": True, "status": "connected",
                "account": await self._me_dict()}

    def verify_2fa(self, password):
        if not TELETHON_OK:
            return {"ok": False, "msg": "telethon 未安装"}
        try:
            return self.submit(self._verify_2fa_async(password), timeout=60)
        except Exception as e:
            return {"ok": False, "msg": "二级密码校验失败: %s" % e}

    async def _verify_2fa_async(self, password):
        # 【mk2·修复】原实现 `except Exception -> 二级密码错误`，
        # 把「网络超时 / 未连接 / 会话失效」全部误报成「二级密码错误」，
        # 用户明明密码正确却一直看到「错误」（用户实际反馈的 bug）。
        # 这里按异常类型分流，只有真正 AuthKey/密码类错误才提示密码错误。
        if not self.client:
            return {"ok": False, "need_retry": True,
                    "msg": "TG 未连接（网络不通），请开启全局 VPN 或配置代理后重试"}
        try:
            if not await self._is_authorized():
                pass          # 未授权正是我们要处理的场景，继续走 sign_in
        except Exception:
            pass
        pwd = str(password or "")
        if not pwd:
            return {"ok": False, "msg": "请输入二级密码"}
        # 【mk2】Telegram 二级密码对「首尾空格」敏感，不能自动 strip；
        # 仅去掉尾部误带的换行（手机输入法/粘贴常见）。
        pwd = pwd.replace("\r", "").replace("\n", "")
        try:
            await self.client.sign_in(password=pwd)
        except SessionPasswordNeededError:
            return {"ok": False, "need_2fa": True, "msg": "二级密码不正确，请重新输入"}
        except Exception as e:
            _n = type(e).__name__
            _s = str(e)
            _low = (_n + " " + _s).lower()
            # 真正的密码错误
            if ("passwordhashinvalid" in _low or "password" in _low
                    or "authkey" in _low):
                return {"ok": False, "need_2fa": True,
                        "msg": "二级密码不正确，请确认后重新输入（%s）" % (type(e).__name__,)}
            # 网络/连接类：明确告知是网络问题，不要误导用户改密码
            if any(k in _low for k in ("timeout", "timed out", "connection",
                                       "network", "disconnected", "flood")):
                return {"ok": False, "need_retry": True,
                        "msg": "网络异常导致校验未完成（%s），请稍后重试或换网络"% (_n,)}
            return {"ok": False, "msg": "二级密码校验失败：%s（%s）" % (_s, _n)}
        self.need_2fa = False
        return {"ok": True, "status": "connected", "account": await self._me_dict()}

    # ---------- 扫码登录 ----------
    def qr_start(self):
        if not self.start():
            return {"ok": False, "msg": "TG 引擎未就绪: %s" % (self.last_error or "未知原因")}
        if not TELETHON_OK:
            return {"ok": False, "msg": "telethon 未安装"}
        try:
            # 扫码走独立会话，与已登录的 my_tg.session 完全隔离。
            # 已有登录态不影响出码；扫完码后新账号写进 qr_login_session。
            r = self.submit(self._qr_start_async(), timeout=40)
            return r
        except Exception as e:
            self.qr_last_error = str(e)
            return {"ok": False, "msg": "生成二维码失败: %s" % e}

    async def _qr_start_async(self):
        if self.qr_status == "saving":
            return {"ok": False, "msg": "正在保存扫码登录，请稍候"}
        async with self.qr_lock:
            await self._reset_qr_attempt()
            self.qr_status = "idle"
            self.qr_account = None
            self.qr_last_error = ""
            self.qr_dir = tempfile.TemporaryDirectory(
                prefix=".tg-qr-", dir=os.path.dirname(self.qr_session_path()))
            try:
                _aid_q, _ahash_q = _get_tg_creds()
                if not _aid_q or not _ahash_q:
                    raise RuntimeError(_MISSING_CREDS_MSG)
                self.qr_client = TelegramClient(
                    os.path.join(self.qr_dir.name, "login"), _aid_q, _ahash_q,
                    proxy=_get_tg_proxy(),
                    device_model="Samsung SM-G998B", system_version="13",
                    app_version="1.0.0", connection_retries=2, retry_delay=2,
                    timeout=10, request_retries=2)
                await asyncio.wait_for(self.qr_client.connect(), timeout=25)
                if not self.qr_client.is_connected():
                    raise ConnectionError("连接 Telegram 未建立")
                self.qr = await asyncio.wait_for(self.qr_client.qr_login(), timeout=10)
                self.qr_status = "pending"
                self.qr_task = asyncio.create_task(self._watch_qr(self.qr))
                # 先让 Telethon 注册扫码事件，再把二维码交给浏览器。
                await asyncio.sleep(0)
                return {"ok": True, "status": "pending", "qr_url": self.qr.url}
            except Exception as exc:
                await self._close_qr_client()
                return self._qr_failed("连接 Telegram 或生成二维码失败", exc)

    async def _cancel_qr_login(self):
        async with self.qr_lock:
            await self._reset_qr_attempt()
            self.qr_status = "idle"
            self.qr_account = None

    async def _reset_qr_attempt(self):
        task, self.qr_task = self.qr_task, None
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await self._close_qr_client()

    async def _close_qr_client(self):
        client, self.qr_client = self.qr_client, None
        qr_dir, self.qr_dir = self.qr_dir, None
        self.qr = None
        try:
            if client is not None:
                try:
                    await asyncio.wait_for(client.disconnect(), timeout=5)
                finally:
                    client.session.close()
        except Exception as exc:
            _dbg("关闭扫码会话失败 (%s)" % type(exc).__name__, "warn")
        finally:
            if qr_dir is not None:
                try:
                    qr_dir.cleanup()
                except OSError as exc:
                    _dbg("清理扫码临时目录失败 (%s)" % type(exc).__name__, "warn")

    def _qr_failed(self, message, exc):
        self.qr_last_error = "%s（%s）" % (message, type(exc).__name__)
        self.qr_status = "failed"
        _dbg(self.qr_last_error, "warn")
        return {"ok": False, "status": "failed", "msg": self.qr_last_error}

    async def _watch_qr(self, qr):
        try:
            me = await qr.wait()
        except asyncio.TimeoutError:
            self.qr_status = "expired"
            await self._close_qr_client()
            return
        except SessionPasswordNeededError:
            self.qr_status = "need_2fa"
            await asyncio.sleep(180)
            async with self.qr_lock:
                if self.qr is qr and self.qr_status == "need_2fa":
                    self.qr_status = "expired"
                    await self._close_qr_client()
            return
        except Exception as exc:
            self._qr_failed("Telegram 未能完成扫码确认，请重新扫码", exc)
            await self._close_qr_client()
            return
        async with self.qr_lock:
            await self._finish_qr_login(me)

    async def _finish_qr_login(self, me):
        self.qr_status = "saving"
        replaced = False
        try:
            if me is None or not getattr(me, "id", None):
                raise RuntimeError("未取得 Telegram 账号信息")
            qr_session = self.qr_client.session
            qr_session.save()
            src = Path(qr_session.filename).resolve()
            dst = Path(session_path_of(self.owner, self.slot) + ".session")
            with tempfile.TemporaryDirectory(prefix=".tg-save-", dir=dst.parent) as temp:
                snapshot = Path(temp) / "login.session"
                self._snapshot_qr_session(src, snapshot)
                # 等待此前已经启动的重连，避免旧客户端在替换时仍持有 SQLite 连接。
                async def wait_for_reconnect():
                    while self._retrying:
                        await asyncio.sleep(0.05)
                await asyncio.wait_for(wait_for_reconnect(), timeout=10)
                old = self.client
                if old is not None:
                    await asyncio.wait_for(old.disconnect(), timeout=5)
                    old.session.close()
                    self.client = None
                self.ready = False
                if any(Path(str(dst) + suffix).exists() for suffix in ("-wal", "-shm", "-journal")):
                    raise RuntimeError("正式会话仍有未处理的 SQLite 日志")
                os.replace(snapshot, dst)
                replaced = True
                self._session_override = None
            await self._close_qr_client()
            await asyncio.wait_for(self._boot(), timeout=15)
            if self.client is None or not self.client.is_connected():
                raise ConnectionError("正式会话暂未连接")
            account = await asyncio.wait_for(self.client.get_me(), timeout=10)
            if getattr(account, "id", None) != me.id:
                raise RuntimeError("正式会话未验证为本次扫码账号")
            self.qr_account = {
                "tg_id": account.id, "username": account.username or "",
                "nickname": (account.first_name or "") + (account.last_name or ""),
                "phone": account.phone or "",
            }
            self.qr_last_error = ""
            self.last_error = ""
            self.qr_status = "connected"
            from tg_page_status import invalidate
            invalidate(self)
            return {"ok": True, "status": "connected", "account": self.qr_account}
        except Exception as exc:
            message = ("登录态已保存，暂未连上 Telegram，请刷新页面重试"
                       if replaced else "扫码已确认，但网站未能保存登录态，请重新扫码")
            return self._qr_failed(message, exc)
        finally:
            await self._close_qr_client()

    @staticmethod
    def _snapshot_qr_session(src, snapshot):
        from contextlib import closing
        with closing(sqlite3.connect(src.as_uri() + "?mode=ro", uri=True, timeout=3)) as source:
            with closing(sqlite3.connect(snapshot, timeout=3)) as target:
                source.backup(target)
                row = target.execute("SELECT length(auth_key) FROM sessions").fetchone()
                if not row or row[0] != 256:
                    raise RuntimeError("扫码会话缺少有效授权数据")
        snapshot.chmod(0o600)

    def qr_status_of(self):
        st = self.qr_status
        out = {"status": st, "authorized": st == "connected"}
        if st == "pending" and self.qr is not None:
            out["qr_url"] = self.qr.url
        if st == "failed":
            out["msg"] = self.qr_last_error
        if st == "expired":
            out["msg"] = "二维码已过期，请刷新后重新扫码"
        return out

    def qr_recreate(self):
        return self.qr_start()

    def qr_2fa(self, password):
        if not TELETHON_OK:
            return {"ok": False, "msg": "telethon 未安装"}
        return self.submit(self._qr_2fa_async(password), timeout=60)

    async def _qr_2fa_async(self, password):
        async with self.qr_lock:
            if self.qr_status != "need_2fa" or self.qr_client is None:
                return {"ok": False, "msg": "扫码会话已结束，请查看当前扫码状态"}
            if not password:
                return {"ok": False, "need_2fa": True, "msg": "请输入二级密码"}
            try:
                me = await asyncio.wait_for(self.qr_client.sign_in(password=password), timeout=15)
            except (PasswordHashInvalidError, SessionPasswordNeededError):
                return {"ok": False, "need_2fa": True, "msg": "二级密码不正确，请重新输入"}
            except Exception as exc:
                return {"ok": False, "need_retry": True,
                        "msg": "二级密码校验未完成（%s），请重试" % type(exc).__name__}
            return await self._finish_qr_login(me)

    # ---------- 群组/频道/机器人 ----------
    async def _dialogs_async(self):
        """【mk97】列出已加入的群组/频道/机器人（最多 200 个），带群头像。"""
        out = []
        try:
            async for d in self.client.iter_dialogs(limit=200):
                if d.is_user and not d.entity.bot:
                    continue
                if d.is_group:
                    kind = "group"
                elif d.is_channel:
                    kind = "channel"
                else:
                    kind = "bot" if getattr(d.entity, "bot", False) else "chat"
                out.append({
                    "id": d.id,
                    "name": d.name or "",
                    "kind": kind,
                    "members": getattr(d.entity, "participants_count", None),
                    "username": getattr(d.entity, "username", "") or "",
                    "_ent": d.entity,
                })
            # 顺带下载前 40 个的头像（避免 200 个全部下载拖慢接口）
            for it in out[:40]:
                try:
                    it["avatar"] = await self._fetch_avatar(it.pop("_ent", None))
                except Exception:
                    it["avatar"] = ""
            for it in out[40:]:
                it.pop("_ent", None)
                it.setdefault("avatar", "")
        except Exception as e:
            for it in out:
                it.pop("_ent", None)
            return {"list": out, "error": str(e)}
        return {"list": out}

    async def resolve_target_info(self, target):
        """【mk97】解析投注窗口目标 → {name, username, kind, avatar, id}。

        用于「添加投注窗口」时自动补全群名称与群头像，用户不必手填名称。
        解析失败返回带 error 的 dict，不抛异常。
        """
        raw = (target or "").strip()
        if not raw:
            return {"error": "空目标"}
        if not self.client:
            return {"error": "TG 未连接"}
        try:
            if not await self._is_authorized():
                return {"error": "TG 未登录"}
        except Exception as e:
            return {"error": "TG 状态异常: %s" % e}
        async def _do():
            t = _norm_target(raw)
            if isinstance(t, str) and t.lstrip("-").isdigit():
                t = int(t)
            ent = await self.client.get_entity(t)
            if hasattr(ent, "participants_count") and not getattr(ent, "participants_count", None):
                try:
                    full = await self.client.get_entity(ent)
                    ent = full or ent
                except Exception:
                    pass
            if getattr(ent, "broadcast", False):
                kind = "channel"
            elif getattr(ent, "megagroup", False) or getattr(ent, "participants_count", None) is not None:
                kind = "group"
            elif getattr(ent, "bot", False):
                kind = "bot"
            else:
                kind = "chat" if not getattr(ent, "first_name", None) else "user"
            name = ""
            try:
                if kind in ("group", "channel", "chat") and getattr(ent, "title", None):
                    name = ent.title
                else:
                    name = ((getattr(ent, "first_name", "") or "") + (getattr(ent, "last_name", "") or "")) or getattr(ent, "title", "") or ""
            except Exception:
                name = ""
            return {
                "id": getattr(ent, "id", None),
                "name": name or "",
                "username": getattr(ent, "username", "") or "",
                "kind": kind,
                "members": getattr(ent, "participants_count", None),
                "avatar": await self._fetch_avatar(ent),
            }
        return await _do()

    async def _search_async(self, keyword):
        """全局搜索公开群组/频道/机器人。
        兼容三种输入：群链接(t.me/xxx)、@username、数字群 id。
        先尝试直连实体解析，成功即返回该目标；失败再回落全局关键词搜索。
        """
        raw = (keyword or "").strip()
        if not raw:
            return {"list": [], "keyword": raw}
        out = []
        seen = set()

        def _kind_of(c):
            if getattr(c, "broadcast", False):
                return "channel"
            if getattr(c, "megagroup", False):
                return "group"
            if getattr(c, "bot", False):
                return "bot"
            return "chat"

        def _push(chat):
            cid = getattr(chat, "id", None)
            if cid is None or cid in seen:
                return
            seen.add(cid)
            out.append({
                "id": cid,
                "name": getattr(chat, "title", "") or getattr(chat, "first_name", "") or "",
                "kind": _kind_of(chat),
                "username": getattr(chat, "username", "") or "",
                "members": getattr(chat, "participants_count", None),
            })

        # ① 链接 / @username / 数字 id → 直连解析
        resolve_target = None
        low = raw.lower()
        if low.startswith("http://") or low.startswith("https://") or "t.me/" in low or low.startswith("telegram.me/"):
            resolve_target = raw
        elif raw.startswith("@"):
            resolve_target = raw[1:]
        elif raw.lstrip("-").isdigit():
            try:
                resolve_target = int(raw)
            except Exception:
                resolve_target = raw
        if resolve_target is not None:
            try:
                ent = await self.client.get_entity(resolve_target)
                try:
                    full = await self.client.get_entity(ent)
                    _push(getattr(full, "entity", full))
                except Exception:
                    _push(ent)
            except Exception:
                pass

        # ② 全局关键词搜索（链接输入时不再重复搜，避免噪音）
        if resolve_target is None or not out:
            try:
                from telethon.tl.functions.contacts import SearchRequest
                res = await self.client(SearchRequest(q=raw, limit=20))
                for chat in getattr(res, "chats", []) or []:
                    _push(chat)
            except Exception as e:
                if not out:
                    return {"list": out, "keyword": raw, "error": str(e)}
        return {"list": out, "keyword": raw}

    # ---------- 目标归一（窗口字段 -> 可被 telethon 解析的目标） ----------
    @staticmethod
    def norm_target(w):
        """从投注窗口/群字典里取真正的 TG 目标。

        取值优先级：username > target > link > name/title
        并做 URL/@ 归一（https://t.me/xxx -> @xxx）。
        注意：绝不回退到数字自增 id（会变成 user_id=1 这种非法实体）。
        """
        import re as _re
        if isinstance(w, str):
            cand = w
        elif isinstance(w, dict):
            cand = (w.get("username") or w.get("target") or w.get("link")
                    or w.get("name") or w.get("title") or "")
        else:
            cand = str(w or "")
        cand = str(cand).strip()
        if not cand:
            return ""
        # 已是纯数字 id（群/频道 id 可能带 -100 前缀）-> 当数字目标
        if _re.fullmatch(r"-?\d{5,}", cand):
            return cand
        # URL 归一：https://t.me/xxx  /  t.me/xxx  /  t.me/+hash
        m = _re.search(r"(?:t\.me|telegram\.me)/\+?([A-Za-z0-9_\-]+)", cand)
        if m:
            return "@" + m.group(1)
        # @username
        m = _re.search(r"@([A-Za-z0-9_]{3,})", cand)
        if m:
            return "@" + m.group(1)
        # 纯 username（无空格、非数字）
        if _re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{3,}", cand):
            return "@" + cand
        # 标题或无法识别 -> 交给 telethon 按标题解析
        return cand

    # ---------- 退出 ----------
    # ---------- 发注（引擎专用） ----------
    def send_message(self, target, text, timeout=25):
        """向群/频道/用户发送文本；target 可为 @username / 数字 id / 已解析实体。"""
        if not self.loop or not self.thread or not self.thread.is_alive():
            if not self.start():
                return {"ok": False, "msg": "TG 正在恢复连接，请稍后重试"}
        try:
            r = self.submit(self._send_async(target, text), timeout=timeout)
            return r
        except Exception as e:
            return {"ok": False, "msg": "发送异常: %s" % e}

    async def _send_async(self, target, text):
        if not self.client:
            return {"ok": False, "msg": "TG 未连接"}
        if not await self._is_authorized():
            return {"ok": False, "msg": "TG 未授权，请先登录"}
        try:
            ent = target
            if isinstance(target, str):
                # 【mk2·修复】统一走 _norm_target：
                # 支持 https://t.me/xxx 、t.me/xxx 、tg://resolve 、@user 、数字 id。
                # 实测 gansha91 窗口存的是完整链接，telethon 裸链接解析不稳定，
                # 导致第一个窗口必失败 → 后面群全不发。
                ent = _norm_target(target)
            msg = await self.client.send_message(ent, text)
            return {"ok": True, "msg_id": msg.id, "text": text,
                    "chat_id": getattr(msg, "chat_id", None),
                    "date": int(msg.date.timestamp()) if getattr(msg, "date", None) else 0}
        except Exception as e:
            return {"ok": False, "msg": "发送失败: %s" % e}

    # ---------- mk72: 消息自动删除（自毁） ----------
    def delete_message(self, target, msg_id, timeout=15):
        """删除 target 会话下 id=msg_id 的消息（仅限自己发的）。"""
        try:
            r = self.submit(self._delete_async(target, msg_id), timeout=timeout)
            return r
        except Exception as e:
            return {"ok": False, "msg": "删除异常: %s" % e}

    async def _delete_async(self, target, msg_id):
        if not self.client:
            return {"ok": False, "msg": "TG 未连接"}
        if not await self._is_authorized():
            return {"ok": False, "msg": "TG 未授权，请先登录"}
        try:
            ent = target
            if isinstance(target, str):
                # 【mk2】与发送路径统一走 _norm_target，避免链接写法删不掉消息
                ent = _norm_target(target)
            try:
                await self.client.delete_messages(ent, [int(msg_id)])
            except TypeError:
                # 少数版本签名差异：单条形式
                await self.client.delete_messages(ent, int(msg_id))
            return {"ok": True, "msg_id": int(msg_id), "target": target}
        except Exception as e:
            # 【mk86】FLOOD_WAIT 处理：重度使用后 Telegram 会对 delete_messages 限流
            #   （日志实测 "A wait of 69 seconds is required"），此前直接失败且无日志，
            #   表现就是「自毁刚开始有效，后面全部无效」。
            #   处理：解析出 Telegram 要求的等待秒数，照等后重试（最多 2 次）。
            _m = str(e)
            _up = _m.upper()
            if "FLOOD" in _up or "WAIT" in _up or "SLOWMODE" in _up:
                import re as _re
                _w = 5
                _mm = _re.search(r"(\d+)\s*(?:seconds|sec|s)\b", _up) or _re.search(r"FLOOD_WAIT[_ ]*(\d+)", _up)
                if _mm:
                    try:
                        _w = int(_mm.group(1))
                    except Exception:
                        pass
                _w = min(max(_w + 1, 2), 120)
                try:
                    await asyncio.sleep(_w)
                    ent2 = _norm_target(target) if isinstance(target, str) else target
                    try:
                        await self.client.delete_messages(ent2, [int(msg_id)])
                    except TypeError:
                        await self.client.delete_messages(ent2, int(msg_id))
                    return {"ok": True, "msg_id": int(msg_id), "target": target,
                            "retried_after": _w}
                except Exception as e2:
                    return {"ok": False, "msg": "删除失败(限流重试后): %s" % e2, "msg_id": msg_id,
                            "flood_wait": _w}
            return {"ok": False, "msg": "删除失败: %s" % e, "msg_id": msg_id}

    def schedule_self_destruct(self, target, msg_id, delay_sec, on_done=None):
        """mk266: delay_sec 秒后在后台删除该消息。

        【线程泄漏修复】原实现每条消息创建一个 threading.Thread 并 sleep(delay_sec)，
        自毁延迟 300 秒 + 高频发单时，线程数会线性膨胀到几千个，
        最终 `RuntimeError: can't start new thread` → 进程卡死 → 网站 502。
        现在改为「单调度线程 + 最小堆队列」：无论多少条待删消息，
        只占 1 个线程，按到期时间顺序处理。
        """
        try:
            delay_sec = float(delay_sec or 0)
        except Exception:
            delay_sec = 0
        if delay_sec <= 0 or not msg_id:
            return None
        _sd_enqueue(self, target, msg_id, delay_sec, on_done)
        return None

    def send_bet(self, text, targets=None, timeout=25, gap=0.0):
        """按窗口列表群发投注文案；返回每个目标的发送结果。"""
        if not targets:
            return {"ok": False, "msg": "没有可用投注窗口", "results": []}
        results = []
        for i, t in enumerate(targets):
            r = self.send_message(t, text, timeout=timeout)
            results.append({"target": t, "ok": r.get("ok"), "msg": r.get("msg"),
                            "msg_id": r.get("msg_id")})
            if gap > 0 and i < len(targets) - 1:
                time.sleep(gap)
        ok_n = sum(1 for r in results if r["ok"])
        return {"ok": ok_n > 0, "msg": "成功 %d/%d" % (ok_n, len(results)),
                "results": results}

    # ---------- 余额查询（发「余额」→ 抓机器人回复 → 解析金额） ----------
    def ask_balance(self, target, keyword="余额", wait=15, timeout=None, main_coin=None):
        """
        向 target 发送 keyword（默认「余额」），等待该会话下一条回复并解析金额。
        main_coin: 用户指定的主币种（USDT/CNY/KKCOIN/TRX），优先于默认优先级
        返回 dict：
          {ok, error, raw, nick, tg_id, balances, main, main_amount, found, wait}
        """
        # 串行锁：连点/并发时后一个请求排队，避免并发插 handler 抢回复、重复发「余额」
        if not getattr(self, "_bal_lock", None):
            self._bal_lock = threading.Lock()
        if not self._bal_lock.acquire(timeout=1):
            return {"ok": False, "error": "上一次余额查询还在进行，请稍候", "found": False}
        try:
            # 超时口径：轮询等 wait 秒，额外给网络/解析 4 秒余量，并限制硬上限
            # 前端 AbortController 为 20s，这里必须小于它，避免"后端还在跑前端已超时"
            to = timeout or min(max(wait, 3) + 4, 18)
            r = self.submit(self._ask_balance_async(target, keyword, wait, main_coin), timeout=to)
            return r
        except Exception as e:
            return {"ok": False, "error": "余额查询异常: %s" % e, "found": False}
        finally:
            try:
                self._bal_lock.release()
            except Exception:
                pass

    async def _get_me_identity(self):
        """获取当前登录 TG 账号的 (user_id_str, username_str)，带 300s 短缓存。"""
        now = time.time()
        cache = getattr(self, "_me_id_cache", None)
        if isinstance(cache, tuple) and len(cache) == 3 and (now - cache[2]) < 300 and cache[0]:
            return cache[0], cache[1]
        me_id, me_uname = "", ""
        try:
            if self.client is not None and hasattr(self.client, "get_me"):
                me = await self.client.get_me()
                if me is not None:
                    mid = getattr(me, "id", None)
                    if mid:
                        me_id = str(mid).strip()
                    me_uname = str(getattr(me, "username", "") or "").strip().lstrip("@")
        except Exception:
            pass
        if me_id:
            try:
                self._me_id_cache = (me_id, me_uname, now)
            except Exception:
                pass
        return me_id, me_uname

    async def _ask_balance_async(self, target, keyword, wait, main_coin=None):
        if not self.client:
            return {"ok": False, "error": "TG 未连接", "found": False}
        if not await self._is_authorized():
            return {"ok": False, "error": "TG 未授权，请先登录", "found": False}

        # ① 解析目标实体（带内存缓存，避免每次网络往返 get_entity）
        try:
            ent = target
            if isinstance(target, str):
                t = target.strip()
                if t.lstrip("-").isdigit():
                    ent = int(t)
            cache_key = str(target).strip()
            cached = getattr(self, "_ent_cache", None)
            if cached is None:
                cached = {}
                self._ent_cache = cached
            if cache_key in cached:
                ent = cached[cache_key]
            else:
                ent = await self.client.get_entity(ent)
                cached[cache_key] = ent
        except Exception as e:
            return {"ok": False, "error": "目标解析失败: %s" % e, "found": False}

        chat_id = getattr(ent, "id", None)
        chat_key = _norm_peer_id(chat_id)
        is_priv = _is_private_entity(ent)
        me_id, me_uname = await self._get_me_identity()
        my_ids = [me_id] if me_id else []

        sent_info = {"msg_id": None}
        buf = []
        got = {"text": None, "reason": "", "matched_id": ""}

        def _try_pick():
            if got["text"] is not None:
                return True
            smid = sent_info["msg_id"]
            if smid is None:
                return False
            for ev in buf:
                ok_own, rsn, mid_hit = _receipt_belongs_to_me(
                    ev["txt"], my_ids=my_ids, me_username=me_uname,
                    msg_id=ev["msg_id"], reply_to_msg_id=ev["reply_to"],
                    entity_user_ids=ev["ent_uids"], sent_msg_id=smid,
                    is_private=is_priv,
                )
                if ok_own:
                    got["text"] = ev["txt"]
                    got["reason"] = rsn
                    got["matched_id"] = mid_hit
                    return True
            return False

        # ② 注册临时 handler（仅缓存含余额的消息，严格校验归属本人，杜绝抢别人的余额回复）
        async def _on_reply(event):
            try:
                if got["text"] is not None:
                    return
                if event.out:
                    return
                cid = event.chat_id
                if cid is None:
                    return
                if _norm_peer_id(cid) != chat_key:
                    return
                txt = (event.raw_text or "").strip()
                if not txt:
                    return
                from balance_parse import parse_balance
                if not parse_balance(txt, main_coin=main_coin).get("ok"):
                    return
                buf.append({
                    "msg_id": getattr(event, "id", None),
                    "reply_to": _msg_reply_to_id(event),
                    "ent_uids": _msg_mention_user_ids(event),
                    "txt": txt,
                })
                if len(buf) > 40:
                    del buf[:-40]
                _try_pick()
            except Exception:
                pass

        handler = None
        if events is not None:
            handler = _on_reply
            self.client.add_event_handler(handler, events.NewMessage(incoming=True))

        try:
            # ③ 发查询指令并记录 sent_msg_id
            sent_msg = await self.client.send_message(ent, keyword)
            sent_info["msg_id"] = getattr(sent_msg, "id", None)
            _try_pick()
            # ④ 轮询等待本人回复（0.15s 粒度，收到本人余额即返回，跳过他人回复）
            deadline = time.time() + max(3, wait)
            while time.time() < deadline:
                if got["text"] is not None:
                    break
                _try_pick()
                if got["text"] is not None:
                    break
                await asyncio.sleep(0.15)
        finally:
            if handler is not None:
                try:
                    self.client.remove_event_handler(handler)
                except Exception:
                    pass

        raw = got["text"]
        if not raw:
            return {"ok": False, "error": "等待本人余额回复超时（%ss 内未收到属于本人账号的回复）" % wait,
                    "found": False, "wait": wait}

        # ⑤ 解析
        try:
            from balance_parse import parse_balance
            res = parse_balance(raw, main_coin=main_coin)
        except Exception as e:
            return {"ok": False, "error": "解析失败: %s" % e, "raw": raw, "found": False}
        res["wait"] = wait
        res["owner_match"] = got["reason"]
        return res

    # ---------- 【mk169】下注后「被动」监听余额回执（绝不发任何消息） ----------
    #   场景：注单发成功后，机器人会在同一会话自动回一条「💰余额：<金额> <币种>」。
    #   四点约束：
    #     ① 绝不能额外发消息（发「余额」关键词会刷屏，用户只看下注）；
    #     ② 必须在**发注单之前**就把 handler 挂上（回执可能比注册更快到达）；
    #     ③ 必须严格校验回执归属本人（me_id / reply_to_msg_id / @username / 私聊），
    #        且 msg_id > sent_msg_id，绝不把群里其他人的回执/余额当成自己的；
    #     ④ 多窗口统一注册、统一等待、统一注销，不拖长发注节奏。
    def balance_watch_open(self, target, wait=10, main_coin=None):
        """注册一个被动余额回执监听（不发消息）。返回 {"ok":True,"token":{...}}。"""
        if not self.start():
            return {"ok": False, "error": "TG 引擎未就绪"}
        try:
            return self.submit(self._balance_watch_open_async(target, wait, main_coin),
                               timeout=15)
        except Exception as e:
            return {"ok": False, "error": "余额监听注册异常: %s" % e}

    async def _balance_watch_open_async(self, target, wait, main_coin=None):
        if not self.client:
            return {"ok": False, "error": "TG 未连接"}
        if not await self._is_authorized():
            return {"ok": False, "error": "TG 未授权，请先登录"}
        try:
            ent = target
            if isinstance(target, str):
                t = target.strip()
                if t.lstrip("-").isdigit():
                    ent = int(t)
            cache_key = str(target).strip()
            cached = getattr(self, "_ent_cache", None)
            if cached is None:
                cached = {}
                self._ent_cache = cached
            if cache_key in cached:
                ent = cached[cache_key]
            else:
                ent = await self.client.get_entity(ent)
                cached[cache_key] = ent
        except Exception as e:
            return {"ok": False, "error": "目标解析失败: %s" % e}

        me_id, me_uname = await self._get_me_identity()
        tok = {"target": str(target),
               "chat_key": _norm_peer_id(getattr(ent, "id", None)),
               "is_private": _is_private_entity(ent),
               "me_id": me_id,
               "me_username": me_uname,
               "sent_msg_id": None,
               "events": [],
               "raw": None,
               "owner_match": "",
               "account_id": "",
               "main_coin": (main_coin or None),
               "opened": time.time(),
               "handler": None}

        async def _on_reply(event):
            try:
                if event.out:                       # 自己发的消息不算
                    return
                cid = event.chat_id
                if cid is None:
                    return
                if _norm_peer_id(cid) != tok["chat_key"]:   # 只收同一会话
                    return
                txt = (event.raw_text or "").strip()
                if not txt:
                    return
                from balance_parse import parse_balance, extract_owner_ids
                if not parse_balance(txt, main_coin=tok["main_coin"]).get("ok"):
                    return
                ent_uids = _msg_mention_user_ids(event)
                # 预过滤：若消息显式带有他人数字 ID，立即丢弃，绝不入队
                if tok["me_id"]:
                    exp_ids = set(extract_owner_ids(txt)) | set(ent_uids)
                    if exp_ids and tok["me_id"] not in exp_ids:
                        return
                tok["events"].append({
                    "msg_id": getattr(event, "id", None),
                    "reply_to": _msg_reply_to_id(event),
                    "ent_uids": ent_uids,
                    "txt": txt,
                    "ts": time.time(),
                })
                if len(tok["events"]) > 60:
                    del tok["events"][:-60]
            except Exception:
                pass

        if events is not None:
            try:
                self.client.add_event_handler(_on_reply,
                                              events.NewMessage(incoming=True))
                tok["handler"] = _on_reply
            except Exception as e:
                return {"ok": False, "error": "监听注册失败: %s" % e}
        return {"ok": True, "token": tok}

    def balance_watch_wait_all(self, tokens, wait=None, sent_msg_ids=None):
        """统一等待所有监听并严格按归属过滤回执。返回 {"ok":True,"items":{chat_key:解析}}。"""
        _toks = [t["token"] for t in (tokens or [])
                 if isinstance(t, dict) and isinstance(t.get("token"), dict)]
        if not _toks:
            return {"ok": False, "error": "无有效监听", "found": False}
        try:
            _w = max(2, int(wait or 10))
            return self.submit(
                self._balance_watch_wait_all_async(_toks, _w, sent_msg_ids=sent_msg_ids),
                timeout=_w + 6)
        except Exception as e:
            return {"ok": False, "error": "余额监听等待异常: %s" % e, "found": False}

    def _pick_watch_event(self, tok):
        """从 tok["events"] 中选出严格属于本人的回执（优先直接回复 sent_msg_id 的消息）。"""
        my_ids = [tok["me_id"]] if tok.get("me_id") else []
        smid = tok.get("sent_msg_id")
        is_priv = bool(tok.get("is_private"))
        me_uname = tok.get("me_username") or ""
        best = None
        best_rank = -1
        for ev in list(tok.get("events") or []):
            ok_own, rsn, mid_hit = _receipt_belongs_to_me(
                ev.get("txt") or "",
                my_ids=my_ids, me_username=me_uname,
                msg_id=ev.get("msg_id"),
                reply_to_msg_id=ev.get("reply_to"),
                entity_user_ids=ev.get("ent_uids"),
                sent_msg_id=smid,
                is_private=is_priv,
            )
            if not ok_own:
                continue
            # 优先级：reply_to_sent_msg / explicit_id_match(且回复了sent_msg) > explicit_id_match > mention > private
            rank = 1
            if smid is not None and ev.get("reply_to") == smid:
                rank = 4
            elif rsn == "explicit_id_match":
                rank = 3
            elif rsn == "mention_username":
                rank = 2
            # 同优先级取最新一条
            if rank >= best_rank:
                best_rank = rank
                best = (ev.get("txt"), rsn, mid_hit)
        return best

    async def _balance_watch_wait_all_async(self, toks, wait, sent_msg_ids=None):
        # 把本轮各窗口实际发出的 sent_msg_id 绑定到对应 token
        if isinstance(sent_msg_ids, dict):
            for t in toks:
                tk_target = str(t.get("target") or "").strip()
                tk_ck = str(t.get("chat_key") or "")
                if tk_target in sent_msg_ids:
                    v = sent_msg_ids[tk_target]
                    if v is None:
                        t["_skip"] = True
                    else:
                        t["sent_msg_id"] = int(v)
                elif tk_ck in sent_msg_ids:
                    v = sent_msg_ids[tk_ck]
                    if v is None:
                        t["_skip"] = True
                    else:
                        t["sent_msg_id"] = int(v)

        active_toks = [t for t in toks if not t.get("_skip")]
        if not active_toks:
            return {"ok": False, "error": "本轮无成功发注窗口", "found": False}

        _lim = time.time() + max(2, int(wait or 10))
        while time.time() < _lim:
            all_done = True
            for t in active_toks:
                if t.get("raw") is None:
                    picked = self._pick_watch_event(t)
                    if picked is not None:
                        t["raw"], t["owner_match"], t["account_id"] = picked
                    else:
                        all_done = False
            if all_done:
                break
            await asyncio.sleep(0.15)
        # 超时前再扫一遍，防止最后一刻入队
        for t in active_toks:
            if t.get("raw") is None:
                picked = self._pick_watch_event(t)
                if picked is not None:
                    t["raw"], t["owner_match"], t["account_id"] = picked

        items = {}
        for t in active_toks:
            raw = t.get("raw")
            if not raw:
                continue
            try:
                from balance_parse import parse_balance
                r = parse_balance(raw, main_coin=t.get("main_coin"))
            except Exception:
                continue
            if r.get("ok"):
                r["raw"] = raw
                r["target"] = t.get("target") or str(t.get("chat_key"))
                r["owner_match"] = t.get("owner_match") or ""
                if t.get("account_id"):
                    r["account_id"] = t.get("account_id")
                items[str(t.get("chat_key"))] = r
        if not items:
            return {"ok": False, "error": "未收到属于本人的余额回执", "found": False}
        return {"ok": True, "items": items, "n": len(items)}

    def balance_watch_close_all(self, tokens):
        """注销全部监听（幂等，必须在 finally 里调用，防止 handler 泄漏）。"""
        _toks = [t["token"] for t in (tokens or [])
                 if isinstance(t, dict) and isinstance(t.get("token"), dict)]
        if not _toks:
            return {"ok": True, "n": 0}
        try:
            return self.submit(self._balance_watch_close_all_async(_toks), timeout=10)
        except Exception as e:
            return {"ok": False, "error": "余额监听注销异常: %s" % e}

    async def _balance_watch_close_all_async(self, toks):
        n = 0
        for t in toks:
            h = t.get("handler")
            t["handler"] = None
            if h is None:
                continue
            try:
                self.client.remove_event_handler(h)
                n += 1
            except Exception:
                pass
        return {"ok": True, "n": n}

    async def _probe_user_async(self, u):
        """临时探针：把 username/URL/id 解析成 entity（跑完即删）"""
        if not self.client:
            return {"ok": False, "error": "TG 未连接"}
        cands = [u]
        if u.lower().startswith("https://t.me/"):
            cands = [u, u.split("/")[-1].split("?")[0]]
        last = ""
        for c in cands:
            try:
                e = await self.client.get_entity(c)
                return {"ok": True, "input": u, "id": getattr(e,"id",None),
                        "username": getattr(e,"username",None),
                        "first_name": getattr(e,"first_name",None),
                        "last_name": getattr(e,"last_name",None),
                        "title": getattr(e,"title",None)}
            except Exception as ex:
                last = repr(ex)
        return {"ok": False, "input": u, "error": last}

    # ==========================================================================
    # 【mk463】下注回执余额嗅探：主动拉取最近消息，找出「投注成功 + 余额」回执
    #
    # 为什么要这个（解决用户「余额算不准」的根本原因）：
    #   原来只靠 balance_watch_open 挂实时监听，一旦注册失败
    #   （TG 未授权 / worker 刚启动还没连上 / 机器人回复比注册更快），
    #   就完全拿不到回执 → 余额只能靠「本地加减法」推算 → 越算越偏。
    #   这里补一条**主动拉取**路径：发注后直接读群里最近 N 条消息，
    #   找到带「余额」的下注回执并解析，天然可以每期校准。
    # ==========================================================================
    def fetch_bet_receipt_balance(self, target, limit=12, main_coin=None,
                                  issue=None, account_ids=None, sent_msg_id=None):
        """拉取 target 最近消息，找**属于本人**的下注回执余额（通用版）。

        【mk464 通用化】怎么让「每个用户」都能正确认出自己的消息？
        ------------------------------------------------------------------
        实测 SGgame217 群的真实消息序列（间隔 1 秒）：
            15:37:25  sender=8810041254  "大50000"            ← 下注消息
            15:37:26  sender=7851449894  "👤顺风【8810041254】…💰余额：9500000.25"
        规律：**下注消息的 sender_id == 紧随其后回执里的【账号ID】**。

        而「哪条下注是我发的」有三种可靠来源（按优先级）：
          ① sent_msg_id：本轮我们自己发出去的那条消息的 msg_id
             （send_message 返回 msg_id，最精确，零误判）
          ② account_ids：调用方已知的本人投注账号ID
          ③ 兜底：拿「本会话账号(tg_id/username)」在下注消息里出现的位置配对

        三者取到任一即可锁定本人回执，因此每个用户都能自动认自己那条，
        不会用到别人的余额。
        """
        try:
            return self.submit(
                self._fetch_bet_receipt_async(
                    target, int(limit), main_coin, issue,
                    account_ids, sent_msg_id),
                timeout=30)
        except Exception as e:
            return {"ok": False, "error": "拉取回执异常: %s" % e}

    async def _fetch_bet_receipt_async(self, target, limit, main_coin, issue,
                                       account_ids=None, sent_msg_id=None):
        if not self.client:
            return {"ok": False, "error": "TG 未连接"}
        if not await self._is_authorized():
            return {"ok": False, "error": "TG 未授权，请先登录"}
        try:
            ent = target
            if isinstance(target, str):
                t = target.strip()
                if t.lstrip("-").isdigit():
                    ent = int(t)
            cached = getattr(self, "_ent_cache", None)
            _ck = str(target).strip()
            if isinstance(cached, dict) and _ck in cached:
                ent = cached[_ck]
            else:
                ent = await self.client.get_entity(ent)
                if isinstance(cached, dict):
                    cached[_ck] = ent
        except Exception as e:
            return {"ok": False, "error": "解析目标失败: %s" % e}

        try:
            from balance_parse import parse_balance
        except Exception as e:
            return {"ok": False, "error": "解析器不可用: %s" % e}

        try:
            hist = []
            async for m in self.client.iter_messages(ent, limit=max(25, limit * 3)):
                hist.append(m)
        except Exception as e:
            return {"ok": False, "error": "读取消息失败: %s" % e}

        import re as _re

        # ---------- 严格锁定「本人投注账号ID」（绝不混入群内其他成员 ID）----------
        is_priv = _is_private_entity(ent)
        me_id, me_uname = await self._get_me_identity()
        mine = set(str(x).strip() for x in (account_ids or []) if str(x).strip())
        if me_id:
            mine.add(me_id)

        # ① 本轮我发出的那条消息的 sender_id（仅当确实是我发的消息）
        if sent_msg_id:
            for m in hist:
                if getattr(m, "id", None) == int(sent_msg_id):
                    sid = str(getattr(m, "sender_id", "") or "")
                    if sid and sid != "None" and (getattr(m, "out", False) or not mine or sid in mine):
                        mine.add(sid)
                    break

        # ② 本会话账号自己发出的消息（out=True 或 sender==me_id）
        for m in hist:
            sid = str(getattr(m, "sender_id", "") or "")
            if not sid or sid == "None":
                continue
            if getattr(m, "out", False) or (me_id and sid == me_id):
                mine.add(sid)

        # 绝不使用「陌生人下注→回执」配对来猜 ID，宁可未命中也不抢别人的回执！
        if not mine and not sent_msg_id and not is_priv:
            return {"ok": False,
                    "error": "无法确定本人 TG 账号 ID（为防误读他人余额已跳过）"}

        _want = str(issue or "").strip()
        for m in hist[:max(1, limit)]:
            if getattr(m, "out", False):
                continue
            mid = getattr(m, "id", None)
            if sent_msg_id and mid is not None and int(mid) <= int(sent_msg_id):
                continue
            txt = (m.raw_text or "").strip()
            if not txt or "余额" not in txt:
                continue
            rto_id = _msg_reply_to_id(m)
            is_bet_reply = (
                ("投注成功" in txt) or ("下注成功" in txt) or ("投注" in txt)
                or ("期号" in txt) or ("已下注" in txt) or ("限额" in txt)
                or ("余额不足" in txt) or (sent_msg_id is not None and rto_id == int(sent_msg_id))
            )
            if not is_bet_reply:
                continue
            ok_own, own_reason, matched_id = _receipt_belongs_to_me(
                txt, my_ids=mine, me_username=me_uname,
                msg_id=mid, reply_to_msg_id=rto_id,
                entity_user_ids=_msg_mention_user_ids(m),
                sent_msg_id=int(sent_msg_id) if sent_msg_id else None,
                is_private=is_priv,
            )
            if not ok_own:      # ★ 别人的回执或无法核验归属，坚决跳过
                continue
            # 仅在没有 sent_msg_id 且回执期号不是哈希串时，才做期号精确匹配
            if (not sent_msg_id) and _want and (_want not in txt) and ("期号" in txt) and not _re.search(r"期号[:：\s]*[0-9a-fA-F]{16,}", txt):
                continue
            r = parse_balance(txt, main_coin=main_coin)
            if not r.get("ok") or not r.get("found"):
                continue
            amt = r.get("main_amount")
            if amt is None:
                amt = (r.get("balances") or {}).get("KKCOIN")
            if amt is None:
                continue
            return {"ok": True, "amount": float(amt), "raw": txt,
                    "balances": r.get("balances") or {},
                    "main": r.get("main") or main_coin,
                    "issue": _want, "target": str(target),
                    "account_id": matched_id or (r.get("tg_id") or ""),
                    "owner_match": own_reason,
                    "my_ids": sorted(mine)}
        return {"ok": False,
                "error": "最近消息里没有找到属于您（%s）的余额回执"
                         % ",".join(sorted(mine))}

    def diag_messages(self, target, limit=10):
        """诊断：读目标群最近 limit 条消息（在原进程 client 上执行）。"""
        try:
            return self.submit(self._diag_messages_async(target, int(limit)), timeout=40)
        except Exception as e:
            return {"ok": False, "error": "诊断异常: %s" % e}

    async def _diag_messages_async(self, target, limit):
        if not self.client:
            return {"ok": False, "error": "TG 未连接"}
        if not await self._is_authorized():
            return {"ok": False, "error": "TG 未授权，请先登录"}
        try:
            ent = target
            if isinstance(target, str):
                t = target.strip()
                if t.lstrip("-").isdigit():
                    ent = int(t)
            ent = await self.client.get_entity(ent)
        except Exception as e:
            return {"ok": False, "error": "解析目标失败: %s" % e}
        msgs = []
        try:
            async for m in self.client.iter_messages(ent, limit=limit):
                msgs.append({
                    "out": bool(m.out),
                    "sender_id": str(getattr(m, "sender_id", "") or ""),
                    "date": m.date.strftime("%H:%M:%S") if getattr(m, "date", None) else "",
                    "text": (m.raw_text or "")[:400],
                })
        except Exception as e:
            return {"ok": False, "error": "读取消息失败: %s" % e,
                    "id": getattr(ent, "id", None), "title": getattr(ent, "title", None)}
        return {"ok": True, "id": getattr(ent, "id", None),
                "title": getattr(ent, "title", None), "count": len(msgs), "messages": msgs}

    def touch(self):
        """mk265: 记录最近使用时间，供空闲回收判断。"""
        self._last_used = time.time()

    def idle_sec(self):
        """mk265: 距上次使用的秒数。"""
        try:
            return time.time() - float(getattr(self, "_last_used", 0) or 0)
        except Exception:
            return 0.0

    def hard_close(self):
        """mk265: 强制关闭 client 并释放 socket / eventloop 资源。

        为什么需要：_WORKERS 只增不减，每个残留 worker 都持有
          - Telethon client 的 socket 连接（每个 1~3 个 fd）
          - 独立 event loop 的 eventpoll（1 个 fd）
        进程 fd 上限 1024 时，几百个残留 worker 就能把 fd 顶满，
        表现为「网站 500 Too many open files」+「引擎莫名自动停止」。

        【mk460 关键修复】这是 `database is locked` 的真正病根。
          原实现：
              self.submit(self._hard_close_async(), timeout=10)
              # ↑ 不管成功失败，紧接着就 self.client = None
          如果那 10 秒没等到断开（网络卡/TG 慢/loop 忙），
          Telethon 的 SQLite session 还握着**未提交事务**，
          于是留下 `xxx.session-journal`；下次该用户重建 worker 时
          SQLite 判定被锁 → `boot failed: database is locked` →
          前端永远显示「连接已断开」。
          现在：
            1) 断开后**确认** client 真的没了再清引用；
            2) 如果超时未断开，主动回收该 session 的 journal；
            3) 最后才丢弃引用。
        """
        _disconnected = False
        try:
            if self.loop and (self.client is not None or self.qr_client is not None):
                _r = self.submit(self._hard_close_async(), timeout=10)
                # submit 在超时/异常时返回 {"ok": False, ...}
                _disconnected = not (isinstance(_r, dict) and _r.get("ok") is False)
        except Exception:
            _disconnected = False

        if not _disconnected:
            # 没能干净断开 → 清理可能残留的 journal，避免下次启动被锁
            try:
                self._purge_stale_journal()
            except Exception:
                pass
            _dbg("hard_close 未能确认断开，已尝试清理 journal（owner=%s slot=%s）"
                 % (self.owner, self.slot), "warn")

        try:
            self.client = None
            self.ready = False
            self.qr_client = None
            self.qr = None
        except Exception:
            pass

    async def _hard_close_async(self):
        await self._cancel_qr_login()
        # 【mk477】改走统一释放：disconnect + 关 SQLite 连接 + 清 journal。
        #   原来只 disconnect()，SQLite 连接仍开着，
        #   所以回收空闲 worker 后该用户 session 依然锁着，
        #   下次登录直接 database is locked。
        try:
            if self.client is not None:
                await self._release_client(self.client)
        except Exception:
            pass
        return True
    def disconnect(self):
        """退出 TG 账号：服务器注销 + **删除本地 session 文件**。

        需求：用户退出登录后本地不得残留凭证文件。
        telethon 的 log_out() 会删 .session，但不删 -journal，且失败时会
        静默留下文件，所以这里显式删除并回报清单。
        """
        from tg_page_status import invalidate
        invalidate(self)
        removed = []
        try:
            if self.loop:
                self.submit(self._logout_async(), timeout=30)
            self.phone_code_hash = ""
            self.phone = ""
            # 【修复】登出时清掉持久化的验证码 hash
            try:
                self._drop_code_hash(None)
            except Exception:
                pass
            self.qr_status = "idle"
            # 显式清理（含 -journal），确保本地无残留凭证
            try:
                removed = self._purge_session_files()
            except Exception:
                removed = []
            # 清掉扫码专用 client 引用，避免它继续持有旧会话
            try:
                self.qr_client = None
                self.qr = None
            except Exception:
                pass
            return {"ok": True, "removed": removed}
        except Exception as e:
            try:
                removed = self._purge_session_files()
            except Exception:
                pass
            return {"ok": False, "msg": str(e), "removed": removed}

    async def _logout_async(self):
        """退出登录：服务器注销 -> 断开 -> 清空 client 引用。

        【修复】原实现最后多调了一次 `await self.client.connect()`。
        log_out() 已经把本地 session 文件删掉了，此时再 connect() 会造出
        「client 不为 None、但底层未连接」的僵尸对象，导致：
          - status() 的 `if not self.client` 失效 -> 自动重连永远不触发
          - _send_code_async() 同一判定失效 -> 直接发请求 ->
            ConnectionError('Cannot send requests while disconnected')
        这正是用户遇到「退出登录后再发验证码必失败、必须重启进程」的原因。
        现在改为置空 client / ready，让守卫恢复正常，重连逻辑自然接管。
        """
        await self._cancel_qr_login()
        try:
            await self.client.log_out()
        except Exception:
            pass
        try:
            await self.client.disconnect()
        except Exception:
            pass
        # 关键：置空，不能留僵尸，同时清空账号/实体缓存防换号串 ID
        self.client = None
        self.ready = False
        self._me_id_cache = None
        self._ent_cache = {}
        # 清掉可能残留的本地会话文件（log_out 通常已删，这里兜底）
        try:
            self._purge_session_files()
        except Exception:
            pass


# ===========================================================================
# 【多用户】每用户一个独立 TGWorker（各自的 session / 验证码 hash / client）
#   WORKER 是代理对象：tg.WORKER.xxx 自动路由到「当前用户」的 worker。
#   实例按需创建（首次访问才建），未用 TG 的用户不占资源。
# ===========================================================================
# 【mk266】自毁删除调度器：单线程 + 最小堆，替代「每条消息一个线程」
#   背景：schedule_self_destruct 原实现每条消息起一个 Thread 并 sleep，
#   自毁延迟 300s + 高频发单 → 线程数爆炸（实测 8195 线程 / 24592 fd）
#   → can't start new thread → 进程卡死 → 网站 502。
# ===========================================================================
import heapq as _heapq

_SD_HEAP = []              # [(due_ts, seq, worker, target, msg_id, on_done)]
_SD_SEQ = [0]
_SD_LK = threading.Lock()
_SD_CV = threading.Condition(_SD_LK)
_SD_THREAD = [None]


def _sd_loop():
    """单调度线程：睡到最早到期时间，醒来批量处理。"""
    while True:
        item = None
        try:
            with _SD_CV:
                while not _SD_HEAP:
                    _SD_CV.wait(timeout=30)
                now = time.time()
                due = _SD_HEAP[0][0]
                if due > now:
                    _SD_CV.wait(timeout=min(30.0, due - now))
                    continue
                item = _heapq.heappop(_SD_HEAP)
        except Exception:
            time.sleep(1)
            continue
        if not item:
            continue
        try:
            _due, _seq, _w, _tgt, _mid, _cb = item
            _sd_do_delete(_w, _tgt, _mid, _cb)
        except Exception:
            pass


def _sd_do_delete(worker, target, msg_id, on_done):
    """执行单条删除。"""
    try:
        r = worker.delete_message(target, msg_id, timeout=20)
        ok = bool(r.get("ok")) if isinstance(r, dict) else bool(r)
        if callable(on_done):
            try:
                on_done(ok, r)
            except Exception:
                pass
        if not ok:
            try:
                _pending_deletes_enqueue(getattr(worker, "username", None) or "",
                                         target, msg_id,
                                         (r or {}).get("msg") if isinstance(r, dict) else "")
            except Exception:
                pass
    except Exception:
        pass


def _sd_enqueue(worker, target, msg_id, delay_sec, on_done=None):
    """把待删消息塞进队列（不创建线程）。"""
    try:
        with _SD_CV:
            _SD_SEQ[0] += 1
            due = time.time() + max(0.0, float(delay_sec))
            _heapq.heappush(_SD_HEAP, (due, _SD_SEQ[0], worker, target, msg_id, on_done))
            _SD_CV.notify()
        if _SD_THREAD[0] is None or not _SD_THREAD[0].is_alive():
            _SD_THREAD[0] = threading.Thread(target=_sd_loop, name="self-destruct",
                                             daemon=True)
            _SD_THREAD[0].start()
        return True
    except Exception:
        return False


def sd_pending_count():
    """待删队列长度（监控用）。"""
    try:
        with _SD_LK:
            return len(_SD_HEAP)
    except Exception:
        return -1


# ===========================================================================
# 【mk131】worker key = (用户, 槽位)；每个 TG 账号一个独立 worker。
_WORKERS = {}
_WORKERS_LK = threading.Lock()


def get_worker(username=None, slot=None):
    """取（或创建）该用户该槽位的 TGWorker 实例。"""
    u = _own(username)
    s = get_slot() if slot is None else slot
    try:
        s = max(0, min(TG_SLOT_MAX - 1, int(s or 0)))
    except Exception:
        s = 0
    key = (u, s)
    with _WORKERS_LK:
        w = _WORKERS.get(key)
        if w is None:
            w = TGWorker(u, s)
            _WORKERS[key] = w
        try:
            w.touch()
        except Exception:
            pass
        return w


def drop_worker(username=None, slot=None):
    """从池里移除某个账号的 worker（退出账号时调用，释放资源）。"""
    u = _own(username)
    s = get_slot() if slot is None else slot
    try:
        s = max(0, min(TG_SLOT_MAX - 1, int(s or 0)))
    except Exception:
        s = 0
    with _WORKERS_LK:
        return _WORKERS.pop((u, s), None)


def worker_users():
    """当前已创建 worker 的 (用户, 槽位) 列表。"""
    with _WORKERS_LK:
        return list(_WORKERS.keys())


# 【mk265】空闲 worker 回收：根治 fd 泄漏
# 【mk460】参数调整说明：
#   站点有 185 个用户的 session，而原 WORKER_MAX_COUNT=40 太小 ——
#   活跃用户稍多就会频繁触发「强制回收最旧 worker」，
#   而强制回收正是 database is locked 的诱因（见 hard_close 注释）。
#   折中：上限提到 80（每个 worker 约 3~5 个 fd，80 个 ≈ 400 fd，
#   进程软上限 1024，留足余量），并把空闲回收时间放宽到 30 分钟，
#   避免用户「刚用过一会儿再来」就被回收重建、反复经历 boot 风险。
WORKER_IDLE_SEC = 10 ** 9   # 【tgfix】空闲不回收：常驻连接=秒开、零握手、零 wrong session ID
                             #   （反复 hard_close + 重建 session 正是 session 失步的根源）
WORKER_MAX_COUNT = 80        # worker 总数上限（原 40）


def reap_idle_workers(force=False):
    """回收空闲 / 超量的 worker，释放 socket 与 eventpoll。

    返回 {"closed": [...], "kept": n}
    """
    closed = []
    now = time.time()
    with _WORKERS_LK:
        items = list(_WORKERS.items())

    # 1) 空闲超时回收
    for key, w in items:
        try:
            idle = now - float(getattr(w, "_last_used", 0) or 0)
        except Exception:
            idle = 0
        if force or idle >= WORKER_IDLE_SEC:
            try:
                w.hard_close()
            except Exception:
                pass
            with _WORKERS_LK:
                _WORKERS.pop(key, None)
            closed.append({"key": list(key), "idle": int(idle)})

    # 2) 数量超限：按最近使用时间排序，回收最旧的
    with _WORKERS_LK:
        rest = list(_WORKERS.items())
    if len(rest) > WORKER_MAX_COUNT:
        rest.sort(key=lambda kv: float(getattr(kv[1], "_last_used", 0) or 0))
        for key, w in rest[:len(rest) - WORKER_MAX_COUNT]:
            try:
                w.hard_close()
            except Exception:
                pass
            with _WORKERS_LK:
                _WORKERS.pop(key, None)
            closed.append({"key": list(key), "reason": "over_limit"})

    with _WORKERS_LK:
        kept = len(_WORKERS)
    return {"closed": closed, "kept": kept}


def fd_count():
    """当前进程打开的 fd 数量（用于监控）。"""
    try:
        import os
        return len(os.listdir("/proc/self/fd"))
    except Exception:
        return -1


class _WorkerProxy(object):
    """把 WORKER 的调用转发到「当前用户 + 当前槽位」的 TGWorker。"""
    def _w(self):
        return get_worker()
    def __getattr__(self, name):
        return getattr(self._w(), name)
    def __setattr__(self, name, value):
        # 所有属性赋值都转发到目标 worker（否则会写到代理自身上）
        setattr(self._w(), name, value)
    def __repr__(self):
        try:
            w = self._w()
            return "<TGWorkerProxy owner=%s slot=%s>" % (w.owner, w.slot)
        except Exception:
            return "<TGWorkerProxy>"


WORKER = _WorkerProxy()