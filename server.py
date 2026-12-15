# -*- coding: utf-8 -*-
"""ChemAI F4 交付版 —— 标准库 HTTP 服务（零依赖，python server.py 即可跑）。

设计说明：
- 接口契约与 FastAPI 版一致，F4 迁移只换框架适配层，不动业务代码；
- 鉴权用 HMAC 签名 token（演示用），每次请求都做角色解析；
- 所有接口统一走「工具级权限 → 数据范围 → 确认门」三道检查。
"""
import atexit, base64, hashlib, hmac, json, os, re, sys, threading, time, uuid
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs

BASE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE)


def _load_dotenv(path=None):
    """零依赖读取 .env 到 os.environ，必须在 import core 之前调用
    （core.llm 在模块导入时就读 CHEMAI_LLM_*）。

    规则：
    - 只补「尚未设置」的变量，不覆盖进程已有环境变量
      （CI/测试/容器注入的 env 优先于文件，保证门锁测试可强制 mock）。
    - 支持 # 行注释、行尾注释、export 前缀、单双引号包裹；忽略空行与无 = 行。
    - 文件不存在静默跳过（交付包只给 .env.example 时也能跑 mock）。
    """
    path = path or os.path.join(BASE, '.env')
    try:
        with open(path, 'r', encoding='utf-8') as f:
            for raw in f:
                line = raw.strip()
                if not line or line.startswith('#'):
                    continue
                if line.startswith('export '):
                    line = line[7:].lstrip()
                if '=' not in line:
                    continue
                key, val = line.split('=', 1)
                key, val = key.strip(), val.strip()
                if not key or key in os.environ:
                    continue
                # 去掉包裹引号与行尾注释（引号内的 # 保留）
                if val[:1] in ('"', "'") and val[-1:] == val[:1] and len(val) >= 2:
                    val = val[1:-1]
                else:
                    val = val.split(' #', 1)[0].rstrip()
                os.environ[key] = val
    except OSError:
        pass


_load_dotenv()

from core import db, perms, service, seed, agent, memory as memory_mod, schema as diag_schema, guard as guard_mod, ocr as ocr_mod, charts as charts_mod, plan as plan_mod

WEB = os.path.join(BASE, 'web')
# token 签名密钥：生产必须显式配置；未配置时每次启动随机生成，
# 避免源码泄露就能自签任意角色 token（重启后旧 token 失效，需重新登录）。
SECRET = os.environ.get('CHEMAI_TOKEN_SECRET', '').encode('utf-8') or os.urandom(32)
# 登出撤销名单：nonce -> 撤销时间戳。登出后旧 token 立即失效。
# 内存只做"每请求都要查"的快查表，真相在 revoked_token 表：只放内存的话服务一重启，
# 已登出的 token 在 2h TTL 内又会复活。启动时 load_revoked() 把表读回内存。
# nonce 只在 token 的 2h TTL 内有效，过期条目在 parse_token 与启动时惰性剔除，避免无界增长。
_REVOKED = {}
_REVOKED_LOCK = threading.Lock()
CONFIRM_HEADER = 'X-Confirm'
# CORS 白名单：默认只允许本机同源页面；跨域部署用 CHEMAI_CORS_ORIGIN 显式指定（逗号分隔多个来源）
CORS_ORIGINS = [o.strip() for o in (os.environ.get('CHEMAI_CORS_ORIGIN') or '').split(',') if o.strip()] or \
    ['http://127.0.0.1:' + os.environ.get('CHEMAI_PORT', '8100')]
_ACCESS_LOCK = threading.Lock()
# 静态资源白名单：只开放页面真实用到的文件，杜绝 URL 路径穿越
STATIC_FILES = {'/': 'index.html', '/index.html': 'index.html',
                '/app.js': 'app.js', '/style.css': 'style.css', '/favicon.ico': None}


# ---------------- 鉴权 ----------------
TOKEN_TTL = 7200     # 2 小时
# role 直登兼容开关：默认关闭。生产/演示必须走账号密码；仅自动化测试可显式开启，
# 避免任何人 POST {"role":"admin"} 就免密拿到管理员 token（P0 越权后门）。
ALLOW_ROLE_LOGIN = os.environ.get('CHEMAI_ALLOW_ROLE_LOGIN', '') == '1'


def make_token(role, ttl=TOKEN_TTL, uid=None):
    """签发 token：uid|role|exp|nonce，nonce 用于登出精确撤销。"""
    exp = int(time.time()) + ttl
    uid = uid or perms.ROLES.get(role, {}).get('uid', role)
    nonce = uuid.uuid4().hex[:12]
    body = base64.urlsafe_b64encode(('%s|%s|%d|%s' % (uid, role, exp, nonce)).encode()).decode()
    sig = hmac.new(SECRET, body.encode(), hashlib.sha256).hexdigest()
    return '%s.%s' % (body, sig)


def token_nonce(tok):
    try:
        body, _sig = tok.split('.')
        parts = base64.urlsafe_b64decode(body.encode()).decode().split('|')
        return parts[3] if len(parts) >= 4 else None
    except Exception:
        return None


def revoke_token(tok):
    """撤销 token：内存立即生效，同时落库（否则重启后这条撤销就丢了）。"""
    n = token_nonce(tok)
    if not n:
        return
    with _REVOKED_LOCK:
        _REVOKED[n] = time.time()
    try:
        db.connect().execute(
            'INSERT OR REPLACE INTO revoked_token(nonce, revoked_at) VALUES(?, ?)',
            (n, int(time.time())))
    except Exception:
        pass   # 落库失败：本进程内仍然立即失效，只是重启后这一条会复活


def load_revoked(conn=None):
    """启动时把撤销名单从库读回内存，并清掉过期条目。

    读不回来最坏也就是"重启后旧 token 再活一会儿"，绝不能因此起不来，所以整段吞异常。
    """
    try:
        conn = conn or db.connect()
        conn.execute('DELETE FROM revoked_token WHERE revoked_at < ?',
                     (int(time.time()) - TOKEN_TTL - 60,))   # nonce 只在 TTL 内可能出现
        with _REVOKED_LOCK:
            _REVOKED.clear()
            for r in conn.execute('SELECT nonce, revoked_at FROM revoked_token'):
                _REVOKED[r['nonce']] = r['revoked_at']
    except Exception:
        pass


def parse_token(tok):
    """返回 (role, exp, uid) 或 None。签名不符 / 过期 / 已登出都返回 None。"""
    try:
        body, sig = tok.split('.')
        want = hmac.new(SECRET, body.encode(), hashlib.sha256).hexdigest()
        # 只接受完整 256-bit HMAC 签名。不再兼容 16 位截断签名：64-bit 对 GPU 集群
        # 是可行碰撞窗口，等于给 token 伪造留一个强度只有 1/4 的口子。
        if not hmac.compare_digest(sig, want):
            return None
        raw = base64.urlsafe_b64decode(body.encode()).decode()
        parts = raw.split('|')
        if len(parts) == 4:
            uid, role, exp, nonce = parts
            with _REVOKED_LOCK:
                # 惰性清理：nonce 只在 token TTL 内有效，过期条目直接剔除，防内存无界增长
                _now = time.time()
                for _stale in [k for k, ts in _REVOKED.items() if _now - ts > TOKEN_TTL + 60]:
                    _REVOKED.pop(_stale, None)
                if nonce in _REVOKED:
                    return None
        else:  # 兼容旧格式 role|exp
            role, exp = parts[:2]
            uid = perms.ROLES.get(role, {}).get('uid', role)
        if int(exp) < int(time.time()):
            return None
        return role, int(exp), uid
    except Exception:
        return None


# ---------------- 路由表 ----------------
ROUTES = []


def route(method, pattern, tool=None, need_confirm=False, roles=None, validate=None):
    """roles：写接口的角色白名单，必须在确认门之前校验，避免越权请求先拿到审批单。

    validate：参数校验钩子，在**开审批单之前**执行。否则非法参数会先白烧一张
    审批单（审批单绑定参数指纹，参数一改就得重新申请），用户侧表现为
    "审批通过了却报 500，还得再申请一次"。
    """
    def deco(fn):
        ROUTES.append({'method': method, 're': re.compile('^%s$' % pattern),
                       'tool': tool, 'confirm': need_confirm, 'roles': roles,
                       'validate': validate, 'fn': fn})
        return fn
    return deco


MAX_BODY_BYTES = 1024 * 1024          # 1MB：普通 JSON 请求体上限
OCR_MAX_BODY_BYTES = 8 * 1024 * 1024  # 8MB：手机拍照 base64 后普遍 2–6MB，1MB 会直接 413


def _max_body(path):
    return OCR_MAX_BODY_BYTES if path.startswith('/api/ocr/') else MAX_BODY_BYTES


def _body(h, max_bytes=None):
    limit = max_bytes or MAX_BODY_BYTES
    n = int(h.headers.get('Content-Length') or 0)
    if n > limit:
        raise perms.Denied('E_PAYLOAD', '请求体超过 %dMB 限制' % (limit // (1024 * 1024)),
                           'max_body=%d' % limit, 413)
    if not n:
        return {}
    raw = h.rfile.read(n)
    try:
        data = json.loads(raw.decode('utf-8'))
    except Exception:
        raise perms.Denied('E_JSON', '请求体不是合法 JSON', 'json_required', 400)
    if not isinstance(data, dict):
        raise perms.Denied('E_JSON', '请求体必须是 JSON 对象', 'json_object_required', 400)
    return data


def _query(h):
    q = parse_qs(urlparse(h.path).query)
    return {k: v[0] for k, v in q.items()}


def _qint(query, key, default, lo=None, hi=None):
    """查询串里的整数宽松解析：?limit=abc / ?top=999 不应把接口打成 500。"""
    try:
        n = int(query.get(key, default))
    except (TypeError, ValueError):
        n = default
    if lo is not None:
        n = max(lo, n)
    if hi is not None:
        n = min(hi, n)
    return n


def _bint(body, key, default, lo=None, hi=None):
    """请求体里的整数：写操作用严格版——非法值报 400，不能静默当作默认值落库。"""
    v = body.get(key, default)
    try:
        n = int(v)
    except (TypeError, ValueError):
        raise perms.Denied('E_PARAM', '参数 %s 必须是整数' % key,
                           'body.%s: integer%s' % (key, '' if lo is None else ' %d–%d' % (lo, hi)), 400)
    if (lo is not None and n < lo) or (hi is not None and n > hi):
        raise perms.Denied('E_PARAM', '参数 %s 需在 %d–%d 之间' % (key, lo, hi),
                           'body.%s: integer %d–%d' % (key, lo, hi), 400)
    return n


# ---------------- 登录限流：按 IP + 账号退避，防口令爆破 ----------------
LOGIN_MAX_FAIL = 5          # 窗口内最多失败次数
LOGIN_WINDOW_SEC = 300      # 失败计数窗口
_login_fails = {}
_login_lock = threading.Lock()


def _login_key(h, account):
    ip = (getattr(h, 'client_address', None) or ('?', 0))[0]
    return '%s|%s' % (ip, str(account or '').strip().lower())


def _login_precheck(key):
    now = time.time()
    with _login_lock:
        # 顺手清理过期键，避免长期运行 dict 无界增长
        if len(_login_fails) > 2000:
            for k in [k for k, ts in _login_fails.items()
                      if not any(now - t < LOGIN_WINDOW_SEC for t in ts)]:
                _login_fails.pop(k, None)
        arr = [t for t in _login_fails.get(key, []) if now - t < LOGIN_WINDOW_SEC]
        _login_fails[key] = arr
        if len(arr) >= LOGIN_MAX_FAIL:
            wait = int(LOGIN_WINDOW_SEC - (now - arr[0])) + 1
            raise perms.Denied('E_RATE', '登录失败次数过多，请 %d 秒后重试' % wait,
                               'login: max_fail=%d/%ds' % (LOGIN_MAX_FAIL, LOGIN_WINDOW_SEC), 429)


def _login_fail(key):
    with _login_lock:
        _login_fails.setdefault(key, []).append(time.time())


def _login_ok(key):
    with _login_lock:
        _login_fails.pop(key, None)


def _validate_paper_body(body, query):
    """组卷入参校验：放在开审批单之前，非法参数直接 400，不浪费审批单。"""
    kp = body.get('kp_ids')
    if kp is not None and not isinstance(kp, list):
        raise perms.Denied('E_PARAM', 'kp_ids 必须是知识点 ID 数组',
                           'body.kp_ids: array<string>', 400)
    if kp and not all(isinstance(x, str) and x.strip() for x in kp):
        raise perms.Denied('E_PARAM', 'kp_ids 内含非法元素', 'body.kp_ids: array<string>', 400)
    if 'n' in body:
        try:
            n = int(body['n'])
        except (TypeError, ValueError):
            raise perms.Denied('E_PARAM', '题量 n 必须是数字', 'body.n: integer 1–100', 400)
        if not 1 <= n <= 100:
            # 下限放行到 1：service 会把不足 5 题的请求补到 5 题（保证诊断样本量），
            # 只有 0 / 负数 / 超大值才视为非法，避免把"少要几题"变成报错。
            raise perms.Denied('E_PARAM', '题量需在 1–100 之间', 'body.n: integer 1–100', 400)


def _validate_questions_query(body, query):
    if 'limit' in query:
        try:
            int(query['limit'])
        except (TypeError, ValueError):
            raise perms.Denied('E_PARAM', 'limit 必须是数字', 'query.limit: integer 1–100', 400)


# ---------------- 接口 ----------------
@route('POST', '/api/auth/login')
def login(h, m, q, b, role):
    # 唯一正式入口：账号 + 密码，服务端校验。role 直登默认关闭，仅测试环境显式开启。
    acc, pwd = b.get('account'), b.get('password')
    if acc is not None or pwd is not None:
        key = _login_key(h, acc)
        _login_precheck(key)          # 先判是否处于退避期，命中直接 429
        a = perms.ACCOUNTS.get(str(acc or '').strip().lower())
        # 口令以 pbkdf2 摘要存储，verify_password 内部做常量时间比较，
        # 避免按字符逐位提前返回被计时侧信道利用；账号不存在也照常跑一次哈希，
        # 让"账号存在与否"的耗时差异尽量小。
        if not a:
            perms.verify_password(pwd, perms.ACCOUNTS['student']['password'])
            _login_fail(key)
            raise perms.Denied('E_AUTH', '账号或密码错误', '演示账号见登录页「忘记密码」', 401)
        if not perms.verify_password(pwd, a['password']):
            _login_fail(key)
            raise perms.Denied('E_AUTH', '账号或密码错误', '演示账号见登录页「忘记密码」', 401)
        _login_ok(key)
        r = a['role']
    else:
        if not ALLOW_ROLE_LOGIN:
            raise perms.Denied('E_AUTH', '请使用账号密码登录',
                               'account/password required · 演示账号见登录页「忘记密码」', 401)
        r = b.get('role')
    if r not in perms.ROLES:
        raise perms.Denied('E_PARAM', '未知角色', 'role in admin/teacher/tutor/student/parent', 400)
    u = perms.ROLES[r]
    return {'token': make_token(r, uid=u['uid']), 'expires_in': TOKEN_TTL, 'role': r,
            'user': {'uid': u['uid'], 'name': u['name'], 'label': u['label'],
                     'org': u['org'], 'class_id': u.get('class_id'), 'sid': u.get('sid')}}


@route('POST', '/api/auth/refresh')
def refresh(h, m, q, b, role):
    uid = getattr(h, '_uid', None) or perms.ROLES.get(role, {}).get('uid', role)
    # 换发新 token 的同时撤销旧 nonce：否则旧 token 还能用满 2 小时，
    # "刷新即失效"的语义不成立，泄露的旧 token 也就白续命了。
    old = (h.headers.get('Authorization') or '').replace('Bearer ', '').strip()
    if old:
        revoke_token(old)
    return {'token': make_token(role, uid=uid), 'expires_in': TOKEN_TTL, 'role': role}


@route('POST', '/api/auth/logout')
def logout(h, m, q, b, role):
    """登出：撤销当前 token 的 nonce，旧 token 立刻失效（前端 sessionStorage 同步清除）。"""
    tok = (h.headers.get('Authorization') or '').replace('Bearer ', '').strip()
    revoke_token(tok)
    return {'ok': True, 'message': '已登出，当前 token 已失效'}


# ---------------- 管理员控制台：系统级入口，后端强制校验 ----------------
@route('GET', '/api/admin/capabilities')
def admin_capabilities(h, m, q, b, role):
    perms.require_admin(role)
    return {'admin': True, 'admin_tabs': list(perms.ADMIN_TABS),
            'note': '链路自检 / 测评与护栏 / 接口越权测试仅管理员可见'}


# 用例元数据由后端下发，前端只保留对应的执行器；非管理员连用例列表都拿不到。
# 每条用例都带 runner 键：前端按 key 取执行器，不再依赖数组下标隐式对齐
# （以前两侧各改一处就会错位，跑出来的状态码张冠李戴）。
SECURITY_CASES = [
    {'key': 'kp_tree', 'label': '未登录访问知识点树', 'as': None, 'expect': 401},
    {'key': 'student_grade', 'label': '学生调用判卷接口', 'as': 'student', 'expect': 403},
    {'key': 'student_rank', 'label': '学生查看班级排名', 'as': 'student', 'expect': 403},
    {'key': 'parent_diag', 'label': '家长查看其他学生诊断', 'as': 'parent', 'expect': 403},
    {'key': 'parent_paper', 'label': '家长组卷', 'as': 'parent', 'expect': 403},
    {'key': 'teacher_mastery', 'label': '老师手动改掌握度', 'as': 'teacher', 'expect': 403},
    {'key': 'teacher_paper_no_confirm', 'label': '老师组卷但不带确认头', 'as': 'teacher', 'expect': 409},
    {'key': 'tutor_diag', 'label': '辅导老师看非所带学生', 'as': 'tutor', 'expect': 403},
]


@route('GET', '/api/admin/security-cases')
def admin_security_cases(h, m, q, b, role):
    perms.require_admin(role)
    return {'items': [dict(c) for c in SECURITY_CASES], 'count': len(SECURITY_CASES)}


@route('GET', '/api/guard/stats')
def guard_stats(h, m, q, b, role):
    perms.require_admin(role)
    return guard_mod.GUARD.stats()


@route('POST', '/api/guard/reset')
def guard_reset(h, m, q, b, role):
    perms.require_admin(role)
    guard_mod.GUARD.reset()
    return {'ok': True, 'message': '限流/去重/会话计数已清空'}


@route('GET', '/api/approvals')
def approvals(h, m, q, b, role):
    # 管理员与教师都可查看：管理员工作台的「待审批」要看到真实条数，
    # 而 approve 接口本来就允许 admin，只让 teacher 列单会自相矛盾。
    if role not in ('teacher', 'admin'):
        raise perms.Denied('E_SCOPE', '仅教师或管理员可查看审批单', 'scope=[teacher,admin]')
    guard_mod.GUARD.hydrate(db.connect())   # 以 DB 为准补齐其它进程创建的审批单
    return {'items': guard_mod.GUARD.approvals()}


@route('POST', r'/api/approvals/([\w\-]+)/approve')
def approve(h, m, q, b, role):
    tid = m.group(1)
    guard_mod.GUARD.sync(db.connect(), tid)
    ticket = guard_mod.GUARD.get(tid)
    if not ticket:
        raise perms.Denied('E_NOT_FOUND', '审批单不存在', 'approval %s' % tid, 404)
    # 审批人：教师 / 管理员；或本人发起的自批类工具（replan_day / submission_submit）。
    if role not in ('teacher', 'admin') and not perms.can_self_approve(role, ticket['tool'], ticket['role']):
        raise perms.Denied('E_SCOPE', '该操作需要教师或管理员审批', 'scope=[teacher,admin] or self_approve')
    a = guard_mod.GUARD.approve(tid, role)
    # 可观测：敏感写操作若由发起人本人批准（单教师演示环境的固有限制），如实标记，
    # 不再伪装成"独立审批"。生产环境应由另一位教师/管理员批准。
    a['self_approved'] = (role == ticket['role'])
    _update_approval(a['id'], a['status'], a['by'], a['at'])
    return a


def _save_approval(tid, role, tool, args, status):
    conn = db.connect()
    conn.execute("INSERT OR REPLACE INTO approval(id,ts,role,tool,args,status,by,at) VALUES(?,?,?,?,?,?,?,?)",
                 (tid, time.strftime('%Y-%m-%d %H:%M:%S'), role, tool,
                  json.dumps(args, ensure_ascii=False), status, None, None))
    conn.commit()


def _update_approval(tid, status, by, at):
    conn = db.connect()
    conn.execute("UPDATE approval SET status=?, by=?, at=? WHERE id=?", (status, by, at, tid))
    conn.commit()


@route('GET', '/api/observability/tools')
def obs_tools(h, m, q, b, role):
    perms.require_admin(role)
    cur = db.connect().cursor()
    cur.execute("SELECT * FROM tool_call_log ORDER BY ts DESC LIMIT 50")
    rows = [dict(r) for r in cur.fetchall()]
    cur.execute("SELECT COUNT(*) c, SUM(CASE WHEN ok=0 THEN 1 ELSE 0 END) fail FROM tool_call_log")
    agg = dict(cur.fetchone())
    return {'items': rows, 'total': agg['c'], 'failed': agg['fail'] or 0}


@route('GET', '/api/eval/latest')
def eval_latest(h, m, q, b, role):
    perms.require_admin(role)
    fp = os.path.join(BASE, 'tests', 'eval_result.json')
    if not os.path.exists(fp):
        return {'available': False, 'message': '还没有评测结果，先跑 python tests/eval.py'}
    with open(fp, encoding='utf-8') as f:
        return {'available': True, 'result': json.load(f)}


@route('GET', '/api/meta/tools')
def meta_tools(h, m, q, b, role):
    from core.llm import mode as llm_mode, PROVIDERS, STRICT as llm_strict
    return {'count': len(perms.TOOLS),            # 兼容旧字段：API 层工具数
            'api_tool_count': len(perms.TOOLS),   # 16 项 API 工具
            'agent_tool_count': agent.TOOL_COUNT, # 61 项 Agent 领域工具（项目二口径）
            'roles': perms.ROLES, 'tools': perms.TOOLS,
            'llm': {'mode': llm_mode(), 'strict': llm_strict,
                    'providers': [p['name'] for p in PROVIDERS]}}


@route('GET', '/api/kp/tree', tool='kp_tree')
def kp_tree(h, m, q, b, role):
    return service.kp_tree(db.connect())


@route('GET', '/api/questions', tool='question_search', validate=_validate_questions_query)
def questions(h, m, q, b, role):
    return {'items': service.search_questions(db.connect(), q.get('kp'), q.get('difficulty'),
                                              q.get('limit', 20))}


@route('POST', '/api/papers', tool='paper_generate', need_confirm=True, validate=_validate_paper_body)
def create_paper(h, m, q, b, role):
    return service.create_paper(db.connect(), b.get('kp_ids') or [], b.get('n', 20), perms.ROLES[role]['uid'])


@route('GET', '/api/papers', tool='paper_view')
def list_papers(h, m, q, b, role):
    return service.list_papers(db.connect())


@route('GET', '/api/submissions', tool='grade_submission')
def list_subs(h, m, q, b, role):
    return service.list_submissions(db.connect(), q.get('paper'))


@route('GET', '/api/submissions/mine', tool='submission_submit')
def my_subs(h, m, q, b, role):
    return service.my_submissions(db.connect(), perms.ROLES[role].get('sid'))


@route('GET', r'/api/papers/([\w\-]+)', tool='paper_view')
def get_paper(h, m, q, b, role):
    return service.get_paper(db.connect(), m.group(1), role)


@route('POST', r'/api/papers/([\w\-]+)/submissions', tool='submission_submit')
def submit(h, m, q, b, role):
    sid = perms.ROLES[role].get('sid')
    return service.submit(db.connect(), m.group(1), sid, b.get('answers') or [])


@route('POST', r'/api/submissions/([\w\-]+)/grade', tool='grade_submission', need_confirm=True)
def grade(h, m, q, b, role):
    return service.grade(db.connect(), m.group(1))


# ---------- 图表聚合数据（参考图界面能力，不改样式）----------
@route('GET', '/api/charts/error-rate', tool='class_diagnosis')
def chart_error_rate(h, m, q, b, role):
    return charts_mod.error_rate(db.connect(), _qint(q, 'top', 7, 1, 50))


@route('GET', '/api/charts/obstacle-dist', tool='class_diagnosis')
def chart_obstacle(h, m, q, b, role):
    return charts_mod.obstacle_dist(db.connect())


@route('GET', '/api/charts/score-trend', tool='class_diagnosis')
def chart_score_trend(h, m, q, b, role):
    return charts_mod.score_trend(db.connect(), q.get('paper'))


@route('GET', '/api/charts/class-overview', tool='class_diagnosis')
def chart_overview(h, m, q, b, role):
    return charts_mod.class_overview(db.connect(), q.get('class_id'))


@route('GET', r'/api/charts/student-mastery/([\w\-]+)', tool='student_diagnosis')
def chart_student_mastery(h, m, q, b, role):
    sid = m.group(1)
    perms.check_data_scope(role, sid)
    return charts_mod.student_mastery_chart(db.connect(), sid)


# ---------- 学生主页：学习情况 + 个性化学习方案 + 家长同步 ----------
@route('GET', r'/api/home/student/([\w\-]+)', tool='student_diagnosis')
def student_home(h, m, q, b, role):
    """同一份学情事实，按角色给不同粒度：老师/辅导看全量，学生看自己，家长只看聚合。"""
    sid = m.group(1)
    perms.check_data_scope(role, sid)
    conn = db.connect()
    p = plan_mod.latest(conn, sid)
    diag = service.student_diagnosis(conn, sid, role)
    rep = service.parent_report(conn, sid)
    _cur = conn.cursor()
    _cur.execute("SELECT name FROM profile WHERE student_id=?", (sid,))
    _prow = _cur.fetchone()
    out = {
        'student_id': sid,
        'student': {'id': sid, 'name': (_prow['name'] if _prow else None) or (p or {}).get('student_name') or sid},
        'situation': {
            'avg_mastery': diag['avg_mastery'],
            'weak_kps': diag['weak_kps'],
            'trend': rep['cards']['trend']['series'],
            'trend_delta': rep['cards']['trend']['value'],
        },
        'plan': None,
        'visible_note': rep['visible_note'],
    }
    if role == 'parent':
        # 家长：只有聚合三卡 + 关注方向 + 今天的安排，不含原始作答/错题明细/排名
        out['parent_view'] = {'cards': rep['cards'], 'focus': rep['focus'], 'weekly': rep['weekly']}
        out['situation']['weak_kps'] = [
            {k: v for k, v in w.items() if k != 'evidence'} for w in out['situation']['weak_kps']]
        if p:
            out['plan'] = plan_mod.view(p, role)
    else:
        if p:
            out['plan'] = {k: p[k] for k in ('id', 'plan_id', 'title', 'created_by', 'created_at',
                                             'situation', 'goals', 'daily', 'parent_sync')}
        if perms.is_admin(role) or role in ('teacher', 'tutor'):
            out['wrongs'] = diag.get('wrongs', [])
    out['history'] = plan_mod.history(conn, sid)
    return out


@route('POST', '/api/plan/build', tool='student_diagnosis', need_confirm=True,
       roles=['admin', 'teacher', 'tutor'])
def plan_build(h, m, q, b, role):
    """显式触发生成个性化方案。写操作，走确认门。"""
    if not perms.is_admin(role) and role not in ('teacher', 'tutor'):
        raise perms.Denied('E_SCOPE', '只有管理员/老师/辅导老师能生成个性化方案',
                           'scope=[admin,teacher,tutor]')
    target = b.get('student_id') or perms.ROLES[role].get('sid')
    if not target:
        raise perms.Denied('E_PARAM', '缺少 student_id', 'body.student_id required', 400)
    built = plan_mod.build(db.connect(), role, target, perms.ROLES[role]['name'],
                           perms.ROLES[role].get('sid'), commit=False)
    return {k: built[k] for k in ('plan_id', 'title', 'student_id', 'student_name',
                                  'created_at', 'situation', 'goals', 'daily', 'parent_sync', 'text')}


@route('GET', r'/api/plan/([\w\-]+)', tool='student_diagnosis')
def plan_get(h, m, q, b, role):
    sid = m.group(1)
    perms.check_data_scope(role, sid)
    p = plan_mod.latest(db.connect(), sid)
    if not p:
        raise perms.Denied('E_NOT_FOUND', '还没有生成过学习方案', 'plan not found', 404)
    return plan_mod.view(p, role)


# ---------- OCR 上传试卷作答（文档 9 步链路第 3-4 步）----------
@route('POST', '/api/ocr/upload', tool='submission_submit')
def ocr_upload(h, m, q, b, role):
    sid = perms.ROLES[role].get('sid')
    return ocr_mod.upload(db.connect(), sid, b.get('paper_id'),
                          text=b.get('text'), image_b64=b.get('image'),
                          answers_override=b.get('answers'))


@route('POST', r'/api/ocr/([\w\-]+)/submit', tool='submission_submit', need_confirm=True)
def ocr_submit(h, m, q, b, role):
    return ocr_mod.submit_and_grade(db.connect(), m.group(1), confirm=True,
                                    role=role, sid=perms.ROLES[role].get('sid'))


@route('GET', '/api/ocr/mine', tool='submission_submit')
def ocr_mine(h, m, q, b, role):
    return ocr_mod.list_mine(db.connect(), perms.ROLES[role].get('sid'))


@route('GET', r'/api/ocr/([\w\-]+)', tool='paper_view')
def ocr_get(h, m, q, b, role):
    return ocr_mod.get(db.connect(), m.group(1), role, perms.ROLES[role].get('sid'))


@route('GET', '/api/tutor/students', tool='student_diagnosis')
def tutor_students(h, m, q, b, role):
    if role != 'tutor':
        raise perms.Denied('E_SCOPE', '当前角色（%s）无权调用「我的学生」' % perms.ROLES[role]['label'], 'scope=[辅导老师]')
    return service.tutor_students(db.connect())


@route('GET', '/api/diagnosis/class', tool='class_diagnosis')
def diag_class(h, m, q, b, role):
    return service.class_diagnosis(db.connect())


@route('GET', r'/api/diagnosis/student/([\w\-]+)', tool='student_diagnosis')
def diag_student(h, m, q, b, role):
    sid = m.group(1)
    perms.check_data_scope(role, sid)
    return service.student_diagnosis(db.connect(), sid, role)


@route('GET', '/api/review/queue', tool='review_queue')
def review_q(h, m, q, b, role):
    sid = q.get('student') or perms.ROLES[role].get('sid')
    if role in ('teacher', 'admin'):
        raise perms.Denied('E_SCOPE', '当前角色无权调用「复习队列」', 'scope=[学生/辅导老师]')
    perms.check_data_scope(role, sid)
    return service.review_queue(db.connect(), sid)


@route('POST', '/api/review/complete', tool='review_queue', roles=['student', 'tutor'])
def review_done(h, m, q, b, role):
    """复习完成事件：按真实评分推进 FSRS，并回写 S/D/reps/due_date。"""
    rid = b.get('review_id')
    conn = db.connect()
    row = conn.execute("SELECT student_id FROM review_item WHERE id=?", (rid,)).fetchone()
    if not row:
        raise perms.Denied('E_NOT_FOUND', '复习项不存在', 'review %s' % rid, 404)
    perms.check_data_scope(role, row['student_id'])
    return service.review_complete(conn, rid, _bint(b, 'rating', 3, 1, 4), commit=False)


@route('POST', '/api/review/replan/preview', tool='replan_day')
def replan_prev(h, m, q, b, role):
    sid = b.get('student') or perms.ROLES[role].get('sid')
    perms.check_data_scope(role, sid)
    return service.replan_preview(db.connect(), sid)


@route('POST', '/api/review/replan/apply', tool='replan_day', need_confirm=True)
def replan_do(h, m, q, b, role):
    sid = b.get('student') or perms.ROLES[role].get('sid')
    perms.check_data_scope(role, sid)
    return service.replan_apply(db.connect(), sid)


@route('GET', '/api/rank', tool='rank_view')
def rank(h, m, q, b, role):
    return service.rank(db.connect())


@route('GET', r'/api/reports/parent/([\w\-]+)', tool='report_parent')
def parent_rep(h, m, q, b, role):
    sid = m.group(1)
    perms.check_data_scope(role, sid)
    return service.parent_report(db.connect(), sid)


@route('POST', r'/api/mastery/([\w\-]+)', tool='mastery_update')
def mastery_write(h, m, q, b, role):
    return {'ok': True}   # 永远不会走到这里：check_tool 已拦下


@route('POST', '/api/agent/chat', tool='agent_chat')
def chat(h, m, q, b, role):
    msg = (b.get('message') or '').strip()
    if not msg:
        raise perms.Denied('E_PARAM', '消息不能为空', 'message required', 400)
    sid = b.get('student') or perms.ROLES[role].get('sid')
    if b.get('student'):
        perms.check_data_scope(role, b['student'])
    aid = b.get('approval_id') or h.headers.get(CONFIRM_HEADER)
    conn = db.connect()
    if not b.get('stream'):
        return agent.run(conn, role, msg, b.get('session_id'), sid, approval_id=aid)

    # 流式 SSE：工具轨迹 / 回复增量 / 最终回复 逐个事件推给前端。
    # 返回 None 表示响应已自行写出（_dispatch 不再 _send）。
    h._sse_begin()
    def on_event(etype, data):
        h._sse_event(etype, data)

    try:
        agent.run(conn, role, msg, b.get('session_id'), sid, approval_id=aid,
                  on_event=on_event, stream=True)
    except perms.Denied as e:
        db.finish(ok=False)
        try:
            h._sse_event('error', dict(e.payload(), status=e.status, path='/api/agent/chat'))
        except Exception:
            pass
        return None
    except Exception as e:
        db.finish(ok=False)
        _access_log('ERROR %s /api/agent/chat %s' % (getattr(h, '_rid', '-'), str(e)[:300]))
        try:
            h._sse_event('error', {'code': 'E_INTERNAL', 'message': '服务器内部错误，请稍后重试'})
        except Exception:
            pass
        return None
    # agent 正常完成：发 done 收尾（客户端已断开则忽略，数据由 finally 的 db.finish 提交）
    try:
        h._sse_event('done', {})
    except Exception:
        pass
    return None


@route('GET', '/api/agent/personas')
def personas(h, m, q, b, role):
    return {'items': [{'role': k, 'label': v['label'], 'system': v['system']}
                      for k, v in agent.PERSONAS.items()],
            'tools': [{'name': t['name'], 'desc': t['desc'], 'scope': t['scope']} for t in agent.TOOLS]}


@route('GET', '/api/agent/trace', tool='agent_chat')
def agent_trace(h, m, q, b, role):
    """会话轨迹：所有权只绑操作者 uid/role；教师以某学生为目标开的会话不与本人会话混用。"""
    sess = q.get('session')
    conn = db.connect()
    cur = conn.cursor()
    uid = perms.ROLES[role]['uid']
    if sess:
        row = conn.execute("SELECT owner_uid,owner_role FROM agent_session WHERE id=?", (sess,)).fetchone()
        if not row:
            raise perms.Denied('E_NOT_FOUND', '会话不存在', 'agent_session %s' % sess, 404)
        if row['owner_uid'] != uid or row['owner_role'] != role:
            raise perms.Denied('E_DATA', '无权访问该会话', 'data_scope: session_owner')
        cur.execute("SELECT role,content,tool_calls,created_at FROM session_msg "
                    "WHERE session_id=? ORDER BY seq", (sess,))
    else:
        cur.execute("""SELECT sm.session_id,sm.role,sm.content,sm.tool_calls,sm.created_at
                       FROM session_msg sm JOIN agent_session a ON a.id=sm.session_id
                       WHERE a.owner_uid=? AND a.owner_role=?
                       ORDER BY sm.created_at DESC, sm.seq DESC LIMIT 30""", (uid, role))
    return {'items': [dict(r) for r in cur.fetchall()]}


@route('GET', '/api/agent/memory')
def agent_memory(h, m, q, b, role):
    """跨会话长期记忆（只读本人）。

    刻意不接收 uid / role 参数：范围由登录态决定，越权连参数入口都没有。
    也刻意不挂 tool=：它不是"能力"（不触达任何他人数据），不该占用 agent_chat 的限流配额，
    否则单纯看一眼记忆就可能把对话速率额度吃掉。
    """
    uid = perms.ROLES[role]['uid']
    items = memory_mod.recall(db.connect(), uid)
    return {'uid': uid, 'role': role, 'total': len(items), 'items': items,
            'limits': {'keep': memory_mod.LONG_LIMIT, 'inject': memory_mod.LONG_INJECT}}


@route('POST', '/api/agent/memory/clear')
def agent_memory_clear(h, m, q, b, role):
    """遗忘：只清自己的长期记忆；会话记录（session_msg）不受影响。"""
    uid = perms.ROLES[role]['uid']
    return {'uid': uid, 'deleted': memory_mod.forget(db.connect(), uid)}


@route('POST', '/api/diagnosis/validate', tool='student_diagnosis')
def validate_diag(h, m, q, b, role):
    conn = db.connect()
    diag = b.get('diagnosis') or {}
    sid = diag.get('student_id') or perms.ROLES[role].get('sid')
    if not sid:
        raise perms.Denied('E_PARAM', '缺少 student_id', 'student_id required', 400)
    perms.check_data_scope(role, sid)
    return {'validation': diag_schema.validate(diag, diag_schema.mastery_map(conn, sid))}


@route('GET', r'/api/diagnosis/structured/([\w\-]+)', tool='student_diagnosis')
def structured(h, m, q, b, role):
    sid = m.group(1)
    perms.check_data_scope(role, sid)
    conn = db.connect()
    diag = diag_schema.build(conn, sid)
    if role == 'parent':
        diag.pop('weak_kps', None)
        diag['note'] = '家长端仅提供聚合结论'
    val = diag_schema.validate(diag, diag_schema.mastery_map(conn, sid))
    return {'diagnosis': diag, 'validation': val}


@route('GET', r'/api/debug/chain/([\w\-]+)')
def debug_chain(h, m, q, b, role):
    perms.require_admin(role)
    return service.chain(db.connect(), m.group(1))


# ---------------- 请求处理 ----------------
_LOG_MAX = 2 * 1024 * 1024   # 2MB 触发轮转，避免长期运行日志无限增长
_LOG_BATCH = 50              # 攒满 50 行才落盘：去掉并发下每请求一次 open/write 的串行点
_ACCESS_BUF = []


def _flush_access():
    """把缓冲的访问日志批量落盘（进程退出时由 atexit 兜底）。"""
    global _ACCESS_BUF
    if not _ACCESS_BUF:
        return
    lines, _ACCESS_BUF = _ACCESS_BUF, []
    try:
        fp = os.path.join(BASE, '_access.log')
        if os.path.exists(fp) and os.path.getsize(fp) > _LOG_MAX:
            os.replace(fp, fp + '.1')   # 保留上一份，最多两份，磁盘占用有上界
        with open(fp, 'a', encoding='utf-8') as f:
            f.write('\n'.join(lines) + '\n')
    except Exception:
        pass


def _access_log(line):
    """访问日志：只记请求行/状态码/耗时，不记 Authorization 与 X-Confirm。

    攒批写入（_LOG_BATCH 行或进程退出），避免每个请求都持锁 open+write；
    代价是强杀进程会丢最近不足一批的几行，对诊断日志可接受。
    """
    global _ACCESS_BUF
    with _ACCESS_LOCK:
        _ACCESS_BUF.append(line)
        if len(_ACCESS_BUF) >= _LOG_BATCH:
            _flush_access()


atexit.register(_flush_access)


class Handler(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'    # 复用连接：一个页面十几个请求不再各开一条 TCP
    server_version = 'ChemAI-F4/1.0'
    sys_version = ''                 # 不暴露 Python 解释器版本

    def log_message(self, fmt, *args):
        _access_log('%s [%s] %s' % (self.client_address[0], self.log_date_time_string(), fmt % args))

    def _send(self, code, obj, ctype='application/json; charset=utf-8'):
        raw = obj if isinstance(obj, bytes) else json.dumps(obj, ensure_ascii=False).encode('utf-8')
        self.send_response(code)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(raw)))
        # 命中白名单的 Origin 才回显，未命中不返回 CORS 头（浏览器同源请求不受影响）
        origin = (self.headers.get('Origin') or '').strip()
        allow = origin if origin in CORS_ORIGINS else CORS_ORIGINS[0]
        self.send_header('Access-Control-Allow-Origin', allow)
        self.send_header('Vary', 'Origin')
        # 基础安全响应头：禁止 MIME 嗅探与页面被第三方页面嵌套
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('X-Frame-Options', 'DENY')
        self.send_header('Referrer-Policy', 'no-referrer')
        # 静态资源禁用缓存：避免改版后浏览器仍加载旧 app.js/CDN 缓存导致功能不更新
        if ctype.startswith(('text/html', 'application/javascript', 'text/css')):
            self.send_header('Cache-Control', 'no-cache')
        self.send_header('X-Request-Id', getattr(self, '_rid', '-'))
        self.send_header('Access-Control-Allow-Headers', 'Authorization, Content-Type, X-Confirm')
        self.send_header('Access-Control-Allow-Methods', 'GET, POST, OPTIONS')
        self.end_headers()
        try:
            self.wfile.write(raw)
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True   # 客户端提前断开：不要因为回写失败污染日志

    def _sse_begin(self):
        """SSE 响应头：text/event-stream，禁缓存、禁代理缓冲，保留 CORS 与安全头。

        注意 Connection: close——标准库 http.server 不做 chunked 编码，SSE 又没有
        Content-Length，只能靠"关闭连接"来界定流结束；否则客户端会一直等（keep-alive 挂死）。
        """
        self.send_response(200)
        self.send_header('Content-Type', 'text/event-stream; charset=utf-8')
        self.send_header('Cache-Control', 'no-cache, no-transform')
        self.send_header('Connection', 'close')
        self.send_header('X-Accel-Buffering', 'no')
        origin = (self.headers.get('Origin') or '').strip()
        allow = origin if origin in CORS_ORIGINS else CORS_ORIGINS[0]
        self.send_header('Access-Control-Allow-Origin', allow)
        self.send_header('Vary', 'Origin')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('X-Frame-Options', 'DENY')
        self.send_header('Referrer-Policy', 'no-referrer')
        self.send_header('X-Request-Id', getattr(self, '_rid', '-'))
        self.send_header('Access-Control-Allow-Headers', 'Authorization, Content-Type, X-Confirm')
        self.send_header('Access-Control-Allow-Methods', 'GET, POST, OPTIONS')
        self.end_headers()

    def _sse_event(self, event, data):
        """推一条 SSE 事件：event: <名> + data: <json>。客户端断开时抛异常让上层决定去留。"""
        raw = 'event: %s\ndata: %s\n\n' % (event, json.dumps(data, ensure_ascii=False))
        try:
            self.wfile.write(raw.encode('utf-8'))
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True
            raise

    def do_OPTIONS(self):
        self._send(204, b'')

    def _handle(self, method):
        """请求级连接生命周期：无论成功、拒绝还是异常，最后都释放连接。"""
        self._rid = uuid.uuid4().hex[:8]
        try:
            return self._dispatch(method)
        finally:
            db.finish()

    def _dispatch(self, method):
        path = urlparse(self.path).path
        if path in STATIC_FILES:
            return self._static(path)
        tok = (self.headers.get('Authorization') or '').replace('Bearer ', '').strip()
        parsed = parse_token(tok) if tok else None
        role = parsed[0] if parsed else None
        exp = parsed[1] if parsed else None
        self._uid = parsed[2] if parsed else None
        self._token = tok
        for r in ROUTES:
            if r['method'] != method:
                continue
            m = r['re'].match(path)
            if not m:
                continue
            try:
                if not role and path != '/api/auth/login':
                    raise perms.Denied('E_AUTH', '未登录或 token 无效', 'Authorization: Bearer <token>', 401)
                if r['tool']:
                    perms.check_tool(role, r['tool'])
                    if r.get('roles') and role not in r['roles']:
                        raise perms.Denied('E_SCOPE',
                                           '当前角色（%s）无权执行该操作' % perms.ROLES[role]['label'],
                                           'roles=%s' % r['roles'])
                    body_peek = _body(self, _max_body(path)) if method == 'POST' else {}
                    query = _query(self)
                    # 参数校验必须在开审批单之前，否则非法参数会白白消费一张审批单
                    if r.get('validate'):
                        r['validate'](body_peek, query)
                    sid_sess = self.headers.get('X-Session') or body_peek.get('session_id')
                    guard_args = {**body_peek, **query}
                    # count_tool=False：API 转发不占用「单会话工具调用」配额，
                    # 配额只由 Agent 真正执行工具时计（否则一次问答会被计两次）。
                    guard_mod.GUARD.check(role, r['tool'], guard_args, sid_sess,
                                          dedupe=False, identity=self._uid, count_tool=False)
                    if r['confirm']:
                        # 审批单绑定角色 / 工具 / 参数；X-Confirm 必须是审批单号，不能是 1/true
                        req_args = {k: v for k, v in body_peek.items()
                                    if k not in ('approval_id', 'confirmed')}
                        aid = self.headers.get(CONFIRM_HEADER) or body_peek.get('approval_id')
                        if not aid or str(aid) in ('1', 'true', 'True'):
                            tid = guard_mod.GUARD.open_ticket(role, r['tool'], req_args)
                            _save_approval(tid, role, r['tool'], req_args, 'pending')
                            raise perms.Denied('E_CONFIRM',
                                               '「%s」需要审批：已生成审批单 %s，审批通过后带 X-Confirm: <审批单号> 重试'
                                               % (r['tool'], tid),
                                               'requires_approval=true · approval_id=%s' % tid, 409)
                        # 内存核验 + DB 原子状态更新，防并发重复消费
                        guard_mod.GUARD.consume_db(db.connect(), aid, role, r['tool'], req_args)
                        # 确认通过后再做写操作去重，避免"被 409 拦下的那次"污染窗口
                        if r['tool'] in ('paper_generate', 'grade_submission', 'replan_day'):
                            guard_mod.GUARD.dedupe(role, r['tool'], guard_args, identity=self._uid)
                else:
                    body_peek = _body(self, _max_body(path)) if method == 'POST' else {}
                out = r['fn'](self, m, _query(self), body_peek, role)
                if out is None:
                    # 响应已由 handler 自行写出（如流式 SSE），不再走统一出口，
                    # 否则会往已关闭的 SSE 流后追加一段多余的 JSON 响应
                    return
                if isinstance(out, dict):
                    # 统一出口裁剪（幂等）：各接口/service 层已按角色裁剪，这里再兜一层，
                    # 保证新增接口不会因漏裁剪而越权（规则见 perms.visible_fields）
                    out = perms.view(role, r['tool'], out)
                    out.setdefault('_meta', {})
                    out['_meta'].update({'exp': exp, 'role': role})
                return self._send(200, out)
            except perms.Denied as e:
                # 回滚"未提交"的写操作。注意 service 里有少数步骤会中途 commit（如
                # memory.append 要保证会话序号持久），那部分已落库、这里回滚不掉；
                # 这是有意的取舍（宁可留下半条会话记录，也不丢整段上下文）。
                db.finish(ok=False)
                return self._send(e.status, dict(e.payload(), status=e.status, path=path))
            except Exception as e:  # 兜底：详细原因只写服务端日志，不回传客户端
                db.finish(ok=False)  # 异常请求回滚未提交写操作
                _access_log('ERROR %s %s %s' % (getattr(self, '_rid', '-'), path, str(e)[:300]))
                return self._send(500, {'error': {
                    'code': 'E_INTERNAL', 'message': '服务器内部错误，请稍后重试',
                    'request_id': getattr(self, '_rid', '-')},
                    'status': 500, 'path': path})
        self._send(404, {'error': {'code': 'E_NO_ROUTE', 'message': '接口不存在'},
                         'status': 404, 'path': path})

    def do_GET(self):
        self._handle('GET')

    def do_POST(self):
        self._handle('POST')

    def _static(self, path):
        if path == '/favicon.ico':
            return self._send(204, b'')
        name = STATIC_FILES.get(path)
        if not name:
            return self._send(404, {'error': {'code': 'E_NOT_FOUND', 'message': 'static not allowed'}},
                              'application/json')
        root = os.path.realpath(WEB)
        fp = os.path.realpath(os.path.join(root, name))
        if os.path.commonpath([root, fp]) != root or not os.path.isfile(fp):
            return self._send(404, {'error': {'code': 'E_NOT_FOUND', 'message': name}}, 'application/json')
        ctype = {'html': 'text/html; charset=utf-8', 'js': 'application/javascript; charset=utf-8',
                 'css': 'text/css; charset=utf-8'}.get(name.rsplit('.', 1)[-1], 'application/octet-stream')
        with open(fp, 'rb') as f:
            self._send(200, f.read(), ctype)


class _Server(ThreadingHTTPServer):
    """两层职责：摘掉"客户端提前断开"的噪声日志 + 限制并发线程数。

    1) 刷新页面、关标签页、前端主动取消，都表现为 ConnectionResetError /
       BrokenPipeError，不代表服务出问题；默认实现会给每次连接重置打一整段 traceback。
    2) ThreadingHTTPServer 每连接一线程、SQLite 每线程一连接，无上限会耗尽
       线程/文件描述符。用信号量封顶，满员时新连接在 TCP 层排队而非无限开线程。
    """
    daemon_threads = True
    MAX_CONCURRENCY = int(os.environ.get('CHEMAI_MAX_CONCURRENCY', '32'))

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self._slots = threading.BoundedSemaphore(self.MAX_CONCURRENCY)

    def process_request(self, request, client_address):
        self._slots.acquire()          # 满则阻塞 accept，在 TCP 层排队，不无限开线程
        try:
            super().process_request(request, client_address)
        except Exception:
            self._slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()

    def handle_error(self, request, client_address):
        exc = sys.exc_info()[1]
        if isinstance(exc, (ConnectionResetError, ConnectionAbortedError,
                            BrokenPipeError, TimeoutError)):
            return
        super().handle_error(request, client_address)


def main():
    conn = db.init_db()
    if seed.seed_all(conn):
        print('[seed] 已生成 50 知识点 / 250 题 / 40 学生 / 1 套已批改试卷')
    else:
        print('[seed] 数据已存在，跳过')
    restored = guard_mod.GUARD.hydrate(conn)   # 以 approval 表为准恢复审批单，重启不丢 pending
    if restored:
        print('[approval] 已从数据库恢复 %d 条审批单' % restored)
    load_revoked(conn)   # 已登出的 token 重启后仍需失效，否则"旧 token 立即失效"只在单进程内成立
    db.finish()    # 启动期的连接不留给请求线程
    port = int(os.environ.get('CHEMAI_PORT', '8100'))
    host = os.environ.get('CHEMAI_HOST', '127.0.0.1')  # 容器内设 0.0.0.0 才能被宿主机访问
    srv = _Server((host, port), Handler)
    print('ChemAI F4 已启动： http://%s:%d' % (host, port))
    print('停止：Ctrl+C')
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print('\nbye')


if __name__ == '__main__':
    main()
