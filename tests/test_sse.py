# -*- coding: utf-8 -*-
"""F4 流式 SSE 回复用例：事件序列 / delta 拼接 / 与非流式一致 / 错误场景。

运行：先 python server.py，再 python tests/test_sse.py
说明：走 /api/agent/chat 的 stream=1 分支；mock 模型下 delta 由整段回复按块切分模拟。
"""
import json, os, sys
from urllib import request, error

BASE = os.environ.get('CHEMAI_BASE', 'http://127.0.0.1:8100')
OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'result_sse.json')
R = []


def call(path, method='GET', body=None, token=None):
    data = json.dumps(body).encode() if body is not None else None
    req = request.Request(BASE + path, data=data, method=method)
    req.add_header('Content-Type', 'application/json')
    if token:
        req.add_header('Authorization', 'Bearer ' + token)
    try:
        with request.urlopen(req, timeout=30) as r:
            return r.status, json.loads(r.read().decode())
    except error.HTTPError as e:
        try:
            return e.code, json.loads(e.read().decode())
        except Exception:
            return e.code, {}


def sse_call(body=None, token=None):
    """发起 stream=1 请求，读完整 SSE 流，返回 (status, content_type, events, json_error)。

    events 是 [(event_name, data_dict)]；HTTP 层错误（未进入 SSE）返回 json_error。
    """
    data = json.dumps(body).encode() if body is not None else None
    req = request.Request(BASE + '/api/agent/chat', data=data, method='POST')
    req.add_header('Content-Type', 'application/json')
    if token:
        req.add_header('Authorization', 'Bearer ' + token)
    try:
        resp = request.urlopen(req, timeout=60)
    except error.HTTPError as e:
        ctype = e.headers.get('Content-Type', '')
        if ctype.startswith('application/json'):
            try:
                return e.code, ctype, [], json.loads(e.read().decode())
            except Exception:
                return e.code, ctype, [], {}
        return e.code, ctype, [], {}
    ctype = resp.headers.get('Content-Type', '')
    events = []
    cur_event, cur_data = 'message', ''
    def flush():
        nonlocal cur_event, cur_data
        if cur_data:
            try:
                obj = json.loads(cur_data)
            except Exception:
                obj = None
            events.append((cur_event, obj))
        cur_event, cur_data = 'message', ''
    for raw in resp:
        line = raw.decode('utf-8', 'ignore')
        if line in ('\n', '\r\n'):
            flush()
        elif line.startswith('event:'):
            cur_event = line[6:].strip()
        elif line.startswith('data:'):
            cur_data += line[5:].strip()
    flush()
    return resp.status, ctype, events, None


def case(cid, desc, ok, detail=''):
    R.append({'id': cid, 'desc': desc, 'pass': bool(ok), 'detail': detail})
    print('%s %-4s %-50s %s' % ('✓' if ok else '✗', cid, desc, detail))


def by_event(events, name):
    return [d for (e, d) in events if e == name]


def main():
    print('== ChemAI F4 流式 SSE 用例 ==\n')
    st, b = call('/api/auth/login', 'POST', {'account': 'teacher', 'password': '123456'})
    tok = b.get('token')
    if not tok:
        print('登录失败，请确认服务已启动'); return 1

    # SSE01/02/03/04：事件序列完整
    st, ctype, events, jerr = sse_call({'message': '班级最薄弱的 3 个知识点是什么？', 'stream': 1}, tok)
    case('SSE01', 'stream=1 返回 text/event-stream', st == 200 and 'text/event-stream' in ctype,
         'status=%s ctype=%s' % (st, ctype))
    starts = by_event(events, 'start')
    case('SSE02', '首个事件是 start（含 session_id 与 persona）',
         bool(starts) and bool(starts[0].get('session_id')) and bool(starts[0].get('persona')),
         'start=%s' % (starts[0] if starts else None))
    replies = by_event(events, 'reply')
    case('SSE03', '有 reply 事件且含 reply/session_id/steps',
         bool(replies) and bool(replies[0].get('reply')) and bool(replies[0].get('session_id'))
         and 'steps' in replies[0], 'reply_keys=%s' % (sorted(replies[0].keys())[:8] if replies else None))
    case('SSE04', '以 done 事件收尾', bool(by_event(events, 'done')), 'last=%s' % (events[-1][0] if events else None))

    # SSE05：delta 拼接 == reply 文本（逐字增量累加等于最终回复）
    deltas = by_event(events, 'delta')
    joined = ''.join(d.get('text', '') for d in deltas)
    full = replies[0].get('reply', '') if replies else ''
    case('SSE05', 'delta 拼接 == 最终回复（逐字流式）', bool(deltas) and joined == full,
         'deltas=%d joined=%d reply=%d' % (len(deltas), len(joined), len(full)))

    # SSE06：tool 事件数 == reply 里的 steps（工具轨迹实时推送）
    tools = by_event(events, 'tool')
    steps = replies[0].get('steps', -1) if replies else -1
    case('SSE06', 'tool 事件数与 steps 一致（工具轨迹实时推送）', len(tools) == steps,
         'tools=%d steps=%d' % (len(tools), steps))

    # SSE07：与非流式 JSON 关键字段一致（同一条消息、同一 mock 决策）
    st2, d2 = call('/api/agent/chat', 'POST', {'message': '班级最薄弱的 3 个知识点是什么？'}, tok)
    r2 = replies[0] if replies else {}
    case('SSE07', 'reply 事件与非流式 JSON 的回复文本一致', r2.get('reply') == d2.get('reply'),
         'stream_len=%d json_len=%d' % (len(r2.get('reply', '')), len(d2.get('reply', ''))))
    case('SSE08', 'reply 事件与非流式 JSON 的工具数一致',
         r2.get('steps') == d2.get('steps'), 'stream=%s json=%s' % (r2.get('steps'), d2.get('steps')))

    # SSE09/10：错误场景（在进入 SSE 之前，返回 JSON 而非流）
    st_e, ctype_e, _, jerr_e = sse_call({'message': '   ', 'stream': 1}, tok)
    case('SSE09', '空消息 → HTTP 400 JSON（未进入 SSE）',
         st_e == 400 and ctype_e.startswith('application/json') and jerr_e and jerr_e.get('error'),
         'status=%s code=%s' % (st_e, (jerr_e.get('error') or {}).get('code') if jerr_e else None))
    st_u, ctype_u, _, jerr_u = sse_call({'message': 'hi', 'stream': 1}, None)
    case('SSE10', '未登录 stream → HTTP 401 JSON',
         st_u == 401 and ctype_u.startswith('application/json'), 'status=%s' % st_u)

    fails = [r for r in R if not r['pass']]
    print('\n通过 %d / 失败 %d → %s' % (len(R) - len(fails), len(fails), 'PASS' if not fails else 'FAIL'))
    try:
        with open(OUT, 'w', encoding='utf-8') as f:
            json.dump({'cases': R, 'gate': 'PASS' if not fails else 'FAIL'}, f, ensure_ascii=False, indent=1)
    except OSError:
        pass
    return 0 if not fails else 1


if __name__ == '__main__':
    sys.exit(main())
