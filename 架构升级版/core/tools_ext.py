# -*- coding: utf-8 -*-
"""领域工具扩展包：把 Agent 可调用工具从 7 项补齐到 61 项。

设计原则（与文档「项目二 · 2.1/2.4」一致）：
- 单 Agent 协调 61 项领域工具，四类角色各有独立白名单；
- 每项工具都有真实逻辑（SQL 查询 / 现有 service 与 algo 调用），不是空壳；
- 默认拒绝：scope 不含当前角色一律拒绝；确认门工具必须显式 confirm=true；
- 数据范围沿用 perms.check_data_scope，学生/家长/辅导只能看自己的数据。

结构：EXTRA_TOOLS（54 项定义） + dispatch(conn, ctx, name, args)（执行分发）。
"""
import json
from . import algo, guard as guard_mod, perms, schema, service


def _p(**kw):
    """构造 JSON Schema 参数体，减少重复。"""
    return {'type': 'object', 'properties': kw}


S = {'type': 'string'}
I = {'type': 'integer'}

ALL = ['teacher', 'tutor', 'student', 'parent']
TEACH = ['teacher', 'tutor']
TSP = ['teacher', 'tutor', 'student']

# (name, desc, params, scope, confirm)
_EXTRA = [
    # ------- G1 知识资产与题库（8）-------
    ('kp_tree_list', '列出全部知识点（章节/父节点）', _p(), ['teacher', 'tutor', 'student'], False),
    ('kp_detail', '知识点详情与题目数', _p(kp_id=S), ALL, False),
    ('kp_chapter_list', '列出所有章节', _p(), ALL, False),
    ('kp_search', '按名称搜索知识点', _p(query=S), ALL, False),
    ('question_search', '按知识点检索题目', _p(kp_id=S, limit=I), ['teacher', 'tutor'], False),
    ('question_detail', '题目详情（含答案，按角色裁剪）', _p(qid=S), TEACH, False),
    ('question_by_difficulty', '按难度筛选题目', _p(difficulty=S, limit=I), ['teacher', 'tutor', 'student'], False),
    ('question_count', '题库统计（总量/难度/题型分布）', _p(), ALL, False),

    # ------- G2 试卷与作答（10）-------
    ('paper_list', '列出试卷（按班级可见范围）', _p(), ['teacher', 'student'], False),
    ('paper_detail', '试卷详情', _p(pid=S), ['teacher', 'student'], False),
    ('paper_generate', '按知识点组卷（需确认）', _p(kp_ids=S, n=I), ['teacher'], True),
    ('paper_questions', '试卷题目列表（学生版剥离答案）', _p(pid=S), ['teacher', 'student'], False),
    ('paper_stats', '试卷统计（份数/题量/知识点覆盖）', _p(), ['teacher'], False),
    ('submission_submit', '提交作答（仅自己，需确认）', _p(pid=S, answers=S), ['student'], True),
    ('submission_detail', '作答详情与得分', _p(sub_id=S), ['teacher', 'student'], False),
    ('my_submissions', '我的作答记录', _p(), ['student'], False),
    ('submission_answer_items', '作答逐题明细', _p(sub_id=S), TEACH, False),
    ('submit_check', '检查试卷是否已提交', _p(pid=S), ['student'], False),

    # ------- G3 批改与错因（9）-------
    ('grade_preview', '批改预览（不落库）', _p(sub_id=S), ['teacher'], False),
    ('grade_submission', '判卷并更新掌握度（需确认）', _p(sub_id=S), ['teacher'], True),
    ('error_list', '学生错因列表', _p(student_id=S), TEACH, False),
    ('error_by_type', '错因类型分布', _p(student_id=S), TEACH, False),
    ('error_classify', '错因归类统计（班级/个人）', _p(scope=S), ['teacher'], False),
    ('weak_kps_of_student', '学生薄弱知识点清单', _p(student_id=S), TEACH, False),
    ('wrong_evidence', '薄弱点证据题', _p(student_id=S, kp_id=S), TEACH, False),
    ('score_distribution', '成绩分布', _p(pid=S), ['teacher'], False),
    ('grading_progress', '批改进度（已批/待批）', _p(pid=S), ['teacher'], False),

    # ------- G4 诊断与掌握度（9）-------
    ('student_mastery', '学生知识点掌握度全表', _p(student_id=S), TEACH, False),
    ('class_mastery_distribution', '班级掌握度分档分布', _p(), ['teacher'], False),
    ('kp_mastery', '某知识点班级掌握度', _p(kp_id=S), ['teacher'], False),
    ('mastery_trend', '学生近 4 次掌握度趋势', _p(student_id=S), ['parent', 'student'], False),
    ('diagnosis_structured', '结构化诊断（输出 JSON）', _p(student_id=S), TEACH, False),
    ('diagnosis_validate', '校验诊断 JSON 是否符合 Schema', _p(diagnosis=S), ['teacher'], False),
    ('data_sufficiency', '判断学情数据是否足以给建议', _p(student_id=S), ALL, False),
    ('review_stats', '复习队列统计（题量/计划版本）', _p(student_id=S), ['student', 'tutor'], False),
    ('class_weak_students', '班级需重点关注的学生', _p(limit=I), ['teacher'], False),

    # ------- G5 练习与复习（8）-------
    ('cat_plan', 'CAT 自适应选题', _p(kp_id=S, n=I), ['teacher', 'tutor', 'student'], False),
    ('fsrs_schedule', 'FSRS 间隔复习调度参数', _p(student_id=S), ['student', 'tutor'], False),
    ('replan_preview', '局部重排预览（某一天）', _p(student_id=S), ['teacher', 'tutor', 'student'], False),
    ('replan_apply', '应用局部重排（需确认，生成新版本）', _p(student_id=S), ['teacher', 'tutor', 'student'], True),
    ('review_item_detail', '复习项详情（S/D/reps）', _p(student_id=S), ['student', 'tutor'], False),
    ('practice_history', '练习与作答历史', _p(student_id=S), ['student', 'tutor'], False),
    ('weakness_drill', '薄弱点专项训练计划', _p(student_id=S), ['teacher', 'tutor', 'student'], False),
    ('variant_by_kp', '指定知识点生成变式题', _p(kp_id=S, n=I), ['teacher', 'tutor', 'student'], False),

    # ------- G6 画像与家校（8）-------
    ('find_student', '按姓名或学号查找学生', _p(query=S), ['teacher', 'tutor'], False),
    ('get_student_memory', '查询学生三层记忆（工作/情景/画像）', _p(student_id=S), ['teacher', 'tutor'], False),
    ('parent_weekly', '家长周报文本', _p(), ['parent'], False),
    ('parent_cards', '家长学情三卡', _p(), ['parent'], False),
    ('student_profile', '学生成长画像', _p(student_id=S), TEACH, False),
    ('tutor_students', '辅导老师所带学生清单', _p(), ['tutor'], False),
    ('growth_trend', '学生成长趋势（近 4 次）', _p(student_id=S), ['parent', 'student'], False),
    ('habit_stats', '练习习惯统计（次数/题量）', _p(student_id=S), ['student', 'tutor'], False),

    # ------- G7 治理与自检（2）-------
    ('chain_check', '教学数据链路自检', _p(), ['teacher'], False),
    ('kp_map', '班级知识地图（知识点掌握度热力数据）', _p(), ['teacher'], False),
]

EXTRA_TOOLS = [
    {'name': n, 'desc': d, 'params': p, 'scope': sc, 'confirm': cf}
    for n, d, p, sc, cf in _EXTRA
]
EXTRA_NAMES = {t['name'] for t in EXTRA_TOOLS}


def _q(conn, sql, args=()):
    cur = conn.cursor()
    cur.execute(sql, args)
    return [dict(r) for r in cur.fetchall()]


def _one(conn, sql, args=()):
    rows = _q(conn, sql, args)
    return rows[0] if rows else None


def _pick_sid(args, sid):
    v = args.get('student_id')
    PLACE = {'', 'self', 'me', '我', 'current', 'default', 'current_student', '当前学生', '当前用户'}
    return sid if v is None or str(v).strip().lower() in PLACE else str(v).strip()


def _confirm(args):
    return args.get('confirm') is True or str(args.get('confirm')).lower() == 'true'


def _int(value, default, lo=None, hi=None):
    """模型/HTTP 传来的 n、limit 可能是 "abc" 或 "10题"，统一宽松转换并夹到合法区间。"""
    try:
        n = int(value)
    except (TypeError, ValueError):
        n = default
    if lo is not None:
        n = max(lo, n)
    if hi is not None:
        n = min(hi, n)
    return n


def dispatch(conn, ctx, name, args):
    """执行扩展工具；返回 dict。不在 EXTRA_NAMES 内返回 None（交回原 agent 处理）。

    写操作（confirm=True）不信任模型自报的 confirm，而是走与 /api/papers 同一条审批门：
    - 没有审批单号：生成待审批单并返回 E_CONFIRM（附 approval_id），不落库；
    - 带审批单号：consume_db 原子核验（角色/工具/参数指纹）后才执行。
    这样"模型说 confirm=true 就能写库"的口子被彻底堵上。
    """
    if name not in EXTRA_NAMES:
        return None
    role, sid = ctx['role'], ctx['sid']
    args = dict(args or {})
    t = next(x for x in EXTRA_TOOLS if x['name'] == name)
    if not perms.is_admin(role) and role not in t['scope']:
        return {'error': 'E_SCOPE', 'message': '当前角色无权调用「%s」' % name,
                'rule': 'scope=%s' % t['scope']}
    if t.get('confirm'):
        # 参数指纹只覆盖业务参数：confirm / approval_id 是控制字段，不参与绑定
        clean = {k: v for k, v in args.items() if k not in ('confirm', 'approval_id')}
        tid = args.get('approval_id') or ctx.get('approval_id')
        if not tid:
            if not _confirm(args):
                return {'error': 'E_CONFIRM', 'message': '「%s」需二次确认：请带 confirm=true' % name,
                        'rule': 'requires_confirm=true'}
            tid = guard_mod.GUARD.open_ticket_db(conn, role, name, clean)
            return {'error': 'E_CONFIRM', 'requires_approval': True, 'approval_id': tid,
                    'message': '「%s」属于写操作，已生成审批单 %s；批准后带该单号重试才会执行'
                               % (name, tid),
                    'rule': 'requires_approval=true · approval_id=%s' % tid}
        try:
            guard_mod.GUARD.consume_db(conn, tid, role, name, clean)
        except perms.Denied as e:
            return {'error': e.code, 'message': e.message, 'rule': e.rule}
    try:
        return _run(conn, role, sid, name, args)
    except perms.Denied as e:
        return {'error': e.code, 'message': e.message, 'rule': e.rule}
    except Exception as e:
        return {'error': 'E_EXEC', 'message': '工具执行失败：%s' % str(e)[:120]}


def _run(conn, role, sid, name, a):
    # ===== G1 知识资产与题库 =====
    if name == 'kp_tree_list':
        rows = _q(conn, "SELECT id,name,chapter,parent_id FROM knowledge_point ORDER BY id")
        return {'count': len(rows), 'items': rows[:60], 'text': '共 %d 个知识点，例：%s' %
                (len(rows), '、'.join(r['name'] for r in rows[:3]))}
    if name == 'kp_detail':
        kp = a.get('kp_id') or 'KP-01'
        r = _one(conn, "SELECT * FROM knowledge_point WHERE id=?", (kp,))
        if not r:
            return {'error': 'E_NOT_FOUND', 'message': '知识点不存在：%s' % kp}
        n = _one(conn, "SELECT COUNT(*) c FROM question WHERE kp_id=?", (kp,))['c']
        r['question_count'] = n
        r['text'] = '%s（%s），关联 %d 题' % (r['name'], r['chapter'], n)
        return r
    if name == 'kp_chapter_list':
        rows = _q(conn, "SELECT chapter, COUNT(*) c FROM knowledge_point GROUP BY chapter ORDER BY chapter")
        return {'items': rows, 'text': '共 %d 个章节' % len(rows)}
    if name == 'kp_search':
        q = a.get('query') or ''
        rows = _q(conn, "SELECT id,name,chapter FROM knowledge_point WHERE name LIKE ? LIMIT 20", ('%' + q + '%',))
        # 注意 `%` 优先级高于 `or`，写 "'…%s' % (…) or '未命中'" 时格式化结果永远为真，
        # 空结果也会说"命中 0 个"而不是"未命中"。
        return {'count': len(rows), 'items': rows,
                'text': ('命中 %d 个：%s' % (len(rows), '、'.join(r['name'] for r in rows[:5])))
                        if rows else '未命中任何知识点'}
    if name == 'question_search':
        kp = a.get('kp_id') or 'KP-01'
        lim = _int(a.get('limit'), 20, 1, 50)
        rows = _q(conn, "SELECT id,stem,difficulty,type FROM question WHERE kp_id=? LIMIT ?", (kp, lim))
        return {'count': len(rows), 'items': rows, 'text': '%s 命中 %d 题' % (kp, len(rows))}
    if name == 'question_detail':
        qid = a.get('qid') or ''
        r = _one(conn, "SELECT * FROM question WHERE id=?", (qid,))
        if not r:
            return {'error': 'E_NOT_FOUND', 'message': '题目不存在：%s' % qid}
        r['text'] = '%s｜%s｜%s' % (r['id'], r['difficulty'], r['stem'][:60])
        return r
    if name == 'question_by_difficulty':
        d = a.get('difficulty') or '基础'
        lim = _int(a.get('limit'), 20, 1, 50)
        rows = _q(conn, "SELECT id,kp_id,difficulty FROM question WHERE difficulty=? LIMIT ?", (d, lim))
        return {'count': len(rows), 'items': rows, 'text': '%s 题 %d 道' % (d, len(rows))}
    if name == 'question_count':
        total = _one(conn, "SELECT COUNT(*) c FROM question")['c']
        bydiff = _q(conn, "SELECT difficulty,COUNT(*) c FROM question GROUP BY difficulty")
        bytype = _q(conn, "SELECT type,COUNT(*) c FROM question GROUP BY type")
        return {'total': total, 'by_difficulty': bydiff, 'by_type': bytype,
                'text': '题库共 %d 题' % total}
    # ===== G2 试卷与作答 =====
    if name == 'paper_list':
        rows = _q(conn, "SELECT * FROM paper ORDER BY created_at DESC LIMIT 50")
        return {'count': len(rows), 'items': rows, 'text': '共 %d 套试卷' % len(rows)}
    if name == 'paper_detail':
        pid = a.get('pid') or ''
        r = _one(conn, "SELECT * FROM paper WHERE id=?", (pid,))
        if not r:
            return {'error': 'E_NOT_FOUND', 'message': '试卷不存在：%s' % pid}
        r['question_count'] = len(json.loads(r['question_ids']))
        r['text'] = '%s｜%d 题' % (r['title'], r['question_count'])
        return r
    if name == 'paper_generate':
        kp_ids = a.get('kp_ids')
        if isinstance(kp_ids, str):
            kp_ids = [x for x in kp_ids.replace('，', ',').split(',') if x.strip()]
        kp_ids = kp_ids or ['KP-05', 'KP-07', 'KP-08', 'KP-31']
        n = _int(a.get('n'), 20, 5, 40)
        p = service.create_paper(conn, kp_ids, n, perms.ROLES[role]['uid'])
        p['text'] = '已组卷 %s：%d 题' % (p['id'], p['question_count'])
        return p
    if name == 'paper_questions':
        pid = a.get('pid') or ''
        p = _one(conn, "SELECT question_ids FROM paper WHERE id=?", (pid,))
        if not p:
            return {'error': 'E_NOT_FOUND', 'message': '试卷不存在'}
        ids = json.loads(p['question_ids'])
        if not ids:
            return {'count': 0, 'items': [], 'text': '%s 共 0 题' % pid}
        marks = ','.join('?' * len(ids))
        rows = _q(conn, "SELECT id,stem,difficulty,kp_id,type FROM question WHERE id IN (%s)" % marks, ids)
        order = {qid: i for i, qid in enumerate(ids)}   # 批量查询后按试卷原题序还原
        rows.sort(key=lambda r: order.get(r['id'], 10 ** 6))
        return {'count': len(rows), 'items': rows, 'text': '%s 共 %d 题' % (pid, len(rows))}
    if name == 'paper_stats':
        papers = _q(conn, "SELECT * FROM paper")
        kps = set()
        for p in papers:
            kps.update(json.loads(p['kp_ids']))
        return {'papers': len(papers), 'kp_covered': len(kps),
                'text': '共 %d 套试卷，覆盖 %d 个知识点' % (len(papers), len(kps))}
    if name == 'submission_submit':
        pid = a.get('pid') or ''
        ans = a.get('answers')
        if isinstance(ans, str):
            try:
                ans = json.loads(ans)
            except Exception:
                ans = {}
        # 模型常传 {"Q-1": "A"} 形式的 dict，而 service.submit 要 [{question_id, raw}]。
        # 旧实现直接把 dict 传下去，必然抛 "string indices must be integers"，
        # 导致 Agent 的"提交作答"工具永远失败。这里统一归一化两种写法。
        if isinstance(ans, dict):
            ans = [{'question_id': str(k), 'raw': v} for k, v in ans.items()]
        elif isinstance(ans, list):
            ans = [x for x in ans if isinstance(x, dict) and x.get('question_id')]
        else:
            ans = []
        if not ans:
            return {'error': 'E_PARAM', 'message': '作答内容不能为空（answers 需为题目ID→答案）'}
        out = service.submit(conn, pid, sid, ans)
        out['text'] = '已提交 %s，共 %d 题' % (pid, len(ans))
        return out
    if name == 'submission_detail':
        sub_id = a.get('sub_id') or ''
        r = _one(conn, "SELECT * FROM submission WHERE id=?", (sub_id,))
        if not r:
            return {'error': 'E_NOT_FOUND', 'message': '作答不存在'}
        if role == 'student' and r['student_id'] != sid:
            raise perms.Denied('E_DATA', '学生只能查看自己的作答', 'self_only')
        r['text'] = '%s｜%s｜得分 %s' % (r['id'], r['student_id'], r['score'])
        return r
    if name == 'my_submissions':
        rows = _q(conn, "SELECT * FROM submission WHERE student_id=? ORDER BY submitted_at DESC LIMIT 30", (sid,))
        return {'count': len(rows), 'items': rows, 'text': '我共提交 %d 次' % len(rows)}
    if name == 'submission_answer_items':
        sub_id = a.get('sub_id') or ''
        sub = _one(conn, "SELECT student_id FROM submission WHERE id=?", (sub_id,))
        if not sub:
            return {'error': 'E_NOT_FOUND', 'message': '作答不存在'}
        perms.check_data_scope(role, sub['student_id'])
        rows = _q(conn, "SELECT ai.*,q.stem FROM answer_item ai JOIN question q ON q.id=ai.question_id "
                        "WHERE ai.submission_id=?", (sub_id,))
        return {'count': len(rows), 'items': rows, 'text': '%s 共 %d 题明细' % (sub_id, len(rows))}
    if name == 'submit_check':
        pid = a.get('pid') or ''
        r = _one(conn, "SELECT COUNT(*) c FROM submission WHERE paper_id=? AND student_id=?", (pid, sid))
        done = r['c'] > 0
        return {'submitted': done, 'text': '%s 已提交' % pid if done else '%s 尚未提交' % pid}

    # ===== G3 批改与错因 =====
    if name in ('grade_preview', 'grade_submission'):
        sub_id = a.get('sub_id') or ''
        if name == 'grade_submission':
            out = service.grade(conn, sub_id)
            out['text'] = '已批改 %s：得分 %s，更新 %d 个知识点' % (
                sub_id, out.get('score'), len(out.get('mastery_updated_kps') or []))
            return out
        r = _one(conn, "SELECT score,graded_at FROM submission WHERE id=?", (sub_id,))
        if not r:
            return {'error': 'E_NOT_FOUND', 'message': '作答不存在'}
        return {'sub_id': sub_id, 'already_graded': bool(r['graded_at']),
                'text': '%s %s' % (sub_id, '已批改' if r['graded_at'] else '待批改')}
    if name == 'error_list':
        target = _pick_sid(a, sid)
        perms.check_data_scope(role, target)
        rows = _q(conn, "SELECT q.id,q.stem,ai.error_type FROM answer_item ai "
                        "JOIN question q ON q.id=ai.question_id JOIN submission s ON s.id=ai.submission_id "
                        "WHERE s.student_id=? AND ai.is_correct=0 LIMIT 30", (target,))
        return {'count': len(rows), 'items': rows, 'text': '%s 共 %d 道错题' % (target, len(rows))}
    if name == 'error_by_type':
        target = _pick_sid(a, sid)
        perms.check_data_scope(role, target)
        rows = _q(conn, "SELECT ai.error_type,COUNT(*) c FROM answer_item ai JOIN submission s "
                        "ON s.id=ai.submission_id WHERE s.student_id=? AND ai.is_correct=0 "
                        "GROUP BY ai.error_type ORDER BY c DESC", (target,))
        return {'items': rows, 'text': '；'.join('%s %d' % (r['error_type'], r['c']) for r in rows) or '无错题'}
    if name == 'error_classify':
        scope = a.get('scope') or 'class'
        if scope == 'class':
            rows = _q(conn, "SELECT ai.error_type,COUNT(*) c FROM answer_item ai WHERE ai.is_correct=0 "
                            "GROUP BY ai.error_type ORDER BY c DESC")
        else:
            target = _pick_sid(a, sid)
            perms.check_data_scope(role, target)
            rows = _q(conn, "SELECT ai.error_type,COUNT(*) c FROM answer_item ai JOIN submission s "
                            "ON s.id=ai.submission_id WHERE s.student_id=? AND ai.is_correct=0 "
                            "GROUP BY ai.error_type ORDER BY c DESC", (target,))
        return {'items': rows, 'text': '；'.join('%s %d' % (r['error_type'], r['c']) for r in rows) or '无数据'}
    if name == 'weak_kps_of_student':
        target = _pick_sid(a, sid)
        perms.check_data_scope(role, target)
        rows = _q(conn, "SELECT k.id,k.name,m.p_know FROM mastery m JOIN knowledge_point k ON k.id=m.kp_id "
                        "WHERE m.student_id=? ORDER BY m.p_know ASC LIMIT 5", (target,))
        return {'items': [{'kp_id': r['id'], 'name': r['name'], 'mastery': round(r['p_know'], 3)} for r in rows],
                'text': '；'.join('%s %.0f%%' % (r['name'], r['p_know'] * 100) for r in rows[:3])}
    if name == 'wrong_evidence':
        target = _pick_sid(a, sid)
        perms.check_data_scope(role, target)
        kp = a.get('kp_id') or ''
        rows = _q(conn, "SELECT q.id FROM answer_item ai JOIN question q ON q.id=ai.question_id "
                        "JOIN submission s ON s.id=ai.submission_id WHERE s.student_id=? "
                        "AND ai.is_correct=0 AND q.kp_id=? LIMIT 5", (target, kp))
        ids = [r['id'] for r in rows]
        return {'evidence': ids, 'text': '证据题：%s' % (','.join(ids) or '无')}
    if name == 'score_distribution':
        pid = a.get('pid') or ''
        rows = _q(conn, "SELECT score FROM submission WHERE paper_id=? AND graded_at IS NOT NULL", (pid,))
        scores = [r['score'] for r in rows]
        buckets = {'<60': 0, '60-79': 0, '>=80': 0}
        for s in scores:
            buckets['<60' if s < 60 else ('60-79' if s < 80 else '>=80')] += 1
        avg = round(sum(scores) / len(scores), 1) if scores else 0
        return {'count': len(scores), 'avg': avg, 'buckets': buckets,
                'text': '%d 人，均分 %.1f' % (len(scores), avg)}
    if name == 'grading_progress':
        pid = a.get('pid') or ''
        total = _one(conn, "SELECT COUNT(*) c FROM submission WHERE paper_id=?", (pid,))['c']
        done = _one(conn, "SELECT COUNT(*) c FROM submission WHERE paper_id=? AND graded_at IS NOT NULL", (pid,))['c']
        return {'total': total, 'graded': done, 'pending': total - done,
                'text': '已批 %d / 共 %d' % (done, total)}

    # ===== G4 诊断与掌握度 =====
    if name == 'student_mastery':
        target = _pick_sid(a, sid)
        perms.check_data_scope(role, target)
        rows = _q(conn, "SELECT k.id,k.name,m.p_know FROM mastery m JOIN knowledge_point k ON k.id=m.kp_id "
                        "WHERE m.student_id=? ORDER BY m.p_know ASC", (target,))
        return {'count': len(rows), 'items': [{'kp_id': r['id'], 'name': r['name'],
                'mastery': round(r['p_know'], 3)} for r in rows[:60]],
                'text': '%s 掌握度共 %d 项' % (target, len(rows))}
    if name == 'class_mastery_distribution':
        d = service.class_diagnosis(conn)
        return {'distribution': d['distribution'], 'kp_total': d['kp_total'],
                'text': '；'.join('%s %d' % (k, v) for k, v in d['distribution'].items())}
    if name == 'kp_mastery':
        kp = a.get('kp_id') or 'KP-01'
        r = _one(conn, "SELECT AVG(p_know) p,COUNT(*) n FROM mastery WHERE kp_id=?", (kp,))
        return {'kp_id': kp, 'mastery': round(r['p'] or 0, 3), 'students': r['n'],
                'text': '%s 班级掌握度 %.0f%%（%d 人）' % (kp, (r['p'] or 0) * 100, r['n'])}
    if name == 'mastery_trend':
        target = _pick_sid(a, sid)
        perms.check_data_scope(role, target)
        r = _one(conn, "SELECT trend FROM profile WHERE student_id=?", (target,))
        trend = json.loads(r['trend']) if r and r['trend'] else []
        return {'student_id': target, 'series': trend,
                'text': '近 %d 次趋势：%s' % (len(trend), '→'.join('%.0f%%' % (x * 100) for x in trend))}
    if name == 'diagnosis_structured':
        target = _pick_sid(a, sid)
        perms.check_data_scope(role, target)
        d = schema.build(conn, target)
        d['text'] = '结构化诊断：%d 个薄弱点' % len(d['weak_kps'])
        return d
    if name == 'diagnosis_validate':
        raw = a.get('diagnosis')
        if isinstance(raw, str):
            try:
                raw = json.loads(raw)
            except Exception:
                return {'error': 'E_PARAM', 'message': 'diagnosis 不是合法 JSON'}
        v = schema.validate(raw or {})
        return {'validation': v, 'text': '校验 %s，错误 %d 项' %
                ('通过' if v.get('ok') else '未通过', len(v.get('errors') or []))}
    if name == 'data_sufficiency':
        target = _pick_sid(a, sid)
        perms.check_data_scope(role, target)
        n = _one(conn, "SELECT COUNT(*) c FROM answer_item ai JOIN submission s ON s.id=ai.submission_id "
                       "WHERE s.student_id=?", (target,))['c']
        enough = n >= 5
        return {'student_id': target, 'answers': n, 'sufficient': enough,
                'text': '%s 作答 %d 条，数据%s' % (target, n, '充足' if enough else '不足')}
    if name == 'review_stats':
        target = _pick_sid(a, sid)
        perms.check_data_scope(role, target)
        q = service.review_queue(conn, target)
        return {'student_id': target, 'items': len(q['items']), 'total_questions': q['total_questions'],
                'plan_version': q['plan_version'],
                'text': '今日 %d 项 / %d 题（版本 %d）' % (len(q['items']), q['total_questions'], q['plan_version'])}
    if name == 'class_weak_students':
        lim = _int(a.get('limit'), 5, 1, 40)
        rows = _q(conn, "SELECT student_id,AVG(p_know) p FROM mastery GROUP BY student_id "
                        "ORDER BY p ASC LIMIT ?", (lim,))
        return {'items': [{'student_id': r['student_id'], 'avg': round(r['p'], 3)} for r in rows],
                'text': '需关注 %d 人' % len(rows)}

    # ===== G5 练习与复习 =====
    if name in ('cat_plan', 'variant_by_kp'):
        kp = a.get('kp_id') or 'KP-01'
        n = _int(a.get('n'), 3, 1, 10)
        pool = _q(conn, "SELECT id,stem,difficulty,kp_id FROM question WHERE kp_id=?", (kp,))
        target = _pick_sid(a, sid)
        perms.check_data_scope(role, target)   # 会读到该生的掌握度，必须过数据范围
        r = _one(conn, "SELECT p_know FROM mastery WHERE student_id=? AND kp_id=?", (target, kp))
        ability = r['p_know'] if r else 0.5
        picked = algo.cat_plan(ability, pool, n)
        return {'kp_id': kp, 'ability': round(ability, 3),
                'items': [{'id': q['id'], 'difficulty': q['difficulty']} for q in picked],
                'text': '%s 变式 %d 题：%s' % (kp, len(picked), ','.join(q['id'] for q in picked))}
    if name == 'fsrs_schedule':
        target = _pick_sid(a, sid)
        perms.check_data_scope(role, target)
        rows = _q(conn, "SELECT k.name,r.stability,r.difficulty,r.reps,r.due_date FROM review_item r "
                        "JOIN knowledge_point k ON k.id=r.kp_id WHERE r.student_id=? "
                        "ORDER BY r.stability ASC LIMIT 20", (target,))
        return {'items': [{'kp': r['name'], 'S': round(r['stability'], 2), 'D': round(r['difficulty'], 2),
                           'reps': r['reps'], 'due': r['due_date']} for r in rows],
                'text': 'FSRS 调度 %d 项' % len(rows)}
    if name == 'replan_preview':
        target = _pick_sid(a, sid)
        perms.check_data_scope(role, target)
        return service.replan_preview(conn, target)
    if name == 'replan_apply':
        target = _pick_sid(a, sid)
        perms.check_data_scope(role, target)
        out = service.replan_apply(conn, target)
        out['text'] = '局部重排完成，新版本 %d（可回滚至 %d）' % (out['new_version'], out['rollback_to'])
        return out
    if name == 'review_item_detail':
        target = _pick_sid(a, sid)
        perms.check_data_scope(role, target)
        rows = _q(conn, "SELECT k.name,r.stability,r.difficulty,r.reps,r.target_count,r.due_date "
                        "FROM review_item r JOIN knowledge_point k ON k.id=r.kp_id "
                        "WHERE r.student_id=? ORDER BY r.due_date", (target,))[:30]
        return {'items': rows, 'text': '复习项 %d 条' % len(rows)}
    if name == 'practice_history':
        target = _pick_sid(a, sid)
        perms.check_data_scope(role, target)
        rows = _q(conn, "SELECT s.id,s.score,s.submitted_at,s.graded_at,p.title FROM submission s "
                        "JOIN paper p ON p.id=s.paper_id WHERE s.student_id=? "
                        "ORDER BY s.submitted_at DESC LIMIT 20", (target,))
        return {'items': rows, 'count': len(rows), 'text': '练习记录 %d 条' % len(rows)}
    if name == 'weakness_drill':
        target = _pick_sid(a, sid)
        perms.check_data_scope(role, target)
        q = service.review_queue(conn, target)
        plan = [{'kp': i['kp_name'], 'count': i['count'], 'S': round(i['stability'], 2)} for i in q['items']]
        return {'student_id': target, 'date': q['date'], 'plan': plan,
                'text': '专项训练：%s' % ('；'.join('%s %d 题' % (p['kp'], p['count']) for p in plan) or '暂无')}

    # ===== G6 画像与家校 =====
    if name == 'find_student':
        q = a.get('query') or ''
        visible = perms.scoped_students(role)
        rows = _q(conn, "SELECT student_id,name FROM profile WHERE name LIKE ? OR student_id LIKE ? "
                        "ORDER BY student_id LIMIT 200", ('%' + q + '%', '%' + q + '%'))
        rows = [r for r in rows if r['student_id'] in visible][:20]
        return {'count': len(rows), 'items': rows,
                'text': '找到 %d 人：%s' % (len(rows), '、'.join('%s(%s)' % (r['name'], r['student_id'])
                                                            for r in rows[:5])) or '未找到学生'}
    if name == 'get_student_memory':
        from . import memory as mem_mod
        target = _pick_sid(a, sid)
        perms.check_data_scope(role, target)
        prof = mem_mod.profile(conn, target)
        evs = mem_mod.events(conn, target, limit=5)
        # 工作记忆只取该学生自己的会话，避免读到其他会话内容
        rows = _q(conn, "SELECT sm.role,sm.content,sm.created_at FROM session_msg sm "
                        "JOIN agent_session a ON a.id=sm.session_id WHERE a.target_sid=? "
                        "ORDER BY sm.created_at DESC, sm.seq DESC LIMIT 6", (target,))
        return {'working': rows, 'episodic': evs, 'profile': prof,
                'text': '三层记忆：工作 %d 条 / 情景 %d 条 / 画像 %s' %
                (len(rows), len(evs), '有' if prof else '无')}
    if name in ('parent_weekly', 'parent_cards'):
        rep = service.parent_report(conn, sid)
        if name == 'parent_weekly':
            return {'weekly': rep['weekly'], 'text': rep['weekly']}
        return {'cards': rep['cards'], 'focus': rep['focus'], 'visible_note': rep['visible_note'],
                'text': '三卡：掌握度 %.0f%%、本周 %d 次（%s）、%s' % (
                    rep['cards']['mastery']['value'] * 100,
                    rep['cards']['habit']['value'], rep['cards']['habit']['detail'],
                    rep['cards']['trend']['label'])}
    if name == 'student_profile':
        target = _pick_sid(a, sid)
        perms.check_data_scope(role, target)
        r = _one(conn, "SELECT * FROM profile WHERE student_id=?", (target,))
        if not r:
            return {'error': 'E_NOT_FOUND', 'message': '学生不存在'}
        return {'student_id': target, 'name': r['name'], 'weak_kps': json.loads(r['weak_kps'] or '[]'),
                'trend': json.loads(r['trend'] or '[]'), 'updated_at': r['updated_at'],
                'text': '%s 画像：%s' % (r['name'], '、'.join(w['name'] for w in json.loads(r['weak_kps'] or '[]')[:3]))}
    if name == 'tutor_students':
        out = service.tutor_students(conn)
        out['text'] = '所带 %d 名学生' % len(out['items'])
        return out
    if name == 'growth_trend':
        target = _pick_sid(a, sid)
        perms.check_data_scope(role, target)
        r = _one(conn, "SELECT trend FROM profile WHERE student_id=?", (target,))
        trend = json.loads(r['trend']) if r and r['trend'] else []
        delta = round(trend[-1] - trend[0], 3) if len(trend) >= 2 else 0
        return {'series': trend, 'delta': delta,
                'text': '近 4 次%s %.1f 个百分点' % ('上升' if delta >= 0 else '下降', abs(delta) * 100)}
    if name == 'habit_stats':
        target = _pick_sid(a, sid)
        perms.check_data_scope(role, target)
        h = service.habit_stats(conn, target)
        return {'practice_times': h['times'], 'questions': h['questions'],
                'window_days': h['window_days'],
                'text': '本周练习 %d 次 / 共 %d 题（近 %d 天）' % (h['times'], h['questions'], h['window_days'])}

    # ===== G7 治理与自检 =====
    if name == 'chain_check':
        target = _pick_sid(a, sid)
        perms.check_data_scope(role, target)
        out = service.chain(conn, target)
        # broken 是 bool，issues 才是断链环节列表；旧实现对 bool 求 len() 会直接崩，
        # 而且恰恰在"链路真的断了"的时候崩——最该报错的时候报错。
        issues = out.get('issues') or []
        out['text'] = '链路自检：%s' % ('完整' if not issues else '发现 %d 处异常（%s）'
                                    % (len(issues), '、'.join(issues)))
        return out
    if name == 'kp_map':
        d = service.class_diagnosis(conn)
        return {'kp_total': d['kp_total'], 'map': d['map'], 'distribution': d['distribution'],
                'text': '知识地图 %d 个知识点：%s' %
                (d['kp_total'], '、'.join('%s %.0f%%' % (m['name'], m['mastery'] * 100)
                                        for m in d['map'][:3]))}

    return {'error': 'not_implemented', 'message': '工具未实现：%s' % name}
