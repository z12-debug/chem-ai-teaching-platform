# -*- coding: utf-8 -*-
"""个性化学习方案工作流：把「找学生→看学情→出方案→布置一天练习→同步家长」连成一条链。

设计要点：
- 每一步都调用已有 service/schema/algo，数值全部来自数据库，不编造；
- 方案落 learning_plan 表，学生/家长主页读同一份数据（多角色数据同一事实、不同粒度）；
- 家长字段经聚合裁剪：不含原始作答、错题明细、排名。
"""
import json, time, uuid

from . import advice, algo, perms, schema, service


def _now():
    return time.strftime('%Y-%m-%d %H:%M:%S')


def _rows(cur):
    return [dict(r) for r in cur.fetchall()]


def resolve_student(conn, text, role):
    """按学号/姓名解析学生：先按角色可见范围过滤，重名不默认取第一个。"""
    import re
    visible = perms.scoped_students(role)
    m = re.search(r'S-\d{3}', text or '', re.I)
    if m:
        sid = m.group(0).upper()
        if sid not in visible:
            raise perms.Denied('E_DATA', '学号 %s 不在你的可见范围内' % sid,
                               'data_scope: scoped_students', 403)
        return sid
    cur = conn.cursor()
    cur.execute("SELECT student_id, name FROM profile ORDER BY student_id")
    rows = [r for r in _rows(cur) if r['student_id'] in visible]
    hits = [r for r in rows if r['name'] and r['name'] in (text or '')]
    if len(hits) > 1:
        ids = '、'.join('%s(%s)' % (r['name'], r['student_id']) for r in hits[:5])
        raise perms.Denied('E_AMBIGUOUS', '名字匹配到 %d 人：%s；请改用学号指定' % (len(hits), ids),
                           'ambiguous_students=%s' % ','.join(r['student_id'] for r in hits[:5]), 409)
    return hits[0]['student_id'] if hits else None


def is_compound(text):
    """识别复合意图：找/查学生 + 学习情况/方案 + （布置/练习/同步家长）。"""
    t = text or ''
    has_find = any(k in t for k in ('找一下', '找找', '帮我找', '查找', '看下', '看看'))
    has_situation = any(k in t for k in ('学习情况', '学情', '最近怎么样', '学习状况'))
    has_plan = any(k in t for k in ('方案', '计划', '专门', '个性化', '训练'))
    has_assign = any(k in t for k in ('布置', '安排', '出一些', '出几道', '练习题', '同步', '家长'))
    return (has_find or has_situation) and has_plan and has_assign


def build(conn, role, target, created_by, actor_sid=None, commit=True):
    """生成方案并落库。target 为学生学号；role 决定数据可见范围。

    返回 {plan_id, title, situation, goals, daily, parent_sync, student, ...}
    """
    perms.check_data_scope(role, target)
    cur = conn.cursor()
    cur.execute("SELECT student_id,name FROM profile WHERE student_id=?", (target,))
    p = cur.fetchone()
    if not p:
        raise perms.Denied('E_NOT_FOUND', '学生不存在', 'student %s' % target, 404)
    name = p['name']

    # ---- 1) 学习情况：结构化诊断 + 趋势 + 错因 ----
    diag = schema.build(conn, target, limit=5)
    rep = service.parent_report(conn, target)
    weak = []
    for w in diag['weak_kps']:
        weak.append({
            'kp_id': w['kp_id'], 'name': w['name'], 'mastery': w['mastery'],
            'error_types': w.get('error_types', {}), 'evidence': w.get('evidence', []),
            'priority': w['priority'],
        })
    trend = rep['cards']['trend']['series']
    situation = {
        'student_id': target, 'name': name,
        'avg_mastery': rep['cards']['mastery']['value'],
        'weak_kps': weak,
        'trend': trend,
        'trend_delta': round(trend[-1] - trend[0], 3) if len(trend) >= 2 else 0,
        'data_sufficient': diag['data_sufficient'],
        'summary': diag['summary'],
    }

    # ---- 2) 个性化学习方案：每个薄弱点一条目标 + 有理有据的行动 ----
    goals = []
    for w in weak[:4]:
        ability = w['mastery']
        actions = []
        # 行动 1：概念回看 —— 用「错了几道 + 学习建议」替代裸掌握度数字
        actions.append({'type': 'concept_review', 'kp_id': w['kp_id'], 'kp': w['name'],
                        'why': '掌握度 %.0f%%；近期「%s」有 %d 道错题（%s）。先回看概念：%s' % (
                            ability * 100, w['name'], len(w['evidence']),
                            '、'.join(w['evidence'][:2]) or '暂无需订正的题',
                            advice.tip(w['kp_id']))})
        # 行动 2：变式练习 —— 用「练什么、纠什么」替代 CAT 术语
        cur.execute("SELECT id,stem,difficulty,kp_id FROM question WHERE kp_id=?", (w['kp_id'],))
        pool = _rows(cur)
        n = 3 if ability < 0.5 else 2
        picked = algo.cat_plan(ability, pool, n)
        actions.append({'type': 'variant_practice', 'kp_id': w['kp_id'], 'kp': w['name'],
                        'count': len(picked),
                        'questions': [{'id': q['id'], 'difficulty': q['difficulty']} for q in picked],
                        'why': '针对「%s」安排 %d 道难度递进的变式题，重点纠正：%s' % (
                            w['name'], len(picked), advice.pitfall(w['kp_id']))})
        # 行动 3：间隔复习 —— 用「几天后再复习一次」替代 FSRS/S 参数
        cur.execute("SELECT stability,difficulty,due_date,reps FROM review_item "
                    "WHERE student_id=? AND kp_id=? ORDER BY due_date DESC LIMIT 1", (target, w['kp_id']))
        r = cur.fetchone()
        if r:
            nxt_s, _nxt_d, interval = algo.fsrs_next(r['stability'], r['difficulty'], 3)
            actions.append({'type': 'spaced_review', 'kp_id': w['kp_id'], 'kp': w['name'],
                            'stability': round(r['stability'], 2), 'due_date': r['due_date'],
                            'next_stability': nxt_s, 'interval_days': interval,
                            'why': '按遗忘规律，约 %d 天后（当前到期日 %s）再复习一次「%s」最有效' % (
                                interval, r['due_date'], w['name'])})
        target_p = min(0.85, round(ability + 0.15, 2))
        goals.append({'priority': w['priority'], 'kp_id': w['kp_id'], 'kp': w['name'],
                      'current': ability, 'target': target_p, 'actions': actions})

    # ---- 3) 布置一天练习：FSRS 到期队列 + 每个薄弱点的 CAT 变式 ----
    q = service.review_queue(conn, target)
    daily_items = []
    for it in q['items'][:4]:
        need = max(1, int(it['count'] or 3))
        cur.execute("SELECT id,difficulty FROM question WHERE kp_id=? LIMIT ?", (it['kp_id'], need))
        qs = _rows(cur)
        shortfall = max(0, need - len(qs))
        daily_items.append({'source': 'fsrs', 'kp_id': it['kp_id'], 'kp': it['kp_name'],
                            'count': len(qs), 'requested': need, 'shortfall': shortfall,
                            'stability': it['stability'], 'questions': qs,
                            'why': '今天到期巩固「%s」：%s%s' % (
                                it['kp_name'], advice.tip(it['kp_id']),
                                '（题库不足 %d 题）' % shortfall if shortfall else '')})
    for g in goals[:3]:
        if any(d['kp_id'] == g['kp_id'] for d in daily_items):
            continue
        vact = next((a for a in g['actions'] if a['type'] == 'variant_practice'), None)
        if vact:
            daily_items.append({'source': 'cat', 'kp_id': g['kp_id'], 'kp': g['kp'],
                                'count': vact['count'], 'questions': vact['questions'],
                                'why': '薄弱点专项「%s」，重点盯：%s' % (g['kp'], advice.pitfall(g['kp_id']))})
    daily = {'date': q['date'], 'student_id': target, 'items': daily_items,
             'total_questions': sum(d['count'] for d in daily_items),
             'plan_version': q['plan_version']}

    # ---- 4) 同步家长：聚合视图，裁剪原始作答/排名/错题明细 ----
    parent_sync = {
        'synced': True, 'at': _now(), 'student_id': target,
        'cards': rep['cards'], 'focus': rep['focus'], 'weekly': rep['weekly'],
        'today_tasks': len(daily_items), 'visible_note': rep['visible_note'],
        'note': '仅同步聚合结论与练习安排，不含原始作答、错题明细与班级排名',
    }

    plan_id = 'PLAN-' + uuid.uuid4().hex[:10]
    created = _now()
    title = '%s · 个性化学习方案' % name
    cur.execute("""INSERT INTO learning_plan
        (id,student_id,title,created_by,created_at,source,situation,goals,daily,parent_sync,status)
        VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
        (plan_id, target, title, created_by, created, 'agent_workflow',
         json.dumps(situation, ensure_ascii=False), json.dumps(goals, ensure_ascii=False),
         json.dumps(daily, ensure_ascii=False), json.dumps(parent_sync, ensure_ascii=False), 'active'))
    if commit:
        # commit=False 时提交时机交给调用方（请求收尾的 db.finish 或上层工作流），
        # 保证方案与其后的复习项/工具日志在同一事务里落库；不是"必定回滚"。
        conn.commit()

    # 文本摘要（数字都来自上面的真实数据）
    text = ('已为 %s（%s）生成个性化学习方案：整体掌握度 %.0f%%，当前最需要补的是 %s。'
            '今天安排了 %s 共 %d 题的练习（%d 项到期复习 + %d 项薄弱点专项），'
            '每一项都附了学习建议和常见易错点。学情摘要已同步给家长（%d 条关注点，不含原始作答与排名）。') % (
        name, target, situation['avg_mastery'] * 100,
        '、'.join(w['name'] for w in weak[:2]) or '暂无需重点补的知识点',
        q['date'], daily['total_questions'],
        sum(1 for d in daily_items if d['source'] == 'fsrs'),
        sum(1 for d in daily_items if d['source'] == 'cat'),
        len(rep['focus']))
    return {'plan_id': plan_id, 'title': title, 'student_id': target, 'student_name': name,
            'created_by': created_by, 'created_at': created,
            'situation': situation, 'goals': goals, 'daily': daily,
            'parent_sync': parent_sync, 'text': text}


def latest(conn, student_id):
    """取某学生最近一份方案（主页读同一份数据）。"""
    cur = conn.cursor()
    cur.execute("SELECT * FROM learning_plan WHERE student_id=? AND status='active' "
                "ORDER BY created_at DESC LIMIT 1", (student_id,))
    r = cur.fetchone()
    if not r:
        return None
    d = dict(r)
    d['plan_id'] = d['id']       # 与 build() 返回字段保持一致
    for k in ('situation', 'goals', 'daily', 'parent_sync'):
        d[k] = json.loads(d[k] or 'null')
    return d


def view(p, role):
    """统一方案视图：家长只拿聚合三卡/目标/安排，题目 ID、证据题、原始作答一律剥离。

    主页与 /api/plan/{sid} 共用这一份裁剪规则，避免接口之间出现越权差异。
    """
    if not p:
        return None
    if role != 'parent':
        return p
    daily = {k: v for k, v in (p.get('daily') or {}).items() if k != 'items'}
    daily['items'] = [{k: v for k, v in i.items() if k != 'questions'}
                      for i in (p.get('daily') or {}).get('items', [])]
    situation = {k: v for k, v in (p.get('situation') or {}).items() if k != 'weak_kps'}
    if (p.get('situation') or {}).get('weak_kps'):
        situation['weak_kps'] = [
            {k: v for k, v in w.items() if k != 'evidence'}
            for w in p['situation']['weak_kps']]
    return {
        'id': p.get('id'), 'plan_id': p.get('plan_id') or p.get('id'),
        'title': p.get('title'), 'created_at': p.get('created_at'),
        'student_id': p.get('student_id'),
        'situation': situation, 'daily': daily,
        'parent_sync': p.get('parent_sync'),
        'goals': [{'kp': g.get('kp'), 'current': g.get('current'), 'target': g.get('target')}
                  for g in p.get('goals', [])],
        'visible_note': '家长视图已剥离题目 ID、证据题与原始作答',
    }


def history(conn, student_id, limit=10):
    cur = conn.cursor()
    cur.execute("SELECT id,title,created_by,created_at,source FROM learning_plan "
                "WHERE student_id=? ORDER BY created_at DESC LIMIT ?", (student_id, limit))
    return _rows(cur)
