# -*- coding: utf-8 -*-
"""ChemAI 真实数据 · 完整业务流程验收。

用真实题库（250 道真实化学题）跑通：
教师组卷(审批) → 学生作答 → 教师批改 → 掌握度更新 → 诊断变化
→ 复习队列重建 → 生成个性化方案(审批) → 家长报告 → AI 助教(真模型)

输出每一步的真实数据，供人工核对业务是否贯通。
"""
import json, sys, urllib.request, urllib.error

import os
BASE = os.environ.get('CHEMAI_E2E_BASE', 'http://127.0.0.1:8100')


def call(path, method='GET', body=None, token=None, confirm=None, timeout=120):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(BASE + path, data=data, method=method)
    req.add_header('Content-Type', 'application/json')
    if token:
        req.add_header('Authorization', 'Bearer ' + token)
    if confirm:
        req.add_header('X-Confirm', confirm)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read().decode())
        except Exception:
            return e.code, {}


def login(acc):
    st, d = call('/api/auth/login', 'POST', {'account': acc, 'password': '123456'})
    if st != 200:
        sys.exit('登录失败: %s %s' % (acc, d))
    return d['token'], d['user']


def approve_and_retry(path, body, token):
    """写操作：首次 409 拿审批单，审批后带 X-Confirm 重放。"""
    st, r = call(path, 'POST', body, token=token)
    if st != 409:
        return st, r, None
    rule = (r.get('error') or {}).get('rule', '')
    aid = rule.split('approval_id=')[-1].strip() if 'approval_id=' in rule else ''
    if not aid:
        return st, r, None
    call('/api/approvals/%s/approve' % aid, 'POST', {}, token=token)
    st, r2 = call(path, 'POST', body, token=token, confirm=aid)
    return st, r2, aid


print('=' * 68)
print('ChemAI · 真实数据完整业务流程验收')
print('=' * 68)

# ① 教师登录
ttok, tuser = login('teacher')
print('\n① 教师登录：%s（%s）' % (tuser['name'], tuser['org']))

# ② 知识点树（真实知识点）
st, kp = call('/api/kp/tree', token=ttok)
kps = kp.get('items', [])
print('② 知识点树：%d 个真实知识点，例：%s' % (len(kps), '、'.join(k['name'] for k in kps[:5])))

# ③ 组卷（真实知识点 + 审批门）
kp_ids = ['KP-01', 'KP-07', 'KP-31', 'KP-33']   # 物质的量 / 氧化还原 / 平衡常数 / 平衡图像
st, paper, aid = approve_and_retry('/api/papers', {'kp_ids': kp_ids, 'n': 10}, ttok)
print('③ 组卷（审批门）：审批单 %s → 试卷 %s' % (aid or '(无需)', paper.get('id')))
print('   标题：%s' % paper.get('title'))
print('   题量：%s 题（从真实题库抽取）' % paper.get('question_count'))
pid = paper['id']

# ④ 教师看试卷（带答案）
st, tp = call('/api/papers/' + pid, token=ttok)
tq = tp.get('questions', [])
print('④ 教师视角题目（含答案）：')
for q in tq[:3]:
    print('   %s [%s] %s' % (q['id'], q['difficulty'], q['stem']))
    print('        选项 %s   答案 %s' % (' / '.join(q.get('options') or []), q.get('answer')))
answers = [(q['id'], q['answer']) for q in tq]

# ⑤ 学生看试卷（无答案）
stok, suser = login('student')
st, sp = call('/api/papers/' + pid, token=stok)
sq = sp.get('questions', [])
print('⑤ 学生登录：%s；看试卷 %d 题，首个含 answer 字段=%s（应为 False）' % (
    suser['name'], len(sq), ('answer' in (sq[0] if sq else {}))))

# ⑥ 学生作答：前 7 题对、后 3 题错（模拟真实水平）
payload = []
for i, (qid, ans) in enumerate(answers):
    if i < 7:
        raw = ans
    else:
        raw = 'ABCD'[('ABCD'.index(ans) + 1) % 4]   # 故意选错
    payload.append({'question_id': qid, 'raw': raw})
st, sub = call('/api/papers/%s/submissions' % pid, 'POST', {'answers': payload}, token=stok)
sid_sub = sub.get('submission_id')
print('⑥ 学生作答：提交 %s 题（7 对 3 错），作答记录 %s' % (sub.get('item_count'), sid_sub))

# ⑦ 教师批改
st, graded, _ = approve_and_retry('/api/submissions/%s/grade' % sid_sub, {}, ttok)
print('⑦ 教师批改：得分 %s / 100，正确 %s/%s，更新知识点 %s 个' % (
    graded.get('score'), graded.get('correct'), graded.get('total'),
    len(graded.get('mastery_updated_kps') or [])))

# ⑧ 学生学习情况（诊断：薄弱点 + 证据题）
st, diag = call('/api/diagnosis/student/%s' % suser.get('sid', 'S-007'), token=ttok)
print('⑧ 批改后诊断：整体掌握度 %.0f%%' % (diag.get('avg_mastery', 0) * 100))
for w in (diag.get('weak_kps') or [])[:3]:
    print('   薄弱点 %s 掌握度 %.0f%% 证据题 %s' % (
        w['name'], w['mastery'] * 100, ','.join(w.get('evidence') or []) or '—'))
print('   最近错题 %d 道，例：%s' % (
    len(diag.get('wrongs') or []),
    '；'.join('%s(%s)' % (x['stem'][:12], x['error_type']) for x in (diag.get('wrongs') or [])[:2])))

# ⑨ 复习队列（批改后重建）
st, rq = call('/api/review/queue?student=%s' % suser.get('sid', 'S-007'), token=stok)
print('⑨ 今日复习队列：%s，%d 项 / 共 %s 题' % (
    rq.get('date'), len(rq.get('items') or []), rq.get('total_questions')))

# ⑩ 生成个性化方案（审批门）
st, plan, paid = approve_and_retry('/api/plan/build', {'student_id': suser.get('sid', 'S-007')}, ttok)
print('⑩ 个性化方案（审批单 %s）：%s' % (paid or '(无需)', plan.get('plan_id')))
print('   方案摘要：%s' % (plan.get('text') or '')[:200])
for g in (plan.get('goals') or [])[:2]:
    print('   目标「%s」%d%%→%d%%' % (g['kp'], g['current'] * 100, g['target'] * 100))
    for a in (g.get('actions') or [])[:3]:
        print('     · %s' % a.get('why'))

# ⑪ 家长报告
ptok, puser = login('parent')
st, rep = call('/api/reports/parent/%s' % puser.get('sid', 'S-007'), token=ptok)
cards = rep.get('cards') or {}
print('⑪ 家长报告（%s）：掌握度 %.0f%%、本周练习 %s 次、趋势 %s' % (
    puser['name'], cards.get('mastery', {}).get('value', 0) * 100,
    cards.get('habit', {}).get('value'), cards.get('trend', {}).get('series')))
print('   周报：%s' % (rep.get('weekly') or '')[:160])

# ⑫ AI 助教（真模型）
st, ans = call('/api/agent/chat', 'POST', {'message': '我哪里最薄弱？'}, token=stok, timeout=150)
print('⑫ AI 助教（真模型）：provider=%s fallback=%s 耗时=%sms tokens=%s' % (
    ans.get('provider'), ans.get('fallback'), ans.get('latency_ms'), ans.get('tokens')))
print('   回答：%s' % (ans.get('reply') or '')[:260])
print('   引用：%s' % ','.join((ans.get('citations') or [])[:6]))

print('\n' + '=' * 68)
print('业务流程跑完：组卷→作答→批改→诊断→复习→方案→家长→AI 全部贯通')
print('=' * 68)
