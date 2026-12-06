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
    BookingAmountMismatch,
    BookingDiffPending,
    BookingItemNotFound,
    ConfirmationMismatch,
    CumulativeOffsetExceeded,
    DuplicateProject,
    InvalidBlueData,
    RedAlreadyExists,
    RedNotFound,
    SeqConflict,
)
from .money import split_red_allocations
from .schemas import (
    AllocationDiffIn,
    BlueInvoiceIn,
    BlueItemsUpdate,
    BookingItemIn,
    RedAmountUpdate,
    RedInvoiceIn,
)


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
        # 若既有红票累计冲减超过新蓝票总额，recompute 抛错 -> 整事务回滚；
        # 若重算改变已入账登记分项且未带相符确认清单，同样整体退回。
        _recompute_allocations(conn, blue_no, payload.confirmations)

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

        # 权威重算：再次校验累计、重建该蓝票的全部分项，并对已入账登记做差异闸门。
        _recompute_allocations(conn, blue_no, payload.confirmations)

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
        # 更正可能使累计超冲或改变排序权重 -> 全量重算；
        # 已登记分项变化时须财务确认；失败则回滚更正。
        _recompute_allocations(conn, blue_no, payload.confirmations)

    return get_blue_invoice(db, blue_no)


def register_booking(
    db: Database, red_no: str, project_no: str, payload: BookingItemIn
) -> dict[str, Any]:
    """按红票号 + 项目号登记（upsert）数仓已入账冲减额。

    登记额必须与该红票该项目的现行拆分额相符，否则 409 退回且不写入；
    红票不存在 -> 404；红票存在但现行拆分中没有该项目 -> 404。
    """
    ts = _now()
    with db.write_tx() as conn:
        red = conn.execute(
            "SELECT red_no, blue_no FROM red_invoices WHERE red_no = ?", (red_no,)
        ).fetchone()
        if red is None:
            raise RedNotFound(red_no)
        blue_no = str(red["blue_no"])

        alloc = conn.execute(
            "SELECT allocated_cents FROM red_allocations WHERE red_no = ? AND project_no = ?",
            (red_no, project_no),
        ).fetchone()
        if alloc is None:
            raise BookingItemNotFound(red_no, project_no)
        current = int(alloc["allocated_cents"])
        if payload.booked_cents != current:
            raise BookingAmountMismatch(red_no, project_no, payload.booked_cents, current)

        existing = conn.execute(
            "SELECT 1 FROM booking_registrations WHERE red_no = ? AND project_no = ?",
            (red_no, project_no),
        ).fetchone()
        if existing is None:
            conn.execute(
                """
                INSERT INTO booking_registrations
                    (red_no, blue_no, project_no, booked_cents, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (red_no, blue_no, project_no, payload.booked_cents, ts, ts),
            )
        else:
            conn.execute(
                """
                UPDATE booking_registrations
                SET booked_cents = ?, updated_at = ?
                WHERE red_no = ? AND project_no = ?
                """,
                (payload.booked_cents, ts, red_no, project_no),
            )

    return _get_booking_list(db, red_no)


def list_bookings(db: Database, red_no: str) -> dict[str, Any]:
    with db.read_tx() as conn:
        red = conn.execute(
            "SELECT red_no, blue_no FROM red_invoices WHERE red_no = ?", (red_no,)
        ).fetchone()
        if red is None:
            raise RedNotFound(red_no)
    return _get_booking_list(db, red_no)


def _get_booking_list(db: Database, red_no: str) -> dict[str, Any]:
    with db.read_tx() as conn:
        red = conn.execute(
            "SELECT red_no, blue_no FROM red_invoices WHERE red_no = ?", (red_no,)
        ).fetchone()
        if red is None:  # pragma: no cover - 外层已校验
            raise RedNotFound(red_no)
        rows = conn.execute(
            """
            SELECT br.red_no, br.project_no, br.booked_cents, br.created_at, br.updated_at,
                   ra.allocated_cents AS current_allocated_cents
            FROM booking_registrations br
            JOIN red_allocations ra
              ON ra.red_no = br.red_no AND ra.project_no = br.project_no
            WHERE br.red_no = ?
            ORDER BY ra.item_sort ASC, br.project_no ASC
            """,
            (red_no,),
        ).fetchall()
        return {
            "red_no": str(red["red_no"]),
            "blue_no": str(red["blue_no"]),
            "booked_items": [
                {
                    "red_no": str(r["red_no"]),
                    "project_no": str(r["project_no"]),
                    "booked_cents": int(r["booked_cents"]),
                    "current_allocated_cents": int(r["current_allocated_cents"]),
                    "created_at": str(r["created_at"]),
                    "updated_at": str(r["updated_at"]),
                }
                for r in rows
            ],
        }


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
            "booked_items": _load_booked_items(conn, red_no),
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


def _load_booked_items(conn: Any, red_no: str) -> list[dict[str, Any]]:
    """读取单张红票的已入账登记（调用方持有事务，join 现行拆分供对照）。"""
    rows = conn.execute(
        """
        SELECT br.red_no, br.project_no, br.booked_cents, br.created_at, br.updated_at,
               ra.allocated_cents AS current_allocated_cents
        FROM booking_registrations br
        JOIN red_allocations ra
          ON ra.red_no = br.red_no AND ra.project_no = br.project_no
        WHERE br.red_no = ?
        ORDER BY ra.item_sort ASC, br.project_no ASC
        """,
        (red_no,),
    ).fetchall()
    return [
        {
            "red_no": str(r["red_no"]),
            "project_no": str(r["project_no"]),
            "booked_cents": int(r["booked_cents"]),
            "current_allocated_cents": int(r["current_allocated_cents"]),
            "created_at": str(r["created_at"]),
            "updated_at": str(r["updated_at"]),
        }
        for r in rows
    ]


def _recompute_allocations(
    conn: Any,
    blue_no: str,
    confirmations: list[AllocationDiffIn] | None = None,
) -> None:
    """按 seq 升序对蓝票下全部红票重新拆分并重建分项表（调用方持有写事务）。

    已入账登记闸门（晚到红票场景）：
    - 先在内存中算出重算后的全新分项，再与 ``booking_registrations`` 逐项比对；
    - 已登记分项金额未变 -> 照常入仓；
    - 已登记分项金额改变或分项被移除 -> 未带确认清单时抛 ``BookingDiffPending``
      整体回滚，并附完整差异（红票号、项目号、旧/新金额，移除标 missing）；
    - 带了确认清单时，清单必须与本次重算差异完全相符，否则抛
      ``ConfirmationMismatch`` 回滚；相符则票据、拆分明细、登记额一起更新，
      被移除分项的登记同步注销。
    """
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
        raise CumulativeOffsetExceeded(
            blue_no=blue_no,
            blue_total_cents=blue_total,
            existing_offset_cents=red_total,  # 含触发本次变更的那张红票的新值
            submitted_amount_cents=0,
            new_total_offset_cents=red_total,
        )

    # ---- 1) 内存中按开票顺序重算全部红票（先不动库里的旧分项） ----
    remaining: dict[str, int] = {
        str(it["project_no"]): int(it["amount_cents"]) for it in item_rows
    }
    sort_of = {str(it["project_no"]): int(it["item_sort"]) for it in item_rows}
    # planned[red_no][project_no] = Allocation
    planned: dict[str, dict[str, Any]] = {}
    for red in red_rows:
        red_no = str(red["red_no"])
        amount = int(red["amount_cents"])
        weights = [(pno, remaining[pno]) for pno in remaining]
        allocations = split_red_allocations(weights, amount)
        planned[red_no] = {a.project_no: a for a in allocations}
        for alloc in allocations:
            remaining[alloc.project_no] -= alloc.allocated_cents
        if any(v < 0 for v in remaining.values()):  # 理论不可达
            raise RuntimeError(f"蓝票 {blue_no} 项目剩余金额出现负数")

    # ---- 2) 与已入账登记逐项比对，构造权威差异清单 ----
    booking_rows = conn.execute(
        """
        SELECT red_no, project_no, booked_cents
        FROM booking_registrations
        WHERE blue_no = ?
        """,
        (blue_no,),
    ).fetchall()
    old_alloc_rows = conn.execute(
        "SELECT red_no, project_no, allocated_cents FROM red_allocations WHERE blue_no = ?",
        (blue_no,),
    ).fetchall()
    old_amount = {
        (str(r["red_no"]), str(r["project_no"])): int(r["allocated_cents"])
        for r in old_alloc_rows
    }
    seq_of = {str(r["red_no"]): int(r["seq"]) for r in red_rows}

    diffs: list[dict[str, Any]] = []
    for row in booking_rows:
        red_no = str(row["red_no"])
        project_no = str(row["project_no"])
        booked = int(row["booked_cents"])
        new_alloc = planned.get(red_no, {}).get(project_no)
        new_amount = None if new_alloc is None else int(new_alloc.allocated_cents)
        # 旧额取重算前的现行分项；登记不变量保证其与 booked_cents 相等。
        old_value = old_amount.get((red_no, project_no), booked)
        if new_amount is None:
            diffs.append(
                {
                    "red_no": red_no,
                    "project_no": project_no,
                    "old_amount_cents": old_value,
                    "new_amount_cents": None,
                    "status": "missing",
                }
            )
        elif new_amount != old_value:
            diffs.append(
                {
                    "red_no": red_no,
                    "project_no": project_no,
                    "old_amount_cents": old_value,
                    "new_amount_cents": new_amount,
                    "status": "changed",
                }
            )
    diffs.sort(key=lambda d: (seq_of.get(d["red_no"], 1 << 30), d["red_no"], d["project_no"]))

    # ---- 3) 差异闸门：没确认就退回；确认清单必须与差异完全相符 ----
    # 注意区分 None（未带确认字段）与 []（显式空清单）：有差异时空清单属于确认不符。
    if diffs:
        if confirmations is None:
            raise BookingDiffPending(blue_no, diffs)
        _verify_confirmations(blue_no, confirmations, diffs)
    elif confirmations:
        # 本次重算没有任何登记差异，却提交了非空确认清单，同样不满足“完全相符”。
        raise ConfirmationMismatch(
            blue_no=blue_no,
            reason="本次重算不存在已登记分项差异，不应提交确认清单",
            expected_diffs=[],
            submitted_count=len(confirmations),
        )

    # ---- 4) 落库新分项 ----
    conn.execute("DELETE FROM red_allocations WHERE blue_no = ?", (blue_no,))
    for red in red_rows:
        red_no = str(red["red_no"])
        for project_no, alloc in planned[red_no].items():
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
                    project_no,
                    sort_of[project_no],
                    alloc.base_cents,
                    alloc.remainder_cents,
                    alloc.bonus_cents,
                    alloc.allocated_cents,
                ),
            )

    # ---- 5) 按确认过的差异同步登记额；移除分项注销登记 ----
    ts = _now()
    for diff in diffs:
        if diff["status"] == "missing" or diff["new_amount_cents"] is None:
            conn.execute(
                "DELETE FROM booking_registrations WHERE red_no = ? AND project_no = ?",
                (diff["red_no"], diff["project_no"]),
            )
        else:
            conn.execute(
                """
                UPDATE booking_registrations
                SET booked_cents = ?, updated_at = ?
                WHERE red_no = ? AND project_no = ?
                """,
                (diff["new_amount_cents"], ts, diff["red_no"], diff["project_no"]),
            )

    conn.execute(
        "UPDATE blue_invoices SET revision = revision + 1, updated_at = ? WHERE blue_no = ?",
        (ts, blue_no),
    )


def _verify_confirmations(
    blue_no: str,
    confirmations: list[AllocationDiffIn],
    expected_diffs: list[dict[str, Any]],
) -> None:
    """确认清单必须与重算差异在键集合和旧/新金额上完全相符，否则整体退回。"""
    seen: set[tuple[str, str]] = set()
    submitted: list[tuple[str, str, int, int | None]] = []
    for item in confirmations:
        key = (item.red_no, item.project_no)
        if key in seen:
            raise ConfirmationMismatch(
                blue_no,
                reason=f"确认清单存在重复分项: {item.red_no}/{item.project_no}",
                expected_diffs=expected_diffs,
                submitted_count=len(confirmations),
            )
        seen.add(key)
        submitted.append(
            (item.red_no, item.project_no, item.old_amount_cents, item.new_amount_cents)
        )

    expected = {
        (d["red_no"], d["project_no"]): (d["old_amount_cents"], d["new_amount_cents"])
        for d in expected_diffs
    }
    submitted_map = {(r, p): (old, new) for r, p, old, new in submitted}

    if len(submitted_map) != len(expected):
        raise ConfirmationMismatch(
            blue_no,
            reason=f"确认分项数量不符：提交 {len(submitted_map)} 项，实际差异 {len(expected)} 项",
            expected_diffs=expected_diffs,
            submitted_count=len(confirmations),
        )
    for key, (old_v, new_v) in submitted_map.items():
        if key not in expected:
            raise ConfirmationMismatch(
                blue_no,
                reason=f"确认了不在本次差异中的分项: {key[0]}/{key[1]}",
                expected_diffs=expected_diffs,
                submitted_count=len(confirmations),
            )
        if expected[key] != (old_v, new_v):
            raise ConfirmationMismatch(
                blue_no,
                reason=(
                    f"分项 {key[0]}/{key[1]} 的金额对不上："
                    f"提交 old={old_v}/new={new_v}，实际 old={expected[key][0]}/new={expected[key][1]}"
                ),
                expected_diffs=expected_diffs,
                submitted_count=len(confirmations),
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

    booking_rows = conn.execute(
        """
        SELECT br.red_no, br.project_no, br.booked_cents, br.created_at, br.updated_at,
               ra.allocated_cents AS current_allocated_cents, ra.item_sort
        FROM booking_registrations br
        JOIN red_allocations ra
          ON ra.red_no = br.red_no AND ra.project_no = br.project_no
        WHERE br.blue_no = ?
        ORDER BY ra.item_sort ASC, br.project_no ASC
        """,
        (blue_no,),
    ).fetchall()
    booked_by_red: dict[str, list[dict[str, Any]]] = {}
    for r in booking_rows:
        booked_by_red.setdefault(str(r["red_no"]), []).append(
            {
                "red_no": str(r["red_no"]),
                "project_no": str(r["project_no"]),
                "booked_cents": int(r["booked_cents"]),
                "current_allocated_cents": int(r["current_allocated_cents"]),
                "created_at": str(r["created_at"]),
                "updated_at": str(r["updated_at"]),
            }
        )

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
                "booked_items": booked_by_red.get(red_no, []),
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
