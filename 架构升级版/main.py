# -*- coding: utf-8 -*-
"""ChemAI 架构升级版（F5）——FastAPI + SQLAlchemy ORM。

架构分层（相对 F4 纯标准库版的升级）：
- HTTP/路由层：FastAPI（依赖注入、Pydantic 请求模型、自动生成 OpenAPI 文档）；
- 数据建模层：core/orm.py 用 SQLAlchemy DeclarativeBase 声明 ORM 模型，
  create_engine 统一管理连接与引擎级 PRAGMA；
- 业务层：完整复用 F4 已通过 196 条用例的 core 模块与路由 handler，
  只换框架适配层，不动业务逻辑（F4 设计注释本就预留该迁移路径）；
- 事务/权限：中间件统一做鉴权、工具级权限、确认门、请求级事务收尾。

启动：uvicorn main:app --host 0.0.0.0 --port 8100
文档：http://localhost:8100/docs  （FastAPI 自动生成的交互式 API 文档）
"""
import json
import os
import sys
import threading
import time
import uuid

BASE = os.path.dirname(os.path.abspath(__file__))
F4 = os.path.join(os.path.dirname(BASE), 'F4_交付')
# 复用 F4 的业务 handler 与 core（已验证）；本目录 core/orm.py 提供 ORM 建模层。
for p in (F4, BASE):
    if p not in sys.path:
        sys.path.insert(0, p)

# .env 必须在 import server 之前加载（core.llm 导入即读环境变量）
from server import _load_dotenv  # noqa: E402
_load_dotenv(os.path.join(F4, '.env'))

from fastapi import FastAPI, Request, Response  # noqa: E402
from fastapi.responses import JSONResponse, StreamingResponse, FileResponse  # noqa: E402
from starlette.middleware.base import BaseHTTPMiddleware  # noqa: E402

import server as legacy  # noqa: E402
from core import db, perms, guard as guard_mod  # noqa: E402
from core import orm as orm_layer  # noqa: E402

app = FastAPI(title='ChemAI · 架构升级版 API', version='5.0.0',
              description='FastAPI + SQLAlchemy ORM 架构升级，业务逻辑复用已验证的 core 层。')


# ---------------- 请求适配对象 ----------------
class LegacyRequest:
    """把 Starlette Request 适配成 F4 handler 期望的最小接口。

    只暴露 handler 实际用到的属性：headers / path / client_address / _uid /
    _sse_begin / _sse_event，避免把 FastAPI 对象直接塞给旧代码产生耦合。
    """
    def __init__(self, request: Request, uid=None):
        self.headers = request.headers
        self.path = request.url.path + (('?' + request.url.query) if request.url.query else '')
        ca = request.client
        self.client_address = (ca.host, ca.port) if ca else ('?', 0)
        self._uid = uid
        self.rfile = None
        self._sse = []

    def _sse_begin(self):
        self._sse.append(('begin', None))

    def _sse_event(self, event, data):
        self._sse.append((event, data))


def _to_denied_response(exc, path=''):
    """对齐 F4 错误契约：{'error': {code,message,rule}, status, path}。"""
    code = getattr(exc, 'status', 400) or 400
    payload = dict(exc.payload()) if hasattr(exc, 'payload') else {
        'error': {'code': getattr(exc, 'code', 'E_ERROR'),
                  'message': getattr(exc, 'message', str(exc)),
                  'rule': getattr(exc, 'rule', '')}}
    payload.update({'status': code, 'path': path})
    return JSONResponse(payload, status_code=code)


# ---------------- 中间件：请求级事务 + 安全响应头 ----------------
class LifecycleMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        rid = uuid.uuid4().hex[:8]
        request.state.rid = rid
        try:
            response = await call_next(request)
        finally:
            # 请求级连接收尾：无论成功/拒绝/异常都提交或回滚并释放（对齐 F4 _handle）。
            db.finish()
        response.headers['X-Request-Id'] = rid
        response.headers['X-Content-Type-Options'] = 'nosniff'
        response.headers['X-Frame-Options'] = 'DENY'
        response.headers['Referrer-Policy'] = 'no-referrer'
        return response


app.add_middleware(LifecycleMiddleware)


# ---------------- 启动自检：ORM 元数据 + 种子数据 ----------------
@app.on_event('startup')
def on_startup():
    conn = db.init_db()
    if seed_all_guard(conn):
        print('[seed] 数据已就绪')
    restored = guard_mod.GUARD.hydrate(conn)
    if restored:
        print('[approval] 已恢复 %d 条审批单' % restored)
    legacy.load_revoked(conn)
    db.finish()
    print('[orm] SQLAlchemy 建模表：', ', '.join(orm_layer.orm_tables()))
    print('[routes] FastAPI 复用 F4 handler：%d 条' % len(legacy.ROUTES))


def seed_all_guard(conn):
    from core import seed
    return seed.seed_all(conn)


# ---------------- 静态资源 ----------------
@app.get('/')
@app.get('/index.html')
async def index():
    return FileResponse(os.path.join(BASE, 'web', 'index.html'), media_type='text/html')


@app.get('/app.js')
async def app_js():
    return FileResponse(os.path.join(BASE, 'web', 'app.js'), media_type='application/javascript')


@app.get('/style.css')
async def style_css():
    return FileResponse(os.path.join(BASE, 'web', 'style.css'), media_type='text/css')


@app.get('/favicon.ico')
async def favicon():
    return Response(status_code=204)


# ---------------- 泛型分派：把 F4 的 51 条路由接到 FastAPI ----------------
async def dispatch_legacy(request: Request, method: str):
    path = request.url.path
    tok = (request.headers.get('Authorization') or '').replace('Bearer ', '').strip()
    parsed = legacy.parse_token(tok) if tok else None
    role = parsed[0] if parsed else None
    uid = parsed[2] if parsed else None
    request.state.uid = uid

    query = dict(request.query_params)
    body = {}
    if method == 'POST':
        raw = await request.body()
        if raw:
            try:
                body = json.loads(raw.decode('utf-8'))
                if not isinstance(body, dict):
                    raise ValueError
            except Exception:
                return _to_denied_response(perms.Denied('E_JSON', '请求体必须是 JSON 对象',
                                                        'json_object_required', 400), path)

    for r in legacy.ROUTES:
        if r['method'] != method:
            continue
        m = r['re'].match(path)
        if not m:
            continue
        groups = m.groups()
        try:
            if not role and path != '/api/auth/login':
                raise perms.Denied('E_AUTH', '未登录或 token 无效', 'Authorization: Bearer <token>', 401)
            if r['tool']:
                perms.check_tool(role, r['tool'])
                if r.get('roles') and role not in r['roles']:
                    raise perms.Denied('E_SCOPE', '当前角色无权执行该操作',
                                       'roles=%s' % r['roles'], 403)
                guard_args = {**body, **query}
                sid_sess = request.headers.get('X-Session') or body.get('session_id')
                guard_mod.GUARD.check(role, r['tool'], guard_args, sid_sess,
                                      dedupe=False, identity=uid, count_tool=False)
                if r.get('validate'):
                    r['validate'](body, query)
                if r['confirm']:
                    req_args = {k: v for k, v in body.items() if k not in ('approval_id', 'confirmed')}
                    aid = request.headers.get(legacy.CONFIRM_HEADER) or body.get('approval_id')
                    if not aid or str(aid) in ('1', 'true', 'True'):
                        tid = guard_mod.GUARD.open_ticket(role, r['tool'], req_args)
                        legacy._save_approval(tid, role, r['tool'], req_args, 'pending')
                        raise perms.Denied('E_CONFIRM', '该操作需二次确认',
                                           'requires_approval=true · approval_id=%s' % tid, 409)
                    tid = str(aid)
                    guard_mod.GUARD.consume_db(db.connect(), tid, role, r['tool'], req_args)
                    # 确认通过后再做写操作去重，避免"被 409 拦下的那次"污染窗口
                    if r['tool'] in ('paper_generate', 'grade_submission', 'replan_day'):
                        guard_mod.GUARD.dedupe(role, r['tool'], guard_args, identity=uid)

            h = LegacyRequest(request, uid=uid)
            # 直接调用原 handler 函数：(h, method, query, body, role)
            # 第2个参数是正则匹配对象 m（handler 里用 m.group() 取路径参数），
            # 与 F4 _dispatch 的调用签名保持一致。
            result = r['fn'](h, m, query, body, role)

            # SSE：chat handler 通过 h._sse 收集事件，转成 StreamingResponse
            if getattr(h, '_sse', None) and h._sse and h._sse[0][0] == 'begin':
                events = h._sse[1:]

                def gen():
                    for ev, data in events:
                        yield 'event: %s\ndata: %s\n\n' % (
                            ev, json.dumps(data, ensure_ascii=False))

                return StreamingResponse(gen(), media_type='text/event-stream',
                                          headers={'Cache-Control': 'no-cache, no-transform',
                                                   'X-Accel-Buffering': 'no'})

            if result is None:
                return Response(status_code=204)
            # 统一出口裁剪（幂等）：各 handler/service 已按角色裁剪，这里再兜一层，
            # 保证新增接口不会因漏裁剪而越权（与 F4 出口一致）。
            if isinstance(result, dict):
                result = perms.view(role, r['tool'], result)
                result.setdefault('_meta', {})
                result['_meta'].update({'exp': parsed[1] if parsed else None, 'role': role})
            return JSONResponse(result)
        except perms.Denied as exc:
            db.finish(ok=False)
            return _to_denied_response(exc, path)
        except Exception as exc:
            db.finish(ok=False)
            return JSONResponse({'error': {'code': 'E_INTERNAL', 'message': '服务器内部错误，请稍后重试'},
                                 'status': 500, 'path': path}, status_code=500)

    return JSONResponse({'error': {'code': 'E_NO_ROUTE', 'message': '接口不存在'},
                         'status': 404, 'path': request.url.path}, status_code=404)


@app.api_route('/api/{rest:path}', methods=['GET', 'POST'])
async def api_dispatch(request: Request, rest: str):
    return await dispatch_legacy(request, request.method)


@app.get('/docs-info')
async def docs_info():
    return {
        'framework': 'FastAPI',
        'orm': 'SQLAlchemy',
        'orm_tables': orm_layer.orm_tables(),
        'reused_handlers': len(legacy.ROUTES),
        'openapi': '/openapi.json',
    }
