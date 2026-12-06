"""业务编排：蓝票入仓、红票报送/更正、全量重算与一致性查询。

关键不变量：
- 每张红票的项目拆分由“该蓝票全部红票按 seq 升序”确定性重算得到，
  因此补录早开红票、按红票号更正金额后，所有后续分项都会同步更新；
- 所有写入都在单个 SQLite 立即写事务内完成“校验 + 变更 + 重算”，
  任一业务规则失败即 ROLLBACK，库里仍保留上一个已提交结果；
- 查询在单个读事务内取蓝票、项目、红票与拆分，明细与余额来自同一快照。
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from .db import Database
from .errors import (
    BlueAlreadyExists,
    BlueNotFound,
    CumulativeOffsetExceeded,
    DuplicateProject,
    InvalidBlueData,
    RedAlreadyExists,
    RedNotFound,
    SeqConflict,
)
from .money import split_red_allocations
from .schemas import BlueInvoiceIn, BlueItemsUpdate, RedAmountUpdate, RedInvoiceIn


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


# ---------------------------------------------------------------------------
# 写入
# ---------------------------------------------------------------------------


def create_blue_invoice(db: Database, payload: BlueInvoiceIn) -> dict[str, Any]:
    blue_no = payload.blue_no
    _validate_items(payload.items)
    total = sum(item.amount_cents for item in payload.items)
    if total <= 0:
        raise InvalidBlueData("蓝票项目金额合计必须大于 0")

    ts = _now()
    with db.write_tx() as conn:
        exists = conn.execute(
            "SELECT 1 FROM blue_invoices WHERE blue_no = ?", (blue_no,)
        ).fetchone()
        if exists is not None:
            raise BlueAlreadyExists(blue_no)

        conn.execute(
            """
            INSERT INTO blue_invoices
                (blue_no, total_cents, revision, created_at, updated_at)
            VALUES (?, ?, 1, ?, ?)
            """,
            (blue_no, total, ts, ts),
        )
        for sort, item in enumerate(payload.items):
            conn.execute(
                """
                INSERT INTO blue_items (blue_no, project_no, amount_cents, item_sort)
                VALUES (?, ?, ?, ?)
                """,
                (blue_no, item.project_no, item.amount_cents, sort),
            )

    return get_blue_invoice(db, blue_no)


def replace_blue_items(
    db: Database, blue_no: str, payload: BlueItemsUpdate
) -> dict[str, Any]:
    """更正蓝票项目金额（整体替换明细），并按新数据重算全部红票拆分。"""
    _validate_items(payload.items)
    total = sum(item.amount_cents for item in payload.items)
    if total <= 0:
        raise InvalidBlueData("蓝票项目金额合计必须大于 0")

    ts = _now()
    with db.write_tx() as conn:
        blue = conn.execute(
            "SELECT blue_no FROM blue_invoices WHERE blue_no = ?", (blue_no,)
        ).fetchone()
        if blue is None:
            raise BlueNotFound(blue_no)

        conn.execute("DELETE FROM blue_items WHERE blue_no = ?", (blue_no,))
        for sort, item in enumerate(payload.items):
            conn.execute(
                """
                INSERT INTO blue_items (blue_no, project_no, amount_cents, item_sort)
                VALUES (?, ?, ?, ?)
                """,
                (blue_no, item.project_no, item.amount_cents, sort),
            )
        conn.execute(
            "UPDATE blue_invoices SET total_cents = ?, updated_at = ? WHERE blue_no = ?",
            (total, ts, blue_no),
        )
        # 若既有红票累计冲减超过新蓝票总额，recompute 抛错 -> 整事务回滚。
        _recompute_allocations(conn, blue_no)

    return get_blue_invoice(db, blue_no)


def report_red_invoice(db: Database, payload: RedInvoiceIn) -> dict[str, Any]:
    blue_no = payload.blue_no
    red_no = payload.red_no

    with db.write_tx() as conn:
        blue = conn.execute(
            "SELECT blue_no, total_cents FROM blue_invoices WHERE blue_no = ?",
            (blue_no,),
        ).fetchone()
        if blue is None:
            raise BlueNotFound(blue_no)
        blue_total = int(blue["total_cents"])

        red_exists = conn.execute(
            "SELECT 1 FROM red_invoices WHERE red_no = ?", (red_no,)
        ).fetchone()
        if red_exists is not None:
            raise RedAlreadyExists(red_no)

        seq_owner = conn.execute(
            "SELECT red_no FROM red_invoices WHERE blue_no = ? AND seq = ?",
            (blue_no, payload.seq),
        ).fetchone()
        if seq_owner is not None:
            raise SeqConflict(blue_no, payload.seq, str(seq_owner["red_no"]))

        existing_offset = int(
            conn.execute(
                "SELECT COALESCE(SUM(amount_cents), 0) AS t FROM red_invoices WHERE blue_no = ?",
                (blue_no,),
            ).fetchone()["t"]
        )
        new_total = existing_offset + payload.amount_cents
        if new_total > blue_total:
            raise CumulativeOffsetExceeded(
                blue_no=blue_no,
                blue_total_cents=blue_total,
                existing_offset_cents=existing_offset,
                submitted_amount_cents=payload.amount_cents,
                new_total_offset_cents=new_total,
            )

        ts = _now()
        conn.execute(
            """
            INSERT INTO red_invoices
                (red_no, blue_no, seq, amount_cents, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (red_no, blue_no, payload.seq, payload.amount_cents, ts, ts),
        )

        # 权威重算：再次校验累计并重建该蓝票的全部分项。
        _recompute_allocations(conn, blue_no)

    return get_blue_invoice(db, blue_no)


def correct_red_amount(
    db: Database, red_no: str, payload: RedAmountUpdate
) -> dict[str, Any]:
    with db.write_tx() as conn:
        red = conn.execute(
            "SELECT red_no, blue_no FROM red_invoices WHERE red_no = ?", (red_no,)
        ).fetchone()
        if red is None:
            raise RedNotFound(red_no)
        blue_no = str(red["blue_no"])

        conn.execute(
            "UPDATE red_invoices SET amount_cents = ?, updated_at = ? WHERE red_no = ?",
            (payload.amount_cents, _now(), red_no),
        )
        # 更正可能使累计超冲或改变排序权重 -> 全量重算；失败则回滚更正。
        _recompute_allocations(conn, blue_no)

    return get_blue_invoice(db, blue_no)


# ---------------------------------------------------------------------------
# 查询（同一已提交快照）
# ---------------------------------------------------------------------------


def get_blue_invoice(db: Database, blue_no: str) -> dict[str, Any]:
    with db.read_tx() as conn:
        blue = conn.execute(
            "SELECT * FROM blue_invoices WHERE blue_no = ?", (blue_no,)
        ).fetchone()
        if blue is None:
            raise BlueNotFound(blue_no)
        return _build_blue_snapshot(conn, blue)


def list_blue_invoices(db: Database) -> list[dict[str, Any]]:
    with db.read_tx() as conn:
        rows = conn.execute(
            """
            SELECT b.blue_no, b.total_cents, b.revision, b.created_at, b.updated_at,
                   COUNT(r.red_no) AS red_count,
                   COALESCE(SUM(r.amount_cents), 0) AS total_offset_cents
            FROM blue_invoices b
            LEFT JOIN red_invoices r ON r.blue_no = b.blue_no
            GROUP BY b.blue_no
            ORDER BY b.created_at ASC, b.blue_no ASC
            """
        ).fetchall()
        return [
            {
                "blue_no": str(row["blue_no"]),
                "total_cents": int(row["total_cents"]),
                "revision": int(row["revision"]),
                "red_count": int(row["red_count"]),
                "total_offset_cents": int(row["total_offset_cents"]),
                "total_balance_cents": int(row["total_cents"])
                - int(row["total_offset_cents"]),
                "created_at": str(row["created_at"]),
                "updated_at": str(row["updated_at"]),
            }
            for row in rows
        ]


def get_red_invoice(db: Database, red_no: str) -> dict[str, Any]:
    with db.read_tx() as conn:
        red = conn.execute(
            "SELECT * FROM red_invoices WHERE red_no = ?", (red_no,)
        ).fetchone()
        if red is None:
            raise RedNotFound(red_no)
        alloc_rows = conn.execute(
            """
            SELECT project_no, base_cents, remainder_cents, bonus_cents, allocated_cents
            FROM red_allocations
            WHERE red_no = ?
            ORDER BY item_sort ASC, project_no ASC
            """,
            (red_no,),
        ).fetchall()
        split_items = [_split_item_dict(row) for row in alloc_rows]
        return {
            "red_no": str(red["red_no"]),
            "blue_no": str(red["blue_no"]),
            "seq": int(red["seq"]),
            "amount_cents": int(red["amount_cents"]),
            "created_at": str(red["created_at"]),
            "updated_at": str(red["updated_at"]),
            "split_items": split_items,
            "split_total_cents": sum(item["allocated_cents"] for item in split_items),
        }


# ---------------------------------------------------------------------------
# 内部实现
# ---------------------------------------------------------------------------


def _validate_items(items: list[Any]) -> None:
    seen: set[str] = set()
    for item in items:
        if item.project_no in seen:
            raise DuplicateProject(item.project_no)
        seen.add(item.project_no)


def _split_item_dict(row: Any) -> dict[str, Any]:
    return {
        "project_no": str(row["project_no"]),
        "base_cents": int(row["base_cents"]),
        "remainder_cents": int(row["remainder_cents"]),
        "bonus_cents": int(row["bonus_cents"]),
        "allocated_cents": int(row["allocated_cents"]),
    }


def _recompute_allocations(conn: Any, blue_no: str) -> None:
    """按 seq 升序对蓝票下全部红票重新拆分并重建分项表（调用方持有写事务）。"""
    blue = conn.execute(
        "SELECT total_cents FROM blue_invoices WHERE blue_no = ?", (blue_no,)
    ).fetchone()
    if blue is None:  # pragma: no cover - 外键与前置校验保证
        raise BlueNotFound(blue_no)
    blue_total = int(blue["total_cents"])

    item_rows = conn.execute(
        """
        SELECT project_no, amount_cents, item_sort
        FROM blue_items
        WHERE blue_no = ?
        ORDER BY item_sort ASC, project_no ASC
        """,
        (blue_no,),
    ).fetchall()
    if not item_rows:
        raise InvalidBlueData(f"蓝票 {blue_no} 没有任何项目明细")

    red_rows = conn.execute(
        """
        SELECT red_no, seq, amount_cents
        FROM red_invoices
        WHERE blue_no = ?
        ORDER BY seq ASC, red_no ASC
        """,
        (blue_no,),
    ).fetchall()

    red_total = sum(int(r["amount_cents"]) for r in red_rows)
    if red_total > blue_total:
        # 由更正/蓝票替换路径触发；抛出后外层事务回滚，旧数据保持不变。
        existing = red_total  # 含触发本次变更的那张红票的新值
        raise CumulativeOffsetExceeded(
            blue_no=blue_no,
            blue_total_cents=blue_total,
            existing_offset_cents=existing,
            submitted_amount_cents=0,
            new_total_offset_cents=red_total,
        )

    # 清空旧分项，按开票顺序逐张重算。
    conn.execute("DELETE FROM red_allocations WHERE blue_no = ?", (blue_no,))

    remaining: dict[str, int] = {
        str(it["project_no"]): int(it["amount_cents"]) for it in item_rows
    }
    sort_of = {str(it["project_no"]): int(it["item_sort"]) for it in item_rows}

    for red in red_rows:
        red_no = str(red["red_no"])
        amount = int(red["amount_cents"])
        weights = [(pno, remaining[pno]) for pno in remaining]
        allocations = split_red_allocations(weights, amount)

        for alloc in allocations:
            conn.execute(
                """
                INSERT INTO red_allocations
                    (red_no, blue_no, project_no, item_sort,
                     base_cents, remainder_cents, bonus_cents, allocated_cents)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    red_no,
                    blue_no,
                    alloc.project_no,
                    sort_of[alloc.project_no],
                    alloc.base_cents,
                    alloc.remainder_cents,
                    alloc.bonus_cents,
                    alloc.allocated_cents,
                ),
            )
            remaining[alloc.project_no] -= alloc.allocated_cents

        if any(v < 0 for v in remaining.values()):  # 理论不可达
            raise RuntimeError(f"蓝票 {blue_no} 项目剩余金额出现负数")

    conn.execute(
        "UPDATE blue_invoices SET revision = revision + 1, updated_at = ? WHERE blue_no = ?",
        (_now(), blue_no),
    )


def _build_blue_snapshot(conn: Any, blue: Any) -> dict[str, Any]:
    blue_no = str(blue["blue_no"])

    item_rows = conn.execute(
        """
        SELECT project_no, amount_cents
        FROM blue_items
        WHERE blue_no = ?
        ORDER BY item_sort ASC, project_no ASC
        """,
        (blue_no,),
    ).fetchall()
    items = [
        {"project_no": str(r["project_no"]), "amount_cents": int(r["amount_cents"])}
        for r in item_rows
    ]
    item_order = [it["project_no"] for it in items]
    blue_amount = {it["project_no"]: it["amount_cents"] for it in items}

    red_rows = conn.execute(
        """
        SELECT red_no, seq, amount_cents, created_at, updated_at
        FROM red_invoices
        WHERE blue_no = ?
        ORDER BY seq ASC, red_no ASC
        """,
        (blue_no,),
    ).fetchall()

    alloc_rows = conn.execute(
        """
        SELECT ra.red_no, ra.project_no, ra.base_cents, ra.remainder_cents,
               ra.bonus_cents, ra.allocated_cents
        FROM red_allocations ra
        JOIN red_invoices ri ON ri.red_no = ra.red_no
        WHERE ra.blue_no = ?
        ORDER BY ri.seq ASC, ra.item_sort ASC, ra.project_no ASC
        """,
        (blue_no,),
    ).fetchall()

    alloc_by_red: dict[str, list[dict[str, Any]]] = {str(r["red_no"]): [] for r in red_rows}
    offset: dict[str, int] = {p: 0 for p in item_order}
    for row in alloc_rows:
        red_no = str(row["red_no"])
        item = _split_item_dict(row)
        alloc_by_red.setdefault(red_no, []).append(item)
        offset[item["project_no"]] = offset.get(item["project_no"], 0) + item["allocated_cents"]

    red_docs: list[dict[str, Any]] = []
    total_offset = 0
    for r in red_rows:
        red_no = str(r["red_no"])
        split_items = alloc_by_red.get(red_no, [])
        split_total = sum(it["allocated_cents"] for it in split_items)
        total_offset += int(r["amount_cents"])
        red_docs.append(
            {
                "red_no": red_no,
                "blue_no": blue_no,
                "seq": int(r["seq"]),
                "amount_cents": int(r["amount_cents"]),
                "created_at": str(r["created_at"]),
                "updated_at": str(r["updated_at"]),
                "split_items": split_items,
                "split_total_cents": split_total,
            }
        )

    balances = [
        {
            "project_no": p,
            "blue_amount_cents": blue_amount[p],
            "offset_cents": offset.get(p, 0),
            "balance_cents": blue_amount[p] - offset.get(p, 0),
        }
        for p in item_order
    ]

    blue_total = int(blue["total_cents"])
    return {
        "blue_no": blue_no,
        "total_cents": blue_total,
        "revision": int(blue["revision"]),
        "created_at": str(blue["created_at"]),
        "updated_at": str(blue["updated_at"]),
        "items": items,
        "red_invoices": red_docs,
        "project_balances": balances,
        "total_offset_cents": total_offset,
        "total_balance_cents": blue_total - total_offset,
    }
