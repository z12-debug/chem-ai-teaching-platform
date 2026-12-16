# -*- coding: utf-8 -*-
"""建库与连接：15 张表（13 业务 + 2 治理），SQLite，零依赖。

事务边界约定（写操作前先看这里）：
- 业务主写（组卷/提交/批改/重排/方案）默认**不自己 commit**，交给请求收尾的
  db.finish(ok) 统一提交/回滚——接口返回失败时能整体回滚，不留半截数据。
- 只有「必须在请求中途就对其他线程/请求可见」的写，才允许在函数内 commit：
  会话消息（memory.append，靠 SAVEPOINT 做并发序号）、审批单（guard 的
  open_ticket_db/consume_db，靠 DB 做跨请求原子消费）、长期记忆（memory.save_turn）。
  这些要么是黑匣子留痕、要么依赖 DB 状态，宁可尽早落盘。
- 因此 db.finish(ok=False) 只能回滚「最后一次 commit 之后」的写，不是全量回滚；
  读代码时不要假设「返回 500 就什么都没写」——半条会话记录/一条 pending 审批单
  可能已落库，这是有意取舍。
"""
import os, sqlite3, threading

# 请求级连接：同一线程/同一次请求复用一个连接，请求结束由 server 统一 commit/rollback 并关闭。
# 测试进程直接调用 connect() 时行为不变（仍拿到一个可用连接）。
_local = threading.local()

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# 可用 CHEMAI_DB_PATH 指向临时库跑隔离测试，避免用例污染真实数据
DB_PATH = os.environ.get('CHEMAI_DB_PATH') or os.path.join(BASE, 'data', 'chemai.db')

SCHEMA = """
CREATE TABLE IF NOT EXISTS knowledge_point(
  id TEXT PRIMARY KEY,
  name TEXT NOT NULL,
  chapter TEXT NOT NULL,
  parent_id TEXT
);

CREATE TABLE IF NOT EXISTS question(
  id TEXT PRIMARY KEY,
  stem TEXT NOT NULL,
  type TEXT NOT NULL,           -- 选择 / 填空
  difficulty TEXT NOT NULL,     -- 基础 / 中档 / 提高
  kp_id TEXT NOT NULL,
  answer TEXT,
  options TEXT,                 -- JSON 数组：A/B/C/D 四个选项文本（真实题目用）
  FOREIGN KEY(kp_id) REFERENCES knowledge_point(id)
);

CREATE TABLE IF NOT EXISTS paper(
  id TEXT PRIMARY KEY,
  title TEXT NOT NULL,
  kp_ids TEXT NOT NULL,         -- JSON 数组
  question_ids TEXT NOT NULL,   -- JSON 数组（有序）
  creator TEXT NOT NULL,
  class_id TEXT NOT NULL,
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS submission(
  id TEXT PRIMARY KEY,
  paper_id TEXT NOT NULL,
  student_id TEXT NOT NULL,
  score INTEGER,
  submitted_at TEXT NOT NULL,
  graded_at TEXT,
  FOREIGN KEY(paper_id) REFERENCES paper(id)
);

CREATE TABLE IF NOT EXISTS answer_item(
  id TEXT PRIMARY KEY,
  submission_id TEXT NOT NULL,
  question_id TEXT NOT NULL,
  raw TEXT,
  is_correct INTEGER,           -- 0/1
  error_type TEXT,              -- 概念理解/计算失误/审题偏差/未作答
  FOREIGN KEY(submission_id) REFERENCES submission(id)
);

CREATE TABLE IF NOT EXISTS mastery(
  student_id TEXT NOT NULL,
  kp_id TEXT NOT NULL,
  p_know REAL NOT NULL,         -- BKT 输出的掌握概率
  updated_at TEXT NOT NULL,
  source TEXT NOT NULL,         -- 只允许 algo
  PRIMARY KEY(student_id, kp_id)
);

CREATE TABLE IF NOT EXISTS review_item(
  id TEXT PRIMARY KEY,
  student_id TEXT NOT NULL,
  kp_id TEXT NOT NULL,
  question_id TEXT,
  due_date TEXT NOT NULL,
  stability REAL NOT NULL,      -- FSRS 稳定性 S
  difficulty REAL NOT NULL,     -- FSRS 难度 D
  reps INTEGER NOT NULL DEFAULT 0,
  target_count INTEGER NOT NULL DEFAULT 3,
  plan_version INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS profile(
  student_id TEXT PRIMARY KEY,
  name TEXT NOT NULL DEFAULT '',
  weak_kps TEXT,                -- JSON 数组
  trend TEXT,                   -- JSON 数组（近 4 次批改掌握度）
  updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS session_msg(
  id TEXT PRIMARY KEY,
  session_id TEXT NOT NULL,
  role TEXT NOT NULL,
  content TEXT NOT NULL,
  tool_calls TEXT,
  created_at TEXT NOT NULL,
  seq INTEGER NOT NULL DEFAULT 0    -- 会话内唯一递增序号：同秒消息也能稳定排序
);

CREATE TABLE IF NOT EXISTS tool_call_log(
  id TEXT PRIMARY KEY,
  ts TEXT NOT NULL,
  role TEXT NOT NULL,
  tool TEXT NOT NULL,
  args TEXT,
  ok INTEGER NOT NULL,
  duration_ms INTEGER,
  tokens INTEGER DEFAULT 0,
  session_id TEXT,
  prompt_version TEXT,
  error_code TEXT
);

CREATE TABLE IF NOT EXISTS approval(
  id TEXT PRIMARY KEY,
  ts TEXT NOT NULL,
  role TEXT NOT NULL,
  tool TEXT NOT NULL,
  args TEXT,
  status TEXT NOT NULL,
  by TEXT,
  at TEXT
);

-- OCR 上传作答：记录原始文本、识别结果与关联的作答记录（文档 9 步链路第 3-4 步）
CREATE TABLE IF NOT EXISTS ocr_submission(
  id TEXT PRIMARY KEY,
  student_id TEXT NOT NULL,
  paper_id TEXT NOT NULL,
  source TEXT NOT NULL,          -- text / image
  raw_text TEXT,                 -- 上传的原始文本（图片则为识别占位说明）
  recognized TEXT NOT NULL,      -- JSON：识别出的 {题号: 答案}
  confidence REAL NOT NULL DEFAULT 0,
  unmatched INTEGER NOT NULL DEFAULT 0,
  submission_id TEXT,            -- 关联到 submission.id（批改后回填）
  created_at TEXT NOT NULL
);

-- 个性化学习方案：教师/辅导针对某学生生成，落库后学生/家长主页可见
CREATE TABLE IF NOT EXISTS learning_plan(
  id TEXT PRIMARY KEY,
  student_id TEXT NOT NULL,
  title TEXT NOT NULL,
  created_by TEXT NOT NULL,       -- 生成者（老师/辅导/Agent）
  created_at TEXT NOT NULL,
  source TEXT NOT NULL,           -- agent_workflow / manual
  situation TEXT NOT NULL,        -- JSON：学习情况快照（薄弱点/掌握度/错因/趋势）
  goals TEXT NOT NULL,            -- JSON：方案目标与行动项（含依据题目ID）
  daily TEXT NOT NULL,            -- JSON：布置的一天练习（题目ID+知识点+来源）
  parent_sync TEXT NOT NULL,      -- JSON：同步给家长的内容（聚合，无原始作答/排名）
  status TEXT NOT NULL DEFAULT 'active'
);
CREATE INDEX IF NOT EXISTS idx_plan_stu ON learning_plan(student_id, created_at);

-- 会话所有权：所有权只绑操作者；target_sid 是正在查看的学生，可空（教师/辅导新会话）
CREATE TABLE IF NOT EXISTS agent_session(
  id TEXT PRIMARY KEY,
  owner_uid TEXT NOT NULL,
  owner_role TEXT NOT NULL,
  target_sid TEXT,
  created_at TEXT NOT NULL
);

-- 长期记忆：按「人」而不是按会话保存，新开会话仍然生效。
-- 只存抽取出来的事实片段（关注的学生/知识点/问过什么），不存原始对话全文；
-- 唯一键 (owner_uid,kind,key) 让同一事实反复出现时只累计 hits，不重复膨胀。
CREATE TABLE IF NOT EXISTS user_memory(
  id TEXT PRIMARY KEY,
  owner_uid TEXT NOT NULL,
  role TEXT NOT NULL,
  kind TEXT NOT NULL,            -- focus_student / focus_kp / topic
  key TEXT NOT NULL,             -- 去重键：学生学号 / 知识点ID / 归一化问题
  value TEXT NOT NULL,           -- 注入提示用的展示文本（不含数字，见 memory._clean）
  hits INTEGER NOT NULL DEFAULT 1,
  created_at TEXT NOT NULL,
  last_used_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_um_uniq ON user_memory(owner_uid, kind, key);
CREATE INDEX IF NOT EXISTS idx_um_time ON user_memory(owner_uid, last_used_at);

-- 登出撤销名单（token nonce）：只放内存的话，服务一重启，已登出的 token 在 2h TTL 内又活了。
-- 落表后重启即恢复；过期条目由启动时的清理和 revoke 时的惰性清理兜住。
CREATE TABLE IF NOT EXISTS revoked_token(
  nonce TEXT PRIMARY KEY,
  revoked_at INTEGER NOT NULL   -- epoch 秒
);

CREATE INDEX IF NOT EXISTS idx_q_kp ON question(kp_id);
CREATE INDEX IF NOT EXISTS idx_log_ts ON tool_call_log(ts);
CREATE INDEX IF NOT EXISTS idx_ai_sub ON answer_item(submission_id);
CREATE INDEX IF NOT EXISTS idx_rev_stu ON review_item(student_id, due_date);
CREATE INDEX IF NOT EXISTS idx_sess_time ON session_msg(session_id, created_at);
CREATE INDEX IF NOT EXISTS idx_sub_paper ON submission(paper_id);
CREATE INDEX IF NOT EXISTS idx_sub_stu_time ON submission(student_id, submitted_at);
-- 历史快照：每次批改后记录掌握度，供趋势读取真实数据
CREATE TABLE IF NOT EXISTS mastery_snapshot(
  id TEXT PRIMARY KEY,
  student_id TEXT NOT NULL,
  kp_id TEXT NOT NULL,
  p_know REAL NOT NULL,
  captured_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_snap_stu ON mastery_snapshot(student_id, captured_at);
"""


def connect():
    conn = getattr(_local, 'conn', None)
    if conn is not None:
        return conn
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    # 等锁上限 5 秒：WAL 下写锁只持有毫秒级（工具日志已改成请求收尾才落库），
    # 5 秒足够吸收瞬时冲突；再长只会让用户在前端干等，不如早点返回让前端重试。
    conn = sqlite3.connect(DB_PATH, timeout=5)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 5000")   # 显式声明，避免和上面的 timeout 各说一套
    # WAL：读不再被写阻塞（演示环境多线程并发读诊断时最明显）；
    # synchronous=NORMAL 在 WAL 下仍保证崩溃一致性，写入开销更低。
    try:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA synchronous = NORMAL")
    except sqlite3.DatabaseError:
        pass   # 只读介质或内存库不支持时不影响主流程
    _local.conn = conn
    return conn


def finish(ok=True):
    """请求收尾：统一提交/回滚并关闭连接。必须放在 finally 里调用。"""
    conn = getattr(_local, 'conn', None)
    if conn is None:
        return
    try:
        conn.commit() if ok else conn.rollback()
    except Exception:
        conn.rollback()
    finally:
        conn.close()
        _local.conn = None


def init_db():
    conn = connect()
    conn.executescript(SCHEMA)
    # 会话归属迁移：旧表 owner_sid -> owner_uid + target_sid
    scols = {r['name'] for r in conn.execute('PRAGMA table_info(agent_session)').fetchall()}
    if 'owner_uid' not in scols:
        conn.execute('ALTER TABLE agent_session RENAME TO agent_session_legacy')
        conn.execute("""CREATE TABLE agent_session(
            id TEXT PRIMARY KEY, owner_uid TEXT NOT NULL, owner_role TEXT NOT NULL,
            target_sid TEXT, created_at TEXT NOT NULL)""")
        from . import perms as _perms
        for r in conn.execute('SELECT * FROM agent_session_legacy').fetchall():
            uid = _perms.ROLES.get(r['owner_role'], {}).get('uid', r['owner_role'])
            conn.execute("INSERT INTO agent_session(id,owner_uid,owner_role,target_sid,created_at) "
                         "VALUES(?,?,?,?,?)",
                         (r['id'], uid, r['owner_role'], r['owner_sid'], r['created_at']))
        conn.execute('DROP TABLE agent_session_legacy')
    conn.execute('CREATE INDEX IF NOT EXISTS idx_sess_owner ON agent_session(owner_uid, created_at)')

    # question 兼容：补 options 列（JSON 数组，存 A/B/C/D 选项文本），旧库无需重建
    qcols = {r['name'] for r in conn.execute('PRAGMA table_info(question)').fetchall()}
    if 'options' not in qcols:
        conn.execute('ALTER TABLE question ADD COLUMN options TEXT')

    # session_msg 兼容：补 seq 列、按 rowid 顺序回填旧数据、加唯一约束
    cols = {r['name'] for r in conn.execute('PRAGMA table_info(session_msg)').fetchall()}
    if 'seq' not in cols:
        conn.execute('ALTER TABLE session_msg ADD COLUMN seq INTEGER NOT NULL DEFAULT 0')
    bad = conn.execute("SELECT session_id FROM session_msg GROUP BY session_id "
                       "HAVING COUNT(*) != COUNT(DISTINCT seq) LIMIT 1").fetchone()
    if bad:
        sessions = [r['session_id'] for r in conn.execute('SELECT DISTINCT session_id FROM session_msg')]
        for s in sessions:
            ids = conn.execute('SELECT rowid FROM session_msg WHERE session_id=? ORDER BY rowid',
                               (s,)).fetchall()
            for i, r in enumerate(ids, 1):
                conn.execute('UPDATE session_msg SET seq=? WHERE rowid=?', (i, r['rowid']))
    conn.execute('CREATE UNIQUE INDEX IF NOT EXISTS idx_sess_seq ON session_msg(session_id, seq)')
    conn.commit()
    return conn
