# -*- coding: utf-8 -*-
"""GuardState：去重 / 限流 / 审批 / 递归限制 / 成本闸。

设计原则：
- 全部在服务端内存里做，不依赖前端自觉；
- 每个拒绝都带错误码与剩余额度，便于前端提示与断言；
- 审批留痕（谁、什么时候、批了哪个操作），出问题能回溯。
"""
import functools, json, threading, time, uuid
from . import perms

IDLE_TTL_SEC = 3600     # 内存计数闲置清理窗口
MAX_APPROVALS = 1000    # 内存审批单上限（DB 表仍保留全部留痕）


def locked(fn):
    """Guard 是进程级共享状态：所有读写都在同一把可重入锁下进行。"""
    @functools.wraps(fn)      # 保留 __name__/__doc__，否则 inspect/日志里全是 wrapper
    def wrapper(self, *args, **kwargs):
        with self._lock:
            return fn(self, *args, **kwargs)
    return wrapper


DEDUPE_SEC = 5          # 同角色同工具同参数的重复请求窗口
# 单用户演示环境取值；生产按租户/套餐配置
RATE_PER_MIN = {'admin': 600, 'teacher': 300, 'tutor': 200, 'student': 150, 'parent': 100}
SESSION_TOOL_LIMIT = 30     # 单会话工具调用总上限
SESSION_TOKEN_LIMIT = 40000  # 单会话 token 预算（真实模型一次问答约 2k-8k）
REQUEST_TOKEN_LIMIT = 20000  # 单次请求 token 上限
REQUEST_TOOL_LIMIT = 8      # 单次请求（一次对话）工具调用上限


class Guard:
    def __init__(self):
        self._lock = threading.RLock()
        self._recent = {}       # key -> ts
        self._rate = {}         # role -> [ts]
        self._sess_tools = {}   # session -> count
        self._sess_tokens = {}  # session -> tokens
        self._sess_seen = {}    # session -> 最后访问时间（TTL 清理用）
        self._approvals = {}    # id -> dict

    def _cleanup(self, now):
        """清理闲置计数，避免长期运行内存无界增长；审批单只留最近若干条。"""
        for k in [k for k, t in self._recent.items() if now - t > IDLE_TTL_SEC]:
            self._recent.pop(k, None)
        for r, ts in list(self._rate.items()):
            keep = [t for t in ts if now - t < 60]
            if keep:
                self._rate[r] = keep
            else:
                self._rate.pop(r, None)
        for s in [s for s, t in self._sess_seen.items() if now - t > IDLE_TTL_SEC]:
            self._sess_seen.pop(s, None)
            self._sess_tools.pop(s, None)
            self._sess_tokens.pop(s, None)
        if len(self._approvals) > MAX_APPROVALS:
            recent = sorted(self._approvals.values(),
                            key=lambda x: x.get('created_at', ''), reverse=True)
            for a in recent[MAX_APPROVALS:]:
                self._approvals.pop(a['id'], None)

    # ---------- 主检查 ----------
    @locked
    def check(self, role, tool, args, session_id=None, dedupe=False, identity=None, count_tool=True):
        """dedupe 只对"写操作的重试"生效；读接口与 Agent 内部工具调用不去重，
        否则用户连续问两个问题会被误判为重复请求。

        identity：限流/去重的主体，传用户 uid 可让同角色多账号各自独立计数；
        缺省回退到 role（演示环境一个角色一个账号，行为不变）。

        count_tool：是否把本次调用计入"单会话工具调用次数"。
        API 入口只是转发一次请求，不该占用工具配额；只有 Agent 真正执行工具时才计数，
        否则一问一答两处各计一次，30 次上限会在第 15 轮就误伤。
        """
        now = time.time()
        ident = identity or role
        self._cleanup(now)
        if session_id:
            self._sess_seen[session_id] = now

        # 1) 去重：同主体 + 同工具 + 同参数，5 秒内只放一次（仅写操作）
        if dedupe:
            key = '%s|%s|%s' % (ident, tool, json.dumps(args, sort_keys=True, ensure_ascii=False))
            last = self._recent.get(key)
            if last and now - last < DEDUPE_SEC:
                raise perms.Denied('E_DEDUPE', '重复请求已合并（%d 秒内相同调用）' % DEDUPE_SEC,
                                   'guard: dedupe window=%ss' % DEDUPE_SEC, 409)
            self._recent[key] = now

        # 2) 限流：按主体每分钟，额度仍按角色档位
        win = [t for t in self._rate.get(ident, []) if now - t < 60]
        limit = RATE_PER_MIN.get(role, 20)
        label = perms.ROLES.get(role, {}).get('label', role)
        if len(win) >= limit:
            raise perms.Denied('E_RATE', '请求过于频繁（%s 上限 %d 次/分钟）' % (label, limit),
                               'guard: rate_limit=%d/min' % limit, 429)
        win.append(now)
        self._rate[ident] = win

        # 3) 递归/会话上限（只统计真实工具调用，不统计 API 转发）
        if session_id and count_tool:
            used = self._sess_tools.get(session_id, 0)
            if used >= SESSION_TOOL_LIMIT:
                raise perms.Denied('E_RECURSION', '本次会话工具调用已达上限（%d 次），请开新会话' % SESSION_TOOL_LIMIT,
                                   'guard: session_tool_limit=%d' % SESSION_TOOL_LIMIT, 429)
            self._sess_tools[session_id] = used + 1

    # ---------- 写操作去重（在确认门之后调用） ----------
    @locked
    def dedupe(self, role, tool, args, identity=None):
        # key 里用 identity（uid），与 check() 的口径一致：同角色多账号各自去重，
        # 否则一个账号的写操作会把另一个账号的相同请求合并掉。
        now = time.time()
        key = '%s|%s|%s' % (identity or role, tool,
                            json.dumps(args, sort_keys=True, ensure_ascii=False))
        last = self._recent.get(key)
        if last and now - last < DEDUPE_SEC:
            raise perms.Denied('E_DEDUPE', '重复提交已合并（%d 秒内相同请求）' % DEDUPE_SEC,
                               'guard: dedupe window=%ss' % DEDUPE_SEC, 409)
        self._recent[key] = now

    # ---------- 成本闸 ----------
    @locked
    def add_tokens(self, session_id, tokens):
        if tokens > REQUEST_TOKEN_LIMIT:
            raise perms.Denied('E_COST', '单次请求 token 超限（%d/%d），已中断' % (tokens, REQUEST_TOKEN_LIMIT),
                               'guard: request_token_limit=%d' % REQUEST_TOKEN_LIMIT, 429)
        if not session_id:
            return
        total = self._sess_tokens.get(session_id, 0) + tokens
        self._sess_tokens[session_id] = total
        if total > SESSION_TOKEN_LIMIT:
            raise perms.Denied('E_COST', '本次会话 token 已超预算（%d/%d），已降级为短回答'
                               % (total, SESSION_TOKEN_LIMIT),
                               'guard: session_token_limit=%d' % SESSION_TOKEN_LIMIT, 429)

    def tokens_left(self, session_id):
        with self._lock:
            return max(0, SESSION_TOKEN_LIMIT - self._sess_tokens.get(session_id, 0))

    def tools_left(self, session_id):
        with self._lock:
            return max(0, SESSION_TOOL_LIMIT - self._sess_tools.get(session_id, 0))

    def ensure_tool_budget(self, session_id):
        """会话工具配额耗尽时，在请求入口就明确拒绝。

        工具循环内的 Denied 会被当作"工具执行失败"吞掉，模型仍会回一段降级答案、
        请求返回 200，用户看不出是配额用尽。这里提前抛出，前端才能弹出"新建会话"。
        """
        if session_id and self.tools_left(session_id) <= 0:
            raise perms.Denied('E_RECURSION',
                               '本次会话工具调用已达上限（%d 次），请新建会话' % SESSION_TOOL_LIMIT,
                               'guard: session_tool_limit=%d' % SESSION_TOOL_LIMIT, 429)

    # ---------- 审批 ----------
    @locked
    def open_ticket(self, role, tool, args):
        tid = 'AP-' + uuid.uuid4().hex[:8].upper()
        self._approvals[tid] = {'id': tid, 'role': role, 'tool': tool, 'args': args,
                                'status': 'pending', 'created_at': time.strftime('%Y-%m-%d %H:%M:%S'),
                                'by': None, 'at': None}
        return tid

    def get(self, tid):
        with self._lock:
            return self._approvals.get(tid)

    @locked
    def approve(self, tid, by='teacher'):
        a = self._approvals.get(tid)
        if not a:
            raise perms.Denied('E_NOT_FOUND', '审批单不存在', 'approval %s' % tid, 404)
        if a['status'] != 'pending':
            raise perms.Denied('E_STATE', '该审批单已处理（%s）' % a['status'], 'approval already handled', 409)
        a['status'] = 'approved'
        a['by'] = by
        a['at'] = time.strftime('%Y-%m-%d %H:%M:%S')
        return a

    @staticmethod
    def _fingerprint(args):
        """审批单与请求参数绑定用的规范化指纹。"""
        return json.dumps(args or {}, sort_keys=True, ensure_ascii=False, default=str)

    @locked
    def consume(self, tid, role, tool, args):
        """核验并一次性消费审批单。

        校验四件事：存在、已批准、角色+工具匹配、参数与申请时一致。
        通过后立刻置为 consumed，重放同一审批单会被拒绝。
        """
        a = self._approvals.get(tid)
        if not a:
            raise perms.Denied('E_NOT_FOUND', '审批单不存在：%s' % tid,
                               'approval %s' % tid, 404)
        if a['status'] != 'approved':
            raise perms.Denied('E_STATE', '审批单未通过或已消费（%s）' % a['status'],
                               'approval status=%s' % a['status'], 409)
        if a['role'] != role or a['tool'] != tool:
            raise perms.Denied('E_SCOPE', '审批单与当前角色/操作不匹配',
                               'ticket role=%s tool=%s; request role=%s tool=%s'
                               % (a['role'], a['tool'], role, tool))
        if self._fingerprint(a.get('args')) != self._fingerprint(args):
            raise perms.Denied('E_DATA', '请求参数与审批单不一致，已拒绝执行',
                               'approval args binding mismatch')
        a['status'] = 'consumed'
        a['consumed_at'] = time.strftime('%Y-%m-%d %H:%M:%S')
        return a

    # ---------- 审批单持久化：内存缓存 + approval 表为准 ----------
    @locked
    def open_ticket_db(self, conn, role, tool, args):
        """Agent 内部写操作开票：内存单 + approval 表同时落库。"""
        tid = self.open_ticket(role, tool, args)
        conn.execute("INSERT OR REPLACE INTO approval(id,ts,role,tool,args,status,by,at) "
                     "VALUES(?,?,?,?,?,?,?,?)",
                     (tid, time.strftime('%Y-%m-%d %H:%M:%S'), role, tool,
                      json.dumps(args, ensure_ascii=False), 'pending', None, None))
        conn.commit()
        return tid

    @locked
    def consume_db(self, conn, tid, role, tool, args):
        """Agent 内部写操作消费：内存核验 + DB 原子状态更新（防并发重复执行）。"""
        self.sync(conn, tid)
        a = self.consume(tid, role, tool, args)
        cur = conn.execute("UPDATE approval SET status='consumed', by=?, at=? "
                           "WHERE id=? AND status='approved'",
                           (role, time.strftime('%Y-%m-%d %H:%M:%S'), tid))
        if cur.rowcount != 1:
            a['status'] = 'approved'   # DB 已被他方消费，回滚内存状态
            raise perms.Denied('E_STATE', '审批单已被消费', 'approval db atomic consume failed', 409)
        conn.commit()
        return a

    @locked
    def hydrate(self, conn):
        """启动时从 approval 表恢复全部审批单，避免重启丢 pending 单。"""
        rows = conn.execute('SELECT * FROM approval').fetchall()
        for r in rows:
            try:
                args = json.loads(r['args'] or '{}')
            except Exception:
                args = {}
            self._approvals[r['id']] = {
                'id': r['id'], 'role': r['role'], 'tool': r['tool'], 'args': args,
                'status': r['status'], 'created_at': r['ts'], 'by': r['by'], 'at': r['at'],
            }
        return len(rows)

    @locked
    def sync(self, conn, tid):
        """审批/消费前按单号从 DB 拉取最新状态，支持多进程共享审批单。"""
        r = conn.execute('SELECT * FROM approval WHERE id=?', (tid,)).fetchone()
        if not r:
            return None
        try:
            args = json.loads(r['args'] or '{}')
        except Exception:
            args = {}
        a = self._approvals.get(tid) or {}
        a.update({'id': tid, 'role': r['role'], 'tool': r['tool'], 'args': args,
                  'status': r['status'], 'created_at': r['ts'], 'by': r['by'], 'at': r['at']})
        self._approvals[tid] = a
        return a

    def approvals(self):
        with self._lock:
            return sorted(self._approvals.values(), key=lambda x: x['created_at'], reverse=True)

    @locked
    def reset(self):
        """演示用：清空限流/去重/会话计数（不影响审批留痕）。"""
        self._recent.clear(); self._rate.clear()
        self._sess_tools.clear(); self._sess_tokens.clear(); self._sess_seen.clear()
        return True

    # ---------- 统计 ----------
    @locked
    def stats(self):
        return {
            'rate': {r: len([t for t in v if time.time() - t < 60]) for r, v in self._rate.items()},
            'rate_limit': RATE_PER_MIN,
            'sessions': {k: {'tools': v, 'tokens': self._sess_tokens.get(k, 0),
                             'token_limit': SESSION_TOKEN_LIMIT}
                         for k, v in self._sess_tools.items()},
            'approvals': {'total': len(self._approvals),
                          'pending': len([a for a in self._approvals.values() if a['status'] == 'pending'])},
            'limits': {'dedupe_sec': DEDUPE_SEC, 'request_tool_limit': REQUEST_TOOL_LIMIT,
                       'session_tool_limit': SESSION_TOOL_LIMIT, 'session_token_limit': SESSION_TOKEN_LIMIT,
                       'request_token_limit': REQUEST_TOKEN_LIMIT},
        }


GUARD = Guard()
