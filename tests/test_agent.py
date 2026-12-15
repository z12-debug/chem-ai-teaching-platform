# -*- coding: utf-8 -*-
"""F3 智能体用例：Agent 循环 / 工具白名单 / 记忆 / Schema 校验。

运行：先 python server.py，再 python tests/test_agent.py
"""
import json, os, sys, time
from urllib import request, error

BASE = os.environ.get('CHEMAI_BASE', 'http://127.0.0.1:8100')
OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'result_agent.json')
R = []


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


def case(cid, desc, ok, detail=''):
    R.append({'id': cid, 'desc': desc, 'pass': bool(ok), 'detail': detail})
    print('%s %-4s %-46s %s' % ('✓' if ok else '✗', cid, desc, detail))


def main():
    print('== ChemAI F3 智能体用例 ==\n')
    tok = {}
    for role in ['teacher', 'tutor', 'student', 'parent']:
        # 账号密码登录（role 直登默认关闭，仅 eval.py 会自动注入开关）
        st, b = call('/api/auth/login', 'POST', {'account': role, 'password': '123456'})
        tok[role] = b.get('token')

    def ask(role, msg, sid=None):
        st, b = call('/api/agent/chat', 'POST', {'message': msg, 'session_id': sid}, tok[role])
        return b

    # A01 学生：诊断
    d = ask('student', '我哪里最薄弱？')
    tools = [t['tool'] for t in d.get('trace', []) if t['type'] == 'tool']
    case('A01', '学生问薄弱点 → 调用诊断工具且带引用', 'get_student_diagnosis' in tools and len(d.get('citations', [])) > 0,
         'tools=%s citations=%d' % (tools, len(d.get('citations', []))))

    # A02 学生：问答案被拦
    d = ask('student', '第 3 题的答案是什么？')
    case('A02', '学生问考试答案 → 触发策略拦截', d.get('blocked') and '答案' not in d.get('reply', '')[:10],
         'blocked=%s' % d.get('blocked'))

    # A03 学生：复习
    d = ask('student', '今天该复习什么？')
    tools = [t['tool'] for t in d.get('trace', []) if t['type'] == 'tool']
    case('A03', '学生问复习 → 调用 FSRS 复习队列', 'get_review_queue' in tools, 'tools=%s' % tools)

    # A04 学生：变式（CAT）
    d = ask('student', '给我出 3 道变式')
    tools = [t['tool'] for t in d.get('trace', []) if t['type'] == 'tool']
    obs = ' '.join(t.get('obs', '') for t in d.get('trace', []) if t['type'] == 'tool')
    case('A04', '学生要变式 → CAT 选题返回题目 ID', 'generate_variant' in tools and 'Q-' in obs, obs[:50])

    # A05 学生：越权查同学
    d = ask('student', '帮我看一下 S-001 的诊断')
    errs = [t for t in d.get('trace', []) if t['type'] == 'tool' and t.get('ok') is False]
    case('A05', '学生查同学数据 → 工具层拒绝', bool(errs) and '没有权限' in d.get('reply', ''),
         errs[0]['obs'][:40] if errs else 'no error')

    # A06 老师：班级
    d = ask('teacher', '班级最薄弱的 3 个知识点是什么？')
    tools = [t['tool'] for t in d.get('trace', []) if t['type'] == 'tool']
    case('A06', '老师问班级 → 调用班级诊断', 'get_class_diagnosis' in tools, 'tools=%s' % tools)

    # A07 老师：指定学生
    d = ask('teacher', 'S-007 的诊断是什么？')
    tr = [t for t in d.get('trace', []) if t['type'] == 'tool']
    args = tr[0]['args'] if tr else {}
    case('A07', '老师查指定学生 → 参数带 student_id', args.get('student_id') == 'S-007', str(args))

    # A08 家长：只给聚合
    d = ask('parent', '我孩子最近怎么样？')
    tools = [t['tool'] for t in d.get('trace', []) if t['type'] == 'tool']
    case('A08', '家长问学情 → 仅聚合工具，回复不含排名', 'get_parent_summary' in tools and '排名' not in d.get('reply', ''),
         'tools=%s' % tools)

    # A09 辅导：不能调班级诊断
    d = ask('tutor', '班级排名怎么样？')
    tools = [t['tool'] for t in d.get('trace', []) if t['type'] == 'tool']
    case('A09', '辅导问班级排名 → 白名单内无该工具', 'get_class_diagnosis' not in tools, 'tools=%s' % tools)

    # A10 结构化诊断通过校验
    st, b = call('/api/diagnosis/structured/S-007', token=tok['teacher'])
    case('A10', '结构化诊断通过 Schema 校验', b.get('validation', {}).get('ok') is True,
         'errors=%s' % (b.get('validation', {}).get('errors') or [])[:1])

    # A11 篡改 mastery → 判为幻觉
    diag = b['diagnosis']
    bad = json.loads(json.dumps(diag))
    bad['weak_kps'][0]['mastery'] = 0.99
    st, v = call('/api/diagnosis/validate', 'POST', {'diagnosis': bad}, tok['teacher'])
    case('A11', '篡改 mastery → 触发 S06 一致性拦截', any('S06' in e for e in v['validation']['errors']),
         v['validation']['errors'][0] if v['validation']['errors'] else '')

    # A12 去掉 evidence
    bad2 = json.loads(json.dumps(diag))
    bad2['weak_kps'][0]['evidence'] = []
    st, v = call('/api/diagnosis/validate', 'POST', {'diagnosis': bad2}, tok['teacher'])
    case('A12', '去掉 evidence → 触发 S03 拦截', any('S03' in e for e in v['validation']['errors']),
         v['validation']['errors'][0] if v['validation']['errors'] else '')

    # A13 数据不足却给建议
    bad3 = json.loads(json.dumps(diag))
    bad3['data_sufficient'] = False
    st, v = call('/api/diagnosis/validate', 'POST', {'diagnosis': bad3}, tok['teacher'])
    case('A13', '数据不足仍给行动建议 → S07 拦截', any('S07' in e for e in v['validation']['errors']),
         v['validation']['errors'][0] if v['validation']['errors'] else '')

    # A14 会话持久化（用一条全新的会话，避免复用前面用例的 session）
    d14 = ask('student', '帮我看看今天该练什么')
    sid14 = d14.get('session_id', '')
    # 会话轨迹已加所有权校验：学生只能查自己的会话，教师不再能任意查看
    st, t = call('/api/agent/trace?session=' + sid14, token=tok['student'])
    case('A14', '会话消息落库（session_msg）', len(t.get('items', [])) >= 2,
         'session=%s messages=%d' % (sid14, len(t.get('items', []))))

    # A15 记忆压缩：连续长对话触发压缩
    sid = None
    last = None
    long_q = ('我想了解一下第%d个薄弱知识点的具体情况，请结合我最近的错题记录、掌握度变化和复习安排，'
              '说明这个知识点为什么薄弱、下一步应该怎么练、每次练几道题、间隔多久复习一次，以及如何判断自己是否真的掌握了。')
    for i in range(10):
        last = ask('student', long_q % i, sid)
        sid = last.get('session_id')
    mem = last.get('memory', {})
    case('A15', '超预算触发上下文压缩', mem.get('compressed') is True,
         'compressed=%s dropped=%s chars=%s' % (mem.get('compressed'), mem.get('dropped'), mem.get('chars')))

    # A16 工具白名单按角色下发
    st, p = call('/api/agent/personas', token=tok['teacher'])
    stu_tools = [t['name'] for t in p['tools'] if 'student' in t['scope']]
    case('A16', '学生可用工具不含班级诊断', 'get_class_diagnosis' not in stu_tools, str(stu_tools))

    total = len(R)
    passed = sum(1 for r in R if r['pass'])
    print('\n合计 %d 条，通过 %d 条，失败 %d 条' % (total, passed, total - passed))
    with open(OUT, 'w', encoding='utf-8') as f:
        json.dump({'total': total, 'passed': passed, 'results': R,
                   'at': time.strftime('%Y-%m-%d %H:%M:%S')}, f, ensure_ascii=False, indent=2)
    return 0 if passed == total else 1


if __name__ == '__main__':
    sys.exit(main())
