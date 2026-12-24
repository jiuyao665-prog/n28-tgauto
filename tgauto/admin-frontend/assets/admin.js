(function () {
  'use strict';

  var TK_KEY = 'n28-adm-token';
  var USER_KEY = 'n28-adm-user';
  var STATE = { tab: 'overview', user: localStorage.getItem(USER_KEY) || '' };

  function getTk() { return localStorage.getItem(TK_KEY) || ''; }
  function setAuth(tk, user) {
    localStorage.setItem(TK_KEY, tk || '');
    localStorage.setItem(USER_KEY, user || '');
    STATE.user = user || '';
  }
  function clearAuth() {
    localStorage.removeItem(TK_KEY);
    localStorage.removeItem(USER_KEY);
    STATE.user = '';
  }

  function esc(s) {
    return String(s == null ? '' : s)
      .replace(/&/g, '&amp;').replace(/</g, '&lt;')
      .replace(/>/g, '&gt;').replace(/"/g, '&quot;');
  }

  function fmtTime(ts) {
    if (!ts) return '—';
    var n = Number(ts);
    if (!isNaN(n) && n > 1e9) {
      return new Date(n * 1000).toLocaleString('zh-CN', { hour12: false });
    }
    return String(ts);
  }

  var _toastTimer = null;
  function toast(msg) {
    var el = document.getElementById('toast');
    if (!el) return;
    el.textContent = msg || '';
    el.classList.add('show');
    clearTimeout(_toastTimer);
    _toastTimer = setTimeout(function () { el.classList.remove('show'); }, 2600);
  }

  function api(path, opts) {
    opts = opts || {};
    var headers = { 'Content-Type': 'application/json' };
    var tk = getTk();
    if (tk) headers['Authorization'] = 'Bearer ' + tk;
    return fetch('/admin/api' + path, {
      method: opts.method || 'GET',
      headers: headers,
      body: opts.body ? JSON.stringify(opts.body) : undefined,
      cache: 'no-store',
    }).then(function (r) {
      return r.json().catch(function () { return { code: r.status, msg: '响应解析失败' }; })
        .then(function (j) {
          if (r.status === 401 || j.code === 401) {
            clearAuth();
            renderLogin();
            throw new Error(j.msg || '请重新登录');
          }
          return j;
        });
    });
  }

  function openModal(title, bodyHtml, onSubmit, submitText) {
    closeModal();
    var bg = document.createElement('div');
    bg.className = 'modal-bg';
    bg.id = 'adm-modal';
    bg.innerHTML =
      '<div class="modal">' +
        '<div class="modal-hd"><span>' + esc(title) + '</span>' +
          '<button class="btn sm" id="m-close">✕</button></div>' +
        '<div class="modal-bd">' + bodyHtml + '</div>' +
        '<div class="modal-ft">' +
          '<button class="btn" id="m-cancel">取消</button>' +
          (onSubmit ? '<button class="btn primary" id="m-ok">' + esc(submitText || '确认') + '</button>' : '') +
        '</div>' +
      '</div>';
    document.body.appendChild(bg);
    bg.onclick = function (e) { if (e.target === bg) closeModal(); };
    document.getElementById('m-close').onclick = closeModal;
    document.getElementById('m-cancel').onclick = closeModal;
    if (onSubmit) {
      document.getElementById('m-ok').onclick = function () { onSubmit(bg); };
    }
  }
  function closeModal() {
    var m = document.getElementById('adm-modal');
    if (m) m.remove();
  }

  /* ==================== 登录页 ==================== */
  function renderLogin() {
    var root = document.getElementById('app');
    root.innerHTML =
      '<div class="login-wrap">' +
        '<form class="login-card" id="login-form">' +
          '<h1>419FT 独立管理后台</h1>' +
          '<p>支持加拿大28 / 哈希28 双彩种统一管理</p>' +
          '<div class="fg"><label>管理员账号</label><input class="inp" id="lg-u" value="admin" autocomplete="username" required></div>' +
          '<div class="fg"><label>密码</label><input class="inp" id="lg-p" type="password" autocomplete="current-password" required></div>' +
          '<button class="btn primary" style="width:100%;margin-top:6px" type="submit">登录后台</button>' +
        '</form>' +
      '</div>';
    document.getElementById('login-form').onsubmit = function (e) {
      e.preventDefault();
      var u = document.getElementById('lg-u').value.trim();
      var p = document.getElementById('lg-p').value;
      api('/login', { method: 'POST', body: { username: u, password: p } }).then(function (r) {
        if (r.code !== 0) { toast(r.msg || '登录失败'); return; }
        setAuth(r.data.token, r.data.username);
        toast('登录成功');
        renderShell();
      }).catch(function (err) { toast(err.message || '登录失败'); });
    };
  }

  /* ==================== 主框架（桌面侧栏 + 手机端底部导航 + 表格自动卡片化） ==================== */
  var ICONS = {
    overview: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><rect x="3" y="3" width="7" height="7" rx="1.5"/><rect x="14" y="3" width="7" height="7" rx="1.5"/><rect x="3" y="14" width="7" height="7" rx="1.5"/><rect x="14" y="14" width="7" height="7" rx="1.5"/></svg>',
    users: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M16 21v-2a4 4 0 0 0-4-4H6a4 4 0 0 0-4 4v2"/><circle cx="9" cy="7" r="4"/><path d="M22 21v-2a4 4 0 0 0-3-3.87"/><path d="M16 3.13a4 4 0 0 1 0 7.75"/></svg>',
    announce: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M18 8A6 6 0 0 0 6 8c0 7-3 9-3 9h18s-3-2-3-9"/><path d="M13.73 21a2 2 0 0 1-3.46 0"/></svg>',
    cards: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><rect x="2" y="5" width="20" height="14" rx="2"/><line x1="2" y1="10" x2="22" y2="10"/></svg>',
    live: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><polyline points="22 12 18 12 15 21 9 3 6 12 2 12"/></svg>',
    site: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.65 1.65 0 0 0 .33 1.82l.06.06a2 2 0 0 1-2.83 2.83l-.06-.06a1.65 1.65 0 0 0-1.82-.33 1.65 1.65 0 0 0-1 1.51V21a2 2 0 0 1-4 0v-.09A1.65 1.65 0 0 0 9 19.4a1.65 1.65 0 0 0-1.82.33l-.06.06a2 2 0 0 1-2.83-2.83l.06-.06a1.65 1.65 0 0 0 .33-1.82 1.65 1.65 0 0 0-1.51-1H3a2 2 0 0 1 0-4h.09A1.65 1.65 0 0 0 4.6 9a1.65 1.65 0 0 0-.33-1.82l-.06-.06a2 2 0 0 1 2.83-2.83l.06.06a1.65 1.65 0 0 0 1.82.33H9a1.65 1.65 0 0 0 1-1.51V3a2 2 0 0 1 4 0v.09a1.65 1.65 0 0 0 1 1.51 1.65 1.65 0 0 0 1.82-.33l.06-.06a2 2 0 0 1 2.83 2.83l-.06.06a1.65 1.65 0 0 0-.33 1.82V9a1.65 1.65 0 0 0 1.51 1H21a2 2 0 0 1 0 4h-.09a1.65 1.65 0 0 0-1.51 1z"/></svg>',
    security: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z"/></svg>',
    server: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><rect x="2" y="3" width="20" height="7" rx="2"/><rect x="2" y="14" width="20" height="7" rx="2"/><line x1="6" y1="6.5" x2="6.01" y2="6.5"/><line x1="6" y1="17.5" x2="6.01" y2="17.5"/></svg>',
    more: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><circle cx="5" cy="12" r="1.5"/><circle cx="12" cy="12" r="1.5"/><circle cx="19" cy="12" r="1.5"/></svg>',
  };

  var NAVS = [
    { id: 'overview', label: '数据总览', short: '总览' },
    { id: 'users', label: '用户管理', short: '用户' },
    { id: 'announce', label: '公告弹窗', short: '公告' },
    { id: 'cards', label: '卡密管理', short: '卡密' },
    { id: 'live', label: '双彩种实时监控', short: '监控' },
    { id: 'server', label: '服务器与优化', short: '服务器' },
    { id: 'site', label: '站点与维护', short: '站点' },
    { id: 'security', label: '安全与管理员', short: '安全' },
  ];
  var MOB_PRIMARY = ['overview', 'users', 'cards', 'live'];
  var MOB_MORE = ['server', 'announce', 'site', 'security'];
  var _srvTimer = null;

  function enhanceMobileTables(container) {
    if (!container) return;
    container.querySelectorAll('table').forEach(function (tbl) {
      if (tbl.dataset.mobReady === '1') return;
      var heads = Array.prototype.map.call(tbl.querySelectorAll('thead th'), function (th) {
        return (th.textContent || '').trim();
      });
      if (!heads.length) return;
      tbl.querySelectorAll('tbody tr').forEach(function (tr) {
        var tds = tr.querySelectorAll('td');
        if (tds.length === 1 && tds[0].hasAttribute('colspan')) {
          tds[0].classList.add('td-full');
          return;
        }
        tds.forEach(function (td, i) {
          var lb = heads[i] || '';
          if (lb) td.setAttribute('data-label', lb);
          if (lb === '操作') td.classList.add('td-actions');
          else if (i === 0) td.classList.add('td-head');
        });
      });
      tbl.dataset.mobReady = '1';
    });
  }

  var _mobObs = null;

  function syncNavActive() {
    document.querySelectorAll('#adm-nav button, #mob-tabbar button[data-tab], #mob-sheet button[data-tab]').forEach(function (x) {
      x.classList.toggle('active', x.dataset.tab === STATE.tab);
    });
    var moreBtn = document.getElementById('mob-more-btn');
    if (moreBtn) moreBtn.classList.toggle('active', MOB_MORE.indexOf(STATE.tab) >= 0);
  }

  function switchTab(tabId) {
    if (_srvTimer) { clearInterval(_srvTimer); _srvTimer = null; }
    STATE.tab = tabId;
    syncNavActive();
    var sheet = document.getElementById('mob-sheet-bg');
    if (sheet) sheet.classList.remove('open');
    window.scrollTo({ top: 0, behavior: 'instant' });
    renderTab();
  }

  function renderShell() {
    var root = document.getElementById('app');
    root.innerHTML =
      '<div class="layout">' +
        '<aside class="sider">' +
          '<div class="brand">' +
            '<div class="brand-left">' +
              '<div class="brand-dot">FT</div>' +
              '<div><div class="brand-title">419FT 后台</div><div class="brand-sub">管理控制台</div></div>' +
            '</div>' +
            '<div class="brand-mob-r">' +
              '<span class="brand-user">' + esc(STATE.user || 'admin') + '</span>' +
              '<button class="btn sm danger" id="adm-logout-mob">退出</button>' +
            '</div>' +
          '</div>' +
          '<nav class="nav" id="adm-nav">' +
            NAVS.map(function (n) {
              return '<button data-tab="' + n.id + '"' + (STATE.tab === n.id ? ' class="active"' : '') + '>' +
                '<span class="nav-ic">' + (ICONS[n.id] || '') + '</span>' +
                '<span>' + esc(n.label) + '</span></button>';
            }).join('') +
          '</nav>' +
          '<div class="sider-foot"><span>' + esc(STATE.user || 'admin') + '</span>' +
            '<button class="btn sm danger" id="adm-logout">退出</button></div>' +
        '</aside>' +
        '<main class="main" id="adm-main"></main>' +
      '</div>' +
      '<nav class="mob-tabbar" id="mob-tabbar">' +
        MOB_PRIMARY.map(function (id) {
          var n = NAVS.filter(function (x) { return x.id === id; })[0];
          return '<button type="button" data-tab="' + id + '">' +
            '<span class="mt-ic">' + (ICONS[id] || '') + '</span>' +
            '<span class="mt-lb">' + esc(n.short) + '</span></button>';
        }).join('') +
        '<button type="button" id="mob-more-btn">' +
          '<span class="mt-ic">' + ICONS.more + '</span>' +
          '<span class="mt-lb">更多</span></button>' +
      '</nav>' +
      '<div class="mob-sheet-bg" id="mob-sheet-bg">' +
        '<div class="mob-sheet" id="mob-sheet">' +
          '<div class="mob-sheet-hd"><span>更多管理功能</span><button class="btn sm" id="mob-sheet-close">关闭</button></div>' +
          '<div class="mob-sheet-grid">' +
            MOB_MORE.map(function (id) {
              var n = NAVS.filter(function (x) { return x.id === id; })[0];
              return '<button type="button" class="mob-sheet-item" data-tab="' + id + '">' +
                '<span class="ms-ic">' + (ICONS[id] || '') + '</span>' +
                '<span class="ms-lb">' + esc(n.label) + '</span></button>';
            }).join('') +
          '</div>' +
        '</div>' +
      '</div>';

    document.querySelectorAll('#adm-nav button, #mob-tabbar button[data-tab], #mob-sheet button[data-tab]').forEach(function (b) {
      b.onclick = function () { switchTab(b.dataset.tab); };
    });
    var moreBtn = document.getElementById('mob-more-btn');
    var sheetBg = document.getElementById('mob-sheet-bg');
    var sheetClose = document.getElementById('mob-sheet-close');
    if (moreBtn && sheetBg) {
      moreBtn.onclick = function () { sheetBg.classList.toggle('open'); };
      sheetBg.onclick = function (e) { if (e.target === sheetBg) sheetBg.classList.remove('open'); };
    }
    if (sheetClose && sheetBg) {
      sheetClose.onclick = function () { sheetBg.classList.remove('open'); };
    }
    function doLogout() {
      api('/logout', { method: 'POST' }).catch(function () {}).finally(function () {
        clearAuth();
        renderLogin();
      });
    }
    var lo1 = document.getElementById('adm-logout');
    var lo2 = document.getElementById('adm-logout-mob');
    if (lo1) lo1.onclick = doLogout;
    if (lo2) lo2.onclick = doLogout;

    var mainEl = document.getElementById('adm-main');
    if (_mobObs) { try { _mobObs.disconnect(); } catch (e) {} }
    if (mainEl && typeof MutationObserver !== 'undefined') {
      _mobObs = new MutationObserver(function () { enhanceMobileTables(mainEl); });
      _mobObs.observe(mainEl, { childList: true, subtree: true });
    }
    syncNavActive();
    renderTab();
  }

  function renderTab() {
    var el = document.getElementById('adm-main');
    if (!el) return;
    if (STATE.tab === 'overview') return viewOverview(el);
    if (STATE.tab === 'users') return viewUsers(el);
    if (STATE.tab === 'announce') return viewAnnounce(el);
    if (STATE.tab === 'cards') return viewCards(el);
    if (STATE.tab === 'live') return viewLive(el);
    if (STATE.tab === 'server') return viewServer(el);
    if (STATE.tab === 'site') return viewSite(el);
    if (STATE.tab === 'security') return viewSecurity(el);
  }

  /* ==================== 1. 数据总览 ==================== */
  function viewOverview(el) {
    el.innerHTML =
      '<div class="topbar"><h2>数据总览</h2>' +
        '<div class="topbar-actions"><button class="btn" id="ov-ref">刷新</button></div></div>' +
      '<div id="ov-body"><div class="card"><div class="card-bd muted">加载中…</div></div></div>';
    document.getElementById('ov-ref').onclick = function () { viewOverview(el); };

    api('/overview').then(function (r) {
      if (r.code !== 0) { toast(r.msg || '加载失败'); return; }
      var d = r.data || {};
      var u = d.users || {}, e = d.engines || {}, rp = d.reports || {}, td = d.today || {}, c = d.cards || {};
      document.getElementById('ov-body').innerHTML =
        '<div class="grid-4">' +
          '<div class="stat"><div class="stat-k">用户总数</div><div class="stat-v">' + (u.total || 0) + '</div>' +
            '<div class="stat-sub">有效 VIP ' + (u.vip || 0) + ' · 在线 ' + (u.online || 0) + ' · 封禁 ' + (u.banned || 0) + '</div></div>' +
          '<div class="stat"><div class="stat-k">运行中引擎（双彩种）</div><div class="stat-v">' + (e.total || 0) + '</div>' +
            '<div class="stat-sub"><span class="tag jnd28">加拿大28 ' + (e.jnd28 || 0) + '</span> <span class="tag hash28">哈希28 ' + (e.hash28 || 0) + '</span></div></div>' +
          '<div class="stat"><div class="stat-k">自动报数活跃</div><div class="stat-v">' + (rp.total || 0) + '</div>' +
            '<div class="stat-sub"><span class="tag jnd28">加拿大28 ' + (rp.jnd28 || 0) + '</span> <span class="tag hash28">哈希28 ' + (rp.hash28 || 0) + '</span></div></div>' +
          '<div class="stat"><div class="stat-k">今日结算</div><div class="stat-v">' + (td.bets || 0) + ' 笔</div>' +
            '<div class="stat-sub">盈亏 ' + (td.profit >= 0 ? '+' : '') + Number(td.profit || 0).toFixed(2) + '</div></div>' +
        '</div>' +
        '<div class="grid-2">' +
          '<div class="card"><div class="card-hd"><h3>卡密库存</h3></div><div class="card-bd">' +
            '<div class="row">' +
              '<span class="tag">总数 ' + (c.total || 0) + '</span>' +
              '<span class="tag ok">可用 ' + (c.unused || c.active || 0) + '</span>' +
              '<span class="tag warn">已用 ' + (c.used || 0) + '</span>' +
              '<span class="tag bad">作废 ' + (c.disabled || 0) + '</span>' +
            '</div>' +
          '</div></div>' +
          '<div class="card"><div class="card-hd"><h3>系统状态</h3></div><div class="card-bd">' +
            '<div class="row">' +
              '<span class="tag ' + (d.maintenance ? 'bad' : 'ok') + '">' + (d.maintenance ? '维护模式中' : '正常运行') + '</span>' +
              '<span class="tag">后台会话 ' + (d.admin_sessions || 0) + '</span>' +
              '<span class="tag">运行时长 ' + Math.floor((d.uptime || 0) / 60) + ' 分钟</span>' +
            '</div>' +
          '</div></div>' +
        '</div>';
    }).catch(function (err) { toast(err.message); });
  }

  /* ==================== 2. 用户管理 ==================== */
  function viewUsers(el) {
    el.innerHTML =
      '<div class="topbar"><h2>用户管理</h2>' +
        '<div class="topbar-actions">' +
          '<input class="inp" id="u-kw" placeholder="搜索用户名…" style="width:180px">' +
          '<select class="inp" id="u-flt" style="width:120px">' +
            '<option value="all">全部用户</option><option value="vip">有效VIP</option>' +
            '<option value="running">运行中</option><option value="online">在线</option><option value="banned">已封禁</option>' +
          '</select>' +
          '<button class="btn" id="u-ref">查询</button>' +
          '<button class="btn primary" id="u-add">+ 新建用户</button>' +
        '</div></div>' +
      '<div class="card"><div class="tbl-wrap" id="u-tbl"><div class="empty">加载中…</div></div></div>';

    function load() {
      var kw = encodeURIComponent(document.getElementById('u-kw').value.trim());
      var flt = encodeURIComponent(document.getElementById('u-flt').value);
      api('/users?kw=' + kw + '&filter=' + flt).then(function (r) {
        if (r.code !== 0) { toast(r.msg); return; }
        var list = (r.data && r.data.list) || [];
        if (!list.length) { document.getElementById('u-tbl').innerHTML = '<div class="empty">暂无用户</div>'; return; }
        document.getElementById('u-tbl').innerHTML =
          '<table><thead><tr><th>用户名</th><th>状态</th><th>VIP 到期</th><th>余额</th><th>运行彩种</th><th>最近登录</th><th>操作</th></tr></thead><tbody>' +
          list.map(function (u) {
            var st = u.banned ? '<span class="tag bad">封禁</span>' : (u.online ? '<span class="tag ok">在线</span>' : '<span class="tag">离线</span>');
            var modes = (u.running_modes || []).map(function (m) {
              return '<span class="tag ' + m + '">' + (m === 'hash28' ? '哈希28' : '加拿大28') + '</span>';
            }).join(' ') || '<span class="muted">未运行</span>';
            return '<tr>' +
              '<td><b>' + esc(u.username) + '</b>' + (u.is_admin ? ' <span class="tag warn">管</span>' : '') + '</td>' +
              '<td>' + st + '</td>' +
              '<td>' + (u.vip_expire ? '<span class="tag ' + (u.vip_ok ? 'ok' : 'bad') + '">' + esc(u.vip_expire) + '</span>' : '<span class="muted">无</span>') + '</td>' +
              '<td class="mono">' + Number(u.balance || 0).toFixed(2) + '</td>' +
              '<td>' + modes + '</td>' +
              '<td class="muted">' + esc(fmtTime(u.last_login)) + '</td>' +
              '<td><div class="row" style="gap:5px">' +
                '<button class="btn sm" data-a="vip" data-u="' + esc(u.username) + '">VIP</button>' +
                '<button class="btn sm" data-a="bal" data-u="' + esc(u.username) + '" data-b="' + u.balance + '">余额</button>' +
                '<button class="btn sm" data-a="pwd" data-u="' + esc(u.username) + '">改密</button>' +
                '<button class="btn sm" data-a="msg" data-u="' + esc(u.username) + '">发弹窗</button>' +
                '<button class="btn sm ' + (u.banned ? 'ok' : 'danger') + '" data-a="ban" data-u="' + esc(u.username) + '" data-ban="' + (u.banned ? '0' : '1') + '">' + (u.banned ? '解封' : '封禁') + '</button>' +
                '<button class="btn sm" data-a="kick" data-u="' + esc(u.username) + '">踢线</button>' +
                (u.username !== 'admin' ? '<button class="btn sm danger" data-a="del" data-u="' + esc(u.username) + '">删除</button>' : '') +
              '</div></td>' +
            '</tr>';
          }).join('') + '</tbody></table>';

        document.querySelectorAll('#u-tbl button[data-a]').forEach(function (btn) {
          btn.onclick = function () {
            var a = btn.dataset.a, un = btn.dataset.u;
            if (a === 'vip') {
              openModal('调整 VIP：' + un,
                '<div class="fg"><label>增加天数（留空则按到期时间设置）</label><input class="inp" id="m-days" type="number" placeholder="例如 30"></div>' +
                '<div class="fg"><label>或直接设置到期时间</label><input class="inp" id="m-exp" placeholder="YYYY-MM-DD HH:MM"></div>' +
                '<div class="fg"><label><input type="checkbox" id="m-clr"> 清空 VIP</label></div>',
                function () {
                  var clr = document.getElementById('m-clr').checked;
                  var days = document.getElementById('m-days').value.trim();
                  var exp = document.getElementById('m-exp').value.trim();
                  var body = { username: un };
                  if (clr) body.clear = true;
                  else if (days !== '') body.days = Number(days);
                  else body.vip_expire = exp;
                  api('/user/vip', { method: 'POST', body: body }).then(function (res) {
                    toast(res.msg); closeModal(); load();
                  });
                });
            } else if (a === 'bal') {
              openModal('调整余额：' + un,
                '<div class="fg"><label>新余额</label><input class="inp" id="m-bal" type="number" step="0.01" value="' + esc(btn.dataset.b) + '"></div>',
                function () {
                  api('/user/balance', { method: 'POST', body: { username: un, balance: Number(document.getElementById('m-bal').value) } })
                    .then(function (res) { toast(res.msg); closeModal(); load(); });
                });
            } else if (a === 'pwd') {
              openModal('重置密码：' + un,
                '<div class="fg"><label>新密码（至少 6 位）</label><input class="inp" id="m-pw" type="password"></div>',
                function () {
                  api('/user/save', { method: 'POST', body: { username: un, password: document.getElementById('m-pw').value } })
                    .then(function (res) { toast(res.msg); if (res.code === 0) { closeModal(); load(); } });
                });
            } else if (a === 'msg') {
              openModal('向指定用户发送公告弹窗：' + un,
                '<div class="fg"><label>公告标题</label><input class="inp" id="m-an-t" value="管理员消息" placeholder="自定义弹窗标题"></div>' +
                '<div class="row">' +
                  '<div class="fg"><label>提示级别</label><select class="inp" id="m-an-lv">' +
                    '<option value="info">普通通知（蓝）</option><option value="warn">重要提醒（橙）</option><option value="danger">紧急警告（红）</option>' +
                  '</select></div>' +
                  '<div class="fg"><label>确认按钮文字</label><input class="inp" id="m-an-btn" value="我知道了"></div>' +
                '</div>' +
                '<div class="fg"><label>弹窗内容（支持多行）</label><textarea class="inp" id="m-an-b" rows="5" placeholder="输入要推送给 ' + esc(un) + ' 的内容…"></textarea></div>' +
                '<div class="fg"><label><input type="checkbox" id="m-an-f"> 持续提醒（刷新页面仍弹出，直到后台停用）</label></div>',
                function () {
                  var body = document.getElementById('m-an-b').value.trim();
                  if (!body) { toast('请输入公告内容'); return; }
                  api('/announcements/create', {
                    method: 'POST',
                    body: {
                      title: document.getElementById('m-an-t').value.trim() || '管理员消息',
                      body: body,
                      level: document.getElementById('m-an-lv').value,
                      target_type: 'users',
                      target_users: [un],
                      button_text: document.getElementById('m-an-btn').value.trim() || '我知道了',
                      force_popup: document.getElementById('m-an-f').checked,
                    },
                  }).then(function (res) { toast(res.msg); if (res.code === 0) closeModal(); });
                }, '立即发送');
            } else if (a === 'ban') {
              var want = btn.dataset.ban === '1';
              if (want) {
                openModal('封禁用户：' + un,
                  '<div class="fg"><label>封禁原因（可选，封禁将立即踢下线并停止双彩种引擎）</label><input class="inp" id="m-ban-r" value="违规操作"></div>',
                  function () {
                    api('/user/ban', { method: 'POST', body: { username: un, banned: true, reason: document.getElementById('m-ban-r').value.trim() } })
                      .then(function (res) { toast(res.msg); closeModal(); load(); });
                  }, '确认封禁');
              } else {
                if (!confirm('确认解封用户 ' + un + '？')) return;
                api('/user/ban', { method: 'POST', body: { username: un, banned: false } }).then(function (res) { toast(res.msg); load(); });
              }
            } else if (a === 'kick') {
              api('/user/kick', { method: 'POST', body: { username: un } }).then(function (res) { toast(res.msg); load(); });
            } else if (a === 'del') {
              if (!confirm('确认永久删除用户 ' + un + '？')) return;
              api('/user/del', { method: 'POST', body: { username: un } }).then(function (res) { toast(res.msg); load(); });
            }
          };
        });
      });
    }

    document.getElementById('u-ref').onclick = load;
    document.getElementById('u-flt').onchange = load;
    document.getElementById('u-kw').onkeydown = function (e) { if (e.key === 'Enter') load(); };
    document.getElementById('u-add').onclick = function () {
      openModal('新建用户',
        '<div class="fg"><label>用户名</label><input class="inp" id="nu-u"></div>' +
        '<div class="fg"><label>密码（至少 6 位）</label><input class="inp" id="nu-p" type="password"></div>' +
        '<div class="fg"><label>VIP 到期（可选，如 2027-12-31）</label><input class="inp" id="nu-v"></div>',
        function () {
          api('/user/save', {
            method: 'POST',
            body: {
              username: document.getElementById('nu-u').value.trim(),
              password: document.getElementById('nu-p').value,
              vip_expire: document.getElementById('nu-v').value.trim(),
            },
          }).then(function (res) { toast(res.msg); if (res.code === 0) { closeModal(); load(); } });
        }, '创建');
    };
    load();
  }

  /* ==================== 2.5 公告弹窗推送 ==================== */
  function viewAnnounce(el) {
    el.innerHTML =
      '<div class="topbar"><h2>公告弹窗推送</h2>' +
        '<div class="topbar-actions">' +
          '<button class="btn" id="an-ref">刷新列表</button>' +
        '</div></div>' +
      '<div class="card">' +
        '<div class="card-hd"><h3>发布新公告弹窗</h3><span class="muted" style="font-size:12px">在线用户约 15 秒内自动弹出，离线用户下次登录立即弹出</span></div>' +
        '<div class="card-bd">' +
          '<div class="row">' +
            '<div class="fg" style="flex:2"><label>公告标题</label><input class="inp" id="an-title" placeholder="例如：系统功能升级通知" value="系统公告"></div>' +
            '<div class="fg"><label>提示级别</label><select class="inp" id="an-level">' +
              '<option value="info">普通通知（蓝）</option>' +
              '<option value="warn">重要提醒（橙）</option>' +
              '<option value="danger">紧急警告（红）</option>' +
            '</select></div>' +
            '<div class="fg"><label>确认按钮文字</label><input class="inp" id="an-btn" value="我知道了" maxlength="24"></div>' +
          '</div>' +
          '<div class="fg"><label>发送对象</label>' +
            '<div class="row" style="gap:16px">' +
              '<label style="display:inline-flex;align-items:center;gap:6px;cursor:pointer;color:var(--ink)"><input type="radio" name="an-target" value="all" checked> 全体用户</label>' +
              '<label style="display:inline-flex;align-items:center;gap:6px;cursor:pointer;color:var(--ink)"><input type="radio" name="an-target" value="users"> 指定用户（定向发送）</label>' +
            '</div>' +
          '</div>' +
          '<div id="an-users-box" style="display:none;background:var(--surface-2);border:1px solid var(--line);border-radius:10px;padding:12px;margin-bottom:12px">' +
            '<div class="fg" style="margin-bottom:8px"><label>指定接收用户名（多个用逗号、空格或换行分隔）</label>' +
              '<textarea class="inp mono" id="an-users" rows="2" placeholder="例如：haoyun12, user2"></textarea></div>' +
            '<div class="row" style="margin-bottom:8px">' +
              '<input class="inp" id="an-usearch" placeholder="搜索现有用户，点击快速加入/移除…" style="max-width:260px">' +
              '<span class="muted" id="an-usel-cnt" style="font-size:12px">已选 0 人</span>' +
              '<button type="button" class="btn sm" id="an-uclr">清空已选</button>' +
            '</div>' +
            '<div class="an-uchips" id="an-uchips"><span class="muted" style="font-size:12px">正在加载用户列表…</span></div>' +
          '</div>' +
          '<div class="fg"><label>公告正文（支持多行换行，网址 https://... 自动可点击）</label>' +
            '<textarea class="inp" id="an-body" rows="5" placeholder="输入自定义公告弹窗内容…"></textarea></div>' +
          '<div class="row" style="justify-content:space-between;margin-top:8px">' +
            '<label style="display:inline-flex;align-items:center;gap:6px;font-size:13px;cursor:pointer">' +
              '<input type="checkbox" id="an-force"> 持续提醒（每次进入/刷新仍弹出，直到后台停用；不勾选则点确认后不再重复弹）' +
            '</label>' +
            '<div class="row" style="gap:8px">' +
              '<button type="button" class="btn" id="an-prev">效果预览</button>' +
              '<button type="button" class="btn primary" id="an-send">立即发送弹窗</button>' +
            '</div>' +
          '</div>' +
        '</div>' +
      '</div>' +
      '<div class="card">' +
        '<div class="card-hd"><h3>已发布公告记录</h3>' +
          '<div class="row" style="gap:8px">' +
            '<select class="inp" id="an-flt" style="width:120px"><option value="">全部状态</option><option value="1">仅生效中</option></select>' +
            '<span class="tag" id="an-stat-cnt">0 条</span>' +
          '</div></div>' +
        '<div class="card-bd" id="an-list"><div class="empty">加载中…</div></div>' +
      '</div>';

    var allUsers = [];

    function parseUsersInput() {
      var raw = (document.getElementById('an-users') || {}).value || '';
      var arr = raw.split(/[\s,，;；\r\n]+/).map(function (s) { return s.trim(); }).filter(Boolean);
      var seen = {}, out = [];
      arr.forEach(function (u) {
        var k = u.toLowerCase();
        if (!seen[k]) { seen[k] = 1; out.push(u); }
      });
      return out;
    }

    function setUsersInput(arr) {
      var ta = document.getElementById('an-users');
      if (ta) ta.value = arr.join(', ');
      renderUserChips();
    }

    function renderUserChips() {
      var box = document.getElementById('an-uchips');
      var cntEl = document.getElementById('an-usel-cnt');
      if (!box) return;
      var picked = parseUsersInput();
      var pickedLow = {};
      picked.forEach(function (u) { pickedLow[u.toLowerCase()] = 1; });
      if (cntEl) cntEl.textContent = '已选 ' + picked.length + ' 人';
      var kw = ((document.getElementById('an-usearch') || {}).value || '').trim().toLowerCase();
      var list = allUsers.filter(function (u) {
        return !kw || u.username.toLowerCase().indexOf(kw) >= 0;
      }).slice(0, 60);
      if (!list.length) {
        box.innerHTML = '<span class="muted" style="font-size:12px">未匹配到用户</span>';
        return;
      }
      box.innerHTML = list.map(function (u) {
        var on = !!pickedLow[u.username.toLowerCase()];
        return '<button type="button" class="an-uchip' + (on ? ' on' : '') + '" data-un="' + esc(u.username) + '">' +
          (u.online ? '<i class="an-dot"></i>' : '') + esc(u.username) + (on ? ' ✓' : '') +
        '</button>';
      }).join('');
      box.querySelectorAll('button[data-un]').forEach(function (b) {
        b.onclick = function () {
          var un = b.dataset.un;
          var cur = parseUsersInput();
          var idx = -1;
          for (var i = 0; i < cur.length; i++) {
            if (cur[i].toLowerCase() === un.toLowerCase()) { idx = i; break; }
          }
          if (idx >= 0) cur.splice(idx, 1); else cur.push(un);
          setUsersInput(cur);
        };
      });
    }

    document.querySelectorAll('input[name="an-target"]').forEach(function (rd) {
      rd.onchange = function () {
        var isU = (document.querySelector('input[name="an-target"]:checked') || {}).value === 'users';
        document.getElementById('an-users-box').style.display = isU ? '' : 'none';
        if (isU && !allUsers.length) {
          api('/users').then(function (r) {
            allUsers = (r && r.data && r.data.list) || [];
            renderUserChips();
          });
        } else if (isU) {
          renderUserChips();
        }
      };
    });
    document.getElementById('an-users').oninput = renderUserChips;
    document.getElementById('an-usearch').oninput = renderUserChips;
    document.getElementById('an-uclr').onclick = function () { setUsersInput([]); };

    document.getElementById('an-prev').onclick = function () {
      var t = document.getElementById('an-title').value.trim() || '系统公告';
      var b = document.getElementById('an-body').value.trim() || '（尚未填写公告正文）';
      var lv = document.getElementById('an-level').value;
      var btnT = document.getElementById('an-btn').value.trim() || '我知道了';
      var isU = (document.querySelector('input[name="an-target"]:checked') || {}).value === 'users';
      var lvTone = lv === 'danger' ? '#cd8f8f' : (lv === 'warn' ? '#d2b878' : '#7fa3d1');
      var lvLabel = lv === 'danger' ? '紧急通知' : (lv === 'warn' ? '重要提醒' : '系统公告');
      openModal('主站深色主题弹窗效果预览',
        '<div style="border-radius:10px;border:1px solid #3b414a;background:#101216;color:#e9edf1;overflow:hidden;box-shadow:0 16px 40px -12px rgba(0,0,0,.6)">' +
          '<div style="display:flex;align-items:center;justify-content:space-between;padding:11px 14px;border-bottom:1px solid #23262c;background:linear-gradient(180deg,rgba(255,255,255,.045),transparent 65%)">' +
            '<div style="display:flex;align-items:center;gap:7px">' +
              '<i style="width:6px;height:6px;border-radius:50%;background:' + lvTone + ';display:inline-block"></i>' +
              '<span style="font-size:11px;font-weight:650;padding:2px 7px;border-radius:5px;color:' + lvTone + ';border:1px solid ' + lvTone + '55;background:' + lvTone + '1c">' + lvLabel + '</span>' +
              (isU ? '<span style="font-size:11px;font-weight:650;padding:2px 7px;border-radius:5px;color:#e9edf1;border:1px solid #3b414a;background:#16191e">专属消息</span>' : '') +
            '</div>' +
            '<span style="color:#6b7580;font-size:13px">✕</span>' +
          '</div>' +
          '<div style="padding:14px 16px">' +
            '<div style="font-size:15px;font-weight:700;margin-bottom:10px;color:#e9edf1">' + esc(t) + '</div>' +
            '<div style="font-size:13px;line-height:1.72;white-space:pre-wrap;word-break:break-word;padding:11px 12px;border-radius:8px;background:#16191e;border:1px solid #23262c;border-left:2px solid ' + lvTone + ';color:#e9edf1">' + esc(b) + '</div>' +
          '</div>' +
          '<div style="display:flex;align-items:center;justify-content:space-between;padding:11px 16px;border-top:1px solid #23262c;background:linear-gradient(180deg,transparent,rgba(22,25,30,.5))">' +
            '<span style="font-size:11px;color:#6b7580">' + esc(new Date().toLocaleString('zh-CN', { hour12: false })) + '</span>' +
            '<button type="button" style="padding:7px 20px;border:0;border-radius:8px;font-size:13px;font-weight:700;color:#111418;background:linear-gradient(120deg,#f2f5f8,#c3cad2);cursor:default">' + esc(btnT) + '</button>' +
          '</div>' +
        '</div>',
        null);
    };

    document.getElementById('an-send').onclick = function () {
      var title = document.getElementById('an-title').value.trim() || '系统公告';
      var body = document.getElementById('an-body').value.trim();
      var level = document.getElementById('an-level').value;
      var button_text = document.getElementById('an-btn').value.trim() || '我知道了';
      var target_type = (document.querySelector('input[name="an-target"]:checked') || {}).value || 'all';
      var target_users = target_type === 'users' ? parseUsersInput() : [];
      var force_popup = document.getElementById('an-force').checked;
      if (!body) { toast('请输入公告正文内容'); return; }
      if (target_type === 'users' && !target_users.length) { toast('请至少指定一个接收用户名'); return; }
      var tip = target_type === 'all' ? '确认向【全体用户】发送此公告弹窗？' : ('确认向指定的 ' + target_users.length + ' 位用户发送此公告弹窗？');
      if (!confirm(tip)) return;
      api('/announcements/create', {
        method: 'POST',
        body: {
          title: title, body: body, level: level,
          target_type: target_type, target_users: target_users,
          button_text: button_text, force_popup: force_popup,
        },
      }).then(function (res) {
        toast(res.msg);
        if (res.code === 0) {
          document.getElementById('an-body').value = '';
          loadList();
        }
      });
    };

    function loadList() {
      var flt = document.getElementById('an-flt').value;
      api('/announcements' + (flt ? ('?active=' + flt) : '')).then(function (r) {
        if (r.code !== 0) { toast(r.msg); return; }
        var d = r.data || {};
        var list = d.list || [];
        document.getElementById('an-stat-cnt').textContent = '共 ' + list.length + ' 条（生效 ' + (d.active_count || 0) + '）';
        var box = document.getElementById('an-list');
        if (!list.length) { box.innerHTML = '<div class="empty">暂无已发布的公告弹窗</div>'; return; }
        box.innerHTML = list.map(function (it) {
          var lvTag = it.level === 'danger' ? '<span class="tag bad">紧急</span>' :
            (it.level === 'warn' ? '<span class="tag warn">重要</span>' : '<span class="tag jnd28">普通</span>');
          var stTag = it.active ? '<span class="tag ok">生效中</span>' : '<span class="tag">已停用</span>';
          var tgHtml = it.target_type === 'all'
            ? '<span class="tag hash28">全体用户</span>'
            : ('<span class="tag warn">指定 ' + (it.target_users || []).length + ' 人</span> ' +
                (it.target_status || []).slice(0, 12).map(function (ts) {
                  return '<span class="tag ' + (ts.read ? 'ok' : '') + '" title="' + (ts.read ? ('已读于 ' + fmtTime(ts.read_at)) : '未读') + '">' +
                    esc(ts.username) + (ts.read ? ' ✓' : ' · 未读') + '</span>';
                }).join(' ') +
                ((it.target_status || []).length > 12 ? '<span class="muted" style="font-size:12px"> 等</span>' : ''));
          return '<div class="an-item' + (it.active ? '' : ' is-off') + '">' +
            '<div class="an-item__hd">' +
              '<div class="row" style="gap:6px">' +
                lvTag + stTag +
                (it.force_popup ? '<span class="tag warn">持续提醒</span>' : '') +
                '<b style="font-size:15px">' + esc(it.title) + '</b>' +
              '</div>' +
              '<div class="row" style="gap:6px">' +
                '<button class="btn sm ' + (it.active ? '' : 'ok') + '" data-an-tog="' + esc(it.id) + '" data-act="' + (it.active ? '0' : '1') + '">' + (it.active ? '停用' : '启用') + '</button>' +
                '<button class="btn sm" data-an-re="' + esc(it.id) + '" title="清空已读记录并再次向目标弹出">重推</button>' +
                '<button class="btn sm danger" data-an-del="' + esc(it.id) + '">删除</button>' +
              '</div>' +
            '</div>' +
            '<div class="an-item__body">' + esc(it.body) + '</div>' +
            '<div class="an-item__ft">' +
              '<div class="row" style="gap:6px">' + tgHtml + '</div>' +
              '<div class="muted" style="font-size:12px">已读 <b>' + (it.read_count || 0) + '</b> 人 · 按钮「' + esc(it.button_text || '我知道了') + '」 · ' + esc(fmtTime(it.created_at)) + '</div>' +
            '</div>' +
          '</div>';
        }).join('');

        box.querySelectorAll('button[data-an-tog]').forEach(function (b) {
          b.onclick = function () {
            api('/announcements/toggle', { method: 'POST', body: { id: b.dataset.anTog, active: b.dataset.act === '1' } })
              .then(function (res) { toast(res.msg); loadList(); });
          };
        });
        box.querySelectorAll('button[data-an-re]').forEach(function (b) {
          b.onclick = function () {
            if (!confirm('确认清空该公告的已读记录并重新向目标用户弹窗？')) return;
            api('/announcements/repush', { method: 'POST', body: { id: b.dataset.anRe } })
              .then(function (res) { toast(res.msg); loadList(); });
          };
        });
        box.querySelectorAll('button[data-an-del]').forEach(function (b) {
          b.onclick = function () {
            if (!confirm('确认永久删除该公告记录？')) return;
            api('/announcements/del', { method: 'POST', body: { id: b.dataset.anDel } })
              .then(function (res) { toast(res.msg); loadList(); });
          };
        });
      });
    }

    document.getElementById('an-ref').onclick = loadList;
    document.getElementById('an-flt').onchange = loadList;
    loadList();
  }

  /* ==================== 3. 卡密管理 ==================== */
  function viewCards(el) {
    el.innerHTML =
      '<div class="topbar"><h2>卡密管理</h2>' +
        '<div class="topbar-actions">' +
          '<input class="inp" id="c-kw" placeholder="搜索卡密/备注…" style="width:170px">' +
          '<select class="inp" id="c-st" style="width:110px">' +
            '<option value="">全部状态</option><option value="unused">可用</option>' +
            '<option value="used">已使用</option><option value="disabled">已作废</option>' +
          '</select>' +
          '<button class="btn" id="c-ref">查询</button>' +
          '<button class="btn primary" id="c-gen">+ 批量生成</button>' +
        '</div></div>' +
      '<div class="card"><div class="tbl-wrap" id="c-tbl"><div class="empty">加载中…</div></div></div>';

    function load() {
      var kw = encodeURIComponent(document.getElementById('c-kw').value.trim());
      var st = encodeURIComponent(document.getElementById('c-st').value);
      api('/cards?kw=' + kw + '&status=' + st + '&size=100').then(function (r) {
        var list = (r.data && (r.data.list || r.data.items)) || [];
        if (!list.length) { document.getElementById('c-tbl').innerHTML = '<div class="empty">暂无卡密</div>'; return; }
        document.getElementById('c-tbl').innerHTML =
          '<table><thead><tr><th>卡密</th><th>类型</th><th>天数/面额</th><th>状态</th><th>使用者</th><th>备注</th><th>操作</th></tr></thead><tbody>' +
          list.map(function (c) {
            var stTag = c.status === 'unused' ? '<span class="tag ok">可用</span>' :
              (c.status === 'used' ? '<span class="tag warn">已用</span>' : '<span class="tag bad">' + esc(c.status) + '</span>');
            return '<tr>' +
              '<td class="mono"><b>' + esc(c.code) + '</b></td>' +
              '<td>' + esc(c.kind || 'vip') + '</td>' +
              '<td>' + (c.days ? c.days + ' 天' : '') + (c.amount ? ' ¥' + c.amount : '') + '</td>' +
              '<td>' + stTag + '</td>' +
              '<td>' + esc(c.used_by || '—') + '</td>' +
              '<td class="muted">' + esc(c.memo || '—') + '</td>' +
              '<td><div class="row" style="gap:5px">' +
                (c.status === 'unused' ? '<button class="btn sm" data-ca="dis" data-code="' + esc(c.code) + '">作废</button>' : '') +
                '<button class="btn sm danger" data-ca="del" data-code="' + esc(c.code) + '">删除</button>' +
              '</div></td>' +
            '</tr>';
          }).join('') + '</tbody></table>';
        document.querySelectorAll('#c-tbl button[data-ca]').forEach(function (b) {
          b.onclick = function () {
            var ep = b.dataset.ca === 'dis' ? '/cards/disable' : '/cards/del';
            api(ep, { method: 'POST', body: { code: b.dataset.code, disabled: true } })
              .then(function (res) { toast(res.msg); load(); });
          };
        });
      });
    }

    document.getElementById('c-ref').onclick = load;
    document.getElementById('c-st').onchange = load;
    document.getElementById('c-gen').onclick = function () {
      openModal('批量生成卡密',
        '<div class="row">' +
          '<div class="fg"><label>类型</label><select class="inp" id="cg-k"><option value="vip">VIP 会员卡</option><option value="balance">余额卡</option><option value="trial">试用卡</option></select></div>' +
          '<div class="fg"><label>数量（1~500）</label><input class="inp" id="cg-n" type="number" value="10"></div>' +
        '</div>' +
        '<div class="row">' +
          '<div class="fg"><label>天数（VIP/试用）</label><input class="inp" id="cg-d" type="number" value="30"></div>' +
          '<div class="fg"><label>金额（余额卡）</label><input class="inp" id="cg-a" type="number" step="0.01" value="100"></div>' +
        '</div>' +
        '<div class="fg"><label>备注</label><input class="inp" id="cg-m" placeholder="例如 代理批次1"></div>',
        function () {
          api('/cards/create', {
            method: 'POST',
            body: {
              kind: document.getElementById('cg-k').value,
              days: Number(document.getElementById('cg-d').value || 0),
              amount: Number(document.getElementById('cg-a').value || 0),
              count: Number(document.getElementById('cg-n').value || 10),
              memo: document.getElementById('cg-m').value.trim(),
            },
          }).then(function (res) {
            toast(res.msg);
            if (res.code !== 0) return;
            var codes = (res.data && (res.data.codes || res.data.list)) || [];
            var text = codes.map(function (x) { return typeof x === 'string' ? x : x.code; }).join('\n');
            openModal('生成成功（共 ' + codes.length + ' 张）',
              '<textarea class="inp mono" rows="10" readonly>' + esc(text) + '</textarea>',
              function () {
                if (navigator.clipboard) navigator.clipboard.writeText(text);
                toast('已复制到剪贴板');
                closeModal();
              }, '复制全部');
            load();
          });
        }, '立即生成');
    };
    load();
  }

  /* ==================== 4. 双彩种实时监控 ==================== */
  function viewLive(el) {
    el.innerHTML =
      '<div class="topbar"><h2>双彩种实时监控（加拿大28 / 哈希28）</h2>' +
        '<div class="topbar-actions">' +
          '<select class="inp" id="lv-mode" style="width:120px">' +
            '<option value="all">全部彩种</option><option value="jnd28">加拿大28</option><option value="hash28">哈希28</option>' +
          '</select>' +
          '<button class="btn" id="lv-ref">刷新</button>' +
        '</div></div>' +
      '<div class="card"><div class="card-hd"><h3>投注引擎实时状态</h3></div><div class="tbl-wrap" id="lv-eng"><div class="empty">加载中…</div></div></div>' +
      '<div class="card"><div class="card-hd"><h3>自动报数实时状态</h3></div><div class="tbl-wrap" id="lv-rep"><div class="empty">加载中…</div></div></div>';

    function load() {
      var m = document.getElementById('lv-mode').value;
      api('/betting/live?mode=' + m).then(function (r) {
        var list = (r.data && r.data.list) || [];
        if (!list.length) { document.getElementById('lv-eng').innerHTML = '<div class="empty">暂无运行或投注记录</div>'; return; }
        document.getElementById('lv-eng').innerHTML =
          '<table><thead><tr><th>用户</th><th>彩种</th><th>状态</th><th>期号</th><th>今日注数</th><th>今日盈亏</th><th>胜率</th><th>窗口数</th><th>操作</th></tr></thead><tbody>' +
          list.map(function (x) {
            return '<tr>' +
              '<td><b>' + esc(x.username) + '</b></td>' +
              '<td><span class="tag ' + esc(x.mode) + '">' + esc(x.mode_name) + '</span></td>' +
              '<td>' + (x.running ? '<span class="tag ok">运行中</span>' : '<span class="tag">已停止</span>') + '</td>' +
              '<td class="mono">' + esc(x.issue || '—') + '</td>' +
              '<td>' + x.today_bets + '</td>' +
              '<td class="mono">' + (x.today_profit >= 0 ? '+' : '') + Number(x.today_profit || 0).toFixed(2) + '</td>' +
              '<td>' + Number(x.win_rate || 0).toFixed(1) + '%</td>' +
              '<td>' + x.windows + '</td>' +
              '<td>' + (x.running ? '<button class="btn sm danger" data-stop-eng="' + esc(x.username) + '" data-mode="' + esc(x.mode) + '">强制停止</button>' : '—') + '</td>' +
            '</tr>';
          }).join('') + '</tbody></table>';
        document.querySelectorAll('button[data-stop-eng]').forEach(function (b) {
          b.onclick = function () {
            if (!confirm('强制停止 ' + b.dataset.stopEng + ' 的 ' + b.dataset.mode + ' 引擎？')) return;
            api('/engine/stop', { method: 'POST', body: { username: b.dataset.stopEng, mode: b.dataset.mode } })
              .then(function (res) { toast(res.msg); load(); });
          };
        });
      });

      api('/report/live?mode=' + m).then(function (r) {
        var list = (r.data && r.data.list) || [];
        if (!list.length) { document.getElementById('lv-rep').innerHTML = '<div class="empty">暂无自动报数配置</div>'; return; }
        document.getElementById('lv-rep').innerHTML =
          '<table><thead><tr><th>用户</th><th>彩种</th><th>状态</th><th>规则数</th><th>累计播报</th><th>最近期号</th><th>操作</th></tr></thead><tbody>' +
          list.map(function (x) {
            return '<tr>' +
              '<td><b>' + esc(x.username) + '</b></td>' +
              '<td><span class="tag ' + esc(x.mode) + '">' + esc(x.mode_name) + '</span></td>' +
              '<td>' + (x.enabled ? '<span class="tag ok">运行中</span>' : '<span class="tag">已关闭</span>') + '</td>' +
              '<td>' + x.rules + '</td>' +
              '<td>' + x.count + '</td>' +
              '<td class="mono">' + esc(x.last_issue || '—') + '</td>' +
              '<td>' + (x.enabled ? '<button class="btn sm danger" data-stop-rep="' + esc(x.username) + '" data-mode="' + esc(x.mode) + '">强制停止</button>' : '—') + '</td>' +
            '</tr>';
          }).join('') + '</tbody></table>';
        document.querySelectorAll('button[data-stop-rep]').forEach(function (b) {
          b.onclick = function () {
            api('/report/stop', { method: 'POST', body: { user: b.dataset.stopRep, mode: b.dataset.mode } })
              .then(function (res) { toast(res.msg); load(); });
          };
        });
      });
    }

    document.getElementById('lv-ref').onclick = load;
    document.getElementById('lv-mode').onchange = load;
    load();
  }

  /* ==================== 5. 站点配置与维护 ==================== */
  function viewSite(el) {
    el.innerHTML =
      '<div class="topbar"><h2>站点配置与维护模式</h2></div>' +
      '<div class="card"><div class="card-bd" id="st-body">加载中…</div></div>' +
      '<div class="card"><div class="card-hd"><h3>Telegram API 凭证配置（用于发送验证码与 TG 登录）</h3><span id="tg-c-st" class="tag">检查中…</span></div>' +
        '<div class="card-bd" id="tg-c-body">加载中…</div></div>';
    api('/tg-creds').then(function (r) {
      var d = (r && r.data) || {};
      var st = document.getElementById('tg-c-st');
      if (st) {
        st.className = 'tag ' + (d.configured ? 'ok' : 'bad');
        st.textContent = d.configured ? ('已配置（' + d.api_id + '）') : '未配置（无法发码）';
      }
      document.getElementById('tg-c-body').innerHTML =
        '<div class="row">' +
          '<div class="fg"><label>TG API_ID（数字，在 my.telegram.org 申请）</label><input class="inp mono" id="tg-aid" value="' + esc(d.api_id || '') + '" placeholder="例如 12345678"></div>' +
          '<div class="fg"><label>TG API_HASH（32 位十六进制）</label><input class="inp mono" id="tg-ahash" type="password" placeholder="' + esc(d.api_hash_masked ? ('当前已配置：' + d.api_hash_masked + '，重新填写可覆盖') : '输入 32 位 API_HASH') + '"></div>' +
        '</div>' +
        '<button class="btn primary" id="tg-c-save">保存 Telegram 凭证</button>';
      document.getElementById('tg-c-save').onclick = function () {
        api('/tg-creds', {
          method: 'POST',
          body: {
            api_id: document.getElementById('tg-aid').value.trim(),
            api_hash: document.getElementById('tg-ahash').value.trim(),
          },
        }).then(function (res) { toast(res.msg); if (res.code === 0) viewSite(el); });
      };
    });
    api('/site').then(function (r) {
      var d = r.data || {};
      document.getElementById('st-body').innerHTML =
        '<div class="row">' +
          '<div class="fg"><label>站点名称</label><input class="inp" id="s-name" value="' + esc(d.site_name || '') + '"></div>' +
          '<div class="fg"><label>副标题 / 标语</label><input class="inp" id="s-slogan" value="' + esc(d.slogan || '') + '"></div>' +
        '</div>' +
        '<div class="fg"><label>顶部公告提示条</label><input class="inp" id="s-top" value="' + esc(d.notice_top || '') + '"></div>' +
        '<div class="row" style="margin:12px 0">' +
          '<label><input type="checkbox" id="s-top-on"' + (d.notice_top_enabled ? ' checked' : '') + '> 显示顶部提示条</label>' +
          '<label><input type="checkbox" id="s-reg"' + (d.register_open !== false ? ' checked' : '') + '> 允许新用户注册</label>' +
          '<label><input type="checkbox" id="s-login"' + (d.login_open !== false ? ' checked' : '') + '> 允许登录</label>' +
          '<label><input type="checkbox" id="s-eng"' + (d.engine_enabled !== false ? ' checked' : '') + '> 允许启动引擎</label>' +
          '<label style="color:var(--bad);font-weight:700"><input type="checkbox" id="s-maint"' + (d.maintenance_mode ? ' checked' : '') + '> 开启维护模式（自动全停双彩种任务）</label>' +
        '</div>' +
        '<div class="fg"><label>维护提示文案</label><input class="inp" id="s-mmsg" value="' + esc(d.maintenance_msg || '') + '"></div>' +
        '<button class="btn primary" id="s-save">保存配置</button>';

      document.getElementById('s-save').onclick = function () {
        var maint = document.getElementById('s-maint').checked;
        if (maint && !d.maintenance_mode && !confirm('开启维护模式将立即停止全部用户在加拿大28和哈希28的所有引擎与自动任务，确认继续？')) return;
        api('/site/save', {
          method: 'POST',
          body: {
            site_name: document.getElementById('s-name').value.trim(),
            slogan: document.getElementById('s-slogan').value.trim(),
            notice_top: document.getElementById('s-top').value.trim(),
            notice_top_enabled: document.getElementById('s-top-on').checked,
            register_open: document.getElementById('s-reg').checked,
            login_open: document.getElementById('s-login').checked,
            engine_enabled: document.getElementById('s-eng').checked,
            maintenance_mode: maint,
            maintenance_msg: document.getElementById('s-mmsg').value.trim(),
          },
        }).then(function (res) { toast(res.msg); d.maintenance_mode = maint; });
      };
    });
  }

  /* ==================== 6. 安全防护与管理员 ==================== */
  function viewSecurity(el) {
    el.innerHTML =
      '<div class="topbar"><h2>可视化网站安全中心</h2>' +
        '<div class="topbar-actions">' +
          '<button class="btn" id="sec-ref">刷新大盘</button>' +
          '<button class="btn danger" id="sec-add-ban">+ 手动封禁 IP</button>' +
          '<button class="btn danger" id="sec-kick-all">一键全站踢线</button>' +
        '</div></div>' +
      '<div class="grid-4" id="sec-kpis"><div class="stat"><div class="stat-k">安全状态</div><div class="stat-v">加载中…</div></div></div>' +
      '<div class="card">' +
        '<div class="card-hd"><h3>🔒 阶梯处罚规则（已永久锁死不可更改）</h3><span class="tag bad">强制生效</span></div>' +
        '<div class="card-bd">' +
          '<div class="row" style="gap:8px;flex-wrap:wrap">' +
            '<span class="tag warn">触发条件：全站密码连续输错 3 次（10分钟窗口）</span>' +
            '<span class="tag">第 1 阶：封禁 15 分钟</span>' +
            '<span class="tag">第 2 阶：封禁 1 小时</span>' +
            '<span class="tag">第 3 阶：封禁 6 小时</span>' +
            '<span class="tag warn">第 4 阶：封禁 24 小时</span>' +
            '<span class="tag bad">第 5 阶+：永久封禁</span>' +
          '</div>' +
          '<div class="muted" style="font-size:12px;margin-top:8px">覆盖主站登录、修改密码、管理员后台登录全部入口；连续 7 天无新违规自动清零阶梯，管理员「解封并清零」可手动重置。</div>' +
        '</div>' +
      '</div>' +
      '<div class="grid-2">' +
        '<div class="card"><div class="card-hd"><h3>防爬虫 / 防扫描 / 频控策略</h3></div><div class="card-bd" id="sec-shield-cfg">加载中…</div></div>' +
        '<div class="card"><div class="card-hd"><h3>🔒 唯一管理员（单管理员已锁死）</h3><button class="btn sm primary" id="sec-chg-pwd">修改密码</button></div>' +
          '<div class="tbl-wrap" id="sec-adms"></div></div>' +
      '</div>' +
      '<div class="card">' +
        '<div class="card-hd"><h3>防篡改 · 核心文件完整性监控（SHA-256）</h3>' +
          '<div class="row" style="gap:6px">' +
            '<button class="btn sm primary" id="fim-check">立即巡检</button>' +
            '<button class="btn sm" id="fim-rebuild">更新合法基线</button>' +
          '</div></div>' +
        '<div class="tbl-wrap" id="sec-fim"></div>' +
      '</div>' +
      '<div class="card"><div class="card-hd"><h3>防爬虫 / 漏洞扫描实时拦截日志</h3></div><div class="tbl-wrap" id="sec-blocks"></div></div>' +
      '<div class="grid-2">' +
        '<div class="card"><div class="card-hd"><h3>IP 封禁列表</h3><button class="btn sm" id="sec-unban-tmp">清空临时封禁</button></div><div class="tbl-wrap" id="sec-bans"></div></div>' +
        '<div class="card"><div class="card-hd"><h3>在线后台会话</h3></div><div class="tbl-wrap" id="sec-sess"></div></div>' +
      '</div>' +
      '<div class="card"><div class="card-hd"><h3>最近操作审计</h3></div><div class="tbl-wrap" id="sec-audit"></div></div>';

    var KIND_LBL = {
      scraper_ua: '爬虫/脚本UA',
      scanner_trap: '敏感路径蜜罐',
      waf_payload: 'WAF 注入/XSS/穿越',
      cc_flood: '防 CC 高频限流',
      csrf_origin: '跨站 Origin 拦截',
      empty_ua: '空UA探测',
      honeypot_login: '登录蜜罐陷阱',
      honeypot_register: '注册蜜罐陷阱',
    };

    function renderFim(fim) {
      fim = fim || {};
      var items = fim.items || [];
      if (!items.length) { document.getElementById('sec-fim').innerHTML = '<div class="empty">暂无巡检数据</div>'; return; }
      document.getElementById('sec-fim').innerHTML =
        '<table><thead><tr><th>受保护文件</th><th>状态</th><th>基线指纹</th><th>当前指纹</th></tr></thead><tbody>' +
        items.map(function (it) {
          var stTag = it.status === 'ok' ? '<span class="tag ok">完好</span>' :
            (it.status === 'missing' ? '<span class="tag bad">⚠ 已缺失</span>' : '<span class="tag bad">⚠ 已篡改</span>');
          return '<tr><td class="mono">' + esc(it.file) + '</td><td>' + stTag + '</td>' +
            '<td class="mono muted">' + esc(it.expected) + '</td><td class="mono">' + esc(it.actual) + '</td></tr>';
        }).join('') + '</tbody></table>';
    }

    function load() {
      Promise.all([api('/security/shield'), api('/security/policy')]).then(function (arr) {
        var sh = (arr[0] && arr[0].data) || {};
        var polD = (arr[1] && arr[1].data) || {};
        var fim = sh.fim || {}, blk = sh.blocks || {}, cap = sh.captcha || {}, ips = sh.ip_stats || polD.stats || {};
        var cfg = sh.config || {}, p = polD.policy || {};

        var fimOk = fim.status === 'ok';
        document.getElementById('sec-kpis').innerHTML =
          '<div class="stat"><div class="stat-k">文件防篡改监控</div>' +
            '<div class="stat-v" style="color:' + (fimOk ? 'var(--ok)' : 'var(--bad)') + '">' + (fimOk ? '全部完好' : '发现篡改!') + '</div>' +
            '<div class="stat-sub">完好 ' + (fim.ok_count || 0) + '/' + (fim.total || 0) + ' · 篡改 ' + (fim.tampered_count || 0) + ' · 缺失 ' + (fim.missing_count || 0) + '</div></div>' +
          '<div class="stat"><div class="stat-k">防爬虫 / 扫描拦截</div>' +
            '<div class="stat-v">' + (blk.total || 0) + ' 次</div>' +
            '<div class="stat-sub">今日拦截 ' + (blk.today || 0) + ' 次</div></div>' +
          '<div class="stat"><div class="stat-k">封禁中 IP</div>' +
            '<div class="stat-v">' + (ips.total || 0) + '</div>' +
            '<div class="stat-sub">永久 ' + (ips.permanent || 0) + ' · 临时 ' + (ips.temporary || 0) + ' · 阶梯中 ' + (ips.strikes_active || 0) + '</div></div>' +
          '<div class="stat"><div class="stat-k">强人机验证（5位+IP绑定）</div>' +
            '<div class="stat-v">' + (cap.length || 5) + ' 位防OCR</div>' +
            '<div class="stat-sub">最小耗时 ' + (cap.min_solve_sec || 0.8) + 's · 含隐形蜜罐陷阱</div></div>';

        renderFim(fim);

        document.getElementById('sec-shield-cfg').innerHTML =
          '<div class="row" style="margin-bottom:10px;flex-wrap:wrap;gap:12px">' +
            '<label><input type="checkbox" id="sh-waf"' + (cfg.waf_payload !== false ? ' checked' : '') + '> WAF 注入/XSS/路径穿越拦截</label>' +
            '<label><input type="checkbox" id="sh-cc"' + (cfg.anti_cc !== false ? ' checked' : '') + '> 防 CC 高频洪水限流</label>' +
            '<label><input type="checkbox" id="sh-csrf"' + (cfg.csrf_origin === true ? ' checked' : '') + '> 跨站 Origin 写请求防护（仅直连单域名开启）</label>' +
            '<label><input type="checkbox" id="sh-scr"' + (cfg.anti_scraper !== false ? ' checked' : '') + '> 防爬虫 / 自动化 UA 拦截</label>' +
            '<label><input type="checkbox" id="sh-scn"' + (cfg.anti_scan !== false ? ' checked' : '') + '> 敏感路径扫描蜜罐</label>' +
            '<label><input type="checkbox" id="sh-ban"' + (cfg.auto_ban_scanner !== false ? ' checked' : '') + '> 命中攻击/蜜罐自动封禁 IP</label>' +
            '<label><input type="checkbox" id="sh-eua"' + (cfg.block_empty_ua !== false ? ' checked' : '') + '> 拦截空 UA 访问 API</label>' +
          '</div>' +
          '<div class="row">' +
            '<div class="fg"><label>每分钟请求频控上限</label><input class="inp" id="sp-rmax" type="number" min="20" value="' + esc(p.rate_max || 300) + '"></div>' +
            '<div class="fg"><label>5 分钟异常探测上限</label><input class="inp" id="sp-emax" type="number" min="10" value="' + esc(p.err_max || 60) + '"></div>' +
          '</div>' +
          '<div class="fg"><label>IP 白名单（逗号分隔，永不自动封禁）</label>' +
            '<input class="inp mono" id="sp-wl" placeholder="例如 1.2.3.4, 5.6.7.8" value="' + esc((p.whitelist || []).join(', ')) + '"></div>' +
          '<button class="btn primary" id="sp-save">保存防护配置</button>';

        document.getElementById('sp-save').onclick = function () {
          Promise.all([
            api('/security/shield', {
              method: 'POST',
              body: {
                waf_payload: document.getElementById('sh-waf').checked,
                anti_cc: document.getElementById('sh-cc').checked,
                csrf_origin: document.getElementById('sh-csrf').checked,
                anti_scraper: document.getElementById('sh-scr').checked,
                anti_scan: document.getElementById('sh-scn').checked,
                auto_ban_scanner: document.getElementById('sh-ban').checked,
                block_empty_ua: document.getElementById('sh-eua').checked,
              },
            }),
            api('/security/policy', {
              method: 'POST',
              body: {
                rate_max: Number(document.getElementById('sp-rmax').value || 300),
                err_max: Number(document.getElementById('sp-emax').value || 60),
                whitelist: document.getElementById('sp-wl').value,
              },
            }),
          ]).then(function () { toast('网站安全防护配置已保存'); load(); });
        };

        var evts = blk.recent || [];
        if (!evts.length) {
          document.getElementById('sec-blocks').innerHTML = '<div class="empty">暂无爬虫或扫描拦截记录</div>';
        } else {
          document.getElementById('sec-blocks').innerHTML =
            '<table><thead><tr><th>时间</th><th>IP</th><th>拦截类型</th><th>目标路径</th><th>详情</th></tr></thead><tbody>' +
            evts.slice(0, 30).map(function (ev) {
              return '<tr><td class="muted">' + fmtTime(ev.ts) + '</td><td class="mono">' + esc(ev.ip) + '</td>' +
                '<td><span class="tag bad">' + esc(KIND_LBL[ev.kind] || ev.kind) + '</span></td>' +
                '<td class="mono">' + esc(ev.path) + '</td><td class="muted">' + esc(ev.detail) + '</td></tr>';
            }).join('') + '</tbody></table>';
        }
      });

      api('/admins').then(function (r) {
        var list = r.data || [];
        document.getElementById('sec-adms').innerHTML =
          '<table><thead><tr><th>唯一账号</th><th>备注</th><th>登录次数</th><th>状态</th></tr></thead><tbody>' +
          list.map(function (a) {
            return '<tr><td><b>' + esc(a.username) + '</b> <span class="tag warn">唯一锁定</span></td>' +
              '<td class="muted">' + esc(a.note || '唯一最高管理员') + '</td>' +
              '<td>' + (a.login_count || 0) + '</td>' +
              '<td><span class="tag ok">正常</span></td></tr>';
          }).join('') + '</tbody></table>';
      });

      api('/adm-sessions').then(function (r) {
        var list = r.data || [];
        document.getElementById('sec-sess').innerHTML =
          '<table><thead><tr><th>账号</th><th>IP</th><th>登录时间</th><th>操作</th></tr></thead><tbody>' +
          list.map(function (s) {
            return '<tr><td>' + esc(s.username) + (s.current ? ' <span class="tag ok">本机</span>' : '') + '</td>' +
              '<td class="mono">' + esc(s.ip) + '</td><td class="muted">' + fmtTime(s.ts) + '</td>' +
              '<td>' + (s.current ? '—' : '<button class="btn sm danger" data-kick-sid="' + esc(s.id) + '">下线</button>') + '</td></tr>';
          }).join('') + '</tbody></table>';
        document.querySelectorAll('button[data-kick-sid]').forEach(function (b) {
          b.onclick = function () {
            api('/adm-sessions/kick', { method: 'POST', body: { id: b.dataset.kickSid } }).then(function (res) { toast(res.msg); load(); });
          };
        });
      });

      api('/ipban').then(function (r) {
        var list = r.data || [];
        if (!list.length) { document.getElementById('sec-bans').innerHTML = '<div class="empty">暂无封禁 IP</div>'; return; }
        document.getElementById('sec-bans').innerHTML =
          '<table><thead><tr><th>IP</th><th>阶梯</th><th>原因</th><th>解封时间</th><th>操作</th></tr></thead><tbody>' +
          list.map(function (b) {
            var ip = typeof b === 'string' ? b : (b.ip || '');
            var expTxt = b.permanent ? '<span class="tag bad">永久</span>' : esc(fmtTime(b.expires || b.until));
            var tierTxt = b.tier ? '<span class="tag warn">第 ' + b.tier + ' 阶</span>' : '<span class="muted">手动</span>';
            return '<tr><td class="mono">' + esc(ip) + '</td><td>' + tierTxt + '</td><td>' + esc(b.reason || '—') + '</td>' +
              '<td class="muted">' + expTxt + '</td>' +
              '<td><button class="btn sm ok" data-unban="' + esc(ip) + '">解封并清零</button></td></tr>';
          }).join('') + '</tbody></table>';
        document.querySelectorAll('button[data-unban]').forEach(function (b) {
          b.onclick = function () {
            api('/ipban', { method: 'DELETE', body: { ip: b.dataset.unban } }).then(function (res) { toast(res.msg); load(); });
          };
        });
      });

      api('/audit?limit=50').then(function (r) {
        var list = r.data || [];
        if (!list.length) { document.getElementById('sec-audit').innerHTML = '<div class="empty">暂无审计记录</div>'; return; }
        document.getElementById('sec-audit').innerHTML =
          '<table><thead><tr><th>时间</th><th>管理员</th><th>动作</th><th>详情</th><th>IP</th></tr></thead><tbody>' +
          list.map(function (a) {
            return '<tr><td class="muted">' + fmtTime(a.ts) + '</td><td>' + esc(a.who) + '</td>' +
              '<td><span class="tag">' + esc(a.what) + '</span></td><td>' + esc(a.detail) + '</td><td class="mono">' + esc(a.ip) + '</td></tr>';
          }).join('') + '</tbody></table>';
      });
    }

    document.getElementById('sec-ref').onclick = load;
    document.getElementById('fim-check').onclick = function () {
      api('/security/fim/check', { method: 'POST', body: {} }).then(function (res) {
        toast(res.msg);
        if (res.data) renderFim(res.data);
        load();
      });
    };
    document.getElementById('fim-rebuild').onclick = function () {
      if (!confirm('仅在您确认已完成合法源码更新后重建基线，确认继续？')) return;
      api('/security/fim/rebuild', { method: 'POST', body: {} }).then(function (res) { toast(res.msg); load(); });
    };
    document.getElementById('sec-chg-pwd').onclick = function () {
      openModal('修改唯一管理员（admin）密码',
        '<div class="fg"><label>新密码（至少 10 位）</label><input class="inp" id="na-p" type="password"></div>' +
        '<div class="fg"><label>备注（可选）</label><input class="inp" id="na-n" placeholder="例如 唯一最高管理员"></div>',
        function () {
          api('/adm-save', {
            method: 'POST',
            body: {
              username: 'admin',
              password: document.getElementById('na-p').value,
              note: document.getElementById('na-n').value.trim(),
            },
          }).then(function (res) { toast(res.msg); if (res.code === 0) { closeModal(); load(); } });
        });
    };
    document.getElementById('sec-kick-all').onclick = function () {
      if (!confirm('紧急操作：确认强制下线全站所有普通用户？')) return;
      api('/security/kick-all', { method: 'POST', body: {} }).then(function (res) { toast(res.msg); load(); });
    };
    document.getElementById('sec-unban-tmp').onclick = function () {
      if (!confirm('确认清空全部临时封禁 IP（保留永久封禁）？')) return;
      api('/security/unban-all', { method: 'POST', body: { include_permanent: false } }).then(function (res) { toast(res.msg); load(); });
    };
    document.getElementById('sec-add-ban').onclick = function () {
      openModal('手动封禁 IP',
        '<div class="fg"><label>IP 地址</label><input class="inp" id="nb-ip" placeholder="例如 1.2.3.4"></div>' +
        '<div class="fg"><label>时长（小时，填 0 表示永久封禁）</label><input class="inp" id="nb-h" type="number" min="0" value="24"></div>' +
        '<div class="fg"><label>原因</label><input class="inp" id="nb-r" value="恶意请求"></div>',
        function () {
          var hRaw = document.getElementById('nb-h').value.trim();
          api('/ipban', {
            method: 'POST',
            body: {
              ip: document.getElementById('nb-ip').value.trim(),
              hours: hRaw === '' ? 24 : Number(hRaw),
              reason: document.getElementById('nb-r').value.trim(),
            },
          }).then(function (res) { toast(res.msg); if (res.code === 0) { closeModal(); load(); } });
        });
    };
    load();
  }

  /* ==================== 8. 服务器监控与优化 ==================== */
  function fmtUptime(sec) {
    sec = Math.max(0, Math.floor(Number(sec) || 0));
    var d = Math.floor(sec / 86400);
    var h = Math.floor((sec % 86400) / 3600);
    var m = Math.floor((sec % 3600) / 60);
    if (d > 0) return d + '天 ' + h + '小时 ' + m + '分';
    if (h > 0) return h + '小时 ' + m + '分';
    return m + '分 ' + (sec % 60) + '秒';
  }

  function srvBarClass(pct) {
    pct = Number(pct) || 0;
    if (pct >= 85) return 'bad';
    if (pct >= 65) return 'warn';
    return 'ok';
  }

  function viewServer(el) {
    if (_srvTimer) { clearInterval(_srvTimer); _srvTimer = null; }
    el.innerHTML =
      '<div class="topbar"><h2>服务器监控与优化</h2>' +
        '<div class="topbar-actions">' +
          '<button class="btn" id="srv-ref">刷新</button>' +
          '<button class="btn primary" id="srv-opt-now">立即手动优化</button>' +
        '</div></div>' +
      '<div id="srv-body"><div class="card"><div class="card-bd muted">正在采集服务器指标…</div></div></div>';

    var cfgDirty = false;

    function renderData(d) {
      var cpu = d.cpu || {};
      var mem = d.mem || {};
      var disk = d.disk || {};
      var host = d.host || {};
      var adm = d.admin_proc || {};
      var apiP = d.api_proc || null;
      var caches = (apiP && apiP.caches) || {};
      var opt = (apiP && apiP.optimizer) || {};
      var hist = opt.history || [];

      var cpuPct = Number(cpu.total_pct || 0);
      var memPct = Number(mem.used_pct || 0);
      var diskPct = Number(disk.used_pct || 0);
      var stealPct = Number(cpu.steal_pct || 0);

      var stealBadge = stealPct >= 20
        ? ' <span class="badge warn">宿主机抢占 ' + stealPct + '%</span>'
        : (' · 抢占 ' + stealPct + '%');

      var nextTxt = (opt.enabled && opt.next_run_ts)
        ? ('下次自动优化：' + fmtTime(opt.next_run_ts))
        : (opt.enabled ? '等待下个周期' : '已关闭定期优化');

      var html =
        '<div class="grid-4">' +
          '<div class="stat">' +
            '<div class="stat-k">CPU 占用（' + esc(cpu.cores || 1) + ' 核）</div>' +
            '<div class="stat-v">' + cpuPct.toFixed(1) + '%</div>' +
            '<div class="srv-bar"><div class="srv-bar__fill ' + srvBarClass(cpuPct) + '" style="width:' + Math.min(100, cpuPct) + '%"></div></div>' +
            '<div class="stat-sub">用户 ' + (cpu.user_pct || 0) + '% · 系统 ' + (cpu.sys_pct || 0) + '%' + stealBadge + '</div>' +
            '<div class="stat-sub">负载：' + (cpu.load1 || 0) + ' / ' + (cpu.load5 || 0) + ' / ' + (cpu.load15 || 0) + '</div>' +
          '</div>' +
          '<div class="stat">' +
            '<div class="stat-k">内存占用</div>' +
            '<div class="stat-v">' + memPct.toFixed(1) + '%</div>' +
            '<div class="srv-bar"><div class="srv-bar__fill ' + srvBarClass(memPct) + '" style="width:' + Math.min(100, memPct) + '%"></div></div>' +
            '<div class="stat-sub">已用 ' + (mem.used_mb || 0) + ' / ' + (mem.total_mb || 0) + ' MB</div>' +
            '<div class="stat-sub">可用 ' + (mem.avail_mb || 0) + ' MB · 缓存 ' + (mem.cached_mb || 0) + ' MB</div>' +
          '</div>' +
          '<div class="stat">' +
            '<div class="stat-k">磁盘空间（/）</div>' +
            '<div class="stat-v">' + diskPct.toFixed(1) + '%</div>' +
            '<div class="srv-bar"><div class="srv-bar__fill ' + srvBarClass(diskPct) + '" style="width:' + Math.min(100, diskPct) + '%"></div></div>' +
            '<div class="stat-sub">已用 ' + (disk.used_gb || 0) + ' / ' + (disk.total_gb || 0) + ' GB</div>' +
            '<div class="stat-sub">剩余 ' + (disk.free_gb || 0) + ' GB</div>' +
          '</div>' +
          '<div class="stat">' +
            '<div class="stat-k">主服务状态（n28-api）</div>' +
            '<div class="stat-v">' + (d.api_online ? '<span style="color:var(--ok)">在线</span>' : '<span style="color:var(--bad)">离线</span>') + '</div>' +
            '<div class="stat-sub">' + (apiP
              ? ('内存 ' + apiP.rss_mb + ' MB · ' + apiP.threads + ' 线程 · FD ' + apiP.fds)
              : esc(d.api_error || '无法连接主服务')) + '</div>' +
            '<div class="stat-sub">' + (apiP
              ? ('运行 ' + fmtUptime(apiP.uptime_sec) + ' · TG连接 ' + (caches.tg_workers || 0))
              : '请检查 n28-api 服务') + '</div>' +
          '</div>' +
        '</div>' +

        '<div class="grid-2">' +
          '<div class="card">' +
            '<div class="card-hd"><h3>定期自动优化 & 手动优化</h3><span class="badge ' + (opt.enabled ? 'ok' : 'muted') + '">' + (opt.enabled ? '自动优化已开启' : '自动优化已关闭') + '</span></div>' +
            '<div class="card-bd">' +
              '<div class="srv-opt-row">' +
                '<label class="srv-chk"><input type="checkbox" id="srv-opt-en"' + (opt.enabled ? ' checked' : '') + '> <span>开启定期自动优化（自动 GC、裁剪大缓存、回收空闲 TG 连接、清理过期临时文件并归还 OS 内存）</span></label>' +
              '</div>' +
              '<div class="srv-opt-row">' +
                '<span class="muted">优化周期：</span>' +
                '<select class="inp" id="srv-opt-iv" style="width:auto;min-width:130px">' +
                  [15, 30, 60, 120, 360].map(function (m) {
                    var lb = m < 60 ? ('每 ' + m + ' 分钟') : ('每 ' + (m / 60) + ' 小时');
                    return '<option value="' + m + '"' + (Number(opt.interval_min || 30) === m ? ' selected' : '') + '>' + lb + '</option>';
                  }).join('') +
                '</select>' +
                '<button class="btn primary" id="srv-opt-save">保存定期设置</button>' +
              '</div>' +
              '<div class="muted" style="font-size:12px;margin:8px 0 12px">' + esc(nextTxt) + '</div>' +
              '<div class="topbar-actions">' +
                '<button class="btn primary" id="srv-opt-light">快速手动优化</button>' +
                '<button class="btn warn" id="srv-opt-deep">深度优化（含清理算法LRU与空闲TG连接）</button>' +
              '</div>' +
            '</div>' +
          '</div>' +

          '<div class="card">' +
            '<div class="card-hd"><h3>系统与运行明细</h3><span class="muted" style="font-size:12px">' + esc(host.hostname || '') + '</span></div>' +
            '<div class="card-bd">' +
              '<div class="srv-kv"><span>系统运行时长</span><b>' + esc(fmtUptime(host.uptime_sec)) + '</b></div>' +
              '<div class="srv-kv"><span>内核 / Python</span><b>' + esc((host.kernel || '-') + ' / ' + (host.python || '-')) + '</b></div>' +
              '<div class="srv-kv"><span>主服务进程 (n28-api)</span><b>' + (apiP ? ('PID ' + apiP.pid + ' · ' + apiP.rss_mb + ' MB · ' + apiP.threads + ' 线程') : '离线') + '</b></div>' +
              '<div class="srv-kv"><span>后台进程 (n28-admin)</span><b>PID ' + esc(adm.pid || '-') + ' · ' + esc(adm.rss_mb || 0) + ' MB · ' + esc(adm.threads || 0) + ' 线程 · 运行 ' + esc(fmtUptime(adm.uptime_sec)) + '</b></div>' +
              '<div class="srv-kv"><span>内存缓存占用</span><b>标志 ' + esc(caches.flag_cache || 0) + ' · 快照 ' + esc(caches.perf_rows || 0) + ' · 赔率 ' + esc(caches.odds_cache || 0) + ' · LRU ' + esc((caches.muhai_cache || 0) + (caches.groups_cache || 0)) + '</b></div>' +
              '<div class="srv-kv"><span>活跃 TG Worker / FD</span><b>' + esc(caches.tg_workers || 0) + ' 个连接 / ' + esc((apiP && apiP.fds) || 0) + ' FDs</b></div>' +
            '</div>' +
          '</div>' +
        '</div>' +

        '<div class="card">' +
          '<div class="card-hd"><h3>最近优化记录</h3><span class="muted" style="font-size:12px">每 10 秒自动刷新指标</span></div>' +
          '<div class="card-bd tbl-wrap">' +
            '<table><thead><tr><th>时间</th><th>方式</th><th>内存变化</th><th>回收详情</th><th>耗时</th><th>摘要</th></tr></thead><tbody>' +
            (hist.length ? hist.map(function (h) {
              var trTxt = h.trigger === 'auto' ? '<span class="badge ok">定期自动</span>' : '<span class="badge">手动触发</span>';
              if (h.deep) trTxt += ' <span class="badge warn">深度</span>';
              var freed = Number(h.freed_mb || 0);
              var memTxt = (h.rss_before_mb || 0) + ' → ' + (h.rss_after_mb || 0) + ' MB' +
                (freed > 0 ? (' <span style="color:var(--ok)">(-' + freed.toFixed(1) + ' MB)</span>') : '');
              return '<tr>' +
                '<td>' + fmtTime(h.ts) + '</td>' +
                '<td>' + trTxt + '</td>' +
                '<td>' + memTxt + '</td>' +
                '<td>TG:' + (h.reaped_tg || 0) + ' / 缓存:' + (h.trimmed_caches || 0) + ' / GC:' + (h.gc_collected || 0) + '</td>' +
                '<td>' + (h.cost_ms || 0) + ' ms</td>' +
                '<td>' + esc(h.summary || '-') + '</td>' +
              '</tr>';
            }).join('') : '<tr><td colspan="6" class="muted">暂无优化记录，点击上方「立即手动优化」可立即执行一次。</td></tr>') +
            '</tbody></table>' +
          '</div>' +
        '</div>';

      var body = document.getElementById('srv-body');
      if (!body) return;
      body.innerHTML = html;

      var enEl = document.getElementById('srv-opt-en');
      var ivEl = document.getElementById('srv-opt-iv');
      if (enEl) enEl.onchange = function () { cfgDirty = true; };
      if (ivEl) ivEl.onchange = function () { cfgDirty = true; };

      var saveBtn = document.getElementById('srv-opt-save');
      if (saveBtn) {
        saveBtn.onclick = function () {
          saveBtn.disabled = true;
          api('/server/optimize/config', {
            method: 'POST',
            body: {
              enabled: !!(enEl && enEl.checked),
              interval_min: Number((ivEl && ivEl.value) || 30),
            },
          }).then(function (r) {
            saveBtn.disabled = false;
            cfgDirty = false;
            toast(r.msg || '已保存');
            if (r.code === 0) load(true);
          }).catch(function () { saveBtn.disabled = false; });
        };
      }

      var bLight = document.getElementById('srv-opt-light');
      var bDeep = document.getElementById('srv-opt-deep');
      if (bLight) bLight.onclick = function () { runManualOpt(false, bLight); };
      if (bDeep) bDeep.onclick = function () {
        if (!confirm('深度优化会清理算法 LRU 缓存并强制回收空闲 TG 连接（不影响正在下注的账号），确认继续？')) return;
        runManualOpt(true, bDeep);
      };
    }

    function runManualOpt(deep, btn) {
      var orig = btn ? btn.textContent : '';
      if (btn) { btn.disabled = true; btn.textContent = '优化中…'; }
      api('/server/optimize', {
        method: 'POST',
        body: { deep: !!deep, force_reap: !!deep },
      }).then(function (r) {
        if (btn) { btn.disabled = false; btn.textContent = orig; }
        toast(r.msg || (r.code === 0 ? '优化完成' : '优化失败'));
        if (r.code === 0 && r.data && r.data.server) {
          renderData(r.data.server);
        } else {
          load(true);
        }
      }).catch(function () {
        if (btn) { btn.disabled = false; btn.textContent = orig; }
      });
    }

    function load(force) {
      if (cfgDirty && !force) return;
      api('/server/info').then(function (r) {
        if (STATE.tab !== 'server') return;
        if (r.code !== 0 || !r.data) {
          var b = document.getElementById('srv-body');
          if (b) b.innerHTML = '<div class="card"><div class="card-bd muted">' + esc(r.msg || '获取服务器信息失败') + '</div></div>';
          return;
        }
        renderData(r.data);
      });
    }

    document.getElementById('srv-ref').onclick = function () { cfgDirty = false; load(true); };
    document.getElementById('srv-opt-now').onclick = function () { runManualOpt(false, this); };
    load(true);
    _srvTimer = setInterval(function () {
      if (STATE.tab !== 'server') {
        clearInterval(_srvTimer); _srvTimer = null; return;
      }
      load(false);
    }, 10000);
  }

  /* ==================== 启动入口 ==================== */
  if (!getTk()) {
    renderLogin();
  } else {
    api('/me').then(function (r) {
      if (r.code === 0 && r.data) {
        STATE.user = r.data.username;
        renderShell();
      } else {
        renderLogin();
      }
    }).catch(function () { renderLogin(); });
  }
})();
