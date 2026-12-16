# -*- coding: utf-8 -*-
"""OCR 上传试卷作答识别（文档「项目二 · 2.3」9 步闭环第 3-4 步）。

zero-dependency 约束下不引入图像识别库：
- 文本作答：规则式识别题号与选项（1.A / 第2题选B / 3: C 等多种写法）；
- 图片作答：接收 base64 图片，记录来源与字节数，识别结果由调用方以
  `answers_override` 提供（模拟人工校对或外部 OCR 服务回写），保证接口可验证。

识别结果统一为 {题目ID: 答案}，再交给 service.submit + service.grade，
与在线作答走同一条批改/BKT/复习队列链路，数据不断层。
"""
import json, re, time, uuid

from . import perms, service


def _now():
    return time.strftime('%Y-%m-%d %H:%M:%S')


def recognize_text(text, qids):
    """从自由文本里抽取 {题号: 答案}。题号按试卷题目顺序 1..n 映射。

    支持写法：1.A / 2、B / 第3题选C / 4:D / (5) A / 6．A
    答案只取 A-D（选择题）或一个汉字/数字（填空题按原样保留）。
    """
    text = (text or '').strip()
    found = {}
    patterns = [
        r'第\s*(\d+)\s*题\s*(?:选|答案[是为]?|填)?\s*[:：.、]?\s*([A-Da-d])',
        r'[（(]?\s*(\d+)\s*[）).、:：]\s*([A-Da-d])\b',
        r'\b(\d+)\s*[、.,：:]\s*([A-Da-d])\b',
    ]
    for pat in patterns:
        for m in re.finditer(pat, text):
            idx = int(m.group(1))
            if 1 <= idx <= len(qids):
                found[qids[idx - 1]] = m.group(2).upper()
    # 纯答案串：如 "ABCDABCD..."，按顺序逐题取
    if not found:
        letters = re.findall(r'[A-Da-d]', text.replace(' ', ''))
        if len(letters) >= len(qids):
            for i, qid in enumerate(qids):
                found[qid] = letters[i].upper()
    return found


def upload(conn, student_id, paper_id, text=None, image_b64=None, answers_override=None):
    """上传作答并记录识别结果，不落 submission（需显式提交）。"""
    cur = conn.cursor()
    r = cur.execute("SELECT question_ids FROM paper WHERE id=?", (paper_id,)).fetchone()
    if not r:
        raise perms.Denied('E_NOT_FOUND', '试卷不存在：%s' % paper_id, 'paper not found', 404)
    qids = json.loads(r['question_ids'])

    source = 'image' if image_b64 else 'text'
    raw = text or ''
    if image_b64:
        # 不解码图片内容，仅记录来源与大小；识别结果由外部回写或人工校对
        raw = '[图片上传 · %d 字节 base64]' % len(image_b64)
        rec = dict(answers_override or {})
    else:
        rec = recognize_text(text, qids)
        if answers_override:
            rec.update(answers_override)

    # 过滤到本卷题目，统计未匹配数
    rec = {k: v for k, v in rec.items() if k in qids}
    unmatched = len(qids) - len(rec)
    confidence = round(len(rec) / len(qids), 3) if qids else 0

    oid = 'OCR-' + uuid.uuid4().hex[:10]
    cur.execute("""INSERT INTO ocr_submission
                   (id,student_id,paper_id,source,raw_text,recognized,confidence,unmatched,submission_id,created_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?)""",
                (oid, student_id, paper_id, source, raw[:2000], json.dumps(rec, ensure_ascii=False),
                 confidence, unmatched, None, _now()))
    conn.commit()   # 上传记录是独立写、无后续写；commit 与请求级 finish 幂等
    return {'ocr_id': oid, 'paper_id': paper_id, 'student_id': student_id, 'source': source,
            'total': len(qids), 'recognized': len(rec), 'unmatched': unmatched,
            'confidence': confidence, 'answers': rec,
            'next': 'POST /api/ocr/%s/submit' % oid}


def submit_and_grade(conn, ocr_id, confirm=False, role=None, sid=None):
    """把识别结果提交为正式作答并批改（需确认门）。

    整个链路共用一个事务：submit / grade / 回填 OCR 状态要么全部成功，
    要么全部回滚，避免留下"有正式作答但 OCR 未标记"的脏数据导致重试重复计分。
    """
    if not confirm:
        raise perms.Denied('E_CONFIRM', 'OCR 作答提交需二次确认', 'requires_confirm=true', 409)
    cur = conn.cursor()
    r = cur.execute("SELECT * FROM ocr_submission WHERE id=?", (ocr_id,)).fetchone()
    if not r:
        raise perms.Denied('E_NOT_FOUND', 'OCR 记录不存在：%s' % ocr_id, 'ocr not found', 404)
    r = dict(r)
    if role:
        perms.check_data_scope(role, r['student_id'])
    if role in ('student', 'parent') and r['student_id'] != sid:
        raise perms.Denied('E_DATA', '只能提交自己的上传记录', 'data_scope: self_only')
    if r['submission_id']:
        raise perms.Denied('E_STATE', '该 OCR 记录已提交，避免重复计分', 'idempotent', 409)
    rec = json.loads(r['recognized'])
    if not rec:
        raise perms.Denied('E_NO_DATA', '没有识别到任何作答，无法提交', 'recognized empty', 400)

    answers = [{'question_id': qid, 'raw': ans} for qid, ans in rec.items()]
    try:
        sub = service.submit(conn, r['paper_id'], r['student_id'], answers, commit=False)
        sub_id = sub['submission_id']
        graded = service.grade(conn, sub_id, commit=False)
        cur.execute("UPDATE ocr_submission SET submission_id=? WHERE id=?", (sub_id, ocr_id))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return {'ocr_id': ocr_id, 'submission_id': sub_id, 'score': graded['score'],
            'correct': graded['correct'], 'total': graded['total'],
            'mastery_updated_kps': graded['mastery_updated_kps'], 'review_rebuilt': True,
            'text': 'OCR 识别 %d 题，提交批改后得分 %d' % (len(rec), graded['score'])}


def get(conn, ocr_id, role, sid):
    cur = conn.cursor()
    r = cur.execute("SELECT * FROM ocr_submission WHERE id=?", (ocr_id,)).fetchone()
    if not r:
        raise perms.Denied('E_NOT_FOUND', 'OCR 记录不存在', 'ocr not found', 404)
    r = dict(r)
    if role in ('student', 'parent') and r['student_id'] != sid:
        raise perms.Denied('E_DATA', '只能查看自己的上传记录', 'data_scope: self_only')
    r['recognized'] = json.loads(r['recognized'])
    return r


def list_mine(conn, student_id):
    cur = conn.cursor()
    rows = cur.execute("SELECT id,paper_id,source,confidence,unmatched,submission_id,created_at "
                       "FROM ocr_submission WHERE student_id=? ORDER BY created_at DESC LIMIT 20",
                       (student_id,)).fetchall()
    return {'items': [dict(r) for r in rows]}
