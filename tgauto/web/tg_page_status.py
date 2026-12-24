"""Nonblocking TG status snapshots, isolated on each user/slot worker.

Optimizations:
- Stale-while-revalidate for confirmed authorized snapshots (60s TTL; never flickers
  back to "checking" on tab switches).
- Short inline wait (up to 1.5s) on cold start so the very first /api/tg/account
  request usually resolves immediately without waiting for a client retry loop.
- Never cache transient `checking=True` for 10s; retry interval is 1.5s.
- Detect revoked/unregistered Telethon auth errors immediately as `authorized=False`
  and cap consecutive probe failures so users are never stuck on "正在检查…" forever.
"""
import os
import sqlite3
import threading
import time

_init_lock = threading.Lock()

_VALID_TTL = 60.0       # 已登录快照的后台刷新间隔（期间直接秒返）
_CHECKING_TTL = 1.5     # 检查中/失败快照的重试冷却（原 10s 导致白等）
_INLINE_WAIT = 1.5      # 首次冷启动时最多同步等 1.5s，通常 200-500ms 就出结果
_MAX_FAILS = 3          # 连续 3 次探测失败后退出 checking，交还前端重试/登录入口

_AUTH_DEAD_NAMES = {
    'AuthKeyUnregisteredError',
    'AuthKeyInvalidError',
    'AuthKeyDuplicatedError',
    'SessionRevokedError',
    'SessionExpiredError',
    'UserDeactivatedError',
    'UserDeactivatedBanError',
    'UnauthorizedError',
}


def _has_saved_session(worker):
    """快速检查该槽位是否真的存在已登录的 Telegram session（有非空 auth_key）。
    未登录过账号时无需空转重连，直接判定为未绑定账号，避免一直提示「正在恢复 Telegram 连接」。
    """
    try:
        if getattr(worker, 'qr_status', None) == 'saving':
            return True
        if not hasattr(worker, 'session_path'):
            return True
        sf = worker.session_path() + '.session'
        if not os.path.isfile(sf) or os.path.getsize(sf) == 0:
            return False
        con = sqlite3.connect('file:%s?mode=ro' % sf.replace('\\', '/'), uri=True, timeout=0.3)
        try:
            row = con.execute('SELECT auth_key FROM sessions LIMIT 1').fetchone()
            return bool(row and row[0])
        finally:
            con.close()
    except Exception:
        return True


def _ensure_state(worker):
    with _init_lock:
        if not hasattr(worker, '_page_status_lock'):
            worker._page_status_lock = threading.Lock()
            worker._page_status_value = None
            worker._page_status_at = 0.0
            worker._page_status_running = False
            worker._page_status_epoch = 0
            worker._page_status_fails = 0
            worker._page_status_ev = threading.Event()


def snapshot(worker):
    if not _has_saved_session(worker):
        return {'connected': False, 'authorized': False, 'checking': False,
                'reconnecting': False, 'account': None}
    _ensure_state(worker)
    need_wait = False
    ev = None
    with worker._page_status_lock:
        value = worker._page_status_value
        age = time.monotonic() - worker._page_status_at
        is_valid = isinstance(value, dict) and value.get('authorized') is True and bool(value.get('account'))
        is_confirmed_out = isinstance(value, dict) and value.get('authorized') is False and not value.get('checking')
        ttl = _VALID_TTL if (is_valid or is_confirmed_out) else _CHECKING_TTL

        if not worker._page_status_running and (value is None or age >= ttl):
            worker._page_status_running = True
            worker._page_status_ev = threading.Event()
            ev = worker._page_status_ev
            threading.Thread(target=_refresh, args=(worker, worker._page_status_epoch), daemon=True,
                             name='tg-page-status').start()
        else:
            ev = worker._page_status_ev

        # ① 已有确认的「已登录」快照：直接秒返（即使过期也在后台静默刷新，绝不闪回“正在检查”）
        if is_valid:
            return dict(value)
        # ② 已有确认的「未登录」快照且在 TTL 内：直接秒返
        if is_confirmed_out and age < _VALID_TTL:
            return dict(value)
        # ③ 连续多次探测仍失败：不要永远返回 checking=True 卡死前端
        if isinstance(value, dict) and value.get('checking') is False and age < _CHECKING_TTL:
            return dict(value)
        need_wait = True

    # ④ 首次冷启动/尚未出结果：同步最多等 1.5s，若 worker 已连上通常 0.2s 内直接拿到结果
    if need_wait and ev is not None:
        ev.wait(timeout=_INLINE_WAIT)
        with worker._page_status_lock:
            val2 = worker._page_status_value
            if isinstance(val2, dict) and (val2.get('authorized') in (True, False) or val2.get('checking') is False):
                return dict(val2)

    return {'connected': False, 'authorized': None, 'checking': True,
            'reconnecting': True, 'account': None}


def _refresh(worker, epoch):
    value = None
    is_transient = False
    try:
        raw = worker.page_status_probe()
        if not isinstance(raw, dict):
            raw = {'connected': False, 'authorized': None, 'error': 'probe_invalid'}
        account = raw.get('account')
        valid_account = isinstance(account, dict) and bool(account.get('tg_id') or account.get('id'))
        confirmed_out = (raw.get('connected') is True and raw.get('authorized') is False
                         and not raw.get('error') and not raw.get('reconnecting'))
        if raw.get('authorized') is True and valid_account:
            value = dict(raw, checking=False)
        elif confirmed_out:
            value = dict(raw, authorized=False, account=None, checking=False)
        else:
            is_transient = True
            value = dict(raw, authorized=None, account=None, checking=True)
    except Exception as exc:
        if type(exc).__name__ in _AUTH_DEAD_NAMES:
            value = {'connected': True, 'authorized': False, 'account': None, 'checking': False}
        else:
            is_transient = True
            value = {'connected': False, 'authorized': None, 'checking': True,
                     'account': None, 'error': str(exc)[:120]}
    with worker._page_status_lock:
        if epoch != worker._page_status_epoch:
            worker._page_status_running = False
            try:
                worker._page_status_ev.set()
            except Exception:
                pass
            return
        if is_transient:
            worker._page_status_fails += 1
            if worker._page_status_fails >= _MAX_FAILS:
                value = dict(value, checking=False, reconnecting=False)
        else:
            worker._page_status_fails = 0
        worker._page_status_value = value
        worker._page_status_at = time.monotonic()
        worker._page_status_running = False
        try:
            worker._page_status_ev.set()
        except Exception:
            pass


def invalidate(worker):
    if hasattr(worker, '_page_status_lock'):
        with worker._page_status_lock:
            worker._page_status_epoch += 1
            worker._page_status_value = None
            worker._page_status_at = 0.0
            worker._page_status_fails = 0
