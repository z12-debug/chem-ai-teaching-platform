# -*- coding: utf-8 -*-
"""确定性种子数据：50 知识点 / 250 题 / 40 学生 / 1 套已批改试卷 / 复习队列。

随机种子固定，任何机器跑出来的数据完全一致 —— 便于回归与截图复现。
"""
import json, random
from datetime import date, timedelta
from . import db
from .qbank import Q_BANK

SEED = 20261206

KP_RAW = [
    ('必修一', ['物质的量', '摩尔质量', '气体摩尔体积', '物质的量浓度', '离子反应', '离子共存',
                '氧化还原反应', '电子转移与配平', '钠及其化合物', '铝及其化合物', '铁及其化合物',
                '氯及其化合物', '硫及其化合物', '氮及其化合物', '硅与无机非金属']),
    ('必修二', ['元素周期表', '元素周期律', '化学键', '化学反应与能量', '原电池初步',
                '化学反应速率', '化学平衡初步', '甲烷与烷烃', '乙烯与烯烃', '苯与芳香烃',
                '乙醇与醇类', '乙酸与羧酸', '基本营养物质', '资源综合利用']),
    ('选修四', ['化学反应速率影响因素', '化学平衡常数', '勒夏特列原理', '平衡图像分析',
                '弱电解质电离', '水的电离与pH', '盐类水解', '难溶电解质沉淀溶解平衡',
                '原电池原理', '电解池原理', '电化学计算', '金属腐蚀与防护']),
    ('选修五', ['有机物命名', '同分异构体', '卤代烃', '酚与芳香族化合物', '醛与酮',
                '酯与油脂', '有机合成路线']),
    ('实验', ['基本实验操作', '定量实验与误差分析']),
]

STEM_TPL = [
    '关于「%s」的判断，下列说法正确的是',
    '下列有关「%s」的描述中，错误的是',
    '在「%s」相关计算中，正确的结果是',
    '对「%s」的实验现象解释合理的是',
    '结合「%s」，下列推断成立的是',
]
DIFFS = ['基础', '中档', '提高']
# 填空题不能再用 A/B/C/D 当答案（判分是字符串比对，写字母等于永远判错）
FILL_ANS = ['2 mol', '1 mol', '0.5 mol', '22.4 L', '3 mol']
FILL_WRONG = '0 mol'
HERO_NAME = '张小明'

SURNAME = list('王李张刘陈杨黄赵周吴徐孙马朱胡林郭何高罗')
GIVEN = ['小明', '思远', '雨欣', '浩然', '子涵', '梦琪', '宇航', '佳怡', '天佑', '若曦',
         '博文', '欣怡', '俊杰', '语彤', '明轩', '诗涵', '嘉豪', '雅静', '子轩', '梦瑶']

HARD_KPS = {'KP-07', 'KP-08', 'KP-31', 'KP-33', 'KP-35', 'KP-39'}
ME = 'S-007'


def _kp_list():
    out, i = [], 1
    for chapter, names in KP_RAW:
        for n in names:
            out.append({'id': 'KP-%02d' % i, 'name': n, 'chapter': chapter})
            i += 1
    return out


def seed_all(conn=None, force=False):
    conn = conn or db.init_db()
    cur = conn.cursor()
    cur.execute("SELECT COUNT(*) c FROM knowledge_point")
    if cur.fetchone()['c'] > 0 and not force:
        return False

    if force:
        for t in ['answer_item', 'submission', 'paper', 'review_item', 'mastery',
                  'mastery_snapshot', 'profile', 'question', 'knowledge_point',
                  'session_msg', 'tool_call_log', 'approval', 'ocr_submission',
                  'learning_plan', 'agent_session']:
            cur.execute("DELETE FROM %s" % t)

    rnd = random.Random(SEED)
    kps = _kp_list()
    for k in kps:
        cur.execute("INSERT INTO knowledge_point(id,name,chapter) VALUES(?,?,?)",
                    (k['id'], k['name'], k['chapter']))
    kp_map = {k['id']: k for k in kps}

    # ---- 250 道题：每知识点 5 道真实选择题（题干 / 四个选项 / 正确答案均来自 qbank） ----
    qid = 1001
    questions = []
    for i in range(250):
        kp = kps[i % len(kps)]
        stem, opts, ans, diff = Q_BANK[kp['id']][i // len(kps)]
        q = {'id': 'Q-%d' % qid, 'kp': kp['id'], 'diff': diff, 'type': '选择',
             'stem': stem, 'options': opts, 'answer': ans}
        qid += 1
        questions.append(q)
        cur.execute("INSERT INTO question(id,stem,type,difficulty,kp_id,answer,options) "
                    "VALUES(?,?,?,?,?,?,?)",
                    (q['id'], q['stem'], q['type'], q['diff'], q['kp'], q['answer'],
                     json.dumps(opts, ensure_ascii=False)))

    # ---- 40 名学生 + 掌握度 ----
    # 姓与名都只有 20 个，直接用 i%20 拼会出现大量"王小明"重名（40 人只剩 21 个不同名），
    # find_student 撞 E_AMBIGUOUS、演示名单也不好看。这里按"姓周期 × 名偏移"生成并去重。
    students = []
    used_names = set()
    for i in range(40):
        si = i % len(SURNAME)
        gi = ((i // len(SURNAME)) * 11 + i) % len(GIVEN)
        name = SURNAME[si] + GIVEN[gi]
        bump = 0
        while (name in used_names or (name == HERO_NAME and i != 6)) and bump < len(GIVEN):
            gi = (gi + 1) % len(GIVEN)
            name = SURNAME[si] + GIVEN[gi]
            bump += 1
        used_names.add(name)
        ability = 0.45 + rnd.random() * 0.45
        students.append({'id': 'S-%03d' % (i + 1), 'name': name, 'ability': ability})
    students[6]['name'] = HERO_NAME   # S-007 = 原型主角

    today = date.today()
    yesterday = today - timedelta(days=1)
    # 每个学生一条不同的进步曲线（4 个历史点的相对偏移），让趋势图不再千篇一律地"涨 6 个点"
    TREND_SHAPES = [
        (-0.08, -0.05, -0.02, 0),    # 稳步提升
        (-0.05, -0.07, -0.03, 0),    # 有反复但总体向上
        (-0.02, -0.01, -0.01, 0),    # 基本持平
        (-0.11, -0.09, -0.03, 0),    # 前期进步快、后期放缓
        (-0.03, -0.06, -0.04, 0),    # 中段发力
        (-0.09, -0.02, -0.06, 0),    # 波动向上
    ]
    for si, s in enumerate(students):
        for idx, kp in enumerate(kps, start=1):
            noise = (rnd.random() - 0.5) * 0.42
            kp_off = ((idx * 7919) % 100) / 100 * 0.40 - 0.26
            v = s['ability'] + noise + kp_off
            if kp['id'] in HARD_KPS:
                v -= 0.10
            v = max(0.05, min(0.98, v))
            cur.execute("INSERT INTO mastery(student_id,kp_id,p_know,updated_at,source) VALUES(?,?,?,?,?)",
                        (s['id'], kp['id'], round(v, 4), yesterday.isoformat() + ' 21:00', 'algo'))
        weak = sorted(
            [{'kp_id': k['id'], 'name': k['name'], 'p': _get(cur, s['id'], k['id'])} for k in kps],
            key=lambda x: x['p'])[:3]
        shape = TREND_SHAPES[si % len(TREND_SHAPES)]
        trend = [round(max(0.05, min(0.98, _avg(cur, s['id']) + d)), 3) for d in shape]
        cur.execute("INSERT INTO profile(student_id,name,weak_kps,trend,updated_at) VALUES(?,?,?,?,?)",
                    (s['id'], s['name'], json.dumps(weak, ensure_ascii=False), json.dumps(trend), yesterday.isoformat() + ' 21:00'))
        # 历史掌握度快照：趋势图与家长报告只读这张表，不写就会"暂无趋势"。
        # 每人每知识点 4 个历史点，数值梯度与上面的 profile.trend 对齐，演示时曲线是真的。
        for step, offset in enumerate(shape):
            # 最后一点落在昨天（与上下文的 profile/mastery 时间口径一致），
            # 避免出现"今天的快照比真实批改还晚"的时间穿越。
            captured = (today - timedelta(days=(3 - step) * 7 + 1)).isoformat() + ' 21:00'
            for idx, kp in enumerate(kps, start=1):
                base = _get(cur, s['id'], kp['id'])
                cur.execute("INSERT INTO mastery_snapshot(id,student_id,kp_id,p_know,captured_at) "
                            "VALUES(?,?,?,?,?)",
                            ('MS-%s-%d-%s' % (s['id'], step, kp['id']),
                             s['id'], kp['id'],
                             round(max(0.05, min(0.98, base + offset)), 4), captured))

    # ---- 一套已组卷、已批改的试卷（覆盖主角的薄弱点，保证诊断有证据） ----
    me_weak = sorted(
        [{'id': k['id'], 'p': _get(cur, ME, k['id'])} for k in kps], key=lambda x: x['p'])[:4]
    paper_kps = [w['id'] for w in me_weak]
    me_weak3 = set(paper_kps[:3])
    picked = [q for q in questions if q['kp'] in paper_kps][:20]
    paper = {
        'id': 'P-2026-1206', 'title': '随堂检测 · ' + '、'.join(kp_map[k]['name'] for k in paper_kps),
        'kp_ids': paper_kps, 'question_ids': [q['id'] for q in picked],
        'creator': 'U-T01', 'class_id': 'C-01', 'created_at': today.isoformat() + ' 16:40',
    }
    cur.execute("INSERT INTO paper(id,title,kp_ids,question_ids,creator,class_id,created_at) VALUES(?,?,?,?,?,?,?)",
                (paper['id'], paper['title'], json.dumps(paper['kp_ids']), json.dumps(paper['question_ids']),
                 paper['creator'], paper['class_id'], paper['created_at']))

    ERR = ['概念理解', '计算失误', '审题偏差', '未作答']
    for si, s in enumerate(students):
        sub_id = 'SUB-%s' % s['id']
        cur.execute("INSERT INTO submission(id,paper_id,student_id,score,submitted_at,graded_at) VALUES(?,?,?,?,?,?)",
                    (sub_id, paper['id'], s['id'], 0, today.isoformat() + ' 17:00', today.isoformat() + ' 17:05'))
        correct = 0
        for qi, q in enumerate(picked):
            p = _get(cur, s['id'], q['kp'])
            hit = ((qi * 37 + si * 11) % 100) / 100 < p
            if s['id'] == ME and q['kp'] in me_weak3 and qi % 2 == 0:
                hit = False          # 主角在最薄弱的知识点上确实错得多，诊断才有证据
            if hit:
                correct += 1
            # raw 必须写"真答案/真错误答案"：否则重新批改（或老师复核）会按 A/B 与 ABCD 比对，
            # 把一份 80 分的卷子重算成 5 分，演示"交卷→批改"当场翻车。
            if hit:
                raw = q['answer']
            elif q['type'] == '填空':
                raw = FILL_WRONG
            else:
                raw = 'ABCD'[('ABCD'.index(q['answer']) + 1) % 4]
            cur.execute("INSERT INTO answer_item(id,submission_id,question_id,raw,is_correct,error_type) VALUES(?,?,?,?,?,?)",
                        ('AI-%s-%02d' % (s['id'], qi), sub_id, q['id'], raw,
                         1 if hit else 0, None if hit else ERR[(si + qi) % 4]))
        score = round(correct / len(picked) * 100)
        cur.execute("UPDATE submission SET score=? WHERE id=?", (score, sub_id))

    # ---- 复习队列：每人今天 3 个任务 ----
    for s in students:
        weak = sorted(
            [{'kp': k['id'], 'p': _get(cur, s['id'], k['id'])} for k in kps],
            key=lambda x: x['p'])[:3]
        for i, w in enumerate(weak):
            cur.execute(
                "INSERT INTO review_item(id,student_id,kp_id,question_id,due_date,stability,difficulty,reps,target_count,plan_version)"
                " VALUES(?,?,?,?,?,?,?,?,?,?)",
                ('RV-%s-%d' % (s['id'], i + 1), s['id'], w['kp'],
                 next((q['id'] for q in questions if q['kp'] == w['kp']), None),
                 today.isoformat(), round(2.1 + i * 1.3, 2), round(0.3 + i * 0.1, 2), i, 2 + i, 2))

    conn.commit()
    return True


def _get(cur, sid, kp_id):
    cur.execute("SELECT p_know FROM mastery WHERE student_id=? AND kp_id=?", (sid, kp_id))
    r = cur.fetchone()
    return r['p_know'] if r else 0.3


def _avg(cur, sid):
    cur.execute("SELECT AVG(p_know) a FROM mastery WHERE student_id=?", (sid,))
    return cur.fetchone()['a'] or 0.3
