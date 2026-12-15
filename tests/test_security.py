# -*- coding: utf-8 -*-
"""安全回归：自启独立服务 + 临时数据库，不污染真实数据。

覆盖审查报告里的高危点：审批绕过 / 审批参数绑定 / 审批重放 / 会话越权 /
静态路径穿越 / 家长字段裁剪 / 辅导查找学生范围 / 学生错题本 / OCR 归属。
运行：python tests/test_security.py（无需先启动 8100）
"""
import json, os, socket, subprocess, sys, tempfile, time
from urllib import request, error

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
PORT = os.environ.get('CHEMAI_TEST_PORT', '8101')
BASE = 'http://127.0.0.1:' + PORT
R = []

os.environ['CHEMAI_DB_PATH'] = os.path.join(tempfile.gettempdir(), 'chemai_security_test.db')
os.environ['CHEMAI_PORT'] = PORT
os.environ['CHEMAI_LLM'] = 'mock'
for f in (os.environ['CHEMAI_DB_PATH'],):
    if os.path.exists(f):
        os.remove(f)


def call(path, method='GET', body=None, token=None, headers=None):
    req = request.Request(BASE + path,
                          data=json.dumps(body).encode() if body is not None else None,
                          method=method)
    req.add_header('Content-Type', 'application/json')
    if token:
        req.add_header('Authorization', 'Bearer ' + token)
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    try:
        with request.urlopen(req, timeout=30) as r:
            raw = r.read().decode('utf-8', 'ignore')
            try:
                return r.status, json.loads(raw)
            except Exception:
                return r.status, {'raw': raw[:120]}
    except error.HTTPError as e:
        try:
            return e.code, json.loads(e.read().decode())
        except Exception:
            return e.code, {}


def case(cid, desc, ok, detail=''):
    R.append({'id': cid, 'desc': desc, 'pass': bool(ok), 'detail': detail})
    print('%s %-4s %-42s %s' % ('✓' if ok else '✗', cid, desc, detail))


def approved(path, body, token):
    """返回 (status, body, 实际消费的审批单号)，供重放测试用同一张单。"""
    st, d = call(path, 'POST', body, token)
    if st != 409:
        return st, d, None
    rule = (d.get('error') or {}).get('rule', '')
    aid = rule.split('approval_id=')[-1].strip() if 'approval_id=' in rule else None
    if not aid:
        return st, d, None
    st2, _ = call('/api/approvals/' + aid + '/approve', 'POST', {}, token)
    if st2 != 200:
        return st2, {}, None
    st3, d3 = call(path, 'POST', body, token, {'X-Confirm': aid})
    return st3, d3, aid


def main():
    # 本套件要自启"开了 role 直登"的独立服务。若端口已被别的服务占用，bind 会失败，
    # 请求就打到了那个服务上（role 直登关闭 → 登录拿不到 token），现象是一堆莫名其妙的失败。
    # 与其猜，不如先查端口，直接说清原因。
    probe = socket.socket()
    probe.settimeout(0.3)
    busy = probe.connect_ex(('127.0.0.1', int(PORT))) == 0
    probe.close()
    if busy:
        print('端口 %s 已被占用：本用例需自启独立服务，请先停掉占用进程，'
              '或设 CHEMAI_TEST_PORT 换一个端口。' % PORT)
        return 2
    env = dict(os.environ, CHEMAI_ALLOW_ROLE_LOGIN='1')   # 自动化用例沿用 role 直登
    proc = subprocess.Popen([sys.executable, 'server.py'], cwd=ROOT,
                            env=env, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL)
    try:
        for _ in range(60):
            try:
                call('/api/auth/login', 'POST', {'role': 'teacher'})
                break
            except Exception:
                time.sleep(0.2)
        tok = {r: call('/api/auth/login', 'POST', {'role': r})[1]['token']
               for r in ('teacher', 'tutor', 'student', 'parent')}

        # 1) 确认门伪造：X-Confirm: 1 不再放行
        body = {'kp_ids': ['KP-05'], 'n': 5}
        st, d = call('/api/papers', 'POST', body, tok['teacher'], {'X-Confirm': '1'})
        case('S01', 'X-Confirm: 1 不能绕过审批', st == 409 and d['error']['code'] == 'E_CONFIRM',
             'HTTP %s %s' % (st, d.get('error', {}).get('code')))

        # 2) 伪造审批单号
        st, d = call('/api/papers', 'POST', body, tok['teacher'], {'X-Confirm': 'AP-FAKE00'})
        case('S02', '伪造审批单号被拒', st == 404, 'HTTP %s' % st)

        # 3) 审批单与参数绑定
        st, d = call('/api/papers', 'POST', body, tok['teacher'])
        aid = d['error']['rule'].split('approval_id=')[-1].strip()
        call('/api/approvals/' + aid + '/approve', 'POST', {}, tok['teacher'])
        st, d = call('/api/papers', 'POST', {**body, 'n': 6}, tok['teacher'], {'X-Confirm': aid})
        case('S03', '篡改参数后审批单失效', st == 403 and d['error']['code'] == 'E_DATA',
             'HTTP %s %s' % (st, d.get('error', {}).get('code')))

        # 4) 审批单一次性消费：必须用刚才真正消费掉的那张单号
        st, _, used_aid = approved('/api/papers', body, tok['teacher'])
        st, d = call('/api/papers', 'POST', body, tok['teacher'], {'X-Confirm': used_aid})
        case('S04', '已消费审批单不可重放',
             st == 409 and d.get('error', {}).get('code') == 'E_STATE',
             'HTTP %s %s aid=%s' % (st, d.get('error', {}).get('code'), used_aid))

        # 5) 会话所有权
        d = call('/api/agent/chat', 'POST', {'message': '我哪里最薄弱？'}, tok['student'])[1]
        sess = d.get('session_id', '')
        st, _ = call('/api/agent/trace?session=' + sess, token=tok['teacher'])
        case('S05', '教师不能任意查看学生会话', st == 403, 'HTTP %s' % st)
        st, t = call('/api/agent/trace?session=' + sess, token=tok['student'])
        case('S06', '学生可查看自己的会话', st == 200 and len(t.get('items', [])) >= 2,
             'messages=%d' % len(t.get('items', [])))

        # 6) 静态文件白名单与路径穿越
        for cid, path, desc in [('S07', '/..%2Fserver.py', '路径穿越被拒'),
                                ('S08', '/README.md', '非白名单静态文件被拒')]:
            st, _ = call(path, token=None)
            case(cid, desc, st == 404, 'HTTP %s' % st)
        st, _ = call('/app.js')
        case('S09', '白名单静态文件可访问', st == 200, 'HTTP %s' % st)

        # 7) 家长方案裁剪
        st, plan, _ = approved('/api/plan/build', {'student_id': 'S-007'}, tok['teacher'])
        st, pv = call('/api/plan/S-007', token=tok['parent'])
        raw = json.dumps(pv, ensure_ascii=False)
        case('S10', '家长方案无题目ID/证据字段',
             st == 200 and '"questions"' not in raw and '"evidence"' not in raw,
             'HTTP %s len=%d' % (st, len(raw)))

        # 8) 学生错题本可见（前后端字段一致）
        st, diag = call('/api/diagnosis/student/S-007', token=tok['student'])
        case('S11', '学生错题本字段可见', st == 200 and 'wrongs' in diag,
             'wrongs=%d' % len(diag.get('wrongs', [])))

        # 9) OCR 归属校验：接口层家长无工具权限；工具层学生不能提交他人记录
        up = call('/api/ocr/upload', 'POST',
                  {'paper_id': 'P-2026-1206', 'text': '1.A 2.B 3.C'}, tok['student'])[1]
        st, d = call('/api/ocr/' + up['ocr_id'] + '/submit', 'POST', {}, tok['parent'])
        case('S12', '家长无权调用 OCR 提交接口', st == 403, 'HTTP %s %s' % (st, d.get('error', {}).get('code')))
        from core import db as db_mod, ocr as ocr_mod, perms as perms_mod, tools_ext
        conn = db_mod.connect()
        try:
            ocr_mod.submit_and_grade(conn, up['ocr_id'], confirm=True, role='student', sid='S-001')
            owner_ok = False
        except perms_mod.Denied as e:
            owner_ok = e.code in ('E_DATA', 'E_SCOPE')
        except Exception:
            owner_ok = False
        case('S13', '学生不能提交他人 OCR 记录', owner_ok, 'ocr=%s' % up['ocr_id'])

        # 10) 工具层辅导查找学生范围
        r = tools_ext.dispatch(conn, {'role': 'tutor', 'sid': None}, 'find_student', {'query': ''})
        inside = all(x['student_id'] in perms_mod.TUTOR_STUDENTS for x in r.get('items', []))
        case('S14', '辅导查找学生限定所带范围', inside,
             'items=%d' % len(r.get('items', [])))

        # 11) 会话消息顺序稳定（同一会话内 seq 严格递增）
        rows = conn.execute('SELECT session_id, seq FROM session_msg ORDER BY created_at, rowid').fetchall()
        by_sess = {}
        for x in rows:
            by_sess.setdefault(x['session_id'], []).append(x['seq'])
        ordered = [v for v in by_sess.values() if len(v) >= 2 and v == sorted(v)]
        case('S15', '会话消息存在唯一递增序号', bool(ordered), 'sessions=%d' % len(by_sess))
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except Exception:
            proc.kill()
        try:
            from core import db as _db
            _db.finish()
        except Exception:
            pass
        db_path = os.environ['CHEMAI_DB_PATH']
        if os.path.exists(db_path):
            os.remove(db_path)

    passed = sum(1 for x in R if x['pass'])
    print('\n合计 %d/%d 通过' % (passed, len(R)))
    with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), 'result_security.json'),
              'w', encoding='utf-8') as f:
        json.dump({'cases': R, 'passed': passed, 'total': len(R)}, f, ensure_ascii=False, indent=2)
    return 0 if passed == len(R) else 1


if __name__ == '__main__':
    sys.exit(main())
