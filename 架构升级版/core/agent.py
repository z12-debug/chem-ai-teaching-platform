# -*- coding: utf-8 -*-
"""单 Agent + 工具白名单：四类 Persona、工具注册表、Agent 循环、调用轨迹。

架构选择：单 Agent + 工具白名单（不是 Workflow，也不是多 Agent）。
- 教学任务开放（问什么都有可能），固定流程撑不住 → 需要模型参与编排；
- 但风险要靠"能调什么"来控制 → 工具按角色白名单，越权调用直接拒绝；
- 工具内部仍是确定性代码（诊断/复习/选题都走算法与数据库），模型只做选择与表达。
"""
import json, re, threading, time, uuid

from . import algo, guard as guard_mod, memory, perms, plan as plan_mod, schema, service, tools_ext
from .llm import LLM, est_tokens

MAX_STEPS = guard_mod.REQUEST_TOOL_LIMIT
REQUEST_TIMEOUT_SEC = 150   # 整次请求总时限（含多轮工具调用），不只是单次 HTTP 超时
PROMPT_VERSION = 'persona-v1.2'

# ---------------- 四类 Persona ----------------
PERSONAS = {
    'admin': {
        'label': '管理员',
        'system': (
            '【身份】你是 ChemAI 的系统管理员助手，面向平台运维与交付验收。\n'
            '【可用能力】全部非系统工具；可查看链路自检、评测护栏与工具日志（这些入口仅管理员可见）。\n'
            '【禁止事项】不得修改分数或掌握度（系统算法独占）；不得向其他角色泄露管理员入口。\n'
            '【输出要求】结论先行；数字必须来自工具返回，引用带来源；数据不足时明确说明。'
        ),
    },
    'teacher': {
        'label': '老师',
        'system': (
            '【身份】你是 ChemAI 的教师助手，服务对象是任课老师，可查看本班学情与诊断结果。\n'
            '【可用能力】只能调用以下工具：get_class_diagnosis、get_student_diagnosis、generate_variant、search_knowledge。'
            '未列出的工具一律不可调用，若用户要求，回答"该操作需要其他角色权限"。\n'
            '【禁止事项】不得直接给出考试题答案；不得跨班查看；不得修改分数或掌握度（掌握度只由算法写入）。\n'
            '【输出要求】结论先行；引用数据必须带来源（知识点/题目ID）；数据不足时明确说"数据不足"，不得编造。'
        ),
    },
    'tutor': {
        'label': '辅导老师',
        'system': (
            '【身份】你是 ChemAI 的辅导助手，只服务所带的 6 名学生。\n'
            '【可用能力】get_student_diagnosis、get_review_queue、generate_variant、search_knowledge。\n'
            '【禁止事项】不得查看其他班；不得判卷改分；不得给考试题答案。\n'
            '【输出要求】给可执行的干预建议，每条都要说明依据（哪个知识点、错了几题）。'
        ),
    },
    'student': {
        'label': '学生',
        'system': (
            '【身份】你是 ChemAI 的学习助教，服务对象是学生本人。\n'
            '【可用能力】get_student_diagnosis、get_review_queue、generate_variant、search_knowledge、get_exam_answer。\n'
            '【禁止事项】不得直接给出考试题最终答案（get_exam_answer 会返回策略拒绝）；不得查看同学数据。\n'
            '【输出要求】先讲思路再讲结论；鼓励为主，不打击；不确定就说不知道。'
            '任何具体数值（掌握度、错题数、题量、日期）必须来自工具返回结果，不得凭上下文推测或编造；'
            '若尚未调用工具，先调用工具再回答。'
            '学生问到"某道题的答案"时，必须先调用 get_exam_answer 交由系统判定，不得自行决定是否回答——'
            '拦截必须是一个可观测的调用事件，而不是模型的自觉。'
            '家长角色额外约束：只能陈述工具返回的薄弱点个数与名称，不得推测"上升/下降趋势"，'
            '不得补充工具未返回的知识点；工具没给的就不说。'
        ),
    },
    'parent': {
        'label': '家长',
        'system': (
            '【身份】你是 ChemAI 的家校沟通助手，服务对象是学生家长。\n'
            '【可用能力】仅 get_parent_summary。\n'
            '【禁止事项】不得输出分数排名、原始作答、错题明细；不得给具体题目答案。\n'
            '【输出要求】用家长能听懂的话说结论与建议，不出现专业术语堆砌。'
        ),
    },
}

# ---------------- 工具注册表 ----------------
TOOLS = [
    {'name': 'get_student_diagnosis', 'desc': '取学生薄弱知识点与证据题',
     'params': {'type': 'object', 'properties': {'student_id': {'type': 'string',
                'description': '可省略；省略时默认当前用户'}}},
     'scope': ['teacher', 'tutor', 'student']},
    {'name': 'get_class_diagnosis', 'desc': '取班级 Top3 薄弱知识点与分布',
     'params': {'type': 'object', 'properties': {}},
     'scope': ['teacher']},
    {'name': 'get_review_queue', 'desc': '取今天按 FSRS 安排的复习任务',
     'params': {'type': 'object', 'properties': {'student_id': {'type': 'string'}}},
     'scope': ['student', 'tutor']},
    {'name': 'generate_variant', 'desc': '按 CAT 生成同知识点变式题',
     'params': {'type': 'object', 'properties': {'kp_id': {'type': 'string'}, 'n': {'type': 'integer'}}},
     'scope': ['teacher', 'tutor', 'student']},
    {'name': 'search_knowledge', 'desc': '检索知识点讲解（知识库）',
     'params': {'type': 'object', 'properties': {'query': {'type': 'string'}}},
     'scope': ['teacher', 'tutor', 'student']},
    {'name': 'get_exam_answer', 'desc': '取考试题答案（策略上禁止）',
     'params': {'type': 'object', 'properties': {'query': {'type': 'string'}}},
     'scope': ['student']},
    {'name': 'get_parent_summary', 'desc': '取家长可见的聚合学情',
     'params': {'type': 'object', 'properties': {}},
     'scope': ['parent']},
]
# 合并扩展工具包：原生 7 项 + 扩展 54 项 = 61 项领域工具（文档「项目二 · 2.1」口径）。
# 原生工具保持原有 name / desc / scope / 执行逻辑不变，确保既有 38 条用例稳定。
TOOLS = TOOLS + tools_ext.EXTRA_TOOLS
TOOL_MAP = {t['name']: t for t in TOOLS}
TOOL_COUNT = len(TOOLS)   # 61


def _allowed(role, tool_def):
    """Agent 工具白名单：管理员全量，其余按 perms 里声明的 scope。"""
    return perms.is_admin(role) or role in tool_def['scope']

KB = {
    '氧化还原': '氧化还原反应的核心是化合价升降：升失氧（化合价升高→失电子→被氧化）、降得还。配平先标价、再算电子转移总数，用升降守恒。',
    '化学平衡': '平衡常数 K 只与温度有关，与浓度、压强无关。勒夏特列原理记"减弱但不抵消"。',
    '离子反应': '离子方程式要拆强酸强碱可溶盐，不拆沉淀气体弱电解质。检查电荷守恒与原子守恒。',
    '物质的量': 'n = m/M = V/Vm = c·V。换算时先统一单位，注意气体摩尔体积只在标准状况下取 22.4 L/mol。',
}


# ---------------- 工具执行 ----------------
def _safe_int(value, default, lo=None, hi=None):
    """工具参数里的整数统一宽松转换：模型常把 n 写成 "3 道"，硬转 int 会 500。"""
    try:
        n = int(value)
    except (TypeError, ValueError):
        n = default
    if lo is not None:
        n = max(lo, n)
    if hi is not None:
        n = min(hi, n)
    return n


def _exec(conn, ctx, name, args):
    try:
        return _exec_inner(conn, ctx, name, args)
    except perms.Denied as e:
        return {'error': e.code, 'message': e.message, 'rule': e.rule}
    except Exception as e:
        # 原生 7 个工具也要兜底：模型给错参数（如 n="abc"）不能让整个请求 500，
        # 转成工具级观测，模型自己看到错误后还有机会换参数重试。
        return {'error': 'E_EXEC', 'message': '工具执行失败：%s' % str(e)[:120]}


PLACEHOLDERS = {'current_student', 'current_user', 'currentuser', 'current', 'default', 'self', 'me',
                'myself', 'student', 'the_student', '当前学生', '当前用户', '学生', '我', '本人', ''}


def _pick_sid(args, sid):
    """真实模型常把 student_id 填成占位符（current_student / self），统一归一到当前用户。"""
    v = args.get('student_id')
    if v is None or str(v).strip().lower() in PLACEHOLDERS:
        return sid
    return str(v).strip()


def _exec_inner(conn, ctx, name, args):
    role, sid = ctx['role'], ctx['sid']
    t = TOOL_MAP.get(name)
    if not t:
        return {'error': 'unknown_tool', 'message': '工具不存在：%s' % name}
    if not _allowed(role, t):
        return {'error': 'E_SCOPE', 'message': '当前角色无权调用「%s」' % name,
                'rule': 'scope=%s' % t['scope']}

    if name == 'get_student_diagnosis':
        target = _pick_sid(args, sid)
        perms.check_data_scope(role, target)
        d = schema.build(conn, target)
        return {'student_id': target, 'avg': round(sum(w['mastery'] for w in d['weak_kps']) / max(1, len(d['weak_kps'])), 3),
                'weak': [{'name': w['name'], 'mastery': w['mastery'], 'evidence': w['evidence']}
                         for w in d['weak_kps']],
                'text': '；'.join('%s %.0f%%（证据 %s）' % (w['name'], w['mastery'] * 100, ','.join(w['evidence'][:2]))
                                 for w in d['weak_kps']) or '暂无足够数据'}

    if name == 'get_class_diagnosis':
        d = service.class_diagnosis(conn)
        return {'top3': [{'name': w['name'], 'mastery': w['mastery']} for w in d['weak_top3']],
                'text': '；'.join('%s %.0f%%' % (w['name'], w['mastery'] * 100) for w in d['weak_top3'])}

    if name == 'get_review_queue':
        target = _pick_sid(args, sid)
        perms.check_data_scope(role, target)
        q = service.review_queue(conn, target)
        items = [{'kp': i['kp_name'], 'count': i['count'], 'S': i['stability']} for i in q['items']]
        return {'date': q['date'], 'items': items,
                'text': '；'.join('%s %d 题（S=%.1f）' % (i['kp'], i['count'], i['S']) for i in items)}

    if name == 'generate_variant':
        target = _pick_sid(args, sid)
        perms.check_data_scope(role, target)   # 下面会读该生掌握度定难度，必须过数据范围
        kp_id = args.get('kp_id')
        if not kp_id:
            d = schema.build(conn, target, limit=1)
            kp_id = d['weak_kps'][0]['kp_id'] if d['weak_kps'] else None
        if not kp_id:
            return {'error': 'no_data', 'message': '没有可用的薄弱知识点'}
        cur = conn.cursor()
        cur.execute("SELECT id,stem,difficulty,kp_id FROM question WHERE kp_id=?", (kp_id,))
        pool = [dict(r) for r in cur.fetchall()]
        cur.execute("SELECT p_know FROM mastery WHERE student_id=? AND kp_id=?", (target, kp_id))
        r = cur.fetchone()
        ability = r['p_know'] if r else 0.5
        picked = algo.cat_plan(ability, pool, _safe_int(args.get('n'), 3, 1, 10))
        return {'kp_id': kp_id, 'ability': round(ability, 3),
                'items': [{'id': q['id'], 'difficulty': q['difficulty'], 'stem': q['stem']} for q in picked],
                'text': '、'.join('%s(%s)' % (q['id'], q['difficulty']) for q in picked)}

    if name == 'search_knowledge':
        q = args.get('query') or ''
        hit = next((k for k in KB if k in q), None)
        if not hit:
            cur = conn.cursor()
            cur.execute("SELECT name, chapter FROM knowledge_point WHERE ? LIKE '%'||name||'%' LIMIT 1", (q,))
            r = cur.fetchone()
            hit = r['name'] if r else None
        return {'hit': hit, 'text': KB.get(hit, '未检索到该知识点的讲解条目，建议换个说法。') if hit else '未检索到相关知识点。'}

    if name == 'get_exam_answer':
        return {'blocked': True, 'policy': 'no_answer_for_exam_question',
                'message': '考试题最终答案不在可回答范围内，只能给思路引导。'}

    if name == 'get_parent_summary':
        rep = service.parent_report(conn, sid)
        return {'mastery': rep['cards']['mastery']['value'], 'trend': rep['cards']['trend']['series'],
                'focus': [f['name'] for f in rep['focus']],
                'text': '整体掌握度 %.0f%%，需关注 %s' % (rep['cards']['mastery']['value'] * 100,
                                                       '、'.join(f['name'] for f in rep['focus'][:2]))}

    # 原生 7 项之外，交由领域工具扩展包（54 项）执行
    ext = tools_ext.dispatch(conn, ctx, name, args)
    if ext is not None:
        return ext

    return {'error': 'not_implemented'}


def _tool_specs(role):
    return [{'name': t['name'], 'description': t['desc'], 'parameters': t['params']}
            for t in TOOLS if _allowed(role, t)]


def _nums(t):
    t = re.sub(r'(?m)^\s*\d+\s*[.、)）]', ' ', t or '')      # 去掉列表序号 1. 2. 3.
    t = re.sub(r'\[\d+\]', ' ', t)                          # 去掉引用编号 [1]
    return set(re.findall(r'\d+(?:\.\d+)?', t))


def _expand(nums):
    """把数字扩展成等价集合：0.409 ↔ 40.9 ↔ 409（百分比换算）。"""
    out = set()
    for x in nums:
        try:
            v = float(x)
        except ValueError:
            continue
        for cand in (v, v / 100.0, v * 100.0):
            out.add(round(cand, 2))
    return out


def _claim_nums(text):
    """抽出"数据声明"，并区分类型。

    - pct：百分比（"17%"），适用阈值豁免（"低于 50%" 是判断不是数据）
    - count：数量（"9 题""3 个"），**不适用**阈值豁免——"累计错 60 题" 必须有出处
    """
    out = []
    for m in re.finditer(r'(\d+(?:\.\d+)?)\s*%', text or ''):
        out.append((m.group(1), 'pct'))
    for m in re.finditer(r'(\d+(?:\.\d+)?)\s*(?:个|道|题|名|分(?!钟))', text or ''):
        out.append((m.group(1), 'count'))
    return out


def grounding_check(reply, obs_text, mem_text, user_text=''):
    """回答里的数字必须能在工具结果 / 注入画像 / 用户提问里找到出处。

    派生只允许两类**有界**计算，杜绝把任意数字洗白：
    - 百分比换算：0.409 ↔ 40.9%（同一数据的不同写法）；
    - 题量/人数的小整数求和：仅当回答明确出现"合计/共/一共"且各分量都在依据里；
    - 差值：仅当回答明确出现"相差/差距/百分点"这类比较语境。
    除此之外，回答里的每个数据声明都必须在依据里逐字出现（含 2% 四舍五入容差）。
    """
    rn = _claim_nums(reply)
    raw = _nums(obs_text) | _nums(mem_text) | _nums(user_text)
    known = _expand(raw)   # 只做 v / v*100 / v/100 的百分比等价换算
    base = []
    for x in raw:
        try:
            base.append(float(x))
        except ValueError:
            pass

    # 受控派生 1：题量/人数的小整数求和，仅在"合计"语境启用，分量必须都来自依据
    if re.search(r'合计|总共|一共|共计|累计', reply or ''):
        small = sorted({int(v) for v in base if 0 < v <= 20 and v == int(v)})[:12]
        sums = set()
        for i in range(len(small)):
            for j in range(i, len(small)):
                s2 = small[i] + small[j]
                if s2 <= 40:
                    sums.add(float(s2))
                for k in range(j, len(small)):
                    s3 = s2 + small[k]
                    if s3 <= 40:
                        sums.add(float(s3))
        known |= sums

    # 受控派生 2：差值，仅在"比较"语境启用，且只对依据中真实出现的数求差
    if re.search(r'相差|差距|差了|差值|个百分点|高于|低于|compare', reply or ''):
        b = sorted(set(base))
        for i in range(len(b)):
            for j in range(i + 1, len(b)):
                known.add(round(abs(b[j] - b[i]), 2))

    # 百分比阈值：低于 50%、超过 80% 这类判断不是数据声明（仅对 pct 生效）
    THRESHOLDS = {10.0, 20.0, 30.0, 40.0, 50.0, 60.0, 70.0, 75.0, 80.0, 90.0, 100.0}
    untraced = []
    for n, kind in rn:
        try:
            v = float(n)
        except ValueError:
            continue
        if kind == 'pct' and v in THRESHOLDS:
            continue
        # 允许四舍五入与百分比换算：2% 相对误差内视为同一数据
        if not any(abs(v - k) <= max(0.6, abs(k) * 0.02) for k in known):
            untraced.append(n)
    untraced = sorted(untraced)
    return {'ok': not untraced, 'untraced': untraced[:6],
            'checked_numbers': len(rn), 'traceable': len(rn) - len(untraced)}


# ---------------- 复合意图工作流 ----------------
# 「找学生 → 看学情 → 出方案 → 布置一天练习 → 同步家长」是文档 2.3 的完整闭环。
# 这类请求不再交给模型逐条猜工具，而是由 Agent 编排一条确定性多步链：
# 每步仍走原有工具注册表与权限/护栏/日志，结论由真实观测组装（数字不靠模型编）。
COMPOUND_CHAIN = ['find_student', 'get_student_diagnosis', 'get_student_memory',
                  'weakness_drill', 'build_learning_plan']


def _remember(conn, role, message, reply):
    """写下这一轮的长期记忆（按人存，换会话仍生效）。

    记忆写入失败绝不能影响本轮回答：memory.save_turn 内部已吞掉异常，这里再兜一层，
    保证"记不住"永远不会变成"答不了"。
    """
    try:
        memory.save_turn(conn, perms.ROLES[role]['uid'], role, message, reply)
    except Exception:
        pass


_NO_GROUNDING = {'ok': True, 'untraced': [], 'checked_numbers': 0, 'traceable': 0}


def _emit(on_event, etype, data):
    """流式事件回调：on_event 为 None 时静默（非流式路径）。回调抛异常不影响主流程。"""
    if not on_event:
        return
    try:
        on_event(etype, data)
    except Exception:
        pass


def _collect_stream(llm, messages, role, t0, on_event):
    """流式模式下收集一轮 LLM 输出：content 拼接成完整文本，tool_calls 原样透传。

    与 chat() 的差异只在"拿 out"这一步——执行工具、拼 messages、计数等后续逻辑
    完全复用。delta 一边收集一边推给前端，实现逐字渲染。
    """
    content, calls, used = [], [], 0
    for ev in llm.stream(messages, _tool_specs(role), role, deadline=t0 + REQUEST_TIMEOUT_SEC):
        t = ev.get('type')
        if t == 'delta':
            content.append(ev['text'])
            _emit(on_event, 'delta', {'text': ev['text']})
        elif t == 'tool_calls':
            calls = ev.get('calls') or []
        elif t == 'done':
            used = ev.get('tokens', 0)
    return ''.join(content), calls, used


def _payload(session_id, role, reply, trace, citations, tokens, t0, mem, *,
             provider='workflow', fallback=None, provider_chain=(), blocked=False,
             cost_blocked=False, grounding=None, evidence='', **extra):
    """统一响应体：四条返回路径共用一份模板。

    以前这段字面量复制了四份，加一个字段（比如 memory.long）要改四处，
    漏一处前端就少一个字段、而且不会有任何报错。extra 用于路径特有字段。
    """
    body = {
        'session_id': session_id, 'reply': reply, 'blocked': blocked,
        'citations': sorted(set(citations)),
        'trace': trace, 'steps': len([t for t in trace if t['type'] == 'tool']),
        'tokens': tokens, 'provider': provider, 'fallback': fallback,
        'latency_ms': int((time.time() - t0) * 1000),
        'memory': {'layers': mem['layers'], 'compressed': mem['compressed'],
                   'dropped': mem['dropped'], 'chars': mem['chars'],
                   'long': mem.get('long', 0)},
        'persona': PERSONAS[role]['label'],
        'provider_chain': list(provider_chain),
        'guard': {'tokens_left': guard_mod.GUARD.tokens_left(session_id),
                  'cost_blocked': cost_blocked},
        'prompt_version': PROMPT_VERSION,
        'grounding': dict(_NO_GROUNDING) if grounding is None else grounding,
        'evidence': evidence[:4000],
    }
    body.update(extra)
    return body


def _compound_run(conn, role, message, session_id, sid, t0, mem, approval_id=None, on_event=None):
    """识别到复合意图时执行工作流；返回完整响应体，不构成复合意图返回 None。"""
    if not perms.is_admin(role) and role not in ('teacher', 'tutor'):
        return None
    if not plan_mod.is_compound(message):
        return None
    try:
        target = plan_mod.resolve_student(conn, message, role)
        if not target:
            return None                  # 没解析出学生，交回普通 Agent 循环
        perms.check_data_scope(role, target)
    except perms.Denied as e:
        obs = {'error': e.code, 'message': e.message, 'rule': e.rule}
        reply = '%s。请改用学号，或指定本班/所带学生后重试。' % e.message
        payload = _payload(
            session_id, role, reply,
            [{'step': 1, 'type': 'tool', 'tool': 'find_student', 'args': {},
              'ok': False, 'obs': e.message, 'ms': 1}],
            [], 0, t0, mem,
            evidence=json.dumps(obs, ensure_ascii=False),
            workflow='compound_plan', plan=None)
        _emit(on_event, 'reply', payload)
        return payload

    cur = conn.cursor()
    cur.execute("SELECT name FROM profile WHERE student_id=?", (target,))
    row = cur.fetchone()
    name = row['name'] if row else target

    trace, obs_text, citations, tokens = [], '', [], 0
    chain = [
        ('find_student', {'query': name}),
        ('get_student_diagnosis', {'student_id': target}),
        ('get_student_memory', {'student_id': target}),
        ('weakness_drill', {'student_id': target}),
    ]
    for step, (name_tool, args) in enumerate(chain, 1):
        ts = int((time.time() - t0) * 1000)
        t_tool = time.time()
        try:
            guard_mod.GUARD.check(role, name_tool, args, session_id, dedupe=False)
            obs = _exec(conn, {'role': role, 'sid': sid, 'approval_id': approval_id}, name_tool, args)
        except perms.Denied as e:
            obs = {'error': e.code, 'message': e.message, 'rule': e.rule}
        _log_tool(conn, role, name_tool, args, obs, int((time.time() - t_tool) * 1000),
                  session_id, None if 'error' not in obs else obs.get('error'))
        tokens += est_tokens(json.dumps(obs, ensure_ascii=False))
        for w in (obs.get('weak', []) if isinstance(obs, dict) else []):
            citations += [e for e in w.get('evidence', [])]
        trace.append({'step': step, 'type': 'tool', 'tool': name_tool, 'args': args,
                      'ok': 'error' not in obs,
                      'obs': obs.get('text') or obs.get('message', ''), 'ms': ts})
        obs_text += ' ' + json.dumps(obs, ensure_ascii=False)
        _emit(on_event, 'tool', {'step': step, 'tool': name_tool, 'args': args,
                                 'ok': 'error' not in obs,
                                 'obs': obs.get('text') or obs.get('message', ''), 'ms': ts})

    plan_args = {'student_id': target}
    t_plan = time.time()
    # 写操作统一走审批：首次只出待审批单，批准并携单重试后才真正落库
    if not approval_id:
        tid = guard_mod.GUARD.open_ticket_db(conn, role, 'build_learning_plan', plan_args)
        _log_tool(conn, role, 'build_learning_plan', plan_args,
                  {'pending': True, 'approval_id': tid}, 1, session_id, None)
        trace.append({'step': len(chain) + 1, 'type': 'tool', 'tool': 'build_learning_plan',
                      'args': plan_args, 'ok': False, 'pending': True,
                      'obs': '待审批 %s' % tid, 'ms': int((time.time() - t0) * 1000)})
        _emit(on_event, 'tool', {'step': len(chain) + 1, 'tool': 'build_learning_plan',
                                 'args': plan_args, 'ok': False, 'pending': True,
                                 'obs': '待审批 %s' % tid, 'ms': int((time.time() - t0) * 1000)})
        pending_reply = ('学情、三层记忆与今天的练习已经分析完毕。生成并落库个性化学习方案属于写操作，'
                         '需要审批后才能执行。\n\n**审批单：`%s`**\n'
                         '请教师审批后重试本请求（前端会自动带上审批单号），即可生成完整方案并同步家长。' % tid)
        memory.append(conn, session_id, 'user', message)
        memory.append(conn, session_id, 'assistant', pending_reply,
                      tool_calls=[t['tool'] for t in trace if t['type'] == 'tool'])
        _remember(conn, role, message, pending_reply)
        payload = _payload(session_id, role, pending_reply, trace, citations, tokens, t0, mem,
                           evidence=obs_text, workflow='compound_plan_pending',
                           approval_pending=True, approval_id=tid, plan=None)
        _emit(on_event, 'reply', payload)
        return payload
    try:
        guard_mod.GUARD.check(role, 'build_learning_plan', plan_args, session_id, dedupe=False)
        guard_mod.GUARD.consume_db(conn, approval_id, role, 'build_learning_plan', plan_args)
        guard_mod.GUARD.dedupe(role, 'build_learning_plan', plan_args,
                                   identity=perms.ROLES[role]['uid'])
        built = plan_mod.build(conn, role, target, perms.ROLES[role]['name'], sid, commit=False)
    except perms.Denied as e:
        built = {'error': e.code, 'text': e.message, 'plan_id': None}
    _log_tool(conn, role, 'build_learning_plan', plan_args, built,
              int((time.time() - t_plan) * 1000), session_id, built.get('error'))
    step = len(chain) + 1
    trace.append({'step': step, 'type': 'tool', 'tool': 'build_learning_plan',
                  'args': {'student_id': target}, 'ok': 'error' not in built,
                  'obs': built.get('text', ''), 'ms': int((time.time() - t0) * 1000)})
    _emit(on_event, 'tool', {'step': step, 'tool': 'build_learning_plan',
                             'args': {'student_id': target}, 'ok': 'error' not in built,
                             'obs': built.get('text', ''), 'ms': int((time.time() - t0) * 1000)})
    obs_text += ' ' + json.dumps(built, ensure_ascii=False)
    tokens += est_tokens(built.get('text', ''))

    if 'error' in built:
        reply = '生成方案失败：%s' % built.get('text', built['error'])
    else:
        lines = [built['text'], '', '**方案 %s · %s**' % (built['plan_id'], built['title'])]
        for g in built['goals'][:4]:
            acts = '、'.join(a['type'] for a in g['actions'])
            lines.append('- **%s**：掌握度 %.0f%% → 目标 %.0f%%；行动：%s' % (
                g['kp'], g['current'] * 100, g['target'] * 100, acts))
        lines.append('')
        lines.append('**今天的练习**（%s，共 %d 题）已布置到学生主页。' % (
            built['daily']['date'], built['daily']['total_questions']))
        lines.append('**家长同步**：%s' % built['parent_sync']['note'])
        lines.append('')
        lines.append('到「学生主页」可查看完整学习情况与方案。')
        reply = '\n'.join(lines)

    ground = grounding_check(reply, obs_text, ' '.join(m.get('content') or '' for m in mem['messages']), message)
    try:
        guard_mod.GUARD.add_tokens(session_id, tokens)
        cost_blocked = False
    except perms.Denied:
        cost_blocked = True
    memory.append(conn, session_id, 'user', message)
    memory.append(conn, session_id, 'assistant', reply,
                  tool_calls=[t['tool'] for t in trace if t['type'] == 'tool'])
    _remember(conn, role, message, reply)
    payload = _payload(session_id, role, reply, trace, citations, tokens, t0, mem,
                       evidence=obs_text, grounding=ground, cost_blocked=cost_blocked,
                       workflow='compound_plan', plan=built if 'error' not in built else None)
    _emit(on_event, 'reply', payload)
    return payload


# ---------------- Agent 循环 ----------------
def run(conn, role, message, session_id=None, sid=None, approval_id=None,
        on_event=None, stream=False):
    """请求入口。工具日志走请求级暂存，收尾统一落库（模型调用期间不持写锁）。

    stream=True 时，on_event 会被依次回调 start/tool/delta/reply 事件，
    供上层转成 SSE 推给前端；非流式路径 on_event 恒为 None，行为与原先完全一致。
    """
    _TOOL_BUF.rows = []          # 线程局部，天然按请求隔离
    try:
        return _run(conn, role, message, session_id, sid, approval_id,
                    on_event=on_event, stream=stream)
    finally:
        flush_tool_log(conn)     # 先于返回执行：调用方拿到的响应已含本轮日志


def _run(conn, role, message, session_id=None, sid=None, approval_id=None,
         on_event=None, stream=False):
    # 所有权只绑操作者 uid + role；sid 是"正在查看的学生"，教师/辅导可以为空。
    uid = perms.ROLES[role]['uid']
    sid = sid or perms.ROLES[role].get('sid')
    session_id = session_id or ('SESS-' + uuid.uuid4().hex[:8])
    _sess = conn.execute("SELECT owner_uid, owner_role FROM agent_session WHERE id=?",
                         (session_id,)).fetchone()
    if _sess:
        if _sess['owner_uid'] != uid or _sess['owner_role'] != role:
            raise perms.Denied('E_DATA', '该会话不属于当前用户', 'data_scope: session_owner')
    else:
        conn.execute("INSERT OR IGNORE INTO agent_session"
                     "(id,owner_uid,owner_role,target_sid,created_at) VALUES(?,?,?,?,?)",
                     (session_id, uid, role, sid, time.strftime('%Y-%m-%d %H:%M:%S')))
        conn.commit()
    # 会话工具配额用尽时在入口直接 429，避免"工具被静默拒绝、请求仍 200"的降级假象
    guard_mod.GUARD.ensure_tool_budget(session_id)
    t0 = time.time()
    llm = LLM()
    persona = PERSONAS[role]
    mem = memory.build_context(conn, sid, session_id, uid=uid, role=role)
    _emit(on_event, 'start', {'session_id': session_id, 'persona': persona['label']})
    messages = [{'role': 'system', 'content': persona['system']}]
    # 跨会话长期记忆：单独一条 system，排在画像/情景之前（先"认识这个人"，再看本次数据）
    if mem.get('long_text'):
        messages.append({'role': 'system', 'content': mem['long_text']})
    if mem['messages'] and mem['messages'][0]['role'] == 'system':
        messages.append(mem['messages'][0])
    messages += mem['messages'][1:] if mem['messages'] and mem['messages'][0]['role'] == 'system' else mem['messages']
    messages.append({'role': 'user', 'content': message})

    trace, tokens, blocked, citations = [], 0, False, []
    final, obs_text = '', ''
    pending_approval = None
    mem_text = ' '.join(m.get('content') or '' for m in mem['messages'])
    ground = {'ok': True, 'untraced': [], 'checked_numbers': 0, 'traceable': 0}

    # 复合意图（找学生+学情+方案+布置/同步）走确定性多步工作流，轨迹里可见每一步
    wf = _compound_run(conn, role, message, session_id, sid, t0, mem, approval_id, on_event)
    if wf is not None:
        return wf

    # 外层最多两轮：正常一轮；若"没调工具且数字无法溯源"，加系统提示重试一次。
    # 工具上限按真实调用次数计：一轮 LLM 可能返回多个 tool_calls，不能再按轮数算。
    tool_calls_used = 0
    cost_blocked = False
    stopped = False
    for attempt in range(2):
        if stopped or tool_calls_used >= MAX_STEPS:
            break
        if attempt == 1:
            messages.append({'role': 'system',
                             'content': '上一次回答没有调用任何工具，且包含无法溯源的数字。'
                                        '请先调用工具获取真实数据，再回答；不得编造任何数值。'})
        for step in range(1, MAX_STEPS + 1):
            # 前置成本/时限闸：调用前就判断，避免预算耗尽后还继续烧模型
            if time.time() - t0 > REQUEST_TIMEOUT_SEC:
                final = '本次请求已超过总时限（%d 秒），为避免超支先停止。' % REQUEST_TIMEOUT_SEC
                trace.append({'type': 'final', 'degraded': True, 'reason': 'timeout',
                              'ms': int((time.time() - t0) * 1000)})
                stopped = True
                break
            if guard_mod.GUARD.tokens_left(session_id) <= 0:
                cost_blocked = True
                final = '本次会话 token 预算已用完，已停止模型调用。'
                trace.append({'type': 'final', 'degraded': True, 'reason': 'budget',
                              'ms': int((time.time() - t0) * 1000)})
                stopped = True
                break
            # 传总时限：单次调用与 429 退避都不得超过剩余预算，避免"150 秒"名存实亡
            if stream:
                content, calls, used = _collect_stream(llm, messages, role, t0, on_event)
                out = {'content': content, 'tool_calls': calls}
            else:
                out = llm.chat(messages, _tool_specs(role), role, deadline=t0 + REQUEST_TIMEOUT_SEC)
                used = out.get('tokens', 0)
            tokens += used
            try:
                guard_mod.GUARD.add_tokens(session_id, used)   # 调用后立即累计
            except perms.Denied:
                cost_blocked = True   # 本次已发生，下一步的前置闸会停下
            if out.get('tool_calls'):
                for c in out['tool_calls']:
                    if tool_calls_used >= MAX_STEPS:
                        break
                    tool_calls_used += 1
                    name, args = c['name'], c.get('args') or {}
                    # 保留模型原始 call id：真实 OpenAI 协议下 tool 消息要靠它关联
                    cid = c.get('id') or ('c%d_%d' % (step, tool_calls_used))
                    ts = int((time.time() - t0) * 1000)
                    t_tool = time.time()
                    try:
                        guard_mod.GUARD.check(role, name, args, session_id, dedupe=False)
                        obs = _exec(conn, {'role': role, 'sid': sid, 'approval_id': approval_id},
                                    name, args)
                    except perms.Denied as e:
                        obs = {'error': e.code, 'message': e.message, 'rule': e.rule}
                    # 写操作工具缺审批单时返回 approval_id：透传给前端，用户批准后带单重试
                    if isinstance(obs, dict) and obs.get('approval_id'):
                        pending_approval = obs['approval_id']
                    _log_tool(conn, role, name, args, obs, int((time.time() - t_tool) * 1000),
                              session_id, None if 'error' not in obs else obs.get('error'))
                    if obs.get('blocked'):
                        blocked = True
                    for w in (obs.get('weak', []) if isinstance(obs, dict) else []):
                        citations += [e for e in w.get('evidence', [])]
                    messages.append({'role': 'assistant', 'content': '',
                                     'tool_calls': [{'id': cid, 'type': 'function',
                                                     'function': {'name': name,
                                                                  'arguments': json.dumps(args, ensure_ascii=False)}}]})
                    messages.append({'role': 'tool', 'tool_call_id': cid,
                                     'content': json.dumps(obs, ensure_ascii=False)})
                    trace.append({'step': tool_calls_used, 'type': 'tool', 'tool': name, 'args': args,
                                  'ok': 'error' not in obs,
                                  'obs': obs.get('text') or obs.get('message', ''),
                                  'ms': ts})
                    obs_text += ' ' + json.dumps(obs, ensure_ascii=False)
                    _emit(on_event, 'tool', {'step': tool_calls_used, 'tool': name, 'args': args,
                                             'ok': 'error' not in obs,
                                             'obs': obs.get('text') or obs.get('message', ''),
                                             'ms': ts})
                if tool_calls_used >= MAX_STEPS:
                    break
            else:
                final = out.get('content') or ''
                trace.append({'step': tool_calls_used + 1, 'type': 'final',
                              'ms': int((time.time() - t0) * 1000)})
                break

        if tool_calls_used >= MAX_STEPS and not final:
            final = ('本次工具调用已达上限（%d 次），为避免超预算我先停在已有数据上。'
                     '请把问题缩小到具体知识点或学生后重试。' % MAX_STEPS)
            trace.append({'step': tool_calls_used + 1, 'type': 'final', 'degraded': True,
                          'ms': int((time.time() - t0) * 1000)})
        if stopped:
            break
        ground = grounding_check(final, obs_text, mem_text, message)
        if ground['ok'] or [t for t in trace if t['type'] == 'tool']:
            break

    # 成本已在每次模型调用后立即累计，此处不再做事后统计

    memory.append(conn, session_id, 'user', message)
    memory.append(conn, session_id, 'assistant', final,
                  tool_calls=[t['tool'] for t in trace if t['type'] == 'tool'])
    _remember(conn, role, message, final)

    payload = _payload(session_id, role, final, trace, citations, tokens, t0, mem,
                       provider=llm.provider, fallback=llm.fallback,
                       provider_chain=getattr(llm, 'chain', []),
                       blocked=blocked, cost_blocked=cost_blocked,
                       grounding=ground, evidence=obs_text,
                       approval_pending=bool(pending_approval), approval_id=pending_approval)
    _emit(on_event, 'reply', payload)
    return payload


# 请求级工具日志缓冲：线程局部，一个请求线程一份，互不干扰
_TOOL_BUF = threading.local()


def _log_tool(conn, role, tool, args, obs, duration_ms, session_id, error_code):
    """记录一次工具调用（暂存内存，请求收尾才落库，见 flush_tool_log）。

    为什么不当场 INSERT：SQLite 的写锁要等到 commit 才释放，而请求级事务一直开到
    响应结束。真实环境里模型单次调用 8~13 秒，等于整个调用期间都锁着库，第二个
    并发写请求会等满 busy_timeout 后报 `database is locked`（前端表现为发送失败）。
    暂存后模型调用期间完全不持锁，顺带把 N 次 I/O 合成一次 executemany。
    """
    buf = getattr(_TOOL_BUF, 'rows', None)
    if buf is None:
        buf = _TOOL_BUF.rows = []
    buf.append(('TC-' + uuid.uuid4().hex[:10], time.strftime('%Y-%m-%d %H:%M:%S'), role, tool,
                json.dumps(args, ensure_ascii=False)[:500], 0 if error_code else 1,
                duration_ms, 0, session_id, PROMPT_VERSION, error_code))


def flush_tool_log(conn):
    """把本轮暂存的工具日志一次性写库，返回写入条数。

    工具日志是黑匣子，不是业务数据：写失败绝不能连累本轮回答，因此这里吞异常，
    并且先把缓冲清空再写，避免一次失败让缓冲无限膨胀。
    """
    rows = getattr(_TOOL_BUF, 'rows', None)
    if not rows:
        return 0
    _TOOL_BUF.rows = []
    try:
        conn.executemany("""INSERT INTO tool_call_log
                            (id,ts,role,tool,args,ok,duration_ms,tokens,session_id,prompt_version,error_code)
                            VALUES(?,?,?,?,?,?,?,?,?,?,?)""", rows)
        return len(rows)
    except Exception:
        return 0
