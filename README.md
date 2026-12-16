# ChemAI 交付版
## 截图预览

| | |
|---|---|
| ![双轨评测与护栏](screenshots/01_eval_guardrail.png) | ![审批单](screenshots/02_approval.png) |
| ![护栏统计](screenshots/03_guardrail_stats.png) | ![真实模型对话](screenshots/04_real_llm_chat.png) |
| ![真实题目作答页](screenshots/05_real_question.png) | ![学生主页：学情与方案](screenshots/06_student_home.png) |

![家长学情三卡](screenshots/07_parent_cards.png)

## 一、怎么跑

```bash
python server.py           # 零依赖，默认 mock 模型，可离线跑
# 或
docker compose up -d --build
```

打开 <http://127.0.0.1:8100>，登录后进入对应角色主页；学生/老师/辅导/家长都能进「AI 助教」，要换身份用顶栏「重新登录／退出」。

### 接真实模型（可选，用 .env）

配置放在 **`.env`** 文件里（服务启动时自动读取，零依赖内置解析器）：

```bash
copy .env.example .env     # Windows；Linux/macOS 用 cp
# 编辑 .env，填入真实的 CHEMAI_LLM_KEY / BASE / MODEL
python server.py           # 无需再手动 set 任何环境变量
```

- **交付只给 `.env.example`（占位符模板）**；真实 `.env` 已被 `.gitignore` 与 `.dockerignore` 排除，不会进版本库或镜像。Docker 场景由 `docker-compose.yml` 的 `${VAR:-}` 变量插值注入（Compose 自动读取同目录 `.env`）。
- `.env` 只补「尚未设置」的变量：**进程里已有的环境变量优先级更高**（CI/测试/容器注入可覆盖）。
- 没有 `.env` 或 key 为空时走 mock 模式：**模型决策由规则模拟，但 Agent 循环、工具调用、轨迹、记忆、校验全部是真的**。

真实模型调用失败默认降级到 mock（原因写在 `fallback`）；429 限流会退避重试 1s / 2s。
若要严格禁止降级，设 `CHEMAI_STRICT_LLM=1`，此时主备均失败直接返回 503 `E_LLM_UNAVAILABLE`。

其它可选环境变量：

- `CHEMAI_TOKEN_SECRET`：token 签名密钥。不配则每次启动随机生成（重启后需重新登录），生产必须显式配置。
- `CHEMAI_ALLOW_ROLE_LOGIN`：role 直登兼容开关，**默认关闭**。生产/演示必须走账号密码；仅自动化测试显式设为 `1` 时才允许 `{"role":"admin"}` 直登，堵住免密拿管理员 token 的后门。
- 审批（内置机制，无需开关）：写操作不再由前端静默通过，需在弹层显式确认；管理员可审批敏感单，自批会如实标记 `self_approved`。
- `CHEMAI_CORS_ORIGIN`：允许跨域的源（逗号分隔多个），默认 `http://127.0.0.1:<CHEMAI_PORT>`；静态资源返回 `Cache-Control: no-cache` 避免旧缓存。
- `CHEMAI_HOST` / `CHEMAI_PORT`：监听地址与端口，容器内设 `0.0.0.0`。
- `CHEMAI_DB_PATH`：数据库文件位置，测试用临时库隔离。
- `CHEMAI_MAX_CONCURRENCY`：服务端并发线程上限，默认 `32`（满员时新连接在 TCP 层排队）。
- `CHEMAI_MOCK_STREAM_DELAY`：mock 流式回复每块的间隔秒数，默认 `0.02`；设 `0` 瞬时推完（测试用）。
- `CHEMAI_LLM_TEMP`：采样温度，默认 `1`（推理型模型只接受 `1`，接入层已自动纠正）。

## 二、跑测试

```bash
python tests/eval.py --gate     # 一条命令跑全部 196 条：自启临时服务 + 双轨评测 + 门禁
# 或单独跑（标「自启」的会自己拉起临时服务；其余需先 python server.py）：
python tests/test_api.py        # 22 条接口用例（需先启动服务）
python tests/test_agent.py      # 16 条智能体用例（需先启动服务）
python tests/test_plan.py       # 21 条学习方案用例（需先启动服务）
python tests/test_security.py   # 15 条安全用例（自启独立服务）
python tests/test_hardening.py  # 8 条加固用例（自启独立服务）
python tests/test_hardening2.py # 29 条安全加固用例（默认配置服务：直登关闭/登出撤销/撤销名单惰性清理/编造门禁/压缩摘要/排名回退/真实日期/口径一致/空数据健壮性/出口字段裁剪）
python tests/test_regression2.py # 50 条二次审查修复用例（自启独立服务）
python tests/test_memory.py     # 15 条跨会话长期记忆用例（需先启动服务：保存/读取/跨会话生效/按人隔离/越权不写入/遗忘/不污染溯源）
python tests/test_extra.py      # 10 条纯函数补强用例（OCR 题号识别/CAT 选题/组卷随机性/BKT 单调性，无需服务）
python tests/test_sse.py        # 10 条流式 SSE 用例（需先启动服务：事件序列/delta 拼接/与非流式一致/错误场景）
```

## 三、登录与主页

打开 `http://127.0.0.1:8100` 先看到登录页。两种登录方式：

1. **账号密码**：账号 `admin` / `teacher` / `tutor` / `student` / `parent`，密码统一 `123456`。服务端 `core/perms.py` 只存 **加盐口令哈希摘要**（12 万轮迭代 + 随机盐），校验用常量时间比较；同一 IP+账号 5 分钟内错 5 次进入退避，返回 429，防口令爆破。错误账号密码统一 401，不区分"账号是否存在"。「忘记密码？」弹层列出全部演示账号并可一键填入；「重新登录」清空表单回到登录页。
2. **身份卡快捷登录**：点五张身份卡之一直接进入，用于快速演示。

登录成功后落到该角色主页：

| 身份 | 落地主页 | 看什么 |
|---|---|---|
| 系统管理员 | 工作台 | 教师全部业务能力 + 链路自检、测评与护栏、接口越权测试 |
| 王丽华 · 老师 | 工作台 | 班级 KPI、待批改、最薄弱知识点、待审批、快捷入口 |
| 李强 · 辅导老师 | 我的学生 | 所带 6 人诊断入口，无排名 |
| 张小明 · 学生 | 我的主页 | 学习情况、个性化方案、一天练习 |
| 张女士 · 家长 | 孩子主页 | 学习情况（裁剪）、方案、家长同步 |

**管理员独占入口**：链路自检、测评与护栏、接口越权测试。其他角色的导航、工作台快捷入口都不显示；直接调用 `go('test')` 或篡改会话会被前端退回落地页，后端 `admin/*`、`debug/chain`、`eval/latest`、`guard/stats`、`guard/reset`、`observability/tools` 统一返回 403 `E_SCOPE`。越权测试页的用例清单由后端 `/api/admin/security-cases` 下发。

顶栏有「重新登录」和「退出」，**不提供换身份按钮**：要换角色就重新登录（或先退出），避免免密切到别的身份。登录态存 `sessionStorage`：刷新保持、关标签页失效；**AI 助教的对话内容与会话 ID 一并持久化，刷新后对话区还在，也能接着上一轮继续问**（刷新瞬间正卡在"发送中"的那条会标成「发送中断，是否送达未知」并给「重试」，不假装成功）。token 过期或服务重启导致 401 时自动回到登录页。**退出会调用 `/api/auth/logout` 撤销当前 token（nonce 拉黑），旧 token 立即失效**。token 内含 `uid|role|exp|nonce`，限流按 uid 计数。身份卡一键登录也走账号密码服务端校验；role 直登默认关闭，仅自动化用例通过 `CHEMAI_ALLOW_ROLE_LOGIN=1` 开启。

## 四、新增了什么

| 模块 | 文件 | 作用 |
|---|---|---|
| GuardState | `core/guard.py` | 去重 / 限流 / 审批 / 递归限制 / 成本闸 |
| LLM 判官 | `core/judge.py` | 语义质量打分（固定量规版本，可复现） |
| 双轨评测 | `tests/eval.py` | 确定性断言 + 判官打分 + CI 门禁 |
| 多 Provider | `core/llm.py` | 主 → 备 → mock 兜底链，切换可追溯 |
| 可观测 | `db.py` / `server.py` | `tool_call_log` / `approval` 两张表 + 查询接口 |
| 鉴权 | `server.py` | token 带过期（2h）+ 刷新接口 |
| 部署 | `Dockerfile` / `docker-compose.yml` | 单容器 + 命名卷，健康检查 |

新增接口：

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/api/auth/refresh` | 续签 token |
| GET | `/api/guard/stats` | 护栏实时状态 |
| POST | `/api/guard/reset` | 清空限流/去重计数（演示用） |
| GET | `/api/approvals` | 审批单列表 |
| POST | `/api/approvals/{id}/approve` | 审批通过 |
| GET | `/api/observability/tools` | 工具调用日志（最近 50 条 + 汇总） |
| GET | `/api/eval/latest` | 最近一次双轨评测结果 |

智能体与诊断接口（F3 引入，F4 沿用；与上表的 F4 新增接口不重复）：

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/api/agent/chat` | 单 Agent 对话（带轨迹、记忆、引用）；传 `stream:1` 转 SSE 流式（`text/event-stream`） |
| GET | `/api/agent/personas` | 四份 Persona 与工具白名单 |
| GET | `/api/agent/trace` | 会话消息（`session_msg`） |
| GET | `/api/agent/memory` | 跨会话长期记忆（只读本人，范围由登录态决定） |
| POST | `/api/agent/memory/clear` | 遗忘：只清本人的长期记忆，不影响会话记录 |
| GET | `/api/diagnosis/structured/{sid}` | 结构化诊断 + Schema 校验结果 |
| POST | `/api/diagnosis/validate` | 校验任意诊断 JSON（用于演示篡改拦截） |

## 五、架构选择：为什么是单 Agent + 工具白名单

| 方案 | 适用条件 | 本项目 |
|---|---|---|
| 固定 Workflow（招聘项目） | 步骤可穷举、不容错 | 教学任务太开放，写死流程会爆炸 |
| 纯 ReAct / 自由 Agent | 容错高 | 路径与成本不可控，容易编造学情 |
| **单 Agent + 工具白名单** ✅ | 任务开放但能力边界必须可控 | 用"能调什么"而不是"流程怎么走"控风险 |

一句话：**Workflow 控流程，Agent 控工具。**

### 工具日志为什么不在调用时写库

SQLite 的写锁要到 `commit` 才释放，而请求级事务一直开到响应结束。真实模型单次调用 8~13 秒，如果在工具执行时就 `INSERT` 而不提交，**整个模型调用期间都锁着库**——第二个并发请求（比如另开一个标签页）等满 `busy_timeout` 后拿到 `database is locked`，前端表现为"发送失败"。

所以工具日志先暂存内存（线程局部，按请求隔离），请求收尾一次性 `executemany` 落库：模型调用期间完全不持锁，N 次 I/O 也合成 1 次。日志是黑匣子不是业务数据，写失败只丢日志，不影响本轮回答。

### 流式 SSE 回复（`stream:1`）

`/api/agent/chat` 默认整段返回；传 `stream:1` 则改走 `text/event-stream`，按事件推：

| 事件 | 含义 |
|---|---|
| `start` | 会话建立（`session_id` + persona） |
| `tool` | 每个工具调用完成时（名称/耗时/成败）——轨迹实时滚动 |
| `delta` | 最终回复的增量文本（逐字渲染） |
| `reply` | 最终完整响应体（与非流式 JSON 同构，前端照常渲染） |
| `done` | 收尾 |

两条路径**共享同一份 Agent 逻辑**：`agent.run(..., stream=True)` 只在"拿模型输出"这一处改用流式收集（`_collect_stream`），执行工具、拼消息、计数、`_payload` 全部复用，所以流式与非流式的结果严格一致（`tests/test_sse.py` 有断言）。mock 模式把整段回复按标点切块模拟流式（`CHEMAI_MOCK_STREAM_DELAY` 控节奏），真实模型走 OpenAI SSE 流。

## 六、一条纪律

> 确定性交给算法，不确定性交给模型。

- 掌握度：BKT 贝叶斯更新，不让模型估
- 选题：CAT 按能力估计选难度最接近的题
- 复习间隔：FSRS 按 stability / difficulty 算下次到期
- 模型只做：选工具、组织语言、给思路

### 错题明细的可见性口径（容易误会，写清楚）

- **学生本人**可以在「我的诊断」（`/api/diagnosis/student/<自己的 id>`）看到自己的错题：只给题干与错因，**不含正确答案**；
- **主页卡**（`/api/home/student/<id>`）不带错题明细——这是产品取舍（主页只放 KPI 与方案），不是权限收紧；
- **家长**任何入口都拿不到错题明细与原始作答（家长报告只给聚合趋势与建议）；
- **教师 / 辅导**按数据范围看所带学生的全量错题。

对应断言：`tests/test_plan.py` P10（主页无错题）、`tests/test_security.py` S11（学生诊断可见自己错题）。

## 七、跨会话长期记忆

会话内的「三层记忆」都挂在 `session_id` 上——新建会话就看不见了。F4 另有一层**按人保存的长期记忆**（`user_memory` 表，键是登录态里的 `owner_uid`），换会话仍然生效：

| 维度 | 会话内记忆 | 跨会话长期记忆 |
|---|---|---|
| 归属 | `session_id` | 操作者 `owner_uid` |
| 生命周期 | 新建会话即清零 | 直到本人点「清空长期记忆」 |
| 内容 | 逐轮消息（超预算折叠摘要） | 只抽事实片段：关注的学生 / 关注的知识点 / 问过的问题 |
| 读取 | `build_context` 拼进 messages | 单独一条 system 提示注入，最多 4 条、220 字 |

设计上刻意收窄，避免"记忆"破坏可溯源：

- **只写可核验事实，不写模型输出**：`memory.save_turn` 从这一轮**用户原话**里抽学生与知识点，模型的回答不进长期记忆，避免把可能编造的数字沉淀成"事实"；
- **数字一律剔除**（"3 个知识点" → "若干知识点"，`S-007` → "某学生"）：长期记忆只做背景衔接，具体数值必须来自本次工具调用；
- **不并入"依据"文本**：`long_text` 作为独立 system 消息注入，不掺进 `messages` 的上下文聚合，溯源口径不受影响；
- **按人隔离 + 数据范围过滤**：`recall/forget` 只接受 `owner_uid`，接口不接收 uid 参数（范围由登录态决定）；`_students_in` 里每个学生都要过 `perms.check_data_scope`，学生即使打出别人的学号，也不会被写进自己的记忆；
- **写失败不影响回答**：`save_turn` 内部吞掉全部异常，`_remember` 再兜一层——"记不住"永远不会变成"答不了"；
- **遗忘只清记忆**：`/api/agent/memory/clear` 不动 `session_msg`，会话历史与调用轨迹仍在。

## 八、目录

```
F4_交付/
├─ server.py            # 50 个接口 + 鉴权 + 审批单持久化 + 访问日志 + 流式 SSE
├─ core/
│  ├─ db.py             # 17 张表（含 OCR 上传、学习方案、会话归属、长期记忆、撤销名单、掌握度快照）
│  ├─ seed.py           # 确定性种子数据
│  ├─ qbank.py          # 真实高中化学题库（50 知识点 × 5 道选择题，题干+四选项+答案）
│  ├─ perms.py          # 16 项 API 工具声明 + 三道检查
│  ├─ service.py        # F2 业务逻辑
│  ├─ llm.py            # ★ 模型接入（mock / openai + 流式 SSE + 严格模式 + 429 退避）
│  ├─ agent.py          # ★ Persona + 61 工具 + Agent 循环 + 复合工作流
│  ├─ guard.py          # ★ 五道护栏 + 审批单（内存缓存 + DB 为准）
│  ├─ tools_ext.py      # ★ 54 项扩展领域工具
│  ├─ ocr.py / charts.py / plan.py / judge.py
│  ├─ memory.py         # ★ 三层会话记忆 + 跨会话长期记忆 + 压缩
│  ├─ algo.py           # ★ BKT / CAT / FSRS
│  └─ schema.py         # ★ 诊断契约 + 校验器
├─ web/                 # 前端（登录页 + 五角色主页 + 管理员独占三入口）
├─ tests/
│  ├─ test_api.py / test_agent.py / test_plan.py
│  ├─ test_security.py / test_hardening.py / test_hardening2.py / test_regression2.py
│  ├─ test_memory.py    # 跨会话长期记忆用例
│  ├─ test_extra.py     # 纯函数补强用例（OCR/CAT/组卷/BKT）
│  ├─ test_sse.py       # 流式 SSE 用例
│  └─ eval.py           # 自启临时服务 + 双轨评测门禁
└─ screenshots/
```


---

## 架构升级版（FastAPI + SQLAlchemy ORM）

架构升级版_F5 目录是在本交付版之上完成的框架层升级，业务处理能力保持一致：

- 框架：Python 标准库 HTTP 服务 → FastAPI + uvicorn
- 数据：原生 SQLite SQL → SQLAlchemy ORM（保留原 SQL 语义）
- 校验：Pydantic 参数校验与统一错误响应契约
- 复用：直接调用本目录 core 下的业务 handler，只替换框架层
- 验证：原 196 条确定性用例指向升级版全部通过，业务零回归

不配置任何环境变量时以 mock 模式离线运行；接入真实模型请复制 env 样例为 .env 并填入自己的密钥（.env 已被 .gitignore 排除）。
