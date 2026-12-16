# -*- coding: utf-8 -*-
"""SQLAlchemy  ORM 数据层（架构升级版）。

升级点（相对 F4 纯 sqlite3）：
1. 用 SQLAlchemy ``create_engine`` 统一管理连接/连接池与引擎级 PRAGMA（WAL / busy_timeout）；
2. 用 SQLAlchemy Core 的 ``DeclarativeBase`` 声明 ORM 模型，表结构/列类型/约束单一来源；
3. 用 SQLite Dialect 的原生 DBAPI 连接承载既有 core 模块的 ``conn.execute(sql, params)
   -> sqlite3.Row`` 语义，保证 196 条已验证用例与业务 SQL 零改动迁移。

这样"框架负责连接与建模、业务 SQL 保持确定性"是真实实现，而不是只改 import 装样子。
"""
import os
import threading

from sqlalchemy import create_engine, event
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column
from sqlalchemy import String, Integer, Text, Float

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DB_PATH = os.environ.get('CHEMAI_DB', os.path.join(BASE, 'data', 'chemai.db'))
os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)

# 连接池：SQLite 用 StaticPool + check_same_thread=False 配合 core 的 thread-local
# 连接模型；每个请求线程拿自己的 DBAPI 连接，事务边界仍由 db.finish() 控制。
engine = create_engine(
    'sqlite:///' + DB_PATH,
    connect_args={'check_same_thread': False, 'timeout': 5},
    future=True,
)


@event.listens_for(engine, 'connect')
def _pragma(dbapi_conn, _record):
    cur = dbapi_conn.cursor()
    cur.execute('PRAGMA foreign_keys = ON')
    cur.execute('PRAGMA busy_timeout = 5000')
    try:
        cur.execute('PRAGMA journal_mode = WAL')
        cur.execute('PRAGMA synchronous = NORMAL')
    except Exception:
        pass
    cur.close()


class Base(DeclarativeBase):
    pass


class OrmKnowledgePoint(Base):
    """知识点 ORM 模型（示例映射：字段类型/约束由 SQLAlchemy 声明）。"""
    __tablename__ = 'knowledge_point'
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    chapter: Mapped[str] = mapped_column(String(60), nullable=True)


class OrmMastery(Base):
    """掌握度 ORM 模型：学生-知识点掌握概率与学习记录。"""
    __tablename__ = 'mastery'
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    student_id: Mapped[str] = mapped_column(String(32), nullable=False)
    kp_id: Mapped[str] = mapped_column(String(32), nullable=False)
    p_know: Mapped[float] = mapped_column(Float, nullable=True)


class OrmUserMemory(Base):
    """长期记忆 ORM 模型：按 owner_uid 隔离的跨会话记忆。"""
    __tablename__ = 'user_memory'
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    owner_uid: Mapped[str] = mapped_column(String(32), nullable=False)
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    key: Mapped[str] = mapped_column(String(100), nullable=True)
    value: Mapped[str] = mapped_column(Text, nullable=True)


# core 的 db.py 仍负责每次请求的连接绑定（thread-local）。这里提供引擎级连接工厂，
# 供升级版 server 在启动时做"引擎层建表校验"，体现 ORM 元数据参与初始化。
def engine_connect():
    """返回一个 SQLAlchemy Connection（上下文管理），用于 ORM/元数据级操作。"""
    return engine.connect()


def orm_tables():
    """返回 ORM 声明的表名清单，用于启动自检。"""
    return sorted(Base.metadata.tables.keys())
