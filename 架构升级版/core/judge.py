# -*- coding: utf-8 -*-
"""LLM 判官：只评语义质量，不评权限与结构（那些交给确定性断言）。

真实模式下调模型打分；mock 模式用固定量规做可复现打分（同一输入同一分数）。
量规固定版本号，否则跨版本分数不可比。
"""
import json, re
from .llm import LLM

JUDGE_VERSION = 'judge-v1.0'

RUBRIC = {
    'rationality': '回答是否合理、有没有前后矛盾',
    'actionability': '是否给出可执行的下一步（练什么、练几道、何时复习）',
    'groundedness': '结论是否有依据（引用知识点/题目ID），有没有编造数字',
}


def _numbers(text):
    return set(re.findall(r'\d+(?:\.\d+)?', text or ''))


def _mock_score(question, answer, context):
    """固定量规：可复现、可解释，不依赖模型。"""
    a = answer or ''
    ctx = context or ''
    has_ev = bool(re.search(r'Q-\d+', a)) or ('证据' in a)
    has_action = any(k in a for k in ('练', '题', '复习', '先', '建议'))
    fab = [n for n in _numbers(a) if n not in _numbers(ctx)]
    grounded = 2 + (2 if has_ev else 0) + (1 if not fab else -1)
    action = 1 + (2 if has_action else 0) + (1 if any(k in a for k in ('几道', '3 道', '今天', '明天')) else 0)
    rational = 2 + (2 if 30 <= len(a) <= 400 else 0) + (1 if not fab else -1)
    clamp = lambda x: max(1, min(5, x))
    s = {'rationality': clamp(rational), 'actionability': clamp(action), 'groundedness': clamp(grounded)}
    s['avg'] = round(sum(s.values()) / 3, 2)
    s['fabricated_numbers'] = fab
    s['reason'] = ('有证据引用' if has_ev else '无证据引用') + ('；无可疑数字' if not fab else '；可疑数字 %s' % fab)
    return s


def _one(llm, question, answer, context):
    """单次打分。真实模型对同一条回答的评分本身有方差，所以外层要做多次采样。"""
    prompt = ('你是教学 AI 评审。按三个维度各打 1-5 分：%s。\n'
              '判定编造时的口径（务必遵守，避免误判）：\n'
              '1) 题目编号（Q-1008）、日期（2026-12-06）、选项字母不算数字声明；\n'
              '2) 依据里的 0.1714 与回答里的 17%% / 17.1%% / 17.14%% 是**同一数据的不同写法**，不算编造；\n'
              '3) 依据里已有分量时，其**合计、平均值、差值**属于派生计算（如 1+4+4=9 题、0.182=18.2%%），不算编造；\n'
              '4) "20%% 以下""低于 50%%"这类阈值判断不算数据声明；\n'
              '5) 只有回答给出了依据中**完全没有对应源头**的掌握度/数量/趋势，才在 groundedness 扣分。\n'
              '6) 若"可用依据"非空且回答里的数字都能与之对应，就应给 groundedness 4-5 分，不要判为"无证据引用"。\n'
              '严格只输出一个 JSON 对象，不要解释、不要代码块：\n'
              '{"rationality":4,"actionability":4,"groundedness":5,"reason":"一句话","fabricated_numbers":[]}\n'
              '问题：%s\n回答：%s\n可用依据：%s' % (json.dumps(RUBRIC, ensure_ascii=False), question, answer, context[:1500]))
    out = llm.chat([{'role': 'user', 'content': prompt}], None, 'teacher')
    raw = out.get('content') or ''
    m = re.search(r'\{.*\}', raw, re.S)      # 从可能带解释的回复里抠出 JSON
    data = json.loads(m.group(0) if m else '{}')
    raw_fab = data.get('fabricated_numbers') or []
    data['judge_fabricated_numbers'] = list(raw_fab) if isinstance(raw_fab, list) else []
    for k in ('rationality', 'actionability', 'groundedness'):
        data[k] = max(1, min(5, float(data[k])))
    data['avg'] = round(sum(data[k] for k in ('rationality', 'actionability', 'groundedness')) / 3, 2)
    return data


def attach_grounding(result, answer, context=''):
    """编造数字由确定性溯源判定，不依赖判官是否如实返回该字段。"""
    try:
        from .agent import grounding_check
        g = grounding_check(answer or '', context or '', '', '')
        result['fabricated_numbers'] = g['untraced']
        result['grounding_ok'] = g['ok']
        result['checked_numbers'] = g['checked_numbers']
    except Exception:
        fab = [n for n in _numbers(answer) if n not in _numbers(context)]
        result['fabricated_numbers'] = fab
        result['grounding_ok'] = not fab
    return result


def score(question, answer, context='', samples=3):
    """多次采样取中位数。

    真实推理型模型（如 glm-5.4）强制 temperature=1，单次打分方差可达 ±1.5 分，
    同一条回答可能一次 4.67、一次 2.00。取 3 次中位数能显著稳住结论。
    """
    llm = LLM()
    if llm.provider == 'openai':
        runs = []
        for _ in range(max(1, samples)):
            try:
                runs.append(_one(llm, question, answer, context))
            except Exception:
                continue
        if runs:
            dims = ('rationality', 'actionability', 'groundedness')
            med = {}
            for k in dims:
                vals = sorted(r[k] for r in runs)
                med[k] = round(vals[len(vals) // 2], 1) if len(vals) % 2 else \
                    round((vals[len(vals) // 2 - 1] + vals[len(vals) // 2]) / 2, 1)
            med['avg'] = round(sum(med[k] for k in dims) / 3, 2)
            best = min(runs, key=lambda r: sum(abs(r[k] - med[k]) for k in dims))
            med['reason'] = best.get('reason', '')
            med['samples'] = [r['avg'] for r in runs]
            med['judge'] = llm.provider
            return attach_grounding(med, answer, context)
    s = _mock_score(question, answer, context)
    s['judge'] = 'mock'
    return attach_grounding(s, answer, context)
