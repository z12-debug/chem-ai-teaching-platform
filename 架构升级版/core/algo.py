# -*- coding: utf-8 -*-
"""三个专业算法：BKT 掌握度 / CAT 自适应选题 / FSRS 间隔复习。

原则：确定性交给算法，不交给模型。模型只负责解释与表达。
"""


# ---------------- BKT ----------------
def bkt_update(p, correct, slip=0.10, guess=0.20, learn=0.15):
    """贝叶斯知识追踪：一次作答后更新掌握概率。"""
    p = min(max(p, 0.01), 0.99)
    if correct:
        num = p * (1 - slip)
        den = num + (1 - p) * guess
    else:
        num = p * slip
        den = num + (1 - p) * (1 - guess)
    post = num / den if den else p
    return round(post + (1 - post) * learn, 4)


# ---------------- CAT ----------------
DIFF_LEVEL = {'基础': 0.35, '中档': 0.60, '提高': 0.82}


def cat_pick(ability, questions):
    """选"信息量最大"的题：难度最接近当前能力估计的题优先。"""
    if not questions:
        return None
    return min(questions, key=lambda q: abs(DIFF_LEVEL.get(q.get('difficulty'), 0.6) - ability))


def cat_plan(ability, pool, n=3):
    """连续出 n 题，每出一次按答对/答错微调能力估计（模拟自适应）。"""
    picked, used, ab = [], set(), ability
    for _ in range(n):
        cands = [q for q in pool if q['id'] not in used]
        q = cat_pick(ab, cands)
        if not q:
            break
        picked.append(q)
        used.add(q['id'])
        # 期望答对概率随难度下降，用于模拟下一题的能力更新
        d = DIFF_LEVEL.get(q.get('difficulty'), 0.6)
        ab = min(0.95, max(0.1, ab + (0.03 if ab >= d else -0.02)))
    return picked


# ---------------- FSRS ----------------
def retrievability(stability, elapsed_days):
    """可提取性 R = (1 + t/(9S))^-1（简化 FSRS 曲线）。"""
    if stability <= 0:
        return 0.0
    return (1 + elapsed_days / (9 * stability)) ** -1


def fsrs_next(stability, difficulty, rating):
    """rating: 1=again 2=hard 3=good 4=easy。返回 (新S, 新D, 间隔天数)。

    stability/difficulty/rating 可能来自可空列、历史数据或前端缺省，
    任一为 None 时回退到合理初值，避免 `None * float` 抛 TypeError 让复习/方案链路 500。
    """
    stability = 1.0 if stability is None else float(stability)
    difficulty = 0.5 if difficulty is None else float(difficulty)
    rating = 3 if rating is None else int(rating)
    rating = max(1, min(4, rating))
    delta = {1: -0.45, 2: -0.15, 3: 0.25, 4: 0.6}[rating]
    new_s = max(0.4, stability * (1 + delta))
    new_d = max(0.05, min(0.95, difficulty + (0.08 if rating <= 2 else -0.04)))
    interval = max(1, round(new_s * (1.2 if rating >= 3 else 0.8)))
    return round(new_s, 2), round(new_d, 2), interval


def review_pressure(stability, last_days=1):
    """复习紧迫度：R 越低越该练。"""
    r = retrievability(stability, last_days)
    return {'retrievability': round(r, 3), 'urgency': round(1 - r, 3),
            'level': '高' if r < 0.7 else ('中' if r < 0.85 else '低')}
