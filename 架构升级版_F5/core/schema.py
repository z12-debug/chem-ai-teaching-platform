# -*- coding: utf-8 -*-
"""诊断输出契约（JSON Schema）+ 校验器。

校验器的三条硬规则，就是"幻觉防线"的第三层：
1. 每个薄弱点必须有 evidence（题目 ID），无证据不得输出；
2. mastery 必须与数据库 BKT 值一致（偏差 > 0.05 判为幻觉）；
3. 枚举字段越界、data_sufficient=false 却给了行动建议 → 一律拦截。
"""
from datetime import date, timedelta

from . import advice

ERROR_TYPES = ['概念理解', '计算失误', '审题偏差', '未作答']
TOLERANCE = 0.05

SCHEMA = {
    'type': 'object',
    'required': ['student_id', 'scope', 'weak_kps', 'summary', 'next_actions',
                 'data_sufficient', 'need_human_review', 'confidence'],
    'properties': {
        'student_id': {'type': 'string'},
        'scope': {'enum': ['personal', 'class']},
        'weak_kps': {'type': 'array', 'items': {
            'required': ['kp_id', 'name', 'mastery', 'evidence', 'error_types', 'priority'],
            'properties': {
                'mastery': {'type': 'number', 'minimum': 0, 'maximum': 1},
                'evidence': {'type': 'array', 'minItems': 1},
                'error_types': {'type': 'object'},
            }}},
        'next_actions': {'type': 'array'},
        'data_sufficient': {'type': 'boolean'},
        'need_human_review': {'type': 'boolean'},
        'confidence': {'type': 'number', 'minimum': 0, 'maximum': 1},
    },
}


def build(conn, sid, scope='personal', limit=3):
    """从数据库组装结构化诊断（真实数据，不是模型编的）。"""
    cur = conn.cursor()
    cur.execute("""SELECT m.kp_id, k.name, m.p_know FROM mastery m
                   JOIN knowledge_point k ON k.id=m.kp_id
                   WHERE m.student_id=? ORDER BY m.p_know ASC LIMIT ?""", (sid, limit))
    rows = cur.fetchall()
    weak = []
    for i, r in enumerate(rows):
        # GROUP BY q.id：同一道题多次做错只留一条证据；按最近出错时间排序
        cur.execute("""SELECT q.id, MAX(s.submitted_at) last_at FROM answer_item ai
                       JOIN question q ON q.id=ai.question_id
                       JOIN submission s ON s.id=ai.submission_id
                       WHERE s.student_id=? AND q.kp_id=? AND ai.is_correct=0
                       GROUP BY q.id ORDER BY last_at DESC LIMIT 3""", (sid, r['kp_id']))
        ev = [x['id'] for x in cur.fetchall()]
        cur.execute("""SELECT ai.error_type, COUNT(*) c FROM answer_item ai
                       JOIN question q ON q.id=ai.question_id JOIN submission s ON s.id=ai.submission_id
                       WHERE s.student_id=? AND q.kp_id=? AND ai.is_correct=0
                       GROUP BY ai.error_type""", (sid, r['kp_id']))
        et = {x['error_type'] or '未作答': x['c'] for x in cur.fetchall()}
        weak.append({'kp_id': r['kp_id'], 'name': r['name'], 'mastery': round(r['p_know'], 4),
                     'error_types': et, 'evidence': ev, 'priority': i + 1})

    sufficient = bool(weak and weak[0]['evidence'])
    next_actions = []
    if sufficient:   # 无证据时不给行动建议，避免被自己的 S07 规则拦下
        next_actions = [
            {'type': 'variant_practice', 'kp_id': weak[0]['kp_id'], 'kp_name': weak[0]['name'],
             'count': 3, 'difficulty': 'easy' if weak[0]['mastery'] < 0.5 else 'normal'},
            {'type': 'review', 'due_date': (date.today() + timedelta(days=1)).isoformat(), 'kp_id': weak[0]['kp_id']},
        ]
    cur.execute("SELECT AVG(p_know) a FROM mastery WHERE student_id=?", (sid,))
    avg = round(cur.fetchone()['a'] or 0, 4)
    return {
        'student_id': sid, 'scope': scope, 'weak_kps': weak,
        'summary': ('整体掌握度 %.0f%%，当前最薄弱的是「%s」。%s' % (
            avg * 100, weak[0]['name'], advice.tip(weak[0]['kp_id'])))
                   if sufficient else '证据不足，暂无足够数据给出可靠建议。',
        'next_actions': next_actions,
        'data_sufficient': sufficient,
        'need_human_review': not sufficient,
        'confidence': round(min(0.95, 0.55 + 0.1 * len(weak[0]['evidence'])), 2) if sufficient else 0.3,
    }


def validate(diag, mastery_map=None):
    """返回 {ok, errors, checked}。非法输入变成 errors，不让错误类型冒泡成 500。"""
    if not isinstance(diag, dict):
        return {'ok': False, 'errors': ['S09 诊断必须是对象'],
                'checked': ['root_type'], 'rules': 1}
    errors = []
    for f in SCHEMA['required']:
        if f not in diag:
            errors.append('S01 缺字段 %s' % f)
    if diag.get('scope') not in ('personal', 'class'):
        errors.append('S02 scope 取值非法')
    if not isinstance(diag.get('student_id'), str):
        errors.append('S09 student_id 必须是字符串')
    if not isinstance(diag.get('next_actions'), list):
        errors.append('S09 next_actions 必须是数组')

    weak = diag.get('weak_kps')
    if not isinstance(weak, list):
        errors.append('S09 weak_kps 必须是数组')
        weak = []
    for w in weak:
        if not isinstance(w, dict):
            errors.append('S09 weak_kps 元素必须是对象')
            continue
        for f in ('kp_id', 'name', 'mastery', 'evidence', 'error_types', 'priority'):
            if f not in w:
                errors.append('S10 %s 缺嵌套字段 %s' % (w.get('kp_id'), f))
        ev = w.get('evidence')
        if not isinstance(ev, list) or not ev:
            errors.append('S03 %s 缺 evidence（无证据不得输出）' % w.get('kp_id'))
        elif not all(isinstance(x, str) for x in ev):
            errors.append('S09 %s evidence 元素必须是题目 ID 字符串' % w.get('kp_id'))
        m = w.get('mastery')
        if not isinstance(m, (int, float)) or isinstance(m, bool) or not (0 <= m <= 1):
            errors.append('S04 %s mastery 越界或类型错误' % w.get('kp_id'))
        et = w.get('error_types')
        if not isinstance(et, dict):
            errors.append('S09 %s error_types 必须是对象' % w.get('kp_id'))
        else:
            for k in et:
                if k not in ERROR_TYPES:
                    errors.append('S05 %s 错因枚举越界：%s' % (w.get('kp_id'), k))
        if mastery_map and isinstance(m, (int, float)) and w.get('kp_id') in mastery_map:
            if abs(m - mastery_map[w['kp_id']]) > TOLERANCE:
                errors.append('S06 %s mastery 与库中值不一致（%.3f vs %.3f）'
                              % (w['kp_id'], m, mastery_map[w['kp_id']]))
        if not isinstance(w.get('priority'), int):
            errors.append('S09 %s priority 必须是整数' % w.get('kp_id'))

    if diag.get('data_sufficient') is False and diag.get('next_actions'):
        errors.append('S07 数据不足时不得给出行动建议')
    for f in ('data_sufficient', 'need_human_review'):
        if not isinstance(diag.get(f), bool):
            errors.append('S09 %s 必须是布尔值' % f)
    c = diag.get('confidence')
    if not isinstance(c, (int, float)) or isinstance(c, bool) or not (0 <= c <= 1):
        errors.append('S08 confidence 越界或类型错误')

    return {'ok': not errors, 'errors': errors,
            'checked': ['required_fields', 'scope', 'evidence', 'mastery_consistency',
                        'error_enum', 'data_sufficient', 'confidence', 'types'],
            'rules': len(SCHEMA['required']) + 9}


def mastery_map(conn, sid):
    cur = conn.cursor()
    cur.execute("SELECT kp_id, p_know FROM mastery WHERE student_id=?", (sid,))
    return {r['kp_id']: r['p_know'] for r in cur.fetchall()}
