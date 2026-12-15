# -*- coding: utf-8 -*-
"""第三轮加固回归：直登后门关闭 / 登出撤销 / 编造数字门禁 / token 携带 uid。

自启**默认配置**的独立临时服务（CHEMAI_TEST_PORT 默认 8105，不开 role 直登开关）
+ 临时 DB。与前面几套不同，这里刻意不设 CHEMAI_ALLOW_ROLE_LOGIN，
以真实复现生产默认状态下的越权后门是否已堵住。
用法：python tests/test_hardening2.py
"""
import json, os, socket, subprocess, sys, tempfile, time
from urllib import request, error

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PORT = int(os.environ.get('CHEMAI_TEST_PORT', '8105'))
BASE = 'http://127.0.0.1:%d' % PORT
PASS = FAIL = 0
sys.path.insert(0, ROOT)


def check(name, cond, detail=''):
    global PASS, FAIL
    if cond:
        PASS += 1
        print('  PASS  %-26s %s' % (name, detail))
    else:
        FAIL += 1
        print('  FAIL  %-26s %s' % (name, detail))


def call(path, method='GET', body=None, token=None):
    data = json.dumps(body).encode() if body is not None else None
    req = request.Request(BASE + path, data=data, method=method)
    req.add_header('Content-Type', 'application/json')
    if token:
        req.add_header('Authorization', 'Bearer ' + token)
    try:
        with request.urlopen(req, timeout=20) as r:
            return r.status, json.loads(r.read().decode())
    except error.HTTPError as e:
        try:
            return e.code, json.loads(e.read().decode())
        except Exception:
            return e.code, {}


def main():
    # 端口被占用时探活会立刻成功、指向陌生服务：先查端口，避免"环境问题"伪装成"代码问题"
    _p = socket.socket(); _p.settimeout(0.3)
    _busy = _p.connect_ex(('127.0.0.1', PORT)) == 0
    _p.close()
    if _busy:
        print('端口 %d 已被占用：本用例需自启独立服务，请先停掉占用进程，'
              '或设 CHEMAI_TEST_PORT 换端口' % PORT)
        return 2
    db_path = os.path.join(tempfile.mkdtemp(prefix='chemai-h2-'), 'h2.db')
    env = dict(os.environ, CHEMAI_PORT=str(PORT), CHEMAI_DB_PATH=db_path, CHEMAI_HOST='127.0.0.1',
               CHEMAI_LLM='mock')  # 固定 mock：本套件测默认鉴权行为，与模型无关
    env.pop('CHEMAI_ALLOW_ROLE_LOGIN', None)   # 确保默认关闭
    env.pop('CHEMAI_LLM_KEY', None); env.pop('CHEMAI_LLM_KEY2', None)
    proc = subprocess.Popen([sys.executable, os.path.join(ROOT, 'server.py')], env=env,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        for _ in range(100):
            try:
                request.urlopen(BASE + '/', timeout=1).read()
                break
            except Exception:
                if proc.poll() is not None:
                    raise RuntimeError('临时服务启动失败')
                time.sleep(0.2)

        print('== 第三轮加固回归 ==\n[1] 无密码 role 直登后门')
        for role in ('admin', 'teacher', 'student'):
            st, d = call('/api/auth/login', 'POST', {'role': role})
            check('直登被拒 %s' % role, st == 401 and d.get('error', {}).get('code') == 'E_AUTH',
                  'HTTP %s' % st)

        print('[2] 账号密码登录 + token 携带 uid')
        st, adm = call('/api/auth/login', 'POST', {'account': 'admin', 'password': '123456'})
        tok = adm.get('token', '')
        check('账号密码登录 200', st == 200 and bool(tok), 'role=%s' % adm.get('role'))
        # token body = base64(uid|role|exp|nonce)
        import base64 as _b64
        try:
            body = _b64.urlsafe_b64decode(tok.split('.')[0].encode()).decode()
            parts = body.split('|')
        except Exception:
            parts = []
        check('token 含 uid 四段', len(parts) == 4 and parts[0] == 'U-ADM' and parts[1] == 'admin',
              'body=%s' % body if parts else 'decode failed')

        print('[3] 登出撤销：旧 token 立即失效')
        st, lo = call('/api/auth/logout', 'POST', {}, tok)
        check('登出接口 200', st == 200, 'HTTP %s' % st)
        st2, _ = call('/api/admin/capabilities', token=tok)
        check('撤销后 token 401', st2 == 401, 'HTTP %s' % st2)

        print('[4] 管理员可审批敏感写操作')
        st, t = call('/api/auth/login', 'POST', {'account': 'teacher', 'password': '123456'})
        ttok = t.get('token', '')
        st, sa = call('/api/auth/login', 'POST', {'account': 'admin', 'password': '123456'})
        atok = sa.get('token', '')
        st, d = call('/api/papers', 'POST', {'kp_ids': ['KP-001'], 'n': 2}, ttok)
        rule = (d.get('error') or {}).get('rule', '')
        aid = rule.split('approval_id=')[-1].strip() if 'approval_id=' in rule else ''
        check('组卷需审批 409', st == 409 and bool(aid), 'aid=%s' % aid)
        if aid:
            st2, ap = call('/api/approvals/%s/approve' % aid, 'POST', {}, atok)
            check('管理员审批 200 且标记自批=false',
                  st2 == 200 and ap.get('self_approved') is False,
                  'HTTP %s self_approved=%s' % (st2, ap.get('self_approved')))

        print('[5] 编造数字门禁（纯函数，无需服务）')
        from core.agent import grounding_check
        obs = '掌握度 40% 错题 9 题 均分 75 分 学生 41 人'
        for fake in ('编造了 137 道题', '正确率 63%', '错了 88 题', '得分 52 分'):
            g = grounding_check(fake, obs, '', '')
            check('编造被识别 %s' % fake.split()[-1], not g['ok'] and bool(g['untraced']),
                  'untraced=%s' % g['untraced'])
        # 合法派生不应误伤：百分比换算 + 依据中真实出现的数字
        for legit in ('掌握度 40%', '错了 9 题', '均分 75 分'):
            g = grounding_check(legit, obs, '', '')
            check('合法不误伤 %s' % legit, g['ok'], 'untraced=%s' % g['untraced'])

        print('[6] 记忆压缩摘要进上下文（纯函数，隔离内存库）')
        import sqlite3 as _sq
        from core.db import SCHEMA
        conn = _sq.connect(':memory:'); conn.row_factory = _sq.Row
        conn.executescript(SCHEMA)
        conn.execute("INSERT INTO profile(student_id,name,weak_kps,trend,updated_at) "
                     "VALUES('S-999','测试','[]','[]','2026-12-06 10:00')")
        for i in range(20):
            long_txt = '这条消息用于撑大上下文预算，内容较长，重复填充文字。' * 6
            conn.execute("INSERT INTO session_msg(id,session_id,role,content,tool_calls,created_at,seq) "
                         "VALUES(?,?,?,?,?,?,?)",
                         ('M-%d' % i, 'SESS-X', 'user' if i % 2 == 0 else 'assistant',
                          long_txt, None, '2026-12-06 10:%02d' % (i % 60), i + 1))
        conn.commit()
        from core import memory as _mem
        r = _mem.build_context(conn, 'S-999', 'SESS-X')
        sys_msgs = [m for m in r['messages'] if m['role'] == 'system']
        check('压缩触发', r['compressed'] is True and r['dropped'] > 0,
              'compressed=%s dropped=%s' % (r['compressed'], r['dropped']))
        check('摘要进入上下文', any('已压缩' in (m['content'] or '') for m in sys_msgs),
              'system 消息数=%d' % len(sys_msgs))
        conn.close()

        print('[7] 班级排名回退最近已批改卷（纯函数，隔离内存库）')
        conn = _sq.connect(':memory:'); conn.row_factory = _sq.Row
        conn.executescript(SCHEMA)
        conn.execute("INSERT INTO paper(id,title,kp_ids,question_ids,creator,class_id,created_at) "
                     "VALUES('P-1','t','[]','[]','U','C-01','2026-12-06 10:00')")
        conn.execute("INSERT INTO paper(id,title,kp_ids,question_ids,creator,class_id,created_at) "
                     "VALUES('P-2','t2','[]','[]','U','C-01','2026-12-07 10:00')")
        conn.execute("INSERT INTO submission(id,paper_id,student_id,score,submitted_at,graded_at) "
                     "VALUES('S1','P-1','S-001',80,'2026-12-06 11:00','2026-12-06 11:05')")
        conn.execute("INSERT INTO submission(id,paper_id,student_id,score,submitted_at,graded_at) "
                     "VALUES('S2','P-2','S-002',NULL,'2026-12-07 11:00',NULL)")
        conn.commit()
        from core import service as _svc
        rr = _svc.rank(conn)
        check('排名回退到已批改卷', rr['count'] == 1 and rr['rows'][0]['student_id'] == 'S-001',
              'count=%d rows=%s' % (rr['count'], [x['student_id'] for x in rr['rows']]))
        conn.close()

        print('[8] 真实日期与 habit_stats 口径（纯函数，隔离内存库）')
        from datetime import date as _date, timedelta as _td
        import core.service as _svc_mod
        check('TODAY 为真实今天', _svc_mod.TODAY == _date.today().isoformat(),
              'TODAY=%s' % _svc_mod.TODAY)
        conn = _sq.connect(':memory:'); conn.row_factory = _sq.Row
        conn.executescript(SCHEMA)
        _today = _date.today()
        conn.execute("INSERT INTO paper(id,title,kp_ids,question_ids,creator,class_id,created_at) "
                     "VALUES('P-1','t','[]','[]','U','C-01',?)", (_today.isoformat() + ' 10:00',))
        conn.execute("INSERT INTO submission(id,paper_id,student_id,score,submitted_at,graded_at) "
                     "VALUES('S1','P-1','S-007',80,?,?)", (_today.isoformat() + ' 11:00', _today.isoformat() + ' 11:05'))
        conn.execute("INSERT INTO submission(id,paper_id,student_id,score,submitted_at,graded_at) "
                     "VALUES('S2','P-1','S-007',NULL,?,NULL)", (_today.isoformat() + ' 12:00',))
        conn.commit()
        hs = _svc_mod.habit_stats(conn, 'S-007')
        from core import tools_ext as _tx
        out = _tx.dispatch(conn, {'role': 'student', 'sid': 'S-007'}, 'habit_stats', {})
        check('habit_stats 工具=本周已批改口径',
              out.get('practice_times') == hs['times'] and out.get('window_days') == 7,
              'tool=%s service=%s window=%s' % (out.get('practice_times'), hs['times'], out.get('window_days')))
        conn.close()

        print('[9] 登出撤销名单惰性清理（防内存泄漏）')
        import server as _srv
        _t = _srv.make_token('student', uid='U-STU')
        _n = _srv.token_nonce(_t)
        _srv.revoke_token(_t)
        check('撤销后旧 token 失效', _srv.parse_token(_t) is None, '')
        with _srv._REVOKED_LOCK:
            _srv._REVOKED[_n] = time.time() - (_srv.TOKEN_TTL + 120)  # 模拟该 nonce 已撤销超 TTL
        _srv.parse_token(_srv.make_token('student', uid='U-STU'))  # 触发惰性清理
        with _srv._REVOKED_LOCK:
            _cleaned = _n not in _srv._REVOKED
        check('过期 nonce 被惰性清理', _cleaned, '_REVOKED 剩余 %d 条' % len(_srv._REVOKED))

        print('[10] 空数据健壮性（fsrs None / parent_report 空画像 / rank 去重）')
        from core import algo as _algo
        try:
            _s, _d, _gap = _algo.fsrs_next(None, None, None)
            _ok_fsrs = isinstance(_s, float) and isinstance(_d, float) and isinstance(_gap, int)
        except Exception:
            _ok_fsrs = False
        check('fsrs_next 接受 None 参数', _ok_fsrs,
              'S=%s D=%s gap=%s' % (_s, _d, _gap) if _ok_fsrs else '')

        conn = _sq.connect(':memory:'); conn.row_factory = _sq.Row
        conn.executescript(SCHEMA)
        # profile 的 weak_kps/trend 是可空 TEXT 列：NULL 时 parent_report 不应崩
        conn.execute("INSERT INTO profile(student_id,name,weak_kps,trend,updated_at) "
                     "VALUES('S-007','测试',NULL,NULL,?)", (_today.isoformat() + ' 10:00',))
        # 同一学生同一卷"再答一次"两次（均已批改），rank 按学生去重取最近一次（12:05 那条）
        conn.execute("INSERT INTO paper(id,title,kp_ids,question_ids,creator,class_id,created_at) "
                     "VALUES('P-1','t','[]','[]','U','C-01',?)", (_today.isoformat() + ' 10:00',))
        conn.execute("INSERT INTO submission(id,paper_id,student_id,score,submitted_at,graded_at) "
                     "VALUES('S1','P-1','S-007',80,?,?)",
                     (_today.isoformat() + ' 11:00', _today.isoformat() + ' 11:05'))
        conn.execute("INSERT INTO submission(id,paper_id,student_id,score,submitted_at,graded_at) "
                     "VALUES('S2','P-1','S-007',90,?,?)",
                     (_today.isoformat() + ' 12:00', _today.isoformat() + ' 12:05'))
        conn.commit()
        try:
            _rep = _svc_mod.parent_report(conn, 'S-007')
            _ok_rep = isinstance(_rep.get('cards'), dict) and _rep.get('focus') == []
        except Exception:
            _ok_rep = False
        check('parent_report 容忍 NULL 画像', _ok_rep, '')
        _rr2 = _svc_mod.rank(conn)
        check('rank 按学生去重取最近一次已批改',
              _rr2['count'] == 1 and _rr2['rows'][0]['score'] == 90
              and _rr2['rows'][0]['submission_id'] == 'S2',
              'count=%d score=%s sid=%s' % (_rr2['count'],
                                            _rr2['rows'][0]['score'] if _rr2['rows'] else None,
                                            _rr2['rows'][0]['submission_id'] if _rr2['rows'] else None))
        conn.close()

        print('[11] 出口字段裁剪（visible_fields 已接入 _dispatch）')
        st, su = call('/api/auth/login', 'POST', {'account': 'student', 'password': '123456'})
        stok = su.get('token', '')
        st, paper = call('/api/papers/P-2026-1206', token=stok)
        qs = (paper or {}).get('questions') or []
        check('学生试卷不含 answer', st == 200 and bool(qs) and all('answer' not in q for q in qs),
              'HTTP %s questions=%d' % (st, len(qs)))
        st, pa = call('/api/auth/login', 'POST', {'account': 'parent', 'password': '123456'})
        ptok = pa.get('token', '')
        st, dg = call('/api/diagnosis/student/S-007', token=ptok)
        check('家长诊断不含 wrongs', st == 200 and 'wrongs' not in (dg or {}),
              'HTTP %s keys=%s' % (st, list(dg or {})))
        from core import perms as _p
        _v = _p.view('student', 'paper_view', {'questions': [{'id': 'Q-1', 'answer': 'A'}]})
        _v2 = _p.view('parent', 'student_diagnosis', {'wrongs': [1], 'raw_answers': [], 'rank': 1, 'keep': 1})
        check('visible_fields 规则正确',
              'answer' not in _v['questions'][0] and _v2.get('keep') == 1
              and 'wrongs' not in _v2 and 'raw_answers' not in _v2 and 'rank' not in _v2, '')

        print('\n[汇总] 通过 %d 条 / 失败 %d 条 → %s' % (PASS, FAIL, 'PASS' if FAIL == 0 else 'FAIL'))
        return 0 if FAIL == 0 else 1
    finally:
        if proc.poll() is None:
            proc.terminate()


if __name__ == '__main__':
    sys.exit(main())
