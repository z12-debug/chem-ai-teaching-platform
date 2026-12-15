# -*- coding: utf-8 -*-
"""第二轮审查修复回归：会话归属 / 复合审批 / 成绩口径 / 趋势 / FSRS / 校验 / 请求体。

自启独立临时服务（CHEMAI_TEST_PORT 默认 8104）+ 临时 DB。
用法：python tests/test_regression2.py
"""
import json, os, socket, sqlite3, subprocess, sys, tempfile, time
from urllib import request, error

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PORT = int(os.environ.get('CHEMAI_TEST_PORT', '8104'))
BASE = 'http://127.0.0.1:%d' % PORT
PASS = FAIL = 0
COMPOUND = ('帮我找一下张小明，看看她最近的学习情况，出个个性化学习方案，'
            '布置一天的练习并同步给家长。')


def check(name, cond, detail=''):
    global PASS, FAIL
    if cond:
        PASS += 1
        print('  PASS  %-24s %s' % (name, detail))
    else:
        FAIL += 1
        print('  FAIL  %-24s %s' % (name, detail))


def call(path, method='GET', body=None, token=None, confirm=None):
    data = json.dumps(body).encode() if body is not None else None
    req = request.Request(BASE + path, data=data, method=method)
    req.add_header('Content-Type', 'application/json')
    if token:
        req.add_header('Authorization', 'Bearer ' + token)
    if confirm:
        req.add_header('X-Confirm', confirm)
    try:
        with request.urlopen(req, timeout=90) as r:
            return r.status, json.loads(r.read().decode())
    except error.HTTPError as e:
        try:
            return e.code, json.loads(e.read().decode())
        except Exception:
            return e.code, {}


def approved(path, body, token):
    st, d = call(path, 'POST', body, token)
    if st != 409:
        return st, d
    aid = (d.get('error', {}).get('rule', '').split('approval_id=')[-1]).strip()
    st2, _ = call('/api/approvals/' + aid + '/approve', 'POST', {}, token)
    if st2 != 200:
        return st2, {}
    return call(path, 'POST', body, token, confirm=aid)


def start(db_path):
    # 端口被占用时探活会立刻成功、指向陌生服务：先查端口，避免"环境问题"伪装成"代码问题"
    _p = socket.socket(); _p.settimeout(0.3)
    _busy = _p.connect_ex(('127.0.0.1', PORT)) == 0
    _p.close()
    if _busy:
        raise RuntimeError('端口 %d 已被占用：本用例需自启独立服务，请先停掉占用进程，'
                           '或设 CHEMAI_TEST_PORT 换端口' % PORT)
    env = dict(os.environ, CHEMAI_PORT=str(PORT), CHEMAI_DB_PATH=db_path,
               CHEMAI_HOST='127.0.0.1', CHEMAI_ALLOW_ROLE_LOGIN='1', CHEMAI_LLM='mock')  # 固定 mock，.env 真模型不干扰
    env.pop('CHEMAI_LLM_KEY', None); env.pop('CHEMAI_LLM_KEY2', None)
    proc = subprocess.Popen([sys.executable, os.path.join(ROOT, 'server.py')], env=env,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(150):
        try:
            request.urlopen(BASE + '/', timeout=1).read()
            return proc
        except Exception:
            if proc.poll() is not None:
                raise RuntimeError('临时服务启动失败')
            time.sleep(0.2)
    proc.terminate()
    raise RuntimeError('临时服务启动超时')


def main():
    print('== ChemAI F4 第二轮修复回归 ==')
    db_path = os.path.join(tempfile.mkdtemp(prefix='chemai-r2-'), 'test.db')
    proc = start(db_path)
    try:
        tok = {r: call('/api/auth/login', 'POST', {'role': r})[1].get('token')
               for r in ('admin', 'teacher', 'tutor', 'student', 'parent')}

        # R1 教师/辅导没有 sid 也能开会话；所有权只绑 uid
        st, d = call('/api/agent/chat', 'POST', {'message': '你好'}, tok['teacher'])
        sess = d.get('session_id', '')
        check('R1 教师无 sid 可开会话', st == 200 and bool(sess), sess)
        st2, _ = call('/api/agent/chat', 'POST',
                      {'message': '再问一句', 'session_id': sess}, tok['student'])
        check('R1 学生不能复用教师会话', st2 == 403, 'HTTP %s' % st2)
        st3, _ = call('/api/agent/chat', 'POST',
                      {'message': '再问一句', 'session_id': sess}, tok['teacher'])
        check('R1 教师可复用自己会话', st3 == 200, 'HTTP %s' % st3)

        # R2 复合写操作两阶段 + 审批单一次性
        st, d = call('/api/agent/chat', 'POST', {'message': COMPOUND}, tok['teacher'])
        aid = d.get('approval_id')
        check('R2 复合请求先待审批', st == 200 and d.get('approval_pending') is True, str(aid))
        st2, d2 = call('/api/agent/chat', 'POST',
                       {'message': COMPOUND, 'approval_id': aid}, tok['teacher'])
        check('R2 未批准不能生成方案', not d2.get('plan'), (d2.get('reply') or '')[:40])
        call('/api/approvals/' + aid + '/approve', 'POST', {}, tok['teacher'])
        st3, d3 = call('/api/agent/chat', 'POST',
                       {'message': COMPOUND, 'approval_id': aid}, tok['teacher'])
        check('R2 批准后生成方案', bool((d3.get('plan') or {}).get('plan_id')),
              str((d3.get('plan') or {}).get('plan_id')))
        st4, d4 = call('/api/agent/chat', 'POST',
                       {'message': COMPOUND, 'approval_id': aid}, tok['teacher'])
        check('R2 已消费审批单不可复用', '失败' in (d4.get('reply') or ''),
              (d4.get('reply') or '')[:40])

        # R3 题量与题目列表一致
        st, home = call('/api/home/student/S-007', token=tok['teacher'])
        items = (home.get('plan') or {}).get('daily', {}).get('items', [])
        check('R3 题量与题目列表一致',
              bool(items) and all(i['count'] == len(i.get('questions', [])) for i in items),
              '%d 组' % len(items))

        # R4 未批改不计入成绩与排名
        kp = sqlite3.connect(db_path).execute('SELECT id FROM knowledge_point LIMIT 1').fetchone()[0]
        st, paper = approved('/api/papers', {'kp_ids': [kp], 'n': 3}, tok['teacher'])
        st, pd = call('/api/papers/' + (paper.get('id') or ''), token=tok['student'])
        qids = [q['id'] for q in pd.get('questions', [])]
        st, sub = call('/api/papers/' + (paper.get('id') or '') + '/submissions',
                       'POST', {'answers': [{'question_id': q, 'raw': 'A'} for q in qids]},
                       tok['student'])
        sid = sub.get('submission_id')
        row = sqlite3.connect(db_path).execute(
            'SELECT score FROM submission WHERE id=?', (sid,)).fetchone() if sid else None
        check('R4 未批改 score 为 NULL', st == 200 and bool(sid) and row and row[0] is None,
              'st=%s paper=%s sub=%s' % (st, paper.get('id'), str(sub)[:160]))
        st, rank = call('/api/rank', token=tok['teacher'])
        check('R4 排名排除未批改', all(r.get('graded_at') for r in rank.get('rows', [])),
              '%d 行' % len(rank.get('rows', [])))

        # R5 批改写真实掌握度快照；FSRS 完成事件回写状态
        if sid:
            approved('/api/submissions/' + sid + '/grade', {}, tok['teacher'])
        snaps = sqlite3.connect(db_path).execute(
            'SELECT COUNT(*) FROM mastery_snapshot WHERE student_id=?', ('S-007',)).fetchone()[0]
        check('R5 批改写真实快照', snaps > 0, '%d 条' % snaps)
        st, q = call('/api/review/queue?student=S-007', token=tok['student'])
        if q.get('items'):
            it = q['items'][0]
            st, done = call('/api/review/complete', 'POST',
                            {'review_id': it['id'], 'rating': 4}, tok['student'])
            check('R5 FSRS 完成回写', st == 200 and done['stability'] > it['stability']
                  and done['reps'] >= 1, 'S %s→%s' % (it['stability'], done.get('stability')))
        else:
            check('R5 FSRS 完成回写', False, '复习队列为空')

        # R6 非法诊断输入返回校验错误，不产生 500
        st, val = call('/api/diagnosis/validate', 'POST',
                       {'diagnosis': {'student_id': 'S-007', 'weak_kps': 'not-a-list'}},
                       tok['teacher'])
        check('R6 非法诊断不 500', st == 200 and val.get('validation', {}).get('ok') is False,
              'st=%s val=%s' % (st, str(val)[:180]))

        # R7 图表指标语义
        st, ov = call('/api/charts/class-overview', token=tok['teacher'])
        check('R7 图表指标有明确定义', st == 200 and 'metrics' in ov,
              str(ov.get('metrics', {}))[:70])
        st, od = call('/api/charts/obstacle-dist', token=tok['teacher'])
        check('R7 无数据分母不为 1', isinstance(od.get('total'), int) and od['total'] >= 0,
              'total=%s' % od.get('total'))

        # R8 请求体大小与 JSON 类型限制
        req = request.Request(BASE + '/api/auth/login', data=b'x' * (1024 * 1024 + 2), method='POST')
        req.add_header('Content-Type', 'application/json')
        try:
            request.urlopen(req, timeout=10).read()
            big_status = 200
        except error.HTTPError as e:
            big_status = e.code
        check('R8 超大请求体 413', big_status == 413, 'HTTP %s' % big_status)
        st, _ = call('/api/auth/login', 'POST', ['not', 'an', 'object'])
        check('R8 非对象 JSON 400', st == 400, 'HTTP %s' % st)

        # R9 账号密码登录：正确 / 错误 / 旧 role 直登兼容
        st, la = call('/api/auth/login', 'POST', {'account': 'teacher', 'password': '123456'})
        check('R9 账号密码登录成功', st == 200 and la.get('role') == 'teacher' and bool(la.get('token')),
              'HTTP %s role=%s' % (st, la.get('role')))
        st, bad = call('/api/auth/login', 'POST', {'account': 'teacher', 'password': 'wrong'})
        check('R9 错误密码 401', st == 401 and bad.get('error', {}).get('code') == 'E_AUTH',
              'HTTP %s code=%s' % (st, bad.get('error', {}).get('code')))
        st, unk = call('/api/auth/login', 'POST', {'account': 'nobody', 'password': '123456'})
        check('R9 未知账号 401', st == 401, 'HTTP %s' % st)
        st, legacy = call('/api/auth/login', 'POST', {'role': 'student'})
        check('R9 role 直登兼容', st == 200 and legacy.get('role') == 'student', 'HTTP %s' % st)

        # R10 管理员独占入口：前端隐藏不算数，后端逐个接口强制 403
        admin_apis = ['/api/eval/latest', '/api/guard/stats', '/api/observability/tools',
                      '/api/admin/security-cases', '/api/debug/chain/S-007']
        for role in ('teacher', 'tutor', 'student', 'parent'):
            for api_path in admin_apis:
                st, d = call(api_path, token=tok[role])
                check('R10 %s 禁入 %s' % (role, api_path.split('/')[-1]),
                      st == 403 and d.get('error', {}).get('code') == 'E_SCOPE',
                      'HTTP %s %s' % (st, d.get('error', {}).get('code')))
        st, d = call('/api/guard/reset', 'POST', {}, tok['student'])
        check('R10 学生不可重置护栏', st == 403, 'HTTP %s' % st)

        # R10 管理员本人三入口可用，且普通业务能力不回退
        for api_path in admin_apis:
            st, d = call(api_path, token=tok['admin'])
            check('R10 管理员可用 %s' % api_path.split('/')[-1], st == 200, 'HTTP %s' % st)
        st, cases = call('/api/admin/security-cases', token=tok['admin'])
        check('R10 越权用例由后端下发', st == 200 and cases.get('count') == 8,
              'count=%s' % cases.get('count'))
        st, kp = call('/api/kp/tree', token=tok['admin'])
        check('R10 管理员保留教学能力', st == 200 and bool(kp.get('items')), 'HTTP %s' % st)
        st, denied = call('/api/mastery/S-007', 'POST', {'p': 0.9}, tok['admin'])
        check('R10 系统工具仍独占', st == 403 and denied.get('error', {}).get('code') == 'E_SYS',
              'HTTP %s %s' % (st, denied.get('error', {}).get('code')))
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=8)
        except subprocess.TimeoutExpired:
            proc.kill()

    print('\n合计 %d/%d 通过' % (PASS, PASS + FAIL))
    return 0 if FAIL == 0 else 1


if __name__ == '__main__':
    sys.exit(main())
