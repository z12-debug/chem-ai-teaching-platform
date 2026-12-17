# -*- coding: utf-8 -*-
"""图表聚合数据：对应参考图界面的三类可视化 + 知识点错误率。

只输出结构化数据（labels/series），渲染交给前端，后端不产图。
所有数据来自现有业务表，与诊断/批改共用同一份事实，不另起数据源。
"""
from . import perms


def _rows(cur):
    return [dict(r) for r in cur.fetchall()]


def error_rate(conn, top=7):
    """知识点错误率柱状图：每个知识点答错占比（参考图「知识点错误率」）。"""
    cur = conn.cursor()
    cur.execute("""SELECT k.name, SUM(CASE WHEN ai.is_correct=0 THEN 1 ELSE 0 END) wrong,
                          COUNT(*) total
                   FROM answer_item ai JOIN question q ON q.id=ai.question_id
                   JOIN knowledge_point k ON k.id=q.kp_id
                   GROUP BY k.id HAVING total>0
                   ORDER BY (1.0*wrong/total) DESC LIMIT ?""", (top,))
    rows = _rows(cur)
    items = [{'name': r['name'], 'rate': round(r['wrong'] / r['total'], 3),
              'wrong': r['wrong'], 'total': r['total']} for r in rows]
    return {'type': 'bar', 'labels': [i['name'] for i in items],
            'series': [{'name': '错误率', 'data': [i['rate'] for i in items]}],
            'items': items, 'count': len(items)}


def obstacle_dist(conn):
    """障碍类型分布环形图（参考图「障碍类型分布」）。"""
    cur = conn.cursor()
    cur.execute("""SELECT error_type, COUNT(*) c FROM answer_item
                   WHERE is_correct=0 GROUP BY error_type ORDER BY c DESC""")
    rows = _rows(cur)
    total = sum(r['c'] for r in rows)   # 无数据时为 0，不再用 1 充当分母
    items = [{'name': r['error_type'], 'value': r['c'],
              'ratio': round(r['c'] / total, 3) if total else 0} for r in rows]
    return {'type': 'donut', 'labels': [i['name'] for i in items],
            'series': [{'name': '障碍类型', 'data': [i['value'] for i in items]}],
            'items': items, 'total': total, 'metric': '错因条目数'}


def score_trend(conn, paper_id=None):
    """成绩趋势折线图（参考图「成绩趋势」）：按提交时间序列。"""
    cur = conn.cursor()
    if paper_id:
        cur.execute("""SELECT submitted_at, score FROM submission
                       WHERE paper_id=? AND graded_at IS NOT NULL
                       ORDER BY submitted_at DESC LIMIT 30""", (paper_id,))
    else:
        cur.execute("""SELECT submitted_at, score FROM submission
                       WHERE graded_at IS NOT NULL
                       ORDER BY submitted_at DESC LIMIT 30""")
    rows = list(reversed(_rows(cur)))   # 取最近 30 条，再按时间正序画图
    return {'type': 'line', 'labels': [r['submitted_at'][:10] for r in rows],
            'series': [{'name': '得分', 'data': [r['score'] for r in rows]}],
            'count': len(rows),
            'metric': ('指定试卷的已批改成绩趋势' if paper_id else '最近 30 条已批改提交（按时间正序）')}


def class_overview(conn, class_id=None):
    """班级学情概览卡：参考图顶部的考试次数/需关注/人数/均分。"""
    cur = conn.cursor()
    scope = perms.CLASS_STUDENTS if class_id else None   # class_id 现在真正参与过滤
    if scope:
        marks = ','.join('?' * len(scope))
        focus = cur.execute("SELECT COUNT(DISTINCT student_id) c FROM mastery "
                            "WHERE p_know<0.4 AND student_id IN (%s)" % marks, scope).fetchone()['c']
        students = len(scope)
    else:
        focus = cur.execute("SELECT COUNT(DISTINCT student_id) c FROM mastery "
                            "WHERE p_know<0.4").fetchone()['c']   # 学生人数，不是知识点记录数
        students = cur.execute("SELECT COUNT(DISTINCT student_id) c FROM profile").fetchone()['c']
    exams = cur.execute("SELECT COUNT(DISTINCT paper_id) c FROM submission").fetchone()['c']
    # avg_score 口径：全部已批改提交的平均分（非"最近一次考试"）。概览卡只做宏观参考，
    # 与 rank()/诊断里"最近一次基准卷"的口径不同，展示时应避免混为一谈。
    avg = cur.execute("SELECT AVG(score) a FROM submission WHERE graded_at IS NOT NULL").fetchone()['a']
    return {'exams': exams, 'focus': focus, 'students': students,
            'avg_score': round(avg or 0, 1), 'class_id': class_id,
            'metrics': {'exams': '已组试卷数', 'focus': '需关注学生人数（掌握度<0.4）',
                        'students': '学生人数', 'avg_score': '已批改提交的平均分'}}


def student_mastery_chart(conn, sid):
    """单个学生知识点掌握度分布（教师诊断页用）。"""
    cur = conn.cursor()
    cur.execute("""SELECT k.name, m.p_know FROM mastery m JOIN knowledge_point k ON k.id=m.kp_id
                   WHERE m.student_id=? ORDER BY m.p_know ASC LIMIT 10""", (sid,))
    rows = _rows(cur)
    items = [{'name': r['name'], 'mastery': round(r['p_know'], 3)} for r in rows]
    return {'type': 'bar', 'labels': [i['name'] for i in items],
            'series': [{'name': '掌握度', 'data': [i['mastery'] for i in items]}],
            'items': items}
