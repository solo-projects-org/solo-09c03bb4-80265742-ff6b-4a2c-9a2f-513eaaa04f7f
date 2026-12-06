"""并发报送测试：进程内服务层并发 + HTTP(TestClient) 并发，均不得超冲/序号重复。"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor

from app import service
from app.schemas import BlueInvoiceIn, BlueItemIn, RedInvoiceIn


def _make_blue(db, blue_no="B-CONC", items=None):
    payload = BlueInvoiceIn(
        blue_no=blue_no,
        items=[BlueItemIn(project_no=p, amount_cents=a) for p, a in (items or [("P1", 60000), ("P2", 40000)])],
    )
    return service.create_blue_invoice(db, payload)


def test_service_layer_concurrent_reports_never_over_offset(db):
    _make_blue(db)

    def report(i: int):
        payload = RedInvoiceIn(
            red_no=f"R-CONC-{i:02d}",
            blue_no="B-CONC",
            seq=i + 1,  # 24 个不同序号
            amount_cents=5000,  # 24 * 5000 = 120000 > 蓝票 100000
        )
        try:
            service.report_red_invoice(db, payload)
            return ("ok", None)
        except Exception as exc:  # noqa: BLE001 - 并发结果分类
            return ("reject", getattr(exc, "code", type(exc).__name__))

    with ThreadPoolExecutor(max_workers=24) as pool:
        results = list(pool.map(report, range(24)))

    ok = [r for r in results if r[0] == "ok"]
    rejected = [r for r in results if r[0] == "reject"]
    assert len(ok) == 20  # 100000 / 5000 恰好 20 张
    assert len(rejected) == 4
    assert all(code == "CUMULATIVE_OFFSET_EXCEEDED" for _, code in rejected)

    doc = service.get_blue_invoice(db, "B-CONC")
    assert doc["total_offset_cents"] == 100000
    assert doc["total_balance_cents"] == 0
    assert {b["project_no"]: b["balance_cents"] for b in doc["project_balances"]} == {
        "P1": 0,
        "P2": 0,
    }
    assert len(doc["red_invoices"]) == 20
    for red in doc["red_invoices"]:
        assert sum(i["allocated_cents"] for i in red["split_items"]) == red["amount_cents"]
        assert all(i["allocated_cents"] >= 0 for i in red["split_items"])


def test_service_layer_concurrent_same_seq_only_one_wins(db):
    _make_blue(db, blue_no="B-SEQ", items=[("P1", 100000)])

    def report(i: int):
        payload = RedInvoiceIn(
            red_no=f"R-SEQ-{i:02d}",
            blue_no="B-SEQ",
            seq=7,  # 全部竞争同一开票序号
            amount_cents=100,
        )
        try:
            service.report_red_invoice(db, payload)
            return "ok"
        except Exception as exc:  # noqa: BLE001
            return getattr(exc, "code", type(exc).__name__)

    with ThreadPoolExecutor(max_workers=10) as pool:
        codes = list(pool.map(report, range(10)))

    assert codes.count("ok") == 1
    assert codes.count("SEQ_CONFLICT") == 9

    doc = service.get_blue_invoice(db, "B-SEQ")
    assert len(doc["red_invoices"]) == 1
    assert doc["red_invoices"][0]["seq"] == 7
    assert doc["total_offset_cents"] == 100


def test_http_concurrent_reports_no_over_offset(client):
    client.post(
        "/api/blue-invoices",
        json={"blue_no": "B-HTTP-CONC", "items": [
            {"project_no": "P1", "amount_cents": 60000},
            {"project_no": "P2", "amount_cents": 40000},
        ]},
    )

    def post(i: int):
        return client.post(
            "/api/red-invoices",
            json={
                "red_no": f"R-HC-{i:02d}",
                "blue_no": "B-HTTP-CONC",
                "seq": i + 1,
                "amount_cents": 5000,
            },
        )

    with ThreadPoolExecutor(max_workers=24) as pool:
        responses = list(pool.map(post, range(24)))

    statuses = [r.status_code for r in responses]
    assert statuses.count(201) == 20
    assert statuses.count(409) == 4
    codes = {r.json()["error"]["code"] for r in responses if r.status_code == 409}
    assert codes == {"CUMULATIVE_OFFSET_EXCEEDED"}

    doc = client.get("/api/blue-invoices/B-HTTP-CONC").json()
    assert doc["total_offset_cents"] == 100000
    assert doc["total_balance_cents"] == 0


def test_two_database_handles_same_file_still_serializes(tmp_path):
    """跨连接（模拟多进程）下 BEGIN IMMEDIATE + busy_timeout 也不能超冲。"""
    from app.db import Database

    path = str(tmp_path / "shared.sqlite")
    db1 = Database(path)
    db2 = Database(path)
    _make_blue(db1, blue_no="B-SHARED", items=[("P1", 100000)])

    def report(args):
        db, i, seq_base = args
        payload = RedInvoiceIn(
            red_no=f"R-SH-{seq_base}-{i:02d}",
            blue_no="B-SHARED",
            seq=seq_base + i,  # 两个连接各用独立序号段
            amount_cents=10000,
        )
        try:
            service.report_red_invoice(db, payload)
            return "ok"
        except Exception as exc:  # noqa: BLE001
            return getattr(exc, "code", type(exc).__name__)

    tasks = [(db1, i, 100) for i in range(6)] + [(db2, i, 200) for i in range(6)]
    with ThreadPoolExecutor(max_workers=12) as pool:
        codes = list(pool.map(report, tasks))

    assert codes.count("ok") == 10  # 10 * 10000 = 100000
    assert codes.count("CUMULATIVE_OFFSET_EXCEEDED") == 2
    doc = service.get_blue_invoice(db1, "B-SHARED")
    assert doc["total_offset_cents"] == 100000
    assert doc["project_balances"][0]["balance_cents"] == 0


def test_booking_guard_holds_across_two_database_handles(tmp_path):
    """跨连接（模拟多进程）：已登记分项的差异闸门与确认更新仍然串行正确。"""
    from app.db import Database
    from app.schemas import BookingItemIn, RedAmountUpdate

    path = str(tmp_path / "shared_booking.sqlite")
    db1 = Database(path)
    db2 = Database(path)
    _make_blue(db1, blue_no="B-BOOK-SHARED", items=[("P1", 700), ("P2", 300)])
    service.report_red_invoice(
        db1,
        RedInvoiceIn(red_no="R-BK", blue_no="B-BOOK-SHARED", seq=1, amount_cents=100),
    )
    # 100 按 [700,300] 恰好 [70,30]
    service.register_booking(db1, "R-BK", "P1", BookingItemIn(booked_cents=70))

    def correct(args):
        db, with_confirm = args
        payload = RedAmountUpdate(
            amount_cents=101,
            confirmations=(
                [{"red_no": "R-BK", "project_no": "P1",
                  "old_amount_cents": 70, "new_amount_cents": 71}]
                if with_confirm else None
            ),
        )
        try:
            service.correct_red_amount(db, "R-BK", payload)
            return "ok"
        except Exception as exc:  # noqa: BLE001
            return getattr(exc, "code", type(exc).__name__)

    # 两个独立句柄并发：一个带确认、一个不带；写锁串行化后结果必须自洽
    with ThreadPoolExecutor(max_workers=2) as pool:
        codes = list(pool.map(correct, [(db1, False), (db2, True)]))

    doc = service.get_blue_invoice(db1, "B-BOOK-SHARED")
    red = doc["red_invoices"][0]
    allocated = {i["project_no"]: i["allocated_cents"] for i in red["split_items"]}
    booked = {b["project_no"]: b["booked_cents"] for b in red["booked_items"]}
    if "ok" in codes:
        # 至少一笔成功 -> 金额已更正为 101，登记额随现行分项更新且恒等
        assert red["amount_cents"] == 101
        assert booked.get("P1") == allocated["P1"]
    else:
        # 都被退回（理论上带确认的一笔在锁内应有一次成功）-> 维持原数据
        assert red["amount_cents"] == 100
        assert allocated["P1"] == 70 and booked.get("P1") == 70
    # 任何情况下登记不变量成立
    for b in red["booked_items"]:
        assert b["booked_cents"] == b["current_allocated_cents"]
