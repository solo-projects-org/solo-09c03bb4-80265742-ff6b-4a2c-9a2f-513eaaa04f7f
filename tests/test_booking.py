"""晚到红票：已入账登记、重算差异闸门、确认清单与并发核对。

业务规则（需求）：
- 按红票号+项目号登记数仓已入账冲减额，金额必须与现行拆分明细相符；
- 补报红票/更正冲减额/替换蓝票项目仍按原规则（最大余数法）拆分；
- 已登记分项未变 -> 照常入仓；重算改变已登记分项 -> 先整体退回，
  列出红票号/项目号/旧新金额，移除分项标 missing，数据仍为重算前状态；
- 财务带确认清单重报，清单须与本次重算差异完全相符，
  票据、拆分明细、登记额才一起更新；确认移除的分项同时注销登记；
- 并发报送按实际提交时的状态核对，失败后继续供原数据。
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor

import pytest

BLUE = "B-BOOK"
ITEMS = [
    {"project_no": "P1", "amount_cents": 400},
    {"project_no": "P2", "amount_cents": 300},
    {"project_no": "P3", "amount_cents": 300},
]


def split_map(red_doc):
    return {i["project_no"]: i for i in red_doc["split_items"]}


def red_map(blue_doc):
    return {r["red_no"]: r for r in blue_doc["red_invoices"]}


def booking_map(red_doc):
    return {b["project_no"]: b for b in red_doc["booked_items"]}


def seed_blue_and_red(client, blue_no=BLUE, items=None, red_no="R1", seq=1, amount=100):
    client.post(
        "/api/blue-invoices",
        json={"blue_no": blue_no, "items": items or ITEMS},
    )
    resp = client.post(
        "/api/red-invoices",
        json={"red_no": red_no, "blue_no": blue_no, "seq": seq, "amount_cents": amount},
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


# --------------------------------------------------------------------------
# 登记：金额须与现行明细相符
# --------------------------------------------------------------------------


def test_register_booking_must_match_current_allocation(client):
    doc = seed_blue_and_red(client)
    # 100 按 [400,300,300] 恰好拆成 [40,30,30]
    assert [split_map(red_map(doc)["R1"])[p]["allocated_cents"] for p in ("P1", "P2", "P3")] == [40, 30, 30]

    ok = client.put("/api/red-invoices/R1/bookings/P1", json={"booked_cents": 40})
    assert ok.status_code == 200, ok.text
    items = ok.json()["booked_items"]
    assert len(items) == 1
    assert items[0]["project_no"] == "P1"
    assert items[0]["booked_cents"] == 40
    assert items[0]["current_allocated_cents"] == 40

    # 金额与现行拆分不符 -> 409，且不写入
    bad = client.put("/api/red-invoices/R1/bookings/P2", json={"booked_cents": 99})
    assert bad.status_code == 409
    err = bad.json()["error"]
    assert err["code"] == "BOOKING_AMOUNT_MISMATCH"
    assert err["details"] == {
        "red_no": "R1", "project_no": "P2", "booked_cents": 99, "current_allocated_cents": 30
    }
    listing = client.get("/api/red-invoices/R1/bookings").json()["booked_items"]
    assert {b["project_no"] for b in listing} == {"P1"}


def test_register_booking_allows_zero_and_upsert(client):
    # 同余场景：蓝票 B=200,A=200，1 分红票 -> B=0, A=1；0 分也应允许登记
    client.post("/api/blue-invoices", json={"blue_no": "B-TIE", "items": [
        {"project_no": "B", "amount_cents": 200}, {"project_no": "A", "amount_cents": 200}]})
    client.post("/api/red-invoices", json={"red_no": "RT", "blue_no": "B-TIE", "seq": 1, "amount_cents": 1})

    zero = client.put("/api/red-invoices/RT/bookings/B", json={"booked_cents": 0})
    assert zero.status_code == 200, zero.text
    assert zero.json()["booked_items"][0]["booked_cents"] == 0

    # 重复登记（upsert）同额 -> 200，仍只有一条
    again = client.put("/api/red-invoices/RT/bookings/B", json={"booked_cents": 0})
    assert again.status_code == 200
    assert len(again.json()["booked_items"]) == 1


def test_register_booking_not_found_paths(client):
    seed_blue_and_red(client)

    no_red = client.put("/api/red-invoices/NO-SUCH-RED/bookings/P1", json={"booked_cents": 1})
    assert no_red.status_code == 404
    assert no_red.json()["error"]["code"] == "RED_NOT_FOUND"

    no_project = client.put("/api/red-invoices/R1/bookings/NO-SUCH-PRJ", json={"booked_cents": 1})
    assert no_project.status_code == 404
    assert no_project.json()["error"]["code"] == "BOOKING_ITEM_NOT_FOUND"

    assert client.get("/api/red-invoices/NO-SUCH-RED/bookings").status_code == 404


def test_register_booking_validation_rejects_bad_amounts(client):
    seed_blue_and_red(client)
    for bad in (-1, 1.5, "40", True, None):
        resp = client.put("/api/red-invoices/R1/bookings/P1", json={"booked_cents": bad})
        assert resp.status_code == 422, (bad, resp.status_code, resp.text)


def test_booking_visible_in_red_detail_and_blue_snapshot(client):
    seed_blue_and_red(client)
    client.put("/api/red-invoices/R1/bookings/P1", json={"booked_cents": 40})

    detail = client.get("/api/red-invoices/R1").json()
    bm = booking_map(detail)
    assert set(bm) == {"P1"} and bm["P1"]["booked_cents"] == 40

    snap = client.get(f"/api/blue-invoices/{BLUE}").json()
    red = red_map(snap)["R1"]
    assert booking_map(red)["P1"]["booked_cents"] == 40

    # 列表接口
    listing = client.get("/api/red-invoices/R1/bookings").json()
    assert listing["red_no"] == "R1" and listing["blue_no"] == BLUE
    assert listing["booked_items"][0]["project_no"] == "P1"


# --------------------------------------------------------------------------
# 更正冲减额：已登记分项变化 -> 退回 + 差异清单；确认后一起更新
# --------------------------------------------------------------------------


def test_correction_blocked_when_booked_item_changes_and_lists_diffs(client):
    seed_blue_and_red(client)
    client.put("/api/red-invoices/R1/bookings/P1", json={"booked_cents": 40})
    client.put("/api/red-invoices/R1/bookings/P2", json={"booked_cents": 30})
    committed = client.get(f"/api/blue-invoices/{BLUE}").json()

    # 100 -> 101：base [40,30,30]，extra 1 落余数最大的 P1 -> [41,30,30]
    blocked = client.put("/api/red-invoices/R1", json={"amount_cents": 101})
    assert blocked.status_code == 409
    err = blocked.json()["error"]
    assert err["code"] == "BOOKING_DIFF_PENDING"
    # 仅登记过且真的变化的 P1 出现；P2 金额未变不出现；P3 未登记不出现
    assert err["details"]["diffs"] == [
        {"red_no": "R1", "project_no": "P1",
         "old_amount_cents": 40, "new_amount_cents": 41, "status": "changed"}
    ]

    # 失败后继续供原数据：快照逐字段不变，登记也不变
    after = client.get(f"/api/blue-invoices/{BLUE}").json()
    assert after == committed
    assert red_map(after)["R1"]["amount_cents"] == 100
    bk = booking_map(red_map(after)["R1"])
    assert bk["P1"]["booked_cents"] == 40 and bk["P2"]["booked_cents"] == 30


def test_correction_without_booked_change_commits_normally(client):
    # 登记一个重算后金额不变的分项：更正 100->101 时 P2 仍是 30
    seed_blue_and_red(client)
    client.put("/api/red-invoices/R1/bookings/P2", json={"booked_cents": 30})

    ok = client.put("/api/red-invoices/R1", json={"amount_cents": 101})
    assert ok.status_code == 200, ok.text
    red = red_map(ok.json())["R1"]
    assert [split_map(red)[p]["allocated_cents"] for p in ("P1", "P2", "P3")] == [41, 30, 30]
    # 登记分项未变，登记照常保留
    assert booking_map(red)["P2"]["booked_cents"] == 30


def test_confirmation_mismatch_is_rejected_and_keeps_state(client):
    seed_blue_and_red(client)
    client.put("/api/red-invoices/R1/bookings/P1", json={"booked_cents": 40})
    committed = client.get(f"/api/blue-invoices/{BLUE}").json()

    # 金额对不上
    bad1 = client.put("/api/red-invoices/R1", json={
        "amount_cents": 101,
        "confirmations": [{"red_no": "R1", "project_no": "P1",
                           "old_amount_cents": 40, "new_amount_cents": 99}],
    })
    assert bad1.status_code == 409
    e1 = bad1.json()["error"]
    assert e1["code"] == "CONFIRMATION_MISMATCH"
    # 权威差异随错误返回，财务可直接取用重报
    assert e1["details"]["expected_diffs"] == [
        {"red_no": "R1", "project_no": "P1", "old_amount_cents": 40,
         "new_amount_cents": 41, "status": "changed"}
    ]

    # 数量对不上（漏报）
    bad2 = client.put("/api/red-invoices/R1", json={"amount_cents": 101, "confirmations": []})
    assert bad2.status_code == 409
    assert bad2.json()["error"]["code"] == "CONFIRMATION_MISMATCH"

    # 多报（本次只有 1 项差异）
    bad3 = client.put("/api/red-invoices/R1", json={
        "amount_cents": 101,
        "confirmations": [
            {"red_no": "R1", "project_no": "P1", "old_amount_cents": 40, "new_amount_cents": 41},
            {"red_no": "R1", "project_no": "P2", "old_amount_cents": 30, "new_amount_cents": 30},
        ],
    })
    assert bad3.status_code == 409
    assert bad3.json()["error"]["code"] == "CONFIRMATION_MISMATCH"

    # 无差异却带清单：第一次确认成功后，再提交一份与现状不符的清单
    client.put("/api/red-invoices/R1", json={
        "amount_cents": 101,
        "confirmations": [{"red_no": "R1", "project_no": "P1",
                           "old_amount_cents": 40, "new_amount_cents": 41}],
    })  # 先确认掉
    extra = client.put("/api/red-invoices/R1", json={
        "amount_cents": 101,
        "confirmations": [{"red_no": "R1", "project_no": "P1",
                           "old_amount_cents": 99, "new_amount_cents": 99}],
    })
    assert extra.status_code == 409
    assert extra.json()["error"]["code"] == "CONFIRMATION_MISMATCH"

    # 已无差异后再带非空清单 -> CONFIRMATION_MISMATCH（清单必须与本次重算差异完全相符）
    extra2 = client.put("/api/red-invoices/R1", json={
        "amount_cents": 101,
        "confirmations": [{"red_no": "R1", "project_no": "P1",
                           "old_amount_cents": 40, "new_amount_cents": 41}],
    })
    assert extra2.status_code == 409
    assert extra2.json()["error"]["code"] == "CONFIRMATION_MISMATCH"
    # 不带确认重报同样的金额 -> 无差异，正常幂等成功且状态不变
    idem = client.put("/api/red-invoices/R1", json={"amount_cents": 101})
    assert idem.status_code == 200
    assert red_map(idem.json())["R1"]["amount_cents"] == 101

    # 全部失败后状态停在第一次确认后的已提交版本（101/P1=41）
    after = client.get(f"/api/blue-invoices/{BLUE}").json()
    assert after != committed  # 第一次成功确认已生效
    red = red_map(after)["R1"]
    assert red["amount_cents"] == 101 and split_map(red)["P1"]["allocated_cents"] == 41


def test_confirmed_correction_updates_invoice_allocations_and_bookings_together(client):
    seed_blue_and_red(client)
    client.put("/api/red-invoices/R1/bookings/P1", json={"booked_cents": 40})
    client.put("/api/red-invoices/R1/bookings/P2", json={"booked_cents": 30})

    # 先拿到退回的权威差异，原样回填确认
    blocked = client.put("/api/red-invoices/R1", json={"amount_cents": 101})
    diffs = blocked.json()["error"]["details"]["diffs"]
    ok = client.put("/api/red-invoices/R1", json={"amount_cents": 101, "confirmations": diffs})
    assert ok.status_code == 200, ok.text

    doc = ok.json()
    red = red_map(doc)["R1"]
    assert [split_map(red)[p]["allocated_cents"] for p in ("P1", "P2", "P3")] == [41, 30, 30]
    bk = booking_map(red)
    # 变化的 P1 登记额同步为新金额；未变化的 P2 保留原登记
    assert bk["P1"]["booked_cents"] == 41
    assert bk["P2"]["booked_cents"] == 30
    # 登记额始终等于现行拆分额（不变量）
    for b in red["booked_items"]:
        assert b["booked_cents"] == b["current_allocated_cents"]


# --------------------------------------------------------------------------
# 补报早开红票：同样走差异闸门
# --------------------------------------------------------------------------


def test_backfill_red_invoice_guards_booked_downstream_then_confirms(client):
    # 权重 [333,333,334]：先到 seq2=7 拆 [2,2,3]；补报 seq1=1 后 seq2 变 [3,2,2]
    items = [
        {"project_no": "P1", "amount_cents": 333},
        {"project_no": "P2", "amount_cents": 333},
        {"project_no": "P3", "amount_cents": 334},
    ]
    seed_blue_and_red(client, blue_no="B-BF", items=items, red_no="R2", seq=2, amount=7)
    before = split_map(red_map(client.get("/api/blue-invoices/B-BF").json())["R2"])
    assert [before[p]["allocated_cents"] for p in ("P1", "P2", "P3")] == [2, 2, 3]

    # 登记 seq2 的三个分项
    for p, amt in (("P1", 2), ("P2", 2), ("P3", 3)):
        assert client.put(f"/api/red-invoices/R2/bookings/{p}", json={"booked_cents": amt}).status_code == 200

    blocked = client.post("/api/red-invoices", json={
        "red_no": "R1", "blue_no": "B-BF", "seq": 1, "amount_cents": 1})
    assert blocked.status_code == 409
    diffs = blocked.json()["error"]["details"]["diffs"]
    # P1: 2->3 changed；P3: 3->2 changed；P2: 2->2 不变
    assert {(d["red_no"], d["project_no"], d["status"]) for d in diffs} == {
        ("R2", "P1", "changed"), ("R2", "P3", "changed")
    }
    by_p = {d["project_no"]: d for d in diffs}
    assert (by_p["P1"]["old_amount_cents"], by_p["P1"]["new_amount_cents"]) == (2, 3)
    assert (by_p["P3"]["old_amount_cents"], by_p["P3"]["new_amount_cents"]) == (3, 2)

    # 带权威差异确认重报
    ok = client.post("/api/red-invoices", json={
        "red_no": "R1", "blue_no": "B-BF", "seq": 1, "amount_cents": 1,
        "confirmations": diffs})
    assert ok.status_code == 201, ok.text
    doc = ok.json()
    r2 = red_map(doc)["R2"]
    assert [split_map(r2)[p]["allocated_cents"] for p in ("P1", "P2", "P3")] == [3, 2, 2]
    bk = booking_map(r2)
    assert bk["P1"]["booked_cents"] == 3 and bk["P2"]["booked_cents"] == 2 and bk["P3"]["booked_cents"] == 2


# --------------------------------------------------------------------------
# 替换蓝票项目：移除的分项标 missing，确认后注销登记
# --------------------------------------------------------------------------


def test_blue_replacement_marks_missing_and_confirmed_replacement_cancels_booking(client):
    client.post("/api/blue-invoices", json={"blue_no": "B-REP", "items": [
        {"project_no": "P1", "amount_cents": 500},
        {"project_no": "P2", "amount_cents": 500}]})
    client.post("/api/red-invoices", json={
        "red_no": "RR", "blue_no": "B-REP", "seq": 1, "amount_cents": 200})
    # [100,100]
    client.put("/api/red-invoices/RR/bookings/P1", json={"booked_cents": 100})
    client.put("/api/red-invoices/RR/bookings/P2", json={"booked_cents": 100})
    committed = client.get("/api/blue-invoices/B-REP").json()

    # 替换为单项目 P1=1000：200 全落 P1，P2 分项移除
    blocked = client.put("/api/blue-invoices/B-REP",
                         json={"items": [{"project_no": "P1", "amount_cents": 1000}]})
    assert blocked.status_code == 409
    diffs = blocked.json()["error"]["details"]["diffs"]
    assert {"red_no": "RR", "project_no": "P1", "old_amount_cents": 100,
            "new_amount_cents": 200, "status": "changed"} in diffs
    missing = next(d for d in diffs if d["status"] == "missing")
    assert missing == {"red_no": "RR", "project_no": "P2",
                       "old_amount_cents": 100, "new_amount_cents": None, "status": "missing"}

    # 退回后原蓝票仍是两个项目
    assert client.get("/api/blue-invoices/B-REP").json() == committed

    # 用返回的差异原样确认
    ok = client.put("/api/blue-invoices/B-REP",
                    json={"items": [{"project_no": "P1", "amount_cents": 1000}],
                          "confirmations": diffs})
    assert ok.status_code == 200, ok.text
    doc = ok.json()
    assert [i["project_no"] for i in doc["items"]] == ["P1"]
    red = red_map(doc)["RR"]
    assert split_map(red)["P1"]["allocated_cents"] == 200
    # P2 登记随分项移除而注销
    assert set(booking_map(red)) == {"P1"}
    assert booking_map(red)["P1"]["booked_cents"] == 200
    assert {b["project_no"] for b in client.get("/api/red-invoices/RR/bookings").json()["booked_items"]} == {"P1"}


def test_blue_replacement_with_no_booked_change_commits(client):
    # 等比放大蓝票金额，红票拆分不变 -> 即使有登记也直接成功
    client.post("/api/blue-invoices", json={"blue_no": "B-SCALE", "items": [
        {"project_no": "P1", "amount_cents": 500}, {"project_no": "P2", "amount_cents": 500}]})
    client.post("/api/red-invoices", json={
        "red_no": "RS", "blue_no": "B-SCALE", "seq": 1, "amount_cents": 200})
    client.put("/api/red-invoices/RS/bookings/P1", json={"booked_cents": 100})

    ok = client.put("/api/blue-invoices/B-SCALE", json={"items": [
        {"project_no": "P1", "amount_cents": 800}, {"project_no": "P2", "amount_cents": 800}]})
    assert ok.status_code == 200, ok.text
    red = red_map(ok.json())["RS"]
    assert [split_map(red)[p]["allocated_cents"] for p in ("P1", "P2")] == [100, 100]
    assert booking_map(red)["P1"]["booked_cents"] == 100


# --------------------------------------------------------------------------
# 累计超冲等原有规则在登记存在时仍然有效，且优先于确认流程
# --------------------------------------------------------------------------


def test_over_offset_still_rolls_back_even_with_booking(client):
    seed_blue_and_red(client)  # 蓝票总额 1000
    client.put("/api/red-invoices/R1/bookings/P1", json={"booked_cents": 40})
    before = client.get(f"/api/blue-invoices/{BLUE}").json()

    bad = client.put("/api/red-invoices/R1", json={"amount_cents": 2000})
    assert bad.status_code == 409
    assert bad.json()["error"]["code"] == "CUMULATIVE_OFFSET_EXCEEDED"
    after = client.get(f"/api/blue-invoices/{BLUE}").json()
    assert after == before
    # 登记未受影响
    assert booking_map(red_map(after)["R1"])["P1"]["booked_cents"] == 40


def test_confirmations_validate_as_integer_cents(client):
    seed_blue_and_red(client)
    client.put("/api/red-invoices/R1/bookings/P1", json={"booked_cents": 40})
    resp = client.put("/api/red-invoices/R1", json={
        "amount_cents": 101,
        "confirmations": [{"red_no": "R1", "project_no": "P1",
                           "old_amount_cents": 40, "new_amount_cents": 41.0}],
    })
    assert resp.status_code == 422


# --------------------------------------------------------------------------
# 并发：按实际提交时的状态核对；一个确认成功后，另一个无确认请求被退回
# --------------------------------------------------------------------------


def test_concurrent_corrections_serialize_on_actual_committed_state(client):
    seed_blue_and_red(client)
    client.put("/api/red-invoices/R1/bookings/P1", json={"booked_cents": 40})

    # 两笔并发更正 100 -> 101：
    # - A 不带确认；B 带与首次差异（P1 40->41）相符的确认；
    # - 写临界区串行化，每笔都按自己实际拿到锁、提交时的状态核对：
    #   * 先到者面对旧登记：A 被 BOOKING_DIFF_PENDING 退回，或 B 确认成功；
    #   * 若 B 先成功，后到的 A 面对的已是新状态（无差异）-> 幂等成功；
    # 不变量：至多一笔请求真正改变状态，最终登记额恒等于现行拆分额，且不会出现超冲/悬空登记。
    payload_no_confirm = {"amount_cents": 101}
    payload_confirm = {
        "amount_cents": 101,
        "confirmations": [{"red_no": "R1", "project_no": "P1",
                           "old_amount_cents": 40, "new_amount_cents": 41}],
    }

    def call(payload):
        return client.put("/api/red-invoices/R1", json=payload)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(call, [payload_no_confirm, payload_confirm]))

    ok = [r for r in results if r.status_code == 200]
    rejected = [r for r in results if r.status_code == 409]
    assert len(ok) >= 1
    for r in rejected:
        assert r.json()["error"]["code"] in {
            "BOOKING_DIFF_PENDING", "CONFIRMATION_MISMATCH"}

    doc = client.get(f"/api/blue-invoices/{BLUE}").json()
    red = red_map(doc)["R1"]
    assert red["amount_cents"] == 101
    assert split_map(red)["P1"]["allocated_cents"] == 41
    bk = booking_map(red)
    # 登记额已更新到新分项；任何失败路径都没有产生悬空登记
    assert bk["P1"]["booked_cents"] == 41 == bk["P1"]["current_allocated_cents"]
    # 只有真正改变状态的那一笔会推高 revision（幂等无差异提交也 +1，但退回不 +1）
    assert doc["revision"] >= 3


def test_no_confirm_correction_is_deterministically_rejected_when_pending(client):
    """无并发时，重算改变已登记分项且不带确认 -> 必然 409 退回，原数据继续供数。"""
    seed_blue_and_red(client)
    client.put("/api/red-invoices/R1/bookings/P1", json={"booked_cents": 40})
    before = client.get(f"/api/blue-invoices/{BLUE}").json()

    resp = client.put("/api/red-invoices/R1", json={"amount_cents": 101})
    assert resp.status_code == 409
    assert resp.json()["error"]["code"] == "BOOKING_DIFF_PENDING"
    assert client.get(f"/api/blue-invoices/{BLUE}").json() == before


def test_concurrent_stale_confirmation_checked_against_latest_state(client):
    """并发下确认清单按实际提交时的重算差异核对：清单过期即退回，原数据继续供数。"""
    seed_blue_and_red(client)
    client.put("/api/red-invoices/R1/bookings/P1", json={"booked_cents": 40})
    committed = client.get(f"/api/blue-invoices/{BLUE}").json()

    # 一份与真实差异（40->41）不符的过期清单
    stale = {
        "amount_cents": 101,
        "confirmations": [{"red_no": "R1", "project_no": "P1",
                           "old_amount_cents": 40, "new_amount_cents": 42}],
    }
    good = {
        "amount_cents": 101,
        "confirmations": [{"red_no": "R1", "project_no": "P1",
                           "old_amount_cents": 40, "new_amount_cents": 41}],
    }
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(
            lambda p: client.put("/api/red-invoices/R1", json=p), [stale, good]))
    codes = {(r.status_code, r.json().get("error", {}).get("code")) for r in results}
    assert (200, None) in codes
    assert (409, "CONFIRMATION_MISMATCH") in codes

    # 最终仍是正确确认后的状态
    doc = client.get(f"/api/blue-invoices/{BLUE}").json()
    red = red_map(doc)["R1"]
    assert split_map(red)["P1"]["allocated_cents"] == 41
    assert booking_map(red)["P1"]["booked_cents"] == 41
    # 过期清单那笔的失败没有留下任何痕迹（revision 只增长一次）
    assert doc["revision"] == committed["revision"] + 1


def test_concurrent_booking_registrations_never_leave_duplicates(client):
    seed_blue_and_red(client)

    def register(i):
        # 一半登记 P1=40，一半重复登记 P1=40（upsert），全部与现行额相符
        return client.put("/api/red-invoices/R1/bookings/P1", json={"booked_cents": 40})

    with ThreadPoolExecutor(max_workers=8) as pool:
        responses = list(pool.map(register, range(8)))
    assert all(r.status_code == 200 for r in responses)
    listing = client.get("/api/red-invoices/R1/bookings").json()["booked_items"]
    assert len(listing) == 1 and listing[0]["booked_cents"] == 40


def test_booking_invariant_holds_across_full_flow(client):
    """端到端不变量：任意已提交状态下，登记额都等于该红票该项目的现行拆分额。"""
    seed_blue_and_red(client)
    for p, amt in (("P1", 40), ("P2", 30), ("P3", 30)):
        client.put(f"/api/red-invoices/R1/bookings/{p}", json={"booked_cents": amt})

    # 多次被退回的失败请求不改变不变量
    for payload in (
        {"amount_cents": 101},
        {"amount_cents": 101, "confirmations": [
            {"red_no": "R1", "project_no": "P1", "old_amount_cents": 40, "new_amount_cents": 99}]},
    ):
        r = client.put("/api/red-invoices/R1", json=payload)
        assert r.status_code == 409

    # 确认一次成功变更
    blocked = client.put("/api/red-invoices/R1", json={"amount_cents": 101})
    diffs = blocked.json()["error"]["details"]["diffs"]
    ok = client.put("/api/red-invoices/R1", json={"amount_cents": 101, "confirmations": diffs})
    assert ok.status_code == 200

    snap = client.get(f"/api/blue-invoices/{BLUE}").json()
    for red in snap["red_invoices"]:
        current = {i["project_no"]: i["allocated_cents"] for i in red["split_items"]}
        for b in red["booked_items"]:
            assert b["booked_cents"] == current[b["project_no"]] == b["current_allocated_cents"]
