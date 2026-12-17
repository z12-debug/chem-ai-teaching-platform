# -*- coding: utf-8 -*-
"""业务逻辑：组卷 / 作答 / 批改 / 诊断 / 复习 / 排名 / 家长报告。

一条纪律：确定性交给规则与算法，不确定性才交给模型（本项目 F2 阶段不接 LLM）。
"""
import json, random, time, uuid
from datetime import date, timedelta
from . import algo, perms
from .algo import bkt_update

ERR_TYPES = ['概念理解', '计算失误', '审题偏差', '未作答']


def today():
    """真实今天（每次调用都重新取）。

    原来是一个模块级常量，服务跨过零点后复习队列、家长报告、habit_stats 仍然按
    "启动那天"算，跑一天以上的演示会出怪事。保持函数形式即可，调用点无需改语义。
    """
    return date.today().isoformat()


def __getattr__(name):
    # 兼容历史引用（service.TODAY）：模块属性访问时给当前值，不再是启动快照
    if name == 'TODAY':
        return today()
    raise AttributeError('module %r has no attribute %r' % (__name__, name))


def _to_int(value, default, lo=None, hi=None):
    """宽松整数转换：非数字/越界回落到默认值，避免用户传 ?limit=abc 直接 500。"""
    try:
        n = int(value)
    except (TypeError, ValueError):
        n = default
    if lo is not None:
        n = max(lo, n)
    if hi is not None:
        n = min(hi, n)
    return n


def _now():
    return time.strftime('%Y-%m-%d %H:%M:%S')   # 新增业务记录用真实时间；种子数据仍固定


def _rows(cur):
    return [dict(r) for r in cur.fetchall()]


# ---------------- 知识点 / 题库 ----------------
def kp_tree(conn):
    cur = conn.cursor()
    cur.execute("SELECT id,name,chapter FROM knowledge_point ORDER BY id")
    kps = _rows(cur)
    cur.execute("SELECT kp_id, COUNT(*) n FROM question GROUP BY kp_id")
    qn = {r['kp_id']: r['n'] for r in cur.fetchall()}
    for k in kps:
        k['question_count'] = qn.get(k['id'], 0)
    return {'total': len(kps), 'items': kps}


def search_questions(conn, kp=None, difficulty=None, limit=20):
    sql = "SELECT id,stem,type,difficulty,kp_id,answer FROM question WHERE 1=1"
    args = []
    if kp:
        sql += " AND kp_id=?"
        args.append(kp)
    if difficulty:
        sql += " AND difficulty=?"
        args.append(difficulty)
    sql += " LIMIT ?"
    args.append(_to_int(limit, 20, 1, 100))
    cur = conn.cursor()
    cur.execute(sql, args)
    return _rows(cur)


# ---------------- 组卷 ----------------
# 难度配比：基础 40% / 中档 40% / 提高 20%（池不足时按剩余池补齐）。
DIFF_MIX = (('基础', 0.4), ('中档', 0.4), ('提高', 0.2))


def _pick_questions(pool, n):
    """按目标难度配比分层层抽样，再随机化题序。

    旧实现 `pool[:n]` 是纯顺序取：同一组知识点永远组出同一套题、难度呈 1:1:1 循环，
    既没有"组卷"的随机性，也不符合教学上 4:4:2 的难度结构。
    """
    n = max(5, min(n, len(pool)))
    rng = random.Random()
    buckets = {d: [q for q in pool if q.get('difficulty') == d]
               for d, _ in DIFF_MIX}
    other = [q for q in pool if q.get('difficulty') not in buckets]
    for b in buckets.values():
        rng.shuffle(b)
    rng.shuffle(other)

    picked, used = [], set()
    for d, ratio in DIFF_MIX:
        take = min(len(buckets[d]), int(round(n * ratio)))
        picked += buckets[d][:take]
        used |= {q['id'] for q in picked}
    if len(picked) < n:            # 某些难度题量不足：从剩余池补齐
        rest = [q for d, _ in DIFF_MIX for q in buckets[d] if q['id'] not in used] + other
        rng.shuffle(rest)
        picked += rest[:n - len(picked)]
    rng.shuffle(picked)            # 打乱题序，避免同一难度的题连成一片
    return picked[:n]


def create_paper(conn, kp_ids, n, creator):
    if not kp_ids:
        raise perms.Denied('E_PARAM', '至少选择 1 个知识点', 'kp_ids required', 400)
    cur = conn.cursor()
    marks = ','.join('?' * len(kp_ids))
    cur.execute("SELECT id,stem,type,difficulty,kp_id,answer FROM question WHERE kp_id IN (%s)" % marks, kp_ids)
    pool = _rows(cur)
    if not pool:
        raise perms.Denied('E_PARAM', '所选知识点下没有题目', 'empty pool', 400)
    # 最少 5 题：n < 5 时补到 5（保证诊断/统计有足够样本）；池不足 5 题则取全部
    picked = _pick_questions(pool, _to_int(n, 20, 1, 40))
    cur.execute("SELECT name FROM knowledge_point WHERE id IN (%s)" % marks, kp_ids)
    names = [r['name'] for r in cur.fetchall()]
    pid = 'P-' + uuid.uuid4().hex[:8].upper()
    title = '随堂检测 · ' + '、'.join(names)
    # class_id 固定 C-01：演示项目单班级；真实系统应由 creator 关联其任教班级，而非写死
    cur.execute("INSERT INTO paper(id,title,kp_ids,question_ids,creator,class_id,created_at) VALUES(?,?,?,?,?,?,?)",
                (pid, title, json.dumps(kp_ids), json.dumps([q['id'] for q in picked]),
                 creator, 'C-01', _now()))
    conn.commit()   # 组卷是独立业务写、无后续写；此处 commit 与请求级 finish 重复提交，幂等无害
    return {'id': pid, 'title': title, 'kp_ids': kp_ids,
            'question_count': len(picked), 'created_at': _now()}


def get_paper(conn, pid, role):
    cur = conn.cursor()
    cur.execute("SELECT * FROM paper WHERE id=?", (pid,))
    r = cur.fetchone()
    if not r:
        raise perms.Denied('E_NOT_FOUND', '试卷不存在', 'paper %s' % pid, 404)
    p = dict(r)
    qids = json.loads(p['question_ids'])
    marks = ','.join('?' * len(qids))
    cur.execute("SELECT id,stem,type,difficulty,kp_id,answer,options FROM question WHERE id IN (%s)" % marks, qids)
    qmap = {q['id']: q for q in _rows(cur)}
    items = [qmap[i] for i in qids if i in qmap]
    for q in items:                # options 以 JSON 存储，返回前解析成数组供前端渲染
        q['options'] = json.loads(q['options']) if q.get('options') else []
    if role == 'student':          # 序列化层剥离答案
        for q in items:
            q.pop('answer', None)
    return {'id': p['id'], 'title': p['title'], 'kp_ids': json.loads(p['kp_ids']),
            'created_at': p['created_at'], 'questions': items}


def list_papers(conn):
    cur = conn.cursor()
    cur.execute("SELECT id,title,created_at FROM paper ORDER BY created_at DESC")
    return {'items': _rows(cur)}


def list_submissions(conn, paper_id):
    cur = conn.cursor()
    cur.execute("""SELECT s.id, s.student_id, p.name, s.score, s.graded_at,
                            (SELECT COUNT(*) FROM answer_item a WHERE a.submission_id=s.id AND a.is_correct=0) wrongs
                     FROM submission s LEFT JOIN profile p ON p.student_id=s.student_id
                     WHERE s.paper_id=? ORDER BY s.score ASC""", (paper_id,))
    return {'paper_id': paper_id, 'items': _rows(cur)}


def my_submissions(conn, sid):
    cur = conn.cursor()
    cur.execute("""SELECT s.id, s.paper_id, pa.title, s.score, s.graded_at
                     FROM submission s JOIN paper pa ON pa.id=s.paper_id
                     WHERE s.student_id=? ORDER BY s.submitted_at DESC""", (sid,))
    return {'student_id': sid, 'items': _rows(cur)}


# ---------------- 作答与批改 ----------------
def submit(conn, paper_id, student_id, answers, commit=True):
    if not answers:
        raise perms.Denied('E_PARAM', '作答内容不能为空', 'answers required', 400)
    cur = conn.cursor()
    cur.execute("SELECT question_ids FROM paper WHERE id=?", (paper_id,))
    r = cur.fetchone()
    if not r:
        raise perms.Denied('E_NOT_FOUND', '试卷不存在', 'paper %s' % paper_id, 404)
    qids = json.loads(r['question_ids'])
    sub_id = 'SUB-%s-%s' % (student_id, uuid.uuid4().hex[:6])
    # 未批改时 score 必须是 NULL，0 是合法成绩，不能混用
    cur.execute("INSERT INTO submission(id,paper_id,student_id,score,submitted_at) VALUES(?,?,?,?,?)",
                (sub_id, paper_id, student_id, None, _now()))
    amap = {a['question_id']: a.get('raw', '') for a in answers}
    for i, qid in enumerate(qids):
        cur.execute("INSERT INTO answer_item(id,submission_id,question_id,raw,is_correct,error_type) VALUES(?,?,?,?,?,?)",
                    ('AI-%s-%02d' % (sub_id[-6:], i), sub_id, qid, amap.get(qid, ''), None, None))
    if commit:
        conn.commit()
    return {'submission_id': sub_id, 'paper_id': paper_id, 'item_count': len(qids),
            'graded': False, 'next': 'POST /api/submissions/%s/grade' % sub_id}


def _classify(q, raw):
    """错因归类：规则优先、可解释，结论限定在 ERR_TYPES 四类白名单内。

    旧实现把"提高题"一律判成计算失误，导致错因统计失真（提高题同样可能概念不清）。
    这里只看题干里的可解释信号；不足以判断时归到"审题偏差"，并保留后续叠加
    LLM 建议的接口位（真实系统在此处合并模型建议后再做白名单校验）。
    """
    if not (raw or '').strip():
        return '未作答'
    stem = q.get('stem') or ''
    calc = any(w in stem for w in ('计算', '浓度', '物质的量', '摩尔', '质量分数', 'pH', '速率', '产率'))
    if calc:
        return '计算失误'
    if q.get('type') == '选择':
        return '概念理解'
    return '审题偏差'


def grade(conn, submission_id, commit=True):
    cur = conn.cursor()
    cur.execute("SELECT * FROM submission WHERE id=?", (submission_id,))
    s = cur.fetchone()
    if not s:
        raise perms.Denied('E_NOT_FOUND', '作答记录不存在', 'submission %s' % submission_id, 404)
    s = dict(s)
    if s['graded_at']:
        raise perms.Denied('E_STATE', '该作答已批改，重复提交不会重复计分', 'idempotent: graded_at not null', 409)

    # 按试卷题目原始顺序（ai.rowid）逐题批改，BKT 也按真实作答顺序推进
    cur.execute("""SELECT ai.id, ai.question_id, ai.raw, q.answer, q.kp_id, q.stem, q.type, q.difficulty
                   FROM answer_item ai JOIN question q ON q.id=ai.question_id
                   WHERE ai.submission_id=? ORDER BY ai.rowid""", (submission_id,))
    items = _rows(cur)
    correct = 0
    kp_stat = {}
    pmap = {}       # 知识点 → 当前 BKT 掌握概率，按真实逐题顺序更新
    now = _now()
    for it in items:
        ok = (it['raw'] or '').strip().upper() == (it['answer'] or '').strip().upper()
        err = None if ok else _classify(it, it['raw'])
        cur.execute("UPDATE answer_item SET is_correct=?, error_type=? WHERE id=?",
                    (1 if ok else 0, err, it['id']))
        if ok:
            correct += 1
        st = kp_stat.setdefault(it['kp_id'], {'c': 0, 't': 0})
        st['t'] += 1
        st['c'] += 1 if ok else 0
        if it['kp_id'] not in pmap:
            row = cur.execute("SELECT p_know FROM mastery WHERE student_id=? AND kp_id=?",
                              (s['student_id'], it['kp_id'])).fetchone()
            pmap[it['kp_id']] = row['p_know'] if row else 0.3
        pmap[it['kp_id']] = bkt_update(pmap[it['kp_id']], ok)
        cur.execute("""INSERT INTO mastery(student_id,kp_id,p_know,updated_at,source)
                       VALUES(?,?,?,?,'algo')
                       ON CONFLICT(student_id,kp_id) DO UPDATE SET
                         p_know=excluded.p_know, updated_at=excluded.updated_at, source='algo'""",
                    (s['student_id'], it['kp_id'], round(pmap[it['kp_id']], 4), now))

    score = round(correct / len(items) * 100) if items else 0
    cur.execute("UPDATE submission SET score=?, graded_at=? WHERE id=?", (score, now, submission_id))
    # 真实掌握度快照：每个知识点一条，趋势只读这些历史点，不再合成
    for kp_id, p in pmap.items():
        cur.execute("INSERT INTO mastery_snapshot(id,student_id,kp_id,p_know,captured_at) "
                    "VALUES(?,?,?,?,?)",
                    ('MS-' + uuid.uuid4().hex[:10], s['student_id'], kp_id, round(p, 4), now))

    _refresh_profile(conn, s['student_id'])
    _rebuild_review(conn, s['student_id'])
    if commit:
        conn.commit()
    return {'submission_id': submission_id, 'score': score,
            'correct': correct, 'total': len(items),
            'mastery_updated_kps': list(kp_stat.keys()),
            'review_rebuilt': True}


def _refresh_profile(conn, sid):
    cur = conn.cursor()
    cur.execute("""SELECT m.kp_id, k.name, m.p_know FROM mastery m
                   JOIN knowledge_point k ON k.id=m.kp_id
                   WHERE m.student_id=? ORDER BY m.p_know ASC LIMIT 3""", (sid,))
    weak = [{'kp_id': r['kp_id'], 'name': r['name'], 'p': round(r['p_know'], 3)} for r in cur.fetchall()]
    hist = trend(conn, sid)
    if len(hist) < 2:
        # 快照不足两点时，不能拿 1 个点覆盖掉已有曲线（老库没有历史快照，一次批改就会把
        # 家长卡从 4 个点缩成 1 个点、直接变"暂无趋势"）。保留旧曲线，把最新点接在后面。
        row = cur.execute("SELECT trend FROM profile WHERE student_id=?", (sid,)).fetchone()
        try:
            old = json.loads((row['trend'] if row else '') or '[]')
        except (ValueError, TypeError):
            old = []
        old = old if isinstance(old, list) else []
        hist = ((old + hist)[-4:] if hist else old)
    cur.execute("UPDATE profile SET weak_kps=?, trend=?, updated_at=? WHERE student_id=?",
                (json.dumps(weak, ensure_ascii=False), json.dumps(hist), _now(), sid))


def trend(conn, sid, limit=4):
    """近 N 次批改的真实掌握度快照；没有历史数据时返回空数组，不合成趋势。"""
    cur = conn.cursor()
    cur.execute("""SELECT captured_at, AVG(p_know) avg_p FROM mastery_snapshot
                   WHERE student_id=? GROUP BY captured_at
                   ORDER BY captured_at DESC LIMIT ?""", (sid, limit))
    return [round(r['avg_p'], 3) for r in reversed(_rows(cur))]


def habit_stats(conn, sid, days=7, base=None):
    """练习次数与题量统一口径：只数已批改的提交，题量取实际作答条目。"""
    start = (date.fromisoformat(base or today()) - timedelta(days=days - 1)).isoformat()
    cur = conn.cursor()
    cur.execute("""SELECT COUNT(DISTINCT s.id) times, COUNT(ai.id) questions
                   FROM submission s LEFT JOIN answer_item ai ON ai.submission_id=s.id
                   WHERE s.student_id=? AND s.graded_at IS NOT NULL AND s.submitted_at>=?""",
                (sid, start))
    r = cur.fetchone()
    return {'times': r['times'], 'questions': r['questions'], 'window_days': days}


def _rebuild_review(conn, sid, plan_version=None):
    """按最新掌握度更新今天的复习任务：已存在的项只改目标/版本，保留 FSRS 的 S/D/reps。"""
    cur = conn.cursor()
    cur.execute("SELECT MAX(plan_version) v FROM review_item WHERE student_id=?", (sid,))
    v = (cur.fetchone()['v'] or 1) if plan_version is None else plan_version
    cur.execute("""SELECT m.kp_id, m.p_know FROM mastery m WHERE m.student_id=?
                   ORDER BY m.p_know ASC LIMIT 3""", (sid,))
    for i, r in enumerate(cur.fetchall()):
        kp, cnt = r['kp_id'], 2 + (i % 3)
        exist = cur.execute("SELECT id FROM review_item WHERE student_id=? AND kp_id=? AND due_date=?",
                            (sid, kp, today())).fetchone()
        if exist:
            cur.execute("UPDATE review_item SET target_count=?, plan_version=? WHERE id=?",
                        (cnt, v, exist['id']))
        else:
            cur.execute("""INSERT INTO review_item
                           (id,student_id,kp_id,question_id,due_date,stability,difficulty,reps,target_count,plan_version)
                           VALUES(?,?,?,?,?,?,?,?,?,?)""",
                        ('RV-%s-%d-%s' % (sid, i + 1, uuid.uuid4().hex[:4]), sid, kp, None,
                         today(), round(2.1 + i * 1.3, 2), round(0.3 + i * 0.1, 2), 0, cnt, v))


def review_complete(conn, review_id, rating=3, commit=True):
    """复习完成事件：用真实评分推进 FSRS，回写 S/D/reps/due_date。"""
    cur = conn.cursor()
    row = cur.execute("SELECT * FROM review_item WHERE id=?", (review_id,)).fetchone()
    if not row:
        raise perms.Denied('E_NOT_FOUND', '复习项不存在', 'review %s' % review_id, 404)
    s, d, gap = algo.fsrs_next(row['stability'], row['difficulty'], rating)
    due = (date.fromisoformat(row['due_date']) + timedelta(days=gap)).isoformat()
    cur.execute("UPDATE review_item SET stability=?, difficulty=?, reps=reps+1, due_date=? WHERE id=?",
                (s, d, due, review_id))
    if commit:
        conn.commit()
    return {'review_id': review_id, 'stability': s, 'difficulty': d,
            'interval_days': gap, 'next_due': due, 'reps': row['reps'] + 1}


def tutor_students(conn):
    cur = conn.cursor()
    out = []
    for sid in perms.TUTOR_STUDENTS:
        cur.execute("""SELECT p.name, (SELECT AVG(p_know) FROM mastery m WHERE m.student_id=p.student_id) avg
                       FROM profile p WHERE p.student_id=?""", (sid,))
        r = cur.fetchone()
        if not r:
            continue
        cur.execute("""SELECT k.name, m.p_know FROM mastery m JOIN knowledge_point k ON k.id=m.kp_id
                       WHERE m.student_id=? ORDER BY m.p_know ASC LIMIT 1""", (sid,))
        w = cur.fetchone()
        out.append({'student_id': sid, 'name': r['name'], 'avg': round(r['avg'] or 0, 3),
                    'weak_name': w['name'] if w else '—', 'weak_p': round(w['p_know'], 3) if w else 0})
    return {'items': out}


# ---------------- 诊断 ----------------
def class_diagnosis(conn):
    cur = conn.cursor()
    cur.execute("""SELECT k.id, k.name, k.chapter, AVG(m.p_know) p, COUNT(*) n
                   FROM mastery m JOIN knowledge_point k ON k.id=m.kp_id
                   GROUP BY k.id ORDER BY p ASC""")
    rows = _rows(cur)
    total = len(rows)
    weak = [{'kp_id': r['id'], 'name': r['name'], 'chapter': r['chapter'],
             'mastery': round(r['p'], 3),
             'students_below_60': _count_below(cur, r['id'])} for r in rows[:3]]
    buckets = {'<40%': 0, '40-60%': 0, '60-80%': 0, '>=80%': 0}
    kmap = []
    for r in rows:
        p = r['p']
        # 档位按原始掌握度判定（不是四舍五入后的显示值），保证清单数量与卡片统计严格一致。
        # 例：0.7996 显示 80% 但仍属 60-80% 档，若按显示值过滤会与 distribution 对不上。
        b = '<40%' if p < 0.4 else ('40-60%' if p < 0.6 else ('60-80%' if p < 0.8 else '>=80%'))
        buckets[b] += 1
        kmap.append({'kp_id': r['id'], 'name': r['name'], 'chapter': r['chapter'],
                     'mastery': round(p, 3), 'bucket': b,
                     'below60': _count_below(cur, r['id'])})
    return {'kp_total': total, 'weak_top3': weak, 'distribution': buckets, 'map': kmap}


def _count_below(cur, kp_id):
    cur.execute("SELECT COUNT(*) c FROM mastery WHERE kp_id=? AND p_know<0.6", (kp_id,))
    return cur.fetchone()['c']


def student_diagnosis(conn, sid, role):
    cur = conn.cursor()
    cur.execute("SELECT name FROM profile WHERE student_id=?", (sid,))
    if not cur.fetchone():
        raise perms.Denied('E_NOT_FOUND', '学生不存在', 'student %s' % sid, 404)
    cur.execute("""SELECT m.kp_id, k.name, m.p_know FROM mastery m
                   JOIN knowledge_point k ON k.id=m.kp_id
                   WHERE m.student_id=? ORDER BY m.p_know ASC LIMIT 3""", (sid,))
    weak_rows = _rows(cur)
    # 证据题一次聚合查出（原来是每个薄弱点各查一次），按知识点分组后每点保留 3 条
    evidence = {}
    if weak_rows:
        kp_ids = [r['kp_id'] for r in weak_rows]
        marks = ','.join('?' * len(kp_ids))
        cur.execute("""SELECT q.kp_id, q.id, MAX(s.submitted_at) last_at FROM answer_item ai
                       JOIN question q ON q.id=ai.question_id
                       JOIN submission s ON s.id=ai.submission_id
                       WHERE s.student_id=? AND ai.is_correct=0 AND q.kp_id IN (%s)
                       GROUP BY q.kp_id, q.id
                       ORDER BY q.kp_id, last_at DESC""" % marks, [sid] + kp_ids)
        for r in cur.fetchall():
            bucket = evidence.setdefault(r['kp_id'], [])
            if len(bucket) < 3:
                bucket.append(r['id'])
    weak = [{'kp_id': r['kp_id'], 'name': r['name'], 'mastery': round(r['p_know'], 3),
             'evidence': evidence.get(r['kp_id'], [])} for r in weak_rows]
    cur.execute("SELECT AVG(p_know) a FROM mastery WHERE student_id=?", (sid,))
    avg = round(cur.fetchone()['a'] or 0, 3)
    out = {'student_id': sid, 'avg_mastery': avg, 'weak_kps': weak,
           'data_sufficient': len(weak) > 0}
    # 错题明细：教师/辅导看全量，学生看自己的（不含答案，仅题干与错因）；家长不给
    if perms.is_admin(role) or role in ('teacher', 'tutor', 'student'):
        cur.execute("""SELECT q.id, q.stem, ai.error_type FROM answer_item ai
                       JOIN question q ON q.id=ai.question_id
                       JOIN submission s ON s.id=ai.submission_id
                       WHERE s.student_id=? AND ai.is_correct=0 LIMIT 8""", (sid,))
        out['wrongs'] = _rows(cur)
    return out


# ---------------- 复习 ----------------
def review_queue(conn, sid):
    cur = conn.cursor()
    cur.execute("""SELECT r.*, k.name kp_name, m.p_know FROM review_item r
                   JOIN knowledge_point k ON k.id=r.kp_id
                   LEFT JOIN mastery m ON m.student_id=r.student_id AND m.kp_id=r.kp_id
                   WHERE r.student_id=? AND r.due_date=? ORDER BY r.stability ASC""", (sid, today()))
    items = []
    for r in _rows(cur):
        # FSRS 的"可提取度"换算成紧迫度：R 越低越该练。队列本身按 stability 排，
        # 这里把模型给出的紧迫度一并返回，前端/Agent 可以据此调整题量。
        pressure = algo.review_pressure(r['stability'], 1)
        items.append({'id': r['id'], 'kp_id': r['kp_id'], 'kp_name': r['kp_name'],
                      'mastery': round(r['p_know'] or 0, 3), 'count': r['target_count'],
                      'stability': r['stability'], 'reps': r['reps'],
                      'urgency': pressure['urgency'], 'urgency_level': pressure['level'],
                      'plan_version': r['plan_version'], 'due_date': r['due_date']})
    return {'student_id': sid, 'date': today(), 'items': items,
            'total_questions': sum(i['count'] for i in items),
            'plan_version': items[0]['plan_version'] if items else 1}


def replan_preview(conn, sid):
    q = review_queue(conn, sid)
    after = []
    for i, it in enumerate(q['items']):
        if i == 0:
            n = max(1, it['count'] - 1)
            note = '减 1 题（今天状态差）' if n < it['count'] else '已是最小量，不变'
        elif i == 1:
            n = it['count'] + 1; note = '加 1 题（稳定性 S 较高）'
        else:
            n = it['count']; note = '不变'
        after.append({'kp_name': it['kp_name'], 'before': it['count'], 'after': n, 'note': note})
    return {'student_id': sid, 'day': today(), 'scope': {'days': 1, 'students': 1, 'kps': len(after)},
            'items': after, 'current_version': q['plan_version']}


def replan_apply(conn, sid):
    pv = review_queue(conn, sid)['plan_version'] + 1
    cur = conn.cursor()
    cur.execute("""SELECT id, target_count FROM review_item WHERE student_id=? AND due_date=?
                   ORDER BY stability ASC""", (sid, today()))
    for i, r in enumerate(cur.fetchall()):
        if i == 0:
            n = max(1, r['target_count'] - 1)
        elif i == 1:
            n = r['target_count'] + 1
        else:
            n = r['target_count']
        cur.execute("UPDATE review_item SET target_count=?, plan_version=? WHERE id=?", (n, pv, r['id']))
    conn.commit()   # 重排是请求最后一步、无后续写；commit 后 finish 再 commit，幂等
    return {'student_id': sid, 'day': today(), 'new_version': pv,
            'rollback_to': pv - 1, 'queue': review_queue(conn, sid)}


# ---------------- 排名 ----------------
def rank(conn):
    cur = conn.cursor()
    # 两个口径问题一起修：
    # 1) 基准卷取"最近一次已批改的提交"所在卷（原来取最近一次提交的卷，若该卷还没批改，
    #    榜单会直接空掉）；
    # 2) 同一学生多次作答只取最近一次已批改记录，且 score 与 graded_at 来自同一行
    #    （原来分别 MAX，可能拼出"甲的分数 + 乙的时间"这种不存在的一行）。
    cur.execute("""WITH base AS (
                     SELECT paper_id FROM submission
                      WHERE graded_at IS NOT NULL
                      ORDER BY graded_at DESC, submitted_at DESC LIMIT 1
                   ), picked AS (
                     SELECT s.id, s.student_id, s.score, s.graded_at,
                            ROW_NUMBER() OVER (PARTITION BY s.student_id
                                               ORDER BY s.graded_at DESC, s.submitted_at DESC) rn
                       FROM submission s
                      WHERE s.graded_at IS NOT NULL
                        AND s.paper_id = (SELECT paper_id FROM base)
                   )
                   SELECT p.student_id, p.id submission_id, p.score, p.graded_at,
                          (SELECT AVG(p_know) FROM mastery m WHERE m.student_id=p.student_id) avg_mastery
                     FROM picked p WHERE p.rn = 1
                    ORDER BY p.score DESC, p.graded_at ASC""")
    rows = _rows(cur)
    for i, r in enumerate(rows, start=1):
        r['rank'] = i
        r['avg_mastery'] = round(r['avg_mastery'] or 0, 3)
    return {'count': len(rows), 'rows': rows}


# ---------------- 家长报告 ----------------
def parent_report(conn, sid):
    cur = conn.cursor()
    cur.execute("SELECT weak_kps, trend FROM profile WHERE student_id=?", (sid,))
    p = cur.fetchone()
    if not p:
        raise perms.Denied('E_NOT_FOUND', '学生不存在', 'student %s' % sid, 404)
    # weak_kps / trend 是 TEXT 可空列：NULL 时兜底为空数组，避免 json.loads(None) 抛错导致家长报告 500
    weak = json.loads(p['weak_kps'] or '[]')
    trend = json.loads(p['trend'] or '[]') or []
    habit = habit_stats(conn, sid)
    delta = round(trend[-1] - trend[0], 3) if len(trend) >= 2 else 0
    cur.execute("SELECT AVG(p_know) a FROM mastery WHERE student_id=?", (sid,))
    avg = round(cur.fetchone()['a'] or 0, 3)
    cur.execute("SELECT COUNT(*) c FROM review_item WHERE student_id=? AND due_date=?", (sid, today()))
    tasks = cur.fetchone()['c']
    return {
        'student_id': sid,
        'cards': {
            'mastery': {'value': avg, 'label': '整体掌握度'},
            'habit': {'value': habit['times'], 'label': '本周练习次数',
                      'detail': '共 %d 题' % habit['questions']},
            'trend': {'value': delta, 'series': trend, 'available': len(trend) >= 2,
                      'label': '近 4 次变化' if len(trend) >= 2 else '暂无趋势'},
        },
        'focus': [{'name': w['name'], 'level': '较薄弱' if w['p'] < 0.4 else '待巩固'} for w in weak],
        'weekly': '本周完成 %d 次练习、共 %d 题；%s薄弱环节集中在%s。下周建议先补基础概念，再进综合题训练。' % (
            habit['times'], habit['questions'],
            ('整体掌握度 %.0f%%，' % (avg * 100)) if len(trend) >= 2 else '趋势数据不足，',
            '、'.join(w['name'] for w in weak[:2]) or '暂无'),
        'today_tasks': tasks,
        'visible_note': '家长端仅提供聚合结论，不含原始作答、分数排名与错题明细',
    }


# ---------------- 数据链路自检 ----------------
def chain(conn, sid):
    cur = conn.cursor()
    cur.execute("SELECT COUNT(*) c, MAX(graded_at) t FROM submission WHERE student_id=?", (sid,))
    sub = cur.fetchone()
    cur.execute("""SELECT COUNT(*) c FROM answer_item ai JOIN submission s ON s.id=ai.submission_id
                   WHERE s.student_id=?""", (sid,))
    ans = cur.fetchone()['c']
    cur.execute("SELECT COUNT(*) c, MAX(updated_at) t FROM mastery WHERE student_id=?", (sid,))
    mas = cur.fetchone()
    cur.execute("SELECT weak_kps, updated_at FROM profile WHERE student_id=?", (sid,))
    pro = cur.fetchone()
    cur.execute("SELECT COUNT(*) c, MAX(plan_version) v FROM review_item WHERE student_id=?", (sid,))
    rev = cur.fetchone()
    steps = [
        {'step': 'submission', 'count': sub['c'], 'at': sub['t']},
        {'step': 'answer_item', 'count': ans, 'at': sub['t']},
        {'step': 'mastery', 'count': mas['c'], 'at': mas['t']},
        {'step': 'profile', 'count': 1 if pro else 0, 'at': pro['updated_at'] if pro else None},
        {'step': 'review_item', 'count': rev['c'], 'at': today(), 'version': rev['v']},
    ]
    issues = [s['step'] for s in steps if not s['count']]
    return {
        'student_id': sid,
        'chain': steps,
        'broken': bool(issues),
        'issues': issues,   # 具体断在哪几环（tools_ext 与前端都读这个，不再对 bool 求 len）
    }
