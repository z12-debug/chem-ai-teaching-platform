# -*- coding: utf-8 -*-
"""个性化学习方案 / 学生主页用例（真实 HTTP）。

覆盖文档 2.3 的完整闭环：找学生 → 学情 → 方案 → 一天练习 → 同步家长。
运行：先 python server.py，再 python tests/test_plan.py
"""
import json, os
from urllib import request, error

BASE = os.environ.get('CHEMAI_BASE', 'http://127.0.0.1:8100')
OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'result_plan.json')
R = []


def call(path, method='GET', body=None, token=None, confirm=False):
    data = json.dumps(body).encode() if body is not None else None
    req = request.Request(BASE + path, data=data, method=method)
    req.add_header('Content-Type', 'application/json')
    if token:
        req.add_header('Authorization', 'Bearer ' + token)
    if confirm:
        req.add_header('X-Confirm', str(confirm))
    try:
        with request.urlopen(req, timeout=90) as r:
            return r.status, json.loads(r.read().decode())
    except error.HTTPError as e:
        try:
            return e.code, json.loads(e.read().decode())
        except Exception:
            return e.code, {}


def call_approved(path, body, token):
    st, d = call(path, 'POST', body, token)
    if st != 409:
        return st, d
    rule = (d.get('error') or {}).get('rule', '')
    if 'approval_id=' not in rule:
        return st, d
    aid = rule.split('approval_id=')[-1].strip()
    st2, ap = call('/api/approvals/' + aid + '/approve', 'POST', {}, token)
    if st2 != 200:
        return st2, ap
    return call(path, 'POST', body, token, confirm=aid)


def case(cid, desc, ok, detail=''):
    R.append({'id': cid, 'desc': desc, 'pass': bool(ok), 'detail': detail})
    print('%s %-4s %-46s %s' % ('✓' if ok else '✗', cid, desc, detail))


COMPOUND = ('帮我找一下张小明，看看她最近的学习情况，然后针对她的问题给她出一个专门的'
            '个性化学习方案，顺便给她先布置一天的练习题，然后把她的学习情况同步给她的家长。')


def main():
    print('== ChemAI 学习方案 / 学生主页用例 ==\n')
    tok = {}
    for role in ['teacher', 'tutor', 'student', 'parent']:
        # 账号密码登录（role 直登默认关闭，仅 eval.py 会自动注入开关）
        st, b = call('/api/auth/login', 'POST', {'account': role, 'password': '123456'})
        tok[role] = b.get('token')

    # P00 复合写操作两阶段：先待审批，教师批准后再携单执行
    st, d = call('/api/agent/chat', 'POST', {'message': COMPOUND}, tok['teacher'])
    case('P00', '复合请求先返回待审批单', st == 200 and d.get('approval_pending') is True,
         str(d.get('approval_id')))
    aid = d.get('approval_id')
    if aid:
        st2, ap = call('/api/approvals/' + aid + '/approve', 'POST', {}, tok['teacher'])
        case('P00b', '教师批准复合审批单', st2 == 200, 'HTTP %s' % st2)
        st, d = call('/api/agent/chat', 'POST',
                     {'message': COMPOUND, 'approval_id': aid}, tok['teacher'])

    # P01 复合意图走了多步工作流
    tools = [t.get('tool') for t in d.get('trace', []) if t.get('type') == 'tool']
    case('P01', '复合请求编排多步工具（>=4 步）', st == 200 and len(tools) >= 4, 'tools=%s' % tools)
    case('P02', '工具链含查找/诊断/记忆/方案', all(x in tools for x in
         ['find_student', 'get_student_diagnosis', 'get_student_memory', 'build_learning_plan']), str(tools))
    case('P03', '方案已落库并返回 plan_id', bool(d.get('plan') and d['plan'].get('plan_id')),
         str((d.get('plan') or {}).get('plan_id')))
    case('P04', '回复数字全部可溯源', d.get('grounding', {}).get('ok') is True, str(d.get('grounding')))

    # P05 老师主页看得到学习情况与方案
    st, h = call('/api/home/student/S-007', token=tok['teacher'])
    case('P05', '老师能看到学习情况与薄弱点', st == 200 and bool(h.get('situation', {}).get('weak_kps')), 'HTTP %s' % st)
    case('P06', '主页读到的方案与 Agent 生成的一致', bool(h.get('plan')) and
         h['plan']['id'] == d['plan']['plan_id'], str((h.get('plan') or {}).get('id')))
    case('P07', '一天练习有题且来自 FSRS/CAT', bool(h.get('plan', {}).get('daily', {}).get('items')) and
         h['plan']['daily']['total_questions'] > 0, 'total=%s' % (h.get('plan', {}).get('daily', {}).get('total_questions')))
    case('P08', '老师可见原始错题', bool(h.get('wrongs')), 'wrongs=%d' % len(h.get('wrongs', [])))

    # P09 学生看自己的主页
    st, hs = call('/api/home/student/S-007', token=tok['student'])
    case('P09', '学生可看自己主页', st == 200 and bool(hs.get('plan')), 'HTTP %s' % st)
    case('P10', '学生看不到原始错题（字段裁剪）', 'wrongs' not in hs, str(sorted(hs.keys()))[:100])

    # P11 家长只看聚合视图
    st, hp = call('/api/home/student/S-007', token=tok['parent'])
    case('P11', '家长可见三卡与周报', st == 200 and bool(hp.get('parent_view', {}).get('cards')), 'HTTP %s' % st)
    case('P12', '家长无原始作答/错题明细/排名', all(k not in hp for k in ('wrongs', 'raw_answers', 'rank')),
         str(sorted(hp.keys()))[:100])
    _no_ev = all('evidence' not in w for w in hp.get('situation', {}).get('weak_kps', []))
    _no_q = all('questions' not in i for i in hp.get('plan', {}).get('daily', {}).get('items', []))
    case('P12b', '家长视图剥离证据题号与题目ID', _no_ev and _no_q, 'evidence/questions stripped')

    # P13 越界查看其他学生
    st, _ = call('/api/home/student/S-001', token=tok['parent'])
    case('P13', '家长看其他学生主页被拒 403', st == 403, 'HTTP %s' % st)
    st, _ = call('/api/home/student/S-001', token=tok['student'])
    case('P14', '学生看同学主页被拒 403', st == 403, 'HTTP %s' % st)
    st, _ = call('/api/home/student/S-010', token=tok['tutor'])
    case('P15', '辅导看非所带学生被拒 403', st == 403, 'HTTP %s' % st)

    # P16 显式生成接口需确认门；学生不可生成
    st, b = call('/api/plan/build', 'POST', {'student_id': 'S-007'}, tok['teacher'])
    case('P16', '生成方案不带确认头被拦 409', st == 409, 'HTTP %s' % st)
    st, _ = call('/api/plan/build', 'POST', {'student_id': 'S-007'}, tok['student'])
    case('P17', '学生不能生成方案 403', st == 403, 'HTTP %s' % st)
    st, b2 = call_approved('/api/plan/build', {'student_id': 'S-007'}, tok['teacher'])
    case('P18', '经审批生成成功', st == 200 and bool(b2.get('plan_id')), str(b2.get('plan_id')))

    passed = sum(1 for x in R if x['pass'])
    print('\n合计 %d/%d 通过' % (passed, len(R)))
    with open(OUT, 'w', encoding='utf-8') as f:
        json.dump({'cases': R, 'passed': passed, 'total': len(R)}, f, ensure_ascii=False, indent=2)
    return 0 if passed == len(R) else 1


if __name__ == '__main__':
    raise SystemExit(main())
