# -*- coding: utf-8 -*-
"""F4 加固回归：token 密钥、审批单持久化、严格模式、429 退避、工具数口径。

自启独立临时服务（CHEMAI_TEST_PORT，默认 8103）+ 临时 DB，不污染 8100 数据。
用法：python tests/test_hardening.py
"""
import json, os, socket, subprocess, sys, tempfile, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib import request, error

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PORT = int(os.environ.get('CHEMAI_TEST_PORT', '8103'))
BASE = 'http://127.0.0.1:%d' % PORT
PASS = FAIL = 0


def check(name, cond, detail=''):
    global PASS, FAIL
    if cond:
        PASS += 1
        print('  PASS  %-22s %s' % (name, detail))
    else:
        FAIL += 1
        print('  FAIL  %-22s %s' % (name, detail))


def call(path, method='GET', body=None, token=None, confirm=None):
    data = json.dumps(body).encode() if body is not None else None
    req = request.Request(BASE + path, data=data, method=method)
    req.add_header('Content-Type', 'application/json')
    if token:
        req.add_header('Authorization', 'Bearer ' + token)
    if confirm:
        req.add_header('X-Confirm', confirm)
    try:
        with request.urlopen(req, timeout=20) as r:
            return r.status, json.loads(r.read().decode())
    except error.HTTPError as e:
        try:
            return e.code, json.loads(e.read().decode())
        except Exception:
            return e.code, {}


def start(db_path):
    # 端口被别人占着时，下方的探活会立刻成功、指向那个陌生服务，用例就全在测别人。
    # 先查一次端口，把"环境问题"和"代码问题"分开。
    _p = socket.socket(); _p.settimeout(0.3)
    _busy = _p.connect_ex(('127.0.0.1', PORT)) == 0
    _p.close()
    if _busy:
        raise RuntimeError('端口 %d 已被占用：本用例需自启独立服务，请先停掉占用进程，'
                           '或设 CHEMAI_TEST_PORT 换端口' % PORT)
    env = dict(os.environ, CHEMAI_PORT=str(PORT), CHEMAI_DB_PATH=db_path,
               CHEMAI_HOST='127.0.0.1', CHEMAI_ALLOW_ROLE_LOGIN='1', CHEMAI_LLM='mock')  # 固定 mock，.env 真模型不干扰
    env.pop('CHEMAI_LLM_KEY', None); env.pop('CHEMAI_LLM_KEY2', None)
    proc = subprocess.Popen([sys.executable, os.path.join(ROOT, 'server.py')], env=env,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(100):
        try:
            request.urlopen(BASE + '/', timeout=1).read()
            return proc
        except Exception:
            if proc.poll() is not None:
                raise RuntimeError('临时服务启动失败')
            time.sleep(0.2)
    proc.terminate()
    raise RuntimeError('临时服务启动超时')


def stop(proc):
    proc.terminate()
    try:
        proc.wait(timeout=8)
    except subprocess.TimeoutExpired:
        proc.kill()


def secret_probe(with_env=False):
    """在子进程里 import server 读取模块级 SECRET，避免主进程缓存污染。"""
    env = dict(os.environ)
    if with_env:
        env['CHEMAI_TOKEN_SECRET'] = 'fixed-secret-for-test'
    else:
        env.pop('CHEMAI_TOKEN_SECRET', None)
    code = ('import os,sys; sys.path.insert(0,os.getcwd()); '
            'from server import SECRET; print(SECRET.hex())')
    p = subprocess.run([sys.executable, '-c', code], cwd=ROOT, env=env,
                       capture_output=True, text=True, timeout=30)
    return p.stdout.strip()


def strict_probe():
    code = ('import os,sys; sys.path.insert(0,os.getcwd()); '
            "os.environ.update(CHEMAI_STRICT_LLM='1', CHEMAI_LLM='openai', "
            "CHEMAI_LLM_KEY='fake', CHEMAI_LLM_BASE='http://127.0.0.1:1'); "
            'from core.llm import LLM; from core import perms\n'
            'try:\n LLM().chat([{"role":"user","content":"hi"}],None,"student")\n'
            ' print("NO_ERROR")\nexcept perms.Denied as e:\n print(e.code)')
    p = subprocess.run([sys.executable, '-c', code], cwd=ROOT, capture_output=True,
                       text=True, timeout=60)
    return p.stdout.strip()


class _RateLimitHandler(BaseHTTPRequestHandler):
    hits = 0

    def do_POST(self):
        type(self).hits += 1
        if type(self).hits < 3:
            self.send_response(429)
            self.send_header('Content-Length', '0')
            self.end_headers()
            return
        body = json.dumps({'choices': [{'message': {'content': 'ok'}}],
                           'usage': {'total_tokens': 1}}).encode()
        self.send_response(200)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def retry_probe(fake_port):
    code = ('import os,sys; sys.path.insert(0,os.getcwd()); '
            "os.environ.update(CHEMAI_LLM='openai', CHEMAI_LLM_KEY='k', "
            "CHEMAI_STRICT_LLM='0', "
            "CHEMAI_LLM_BASE='http://127.0.0.1:%d'); " % fake_port +
            'from core.llm import LLM; print(LLM().chat('
            '[{"role":"user","content":"hi"}],None,"student")["content"])')
    p = subprocess.run([sys.executable, '-c', code], cwd=ROOT, capture_output=True,
                       text=True, timeout=60)
    return p.stdout.strip()


def main():
    print('== ChemAI F4 加固回归 ==')
    # H1 token 密钥
    s1, s2 = secret_probe(), secret_probe()
    sf1, sf2 = secret_probe(True), secret_probe(True)
    check('H1 密钥随机化', len(s1) >= 32 and s1 != s2, '未配置时每次启动不同')
    check('H1 密钥可配置', sf1 == sf2 and sf1 == 'fixed-secret-for-test'.encode().hex(),
          '配置后固定')

    db_path = os.path.join(tempfile.mkdtemp(prefix='chemai-hardening-'), 'test.db')
    proc = start(db_path)
    try:
        # H2 工具数双口径
        st, tb = call('/api/auth/login', 'POST', {'role': 'teacher'})
        tok = tb['token']
        st, meta = call('/api/meta/tools', token=tok)
        check('H2 工具数双口径',
              st == 200 and meta.get('api_tool_count') == 16 and meta.get('agent_tool_count') == 61,
              'st=%s api=%s agent=%s' % (st, meta.get('api_tool_count'), meta.get('agent_tool_count')))

        # H3 审批单重启恢复
        import sqlite3
        kp = sqlite3.connect(db_path).execute('SELECT id FROM knowledge_point LIMIT 1').fetchone()[0]
        body = {'kp_ids': [kp], 'n': 5}
        st, first = call('/api/papers', 'POST', body, tok)
        aid = first.get('error', {}).get('rule', '').split('approval_id=')[-1].strip()
        check('H3 申请审批单', st == 409 and aid.startswith('AP-'), aid)
        stop(proc)
        proc = start(db_path)                      # 重启，同一 DB
        st, tb = call('/api/auth/login', 'POST', {'role': 'teacher'})
        tok = tb['token']
        st, aps = call('/api/approvals', token=tok)
        restored = any(a['id'] == aid and a['status'] == 'pending' for a in aps.get('items', []))
        check('H3 重启后审批单仍在', restored, 'approval_id=%s' % aid)
        st2, _ = call('/api/approvals/%s/approve' % aid, 'POST', {}, tok)
        st3, done = call('/api/papers', 'POST', body, tok, confirm=aid)
        check('H3 审批后重放成功', st2 == 200 and st3 == 200,
              'st2=%s st3=%s paper=%s err=%s' %
              (st2, st3, done.get('id'), str(done.get('error'))[:120]))
    finally:
        stop(proc)

    # H4 严格模式不降级
    out = strict_probe()
    check('H4 严格模式不降级', out == 'E_LLM_UNAVAILABLE', out or '(无输出)')

    # H5 429 退避重试：假端点前两次 429，第三次 200
    srv = ThreadingHTTPServer(('127.0.0.1', 0), _RateLimitHandler)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        out = retry_probe(srv.server_address[1])
        check('H5 429 退避重试', out == 'ok' and _RateLimitHandler.hits == 3,
              'hits=%d reply=%s' % (_RateLimitHandler.hits, out))
    finally:
        srv.shutdown()
        srv.server_close()

    print('\n合计 %d/%d 通过' % (PASS, PASS + FAIL))
    return 0 if FAIL == 0 else 1


if __name__ == '__main__':
    sys.exit(main())
