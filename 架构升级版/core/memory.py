# -*- coding: utf-8 -*-
"""三层记忆 + 上下文压缩。

- 工作记忆：当前会话最近若干轮
- 情景记忆：关键学习事件（考试失利、连续错题、明显进步）
- 学生画像：薄弱点与趋势（聚合值，不进原始流水）
"""
import json, re, sqlite3, time, uuid

WORK_KEEP = 6          # 工作记忆保留轮数
CHAR_BUDGET = 1200     # 上下文预算（字符）


def _now():
    return time.strftime('%Y-%m-%d %H:%M:%S')   # 业务记录用真实时间，种子数据仍固定


def append(conn, session_id, role, content, tool_calls=None):
    """并发安全：seq 由 DB 唯一约束兜底，冲突时用 SAVEPOINT 只回滚本条 INSERT 再重算重试。

    不能用 conn.rollback()：那会回滚同一请求里 append 之前所有未提交的写操作
    （如刚写入的 learning_plan / tool_call_log），并发冲突时造成数据丢失。
    """
    cur = conn.cursor()
    for _ in range(5):
        seq = cur.execute("SELECT COALESCE(MAX(seq),0)+1 n FROM session_msg WHERE session_id=?",
                          (session_id,)).fetchone()['n']
        cur.execute("SAVEPOINT msg_append")
        try:
            cur.execute("INSERT INTO session_msg(id,session_id,role,content,tool_calls,created_at,seq) "
                        "VALUES(?,?,?,?,?,?,?)",
                        ('M-' + uuid.uuid4().hex[:8], session_id, role, content,
                         json.dumps(tool_calls, ensure_ascii=False) if tool_calls else None, _now(), seq))
            cur.execute("RELEASE msg_append")
            conn.commit()
            return
        except sqlite3.IntegrityError:
            # (session_id, seq) 冲突：另一个线程刚写入。只回滚到 savepoint，保护外层未提交写操作
            cur.execute("ROLLBACK TO msg_append")
            cur.execute("RELEASE msg_append")
    raise RuntimeError('session_msg seq 连续冲突，请重试')


def events(conn, sid, limit=3):
    """情景记忆：从作答记录里提炼关键事件（可解释，不依赖模型）。"""
    cur = conn.cursor()
    cur.execute("""SELECT q.kp_id, k.name, SUM(CASE WHEN ai.is_correct=0 THEN 1 ELSE 0 END) wrong,
                          COUNT(*) total
                   FROM answer_item ai JOIN question q ON q.id=ai.question_id
                   JOIN submission s ON s.id=ai.submission_id
                   JOIN knowledge_point k ON k.id=q.kp_id
                   WHERE s.student_id=? GROUP BY q.kp_id HAVING wrong>=2
                   ORDER BY wrong DESC LIMIT ?""", (sid, limit))
    out = []
    for r in cur.fetchall():
        out.append({'type': 'repeated_error', 'kp': r['name'],
                    'text': '「%s」累计错 %d/%d 题' % (r['name'], r['wrong'], r['total'])})
    return out


def profile(conn, sid):
    cur = conn.cursor()
    cur.execute("SELECT weak_kps, trend FROM profile WHERE student_id=?", (sid,))
    r = cur.fetchone()
    if not r:
        return {}
    weak = json.loads(r['weak_kps'] or '[]')
    return {'weak': [{'name': w['name'], 'p': round(w['p'], 2)} for w in weak],
            'trend': json.loads(r['trend'] or '[]')}


# ---------------- 长期记忆（跨会话） ----------------
# 与会话内的工作记忆不同：工作记忆挂在 session_id 上，新开会话就看不见了；
# 长期记忆挂在「人」（owner_uid）上，换会话仍然生效。
# 写入不靠模型自由发挥，只从这一轮对话里抽可核验的事实：
#   focus_student（关注哪个学生）/ focus_kp（关注哪个知识点）/ topic（问过什么）
LONG_LIMIT = 12        # 每人最多保留条数（超出按最近使用淘汰）
LONG_INJECT = 4        # 注入提示最多几条
LONG_CHAR_CAP = 220    # 注入文本上限，避免挤占会话上下文预算
_DIGIT = re.compile(r'\d+')


def _clean(text, n=40):
    """长期记忆只存事实片段。

    - 学号/编号不外泄："S-007 怎么样" → "某学生怎么样"；
    - 数字连同量词一起模糊化（"3 个知识点" → "若干知识点"）：既不影响语义，
      也避免把模型可能编造的数字借记忆"洗白"成可溯源的表述。
    """
    t = str(text or '')
    t = re.sub(r'S-\d{3}', '某学生', t)
    t = re.sub(r'\b[A-Za-z]{1,3}-\d{2,}\b', '', t)
    t = re.sub(r'\d+\s*(?:个|道|题|名|分|次|天|页|条|节|周|％|%)', '若干', t)
    t = _DIGIT.sub('', t)
    t = re.sub(r'\s+', ' ', t).strip(' ，。、？?！!：:;；')
    t = re.sub(r'(?<=[\u4e00-\u9fa5]) (?=[\u4e00-\u9fa5])', '', t)
    return t[:n]


def _topic_key(text):
    return re.sub(r'[\s，。、？！?!：:；;]+', '', str(text or ''))[:60] or 'empty'


def recall(conn, uid, limit=LONG_LIMIT):
    """读某人的长期记忆（只按 owner_uid，绝不跨用户）。"""
    if not uid:
        return []
    rows = conn.execute(
        "SELECT kind,key,value,hits,created_at,last_used_at FROM user_memory "
        "WHERE owner_uid=? ORDER BY last_used_at DESC, hits DESC LIMIT ?", (uid, limit)).fetchall()
    return [dict(r) for r in rows]


def forget(conn, uid):
    """遗忘：清空某人的长期记忆（换会话不清，只有本人显式清除才清）。"""
    cur = conn.execute("DELETE FROM user_memory WHERE owner_uid=?", (uid,))
    conn.commit()
    return cur.rowcount


def _upsert(conn, uid, role, kind, key, value, now):
    conn.execute(
        "INSERT INTO user_memory(id,owner_uid,role,kind,key,value,hits,created_at,last_used_at) "
        "VALUES(?,?,?,?,?,?,1,?,?) "
        "ON CONFLICT(owner_uid,kind,key) DO UPDATE SET "
        "hits=hits+1, value=excluded.value, last_used_at=excluded.last_used_at",
        ('UM-' + uuid.uuid4().hex[:8], uid, role, kind, key, value, now, now))


def _students_in(conn, msg, role):
    """从这句话里认出"在说哪个学生"，并**先过数据范围**：越权的学生不写进记忆。

    （否则学生只要在提问里打一个 S-001，长期记忆里就会多出一条他本来看不到的对象。）
    """
    from . import perms as _perms
    found = {}
    for sid in set(re.findall(r'S-\d{3}', msg)):
        r = conn.execute("SELECT student_id,name FROM profile WHERE student_id=?", (sid,)).fetchone()
        found[sid] = r['name'] if r else sid
    for r in conn.execute("SELECT student_id,name FROM profile WHERE length(name)>=2").fetchall():
        if r['name'] and r['name'] in msg:
            found[r['student_id']] = r['name']
    out = []
    for sid, name in found.items():
        try:
            _perms.check_data_scope(role, sid)
        except _perms.Denied:
            continue
        out.append((sid, name))
    return out[:2]


def _kps_in(conn, msg):
    """认知识点：全名命中，或名字前 4 个字命中（"氧化还原反应" ↔ "氧化还原"）。"""
    out = []
    for r in conn.execute("SELECT id,name FROM knowledge_point").fetchall():
        n = r['name'] or ''
        if n and (n in msg or (len(n) > 4 and n[:4] in msg)):
            out.append((r['id'], n))
    return out[:3]


def save_turn(conn, uid, role, message, reply=''):
    """把这一轮里"可复用的事实"写进长期记忆。

    记忆是增强项，不是依赖项：**任何异常都在这里吞掉**，绝不能让一次记忆写入
    把正常的问答打成 500（写失败最多是"下次记不住"，不能是"这次答不了"）。
    """
    if not uid:
        return 0
    try:
        msg = str(message or '')
        now = _now()
        topic = _clean(msg, 40)
        if len(topic) >= 3:
            _upsert(conn, uid, role, 'topic', _topic_key(msg), topic, now)
        for sid, name in _students_in(conn, msg, role):
            _upsert(conn, uid, role, 'focus_student', sid, name, now)
        for kid, kname in _kps_in(conn, msg):
            _upsert(conn, uid, role, 'focus_kp', kid, kname, now)
        # 分类型限额淘汰：问答话题与关注对象各留几条，避免一方把另一方挤没
        for kind, keep in (('topic', 4), ('focus_student', 4), ('focus_kp', 6)):
            conn.execute(
                "DELETE FROM user_memory WHERE owner_uid=? AND kind=? AND id NOT IN "
                "(SELECT id FROM user_memory WHERE owner_uid=? AND kind=? "
                " ORDER BY last_used_at DESC LIMIT ?)", (uid, kind, uid, kind, keep))
        conn.execute("DELETE FROM user_memory WHERE owner_uid=? AND id NOT IN "
                     "(SELECT id FROM user_memory WHERE owner_uid=? ORDER BY last_used_at DESC LIMIT ?)",
                     (uid, uid, LONG_LIMIT))
        conn.commit()
        return 1
    except Exception:
        return 0


def long_line(conn, uid, limit=LONG_INJECT):
    """把长期记忆压成一行系统提示 + 条数。没有记忆时返回 ('', 0)。"""
    items = recall(conn, uid)
    if not items:
        return '', 0
    stu = [i['value'] for i in items if i['kind'] == 'focus_student'][:2]
    kps = [i['value'] for i in items if i['kind'] == 'focus_kp'][:3]
    tps = [i['value'] for i in items if i['kind'] == 'topic'][:limit]
    parts = []
    if stu:
        parts.append('常关注学生：' + '、'.join(stu))
    if kps:
        parts.append('常关注知识点：' + '、'.join(kps))
    if tps:
        parts.append('此前问过：' + ' / '.join('「%s」' % t for t in tps))
    if not parts:
        return '', len(items)
    text = ('长期记忆（来自该用户更早的会话，只作背景衔接；'
            '具体数值与结论仍必须来自本次工具调用，不得凭记忆作答）：' + '；'.join(parts))
    return text[:LONG_CHAR_CAP], len(items)


def build_context(conn, sid, session_id, budget=CHAR_BUDGET, uid=None, role=None):
    """返回 {messages, layers, compressed, dropped, chars, long, long_text}。

    传了 uid 才读长期记忆（跨会话）；不传等价于旧行为，既有调用与用例不受影响。
    long_text 由调用方单独作为一条 system 消息注入，**不并入 messages 的"依据"文本**，
    避免既往会话里的说法被当成当前回答的数据出处（溯源只认工具结果与本会话上下文）。
    """
    cur = conn.cursor()
    cur.execute("SELECT role, content, created_at FROM session_msg WHERE session_id=? "
                "ORDER BY created_at, seq, rowid", (session_id,))
    rows = [dict(r) for r in cur.fetchall()]

    prof = profile(conn, sid)
    evs = events(conn, sid)
    long_text, long_n = long_line(conn, uid) if uid else ('', 0)

    # 画像与情景记忆压成一段系统提示（只进聚合结论，不进流水）
    sys_extra = []
    if prof.get('weak'):
        sys_extra.append('学生画像：整体薄弱点为 ' + '、'.join('%s(%.0f%%)' % (w['name'], w['p'] * 100) for w in prof['weak'][:3]))
    if evs:
        sys_extra.append('关键事件：' + '；'.join(e['text'] for e in evs))
    layers = {'working': len(rows), 'episodic': len(evs), 'profile': bool(prof), 'long': long_n}

    # 压缩：超预算时保留首轮 + 最近 WORK_KEEP 轮，其余折叠成摘要
    total = sum(len(r['content'] or '') for r in rows)
    compressed, dropped = False, 0
    if total > budget and len(rows) > WORK_KEEP + 1:
        head, tail = rows[:1], rows[-WORK_KEEP:]
        mid = rows[1:-WORK_KEEP]
        dropped = len(mid)
        summary = '（已压缩 %d 轮历史，保留要点：用户关注%s）' % (
            dropped, '、'.join(e['kp'] for e in evs[:2]) or '薄弱知识点与练习安排')
        rows = head + [{'role': 'system', 'content': summary}] + tail
        compressed = True

    messages = [{'role': 'system', 'content': '；'.join(sys_extra)}] if sys_extra else []
    for r in rows:
        # system 也要保留：压缩摘要以 system 身份进入上下文，否则会被静默丢弃
        if r['role'] in ('user', 'assistant', 'system'):
            messages.append({'role': r['role'], 'content': r['content']})
    return {'messages': messages, 'layers': layers, 'compressed': compressed,
            'dropped': dropped, 'chars': sum(len(m['content'] or '') for m in messages),
            'long': long_n, 'long_text': long_text}
