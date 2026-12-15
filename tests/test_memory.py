# -*- coding: utf-8 -*-
"""F4 长期记忆（跨会话）用例：保存 / 读取 / 隔离 / 遗忘 / 不污染溯源 / 不破坏会话内记忆。

运行：先 python server.py，再 python tests/test_memory.py
说明：用例自己清理写入的记忆，跑完不留脏数据。
"""
import json, os, re, sys
from urllib import request, error

BASE = os.environ.get('CHEMAI_BASE', 'http://127.0.0.1:8100')
OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'result_memory.json')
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


def case(cid, desc, ok, detail=''):
    R.append({'id': cid, 'desc': desc, 'pass': bool(ok), 'detail': detail})
    print('%s %-4s %-50s %s' % ('✓' if ok else '✗', cid, desc, detail))


def main():
    print('== ChemAI F4 长期记忆用例 ==\n')
    tok = {}
    for role in ['teacher', 'tutor', 'student']:
        st, b = call('/api/auth/login', 'POST', {'account': role, 'password': '123456'})
        tok[role] = b.get('token')
    if not all(tok.values()):
        print('登录失败，请确认服务已启动'); return 1

    def ask(role, msg, sid=None):
        st, b = call('/api/agent/chat', 'POST', {'message': msg, 'session_id': sid}, tok[role])
        return b

    def mem(role):
        st, b = call('/api/agent/memory', token=tok[role])
        return st, b

    # 清干净再开始，避免上一轮残留影响断言
    for role in tok:
        call('/api/agent/memory/clear', 'POST', {}, tok[role])

    # M01 首轮：先有会话，记忆随轮次写入
    d1 = ask('teacher', '帮我看下班级最薄弱的 3 个知识点，另外氧化还原反应也想再看看')
    sa = d1.get('session_id')
    case('M01', '第 1 轮正常返回且拿到 session_id', bool(sa) and bool(d1.get('reply')), 'session=%s' % sa)

    st, m1 = mem('teacher')
    items = m1.get('items', [])
    case('M02', '长期记忆已落库（GET /api/agent/memory）', st == 200 and len(items) >= 1,
         'total=%d kinds=%s' % (len(items), sorted({i['kind'] for i in items})))
    case('M03', '识别出关注的知识点', any(i['kind'] == 'focus_kp' for i in items),
         'kps=%s' % [i['value'] for i in items if i['kind'] == 'focus_kp'])
    case('M04', '记忆值不含任何数字（不让编造数字借记忆"洗白"）',
         all(not re.search(r'\d', i['value']) for i in items),
         'values=%s' % [i['value'] for i in items][:3])

    # M05 换一个全新会话：工作记忆清零，但长期记忆仍然生效
    d2 = ask('teacher', '上次我们聊到哪儿了？我最关注哪个知识点？')
    layers2 = (d2.get('memory') or {}).get('layers') or {}
    case('M05', '新建会话：工作记忆从 0 开始', layers2.get('working', -1) == 0,
         'layers=%s' % layers2)
    case('M06', '新建会话仍能读到长期记忆（跨会话生效）',
         (d2.get('memory') or {}).get('long', 0) >= 1, 'long=%s' % (d2.get('memory') or {}).get('long'))
    case('M07', '会话隔离：旧会话的消息没有整段灌进新会话',
         d2.get('session_id') != sa and layers2.get('working', 99) < 2,
         'new=%s old=%s' % (d2.get('session_id'), sa))

    # M08 同一会话内工作记忆照常累计（原有能力未被破坏）
    d3 = ask('teacher', '再确认一下班级最薄弱的 3 个知识点', d2.get('session_id'))
    layers3 = (d3.get('memory') or {}).get('layers') or {}
    case('M08', '同会话第二轮：工作记忆正常累计', layers3.get('working', 0) >= 2, 'layers=%s' % layers3)

    # M09 跨用户隔离
    st_t, mt = mem('tutor')
    tvals = {i['value'] for i in mt.get('items', [])}
    case('M09', '不同用户互不可见（辅导老师读不到老师的记忆）', st_t == 200 and not (tvals & {i['value'] for i in items}),
         'tutor_total=%d' % len(mt.get('items', [])))
    case('M10', '记忆接口只认登录态，不返回他人 uid', mt.get('uid') != m1.get('uid'),
         'tutor_uid=%s teacher_uid=%s' % (mt.get('uid'), m1.get('uid')))

    # M11 数据范围：学生在提问里点名别人的学号，不能把越权对象写进记忆
    ask('student', 'S-001 最近学习情况怎么样？另外我氧化还原也老错')
    st_s, ms = mem('student')
    svals = [i['value'] for i in ms.get('items', [])]
    case('M11', '越权对象不写进长期记忆（学生问 S-001）', 'S-001' not in svals and not any('S-001' == v for v in svals),
         'student_items=%s' % svals[:4])

    # M12 未登录不可读
    st_anon, _ = call('/api/agent/memory')
    case('M12', '未登录读记忆 → 401', st_anon == 401, 'status=%s' % st_anon)

    # M13 遗忘：清空后新会话读不到
    st_c, bc = call('/api/agent/memory/clear', 'POST', {}, tok['teacher'])
    st2, m2 = mem('teacher')
    d4 = ask('teacher', '我们今天从哪儿开始？')
    case('M13', '清空长期记忆生效（接口返回 deleted>0 且列表为空）',
         st_c == 200 and bc.get('deleted', 0) > 0 and not m2.get('items'),
         'deleted=%s left=%d' % (bc.get('deleted'), len(m2.get('items', []))))
    case('M14', '清空后新会话 long=0（真的忘了，不是只从列表隐藏）',
         (d4.get('memory') or {}).get('long', -1) == 0, 'long=%s' % (d4.get('memory') or {}).get('long'))
    case('M15', '清空记忆不影响会话消息（会话历史仍在库里）',
         bool(call('/api/agent/trace', token=tok['teacher'])[1].get('items')), 'trace ok')

    # 收尾：把测试写入的记忆清掉
    for role in tok:
        call('/api/agent/memory/clear', 'POST', {}, tok[role])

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
