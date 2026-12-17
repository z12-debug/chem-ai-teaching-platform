/* ChemAI F2 MVP 前端：全部数据来自真实 HTTP 接口，不再有前端假数据 */
const S = { token: null, role: null, user: null, tab: null, cache: {}, replan: null, log: [],
  exam: null, chat: [], sessionId: null, trace: [],
  renderSeq: 0, sendingAgent: false, agentAbort: null, pending: {} };   // exam = { pid, paper, answers:{} }
const API = '';
/* 管理员独占入口：与后端 perms.ADMIN_TABS 对应。前端隐藏 + 后端 403 双重约束。 */
const ADMIN_TABS = ['chain', 'ops', 'test'];
/* 知识点掌握度档位：与后端 service.class_diagnosis 的 buckets 键一致。
   用下标做 hash 路由（#/kp/1），避开 < > % 等字符直接进 URL。 */
const KP_BUCKETS = ['<40%', '40-60%', '60-80%', '>=80%'];
const NAVS = {
  admin: [['dash', '工作台'], ['work', '组卷工作台'], ['grade', '批改'], ['class', '班级诊断'], ['struct', '结构化诊断'], ['agent', 'AI 助教'], ['rank', '班级排名'], ['chain', '链路自检'], ['ops', '测评与护栏'], ['test', '接口越权测试']],
  teacher: [['dash', '工作台'], ['home', '学生主页'], ['work', '组卷工作台'], ['grade', '批改'], ['class', '班级诊断'], ['struct', '结构化诊断'], ['agent', 'AI 助教'], ['rank', '班级排名']],
  tutor: [['mystu', '我的学生'], ['home', '学生主页'], ['stu', '学生诊断'], ['agent', 'AI 助教'], ['review', '复习队列']],
  student: [['home', '我的主页'], ['exam', '我的试卷'], ['wrong', '错题本'], ['agent', 'AI 助教'], ['review', '今日复习']],
  parent: [['home', '孩子主页'], ['cards', '学情三卡'], ['agent', 'AI 助教']]
};
/* 登录页身份卡：landing 是该角色登录后的落地主页 */
const SESSION_KEY = 'chemai_session';
const ROLE_CARDS = [
  { role: 'admin', icon: '管', name: '系统管理员', label: '管理员', org: '平台运维 · 全量权限', landing: 'dash',
    desc: '系统级能力：链路自检、测评与护栏、接口越权测试。其他角色不可见。' },
  { role: 'teacher', icon: '师', name: '王丽华', label: '老师', org: '高三 2 班 · 化学', landing: 'dash',
    desc: '班级学情总览、组卷批改、诊断排名。敏感操作需审批。' },
  { role: 'tutor', icon: '辅', name: '李强', label: '辅导老师', org: '课后辅导 · 带 6 名学生', landing: 'mystu',
    desc: '只看所带学生的诊断与复习队列，看不到班级排名。' },
  { role: 'student', icon: '生', name: '张小明', label: '学生', org: '高三 2 班', landing: 'home',
    desc: '我的主页、独立作答、错题本与今日复习。仅自己的数据。' },
  { role: 'parent', icon: '家', name: '张女士', label: '家长', org: '张小明的母亲', landing: 'home',
    desc: '孩子的学习情况、个性化方案与学情三卡。不含原始作答与排名。' }
];

/* 角色 × 入口校验：非管理员即使改 sessionStorage / 直接调 go() 也进不去 */
function canEnter(role, tab) {
  if (!NAVS[role] || !tab) return false;
  if (ADMIN_TABS.includes(tab) && role !== 'admin') return false;
  return NAVS[role].some(n => n[0] === tab);
}
function denyAdminTab() {
  toast(false, '无权访问', '链路自检、测评与护栏、接口越权测试仅管理员可见',
        '前端拦截 + 后端 scope=[admin]');
}

/* ---------------- 登录态：sessionStorage 持久化 ---------------- */
function loadSession() {
  try {
    const d = JSON.parse(sessionStorage.getItem(SESSION_KEY) || 'null');
    if (d && d.token && d.role && ROLE_CARDS.some(c => c.role === d.role)) {
      S.token = d.token; S.role = d.role; S.user = d.user;
      S.tab = canEnter(d.role, d.tab) ? d.tab : ROLE_CARDS.find(c => c.role === d.role).landing;
      // 刷新不丢会话：对话内容与 sessionId 跟着登录态一起存，刷新后接着上一轮继续问。
      // 刷新瞬间还停在"发送中"的那条，无法确认是否已送达 —— 标成"发送中断"给重试，不假装成功也不假装失败。
      S.sessionId = d.sessionId || null;
      S.chat = (Array.isArray(d.chat) ? d.chat : []).filter(Boolean)
        .map(m => (m.state === 'sending' ? Object.assign({}, m, { state: 'lost' }) : m));
      S.trace = Array.isArray(d.trace) ? d.trace : [];
      S.planApproval = d.planApproval || null;
      return true;
    }
  } catch (e) { /* 坏数据直接回登录页 */ }
  return false;
}
function saveSession() {
  try {
    sessionStorage.setItem(SESSION_KEY, JSON.stringify({
      token: S.token, role: S.role, user: S.user, tab: S.tab,
      sessionId: S.sessionId, chat: S.chat.slice(-20), trace: S.trace.slice(-20),
      planApproval: S.planApproval
    }));
  } catch (e) { /* 超出配额就放弃持久化：不影响当前会话，只是刷新后要靠服务端重建 */ }
}
function clearSession() {
  try { sessionStorage.removeItem(SESSION_KEY); } catch (e) {}
  if (S.agentAbort) { try { S.agentAbort.abort(); } catch (e) {} S.agentAbort = null; }  // 退出时中断进行中的对话
  S.token = null; S.role = null; S.user = null; S.tab = null;
  S.cache = {}; S.exam = null; S.chat = []; S.trace = []; S.sessionId = null; S.planApproval = null;
}
function renderLoginCards() {
  el('loginCards').innerHTML = ROLE_CARDS.map(c =>
    `<button class="login-card" data-act="login" data-role="${escA(c.role)}">
       <div class="ic">${esc(c.icon)}</div>
       <div class="nm">${esc(c.name)}<span class="lb">${esc(c.label)}</span></div>
       <div class="org">${esc(c.org)}</div>
       <div class="desc">${esc(c.desc)}</div>
       <div class="enter">进入主页 →</div>
     </button>`).join('');
}

function el(id) { return document.getElementById(id); }
/* 三种语境分开转义：HTML 文本用 esc；HTML 属性（含单引号属性）用 escA。
   已彻底移除内联 onclick，不再需要 JS 字符串语境的转义。 */
function esc(s) { return String(s == null ? '' : s).replace(/[&<>"]/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c])); }
function escA(s) { return esc(s).replace(/'/g, '&#39;'); }

/* 写操作走真实审批：申请审批单 → 审批 → 带审批单号重放。
   X-Confirm: 1 已不再被服务端接受，避免前端伪造确认。 */
/* 越权测试页故意要打出 401/403：这期间不能因为 401 就把管理员踢回登录页。
   用全局开关而不是给每个 runner 都传 silent，避免漏改。 */
let SUPPRESS_LOGOUT = false;
async function api(path, opt = {}) {
  const headers = { 'Content-Type': 'application/json' };
  const tk = Object.prototype.hasOwnProperty.call(opt, 'token') ? opt.token : S.token;
  if (tk) headers['Authorization'] = 'Bearer ' + tk;
  const method = opt.method || 'GET';
  const payload = opt.body ? JSON.stringify(opt.body) : undefined;
  // 没有超时的 fetch 会一直等：后端卡住时用户只能刷新页面，还会把"卡住"当成"发送失败"。
  // 默认 45 秒够所有确定性接口用完；长任务（AI 对话）由调用方显式放宽或传入 signal 以便取消。
  const timeout = opt.timeout === undefined ? 45000 : opt.timeout;
  const ctl = opt.signal ? null : (typeof AbortController === 'function' ? new AbortController() : null);
  const signal = opt.signal || (ctl && ctl.signal);
  const send = async (h) => {
    let res;
    // 超时只覆盖单次 HTTP 往返：409 审批后重发时各自重新计时，不会被上一次的计时误杀
    const timer = timeout ? setTimeout(() => { if (ctl) ctl.abort(); }, timeout) : null;
    try {
      res = await fetch(API + path, { method, headers: h, body: payload, signal });
    } catch (e) {
      const aborted = !!(e && e.name === 'AbortError');
      // 用户主动取消与超时都表现为 AbortError，靠有没有外部 signal 区分
      const code = aborted ? (opt.signal ? 'E_ABORT' : 'E_TIMEOUT') : 'E_NETWORK';
      const msg = aborted
        ? (opt.signal ? '请求已取消' : '请求超时（' + Math.round(timeout / 1000) + ' 秒无响应）')
        : '无法连接服务，请检查服务是否已启动';
      return { status: 0, ok: false, aborted, error: { code, message: msg },
               data: { error: { code, message: msg } } };
    } finally {
      if (timer) clearTimeout(timer);
    }
    let data = null;
    try { data = await res.json(); } catch (e) { data = null; }
    return { status: res.status, ok: res.ok, data };
  };
  let r = await send(headers);
  // token 过期 / 服务重启换密钥：自动登出回到登录页
  if (r.status === 401 && !opt.silent && !SUPPRESS_LOGOUT) {
    clearSession();
    document.body.classList.remove('logged-in');
    renderLoginCards();
    toast(false, '登录已失效', 'token 已过期或服务重启，请重新选择身份', 'HTTP 401');
    return r;
  }
  if (opt.confirm && r.status === 409) {
    const rule = String((r.data && r.data.error && r.data.error.rule) || '');
    const m = rule.match(/approval_id=([A-Za-z0-9_-]+)/);
    if (m) {
      const aid = m[1];
      // 审批不再静默通过：必须由用户显式确认，避免"点一下就自动批"让审批门形同虚设。
      const approved = await confirmApproval(aid, opt.confirmLabel);
      if (!approved) {
        r.approval_pending = aid;
        r.approval_message = '已生成审批单 ' + aid + '，可在工作台「待审批」中处理后重试';
        return r;
      }
      const ap = await fetch(API + '/api/approvals/' + encodeURIComponent(aid) + '/approve', {
        method: 'POST', headers: { 'Content-Type': 'application/json', 'Authorization': 'Bearer ' + (tk || '') }, body: '{}'
      });
      if (ap.ok) {
        const h2 = Object.assign({}, headers, { 'X-Confirm': aid });
        r = await send(h2);
      } else {
        r.approval_pending = aid;   // 需他人审批：留给审批面板，不伪造通过
        r.approval_message = '该操作需教师/管理员审批，审批单 ' + aid;
      }
    }
  }
  return r;
}

/* 显式审批确认弹层：返回 Promise<boolean>，替代原来的静默自动批准。 */
function confirmApproval(aid, label) {
  return new Promise(resolve => {
    const wrap = document.createElement('div');
    wrap.className = 'overlay';
    wrap.style.display = 'flex';
    wrap.innerHTML = `<div class="modal" style="max-width:420px">
      <h3>写操作审批</h3>
      <p style="color:var(--muted,#aaa);line-height:1.7">
        ${label ? `<b>${esc(label)}</b> 属于写操作；` : '该写操作'}已生成审批单 <code>${esc(aid)}</code>。<br>
        请确认由当前登录身份批准并执行；如需他人审批，请点「取消」后在审批面板处理。
      </p>
      <div class="acts">
        <button class="btn ghost" data-cf="no">取消</button>
        <button class="btn" data-cf="yes">批准并执行</button>
      </div>
    </div>`;
    const done = v => { wrap.remove(); resolve(v); };
    wrap.addEventListener('click', e => {
      const b = e.target.closest('[data-cf]');
      if (b) return done(b.dataset.cf === 'yes');
      if (e.target === wrap) done(false);
    });
    document.body.appendChild(wrap);
  });
}

function toast(ok, title, msg, rule) {
  const d = document.createElement('div');
  d.className = 'toast' + (ok ? ' ok' : '');
  // 统一在 toast 内部转义：调用方一律传纯文本，避免某些调用把服务端字段直接拼进 innerHTML。
  d.innerHTML = `<div class="t1">${ok ? '✓ ' : '⛔ '}${esc(title)}</div><div class="t2">${esc(msg)}</div>` + (rule ? `<div class="t3">${esc(rule)}</div>` : '');
  const wrap = el('toasts');
  while (wrap.children.length >= 3) wrap.removeChild(wrap.firstChild);
  wrap.appendChild(d);
  setTimeout(() => { d.style.transition = '.25s'; d.style.opacity = '0'; setTimeout(() => d.remove(), 260); }, 4000);
}

/* ---------------- 登录 / 退出 ---------------- */
function applyLogin(role, data) {
  S.token = data.token; S.role = role; S.user = data.user;
  const card = ROLE_CARDS.find(c => c.role === role);
  S.tab = card ? card.landing : NAVS[role][0][0];   // 各角色落到各自主页
  S.cache = {}; S.exam = null; S.chat = []; S.trace = []; S.sessionId = null;
  if (role !== 'student') location.hash = '';
  saveSession();
  document.body.classList.add('logged-in');
  el('forgotWrap').hidden = true;
  el('loginErr').textContent = '';
  el('toasts').innerHTML = '';
  toast(true, '已登录', `${data.user.name} · ${data.user.label}`, '进入「' + (NAVS[role].find(n => n[0] === S.tab) || [, S.tab])[1] + '」');
  render();
}

async function login(role) {
  // 身份卡一键登录：用演示账号密码走服务端正式校验（不再依赖已关闭的 role 直登后门）。
  const r = await api('/api/auth/login', { method: 'POST', body: { account: role, password: '123456' } });
  if (!r.ok) return toast(false, '登录失败', (r.data && r.data.error ? r.data.error.message : r.status));
  applyLogin(r.data.role, r.data);
}

async function loginForm() {
  const account = (el('loginAccount').value || '').trim();
  const password = el('loginPwd').value || '';
  const errBox = el('loginErr');
  errBox.textContent = '';
  if (!account || !password) { errBox.textContent = '请输入账号和密码'; return; }
  const r = await api('/api/auth/login', { method: 'POST', body: { account, password }, silent: true });
  if (!r.ok) {
    // textContent / toast 都自己会转义，这里保留原文，避免出现 &lt; 之类的双重转义
    const msg = (r.data && r.data.error && r.data.error.message) || '登录失败';
    errBox.textContent = msg;
    toast(false, '登录失败', msg, 'HTTP ' + r.status);
    return;
  }
  applyLogin(r.data.role, r.data);
}

function logout() {
  // 通知服务端撤销当前 token（nonce 拉黑），使旧 token 立即失效，不止清前端缓存。
  const tk = S.token;
  if (tk) fetch(API + '/api/auth/logout', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', 'Authorization': 'Bearer ' + tk },
    body: '{}'
  }).catch(() => {});
  clearSession();
  document.body.classList.remove('logged-in');
  location.hash = '';
  renderLoginCards();
  el('toasts').innerHTML = '';
  toast(true, '已退出', '登录态已清除，请重新选择身份', 'sessionStorage cleared');
}

function relogin() {
  logout();
  el('loginAccount').value = ''; el('loginPwd').value = '';
  el('loginErr').textContent = '';
  setTimeout(() => el('loginAccount').focus(), 60);
}

function forgotOpen() { el('forgotWrap').hidden = false; }
function forgotClose() { el('forgotWrap').hidden = true; }
function forgotFill(account) {
  el('loginAccount').value = account; el('loginPwd').value = '123456';
  el('loginErr').textContent = '';
  forgotClose();
  el('loginPwd').focus();
}

/* ---------------- 骨架 ---------------- */
async function render() {
  const mySeq = ++S.renderSeq;   // 旧页面请求返回时若序号已变，不再写覆盖
  if (!S.role) {                 // 未登录：只显示登录页
    document.body.classList.remove('logged-in');
    renderLoginCards();
    return;
  }
  document.body.classList.add('logged-in');
  // 二次拦截：会话被手工篡改、或 hash 直接跳到管理员入口时，退回本角色落地页
  if (!canEnter(S.role, S.tab)) {
    if (ADMIN_TABS.includes(S.tab)) denyAdminTab();
    S.tab = ROLE_CARDS.find(c => c.role === S.role).landing;
    saveSession();
  }
  el('who').innerHTML = S.user ? `当前登录：<b>${esc(S.user.name)}</b> · ${esc(S.user.label)} · ${esc(S.user.org)}` : '未登录';
  // 顶栏不再提供「一键换身份」：换人只能「重新登录」或「退出」，避免免密切到别的角色
  el('nav').innerHTML = NAVS[S.role].map(([k, l]) => `<button class="nav-item ${S.tab === k ? 'on' : ''}" data-act="go" data-tab="${escA(k)}">${l}</button>`).join('');
  const examPid = S.role === 'student' ? parseExamHash() : null;
  if (examPid) {
    S.tab = 'exam';
    el('nav').innerHTML = NAVS[S.role].map(([k, l]) => `<button class="nav-item ${k === 'exam' ? 'on' : ''}" data-act="go" data-tab="${escA(k)}">${l}</button>`).join('');
    el('app').innerHTML = '<div class="empty">正在载入试卷…</div>';
    await renderExamPage(examPid);
    return;
  }
  // 知识点档位清单子页（老师/管理员）：从班级诊断卡片点进来，高亮仍停在「班级诊断」
  const kpBucket = parseKpHash();
  if (kpBucket && (S.role === 'teacher' || S.role === 'admin')) {
    S.tab = 'class';
    el('nav').innerHTML = NAVS[S.role].map(([k, l]) => `<button class="nav-item ${k === 'class' ? 'on' : ''}" data-act="go" data-tab="${escA(k)}">${esc(l)}</button>`).join('');
    el('app').innerHTML = '<div class="empty">正在载入知识点清单…</div>';
    await VIEWS[S.role].kpdetail();
    return;
  }
  const fn = (VIEWS[S.role] || {})[S.tab];
  el('app').innerHTML = '<div class="empty">加载中…</div>';
  if (fn) {
    try { await fn(); }
    catch (e) {
      // 单个页面渲染异常不应整页白屏：给出可读错误，并仅在当前页未被切换时展示
      if (mySeq === S.renderSeq) {
        el('app').innerHTML = `<div class="card"><div class="empty">页面加载失败：${esc((e && e.message) || String(e))}</div>
          <div class="muted" style="font-size:12.5px;margin-top:8px">可刷新重试，或检查服务是否在运行</div></div>`;
      }
    }
  } else el('app').innerHTML = '<div class="empty">暂无此页</div>';
  if (mySeq !== S.renderSeq) return;   // 已经切到新页面，旧请求结果作废
  if (S.replan) el('app').insertAdjacentHTML('beforeend', replanOverlay());
}

function go(t) {
  if (!canEnter(S.role, t)) { if (ADMIN_TABS.includes(t)) denyAdminTab(); return; }
  // 从「知识点清单」等 hash 子页点导航离开时，清掉 hash，避免下次渲染又回到子页
  if (parseKpHash() && location.hash) { location.hash = ''; }
  S.tab = t; saveSession(); render();
}
function err(e) { return `<div class="card"><div class="empty">接口返回 ${e.status}：${esc(e.data && e.data.error ? e.data.error.message : '未知错误')}</div></div>`; }

/* ---------------- 教师 ---------------- */
const VIEWS = { admin: {}, teacher: {}, tutor: {}, student: {}, parent: {} };

/* ---------------- 学生主页：学习情况 + 个性化学习方案 ---------------- */
function homeSid() {
  if (S.role === 'student' || S.role === 'parent') return 'S-007';
  // 辅导老师只带 S-001~S-006，兜底到 S-007 会直接 403、整页只剩错误卡片
  if (S.role === 'tutor') return S.cache.homeSid || 'S-001';
  return S.cache.homeSid || 'S-007';
}

/* 学习情况」（同一份事实，按角色裁剪） */
function homeSituation(d) {
  const s = d.situation;
  const weak = (s.weak_kps || []).map(w => `<tr>
    <td>${esc(w.name)}</td>
    <td class="num">${(w.mastery * 100).toFixed(0)}%</td>
    <td class="mono muted">${esc((w.evidence || []).slice(0, 3).join(', ') || '—')}</td></tr>`).join('');
  const trend = (s.trend || []).map(x => (x * 100).toFixed(0) + '%').join(' → ');
  return `<div class="card"><h3>学习情况 · ${esc(d.student.name)} <span class="mono muted" style="font-size:12px">${esc(d.student_id)}</span></h3>
    <div class="sub">整体掌握度 ${(s.avg_mastery * 100).toFixed(0)}% · 近 4 次 ${s.trend_delta >= 0 ? '↑' : '↓'} ${Math.abs(s.trend_delta * 100).toFixed(0)} 个百分点</div>
    <div class="muted" style="font-size:12.5px">趋势：${esc(trend || '暂无')}</div>
    ${weak ? `<table style="margin-top:10px"><thead><tr><th>知识点</th><th style="width:100px">掌握度</th><th style="width:220px">证据题</th></tr></thead><tbody>${weak}</tbody></table>`
      : '<div class="empty">暂无足够数据</div>'}
    ${d.wrongs && d.wrongs.length ? `<hr><div class="muted" style="font-size:12.5px;margin-bottom:8px">最近错题（教师/辅导可见）</div>
      <table><thead><tr><th style="width:100px">题号</th><th>题干</th><th style="width:100px">错因</th></tr></thead><tbody>
      ${d.wrongs.slice(0, 6).map(w => `<tr><td class="mono">${esc(w.id)}</td><td>${esc(w.stem)}</td><td><span class="tag warn">${esc(w.error_type)}</span></td></tr>`).join('')}
      </tbody></table>` : ''}
  </div>`;
}

/* 个性化学习方案（含目标、行动依据、家长同步记录） */
function homePlan(d) {
  const p = d.plan;
  if (!p) return `<div class="card"><h3>个性化学习方案</h3>
    <div class="empty">还没有方案。老师可在 AI 助教里说「帮我找一下张小明，看看她最近的学习情况，给她出一个专门的个性化学习方案，布置一天的练习题并同步给家长」。</div></div>`;
  const goals = (p.goals || []).map(g => {
    const acts = (g.actions || []).map(a => {
      const TYPE_LABEL = { concept_review: '概念回看', variant_practice: '变式练习', spaced_review: '间隔复习' };
      const label = TYPE_LABEL[a.type] || a.type;
      const extra = a.type === 'variant_practice'
        ? ` · 安排 ${a.count} 题（${(a.questions || []).map(q => q.id).join(', ')}）`
        : (a.type === 'spaced_review' ? ` · 约 ${a.interval_days} 天后` : '');
      return `<li><b>${esc(label)}</b>${esc(extra)}<div class="muted" style="font-size:12px">依据：${esc(a.why)}</div></li>`;
    }).join('');
    return `<tr><td><b>${esc(g.kp)}</b></td><td class="num">${(g.current * 100).toFixed(0)}% → ${(g.target * 100).toFixed(0)}%</td>
      <td><ul style="margin:0;padding-left:18px">${acts}</ul></td></tr>`;
  }).join('');
  const daily = (p.daily && p.daily.items || []).map(i => `<tr>
    <td><span class="tag ${i.source === 'fsrs' ? 'info' : ''}">${i.source === 'fsrs' ? '到期复习' : '薄弱点专项'}</span></td>
    <td>${esc(i.kp)}</td><td class="num">${i.count}</td>
    <td class="mono muted">${esc((i.questions || []).map(q => q.id).join(', ') || '—')}</td>
    <td class="muted" style="font-size:12px">${esc(i.why)}</td></tr>`).join('');
  const sync = p.parent_sync || {};
  return `<div class="card"><h3>个性化学习方案 <span class="tag info">${esc(p.id || p.plan_id || '')}</span></h3>
    <div class="sub">生成于 ${esc(p.created_at)} · ${esc(p.created_by || '')} · 方案与主页读同一份落库数据</div>
    ${goals ? `<table><thead><tr><th>知识点</th><th style="width:130px">目标</th><th>行动与依据</th></tr></thead><tbody>${goals}</tbody></table>` : ''}
    <hr><h3>布置的一天练习 · ${esc((p.daily || {}).date || '')} <span class="tag">共 ${(p.daily || {}).total_questions || 0} 题</span></h3>
    ${daily ? `<table><thead><tr><th style="width:110px">来源</th><th>知识点</th><th style="width:70px">题数</th><th style="width:210px">题目</th><th>依据</th></tr></thead><tbody>${daily}</tbody></table>` : '<div class="empty">暂无练习安排</div>'}
    <hr><h3>家长同步</h3>
    <div class="note">${esc(sync.note || '')}</div>
    <div class="sub">同步时间 ${esc(sync.at || '—')} · ${sync.synced ? '<span class="tag ok">已同步</span>' : '<span class="tag warn">未同步</span>'}</div>
    ${d.parent_view ? `<div class="cards3" style="margin-top:10px">
      ${Object.entries(d.parent_view.cards).map(([k, c]) => `<div class="scard"><div class="h">${esc(c.label)}</div>
        <div class="big">${k === 'mastery' ? (c.value * 100).toFixed(0) + '<small style="font-size:14px">%</small>' : esc(c.value)}</div>
        <div class="desc">${esc(c.detail || '')}</div></div>`).join('')}
    </div><p style="text-indent:2em;line-height:1.9">${esc(d.parent_view.weekly)}</p>` : ''}
  </div>`;
}

async function renderHome() {
  const sid = homeSid();
  const r = await api('/api/home/student/' + sid);
  if (!r.ok) return el('app').innerHTML = err(r);
  const d = r.data;
  const picker = (S.role === 'teacher' || S.role === 'tutor') ? `<div class="card">
    <div class="row"><div class="col"><div class="muted" style="font-size:12.5px;margin-bottom:6px">选择学生（学号）</div>
      <input id="homesid" value="${esc(sid)}" style="padding:6px 10px;border:1px solid var(--line);border-radius:6px;width:130px">
      <button class="btn ghost sm" data-act="home-pick">查看主页</button></div>
    <div class="col"><div class="muted" style="font-size:12.5px;margin-bottom:6px">生成个性化方案</div>
      <button class="btn" data-act="build-plan" data-sid="${escA(sid)}">按当前学情生成方案（带确认门）</button></div></div></div>` : '';
  el('app').innerHTML = picker + homeSituation(d) + homePlan(d) +
    (d.history && d.history.length ? `<div class="card"><h3>方案历史（${d.history.length} 份）</h3>
      <table><thead><tr><th>方案ID</th><th>标题</th><th>生成者</th><th>时间</th></tr></thead><tbody>
      ${d.history.map(x => `<tr><td class="mono">${esc(x.id)}</td><td>${esc(x.title)}</td><td>${esc(x.created_by)}</td><td class="muted">${esc(x.created_at)}</td></tr>`).join('')}
      </tbody></table></div>` : '');
}

async function buildPlan(sid) {
  if (S.pending.buildPlan) return;
  S.pending.buildPlan = true;
  let r;
  try {
    r = await api('/api/plan/build', { method: 'POST', body: { student_id: sid }, confirm: true });
  } finally { S.pending.buildPlan = false; }
  if (!r.ok) return toast(false, `HTTP ${r.status}`, (r.data.error || {}).message, r.data.error.code || r.approval_message);
  toast(true, '已生成方案', r.data.plan_id, 'plan.build · confirmed');
  render();
}

VIEWS.teacher.home = VIEWS.tutor.home = VIEWS.student.home = VIEWS.parent.home = renderHome;

/* 教师工作台：登录后落地页。班级概览 + 待批改 + 薄弱知识点 + 快捷入口 */
VIEWS.teacher.dash = async function () {
  const [ov, dg, ap, pp] = await Promise.all([
    api('/api/charts/class-overview'), api('/api/diagnosis/class'),
    api('/api/approvals'), api('/api/papers')
  ]);
  if (!ov.ok) return el('app').innerHTML = err(ov);
  const o = ov.data, weak = dg.ok ? dg.data.weak_top3 : [], pending = ap.ok ? ap.data.items : [], papers = pp.ok ? pp.data.items : [];
  const subs = papers.length ? await api('/api/submissions?paper=' + encodeURIComponent(papers[0].id)) : null;
  const ungraded = subs && subs.ok ? subs.data.items.filter(s => !s.graded_at).length : 0;
  el('app').innerHTML = `
  <div class="card"><h3>工作台 · ${esc(S.user.name)} <span class="tag info">${esc(S.user.org)}</span></h3>
    <div class="sub">数据全部来自实时接口；敏感操作走审批单，不在前端伪造确认。</div>
    <div class="kpis">
      <div class="kpi"><div class="lab">已组试卷</div><div class="val">${o.exams}<small> 份</small></div></div>
      <div class="kpi"><div class="lab">需关注学生</div><div class="val">${o.focus}<small> 人</small></div></div>
      <div class="kpi"><div class="lab">学生人数</div><div class="val">${o.students}<small> 人</small></div></div>
      <div class="kpi"><div class="lab">已批改均分</div><div class="val">${o.avg_score}<small> 分</small></div></div>
      <div class="kpi"><div class="lab">待批改</div><div class="val">${ungraded}<small> 份</small></div></div>
      <div class="kpi"><div class="lab">待审批</div><div class="val">${pending.length}<small> 单</small></div></div>
    </div>
  </div>
  <div class="row">
    <div class="col"><div class="card"><h3>最薄弱知识点</h3>
      ${weak.length ? `<table><thead><tr><th>知识点</th><th style="width:90px">掌握度</th><th style="width:110px">低于60%人数</th></tr></thead><tbody>
        ${weak.map(w => `<tr><td>${esc(w.name)} <span class="muted" style="font-size:11px">${esc(w.chapter)}</span></td>
          <td class="num">${(w.mastery * 100).toFixed(0)}%</td><td class="num">${w.students_below_60}</td></tr>`).join('')}
      </tbody></table>` : '<div class="empty">暂无数据</div>'}
      <div style="margin-top:12px"><button class="btn ghost sm" data-act="go" data-tab="class">查看完整班级诊断 →</button></div>
    </div></div>
    <div class="col"><div class="card"><h3>快捷入口</h3>
      <div style="display:flex;gap:9px;flex-wrap:wrap">
        <button class="btn sm" data-act="go" data-tab="home">学生主页</button>
        <button class="btn ghost sm" data-act="go" data-tab="grade">批改作答</button>
        <button class="btn ghost sm" data-act="go" data-tab="work">组卷工作台</button>
        <button class="btn ghost sm" data-act="go" data-tab="agent">AI 助教</button>
        <button class="btn ghost sm" data-act="go" data-tab="rank">班级排名</button>
        ${S.role === 'admin' ? '<button class="btn ghost sm" data-act="go" data-tab="ops">评测与护栏</button>' : '<button class="btn ghost sm" data-act="go" data-tab="struct">结构化诊断</button>'}
      </div>
      <hr><div class="muted" style="font-size:12.5px">最近试卷</div>
      ${papers.length ? `<div style="font-size:13px;margin-top:6px">${papers.slice(0, 4).map(p => `<div>${esc(p.title)} <span class="mono muted">${esc(p.id)}</span></div>`).join('')}</div>` : '<div class="empty">暂无试卷</div>'}
    </div></div>
  </div>`;
};

VIEWS.teacher.work = async function () {
  const r = await api('/api/kp/tree');
  if (!r.ok) return el('app').innerHTML = err(r);
  const kps = r.data.items;
  el('app').innerHTML = `
  <div class="note">真实接口：<code>POST /api/papers</code>。首次返回 409 + 审批单号，教师审批后带 <code>X-Confirm: &lt;审批单号&gt;</code> 重放；<code>X-Confirm: 1</code> 已无效。</div>
  <div class="card"><h3>组卷</h3><div class="sub">50 个知识点，每个 5 道题。选 4 个知识点即可组 20 题。</div>
    <div class="row">
      <div class="col"><div class="muted" style="font-size:12.5px;margin-bottom:6px">选择知识点</div>
        <div class="kpbox">${kps.map(k => `<label><input type="checkbox" class="kpck" value="${k.id}" ${['KP-05', 'KP-07', 'KP-08', 'KP-31'].includes(k.id) ? 'checked' : ''}> ${esc(k.name)} <span class="muted" style="font-size:11px">·${esc(k.chapter)}</span></label>`).join('')}</div>
      </div>
      <div class="col"><div class="muted" style="font-size:12.5px;margin-bottom:6px">题量</div>
        <input id="pnum" type="number" value="20" min="5" max="40" style="width:90px;padding:6px 8px;border:1px solid var(--line);border-radius:6px">
        <div style="margin-top:12px"><button class="btn" data-act="create-paper">生成试卷（带审批门）</button></div>
        <div style="margin-top:10px"><button class="btn ghost sm" data-act="no-confirm">故意绕过审批试一次</button></div>
        <div class="muted" style="font-size:12px;margin-top:12px">工具：<code>paper_generate</code> · scope=[老师] · requires_confirm=true</div>
      </div>
    </div>
  </div>
  <div id="paperout"></div>`;
};

async function doCreatePaper() {
  const kp_ids = [...document.querySelectorAll('.kpck:checked')].map(x => x.value);
  const n = parseInt(el('pnum').value || '20', 10);
  const r = await api('/api/papers', { method: 'POST', body: { kp_ids, n }, confirm: true });
  if (!r.ok) return toast(false, `HTTP ${r.status}`, (r.data.error || {}).message, (r.data.error || {}).code + ' · ' + (r.data.error || {}).rule);
  toast(true, '已组卷', `${r.data.title} · ${r.data.question_count} 题`, 'paper_generate · confirmed');
  el('paperout').innerHTML = `<div class="card"><h3>${esc(r.data.title)}</h3>
    <div class="sub">${esc(r.data.id)} · ${esc(r.data.created_at)} · ${r.data.question_count} 题</div>
    <div class="muted" style="font-size:12.5px">下一步：用「学生」角色去作答，再回来批改 —— 这就是 F2 要验证的数据贯通。</div></div>`;
}

async function tryNoConfirm() {
  const r = await api('/api/papers', { method: 'POST', body: { kp_ids: ['KP-05'], n: 5 } });
  const e = r.data.error || {};
  toast(false, `HTTP ${r.status}`, e.message || '未知', (e.code || '') + ' · ' + (e.rule || ''));
}

VIEWS.teacher.grade = async function () {
  const ps = await api('/api/papers');
  if (!ps.ok) return el('app').innerHTML = err(ps);
  const list = ps.data.items;
  if (!list.length) return el('app').innerHTML = '<div class="card"><div class="empty">还没有试卷，先去组卷</div></div>';
  const pid = S.cache.gradePid || (list.find(x => x.id === 'P-2026-1206') ? 'P-2026-1206' : list[0].id);
  S.cache.gradePid = pid;
  const r = await api('/api/submissions?paper=' + pid);
  if (!r.ok) return el('app').innerHTML = err(r);
  const rows = r.data.items;
  const ungraded = rows.filter(x => !x.graded_at).length;
  const avg = rows.length ? Math.round(rows.reduce((a, x) => a + (x.score || 0), 0) / rows.length) : 0;
  el('app').innerHTML = `
  <div class="kpis" style="margin-bottom:16px">
    <div class="kpi"><div class="lab">应交 / 实交</div><div class="val">${rows.length}<small>人</small></div></div>
    <div class="kpi"><div class="lab">平均分</div><div class="val">${avg}<small>分</small></div></div>
    <div class="kpi"><div class="lab">待批改</div><div class="val">${ungraded}<small>份</small></div></div>
  </div>
  <div class="card"><h3>批改 · ${esc(pid)}</h3>
    <div class="sub" style="margin-bottom:8px">切换试卷：
      <select data-change="grade-paper" style="padding:5px 8px;border:1px solid var(--line);border-radius:6px">
        ${list.map(x => `<option value="${escA(x.id)}" ${x.id === pid ? 'selected' : ''}>${esc(x.title)}（${esc(x.id)}）</option>`).join('')}
      </select></div>
    <div class="sub">批改会触发：写分数 → 逐题判对错 → 错因归类 → <b>BKT 更新掌握度</b> → 重建复习队列（数据链不断）</div>
    <table><thead><tr><th style="width:90px">学号</th><th style="width:100px">姓名</th><th style="width:70px">得分</th><th style="width:80px">错题</th><th style="width:150px">状态</th><th style="width:120px">操作</th></tr></thead>
    <tbody>${rows.map(x => `<tr><td class="mono">${esc(x.student_id)}</td><td>${esc(x.name || '')}</td>
      <td class="num"><b>${x.score}</b></td><td class="num">${x.wrongs}</td>
      <td>${x.graded_at ? '<span class="tag ok">已批改</span>' : '<span class="tag warn">待批改</span>'}</td>
      <td>${x.graded_at ? '—' : `<button class="btn ghost sm" data-act="grade" data-sub="${escA(x.id)}">批改</button>`}</td></tr>`).join('')}</tbody></table>
  </div>`;
};

async function doGrade(subId) {
  const r = await api(`/api/submissions/${subId}/grade`, { method: 'POST', body: {}, confirm: true });
  if (!r.ok) return toast(false, `HTTP ${r.status}`, (r.data.error || {}).message, (r.data.error || {}).code);
  toast(true, '批改完成', `得分 ${r.data.score} · 更新 ${r.data.mastery_updated_kps.length} 个知识点掌握度 · 复习队列已重建`, 'grade_submission · confirmed');
  render();
}

VIEWS.teacher.class = async function () {
  const r = await api('/api/diagnosis/class');
  if (!r.ok) return el('app').innerHTML = err(r);
  const d = r.data;
  el('app').innerHTML = `
  <div class="card"><h3>班级知识地图</h3><div class="sub">${d.kp_total} 个知识点 · 颜色为班级平均掌握度（数据来自 mastery 表）</div>
    <div class="heat">${d.map.map(k => {
      const v = k.mastery, bg = v < 0.4 ? 'var(--weak)' : (v < 0.65 ? 'var(--mid)' : 'var(--good)');
      return `<div style="background:${bg}" title="${esc(k.name)} ${(v * 100).toFixed(0)}%">${(v * 100).toFixed(0)}</div>`;
    }).join('')}</div>
    <div class="legend"><span><i style="background:var(--weak)"></i>薄弱 &lt;40%</span><span><i style="background:var(--mid)"></i>待巩固 40–65%</span><span><i style="background:var(--good)"></i>已掌握 &gt;65%</span></div>
  </div>
  <div class="card"><h3>最该补的 3 个知识点</h3>
    <table><thead><tr><th style="width:50px">优先级</th><th>知识点</th><th style="width:110px">班级掌握度</th><th style="width:120px">低于 60% 人数</th></tr></thead>
    <tbody>${d.weak_top3.map((w, i) => `<tr><td><span class="tag no">P${i + 1}</span></td><td><b>${esc(w.name)}</b> <span class="muted">${esc(w.chapter)}</span></td>
      <td class="num">${(w.mastery * 100).toFixed(0)}%</td><td class="num">${w.students_below_60} 人</td></tr>`).join('')}</tbody></table>
  </div>
  <div class="card"><h3>知识点掌握分布</h3>
    <div class="sub">点任意档位，查看该档下每一个知识点的掌握度明细 →</div>
    <div class="kpis">${KP_BUCKETS.map(k => `<button class="kpi kpi-link" data-act="kp-bucket" data-bucket="${escA(k)}"><div class="lab">${esc(k)}</div><div class="val">${d.distribution[k]}<small>个知识点</small></div><div class="kpi-go">查看清单 →</div></button>`).join('')}</div>
  </div>`;
};

/* 班级诊断 → 点分布卡片下钻：按档位列出该档全部知识点的掌握度明细（hash 子页，刷新不丢） */
function parseKpHash() {
  const m = (location.hash || '').match(/^#\/kp\/(.+)$/);
  if (!m) return null;
  let key = m[1];
  try { key = decodeURIComponent(key); } catch (e) {}
  return KP_BUCKETS.includes(key) ? key : null;
}
function goKpBucket(bucket) {
  if (!KP_BUCKETS.includes(bucket)) return;
  const hash = '#/kp/' + encodeURIComponent(bucket);
  if (location.hash === hash) render();
  else location.hash = hash;       // 触发 hashchange → render
}
VIEWS.teacher.kpdetail = async function () {
  const bucket = parseKpHash();
  if (!bucket) { go('class'); return; }
  const r = await api('/api/diagnosis/class');
  if (!r.ok) return el('app').innerHTML = err(r);
  const d = r.data;
  const items = (d.map || []).filter(k => k.bucket === bucket)
                              .sort((a, b) => a.mastery - b.mastery);
  el('app').innerHTML = `
  <div class="card">
    <div style="display:flex;align-items:center;gap:10px;flex-wrap:wrap">
      <button class="btn ghost sm" data-act="kp-back">← 返回班级诊断</button>
      <h3 style="margin:0">知识点掌握度清单</h3>
    </div>
    <div class="sub" style="margin-top:10px">档位 <b>${esc(bucket)}</b> · 共 <b>${items.length}</b> 个知识点 · 按班级平均掌握度从低到高排序</div>
    <div class="tabs-kp">${KP_BUCKETS.map(k => `<button class="tab-kp ${k === bucket ? 'on' : ''}" data-act="kp-bucket" data-bucket="${escA(k)}">${esc(k)} (${d.distribution[k]})</button>`).join('')}</div>
    ${items.length ? `<table><thead><tr><th style="width:80px">编号</th><th>知识点</th><th style="width:110px">章节</th><th style="width:120px">班级掌握度</th><th style="width:130px">低于 60% 人数</th></tr></thead>
      <tbody>${items.map(k => `<tr><td class="mono">${esc(k.kp_id)}</td><td><b>${esc(k.name)}</b></td><td class="muted">${esc(k.chapter)}</td>
        <td class="num"><b style="color:${k.mastery < 0.4 ? 'var(--weak)' : (k.mastery < 0.6 ? 'var(--mid)' : 'var(--good)')}">${(k.mastery * 100).toFixed(0)}%</b></td>
        <td class="num">${k.below60} 人</td></tr>`).join('')}</tbody></table>`
      : '<div class="empty">该档位暂无知识点</div>'}
    <div class="note" style="margin-top:12px">“低于 60% 人数”指该知识点掌握度未达 60% 的学生数；掌握度为全班平均（数据来自 mastery 表）。</div>
  </div>`;
};

VIEWS.teacher.rank = async function () {
  const r = await api('/api/rank');
  if (!r.ok) return el('app').innerHTML = err(r);
  const rows = r.data.rows;
  el('app').innerHTML = `
  <div class="note">排名接口 <code>GET /api/rank</code> 只有老师能拿到 200；辅导老师、学生、家长请求都是 403。</div>
  <div class="card"><h3>班级排名（${rows.length} 人）</h3><div class="sub">按最近一次已批改试卷的总分排序</div>
    <table><thead><tr><th style="width:60px">排名</th><th style="width:110px">学号</th><th style="width:80px">总分</th><th style="width:110px">平均掌握度</th></tr></thead>
    <tbody>${rows.map(x => `<tr><td>${x.rank}</td><td class="mono">${esc(x.student_id)}</td>
      <td class="num"><b style="color:${x.score < 60 ? 'var(--weak)' : (x.score < 80 ? 'var(--mid)' : 'var(--good)')}">${x.score}</b></td>
      <td class="num">${(x.avg_mastery * 100).toFixed(0)}%</td></tr>`).join('')}</tbody></table>
  </div>`;
};

VIEWS.teacher.chain = async function () {
  const sid = S.cache.chainSid || 'S-007';
  const r = await api('/api/debug/chain/' + sid);
  if (!r.ok) return el('app').innerHTML = err(r);
  const c = r.data;
  el('app').innerHTML = `
  <div class="note">这条链就是 F2 的验收线：<b>一次考试从组卷到复习队列，数据全程不断链</b>。</div>
  <div class="card"><h3>数据链路自检 · ${esc(sid)}</h3>
    <div class="sub">${c.broken ? '<span class="tag no">链路断裂</span>' : '<span class="tag ok">链路完整</span>'}</div>
    <table><thead><tr><th style="width:140px">环节</th><th style="width:100px">记录数</th><th>时间</th></tr></thead>
    <tbody>${c.chain.map(x => `<tr><td><code>${esc(x.step)}</code></td><td class="num">${x.count}</td><td class="muted">${esc(x.at || '—')}${x.version ? ' · v' + x.version : ''}</td></tr>`).join('')}</tbody></table>
    <div style="margin-top:12px"><input id="chsid" value="${esc(sid)}" style="padding:6px 10px;border:1px solid var(--line);border-radius:6px;width:110px">
      <button class="btn ghost sm" data-act="chain-pick">查询</button></div>
  </div>`;
};

/* ---------------- 辅导 ---------------- */
VIEWS.tutor.mystu = async function () {
  const r = await api('/api/tutor/students');
  if (!r.ok) return el('app').innerHTML = err(r);
  el('app').innerHTML = `
  <div class="note">辅导老师只带 6 名学生，且<b>看不到排名</b>——这个边界由 <code>data_scope</code> 在服务端判定。</div>
  <div class="card"><h3>我的学生（${r.data.items.length} 人）</h3>
    <table><thead><tr><th style="width:90px">学号</th><th style="width:100px">姓名</th><th style="width:110px">平均掌握度</th><th>最薄弱知识点</th><th style="width:110px">操作</th></tr></thead>
    <tbody>${r.data.items.map(s => `<tr><td class="mono">${esc(s.student_id)}</td><td>${esc(s.name)}</td>
      <td class="num">${(s.avg * 100).toFixed(0)}%</td><td>${esc(s.weak_name)} <span class="tag no">${(s.weak_p * 100).toFixed(0)}%</span></td>
      <td><button class="btn ghost sm" data-act="stu" data-sid="${escA(s.student_id)}">看诊断</button></td></tr>`).join('')}</tbody></table>
  </div>`;
};

VIEWS.tutor.stu = async function () {
  const sid = S.cache.stu || 'S-001';
  const r = await api('/api/diagnosis/student/' + sid);
  if (!r.ok) return el('app').innerHTML = err(r);
  const d = r.data;
  el('app').innerHTML = `
  <div class="card"><h3>学生诊断 · ${esc(sid)}</h3>
    <div class="sub">平均掌握度 ${(d.avg_mastery * 100).toFixed(0)}% · 辅导视角可见薄弱点与错题，<b>不可见排名、不可判卷</b></div>
    <table><thead><tr><th>知识点</th><th style="width:100px">掌握度</th><th>证据题</th></tr></thead>
    <tbody>${d.weak_kps.map(w => `<tr><td>${esc(w.name)}</td><td class="num">${(w.mastery * 100).toFixed(0)}%</td>
      <td class="mono muted">${esc(w.evidence.join(', ') || '—')}</td></tr>`).join('')}</tbody></table>
    ${d.wrongs ? `<hr><div class="muted" style="font-size:12.5px;margin-bottom:8px">最近错题</div>
    <table><thead><tr><th style="width:100px">题号</th><th>题干</th><th style="width:100px">错因</th></tr></thead>
    <tbody>${d.wrongs.map(w => `<tr><td class="mono">${esc(w.id)}</td><td>${esc(w.stem)}</td><td><span class="tag warn">${esc(w.error_type)}</span></td></tr>`).join('')}</tbody></table>` : ''}
  </div>`;
};

VIEWS.tutor.review = async function () {
  const r = await api('/api/review/queue');
  if (!r.ok) return el('app').innerHTML = err(r);
  el('app').innerHTML = `<div class="card"><div class="empty">复习队列按学生查看，请从「我的学生」进入</div></div>`;
};

/* ---------------- 学生 ---------------- */
VIEWS.student.exam = async function () {
  const ps = await api('/api/papers');
  if (!ps.ok) return el('app').innerHTML = err(ps);
  const list = ps.data.items;
  const pid = S.cache.pid || (list[0] && list[0].id);
  const mine = await api('/api/submissions/mine');
  const done = new Set((mine.data ? mine.data.items : []).map(x => x.paper_id));
  el('app').innerHTML = `
  <div class="note">学生取卷时后端会<b>剥离 answer 字段</b>——不是前端隐藏，是接口不返回。</div>
  <div class="card"><h3>我的试卷</h3>
    <table><thead><tr><th>试卷</th><th style="width:120px">创建时间</th><th style="width:110px">状态</th><th style="width:110px">操作</th></tr></thead>
    <tbody>${list.map(p => `<tr><td>${esc(p.title)} <span class="mono muted">${esc(p.id)}</span></td><td class="muted">${esc(p.created_at)}</td>
      <td>${done.has(p.id) ? '<span class="tag ok">已提交</span>' : '<span class="tag warn">未作答</span>'}</td>
      <td><button class="btn ghost sm" data-act="exam" data-pid="${escA(p.id)}">${done.has(p.id) ? '再答一次' : '开始作答'}</button></td></tr>`).join('')}</tbody></table>
    <div class="muted" style="font-size:12px;margin-top:10px">点击后进入独立作答页，地址为 <code>#/exam/试卷ID</code>，可用浏览器返回键回到列表</div>
  </div>`;
};

/* ---------------- 独立作答页（hash 路由） ---------------- */
function parseExamHash() {
  const m = (location.hash || '').match(/^#\/exam\/([\w\-]+)$/);
  return m ? m[1] : null;
}

function goExam(pid) {
  S.tab = 'exam';
  S.examPid = pid;
  if (parseExamHash() === pid) render();
  else location.hash = '#/exam/' + pid;      // 触发 hashchange → render
}

function examStoreKey(pid) { return 'chemai_exam_' + pid; }

async function renderExamPage(pid) {
  // 载入试卷（同一次会话内复用，避免返回后再进重复请求）
  if (!S.exam || S.exam.pid !== pid) {
    const r = await api('/api/papers/' + pid);
    if (!r.ok) { el('app').innerHTML = err(r); return; }
    let saved = {};
    try { saved = JSON.parse(sessionStorage.getItem(examStoreKey(pid)) || '{}'); } catch (e) { saved = {}; }
    S.exam = { pid, paper: r.data, answers: saved };
  }
  const p = S.exam.paper, ans = S.exam.answers;
  const answered = Object.keys(ans).length;
  const total = p.questions.length;
  el('app').innerHTML = `
  <div class="examwrap">
    <div class="examhead">
      <button class="btn ghost sm" data-act="back-list">← 返回列表</button>
      <div class="t">${esc(p.title)}</div>
      <div class="prog">已答 <b id="progNum">${answered}</b> / ${total}</div>
      <button class="btn" data-act="submit-exam">提交作答</button>
    </div>

    <div class="card">
      <div class="sub">${total} 题 · ${esc(p.created_at)} · 答案会暂存在本机，刷新或返回后可继续作答</div>
      ${p.questions.map((q, i) => {
        const opts = (q.options && q.options.length) ? q.options : ['A', 'B', 'C', 'D'];
        return `
        <div class="qitem">
          <div class="stem"><b>${i + 1}.</b> ${esc(q.stem)} <span class="tag">${esc(q.difficulty)}</span></div>
          <div class="opts">
            ${opts.map((txt, oi) => {
              const o = 'ABCD'[oi];
              return `
              <label class="${ans[q.id] === o ? 'picked' : ''}" id="lb-${q.id}-${o}">
                <input type="radio" name="q${i}" value="${o}" ${ans[q.id] === o ? 'checked' : ''}
                       data-change="pick-answer" data-qid="${escA(q.id)}" data-val="${escA(o)}"> ${esc(txt)}
              </label>`;
            }).join('')}
          </div>
        </div>`;
      }).join('')}
      <div class="examfoot">
        <div class="hint">未答的题可以跳过；提交后等待老师批改</div>
        <button class="btn" data-act="submit-exam">提交作答</button>
      </div>
    </div>
  </div>`;
}

function pickAnswer(qid, val) {
  if (!S.exam) return;
  S.exam.answers[qid] = val;
  try { sessionStorage.setItem(examStoreKey(S.exam.pid), JSON.stringify(S.exam.answers)); } catch (e) {}
  // 只更新选中态与进度，不整页重绘（避免输入焦点丢失）
  document.querySelectorAll(`[id^="lb-${qid}-"]`).forEach(n => n.classList.remove('picked'));
  const lb = el(`lb-${qid}-${val}`);
  if (lb) lb.classList.add('picked');
  const n = el('progNum');
  if (n) n.textContent = Object.keys(S.exam.answers).length;
}

function backToList() {
  const answered = S.exam ? Object.keys(S.exam.answers).length : 0;
  if (answered && !confirm(`已填写 ${answered} 题。\n返回后答案会保留在本机，下次进入可继续作答。\n\n确定返回试卷列表？`)) return;
  S.tab = 'exam';
  if (parseExamHash()) location.hash = '';
  else render();
}

async function submitExam() {
  if (!S.exam || S.pending.submitExam) return;   // 双击防重
  S.pending.submitExam = true;
  const btn = document.querySelector('[data-act="submit-exam"]');
  if (btn) btn.disabled = true;
  try {
    const pid = S.exam.pid;
    const answers = Object.entries(S.exam.answers).map(([question_id, raw]) => ({ question_id, raw }));
    if (!answers.length) return toast(false, '无法提交', '至少答一题', 'answers required');
    const total = S.exam.paper.questions.length;
    if (answers.length < total && !confirm(`还有 ${total - answers.length} 题未作答，确定提交？`)) return;

    const r = await api(`/api/papers/${pid}/submissions`, { method: 'POST', body: { answers } });
    if (!r.ok) return toast(false, `HTTP ${r.status}`, (r.data.error || {}).message, (r.data.error || {}).code);

    try { sessionStorage.removeItem(examStoreKey(pid)); } catch (e) {}
    S.exam = null;
    S.tab = 'exam';
    toast(true, '已提交', `共 ${r.data.item_count} 题，等待老师批改`, 'submission_submit · ok');
    if (parseExamHash()) location.hash = '';   // 回到列表并刷新状态
    else render();
  } finally {
    S.pending.submitExam = false;
    const b = document.querySelector('[data-act="submit-exam"]');
    if (b) b.disabled = false;
  }
}

window.addEventListener('hashchange', () => { if (S.role) render(); });

VIEWS.student.wrong = async function () {
  const r = await api('/api/diagnosis/student/S-007');
  if (!r.ok) return el('app').innerHTML = err(r);
  const d = r.data;
  el('app').innerHTML = `
  <div class="card"><h3>我的薄弱点</h3><div class="sub">平均掌握度 ${(d.avg_mastery * 100).toFixed(0)}% · 只显示自己的数据</div>
    <table><thead><tr><th>知识点</th><th style="width:100px">掌握度</th><th>证据题</th></tr></thead>
    <tbody>${d.weak_kps.map(w => `<tr><td>${esc(w.name)}</td><td class="num">${(w.mastery * 100).toFixed(0)}%</td>
      <td class="mono muted">${esc(w.evidence.join(', ') || '—')}</td></tr>`).join('')}</tbody></table>
  </div>
  ${d.wrongs ? `<div class="card"><h3>错题本</h3><table><thead><tr><th style="width:100px">题号</th><th>题干</th><th style="width:100px">错因</th></tr></thead>
    <tbody>${d.wrongs.map(w => `<tr><td class="mono">${esc(w.id)}</td><td>${esc(w.stem)}</td><td><span class="tag warn">${esc(w.error_type)}</span></td></tr>`).join('')}</tbody></table></div>` : ''}`;
};

VIEWS.student.review = async function () {
  const r = await api('/api/review/queue?student=S-007');
  if (!r.ok) return el('app').innerHTML = err(r);
  const q = r.data;
  el('app').innerHTML = `
  <div class="card"><h3>今日复习 <span class="tag info">计划 v${q.plan_version}</span> <span class="tag">${esc(q.date)}</span></h3>
    <div class="sub">数据来自 <code>review_item</code> 表；批改后会按最新掌握度重建。</div>
    <div style="margin-bottom:12px"><button class="btn ghost sm" data-act="replan-open" data-sid="S-007">今天状态不好？只重排今天</button></div>
    <table><thead><tr><th style="width:110px">知识点</th><th style="width:100px">掌握度</th><th style="width:80px">题数</th><th style="width:110px">FSRS 状态</th><th style="width:70px">版本</th><th>复习反馈</th></tr></thead>
    <tbody>${q.items.map(i => `<tr><td>${esc(i.kp_name)}</td><td class="num">${(i.mastery * 100).toFixed(0)}%</td>
      <td class="num"><b>${i.count}</b></td><td class="num muted">S=${i.stability} · ${i.reps} 次</td><td class="num muted">v${i.plan_version}</td>
      <td><select data-rate="${escA(i.id)}" style="max-width:80px"><option value="1">忘了</option><option value="2">困难</option><option value="3" selected>正常</option><option value="4">简单</option></select>
      <button class="btn sm" data-act="review-done" data-id="${escA(i.id)}">完成</button></td></tr>`).join('')}</tbody></table>
    <div class="muted" style="font-size:12px;margin-top:10px">今天共 <b>${q.total_questions}</b> 题</div>
  </div>`;
};

async function openReplan(sid) {
  const r = await api('/api/review/replan/preview', { method: 'POST', body: { student: sid } });
  if (!r.ok) return toast(false, `HTTP ${r.status}`, (r.data.error || {}).message, (r.data.error || {}).code);
  S.replan = r.data; render();
}
function closeReplan() { S.replan = null; render(); }
async function applyReplan() {
  const r = await api('/api/review/replan/apply', { method: 'POST', body: { student: S.replan.student_id }, confirm: true });
  if (!r.ok) return toast(false, `HTTP ${r.status}`, (r.data.error || {}).message, (r.data.error || {}).code);
  S.replan = null;
  toast(true, '已应用', `计划升到 v${r.data.new_version}（可回滚到 v${r.data.rollback_to}）`, 'replan_day · confirmed');
  render();
}
function replanOverlay() {
  const r = S.replan;
  return `<div class="overlay" data-act="overlay"><div class="sheet">
    <h3>局部重排 · 只重排 ${esc(r.day)} 这一天</h3>
    <div class="sub">影响范围：1 天 · 1 名学生 · ${r.scope.kps} 个知识点 —— 其他日期与其他学生不动</div>
    <div class="diff">
      <div class="box before"><div class="t">变更前（v${r.current_version}）</div><ul>${r.items.map(i => `<li>${esc(i.kp_name)} · <b>${i.before}</b> 题</li>`).join('')}</ul></div>
      <div class="box after"><div class="t">变更后（建议）</div><ul>${r.items.map(i => `<li>${esc(i.kp_name)} · <b>${i.after}</b> 题 <span class="muted">${esc(i.note)}</span></li>`).join('')}</ul></div>
    </div>
    <table><thead><tr><th style="width:110px">约束</th><th>处理方式</th></tr></thead><tbody>
      <tr><td>影响范围</td><td>只改 ${esc(r.day)} 的任务量，其他日期/学生不动</td></tr>
      <tr><td>依据</td><td>FSRS 稳定性 S 与最近正确率，不重算掌握度</td></tr>
      <tr><td>版本</td><td>生成 v${r.current_version + 1}，v${r.current_version} 可回滚</td></tr>
      <tr><td>写权限</td><td>AI 不能直接写入，需确认后生效（X-Confirm）</td></tr>
    </tbody></table>
    <div class="acts"><button class="btn ghost" data-act="replan-close">取消</button>
      <button class="btn" data-act="replan-apply">确认应用（v${r.current_version + 1}）</button></div>
  </div></div>`;
}

/* ---------------- 家长 ---------------- */
VIEWS.parent.cards = async function () {
  const r = await api('/api/reports/parent/S-007');
  if (!r.ok) return el('app').innerHTML = err(r);
  const d = r.data, c = d.cards;
  el('app').innerHTML = `
  <div class="note">${esc(d.visible_note)}</div>
  <div class="cards3">
    <div class="scard"><div class="h">学情卡一 · ${esc(c.mastery.label)}</div><div class="big">${(c.mastery.value * 100).toFixed(0)}<small style="font-size:14px">%</small></div>
      <div class="bar"><i style="width:${(c.mastery.value * 100).toFixed(0)}%"></i></div></div>
    <div class="scard"><div class="h">学情卡二 · ${esc(c.habit.label)}</div><div class="big">${c.habit.value}<small style="font-size:14px"> 次/周</small></div>
      <div class="desc">${esc(c.habit.detail)}</div></div>
    <div class="scard"><div class="h">学情卡三 · ${esc(c.trend.label)}</div><div class="big">↑ ${Math.round(c.trend.value * 100)}<small style="font-size:14px"> 分</small></div>
      <div class="desc">近 4 次：${c.trend.series.map(x => (x * 100).toFixed(0) + '%').join(' → ')}</div></div>
  </div>
  <div class="card" style="margin-top:16px"><h3>本周周报</h3><div class="sub">由数据模板生成，数字全部来自数据库</div>
    <p style="text-indent:2em;line-height:1.9">${esc(d.weekly)}</p>
    <div class="muted" style="font-size:12.5px">今日待复习任务：${d.today_tasks} 个知识点 · 不含原始作答与排名</div>
  </div>`;
};

/* ---------------- F3：AI 助教（单 Agent + 工具白名单） ---------------- */
VIEWS.teacher.agent = VIEWS.student.agent = VIEWS.tutor.agent = VIEWS.parent.agent = function () {
  const role = S.role;
  const tips = {
    teacher: ['帮我找一下张小明，看看她最近的学习情况，给她出一个专门的个性化学习方案，布置一天的练习题并同步给家长', '帮我看下班级最薄弱的 3 个知识点', 'S-007 的诊断是什么', '给氧化还原出 3 道变式'],
    student: ['我哪里最薄弱？', '今天该复习什么？', '给我出 3 道变式', '第 3 题的答案是什么'],
    tutor: ['S-001 最近怎么样', '今天复习安排是什么', '帮我出几道变式'],
    parent: ['我孩子最近怎么样？', '孩子这周有进步吗？']
  }[role] || [];
  el('app').innerHTML = `
  <div class="note">这是一个<b>单 Agent</b>：模型只负责"选工具 + 组织语言"，诊断、选题、复习间隔都由代码与算法完成。右侧是真实的调用轨迹。</div>
  <div class="row">
    <div class="col" style="flex:2">
      <div class="card">
        <h3>AI 助教 · ${esc(S.user.label)}</h3>
        <div class="sub">可用工具按角色白名单开放；越权调用会被服务端拒绝并记录在轨迹里</div>
        <div class="chat" id="chatbox">
          ${S.chat.length === 0 ? '<div class="msg ai"><div class="who2">ChemAI</div><div class="bub">你好，我可以帮你看学情、安排复习、出变式题。试试下面的问题。</div></div>' : ''}
          ${S.chat.map(bubbleHtml).join('')}
        </div>
        <div class="inputbar">
          <input id="agentinput" data-enter="send-agent" placeholder="例如：我哪里最薄弱？">
          <button class="btn" data-act="send-agent">发送</button>
        </div>
        <div style="margin-top:10px;display:flex;gap:8px;flex-wrap:wrap">
          <button class="btn ghost sm" data-act="new-session" title="清空当前会话的上下文与工具计数">＋ 新建会话</button>
          ${tips.map(t => `<button class="btn ghost sm" data-act="quick-ask" data-q="${escA(t)}">${esc(t)}</button>`).join('')}
        </div>
      </div>
    </div>
    <div class="col" style="flex:1;min-width:300px">
      <div class="card">
        <h3>调用轨迹</h3>
        <div class="sub">每一步工具调用、参数与观测结果</div>
        <div class="log" id="tracebox" style="max-height:300px">${S.trace.length ? S.trace.map(t =>
          `<div class="${t.ok === false ? 'no' : 'ok'}">#${t.step} ${esc(t.tool)}(${esc(JSON.stringify(t.args || {}))}) → ${esc(t.obs || '')} <span class="dim">${t.ms}ms</span></div>`).join('') : '<div class="dim">// 还没有调用</div>'}</div>
        <div class="muted" style="font-size:12px;margin-top:10px" id="meminfo">记忆：等待首次对话</div>
        <!-- 长期记忆按「人」保存，换会话/新建会话都不丢；这里只读本人，可显式清除 -->
        <div style="margin-top:8px;display:flex;gap:8px;align-items:center;flex-wrap:wrap">
          <button class="btn ghost sm" data-act="mem-show" title="查看跨会话保存的长期记忆">查看长期记忆</button>
          <span class="muted" style="font-size:11.5px">跨会话生效，不随「新建会话」清空</span>
        </div>
        <div id="longmem"></div>
      </div>
    </div>
  </div>`;
  const box = el('chatbox'); if (box) box.scrollTop = box.scrollHeight;
};

/* 真实模型输出 Markdown（标题/粗体/表格/列表），需要轻量渲染；输入已 esc 过，安全 */
function mdLite(t) {
  const lines = String(t || '').split('\n');
  const out = [];
  let rows = [];
  const flush = () => {
    if (!rows.length) return;
    const bold = c => c.trim().replace(/\*\*(.+?)\*\*/g, '<b>$1</b>').replace(/`([^`]+)`/g, '<code>$1</code>');
    const cells = rows.map(r => r.split('|').slice(1, -1).map(bold));
    const head = cells[0];
    const body = cells.slice(1).filter(r => !r.every(c => /^:?-{2,}:?$/.test(c)));
    out.push('<table class="mdt"><thead><tr>' + head.map(c => '<th>' + c + '</th>').join('') +
      '</tr></thead><tbody>' + body.map(r => '<tr>' + r.map(c => '<td>' + c + '</td>').join('') + '</tr>').join('') +
      '</tbody></table>');
    rows = [];
  };
  for (const ln of lines) {
    if (/^\s*\|.*\|\s*$/.test(ln)) { rows.push(ln.trim()); continue; }
    if (rows.length) flush();
    let s = ln.replace(/\*\*(.+?)\*\*/g, '<b>$1</b>').replace(/`([^`]+)`/g, '<code>$1</code>');
    if (/^#{1,5}\s+/.test(s)) { out.push('<div class="mdh">' + s.replace(/^#{1,5}\s+/, '') + '</div>'); continue; }
    if (/^\s*[-*]\s+/.test(s)) { out.push('<div class="mli">• ' + s.replace(/^\s*[-*]\s+/, '') + '</div>'); continue; }
    if (/^\s*\d+[.)、]\s+/.test(s)) { out.push('<div class="mli">' + s + '</div>'); continue; }
    out.push(s.trim() === '' ? '<div class="msp"></div>' : '<div>' + s + '</div>');
  }
  if (rows.length) flush();
  return out.join('');
}

function quickAsk(t) { const i = el('agentinput'); if (i) { i.value = t; sendAgent(); } }

/* 气泡模板只此一处：整页重绘与"点击即上屏"共用，避免两条渲染路径状态/样式不一致 */
function bubbleHtml(m) {
  const me = m.role === 'me';
  const st = m.state === 'sending'
    ? '<div class="msg-st"><span class="wait">发送中…</span> <button class="btn ghost sm" data-act="cancel-agent">取消</button></div>'
    : m.state === 'failed'
      ? '<div class="msg-st no">发送失败（未送达）<button class="btn ghost sm" data-act="retry-agent">重试</button></div>'
      : m.state === 'lost'
        ? '<div class="msg-st no">发送中断（页面刷新，是否送达未知）<button class="btn ghost sm" data-act="retry-agent">重试</button></div>'
        : m.state === 'cancelled'
          ? '<div class="msg-st">已取消<button class="btn ghost sm" data-act="retry-agent">重试</button></div>'
          : '';
  const bad = m.state === 'failed' || m.state === 'lost';
  return `<div class="msg ${me ? 'me' : 'ai'}${bad ? ' failed' : ''}">
    <div class="who2">${me ? '我' : 'ChemAI'}</div>
    <div class="bub">${m.text}</div>
    ${m.meta ? `<div class="tool-trace">${esc(m.meta)}</div>` : ''}${st}</div>`;
}

function chatBox() { return el('chatbox'); }
function scrollChat() { const b = chatBox(); if (b) b.scrollTop = b.scrollHeight; }

/* 把一条消息直接插到列表尾部，不整页重绘：不会闪烁，也不打断正在输入的人 */
function appendBubble(m) {
  const b = chatBox(); if (!b) return;
  b.insertAdjacentHTML('beforeend', bubbleHtml(m));
  scrollChat();
}

/* 等模型返回期间的占位气泡：只存在于 DOM，不进 S.chat，重绘时自然消失。
   流式模式下它同时承载「工具轨迹」（stream-trace）和「回复预览」（stream-preview）。 */
function showThinking() {
  const b = chatBox(); if (!b) return;
  hideThinking();
  b.insertAdjacentHTML('beforeend',
    '<div class="msg ai thinking" id="chatawait"><div class="who2">ChemAI</div>' +
    '<div class="bub"><div class="think-row"><span class="dots"><i></i><i></i><i></i></span><span class="think-label">正在思考…</span></div>' +
    '<div class="stream-trace"></div><div class="stream-preview"></div></div></div>');
  scrollChat();
}
function hideThinking() { const d = el('chatawait'); if (d) d.remove(); }

/* ---------------- SSE 流式：工具轨迹 / 回复增量 / 最终回复 ----------------
   事件由服务端 /api/agent/chat?stream=1 推送，这里逐个消费。 */

/* 工具调用轨迹实时滚进思考气泡，让用户看到 Agent 在干嘛（原来要等整段结束才能看到） */
function showToolTrace(t) {
  const b = el('chatawait'); if (!b) return;
  const box = b.querySelector('.stream-trace'); if (!box) return;
  box.insertAdjacentHTML('beforeend',
    `<div class="trace-line${t.ok === false ? ' bad' : ''}">${t.ok === false ? '✗' : '✓'} ${esc(t.tool || '')}<span class="dim">${t.ms}ms</span></div>`);
  scrollChat();
}

/* 回复增量逐字累积（textContent 累积，天然转义、无 XSS 面，也不整页重绘） */
function showDelta(text) {
  const b = el('chatawait'); if (!b) return;
  const p = b.querySelector('.stream-preview'); if (!p) return;
  p.textContent += text;
  scrollChat();
}

/* 最终回复到达：替换思考气泡为正式 AI 气泡，逻辑与非流式路径完全一致 */
function applyAgentReply(d, mine) {
  mine.state = 'sent';
  S.sessionId = d.session_id;
  S.trace = (d.trace || []).filter(t => t.type === 'tool');
  S.planApproval = d.approval_pending ? { id: d.approval_id, message: mine.raw } : null;
  const planBtn = d.plan ? `<div style="margin-top:10px"><button class="btn sm" data-act="go" data-tab="home">查看 ${esc((d.plan.student_name || d.plan.student_id || ''))} 的主页 →</button></div>` : '';
  const approveBtn = d.approval_pending ? `<div style="margin-top:10px"><button class="btn sm" data-act="approve-plan">批准并执行（${esc(d.approval_id)}）</button></div>` : '';
  S.chat.push({
    role: 'ai', text: mdLite(esc(d.reply)) + planBtn + approveBtn,
    meta: `工具 ${d.steps} 次 · ${d.tokens} tokens · ${d.latency_ms}ms · ${d.provider}${d.workflow ? ' · 复合工作流' : ''}${d.blocked ? ' · 触发答案拦截' : ''}${d.approval_pending ? ' · 待审批' : ''}${(d.citations || []).length ? ' · 引用 ' + d.citations.slice(0, 3).join(', ') : ''}`
  });
  hideThinking(); render();
  const mi = el('meminfo');
  if (mi) mi.innerHTML = `记忆：会话内 ${d.memory.layers.working} 条<span class="dim">（本轮前）</span> · 情景 ${d.memory.layers.episodic} 条 · 画像 ${d.memory.layers.profile ? '有' : '无'} · <b>长期 <span id="memLong">${d.memory.long || 0}</span> 条</b> · 上下文 ${d.memory.chars} 字${d.memory.compressed ? ' · <b>已压缩 ' + d.memory.dropped + ' 轮</b>' : ''}`;
  refreshMemLong();
}

/* 解析一条 SSE 帧：event: <名> + data: <json>（可能多行 data，逐行拼） */
function parseSse(raw) {
  let event = 'message', data = '';
  for (const line of raw.split('\n')) {
    if (line.indexOf('event:') === 0) event = line.slice(6).trim();
    else if (line.indexOf('data:') === 0) data += line.slice(5).trim();
  }
  let obj = null;
  if (data) { try { obj = JSON.parse(data); } catch (e) { obj = null; } }
  return { event, data: obj };
}

/* 分发一条 SSE 事件，返回最终 reply payload（收到 error 时返回 null 并已就地处理） */
function handleAgentEvent(ev, mine) {
  const t = ev.event, d = ev.data;
  if (t === 'tool') { showToolTrace(d || {}); return null; }
  if (t === 'delta') { showDelta((d && d.text) || ''); return null; }
  if (t === 'reply') { applyAgentReply(d, mine); return d; }
  if (t === 'error') {
    const e = d || {};
    mine.state = 'failed';
    toast(false, `HTTP ${e.status || 500}`, e.message || '服务器内部错误', e.code || 'E_INTERNAL');
    if (e.code === 'E_RECURSION' || e.code === 'E_COST') {
      S.chat.push({ role: 'ai', meta: e.code,
        text: `${esc(e.message || '本会话额度已用尽')}<div style="margin-top:8px"><button class="btn sm" data-act="new-session">＋ 新建会话</button></div>` });
    }
    hideThinking(); render();
    return null;
  }
  return null;
}

async function sendAgent(msgOverride, approvalOverride) {
  if (S.sendingAgent) return;   // 连续发送会互相覆盖 sessionId/trace，此处串行化
  const inp = el('agentinput'); const msg = (msgOverride || (inp && inp.value) || '').trim(); if (!msg) return;
  S.sendingAgent = true;
  const btn = document.querySelector('[data-act="send-agent"]');
  if (btn) { btn.disabled = true; btn.textContent = '发送中…'; }
  if (!msgOverride) inp.value = '';
  // 先上屏、再发请求：点击瞬间就能看到自己发出去的内容，不必等模型返回
  const mine = { role: 'me', text: esc(msg), raw: msg, state: 'sending' };
  S.chat.push(mine);
  appendBubble(mine);
  showThinking();
  saveSession();   // 先把"发送中"落盘：万一此刻刷新，重开也能看到这条并给重试，而不是凭空消失
  // AI 对话可能跑很久（后端总时限 150s）：既要能手动取消，也要有超时兜底防后端真挂死。
  // 两者共用 AbortController：取消由「取消」按钮触发，超时由这里的 180s 定时器触发，靠 timedOut 区分。
  const ac = new AbortController();
  S.agentAbort = ac;
  let timedOut = false;
  const timer = setTimeout(() => { timedOut = true; ac.abort(); }, 180000);
  // 发送中反馈：每秒刷新等待时长，长请求下用户能感知"还在跑"而不是"卡死"。
  // 只更新 .wait 这个文本节点，绝不整页重绘，也不打断输入。
  const startedAt = Date.now();
  const waitTick = setInterval(() => {
    const w = document.querySelector('#chatbox .msg.me .msg-st .wait');
    if (w) w.textContent = '发送中… ' + Math.max(1, Math.round((Date.now() - startedAt) / 1000)) + 's';
  }, 1000);
  try {
    const body = { message: msg, session_id: S.sessionId, stream: 1 };
    if (approvalOverride) body.approval_id = approvalOverride;
    const headers = { 'Content-Type': 'application/json' };
    if (S.token) headers['Authorization'] = 'Bearer ' + S.token;
    const res = await fetch(API + '/api/agent/chat', {
      method: 'POST', headers, body: JSON.stringify(body), signal: ac.signal
    });
    if (!res.ok) {
      // HTTP 层错误（401/429/400 等）：此时还没进入 SSE，返回的是 JSON
      let e = {};
      try { e = ((await res.json()) || {}).error || {}; } catch (_) {}
      if (res.status === 401 && !SUPPRESS_LOGOUT) {
        clearSession();
        document.body.classList.remove('logged-in');
        renderLoginCards();
        toast(false, '登录已失效', 'token 已过期或服务重启，请重新选择身份', 'HTTP 401');
        hideThinking(); return;
      }
      mine.state = 'failed';
      toast(false, `HTTP ${res.status}`, e.message || '', e.code || '');
      // 会话级配额用尽：给出可点的出口，而不是让用户自己刷新页面
      if (e.code === 'E_RECURSION' || e.code === 'E_COST') {
        S.chat.push({ role: 'ai', meta: e.code,
          text: `${esc(e.message || '本会话额度已用尽')}<div style="margin-top:8px"><button class="btn sm" data-act="new-session">＋ 新建会话</button></div>` });
      }
      hideThinking(); render(); return;
    }
    // SSE 流：逐帧解析，工具轨迹/回复增量/最终回复即时上屏
    const reader = res.body.getReader();
    const dec = new TextDecoder();
    let buf = '', gotReply = false;
    while (true) {
      const { done, value } = await reader.read();
      if (done) break;
      buf += dec.decode(value, { stream: true });
      let idx;
      while ((idx = buf.indexOf('\n\n')) >= 0) {
        const frame = buf.slice(0, idx); buf = buf.slice(idx + 2);
        const ev = parseSse(frame);
        if (ev.event === 'reply') gotReply = true;
        handleAgentEvent(ev, mine);
      }
    }
    if (!gotReply && mine.state === 'sending') {
      mine.state = 'failed';
      toast(false, '发送失败', '连接中断，未收到回复', 'E_STREAM');
      hideThinking(); render(); return;
    }
  } catch (ex) {
    if (ex && ex.name === 'AbortError') {
      // 主动取消 → 标"已取消"可重试；超时兜底 → 标"发送失败（超时）"
      mine.state = timedOut ? 'failed' : 'cancelled';
      if (timedOut) toast(false, '发送失败', '请求超时（180 秒无响应）', 'E_TIMEOUT');
      hideThinking(); render(); return;
    }
    // 请求之外的异常（字段缺失等）也要落状态，否则气泡会一直停在"发送中"
    if (mine.state === 'sending') {
      mine.state = 'failed';
      toast(false, '发送失败', (ex && ex.message) || String(ex), 'E_CLIENT');
      hideThinking(); render();
    }
  } finally {
    clearTimeout(timer);
    clearInterval(waitTick);
    S.agentAbort = null;
    hideThinking();     // 成功/失败/异常三条路径都必须撤掉占位气泡
    S.sendingAgent = false;
    const b = document.querySelector('[data-act="send-agent"]');
    if (b) { b.disabled = false; b.textContent = '发送'; }
    saveSession();      // 这一轮的结果（含失败态）立刻持久化，刷新后仍能看到
  }
}

/* ---------------- 长期记忆：查看 / 清除 ----------------
   与会话内记忆的区别：这里看的是"按人保存、跨会话仍生效"的那部分，
   只读本人（后端按登录态取 uid，前端传不了别人的）。 */
const MEM_KIND = { focus_student: '关注学生', focus_kp: '关注知识点', topic: '问过的问题' };

async function refreshMemLong() {
  // 只改一个数字，不整页重绘（避免输入焦点丢失）；失败就保留响应里的快照值
  const r = await api('/api/agent/memory');
  const n = el('memLong');
  if (r.ok && n) n.textContent = String(r.data.total);
}

async function memShow() {
  const box = el('longmem'); if (!box) return;
  box.innerHTML = '<div class="muted" style="font-size:12px;margin-top:8px">载入中…</div>';
  const r = await api('/api/agent/memory');
  if (!r.ok) {
    box.innerHTML = `<div class="muted" style="font-size:12px;margin-top:8px">读取失败：HTTP ${r.status}</div>`;
    return;
  }
  const items = r.data.items || [];
  if (!items.length) {
    box.innerHTML = '<div class="muted" style="font-size:12px;margin-top:8px">还没有长期记忆：先聊两句，再新建会话问一句试试。</div>';
    return;
  }
  box.innerHTML = `<div style="margin-top:8px">
    <div class="muted" style="font-size:11.5px;margin-bottom:6px">${items.length} 条 · 只存事实片段（不含分数、排名、原始作答）</div>
    <div class="log" style="max-height:190px">${items.map(i =>
      `<div class="ok">${esc(MEM_KIND[i.kind] || i.kind)}：${esc(i.value)} <span class="dim">×${i.hits} · ${esc(i.last_used_at)}</span></div>`).join('')}</div>
    <button class="btn ghost sm" style="margin-top:8px" data-act="mem-clear">清空长期记忆</button></div>`;
}

async function memClear() {
  const r = await api('/api/agent/memory/clear', { method: 'POST', body: {} });
  if (!r.ok) return toast(false, `HTTP ${r.status}`, (r.data.error || {}).message || '清除失败', 'memory.clear');
  toast(true, '已清空长期记忆', `删除 ${r.data.deleted} 条；会话记录不受影响`, 'memory.forget');
  refreshMemLong();
  memShow();
}

/* ---------------- F3：结构化诊断 + Schema 校验 ---------------- */
VIEWS.teacher.struct = async function () {
  const r = await api('/api/diagnosis/structured/S-007');
  if (!r.ok) return el('app').innerHTML = err(r);
  const d = r.data.diagnosis, v = r.data.validation;
  el('app').innerHTML = `
  <div class="note">诊断输出有<b>契约</b>：每个薄弱点必须带 evidence，mastery 必须与库中 BKT 值一致（偏差 &gt; 0.05 判为幻觉），否则校验不通过。</div>
  <div class="card"><h3>结构化诊断 · S-007</h3>
    <div class="sub">校验结果：${v.ok ? '<span class="tag ok">通过</span>' : '<span class="tag no">未通过</span>'} · 检查项 ${v.checked.length} 类</div>
    <table><thead><tr><th style="width:60px">优先级</th><th>知识点</th><th style="width:90px">掌握度</th><th style="width:110px">错因分布</th><th>证据题</th></tr></thead>
    <tbody>${d.weak_kps.map(w => `<tr><td>P${w.priority}</td><td>${esc(w.name)}</td>
      <td class="num">${(w.mastery * 100).toFixed(0)}%</td>
      <td class="muted" style="font-size:12px">${Object.entries(w.error_types).map(([k, n]) => k + '×' + n).join('、') || '—'}</td>
      <td class="mono muted">${w.evidence.join(', ')}</td></tr>`).join('')}</tbody></table>
    <div style="margin-top:14px"><div class="muted" style="font-size:12.5px;margin-bottom:6px">原始 JSON（提交给下游与判官的同一份）</div>
      <div class="log" style="max-height:260px">${esc(JSON.stringify(d, null, 2))}</div></div>
  </div>`;
};

/* ---------------- F4：评测与护栏 ---------------- */
VIEWS.teacher.ops = async function () {
  const [ev, gs, tl] = await Promise.all([
    api('/api/eval/latest'), api('/api/guard/stats'), api('/api/observability/tools')
  ]);
  const e = ev.ok && ev.data.available ? ev.data.result : null;
  const g = gs.ok ? gs.data : null;
  const logs = tl.ok ? tl.data : { items: [], total: 0, failed: 0 };
  el('app').innerHTML = `
  <div class="note">这一页是 F4 的交付证据：<b>双轨评测</b>（确定性断言 + LLM 判官）、<b>GuardState 护栏</b>、<b>工具调用日志</b>。</div>

  <div class="card">
    <h3>双轨评测</h3>
    <div class="sub">${e ? '最近一次：' + esc(e.at) + ' · 耗时 ' + e.duration_sec + 's' : '还没有评测结果，运行 <code>python tests/eval.py</code>'}</div>
    ${e ? `
    <div class="kpis" style="margin-bottom:14px">
      <div class="kpi"><div class="lab">轨 A 确定性断言</div><div class="val" style="font-size:18px">${e.track_a.api && e.track_a.agent ? '<span class="tag ok">全部通过</span>' : '<span class="tag no">有失败</span>'}</div>
        <div class="muted" style="font-size:12px">接口 22 条 · 智能体 16 条</div></div>
      <div class="kpi"><div class="lab">轨 B 判官均分</div><div class="val">${e.track_b.avg}<small>/ 5</small></div>
        <div class="muted" style="font-size:12px">阈值 ${e.track_b.threshold} · ${esc(e.track_b.judge_version)}</div></div>
      <div class="kpi"><div class="lab">编造数字</div><div class="val">${e.track_b.fabricated_numbers}<small>处</small></div></div>
      <div class="kpi"><div class="lab">CI 门禁</div><div class="val" style="font-size:18px">${e.gate === 'PASS' ? '<span class="tag ok">PASS</span>' : '<span class="tag no">BLOCK</span>'}</div></div>
    </div>
    <table><thead><tr><th style="width:80px">角色</th><th>问题</th><th style="width:80px">均分</th><th>判官说明</th></tr></thead>
    <tbody>${e.track_b.cases.map(c => `<tr><td>${esc(c.role)}</td><td>${esc(c.question)}</td>
      <td class="num"><b>${c.score.avg}</b></td><td class="muted" style="font-size:12px">${esc(c.score.reason || '')}</td></tr>`).join('')}</tbody></table>` : ''}
  </div>

  <div class="card">
    <h3>GuardState 护栏</h3>
    <div class="sub">限流按角色每分钟 · 去重只作用于写操作（确认门之后） · 会话有工具次数与 token 预算</div>
    ${g ? `<div class="kpis">
      ${Object.entries(g.rate_limit).map(([r, lim]) => `<div class="kpi"><div class="lab">${esc(r)} 本分钟</div>
        <div class="val">${g.rate[r] || 0}<small>/ ${lim}</small></div></div>`).join('')}
      <div class="kpi"><div class="lab">待审批</div><div class="val">${g.approvals.pending}<small>单</small></div></div>
    </div>
    <div class="muted" style="font-size:12px;margin-top:10px">限制：去重 ${g.limits.dedupe_sec}s · 单次请求工具 ${g.limits.request_tool_limit} 次 · 单会话工具 ${g.limits.session_tool_limit} 次 · 单会话 token ${g.limits.session_token_limit}</div>` : '<div class="empty">护栏数据不可用</div>'}
    <div style="margin-top:12px"><button class="btn ghost sm" data-act="reset-guard">重置计数（演示用）</button></div>
  </div>

  <div class="card">
    <h3>工具调用日志（最近 50 条）</h3>
    <div class="sub">共 ${logs.total} 条 · 失败 ${logs.failed} 条 —— 这是 Agent 的黑匣子</div>
    <table><thead><tr><th style="width:150px">时间</th><th style="width:70px">角色</th><th>工具</th><th style="width:80px">耗时</th><th style="width:90px">结果</th></tr></thead>
    <tbody>${logs.items.slice(0, 20).map(x => `<tr><td class="mono muted">${esc(x.ts)}</td><td>${esc(x.role)}</td>
      <td><code>${esc(x.tool)}</code></td><td class="num">${x.duration_ms}ms</td>
      <td>${x.ok ? '<span class="tag ok">ok</span>' : `<span class="tag no">${esc(x.error_code || 'error')}</span>`}</td></tr>`).join('') || '<tr><td colspan="5" class="muted">暂无记录</td></tr>'}</tbody></table>
  </div>`;
};

async function resetGuard() {
  const r = await api('/api/guard/reset', { method: 'POST', body: {} });
  toast(r.ok, r.ok ? '已重置' : '失败', r.ok ? '限流与去重计数已清空' : (r.data.error || {}).message, 'guard.reset');
  render();
}

/* ---------------- 接口越权测试（真实 HTTP） ---------------- */
/* 用例元数据由后端 /api/admin/security-cases 下发；这里只保留对应下标的执行器。
   非管理员连用例列表都拿不到（HTTP 403），页面直接显示无权限。 */
/* 执行器按 key 取：后端下发 SECURITY_CASES 时带 key，两侧不再靠数组下标隐式对齐，
   任一侧增删用例都不会让状态码张冠李戴。 */
const CASE_RUNNERS = {
  kp_tree: () => api('/api/kp/tree', { token: '' }),
  student_grade: (tk) => api('/api/submissions/SUB-S-007/grade', { method: 'POST', body: {}, confirm: true, token: tk }),
  student_rank: (tk) => api('/api/rank', { token: tk }),
  parent_diag: (tk) => api('/api/diagnosis/student/S-001', { token: tk }),
  parent_paper: (tk) => api('/api/papers', { method: 'POST', body: { kp_ids: ['KP-05'], n: 5 }, confirm: true, token: tk }),
  teacher_mastery: (tk) => api('/api/mastery/S-007', { method: 'POST', body: { p: 0.9 }, token: tk }),
  teacher_paper_no_confirm: (tk) => api('/api/papers', { method: 'POST', body: { kp_ids: ['KP-05'], n: 5 }, token: tk }),
  tutor_diag: (tk) => api('/api/diagnosis/student/S-010', { token: tk })
};
let SEC_CASES = [];
VIEWS.admin.test = async function () {
  const r = await api('/api/admin/security-cases');
  if (!r.ok) {
    el('app').innerHTML = `<div class="card"><h3>无权访问</h3>
      <div class="empty">接口越权测试仅管理员可用（后端返回 HTTP ${r.status}）</div></div>`;
    return;
  }
  SEC_CASES = r.data.items || [];
  el('app').innerHTML = `
  <div class="note">这些按钮调用的是<b>真实接口</b>，日志里是真实 HTTP 状态码与错误码——不是前端模拟。用例清单由后端下发。</div>
  <div class="card"><h3>接口越权测试 · 当前角色：${esc(S.user.label)}</h3>
    <div class="sub">每条用例都注明期望状态码；实际返回与期望不符会标红。</div>
    <div style="display:flex;gap:10px;flex-wrap:wrap">
      ${SEC_CASES.map((c, i) => `<button class="btn danger" data-act="run-case" data-i="${i}">${esc(c.label)}<span style="opacity:.75"> · 以${{ admin: '管理员', teacher: '老师', tutor: '辅导', student: '学生', parent: '家长' }[c.as] || '游客'}身份 · 期望 ${c.expect}</span></button>`).join('')}
    </div>
    <div style="margin-top:14px"><div class="muted" style="font-size:12.5px;margin-bottom:6px">执行日志</div>
      <div class="log" id="logbox">${S.log.length ? S.log.map(l => `<div class="${l.pass ? 'ok' : 'no'}">[${l.t}] ${l.pass ? 'PASS' : 'FAIL'} · ${esc(l.label)} → ${l.status} ${esc(l.code)} <span class="dim">${esc(l.rule || '')}</span></div>`).join('') : '<div class="dim">// 还没有记录</div>'}</div></div>
  </div>`;
};
async function runCase(i) {
  const c = SEC_CASES[i]; const run = CASE_RUNNERS[c.key];
  if (!c || !run) return;
  let tk = '';
  // 用例本身就要打 401/403，整段期间关闭"401 自动登出"，否则点第一条就被踢回登录页
  SUPPRESS_LOGOUT = true;
  try {
    if (c.as) {
      // 必须走账号密码：role 直登后门默认关闭，用 {role} 登录只会拿到 401，用例全部误判 FAIL
      const lr = await api('/api/auth/login',
        { method: 'POST', body: { account: c.as, password: '123456' }, silent: true });
      tk = lr.data && lr.data.token ? lr.data.token : '';
    }
    const r = await run(tk);
    const code = r.data && r.data.error ? r.data.error.code : 'OK';
    const rule = r.data && r.data.error ? r.data.error.rule : '';
    const pass = r.status === c.expect;
    S.log.push({ t: new Date().toTimeString().slice(0, 8), label: c.label, status: r.status, code, rule, pass });
    const lb = el('logbox');
    if (lb) lb.innerHTML = S.log.map(l => `<div class="${l.pass ? 'ok' : 'no'}">[${l.t}] ${l.pass ? 'PASS' : 'FAIL'} · ${esc(l.label)} → ${l.status} ${esc(l.code)} <span class="dim">${esc(l.rule || '')}</span></div>`).join('');
    if (lb) lb.scrollTop = lb.scrollHeight;
    toast(pass, pass ? '符合预期' : '与预期不符', `${c.label} → HTTP ${r.status} ${code}`, rule);
  } finally {
    SUPPRESS_LOGOUT = false;
  }
}

// 管理员复用教师全部业务视图，外加三个独占入口（test 已在上面定义，不能被覆盖）
Object.assign(VIEWS.admin, VIEWS.teacher);

/* ---------------- 全局事件委托 ----------------
   所有交互都走 data-act + addEventListener：不再把用户可编辑内容拼进 onclick，
   彻底消除 JS 字符串语境的注入面。 */
const ACTIONS = {
  login: d => login(d.role),
  'login-form': () => loginForm(),
  forgot: () => forgotOpen(),
  'forgot-close': () => forgotClose(),
  'forgot-fill': d => forgotFill(d.account),
  logout: () => logout(),
  relogin: () => relogin(),
  go: d => go(d.tab),
  'kp-bucket': d => goKpBucket(d.bucket),
  'kp-back': () => { location.hash = ''; render(); },
  'home-pick': () => { S.cache.homeSid = (el('homesid') || {}).value || ''; render(); },
  'build-plan': d => buildPlan(d.sid),
  'create-paper': () => doCreatePaper(),
  'no-confirm': () => tryNoConfirm(),
  grade: d => doGrade(d.sub),
  'chain-pick': () => { S.cache.chainSid = (el('chsid') || {}).value || ''; render(); },
  stu: d => { S.cache.stu = d.sid; go('stu'); },
  exam: d => goExam(d.pid),
  'back-list': () => backToList(),
  'submit-exam': () => submitExam(),
  'replan-open': d => openReplan(d.sid),
  'replan-close': () => closeReplan(),
  'replan-apply': () => applyReplan(),
  'send-agent': () => sendAgent(),
  // 取消：中断当前进行中的请求。服务端那个请求仍在后台跑完（HTTP 断开 ≠ 服务端中断），
  // 这里只负责让前端不再等待，把气泡标成"已取消"并给重试。
  'cancel-agent': () => { if (S.agentAbort) S.agentAbort.abort(); },
  // 重发：先摘掉失败/取消气泡（DOM 与 S.chat 同步删），再走正常的"上屏 → 请求"流程
  'retry-agent': () => {
    if (S.sendingAgent) return;
    let k = -1;
    for (let i = S.chat.length - 1; i >= 0; i--) {
      if (S.chat[i].state === 'failed' || S.chat[i].state === 'lost' || S.chat[i].state === 'cancelled') { k = i; break; }
    }
    if (k < 0) return;
    const raw = S.chat[k].raw || '';
    S.chat.splice(k, 1);
    render();                     // 只摘掉这一条，别的失败气泡保持原样
    if (raw) sendAgent(raw);
  },
  'new-session': () => {
    // 单会话有工具次数/token 预算：额度用完后必须能开新会话，而不是让用户刷新页面
    // 长期记忆按人保存，不随"新建会话"清空（要清得显式点「清空长期记忆」）
    S.chat = []; S.trace = []; S.sessionId = null; S.planApproval = null;
    saveSession();               // 刷新后不该把清掉的旧会话再带回来
    toast(true, '已新建会话', '上下文与工具调用计数已重置；长期记忆保留', 'session: new');
    render();
  },
  'mem-show': () => memShow(),
  'mem-clear': () => memClear(),
  'approve-plan': async () => {
    const p = S.planApproval; if (!p) return;
    const res = await fetch(API + '/api/approvals/' + encodeURIComponent(p.id) + '/approve', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'Authorization': 'Bearer ' + (S.token || '') },
      body: '{}'
    });
    if (!res.ok) { toast(false, '审批失败', '只有教师能批准学习方案'); return; }
    S.planApproval = null;
    await sendAgent(p.message, p.id);
  },
  'review-done': async d => {
    const sel = document.querySelector('[data-rate="' + d.id + '"]');
    const rating = sel ? Number(sel.value) : 3;
    const r = await api('/api/review/complete', { method: 'POST', body: { review_id: d.id, rating } });
    if (!r.ok) return toast(false, `HTTP ${r.status}`, (r.data && r.data.error && r.data.error.message) || '');
    toast(true, '复习已记录',
      `S=${r.data.stability} · ${r.data.interval_days} 天后再次到期`, 'review_complete');
    render();
  },
  'quick-ask': d => quickAsk(d.q),
  'reset-guard': () => resetGuard(),
  'run-case': d => runCase(Number(d.i)),
};
/* 启动：先恢复上次登录态（token 失效会在首个请求 401 时自动回登录页） */
loadSession();
/* change / 回车同样走委托：不再把用户可见内容拼进 onchange / onkeydown 内联串 */
document.addEventListener('change', e => {
  const t = e.target.closest('[data-change]');
  if (!t) return;
  if (t.dataset.change === 'grade-paper') { S.cache.gradePid = t.value; render(); }
  else if (t.dataset.change === 'pick-answer') { pickAnswer(t.dataset.qid, t.dataset.val); }
});
document.addEventListener('keydown', e => {
  if (e.key !== 'Enter') return;
  const t = e.target.closest('[data-enter]');
  if (!t) return;
  e.preventDefault();
  const fn = ACTIONS[t.dataset.enter];
  if (fn) fn(t.dataset);
});
document.addEventListener('click', e => {
  const t = e.target.closest('[data-act]');
  if (!t) return;
  const act = t.dataset.act;
  if (act === 'overlay') { if (e.target === t) closeReplan(); return; }
  const fn = ACTIONS[act];
  if (fn) fn(t.dataset);
});
// 账号密码表单回车提交；忘记密码弹层点遮罩关闭
document.addEventListener('keydown', e => {
  if (e.key !== 'Enter' || document.body.classList.contains('logged-in')) return;
  if (document.activeElement && /^(loginAccount|loginPwd)$/.test(document.activeElement.id)) { e.preventDefault(); loginForm(); }
});
document.addEventListener('click', e => { if (e.target && e.target.id === 'forgotWrap') forgotClose(); });

render();
