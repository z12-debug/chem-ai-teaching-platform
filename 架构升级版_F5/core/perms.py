# -*- coding: utf-8 -*-
"""权限声明与判定：默认拒绝 → 显式授权 → 数据范围 → 确认门。

这一层是整个 MVP 的核心。前端菜单只是体验，真正的边界在这里。
"""
from typing import Optional
import hashlib
import hmac
import os

PBKDF2_ITERS = 120000


def hash_password(pwd, salt=None, iters=PBKDF2_ITERS):
    """生成 pbkdf2_sha256$轮数$盐$摘要 形式的凭证串（换口令时用这个函数重算）。"""
    salt = salt or os.urandom(16).hex()
    dk = hashlib.pbkdf2_hmac('sha256', str(pwd).encode('utf-8'), bytes.fromhex(salt), iters)
    return 'pbkdf2_sha256$%d$%s$%s' % (iters, salt, dk.hex())


def verify_password(pwd, stored):
    """常量时间校验；兼容早期明文条目（便于平滑迁移）。"""
    stored = str(stored or '')
    parts = stored.split('$')
    if len(parts) != 4 or parts[0] != 'pbkdf2_sha256':
        return hmac.compare_digest(str(pwd or ''), stored)
    try:
        iters, salt, expect = int(parts[1]), parts[2], parts[3]
        dk = hashlib.pbkdf2_hmac('sha256', str(pwd or '').encode('utf-8'), bytes.fromhex(salt), iters)
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(dk.hex(), expect)

ROLES = {
    'admin':   {'name': '系统管理员', 'label': '管理员', 'uid': 'U-ADM', 'class_id': 'C-01', 'org': '平台运维 · 全量权限'},
    'teacher': {'name': '王丽华', 'label': '老师', 'uid': 'U-T01', 'class_id': 'C-01', 'org': '高三 2 班 · 化学'},
    'tutor':   {'name': '李强',   'label': '辅导老师', 'uid': 'U-TT1', 'class_id': 'C-01', 'org': '课后辅导 · 带 6 名学生'},
    'student': {'name': '张小明', 'label': '学生', 'uid': 'U-S007', 'sid': 'S-007', 'class_id': 'C-01', 'org': '高三 2 班'},
    'parent':  {'name': '张女士', 'label': '家长', 'uid': 'U-P01', 'sid': 'S-007', 'org': '张小明的母亲'},
}

# 演示账号：账号 -> (角色, 密码)。仅用于登录页表单；自动化用例仍用 role 直登，不受影响。
# 演示账号：账号 -> (角色, 口令哈希)。口令统一为 123456，但库里只存 pbkdf2 摘要，
# 交付包被人翻到也拿不到明文；换口令用 hash_password('新口令') 覆盖对应字段即可。
# 自动化用例仍用 role 直登（ALLOW_ROLE_LOGIN），不走这里。
ACCOUNTS = {
    'admin':   {'role': 'admin',   'password': 'pbkdf2_sha256$120000$77ac9fc3d69e230636bd24e836b3acaf$a88e732cb0a93c482c68597f92ea598b367ce8341b483b92658847d7aae492e3'},
    'teacher': {'role': 'teacher', 'password': 'pbkdf2_sha256$120000$521502db052071564060385f029aebf0$d913c5a4f3556073bc8d0952141c175227ac418e7a58b7f286e1276795989e57'},
    'tutor':   {'role': 'tutor',   'password': 'pbkdf2_sha256$120000$37ae0e1ea2631c7893eb4c69f34bad40$a930f26f59b317753c02aef0c23ad8251977b0247c15bed731636550b707a051'},
    'student': {'role': 'student', 'password': 'pbkdf2_sha256$120000$ef860ccbef2d19721741e80c81b7fbae$0c9858d6912e71351ab97bf7ea1f1b7ec7fe3966db75f5831b59850831ec9ba1'},
    'parent':  {'role': 'parent',  'password': 'pbkdf2_sha256$120000$df46fdf6eca3c6d405a46f9df6bb1b40$989a4150ff4c3c176aae82e9043658e072a44d9556d8e795bf44f1e1b8b98cd2'},
}

# 管理员独占的导航入口。前端据此隐藏，后端在对应接口上强制校验，双重约束。
ADMIN_TABS = ('chain', 'ops', 'test')


def is_admin(role):
    return role == 'admin'


def require_admin(role):
    """系统级入口统一鉴权：非管理员一律 403，前端隐藏不算数。"""
    if not is_admin(role):
        label = ROLES.get(role, {}).get('label', role or '未登录')
        raise Denied('E_SCOPE', '当前角色（%s）无权访问管理员功能' % label,
                     'scope=[admin]', 401 if not role else 403)

# 16 项工具：scope=可用角色；system=系统独占；confirm=需确认门；data_scope=数据可见范围
TOOLS = [
    {'id': 'kp_tree',           'name': '查看知识点树',   'scope': ['teacher','tutor','student'], 'data_scope': '全量/只读'},
    {'id': 'question_search',   'name': '按知识点查题',   'scope': ['teacher'], 'data_scope': '全量（含答案）'},
    {'id': 'paper_generate',    'name': '组卷',           'scope': ['teacher'], 'confirm': True, 'data_scope': '本班'},
    {'id': 'paper_view',        'name': '查看试卷',       'scope': ['teacher','student'], 'data_scope': '学生版剥离答案',
     'redact': {'student': [('questions', 'answer')]}},
    {'id': 'submission_submit', 'name': '提交作答',       'scope': ['student'], 'data_scope': '仅自己'},
    {'id': 'grade_submission',  'name': '判卷 / 改分',    'scope': ['teacher'], 'confirm': True, 'data_scope': '本班'},
    {'id': 'error_diagnose',    'name': '错因归类',       'scope': ['teacher','tutor'], 'data_scope': '本班 / 所带学生'},
    {'id': 'mastery_update',    'name': '更新掌握度',     'scope': [], 'system': True, 'data_scope': '算法独占写入'},
    {'id': 'class_diagnosis',   'name': '班级诊断',       'scope': ['teacher'], 'data_scope': '仅本班'},
    {'id': 'student_diagnosis', 'name': '个人诊断',       'scope': ['teacher','tutor','student','parent'], 'data_scope': '按角色限定',
     'redact': {'parent': ['wrongs', 'raw_answers', 'rank']}},
    {'id': 'variant_generate',  'name': '生成变式题',     'scope': ['teacher','tutor','student'], 'data_scope': '按知识点'},
    {'id': 'review_queue',      'name': '复习队列',       'scope': ['student','tutor'], 'data_scope': '仅自己 / 所带学生'},
    {'id': 'report_parent',     'name': '家长学情卡',     'scope': ['parent','teacher'], 'data_scope': '仅自己孩子 / 本班'},
    {'id': 'agent_chat',        'name': 'AI 助教对话',    'scope': ['teacher','tutor','student','parent'], 'data_scope': '按角色（家长仅聚合工具）'},
    {'id': 'rank_view',         'name': '班级排名',       'scope': ['teacher'], 'data_scope': '仅本班（辅导/学生/家长不可见）'},
    {'id': 'replan_day',        'name': '局部重排（某一天）', 'scope': ['teacher','tutor','student'], 'confirm': True, 'data_scope': '仅当天 · 生成新版本'},
]
TOOL_MAP = {t['id']: t for t in TOOLS}

# 辅导老师所带的 6 名学生（教务指派）
TUTOR_STUDENTS = ['S-001','S-002','S-003','S-004','S-005','S-006']
CLASS_STUDENTS = ['S-%03d' % i for i in range(1, 41)]


class Denied(Exception):
    def __init__(self, code, message, rule='', status=403):
        super().__init__(message)
        self.code = code
        self.message = message
        self.rule = rule
        self.status = status

    def payload(self):
        return {'error': {'code': self.code, 'message': self.message, 'rule': self.rule}}


def can_use_tool(role: str, tool_id: str) -> bool:
    """统一工具可用性判定；管理员拥有全部非系统工具，系统工具仍独占。"""
    t = TOOL_MAP.get(tool_id)
    if not t or t.get('system'):
        return False
    return is_admin(role) or role in t['scope']


def check_tool(role: str, tool_id: str):
    """工具级权限：默认拒绝。"""
    t = TOOL_MAP.get(tool_id)
    if not t:
        raise Denied('E_UNKNOWN_TOOL', '未知工具 %s' % tool_id, 'tool not registered', 404)
    if t.get('system'):
        raise Denied('E_SYS', '「%s」由系统算法独占写入，任何角色不可手动执行' % t['name'],
                     'mastery_update 无任何角色授权')
    if not can_use_tool(role, tool_id):
        names = '/'.join(ROLES[r]['label'] for r in t['scope']) or '无'
        raise Denied('E_SCOPE', '当前角色（%s）无权调用「%s」' % (ROLES[role]['label'], t['name']),
                     'scope=[%s]' % names)
    return t


def check_data_scope(role: str, target_sid: Optional[str]):
    """数据范围：同一个接口，四种可见范围。

    target_sid 为 None 的语义必须按角色区分：教师/管理员看的是班级聚合，允许为空；
    学生/家长/辅导一旦为空就等于"跳过范围校验"（实测辅导 GET 复习队列无 sid 返回 200 空队列），
    所以对这三角色直接按参数缺失拒绝。
    """
    if is_admin(role):
        return
    if target_sid is None:
        if role == 'teacher':
            return
        raise Denied('E_PARAM', '请指定学生：当前角色不能省略学生范围',
                     'data_scope: student_id required for role=%s' % role, 400)
    if role == 'teacher':
        if target_sid not in CLASS_STUDENTS:
            raise Denied('E_DATA', '该学生不在你所带的班级内', 'data_scope: class_of_caller')
    elif role == 'tutor':
        if target_sid not in TUTOR_STUDENTS:
            raise Denied('E_DATA', '辅导老师仅可见所带 6 名学生，无权查看其他学生', 'data_scope: assigned_students_only')
    elif role == 'student':
        if target_sid != ROLES['student']['sid']:
            raise Denied('E_DATA', '学生只能查看自己的数据', 'data_scope: self_only')
    elif role == 'parent':
        if target_sid != ROLES['parent']['sid']:
            raise Denied('E_DATA', '家长只能查看自己孩子的数据', 'data_scope: own_child')


# 仅影响操作者本人、不触碰他人数据的写操作，允许本人审批（仍走完整审批单与留痕）
SELF_APPROVE_TOOLS = {'replan_day', 'submission_submit', 'replan_apply'}


def can_self_approve(role: str, tool_id: str, ticket_role: str) -> bool:
    return tool_id in SELF_APPROVE_TOOLS and role == ticket_role


def _apply_redact(d, rule):
    """应用一条 redact 规则。两种形式：str 删顶层字段；tuple 删嵌套数组每项的字段。"""
    if isinstance(rule, str):
        d.pop(rule, None)
        return
    container, field = rule
    for item in d.get(container) or []:
        if isinstance(item, dict):
            item.pop(field, None)


def view(role: str, tool_id: str, data: dict) -> dict:
    """统一出口裁剪：不是前端隐藏，而是后端不返回。

    裁剪规则随 TOOLS 声明（redact 字段），新增接口只需在 TOOLS 里补一条 redact，
    不必再改这个函数，也不会因"新 tool 名没写进硬编码分支"而漏裁剪。
    """
    d = dict(data)
    t = TOOL_MAP.get(tool_id)
    if not t:
        return d
    for rule in t.get('redact', {}).get(role, []):
        _apply_redact(d, rule)
    return d


def visible_fields(role: str, tool_id: str, data: dict) -> dict:
    """兼容旧名：逻辑已迁移到声明式 view()。"""
    return view(role, tool_id, data)


def scoped_students(role):
    """当前角色可见的学生集合；None 表示全量（教师在本班范围内）。"""
    if is_admin(role):
        return set(CLASS_STUDENTS)
    if role == 'tutor':
        return set(TUTOR_STUDENTS)
    if role == 'teacher':
        return set(CLASS_STUDENTS)
    if role in ('student', 'parent'):
        return {ROLES[role]['sid']}
    return set()
