"""端到端 API 场景：蓝票录入、乱序报送、补录重算、冲突/超冲退回、更正、查询一致性。"""

from __future__ import annotations

import pytest


BLUE = "B-DEMO-001"
ITEMS = [
    {"project_no": "P01", "amount_cents": 40000},
    {"project_no": "P02", "amount_cents": 35000},
    {"project_no": "P03", "amount_cents": 25000},
]


def split_map(red_doc):
    return {item["project_no"]: item for item in red_doc["split_items"]}


def red_map(blue_doc):
    return {r["red_no"]: r for r in blue_doc["red_invoices"]}


def test_health(client):
    resp = client.get("/health")
    assert resp.status_code == 200
    assert resp.json()["status"] == "ok"


def test_blue_create_and_duplicate(client):
    resp = client.post("/api/blue-invoices", json={"blue_no": BLUE, "items": ITEMS})
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["blue_no"] == BLUE
    assert body["total_cents"] == 100000
    assert body["revision"] == 1
    assert [b["project_no"] for b in body["project_balances"]] == ["P01", "P02", "P03"]
    assert body["total_balance_cents"] == 100000

    dup = client.post("/api/blue-invoices", json={"blue_no": BLUE, "items": ITEMS})
    assert dup.status_code == 409
    assert dup.json()["error"]["code"] == "BLUE_ALREADY_EXISTS"


def test_red_requires_existing_blue(client):
    resp = client.post(
        "/api/red-invoices",
        json={"red_no": "R-X", "blue_no": "NO-SUCH-BLUE", "seq": 1, "amount_cents": 100},
    )
    assert resp.status_code == 404
    assert resp.json()["error"]["code"] == "BLUE_NOT_FOUND"


def seed_full_scenario(client):
    """录入 B-DEMO-001 并按 2、3、1 的乱序报送，返回补录完成后的快照。"""
    assert client.post("/api/blue-invoices", json={"blue_no": BLUE, "items": ITEMS}).status_code == 201

    # 先报序号 2、3（模拟红票先到、序号小的早开票后补录）
    r2 = client.post(
        "/api/red-invoices",
        json={"red_no": "RED-002", "blue_no": BLUE, "seq": 2, "amount_cents": 20000},
    )
    assert r2.status_code == 201, r2.text
    s2 = split_map(red_map(r2.json())["RED-002"])
    assert [s2[p]["allocated_cents"] for p in ("P01", "P02", "P03")] == [8000, 7000, 5000]

    r3 = client.post(
        "/api/red-invoices",
        json={"red_no": "RED-003", "blue_no": BLUE, "seq": 3, "amount_cents": 30000},
    )
    assert r3.status_code == 201, r3.text
    s3 = split_map(red_map(r3.json())["RED-003"])
    assert [s3[p]["allocated_cents"] for p in ("P01", "P02", "P03")] == [12000, 10500, 7500]

    # 补录序号 1 的早开红票 12345 分 -> 全量按序重算，出现余数补分
    r1 = client.post(
        "/api/red-invoices",
        json={"red_no": "RED-001", "blue_no": BLUE, "seq": 1, "amount_cents": 12345},
    )
    assert r1.status_code == 201, r1.text
    return r1.json()


def test_full_backfill_and_rounding_flow(client):
    doc = seed_full_scenario(client)

    assert [r["seq"] for r in doc["red_invoices"]] == [1, 2, 3]  # 按开票序号排序
    assert doc["revision"] == 4

    m1 = split_map(red_map(doc)["RED-001"])
    assert [m1[p]["allocated_cents"] for p in ("P01", "P02", "P03")] == [4938, 4321, 3086]
    assert (m1["P01"]["base_cents"], m1["P01"]["remainder_cents"], m1["P01"]["bonus_cents"]) == (4938, 0, 0)
    assert (m1["P02"]["base_cents"], m1["P02"]["remainder_cents"], m1["P02"]["bonus_cents"]) == (4320, 75000, 1)
    assert (m1["P03"]["base_cents"], m1["P03"]["remainder_cents"], m1["P03"]["bonus_cents"]) == (3086, 25000, 0)

    m2 = split_map(red_map(doc)["RED-002"])
    assert [m2[p]["allocated_cents"] for p in ("P01", "P02", "P03")] == [8000, 7000, 5000]
    assert (m2["P02"]["base_cents"], m2["P02"]["remainder_cents"], m2["P02"]["bonus_cents"]) == (6999, 82655, 1)
    assert (m2["P03"]["base_cents"], m2["P03"]["remainder_cents"], m2["P03"]["bonus_cents"]) == (5000, 5000, 0)

    m3 = split_map(red_map(doc)["RED-003"])
    assert [m3[p]["allocated_cents"] for p in ("P01", "P02", "P03")] == [12000, 10500, 7500]
    assert (m3["P02"]["base_cents"], m3["P02"]["remainder_cents"], m3["P02"]["bonus_cents"]) == (10499, 60155, 1)
    assert (m3["P03"]["base_cents"], m3["P03"]["remainder_cents"], m3["P03"]["bonus_cents"]) == (7500, 7500, 0)

    balances = {b["project_no"]: b for b in doc["project_balances"]}
    assert [balances[p]["balance_cents"] for p in ("P01", "P02", "P03")] == [15062, 13179, 9414]
    assert doc["total_offset_cents"] == 62345
    assert doc["total_balance_cents"] == 37655

    # 所有恒等式
    for red in doc["red_invoices"]:
        assert sum(i["allocated_cents"] for i in red["split_items"]) == red["amount_cents"]
        assert red["split_total_cents"] == red["amount_cents"]
    for b in doc["project_balances"]:
        assert b["balance_cents"] == b["blue_amount_cents"] - b["offset_cents"]
    assert sum(b["balance_cents"] for b in doc["project_balances"]) == doc["total_balance_cents"]


def test_conflicts_and_overoffset_are_rejected_without_state_change(client):
    client.post("/api/blue-invoices", json={"blue_no": BLUE, "items": ITEMS})
    client.post("/api/red-invoices", json={"red_no": "RED-001", "blue_no": BLUE, "seq": 1, "amount_cents": 12345})
    committed = client.get(f"/api/blue-invoices/{BLUE}").json()
    assert committed["revision"] == 2

    # 序号冲突：同 (蓝票, seq=1) 换红票号
    seq_conflict = client.post(
        "/api/red-invoices",
        json={"red_no": "RED-BAD-SEQ", "blue_no": BLUE, "seq": 1, "amount_cents": 100},
    )
    assert seq_conflict.status_code == 409
    err = seq_conflict.json()["error"]
    assert err["code"] == "SEQ_CONFLICT"
    assert err["details"]["existing_red_no"] == "RED-001"

    # 红票号重复
    dup_red = client.post(
        "/api/red-invoices",
        json={"red_no": "RED-001", "blue_no": BLUE, "seq": 9, "amount_cents": 100},
    )
    assert dup_red.status_code == 409
    assert dup_red.json()["error"]["code"] == "RED_NO_CONFLICT"

    # 累计超冲：已冲 12345，再报 90000 -> 102345 > 100000
    over = client.post(
        "/api/red-invoices",
        json={"red_no": "RED-BAD-OVER", "blue_no": BLUE, "seq": 2, "amount_cents": 90000},
    )
    assert over.status_code == 409
    oerr = over.json()["error"]
    assert oerr["code"] == "CUMULATIVE_OFFSET_EXCEEDED"
    assert oerr["details"]["new_total_offset_cents"] == 102345
    assert oerr["details"]["limit_exceeded_cents"] == 2345

    # 退回后仍按原数据供数：快照与失败前逐字节一致（时间戳/版本均未变）
    after = client.get(f"/api/blue-invoices/{BLUE}").json()
    assert after == committed
    assert after["revision"] == 2
    assert [r["red_no"] for r in after["red_invoices"]] == ["RED-001"]


def test_exact_full_offset_boundary_then_one_more_rejected(client):
    blue = "B-FULL"
    client.post("/api/blue-invoices", json={"blue_no": blue, "items": [{"project_no": "P1", "amount_cents": 10000}]})
    first = client.post("/api/red-invoices", json={"red_no": "R-F1", "blue_no": blue, "seq": 1, "amount_cents": 6000})
    assert first.status_code == 201
    second = client.post("/api/red-invoices", json={"red_no": "R-F2", "blue_no": blue, "seq": 2, "amount_cents": 4000})
    assert second.status_code == 201
    doc = second.json()
    assert doc["total_balance_cents"] == 0
    assert doc["project_balances"][0]["balance_cents"] == 0

    extra = client.post("/api/red-invoices", json={"red_no": "R-F3", "blue_no": blue, "seq": 3, "amount_cents": 1})
    assert extra.status_code == 409
    assert extra.json()["error"]["code"] == "CUMULATIVE_OFFSET_EXCEEDED"


def test_correction_by_red_no_updates_downstream(client):
    # 复用完整场景，更正 RED-001 金额 12345 -> 12346，补分归属从 P02 迁到 P03，后续分项随之变化
    seed_full_scenario(client)

    resp = client.put(
        "/api/red-invoices/RED-001", json={"amount_cents": 12346}
    )
    assert resp.status_code == 200, resp.text
    doc = resp.json()
    assert doc["revision"] == 5

    m1 = split_map(red_map(doc)["RED-001"])
    assert [m1[p]["allocated_cents"] for p in ("P01", "P02", "P03")] == [4938, 4321, 3087]
    assert (m1["P03"]["base_cents"], m1["P03"]["remainder_cents"], m1["P03"]["bonus_cents"]) == (3086, 50000, 1)
    assert m1["P02"]["bonus_cents"] == 0

    m2 = split_map(red_map(doc)["RED-002"])
    assert [m2[p]["allocated_cents"] for p in ("P01", "P02", "P03")] == [8000, 7000, 5000]
    assert (m2["P02"]["base_cents"], m2["P02"]["bonus_cents"]) == (7000, 0)
    assert (m2["P03"]["base_cents"], m2["P03"]["remainder_cents"], m2["P03"]["bonus_cents"]) == (4999, 77654, 1)

    m3 = split_map(red_map(doc)["RED-003"])
    assert [m3[p]["allocated_cents"] for p in ("P01", "P02", "P03")] == [12000, 10500, 7500]
    assert (m3["P03"]["base_cents"], m3["P03"]["remainder_cents"], m3["P03"]["bonus_cents"]) == (7499, 52654, 1)

    balances = {b["project_no"]: b["balance_cents"] for b in doc["project_balances"]}
    assert balances == {"P01": 15062, "P02": 13179, "P03": 9413}
    assert doc["total_offset_cents"] == 62346


def test_correction_over_offset_rolls_back(client):
    blue = "B-CORR"
    client.post("/api/blue-invoices", json={"blue_no": blue, "items": [{"project_no": "P1", "amount_cents": 10000}]})
    client.post("/api/red-invoices", json={"red_no": "R-C1", "blue_no": blue, "seq": 1, "amount_cents": 6000})
    before = client.get(f"/api/blue-invoices/{blue}").json()

    bad = client.put("/api/red-invoices/R-C1", json={"amount_cents": 10001})
    assert bad.status_code == 409
    assert bad.json()["error"]["code"] == "CUMULATIVE_OFFSET_EXCEEDED"

    after = client.get(f"/api/blue-invoices/{blue}").json()
    assert after == before
    assert red_map(after)["R-C1"]["amount_cents"] == 6000


def test_tie_break_api_scenario(client):
    blue = "B-TIE"
    resp = client.post(
        "/api/blue-invoices",
        json={"blue_no": blue, "items": [
            {"project_no": "B", "amount_cents": 200},
            {"project_no": "A", "amount_cents": 200},
        ]},
    )
    assert resp.status_code == 201
    red = client.post(
        "/api/red-invoices",
        json={"red_no": "R-TIE", "blue_no": blue, "seq": 1, "amount_cents": 1},
    )
    assert red.status_code == 201
    doc = red.json()
    m = split_map(red_map(doc)["R-TIE"])
    # 录入顺序为 B,A；同余按项目号升序 -> A 得这 1 分
    assert [i["project_no"] for i in red_map(doc)["R-TIE"]["split_items"]] == ["B", "A"]
    assert m["B"]["allocated_cents"] == 0
    assert m["A"]["allocated_cents"] == 1


def test_blue_items_replacement_and_failed_replacement_rollback(client):
    blue = "B-UPD"
    client.post(
        "/api/blue-invoices",
        json={"blue_no": blue, "items": [
            {"project_no": "P1", "amount_cents": 1000},
            {"project_no": "P2", "amount_cents": 1000},
        ]},
    )
    client.post("/api/red-invoices", json={"red_no": "R-U1", "blue_no": blue, "seq": 1, "amount_cents": 1000})

    ok = client.put(
        f"/api/blue-invoices/{blue}",
        json={"items": [
            {"project_no": "P1", "amount_cents": 800},
            {"project_no": "P2", "amount_cents": 1200},
        ]},
    )
    assert ok.status_code == 200, ok.text
    doc = ok.json()
    m = split_map(red_map(doc)["R-U1"])
    assert [m["P1"]["allocated_cents"], m["P2"]["allocated_cents"]] == [400, 600]

    # 新蓝票总额 100 < 既有红票 1000 -> 拒绝并回滚到上一版
    bad = client.put(
        f"/api/blue-invoices/{blue}",
        json={"items": [{"project_no": "P1", "amount_cents": 100}]},
    )
    assert bad.status_code == 409
    assert bad.json()["error"]["code"] == "CUMULATIVE_OFFSET_EXCEEDED"

    after = client.get(f"/api/blue-invoices/{blue}").json()
    assert [(i["project_no"], i["amount_cents"]) for i in after["items"]] == [("P1", 800), ("P2", 1200)]
    m2 = split_map(red_map(after)["R-U1"])
    assert [m2["P1"]["allocated_cents"], m2["P2"]["allocated_cents"]] == [400, 600]


def test_query_single_red_and_list_and_404s(client):
    client.post("/api/blue-invoices", json={"blue_no": BLUE, "items": ITEMS})
    client.post("/api/red-invoices", json={"red_no": "R-Q", "blue_no": BLUE, "seq": 1, "amount_cents": 1000})

    red = client.get("/api/red-invoices/R-Q")
    assert red.status_code == 200
    body = red.json()
    assert body["red_no"] == "R-Q" and body["blue_no"] == BLUE
    assert sum(i["allocated_cents"] for i in body["split_items"]) == 1000

    missing_red = client.get("/api/red-invoices/NOPE")
    assert missing_red.status_code == 404
    assert missing_red.json()["error"]["code"] == "RED_NOT_FOUND"

    missing_blue = client.get("/api/blue-invoices/NOPE-BLUE")
    assert missing_blue.status_code == 404
    assert missing_blue.json()["error"]["code"] == "BLUE_NOT_FOUND"

    listing = client.get("/api/blue-invoices")
    assert listing.status_code == 200
    rows = listing.json()
    assert any(r["blue_no"] == BLUE and r["red_count"] == 1 for r in rows)


@pytest.mark.parametrize("payload", [
    {"blue_no": "B", "items": []},
    {"blue_no": "B", "items": [{"project_no": "P1", "amount_cents": 1.5}]},
    {"blue_no": "B", "items": [{"project_no": "P1", "amount_cents": "100"}]},
    {"blue_no": "B", "items": [{"project_no": "P1", "amount_cents": -1}]},
    {"blue_no": "B", "items": [{"project_no": "P1", "amount_cents": True}]},
])
def test_blue_validation_errors(client, payload):
    resp = client.post("/api/blue-invoices", json=payload)
    assert resp.status_code == 422


def test_duplicate_project_in_blue_payload_rejected(client):
    resp = client.post(
        "/api/blue-invoices",
        json={"blue_no": "B-DUP", "items": [
            {"project_no": "P1", "amount_cents": 100},
            {"project_no": "P1", "amount_cents": 200},
        ]},
    )
    assert resp.status_code == 400
    assert resp.json()["error"]["code"] == "DUPLICATE_PROJECT"


def test_zero_total_blue_rejected(client):
    resp = client.post(
        "/api/blue-invoices",
        json={"blue_no": "B-ZERO", "items": [{"project_no": "P1", "amount_cents": 0}]},
    )
    assert resp.status_code == 400
    assert resp.json()["error"]["code"] == "INVALID_BLUE_DATA"


@pytest.mark.parametrize("amount", [0, -5, 12.3, "100", True])
def test_red_amount_must_be_positive_integer_cents(client, amount):
    client.post("/api/blue-invoices", json={"blue_no": "B-V", "items": [{"project_no": "P1", "amount_cents": 10000}]})
    resp = client.post(
        "/api/red-invoices",
        json={"red_no": "R-V", "blue_no": "B-V", "seq": 1, "amount_cents": amount},
    )
    assert resp.status_code == 422


def test_seq_must_be_positive_int(client):
    client.post("/api/blue-invoices", json={"blue_no": "B-S", "items": [{"project_no": "P1", "amount_cents": 10000}]})
    resp = client.post(
        "/api/red-invoices",
        json={"red_no": "R-S", "blue_no": "B-S", "seq": 0, "amount_cents": 100},
    )
    assert resp.status_code == 422
