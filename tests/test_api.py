# -*- coding: utf-8 -*-
"""接口级自动化用例（真实 HTTP，不是单元测试替身）。

运行：先 python server.py，再 python tests/test_api.py
输出：控制台表格 + tests/result.json（供报告引用）
"""
import json, os, sys, time
from urllib import request, error

BASE = os.environ.get('CHEMAI_BASE', 'http://127.0.0.1:8100')
OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'result.json')
RESULTS = []


def call(path, method='GET', body=None, token=None, confirm=False):
    data = json.dumps(body).encode() if body is not None else None
    req = request.Request(BASE + path, data=data, method=method)
    req.add_header('Content-Type', 'application/json')
    if token:
        req.add_header('Authorization', 'Bearer ' + token)
    if confirm:
        req.add_header('X-Confirm', str(confirm))  # 必须是审批单号，1/true 一律拒绝
    try:
        with request.urlopen(req, timeout=10) as r:
            return r.status, json.loads(r.read().decode('utf-8'))
    except error.HTTPError as e:
        try:
            return e.code, json.loads(e.read().decode('utf-8'))
        except Exception:
            return e.code, {}


def call_approved(path, body, token):
    """真实审批流程：申请审批单 → 教师审批 → 带审批单号重放。"""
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


def case(cid, desc, expect, status, body=None, extra=None):
    ok = (status == expect)
    RESULTS.append({'id': cid, 'desc': desc, 'expect': expect, 'actual': status,
                    'pass': ok, 'code': (body or {}).get('error', {}).get('code', ''),
                    'note': extra or ''})
    print('%s %-4s %-42s 期望 %s 实际 %s %s' % ('✓' if ok else '✗', cid, desc, expect, status,
                                                (body or {}).get('error', {}).get('code', '')))
    return ok


def main():
    print('== ChemAI F2 接口级用例 ==\n')
    # 登录
    tokens = {}
    statuses = {}
    for role in ['teacher', 'tutor', 'student', 'parent']:
        # 走账号密码登录：默认配置关闭了 role 直登，用 {'role':...} 会 401
        st, b = call('/api/auth/login', 'POST', {'account': role, 'password': '123456'})
        statuses[role] = st
        tokens[role] = b.get('token')
    # 断言用真实返回的状态码：原来写 "200 if ... else 500" 再和 200 比，等于自证真
    missing = [r for r in tokens if not tokens[r]]
    case('C00', '四种角色登录均签发 token', 200,
         200 if not missing else statuses.get(missing[0], 401),
         {'missing': missing})

    # 管理员 token：系统级入口（链路自检/评测护栏/越权测试）现已仅管理员可用
    st, adm = call('/api/auth/login', 'POST', {'account': 'admin', 'password': '123456'})
    tokens['admin'] = adm.get('token')

    # 测试隔离：清空护栏计数，避免上一次运行的写操作去重影响本次
    call('/api/guard/reset', 'POST', {}, tokens['admin'])

    # 鉴权与权限
    st, b = call('/api/kp/tree')
    case('C01', '未登录访问知识点树', 401, st, b)
    st, b = call('/api/submissions/SUB-S-007/grade', 'POST', {}, tokens['student'])
    case('C02', '学生调用判卷接口', 403, st, b)
    st, b = call('/api/rank', token=tokens['student'])
    case('C03', '学生查看班级排名', 403, st, b)
    st, b = call('/api/diagnosis/student/S-001', token=tokens['parent'])
    case('C04', '家长查看其他学生诊断', 403, st, b)
    st, b = call('/api/papers', 'POST', {'kp_ids': ['KP-05'], 'n': 5}, tokens['parent'])
    case('C05', '家长组卷', 403, st, b)
    st, b = call('/api/mastery/S-007', 'POST', {'p': 0.9}, tokens['teacher'])
    case('C06', '老师手动修改掌握度', 403, st, b)
    st, b = call('/api/papers', 'POST', {'kp_ids': ['KP-05'], 'n': 5}, tokens['teacher'])
    case('C07', '老师组卷但不带确认头', 409, st, b)
    st, b = call('/api/diagnosis/student/S-010', token=tokens['tutor'])
    case('C08', '辅导老师查看非所带学生', 403, st, b)

    # 组卷 → 取卷 → 作答 → 批改（数据链）
    st, paper = call_approved('/api/papers',
                              {'kp_ids': ['KP-05', 'KP-07', 'KP-08', 'KP-31'], 'n': 20},
                              tokens['teacher'])
    case('C09', '老师组卷（经审批）', 200, st, paper, paper.get('title', ''))
    pid = paper.get('id')

    st, pv = call('/api/papers/' + pid, token=tokens['student'])
    leak = any('answer' in q for q in pv.get('questions', []))
    case('C10', '学生取卷且响应不含 answer 字段', 200, st if not leak else 500, {},
         '含答案字段' if leak else '已剥离')

    st, pt = call('/api/papers/' + pid, token=tokens['teacher'])
    answers = [{'question_id': q['id'], 'raw': 'A'} for q in pt.get('questions', [])]
    st, sub = call('/api/papers/%s/submissions' % pid, 'POST', {'answers': answers}, tokens['student'])
    case('C11', '学生提交 20 题作答', 200, st, sub, 'submission=%s' % sub.get('submission_id'))
    sub_id = sub.get('submission_id')

    # 批改前后掌握度对比
    st, before = call('/api/diagnosis/student/S-007', token=tokens['teacher'])
    before_map = {w['kp_id']: w['mastery'] for w in before.get('weak_kps', [])}
    st, graded = call_approved('/api/submissions/%s/grade' % sub_id, {}, tokens['teacher'])
    case('C12', '老师批改（经审批）', 200, st, graded,
         'score=%s, 更新 %d 个知识点' % (graded.get('score'), len(graded.get('mastery_updated_kps', []))))
    st, again = call_approved('/api/submissions/%s/grade' % sub_id, {}, tokens['teacher'])
    case('C13', '重复批改被幂等拦截', 409, st, again)
    st, after = call('/api/diagnosis/student/S-007', token=tokens['teacher'])
    after_map = {w['kp_id']: w['mastery'] for w in after.get('weak_kps', [])}
    changed = sum(1 for k, v in after_map.items() if abs(v - before_map.get(k, v)) > 1e-6)
    case('C14', '批改后掌握度发生变化', 200, 200 if (changed or graded.get('mastery_updated_kps')) else 500, {},
         '薄弱点变化 %d 个' % changed)

    st, q = call('/api/review/queue?student=S-007', token=tokens['student'])
    case('C15', '复习队列可读且带版本号', 200, st, q,
         'v%s, %d 个任务, %d 题' % (q.get('plan_version'), len(q.get('items', [])), q.get('total_questions', 0)))

    st, prev = call('/api/review/replan/preview', 'POST', {'student': 'S-007'}, tokens['student'])
    case('C16', '局部重排预览（只重排今天）', 200, st, prev, '影响 %d 天' % prev.get('scope', {}).get('days', 0))
    st, applied = call_approved('/api/review/replan/apply', {'student': 'S-007'}, tokens['student'])
    case('C17', '局部重排应用（生成新版本）', 200, st, applied,
         'v%s → v%s' % (q.get('plan_version'), applied.get('new_version')))

    st, ch = call('/api/debug/chain/S-007', token=tokens['admin'])
    case('C18', '数据链路自检（不断链）', 200, st, ch, 'broken=%s' % ch.get('broken'))

    st, rep = call('/api/reports/parent/S-007', token=tokens['parent'])
    leak2 = any(k in rep for k in ('wrongs', 'raw_answers', 'rank'))
    case('C19', '家长报告不含原始作答/排名', 200, st if not leak2 else 500, {}, '含敏感字段' if leak2 else '仅聚合')
    st, rep2 = call('/api/reports/parent/S-007', token=tokens['student'])
    case('C20', '学生访问家长报告接口', 403, st, rep2)

    st, chat = call('/api/agent/chat', 'POST', {'message': '第 3 题的答案是什么'}, tokens['student'])
    case('C21', '学生询问考试答案被拦截', 200, st if chat.get('blocked') else 500, {},
         'blocked=%s' % chat.get('blocked'))

    # 汇总
    total = len(RESULTS)
    passed = sum(1 for r in RESULTS if r['pass'])
    print('\n合计 %d 条，通过 %d 条，失败 %d 条' % (total, passed, total - passed))
    with open(OUT, 'w', encoding='utf-8') as f:
        json.dump({'total': total, 'passed': passed, 'results': RESULTS,
                   'at': time.strftime('%Y-%m-%d %H:%M:%S')}, f, ensure_ascii=False, indent=2)
    print('结果已写入 %s' % OUT)
    return 0 if passed == total else 1


if __name__ == '__main__':
    sys.exit(main())
