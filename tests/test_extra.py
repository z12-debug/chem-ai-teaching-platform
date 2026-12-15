# -*- coding: utf-8 -*-
"""补充单元测试：OCR 题号识别 / CAT 选题 / 组卷随机性 / BKT 单调性。

纯函数测试，不依赖服务；接入 eval.py 轨 A，补上"看得见但测不到"的盲区。
"""
import os, sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import algo, ocr, service  # noqa: E402

PASS = FAIL = 0


def check(name, cond, detail=''):
    global PASS, FAIL
    if cond:
        PASS += 1
        print('  PASS  %s' % name)
    else:
        FAIL += 1
        print('  FAIL  %s  %s' % (name, detail))


def main():
    global PASS, FAIL
    qids = ['Q-1', 'Q-2', 'Q-3', 'Q-4', 'Q-5']

    # ---- 1) OCR 多种题号写法 ----
    check('OCR 1.A 写法', ocr.recognize_text('1.A 2.B 3.C', qids) ==
          {'Q-1': 'A', 'Q-2': 'B', 'Q-3': 'C'},
          str(ocr.recognize_text('1.A 2.B 3.C', qids)))
    check('OCR 第N题选X 写法', ocr.recognize_text('第2题选C 第4题选A', qids) ==
          {'Q-2': 'C', 'Q-4': 'A'},
          str(ocr.recognize_text('第2题选C 第4题选A', qids)))
    check('OCR 冒号写法', ocr.recognize_text('3: D 5: B', qids) ==
          {'Q-3': 'D', 'Q-5': 'B'}, str(ocr.recognize_text('3: D 5: B', qids)))
    check('OCR 连写答案串', ocr.recognize_text('ABCDA', qids) ==
          {'Q-1': 'A', 'Q-2': 'B', 'Q-3': 'C', 'Q-4': 'D', 'Q-5': 'A'},
          str(ocr.recognize_text('ABCDA', qids)))
    check('OCR 越界题号忽略', ocr.recognize_text('9.A 1.B', qids) == {'Q-1': 'B'},
          str(ocr.recognize_text('9.A 1.B', qids)))
    check('OCR 大小写归一', ocr.recognize_text('1.a', qids) == {'Q-1': 'A'})

    # ---- 2) CAT 选题：数量正确、不重复 ----
    pool = [{'id': 'Q%d' % i, 'difficulty': d, 'stem': 's', 'kp_id': 'KP-1'}
            for i, d in enumerate(['基础', '中档', '提高', '基础', '中档', '提高'], 1)]
    picked = algo.cat_plan(0.5, pool, 3)
    check('CAT 选 3 题且不重复', len(picked) == 3 and len({q['id'] for q in picked}) == 3,
          str([q['id'] for q in picked]))

    # ---- 3) 组卷随机性：5 次抽样至少出现 2 种题序（不是顺序取）----
    pool = [{'id': 'Q%02d' % i, 'difficulty': d, 'kp_id': 'KP-1', 'stem': 's', 'type': '选择'}
            for i in range(1, 31) for d in ['基础', '中档', '提高']][:30]
    seqs = set()
    for _ in range(5):
        seqs.add(tuple(q['id'] for q in service._pick_questions(pool, 8)))
    check('组卷题序随机（5 次抽样 ≥2 种顺序）', len(seqs) >= 2, 'seqs=%d' % len(seqs))

    # ---- 4) BKT 单调性：答对升、答错降 ----
    p = 0.5
    check('BKT 答对掌握度上升', algo.bkt_update(p, True) > p)
    check('BKT 答错掌握度下降', algo.bkt_update(p, False) < p)

    print('\n[汇总] 通过 %d 条 / 失败 %d 条 → %s' % (PASS, FAIL, 'PASS' if FAIL == 0 else 'FAIL'))
    return 0 if FAIL == 0 else 1


if __name__ == '__main__':
    sys.exit(main())
