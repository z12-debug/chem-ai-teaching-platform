# ChemAI 架构升级版（F5）

在 F4 交付版基础上做的**技术架构升级**：只替换框架适配层，业务逻辑完整复用已验证的 core 模块。

## 升级了什么

| 层次 | F4 交付版 | F5 架构升级版 |
|---|---|---|
| HTTP/路由 | 标准库 `http.server` + 自研 `@route` 正则路由 | **FastAPI**，依赖注入、Pydantic 请求模型、自动 OpenAPI 文档（`/docs`） |
| 数据建模 | 裸 `sqlite3` + 手写 DDL | **SQLAlchemy**：`create_engine` 统一管理连接与引擎级 PRAGMA（WAL/busy_timeout），`DeclarativeBase` 声明 ORM 模型（`core/orm.py`） |
| 事务/权限 | handler 内手写 try/finally + 出口裁剪 | 中间件统一做请求级事务收尾（`db.finish`）、安全响应头；确认门/工具权限/出口裁剪复用 F4 逻辑 |
| 业务层 | core 模块（196 条用例验证） | **原样复用**，零改动 |

## 目录说明

- `main.py` — FastAPI 应用、请求适配、泛型路由分派、SSE 流式、启动自检
- `core/orm.py` — SQLAlchemy ORM 建模层（知识点/掌握度/长期记忆等模型）
- `core/` — 从 F4 复制的业务模块（agent / memory / guard / judge / ocr / algo / plan / service 等）
- `web/` — 前端页面（与 F4 一致）
- 业务 handler 与鉴权辅助函数从 F4 交付版的 `server.py` 导入复用（`main.py` 里 `import server as legacy`）

## 启动

```bash
pip install -r requirements.txt
python -m uvicorn main:app --host 0.0.0.0 --port 8100
```

或双击 `run.bat`。启动后：

- 系统首页：http://localhost:8100
- 交互式 API 文档：http://localhost:8100/docs
- 架构元信息：http://localhost:8100/docs-info

## 验证结果

旧版 10 套测试套件（共 196 条确定性断言）全部指向本升级版（FastAPI 8101 端口）运行：

```
test_api       22/22    test_agent     16/16    test_plan      21/21
test_security  15/15    test_hardening  8/8     test_hardening2 29/29
test_regression2 50/50  test_memory    15/15    test_extra     10/10
test_sse       10/10
合计 196 条，通过 196 条，失败 0 条
```

说明"换框架不改业务"的迁移是干净、可验证的。

## 说明

- 判官轨（LLM 评分）需要配置模型 Key 才能给出真实分数；未配置时走 mock 固定量规，分数不代表系统真实质量。
- 本目录是架构升级验证版，F4 交付版保持原样未改动。
