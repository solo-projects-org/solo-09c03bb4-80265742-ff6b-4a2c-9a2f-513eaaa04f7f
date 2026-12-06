"""SQLite 持久化层。

并发安全设计：
- 每张连接设置 busy_timeout，写事务一律 ``BEGIN IMMEDIATE``，
  多进程/多线程下 SQLite 写锁串行化，后到的事务读到的一定是已提交的最新数据；
- 进程内另有一把 ``threading.RLock`` 包住整个“校验-写入-重算”临界区；
- 数据库开启 WAL，补报/更正期间查询仍可读到某个已提交快照，不被写阻塞。
"""

from __future__ import annotations

import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS blue_invoices (
    blue_no     TEXT PRIMARY KEY,
    total_cents INTEGER NOT NULL CHECK (total_cents > 0),
    revision    INTEGER NOT NULL DEFAULT 1 CHECK (revision >= 1),
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS blue_items (
    blue_no      TEXT NOT NULL REFERENCES blue_invoices(blue_no) ON DELETE CASCADE,
    project_no   TEXT NOT NULL,
    amount_cents INTEGER NOT NULL CHECK (amount_cents >= 0),
    item_sort    INTEGER NOT NULL,
    PRIMARY KEY (blue_no, project_no)
);

CREATE TABLE IF NOT EXISTS red_invoices (
    red_no      TEXT PRIMARY KEY,
    blue_no     TEXT NOT NULL REFERENCES blue_invoices(blue_no) ON DELETE CASCADE,
    seq         INTEGER NOT NULL CHECK (seq >= 1),
    amount_cents INTEGER NOT NULL CHECK (amount_cents > 0),
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL,
    UNIQUE (blue_no, seq)
);

CREATE TABLE IF NOT EXISTS red_allocations (
    red_no           TEXT NOT NULL REFERENCES red_invoices(red_no) ON DELETE CASCADE,
    blue_no          TEXT NOT NULL REFERENCES blue_invoices(blue_no) ON DELETE CASCADE,
    project_no       TEXT NOT NULL,
    item_sort        INTEGER NOT NULL,
    base_cents        INTEGER NOT NULL CHECK (base_cents >= 0),
    remainder_cents  INTEGER NOT NULL CHECK (remainder_cents >= 0),
    bonus_cents      INTEGER NOT NULL CHECK (bonus_cents IN (0, 1)),
    allocated_cents  INTEGER NOT NULL CHECK (allocated_cents >= 0),
    PRIMARY KEY (red_no, project_no)
);

-- 数仓已入账登记：按红票号 + 项目号登记已入账冲减额（整数分，允许为 0）。
-- 登记额必须与登记时点的现行 red_allocations.allocated_cents 相符（服务层校验）；
-- 重算改变已登记分项时先退回，财务确认后才随新分项一起更新/注销。
CREATE TABLE IF NOT EXISTS booking_registrations (
    red_no        TEXT NOT NULL REFERENCES red_invoices(red_no) ON DELETE CASCADE,
    blue_no       TEXT NOT NULL REFERENCES blue_invoices(blue_no) ON DELETE CASCADE,
    project_no    TEXT NOT NULL,
    booked_cents  INTEGER NOT NULL CHECK (booked_cents >= 0),
    created_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL,
    PRIMARY KEY (red_no, project_no)
);

CREATE INDEX IF NOT EXISTS idx_blue_items_blue ON blue_items(blue_no, item_sort);
CREATE INDEX IF NOT EXISTS idx_red_blue_seq ON red_invoices(blue_no, seq, red_no);
CREATE INDEX IF NOT EXISTS idx_alloc_blue_red ON red_allocations(blue_no, red_no, item_sort);
CREATE INDEX IF NOT EXISTS idx_booking_blue ON booking_registrations(blue_no, red_no, project_no);
"""


class Database:
    """SQLite 数据库句柄（路径级单例，连接按请求/事务创建）。"""

    def __init__(self, path: str):
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        # 同一进程内串行化所有写临界区；跨进程靠 BEGIN IMMEDIATE + busy_timeout。
        self.write_lock = threading.RLock()
        self._init_schema()

    def connect(self) -> sqlite3.Connection:
        # isolation_level=None -> 自动提交模式，事务由我们显式 BEGIN/COMMIT 控制。
        conn = sqlite3.connect(
            self.path,
            timeout=15.0,
            isolation_level=None,
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout = 15000")
        conn.execute("PRAGMA foreign_keys = ON")
        return conn

    def _init_schema(self) -> None:
        conn = self.connect()
        try:
            # WAL 是数据库级持久属性；在自动提交下执行。
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("PRAGMA synchronous = NORMAL")
            conn.executescript(SCHEMA_SQL)
        finally:
            conn.close()

    @contextmanager
    def write_tx(self) -> Iterator[sqlite3.Connection]:
        """写事务：获取进程锁 + SQLite 写锁，异常一律回滚。"""
        with self.write_lock:
            conn = self.connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                yield conn
                conn.execute("COMMIT")
            except BaseException:
                # 回滚本身失败不应掩盖原始异常。
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
            finally:
                conn.close()

    @contextmanager
    def read_tx(self) -> Iterator[sqlite3.Connection]:
        """读事务：WAL 下在第一次读时固定一个已提交快照。"""
        conn = self.connect()
        try:
            conn.execute("BEGIN")
            yield conn
            conn.execute("COMMIT")
        except BaseException:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()

    def ping(self) -> bool:
        with self.read_tx() as conn:
            row = conn.execute("SELECT 1 AS ok").fetchone()
            return bool(row and row["ok"] == 1)
