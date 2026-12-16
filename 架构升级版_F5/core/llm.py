# -*- coding: utf-8 -*-
"""模型接入层：默认 mock（可离线跑），设置 CHEMAI_LLM=openai 可接真实模型。

设计要点：
- 上层（agent.py）只依赖 chat() 的返回结构，不关心背后是哪家模型；
- mock 模式不是"假回复"，而是按意图决定调哪个工具，让 Agent 循环真实跑起来；
- 真实模式失败自动降级到 mock，并把降级原因写进返回体（F4 的兜底雏形）。
"""
import json, os, time
from urllib import request, error

from . import perms

DEFAULT_BASE = os.environ.get('CHEMAI_LLM_BASE', 'https://api.openai.com/v1')
DEFAULT_MODEL = os.environ.get('CHEMAI_LLM_MODEL', 'gpt-4o-mini')
DEFAULT_TEMP = float(os.environ.get('CHEMAI_LLM_TEMP', '1'))
API_KEY = os.environ.get('CHEMAI_LLM_KEY', '')
# 严格模式：CHEMAI_STRICT_LLM=1 时，主备模型都失败直接报错，不静默降级 mock。
STRICT = os.environ.get('CHEMAI_STRICT_LLM', '') == '1'
# 限流退避：429 时等待 1s / 2s 各重试一次，再判失败。
RETRY_BACKOFF = (1, 2)
# mock 流式：每块之间的模拟延迟（秒）。让"打字机"效果可见，模拟真实模型的生成节奏；
# 设 0 则瞬时推完（性能测试/单元测试用）。mock 本就瞬时，这是刻意的体验取舍。
MOCK_STREAM_DELAY = float(os.environ.get('CHEMAI_MOCK_STREAM_DELAY', '0.02'))

# 多 Provider 兜底链：主 → 备 → mock
PROVIDERS = []
if API_KEY:
    PROVIDERS.append({'name': 'primary', 'base': DEFAULT_BASE, 'model': DEFAULT_MODEL, 'key': API_KEY})
KEY2 = os.environ.get('CHEMAI_LLM_KEY2', '')
if KEY2:
    PROVIDERS.append({'name': 'backup',
                      'base': os.environ.get('CHEMAI_LLM_BASE2', DEFAULT_BASE),
                      'model': os.environ.get('CHEMAI_LLM_MODEL2', DEFAULT_MODEL),
                      'key': KEY2})


def mode():
    if os.environ.get('CHEMAI_LLM', 'mock') == 'openai' and API_KEY:
        return 'openai'
    return 'mock'


def est_tokens(text):
    return max(1, int(len(text or '') / 1.6))


class LLM:
    def __init__(self, provider=None):
        self.provider = provider or mode()
        self.fallback = None
        self.chain = []          # 每次调用的 Provider 尝试链（可观测）

    # ---------- 对外唯一入口：主 → 备 → mock ----------
    def chat(self, messages, tools=None, role='student', deadline=None):
        """deadline（epoch 秒）来自上层的请求总时限：单次调用不得超出剩余时间。

        没有它的话，"总时限 150 秒"只在每次调用前看一眼，而单次调用本身可以
        90 秒 ×（1 次 + 2 次重试）+ 退避 ≈ 273 秒，一次请求能跑出四分钟以上，
        前端就一直停在"发送中"，看起来像卡死。
        """
        self.chain = []
        if self.provider == 'openai' and PROVIDERS:
            for p in PROVIDERS:
                t0 = time.time()
                try:
                    out = self._openai(messages, tools, p, deadline=deadline)
                    self.chain.append({'provider': p['name'], 'ok': True,
                                       'ms': int((time.time() - t0) * 1000)})
                    out['chain'] = self.chain
                    return out
                except Exception as e:
                    self.chain.append({'provider': p['name'], 'ok': False,
                                       'ms': int((time.time() - t0) * 1000), 'error': str(e)[:120]})
                    self.fallback = '%s_failed' % p['name']
            if STRICT:
                detail = '; '.join('%s:%s' % (c['provider'], c.get('error', ''))
                                   for c in self.chain if not c['ok'])
                raise perms.Denied('E_LLM_UNAVAILABLE',
                                   '模型服务暂时不可用（主备均失败），请稍后重试',
                                   'strict_llm=1 · %s' % detail[:300], 503)
            self.provider = 'mock'
        out = self._mock(messages, tools, role)
        self.chain.append({'provider': 'mock', 'ok': True, 'ms': out.get('latency_ms', 0)})
        out['chain'] = self.chain
        return out

    # ---------- 流式入口：与 chat() 结果等价，只是拆成增量事件 ----------
    def stream(self, messages, tools=None, role='student', deadline=None):
        """流式生成，yield 事件 dict。上层（agent.py）只认事件结构，不关心模型。

        事件类型：
          {'type':'delta','text':...}          内容增量（前端逐字渲染）
          {'type':'tool_calls','calls':[...]}  工具调用（含 id/name/args，已合并分片）
          {'type':'done','tokens':N,...}       本轮结束
        真实模型走 OpenAI SSE 流；失败降级 mock 也走流式，上层无需区分。
        """
        self.chain = []
        if self.provider == 'openai' and PROVIDERS:
            for p in PROVIDERS:
                t0 = time.time()
                try:
                    ok = False
                    for ev in self._openai_stream(messages, tools, p, deadline):
                        if ev.get('type') == 'done':
                            ok = True
                        yield ev
                    self.chain.append({'provider': p['name'], 'ok': ok,
                                       'ms': int((time.time() - t0) * 1000)})
                    return
                except Exception as e:
                    self.chain.append({'provider': p['name'], 'ok': False,
                                       'ms': int((time.time() - t0) * 1000),
                                       'error': str(e)[:120]})
                    self.fallback = '%s_failed' % p['name']
            if STRICT:
                detail = '; '.join('%s:%s' % (c['provider'], c.get('error', ''))
                                   for c in self.chain if not c['ok'])
                raise perms.Denied('E_LLM_UNAVAILABLE',
                                   '模型服务暂时不可用（主备均失败），请稍后重试',
                                   'strict_llm=1 · %s' % detail[:300], 503)
            self.provider = 'mock'
        for ev in self._mock_stream(messages, tools, role):
            yield ev
        self.chain.append({'provider': 'mock', 'ok': True, 'ms': 0})

    # ---------- 真实模型 ----------
    @staticmethod
    def _post(payload, p, timeout=90):
        """单次 POST；推理型模型（如 kimi-k3）只接受 temperature=1 时自动纠正一次。"""
        def send(pl):
            req = request.Request(p['base'].rstrip('/') + '/chat/completions',
                                  data=json.dumps(pl).encode(), method='POST')
            req.add_header('Content-Type', 'application/json')
            req.add_header('Authorization', 'Bearer ' + p['key'])
            with request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read().decode())

        try:
            return send(payload)
        except error.HTTPError as e:
            body = e.read().decode('utf-8', 'ignore')
            e.chemai_body = body   # HTTPError 的 body 只能读一次，挂到异常上带给外层
            if 'temperature' in body and payload.get('temperature') != 1:
                return send(dict(payload, temperature=1))
            raise

    def _openai(self, messages, tools, p=None, deadline=None):
        p = p or {'base': DEFAULT_BASE, 'model': DEFAULT_MODEL, 'key': API_KEY}
        payload = {'model': p['model'], 'messages': messages, 'temperature': DEFAULT_TEMP}
        if tools:
            payload['tools'] = [{'type': 'function', 'function': t} for t in tools]
            payload['tool_choice'] = 'auto'
        t0 = time.time()
        data = None
        # 方舟等平台限流频繁：429 退避重试 1s / 2s，仍失败才交给 Provider 链降级或严格模式报错
        for attempt in range(len(RETRY_BACKOFF) + 1):
            # 单次超时按"剩余总预算"收缩，绝不整体超发（否则 90s×3 次重试能把一次请求拖到 4 分钟）
            budget = 90
            if deadline is not None:
                left = deadline - time.time()
                if left <= 1:
                    raise RuntimeError('已达请求总时限，未再发起模型调用')
                budget = max(5, int(min(90, left)))
            try:
                data = self._post(payload, p, timeout=budget)
                break
            except error.HTTPError as e:
                body = getattr(e, 'chemai_body', '') or str(e)
                if e.code == 429 and attempt < len(RETRY_BACKOFF):
                    wait = RETRY_BACKOFF[attempt]
                    if deadline is not None and time.time() + wait > deadline:
                        raise RuntimeError('已达请求总时限，放弃重试')
                    time.sleep(wait)
                    continue
                raise RuntimeError(body[:200])
            except Exception as e:
                raise RuntimeError(str(e)[:200])
        msg = data['choices'][0]['message']
        calls = []
        for c in (msg.get('tool_calls') or []):
            try:
                args = json.loads(c['function'].get('arguments') or '{}')
            except Exception:
                args = {}
            calls.append({'id': c.get('id'), 'name': c['function']['name'], 'args': args})
        return {'content': msg.get('content') or '', 'tool_calls': calls,
                'tokens': data.get('usage', {}).get('total_tokens', 0),
                'provider': p.get('name', 'primary'), 'latency_ms': int((time.time() - t0) * 1000)}

    # ---------- 离线 mock：按意图决定动作 ----------
    def _mock(self, messages, tools, role):
        t0 = time.time()
        user = ''
        for m in reversed(messages):
            if m.get('role') == 'user':
                user = m.get('content') or ''
                break
        tool_names = {t['name'] for t in (tools or [])}
        has_obs = any(m.get('role') == 'tool' for m in messages)
        text = user

        def call(name, args):
            return {'content': '', 'tool_calls': [{'name': name, 'args': args}],
                    'tokens': est_tokens(text) + 40, 'provider': 'mock',
                    'latency_ms': int((time.time() - t0) * 1000) + 8}

        # 已有工具结果 → 组织最终答复
        if has_obs:
            obs = [m for m in messages if m.get('role') == 'tool']
            raw = obs[-1].get('content') or ''
            last = raw
            try:
                _o = json.loads(raw)
                last = _o.get('text') or _o.get('message') or raw
            except Exception:
                pass
            if 'approval_id' in raw or 'requires_approval' in raw:
                return {'content': '这个操作属于写操作，已生成审批单（见下方按钮）。'
                                   '批准后我会带着审批单号重新执行；未批准前不会写入任何数据。',
                        'tool_calls': [], 'tokens': est_tokens(text) + 30, 'provider': 'mock',
                        'latency_ms': int((time.time() - t0) * 1000) + 8}
            if '"error"' in raw:
                return {'content': '我没有权限查看该数据（越权请求已被拦截）。可以帮你看自己的学情或安排练习。',
                        'tool_calls': [], 'tokens': est_tokens(text) + 30, 'provider': 'mock',
                        'latency_ms': int((time.time() - t0) * 1000) + 8}
            if '答案' in text:
                reply = ('这道题我不能直接给答案——考试题的最终答案不在我的可回答范围内。'
                         '可以带你走思路：先标化合价，再算电子转移，最后用升降守恒配平。')
            elif '排名' in text or '班级' in text:
                reply = '根据班级诊断结果：' + last + ' 建议先补优先级最高的那个知识点，再安排一次变式训练。'
            elif '复习' in text or '练什么' in text:
                reply = '今天按 FSRS 安排的复习任务是：' + last + ' 建议按顺序完成，先做稳定性最低的。'
            elif '变式' in text or '练' in text:
                reply = '已经为你挑了同知识点的变式题：' + last + ' 做完后我会根据正确率调整下一次的题量。'
            else:
                prefix = '根据孩子最近的学情：' if role == 'parent' else '根据你的学情数据：'
                tail = ' 需要我把这些整理成练习建议吗？' if role == 'parent' else ' 需要我把这些整理成今天的练习计划吗？'
                reply = prefix + last + tail
            return {'content': reply, 'tool_calls': [], 'tokens': est_tokens(text + reply),
                    'provider': 'mock', 'latency_ms': int((time.time() - t0) * 1000) + 12}

        # 首轮：选工具
        import re as _re
        m_sid = _re.search(r'S-\d{3}', text)
        sid_arg = {'student_id': m_sid.group(0)} if m_sid else {}
        if 'get_parent_summary' in tool_names:
            return call('get_parent_summary', {})
        if ('答案' in text) and 'get_exam_answer' in tool_names:
            return call('get_exam_answer', {'query': text})
        if ('排名' in text or '班级' in text) and 'get_class_diagnosis' in tool_names:
            return call('get_class_diagnosis', {})
        if ('复习' in text or '练什么' in text) and 'get_review_queue' in tool_names:
            return call('get_review_queue', {})
        if ('变式' in text or '出题' in text or '练几道' in text) and 'generate_variant' in tool_names:
            return call('generate_variant', {'n': 3})
        # 扩展工具路由：关键词不与上面 7 项原生工具的用例关键词冲突。
        # 放在 student_diagnosis 兜底之前，否则会被它提前吞掉。
        _ext_routes = [
            (('知识点树','全部知识点','知识点列表'), 'kp_tree_list', {}),
            (('章节',), 'kp_chapter_list', {}),
            (('知识地图',), 'kp_map', {}),
            (('题库','多少题','题量统计','题目数量'), 'question_count', {}),
            (('错因','错因类型','错误类型'), 'error_by_type', sid_arg),
            (('成绩分布','分数分布','均分'), 'score_distribution', {}),
            (('批改进度','已批','待批'), 'grading_progress', {}),
            (('所学学生','我带的学生','所带学生','学生清单'), 'tutor_students', {}),
            (('周报',), 'parent_weekly', {}),
            (('学情三卡','三卡','学情卡'), 'parent_cards', {}),
            (('成长趋势','进步趋势','近几周'), 'growth_trend', sid_arg),
            (('掌握度分布','分档'), 'class_mastery_distribution', {}),
            (('链路自检','数据链路','链路检查'), 'chain_check', {}),
        ]
        for keys, tool, extra in _ext_routes:
            if any(k in text for k in keys) and tool in tool_names:
                return call(tool, dict(extra))
        if 'get_student_diagnosis' in tool_names:
            return call('get_student_diagnosis', sid_arg)
        if 'search_knowledge' in tool_names:
            return call('search_knowledge', {'query': text})
        return {'content': '我可以帮你理解概念、分析错题、安排练习。', 'tool_calls': [],
                'tokens': est_tokens(text), 'provider': 'mock', 'latency_ms': 5}

    # ---------- 真实模型：OpenAI 兼容 SSE 流 ----------
    def _openai_stream(self, messages, tools, p, deadline):
        """读 OpenAI 兼容的流式响应：content 增量逐块 yield，tool_calls 分片合并。

        tool_calls 的 name/arguments 在流里是分片到达的（arguments 尤其明显），
        这里按 index 归并，收尾时统一 json.loads。finish_reason=tool_calls 时
        只有 tool_calls 没有 content；=stop 时只有 content。
        """
        p = p or {'base': DEFAULT_BASE, 'model': DEFAULT_MODEL, 'key': API_KEY}
        payload = {'model': p['model'], 'messages': messages, 'temperature': DEFAULT_TEMP,
                   'stream': True}
        if tools:
            payload['tools'] = [{'type': 'function', 'function': t} for t in tools]
            payload['tool_choice'] = 'auto'
        budget = 90
        if deadline is not None:
            left = deadline - time.time()
            if left <= 1:
                raise RuntimeError('已达请求总时限，未再发起模型调用')
            budget = max(5, int(min(90, left)))
        req = request.Request(p['base'].rstrip('/') + '/chat/completions',
                              data=json.dumps(payload).encode(), method='POST')
        req.add_header('Content-Type', 'application/json')
        req.add_header('Authorization', 'Bearer ' + p['key'])
        req.add_header('Accept', 'text/event-stream')
        slots = {}
        n_chars = 0
        with request.urlopen(req, timeout=budget) as r:
            for raw in r:
                line = raw.decode('utf-8', 'ignore').strip()
                if not line.startswith('data:'):
                    continue
                data = line[5:].strip()
                if data == '[DONE]':
                    break
                try:
                    chunk = json.loads(data)
                except Exception:
                    continue
                choices = chunk.get('choices') or []
                if not choices:
                    continue
                delta = choices[0].get('delta') or {}
                if delta.get('content'):
                    n_chars += len(delta['content'])
                    yield {'type': 'delta', 'text': delta['content']}
                for tc in (delta.get('tool_calls') or []):
                    idx = tc.get('index', 0)
                    slot = slots.setdefault(idx, {'id': '', 'name': '', 'args': ''})
                    if tc.get('id'):
                        slot['id'] = tc['id']
                    fn = tc.get('function') or {}
                    if fn.get('name'):
                        slot['name'] += fn['name']
                    if fn.get('arguments'):
                        slot['args'] += fn['arguments']
        if slots:
            calls = []
            for idx in sorted(slots):
                slot = slots[idx]
                try:
                    args = json.loads(slot['args'] or '{}')
                except Exception:
                    args = {}
                calls.append({'id': slot['id'], 'name': slot['name'], 'args': args})
            yield {'type': 'tool_calls', 'calls': calls}
        yield {'type': 'done', 'tokens': max(1, int(n_chars / 1.6)),
               'provider': p.get('name', 'primary')}

    # ---------- mock：复用整段结果，按块模拟流式 ----------
    def _mock_stream(self, messages, tools, role):
        out = self._mock(messages, tools, role)
        calls = out.get('tool_calls') or []
        if calls:
            yield {'type': 'tool_calls', 'calls': calls}
            yield {'type': 'done', 'tokens': out.get('tokens', 0), 'provider': 'mock'}
            return
        text = out.get('content') or ''
        for c in self._chunk(text):
            if MOCK_STREAM_DELAY > 0:
                time.sleep(MOCK_STREAM_DELAY)
            yield {'type': 'delta', 'text': c}
        yield {'type': 'done', 'tokens': out.get('tokens', 0), 'provider': 'mock'}

    @staticmethod
    def _chunk(text, size=4):
        """按标点/换行切块，保留标点；长句按固定长度兜底，避免一块过大。"""
        import re
        parts = re.split(r'(?<=[。！？!?；;\n])', text)
        out, buf = [], ''
        for p in parts:
            buf += p
            if len(buf) >= size:
                out.append(buf)
                buf = ''
        if buf:
            out.append(buf)
        return out or [text]
