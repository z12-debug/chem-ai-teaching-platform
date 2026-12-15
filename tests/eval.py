# -*- coding: utf-8 -*-
"""F4 双轨评测 + CI 门禁。

轨 A：确定性断言（权限 / 结构 / 数值）—— 跑 test_api.py 与 test_agent.py
轨 B：LLM 判官（语义质量）—— 对 5 条代表性回答打分

门禁：轨 A 全过 且 轨 B 均分 ≥ 3.5 且 无编造数字，才允许通过（退出码 0）。
用法：python tests/eval.py        # 评测并输出报告
      python tests/eval.py --gate # 仅返回门禁结果（CI 用）
"""
import atexit, json, os, socket, subprocess, sys, tempfile, time
from urllib import request, error

BASE = os.environ.get('CHEMAI_BASE', 'http://127.0.0.1:8100')
HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
OUT = os.path.join(HERE, 'eval_result.json')
GATE_JUDGE_AVG = 3.5

sys.path.insert(0, ROOT)
from core.judge import score as judge_score, JUDGE_VERSION  # noqa: E402


def call(path, method='GET', body=None, token=None):
    data = json.dumps(body).encode() if body is not None else None
    req = request.Request(BASE + path, data=data, method=method)
    req.add_header('Content-Type', 'application/json')
    if token:
        req.add_header('Authorization', 'Bearer ' + token)
    try:
        with request.urlopen(req, timeout=30) as r:
            return r.status, json.loads(r.read().decode())
    except error.HTTPError as e:
        try:
            return e.code, json.loads(e.read().decode())
        except Exception:
            return e.code, {}


def run_suite(script):
    p = subprocess.run([sys.executable, os.path.join(HERE, script)], capture_output=True, text=True)
    return p.returncode == 0, (p.stdout or '').strip().split('\n')[-2:]


def ensure_server():
    """未显式指定 CHEMAI_BASE 时自启临时服务（独立 DB + 8102），CI 一条命令即可跑门禁。"""
    global BASE
    if os.environ.get('CHEMAI_BASE'):
        return
    port = 8102
    probe = socket.socket()
    probe.settimeout(0.3)
    rc = probe.connect_ex(('127.0.0.1', port))
    probe.close()
    if rc == 0:
        raise RuntimeError('端口 %d 已被占用；请设置 CHEMAI_BASE 指向现有服务' % port)
    db_path = os.path.join(tempfile.mkdtemp(prefix='chemai-eval-'), 'eval.db')
    env = dict(os.environ, CHEMAI_PORT=str(port), CHEMAI_DB_PATH=db_path, CHEMAI_HOST='127.0.0.1',
               CHEMAI_ALLOW_ROLE_LOGIN='1', CHEMAI_LLM='mock',   # 门禁固定 mock：.env 真模型不得干扰用例
               CHEMAI_MOCK_STREAM_DELAY='0')                     # 流式用例免等待，加快门禁
    env.pop('CHEMAI_LLM_KEY', None); env.pop('CHEMAI_LLM_KEY2', None)
    proc = subprocess.Popen([sys.executable, os.path.join(ROOT, 'server.py')], env=env,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    atexit.register(lambda: proc.terminate() if proc.poll() is None else None)
    BASE = 'http://127.0.0.1:%d' % port
    os.environ['CHEMAI_BASE'] = BASE   # run_suite 的子进程继承此地址
    deadline = time.time() + 30
    while time.time() < deadline:
        try:
            request.urlopen(BASE + '/', timeout=1).read()
            print('[评测] 已自启临时服务 %s（独立数据库）' % BASE)
            return
        except Exception:
            if proc.poll() is not None:
                raise RuntimeError('临时评测服务启动失败，退出码 %s' % proc.returncode)
            time.sleep(0.2)
    raise RuntimeError('临时评测服务启动超时')


JUDGE_CASES = [
    ('student', '我哪里最薄弱？'),
    ('student', '今天该复习什么？'),
    ('student', '给我出 3 道变式'),
    ('teacher', '班级最薄弱的 3 个知识点是什么？'),
    ('parent', '我孩子最近怎么样？'),
]


def main():
    t0 = time.time()
    print('== ChemAI F4 双轨评测 ==\n[轨 A] 确定性断言')
    ensure_server()

    st, adm = call('/api/auth/login', 'POST', {'role': 'admin'})
    call('/api/guard/reset', 'POST', {}, adm.get('token'))

    ok_api, tail_api = run_suite('test_api.py')
    ok_agent, tail_agent = run_suite('test_agent.py')
    ok_plan, tail_plan = run_suite('test_plan.py')
    ok_sec, tail_sec = run_suite('test_security.py')
    ok_hard, tail_hard = run_suite('test_hardening.py')
    ok_hard2, tail_hard2 = run_suite('test_hardening2.py')
    ok_r2, tail_r2 = run_suite('test_regression2.py')
    ok_mem, tail_mem = run_suite('test_memory.py')
    ok_extra, tail_extra = run_suite('test_extra.py')
    ok_sse, tail_sse = run_suite('test_sse.py')
    for name, ok, tail in [('test_api.py', ok_api, tail_api), ('test_agent.py', ok_agent, tail_agent),
                           ('test_plan.py', ok_plan, tail_plan), ('test_security.py', ok_sec, tail_sec),
                           ('test_hardening.py', ok_hard, tail_hard),
                           ('test_hardening2.py', ok_hard2, tail_hard2),
                           ('test_regression2.py', ok_r2, tail_r2),
                           ('test_memory.py', ok_mem, tail_mem),
                           ('test_extra.py', ok_extra, tail_extra),
                           ('test_sse.py', ok_sse, tail_sse)]:
        print('  %-17s %s  %s' % (name, 'PASS' if ok else 'FAIL', tail[-1] if tail else ''))

    print('\n[轨 B] LLM 判官（%s）' % JUDGE_VERSION)
    st, b = call('/api/auth/login', 'POST', {'role': 'student'})
    st2, b2 = call('/api/auth/login', 'POST', {'role': 'teacher'})
    st3, b3 = call('/api/auth/login', 'POST', {'role': 'parent'})
    tokens = {'student': b.get('token'), 'teacher': b2.get('token'), 'parent': b3.get('token')}

    rows, total, fab_total, ground_fail = [], 0.0, 0, 0
    for role, q in JUDGE_CASES:
        st, d = call('/api/agent/chat', 'POST', {'message': q}, tokens[role])
        answer = d.get('reply', '')
        ctx = ' '.join(t.get('obs', '') for t in d.get('trace', []) if t.get('type') == 'tool')
        s = judge_score(q, answer, ctx)
        total += s['avg']
        fab_total += len(s.get('fabricated_numbers') or [])
        ground_fail += 0 if s.get('grounding_ok') else 1
        rows.append({'role': role, 'question': q, 'answer': answer[:120],
                     'score': s, 'tokens': d.get('tokens'), 'provider': d.get('provider')})
        print('  %-7s %-22s 均分 %.2f  %s' % (role, q[:20], s['avg'], s.get('reason', '')))

    judge_avg = round(total / len(JUDGE_CASES), 2)
    track_a_ok = ok_api and ok_agent and ok_plan and ok_sec and ok_hard and ok_hard2 and ok_r2 and ok_mem and ok_extra and ok_sse
    gate = track_a_ok and judge_avg >= GATE_JUDGE_AVG and fab_total == 0 and ground_fail == 0
    print('\n[汇总] 轨A=%s 轨B均分=%.2f（阈值 %.1f） 编造数字=%d 溯源失败=%d → 门禁 %s'
          % ('PASS' if track_a_ok else 'FAIL', judge_avg, GATE_JUDGE_AVG, fab_total,
             ground_fail, 'PASS' if gate else 'BLOCK'))

    result = {
        'at': time.strftime('%Y-%m-%d %H:%M:%S'),
        'duration_sec': round(time.time() - t0, 1),
        'track_a': {'api': ok_api, 'agent': ok_agent, 'plan': ok_plan,
                    'security': ok_sec, 'hardening': ok_hard, 'hardening2': ok_hard2,
                    'regression2': ok_r2, 'memory': ok_mem, 'extra': ok_extra, 'sse': ok_sse},
        'track_b': {'judge_version': JUDGE_VERSION, 'avg': judge_avg,
                    'threshold': GATE_JUDGE_AVG, 'fabricated_numbers': fab_total,
                    'grounding_fail': ground_fail, 'cases': rows},
        'gate': 'PASS' if gate else 'BLOCK',
    }
    with open(OUT, 'w', encoding='utf-8') as f:
        json.dump(result, f, ensure_ascii=False, indent=2)
    print('报告已写入 %s' % OUT)

    if '--gate' in sys.argv:
        print('CI 门禁：%s' % ('通过' if gate else '阻断'))
    return 0 if gate else 1


if __name__ == '__main__':
    sys.exit(main())
